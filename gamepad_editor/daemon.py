"""Curve daemon: grabs the physical controller and re-emits reshaped input.

Data flow
---------
::

    physical pad --(evdev, EVIOCGRAB)--> Controller --(uinput)--> virtual pad --> games
                                            |   ^
                       telemetry (60 Hz) <--+   +-- rumble requests from games
                                            |
    editor <==== JSON lines over a Unix socket (see ipc.py) ====> Daemon

* **Selection.**  Only the controllers the user chose are taken over: the
  IDs saved as default in ``devices.json`` (see config.py), or the IDs an
  editor sent with ``select_devices`` since then.  Candidates are found
  through sysfs (devices.py), so no event node is opened unless it is
  taken over.
* **Grab.**  ``EVIOCGRAB`` makes this process the only reader of the
  physical pad's event node, so games (and /dev/input/jsN) stop seeing raw
  input.  It does not hide the pad's hidraw node; Steam Input and SDL's
  HIDAPI driver can still read that (see README, "Steam").
* **Virtual pad.**  A uinput device with the same capabilities and the same
  vendor/product/version/bus IDs, so SDL's controller database, Wine and
  Proton treat it as the original controller.  Its name gets the suffix
  " (curved)" and its ``phys`` the prefix ``gamepad-editor/``; both mark it as
  ours so the daemon never grabs its own output.
* **Reshape.**  Stick and trigger axes are buffered per input frame (until
  SYN_REPORT) and passed through :class:`gamepad_editor.curves.ResponseCurve`.
  Everything else (buttons, D-pad hat, misc events) is forwarded unchanged.
* **Rumble.**  Force-feedback uploads that games send to the virtual pad are
  replayed on the physical pad (see uinput_util.py for the protocol).

Concurrency model
-----------------
Everything runs on one asyncio event loop in one thread; there are no locks.
Device file descriptors are watched with ``loop.add_reader`` and handled
synchronously.  Two background tasks run periodically: :meth:`Daemon.scan_loop`
(hotplug, controller selection and config reload, every SCAN_INTERVAL_S) and
:meth:`Daemon.telemetry_loop` (editor updates, every TELEMETRY_INTERVAL_S).

Rule for maintainers: **never block in a callback.**  Rumble uploads by a
game wait synchronously for this loop to answer them; if the loop blocks,
the game blocks too.  In particular, never open or ioctl one of our own
virtual pads' event nodes (see uinput_util.py, problem 2).
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import signal
import socket
from dataclasses import dataclass
from pathlib import Path

import evdev
from evdev import InputDevice
from evdev import ecodes as e

from . import devices, ipc, uinput_util
from .config import (
    AXIS_GROUPS,
    Profile,
    config_path,
    devices_path,
    load_default_devices,
    load_profile,
    socket_path,
)
from .curves import (
    AxisRange,
    ResponseCurve,
    denormalize_bipolar,
    denormalize_unipolar,
    normalize_bipolar,
    normalize_unipolar,
)
from .uinput_util import QuietUInput

log = logging.getLogger("gamepad-editor")

#: Markers that identify our own virtual pads (see module docstring).
VIRTUAL_PHYS_PREFIX = devices.VIRTUAL_PHYS_PREFIX
VIRTUAL_NAME_SUFFIX = devices.VIRTUAL_NAME_SUFFIX
#: Kernel limit for uinput device names (UINPUT_MAX_NAME_SIZE).
UINPUT_MAX_NAME = 80
#: How often to look for new controllers and for a changed config file.
SCAN_INTERVAL_S = 1.0
#: Minimum interval between telemetry messages to editors.
TELEMETRY_INTERVAL_S = 1 / 60
#: Telemetry is skipped for an editor whose unread backlog exceeds this.
MAX_CLIENT_BACKLOG = 256 * 1024


# --------------------------------------------------------------------------
# Axis layout detection
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class AxisGroup:
    """The kernel axis codes that make up one stick or trigger."""

    name: str  # one of config.AXIS_GROUPS
    codes: tuple[int, ...]  # (x, y) for sticks, (t,) for triggers

    @property
    def is_stick(self) -> bool:
        return len(self.codes) == 2


def detect_layout(abs_codes: set[int]) -> list[AxisGroup]:
    """Map a device's EV_ABS codes to sticks and triggers.

    Xbox pads use one of two layouts, depending on the kernel driver:

    * xpad (USB cable / Xbox Wireless Adapter) and xpadneo (Bluetooth):
      left stick X/Y, right stick RX/RY, triggers Z/RZ.
    * hid-microsoft / hid-generic (Bluetooth without xpadneo):
      left stick X/Y, right stick Z/RZ, triggers BRAKE/GAS.

    Most other pads (DualShock 4 and DualSense with hid-playstation, many
    XInput clones) use the first layout.  The presence of RX/RY decides
    which applies.  Axes that are absent
    produce no group, and any axis not listed here (such as the D-pad's
    HAT0X/HAT0Y) is passed through untouched.
    """
    groups: list[AxisGroup] = []
    if {e.ABS_X, e.ABS_Y} <= abs_codes:
        groups.append(AxisGroup("left_stick", (e.ABS_X, e.ABS_Y)))
    if {e.ABS_RX, e.ABS_RY} <= abs_codes:
        groups.append(AxisGroup("right_stick", (e.ABS_RX, e.ABS_RY)))
        triggers = (e.ABS_Z, e.ABS_RZ)
    elif {e.ABS_Z, e.ABS_RZ} <= abs_codes:
        groups.append(AxisGroup("right_stick", (e.ABS_Z, e.ABS_RZ)))
        triggers = (e.ABS_BRAKE, e.ABS_GAS)
    else:
        triggers = ()
    for name, code in zip(("left_trigger", "right_trigger"), triggers):
        if code in abs_codes:
            groups.append(AxisGroup(name, (code,)))
    return groups


def axis_name(code: int) -> str:
    """Readable name of an EV_ABS code, for log messages."""
    name = e.ABS.get(code, str(code))
    return name if isinstance(name, str) else name[0]  # some codes have aliases


def sysfs_phys(event_path: str) -> str:
    """Read a device's ``phys`` string from sysfs without opening the event node.

    Our own virtual pads must be recognised before opening them: even a
    plain open() of a virtual pad's node blocks while a game is uploading a
    rumble effect to it (see uinput_util.py, problem 2).  :meth:`Daemon.scan`
    uses :func:`devices.read_info` for that; this helper remains for tests
    and debugging.  Returns "" if unknown.
    """
    info = devices.read_info(event_path)
    return info.phys if info else ""


def is_virtual(dev: InputDevice) -> bool:
    """True if ``dev`` is a virtual pad created by this program (any instance)."""
    return (dev.phys or "").startswith(VIRTUAL_PHYS_PREFIX) or dev.name.endswith(VIRTUAL_NAME_SUFFIX)


# --------------------------------------------------------------------------
# One physical controller and its virtual twin
# --------------------------------------------------------------------------
class Controller:
    """Owns one grabbed physical pad and the virtual pad that replaces it.

    Lifecycle: ``Controller(dev, daemon)`` -> :meth:`start` (create the
    virtual pad, grab, begin reading) -> ... -> :meth:`stop` (release
    everything; safe to call more than once).

    State kept per controller:

    raw
        Last raw value of every curved axis, as reported by the physical pad.
    emitted
        Last value written to the virtual pad for every curved axis; used to
        suppress writes that would not change anything.
    dirty
        Axis groups whose raw values changed in the current input frame.
    frame_written
        Whether anything was written to the virtual pad since the last
        SYN_REPORT, i.e. whether a SYN_REPORT must be emitted.
    keys_down
        Buttons currently held, needed to resynchronise after SYN_DROPPED.
    ff_map
        Rumble effect IDs: virtual pad ID (what the game knows) -> physical
        pad ID (what the hardware knows).
    telemetry
        Latest normalised input and output per group, for the editor.
    """

    def __init__(self, dev: InputDevice, daemon: "Daemon") -> None:
        self.dev = dev
        self.daemon = daemon
        self.path = dev.path
        self.name = dev.name
        self.id = devices.device_id(dev.info.vendor, dev.info.product, dev.uniq or "")
        self.ui: QuietUInput | None = None
        self.loop = asyncio.get_running_loop()

        abs_caps = dict(dev.capabilities().get(e.EV_ABS, []))  # code -> AbsInfo
        self.ranges = {code: AxisRange(info.min, info.max) for code, info in abs_caps.items()}
        self.groups = detect_layout(set(abs_caps))
        self.group_of: dict[int, AxisGroup] = {c: g for g in self.groups for c in g.codes}

        self.raw: dict[int, int] = {code: abs_caps[code].value for code in self.group_of}
        self.emitted: dict[int, int] = {}
        self.dirty: set[str] = set()
        self.frame_written = False
        self.dropped = False  # True between SYN_DROPPED and the next SYN_REPORT
        self.keys_down: set[int] = set(dev.active_keys())
        self.ff_map: dict[int, int] = {}
        self.telemetry: dict[str, dict] = {}
        self.closed = False

    # ---------------------------------------------------------------- setup
    def virtual_capabilities(self) -> dict:
        """Capabilities for the virtual pad: a copy of the physical pad's,
        with kernel filtering disabled on the axes we reshape.

        ``fuzz`` makes the kernel drop changes smaller than fuzz/2, which
        would add hysteresis to the reshaped output (with a steep curve near
        the centre, small output steps matter).  ``flat`` advertises a
        deadzone that some applications apply on top of ours.  The physical
        pad's driver has already filtered the raw input, so both are set to 0.
        """
        caps = self.dev.capabilities()
        caps.pop(e.EV_SYN, None)  # uinput rejects EV_SYN in the capability list
        if e.EV_ABS in caps:
            caps[e.EV_ABS] = [
                (code, info._replace(fuzz=0, flat=0) if code in self.group_of else info)
                for code, info in caps[e.EV_ABS]
            ]
        return caps

    def start(self) -> None:
        """Create the virtual pad, grab the physical pad and start relaying.

        Raises OSError if either step fails (for example EBUSY when another
        program already grabbed the pad); the physical pad is then left
        untouched and the caller logs and ignores it.
        """
        info = self.dev.info
        name = self.name[: UINPUT_MAX_NAME - len(VIRTUAL_NAME_SUFFIX)] + VIRTUAL_NAME_SUFFIX
        caps = self.virtual_capabilities()
        has_ff = bool(caps.get(e.EV_FF))

        # Create the virtual pad first: if this fails, the physical pad has
        # not been grabbed and still works normally.
        self.ui = QuietUInput(
            caps,
            name=name,
            vendor=info.vendor,
            product=info.product,
            version=info.version,
            bustype=info.bustype,
            phys=VIRTUAL_PHYS_PREFIX + (self.dev.phys or self.dev.path),
            max_effects=self.dev.ff_effects_count if has_ff else 0,
        )
        try:
            self.dev.grab()
        except OSError:
            self.ui.close()
            self.ui = None
            raise

        layout = ", ".join(f"{g.name}={'/'.join(axis_name(c) for c in g.codes)}" for g in self.groups)
        log.info(
            "grabbed %s (%s, %04x:%04x); %s; rumble %s; virtual pad %s",
            self.name,
            self.path,
            info.vendor,
            info.product,
            layout,
            "relayed" if has_ff else "not supported",
            self.ui.event_path or "?",
        )
        self.loop.add_reader(self.dev.fd, self._on_device_readable)
        if has_ff:
            # Rumble requests from games arrive as events on the uinput fd.
            self.loop.add_reader(self.ui.fd, self._on_uinput_readable)

        # Emit the initial shaped state so the virtual pad starts consistent
        # with the physical stick position (it may not be centred).
        self.dirty = {g.name for g in self.groups}
        self._flush(force_syn=True)

    def stop(self) -> None:
        """Release the physical pad and destroy the virtual one.

        Idempotent, and tolerant of a physical pad that has already been
        unplugged (every call on it may then fail with ENODEV).  Destroying
        the virtual pad makes games see a controller disconnect.
        """
        if self.closed:
            return
        self.closed = True
        for fd_owner in (self.dev, self.ui):
            if fd_owner is None:
                continue
            try:
                self.loop.remove_reader(fd_owner.fd)
            except (ValueError, OSError):
                pass
        # Effects uploaded on behalf of games would otherwise linger in the
        # physical pad's driver until it is unplugged.
        for pid in self.ff_map.values():
            try:
                self.dev.erase_effect(pid)
            except OSError:
                pass
        try:
            self.dev.ungrab()
        except OSError:
            pass
        try:
            self.dev.close()
        except OSError:
            pass
        if self.ui is not None:
            self.ui.close()
        log.info("released %s (%s)", self.name, self.path)

    # ---------------------------------------------------------------- input
    def _on_device_readable(self) -> None:
        """Event-loop callback: drain all pending events from the physical pad.

        ENODEV/EIO mean the pad was unplugged or switched off; the controller
        is then removed, which also destroys the virtual pad.  The periodic
        scan picks the pad up again when it returns.
        """
        try:
            for ev in self.dev.read():
                self._handle(ev)
        except BlockingIOError:
            pass  # nothing (more) to read
        except OSError as exc:
            if exc.errno in (errno.ENODEV, errno.EIO):
                log.info("%s disconnected", self.name)
            else:
                log.warning("read error on %s: %s", self.path, exc)
            self.daemon.remove_controller(self)

    def _handle(self, ev) -> None:
        """Process one input event from the physical pad.

        evdev delivers input in *frames*: a group of events terminated by
        SYN_REPORT.  A stick move typically produces ABS_X and ABS_Y in the
        same frame.  Curved axes are therefore only recorded here and emitted
        together in :meth:`_flush` at SYN_REPORT, so the radial curve always
        sees a consistent (x, y) pair.  Other events are forwarded at once;
        the SYN_REPORT emitted by _flush ends their frame on the virtual pad.

        SYN_DROPPED means the kernel's buffer overflowed and events were
        lost.  Per the evdev protocol, everything up to the next SYN_REPORT
        is discarded and the state is re-read from the device (_resync).
        """
        if ev.type == e.EV_SYN:
            if ev.code == e.SYN_DROPPED:
                self.dropped = True
            elif ev.code == e.SYN_REPORT:
                if self.dropped:
                    self.dropped = False
                    self._resync()
                self._flush()
            return
        if self.dropped:
            return  # discard the partial frame; _resync() fixes the state

        if ev.type == e.EV_ABS and ev.code in self.group_of:
            self.raw[ev.code] = ev.value
            self.dirty.add(self.group_of[ev.code].name)
            return

        if ev.type == e.EV_KEY:
            if ev.value:
                self.keys_down.add(ev.code)
            else:
                self.keys_down.discard(ev.code)
        self.ui.write(ev.type, ev.code, ev.value)
        self.frame_written = True

    def _resync(self) -> None:
        """Rebuild state from the kernel after the event buffer overflowed.

        Reads the current axis values and button states with ioctls and
        emits whatever differs from what the virtual pad last reported.
        """
        for code in self.raw:
            self.raw[code] = self.dev.absinfo(code).value
        self.dirty = {g.name for g in self.groups}
        now_down = set(self.dev.active_keys())
        for code in now_down - self.keys_down:
            self.ui.write(e.EV_KEY, code, 1)
        for code in self.keys_down - now_down:
            self.ui.write(e.EV_KEY, code, 0)
        self.keys_down = now_down
        # Non-curved axes such as the D-pad hat.
        for code in self.ranges:
            if code not in self.group_of:
                self.ui.write(e.EV_ABS, code, self.dev.absinfo(code).value)
        self.frame_written = True

    def reshape_all(self) -> None:
        """Re-emit every curved axis, after the curves changed.

        Lets a held stick follow a curve edit immediately, without waiting
        for new physical input.
        """
        if self.closed or self.ui is None:
            return
        self.dirty = {g.name for g in self.groups}
        self._flush()

    def _flush(self, force_syn: bool = False) -> None:
        """Shape the dirty axis groups, write them, and end the frame.

        Sticks: both axes are normalised, shaped together radially and
        written back.  Triggers: shaped in one dimension.  A SYN_REPORT is
        emitted only if something was actually written in this frame (or
        ``force_syn`` is set), so an unchanged frame produces no output.
        """
        curves = self.daemon.curves
        for group in self.groups:
            if group.name not in self.dirty:
                continue
            curve = curves[group.name]
            if group.is_stick:
                cx, cy = group.codes
                x = normalize_bipolar(self.raw[cx], self.ranges[cx])
                y = normalize_bipolar(self.raw[cy], self.ranges[cy])
                ox, oy = curve.apply_stick(x, y)
                self._emit_abs(cx, denormalize_bipolar(ox, self.ranges[cx]))
                self._emit_abs(cy, denormalize_bipolar(oy, self.ranges[cy]))
                self.telemetry[group.name] = {"in": [x, y], "out": [ox, oy]}
            else:
                (code,) = group.codes
                t = normalize_unipolar(self.raw[code], self.ranges[code])
                out = curve.apply(t)
                self._emit_abs(code, denormalize_unipolar(out, self.ranges[code]))
                self.telemetry[group.name] = {"in": t, "out": out}
        if self.dirty:
            # This controller is now the one whose input the editor shows.
            self.daemon.telemetry_source = self
            self.daemon.telemetry_dirty = True
        self.dirty.clear()
        if self.frame_written or force_syn:
            self.ui.syn()
            self.frame_written = False

    def _emit_abs(self, code: int, value: int) -> None:
        """Write an axis value to the virtual pad unless it is unchanged."""
        if self.emitted.get(code) != value:
            self.emitted[code] = value
            self.ui.write(e.EV_ABS, code, value)
            self.frame_written = True

    # ---------------------------------------------------------------- rumble
    def _on_uinput_readable(self) -> None:
        """Event-loop callback: drain force-feedback requests from games."""
        try:
            for ev in self.ui.read():
                self._handle_ff(ev)
        except BlockingIOError:
            pass
        except OSError as exc:
            log.warning("rumble relay error: %s", exc, exc_info=log.isEnabledFor(logging.DEBUG))

    def _handle_ff(self, ev) -> None:
        """Relay one force-feedback request from a game to the physical pad.

        Event kinds read from the uinput fd:

        EV_UINPUT / UI_FF_UPLOAD
            A game uploads (or updates) an effect.  The effect is uploaded to
            the physical pad: with ID -1 for a new effect (the driver assigns
            one), or with the mapped physical ID for an update.  The driver's
            result is returned to the game; the game keeps seeing the
            virtual pad's effect ID.
        EV_UINPUT / UI_FF_ERASE
            A game deletes an effect; the mapped physical effect is erased.
        EV_FF / effect ID
            Start (value > 0, the repeat count) or stop (0) an effect; the ID
            is translated to the physical one.
        EV_FF / FF_GAIN
            Overall rumble strength; forwarded as-is.

        Every UI_FF_UPLOAD / UI_FF_ERASE must be answered with end_upload /
        end_erase, or the game blocks until the kernel's 30 s timeout.
        """
        if ev.type == e.EV_UINPUT and ev.code == e.UI_FF_UPLOAD:
            upload = uinput_util.begin_upload(self.ui.fd, ev.value)
            effect = upload.effect  # a view into ``upload``, not a copy
            virtual_id = effect.id
            effect.id = self.ff_map.get(virtual_id, -1)
            try:
                self.ff_map[virtual_id] = self.dev.upload_effect(effect)
                upload.retval = 0
            except OSError as exc:
                upload.retval = -(exc.errno or errno.EIO)
            effect.id = virtual_id  # restore what the game knows
            uinput_util.end_upload(self.ui.fd, upload)
        elif ev.type == e.EV_UINPUT and ev.code == e.UI_FF_ERASE:
            erase = uinput_util.begin_erase(self.ui.fd, ev.value)
            physical_id = self.ff_map.pop(erase.effect_id, None)
            erase.retval = 0
            if physical_id is not None:
                try:
                    self.dev.erase_effect(physical_id)
                except OSError as exc:
                    erase.retval = -(exc.errno or errno.EIO)
            uinput_util.end_erase(self.ui.fd, erase)
        elif ev.type == e.EV_FF:
            try:
                if ev.code == e.FF_GAIN:
                    self.dev.write(e.EV_FF, e.FF_GAIN, ev.value)
                elif ev.code in self.ff_map:
                    self.dev.write(e.EV_FF, self.ff_map[ev.code], ev.value)
            except OSError as exc:
                log.debug("rumble write failed: %s", exc)


# --------------------------------------------------------------------------
# Daemon: hotplug, configuration, IPC
# --------------------------------------------------------------------------
class Client:
    """One connected editor.

    ``unsaved`` is True while the editor's last ``set_profile`` was a preview
    that has not been saved to disk; see ipc.py.
    """

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.unsaved = False

    def send(self, msg: dict, droppable: bool = False) -> None:
        """Queue a message without waiting (callers run in sync callbacks).

        ``droppable`` messages (telemetry) are skipped when the client has a
        large unread backlog, so a frozen editor cannot make the daemon's
        memory grow without bound.  State messages are never dropped.
        """
        if self.writer.is_closing():
            return
        if droppable and self.writer.transport.get_write_buffer_size() > MAX_CLIENT_BACKLOG:
            return
        self.writer.write(ipc.encode(msg))


class Daemon:
    """Top-level state: active profile, grabbed controllers, connected editors.

    forced_paths
        Event node paths given with ``--device``; taken over even if they are
        not selected or do not look like gamepads.
    autodetect
        Whether to take over the selected controllers at all.  Without it
        only ``forced_paths`` are used; the integration tests rely on that
        so they never touch real hardware.

    Key attributes:

    controllers
        Physical event node path -> Controller, for every grabbed pad.
    selection
        IDs (devices.device_id) of the controllers to take over.  Loaded from
        devices.json; replaced by an editor's ``select_devices`` message
        until the file changes again or the daemon restarts.
    ignored
        Event node paths already examined and rejected, so the periodic scan
        does not re-examine them every second.  Paths are forgotten when they
        disappear, because the kernel reuses node numbers, and all of them
        when the selection changes.
    curves
        Axis group name -> ResponseCurve built from the active profile.
    config_mtime, devices_mtime
        Modification times of config.json and devices.json when they were
        last read; a change triggers a reload.
    """

    def __init__(self, forced_paths: list[str], autodetect: bool = True) -> None:
        self.forced_paths = set(forced_paths)
        self.autodetect = autodetect
        self.controllers: dict[str, Controller] = {}
        self.ignored: set[str] = set()
        self.selection: set[str] = set()
        self.clients: set[Client] = set()
        self.profile = Profile()
        self.curves: dict[str, ResponseCurve] = {}
        self.config_mtime: float | None = None
        self.devices_mtime: float | None = None
        self.telemetry_source: Controller | None = None
        self.telemetry_dirty = False
        self.stopping = asyncio.Event()

    # ---------------------------------------------------------------- profile
    def apply_profile(self, profile: Profile) -> None:
        """Make ``profile`` active and re-emit every controller's axes with it."""
        self.profile = profile
        self.curves = {g: ResponseCurve.from_profile(getattr(profile, g)) for g in AXIS_GROUPS}
        for c in list(self.controllers.values()):
            c.reshape_all()

    def reload_config(self, force: bool = False) -> None:
        """Load the config file if it changed since the last load (or if forced).

        While any editor is previewing unsaved changes, the file is not
        applied, so the preview is not overwritten; it is applied when that
        editor saves or disconnects.
        """
        path = config_path()
        try:
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            mtime = None
        if not force and mtime == self.config_mtime:
            return
        self.config_mtime = mtime
        if any(c.unsaved for c in self.clients):
            return  # an editor is previewing; do not override its live profile
        self.apply_profile(load_profile(path))
        log.info("loaded profile from %s", path)
        self.broadcast_state()

    # ---------------------------------------------------------------- selection
    def reload_devices(self, force: bool = False) -> None:
        """Adopt the saved default selection if devices.json changed (or if forced)."""
        path = devices_path()
        try:
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            mtime = None
        if not force and mtime == self.devices_mtime:
            return
        self.devices_mtime = mtime
        ids = {d["id"] for d in load_default_devices(path)}
        log.info("default controllers from %s: %s", path, ", ".join(sorted(ids)) or "none")
        self.set_selection(ids)

    def set_selection(self, ids: set[str]) -> None:
        """Take over exactly the controllers in ``ids`` (plus ``--device`` paths).

        Controllers that are no longer selected are released at once, which
        removes their virtual pads; newly selected ones are grabbed by an
        immediate rescan.
        """
        if ids == self.selection:
            return
        self.selection = set(ids)
        self.ignored.clear()  # earlier decisions depended on the old selection
        for c in list(self.controllers.values()):
            if not self.wants(devices.read_info(c.path), c.path):
                log.info("%s is no longer selected", c.name)
                self.remove_controller(c)
        self.scan()
        self.broadcast_state()

    def wants(self, info: devices.InputInfo | None, path: str) -> bool:
        """Whether the device at ``path`` should be taken over."""
        if path in self.forced_paths:
            return True
        return self.autodetect and info is not None and info.is_gamepad and info.id in self.selection

    # ---------------------------------------------------------------- devices
    def remove_controller(self, c: Controller) -> None:
        """Release a controller (unplugged or failed) and tell the editors."""
        c.stop()
        self.controllers.pop(c.path, None)
        if self.telemetry_source is c:
            self.telemetry_source = None
        self.broadcast_state()

    def scan(self) -> None:
        """Hotplug: take over new selected pads, drop vanished ones.

        Polling once a second is simple and dependency-free (pyudev is not
        available everywhere), and ``evdev.list_devices()`` only lists nodes
        this user can read.  Each *new* node is examined once through sysfs;
        only the nodes that are taken over are opened.
        """
        present = set(evdev.list_devices())
        self.ignored &= present
        for c in list(self.controllers.values()):
            if c.path not in present:
                self.remove_controller(c)
        changed = False
        for path in sorted(present - set(self.controllers) - self.ignored):
            # Must happen before InputDevice(path): opening our own virtual
            # pad can block (see sysfs_phys).
            info = devices.read_info(path)
            if (info is not None and info.is_virtual) or not self.wants(info, path):
                self.ignored.add(path)
                continue
            try:
                dev = InputDevice(path)
            except OSError as exc:
                log.error("cannot open %s: %s", path, exc)
                self.ignored.add(path)
                continue
            if is_virtual(dev):  # sysfs could not be read; checked after all
                dev.close()
                self.ignored.add(path)
                continue
            try:
                c = Controller(dev, self)
                c.start()
            except OSError as exc:
                log.error("cannot take over %s (%s): %s", dev.name, path, exc)
                dev.close()
                self.ignored.add(path)
                continue
            self.controllers[path] = c
            changed = True
        if changed:
            self.broadcast_state()

    async def scan_loop(self) -> None:
        """Background task: selection reload, hotplug scan and config reload until shutdown."""
        while not self.stopping.is_set():
            self.reload_devices()
            self.scan()
            self.reload_config()
            try:
                await asyncio.wait_for(self.stopping.wait(), SCAN_INTERVAL_S)
            except TimeoutError:
                pass

    # ---------------------------------------------------------------- IPC
    def state_message(self) -> dict:
        """The ipc "state" message describing the current profile and pads."""
        return {
            "type": "state",
            "profile": self.profile.to_dict(),
            "controllers": [{"name": c.name, "path": c.path, "id": c.id} for c in self.controllers.values()],
            "selection": sorted(self.selection),
        }

    def broadcast_state(self) -> None:
        msg = self.state_message()
        for client in list(self.clients):
            client.send(msg)

    async def telemetry_loop(self) -> None:
        """Background task: send the latest stick/trigger values to editors.

        Input can arrive at up to 1000 Hz; editors only need display rate, so
        the newest values are sampled at most every TELEMETRY_INTERVAL_S and
        only when something moved.  Only the most recently active controller
        is reported.
        """
        while not self.stopping.is_set():
            await asyncio.sleep(TELEMETRY_INTERVAL_S)
            if self.telemetry_dirty and self.telemetry_source and self.clients:
                self.telemetry_dirty = False
                msg = {"type": "telemetry", "data": self.telemetry_source.telemetry}
                for client in list(self.clients):
                    client.send(msg, droppable=True)

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Serve one editor connection until it closes.

        If the editor leaves while previewing unsaved changes (closed without
        saving, or crashed), the saved profile is restored.
        """
        client = Client(writer)
        self.clients.add(client)
        client.send(self.state_message())
        decoder = ipc.LineDecoder()
        try:
            while data := await reader.read(65536):
                for msg in decoder.feed(data):
                    self.handle_message(client, msg)
                await writer.drain()
        except (ConnectionError, ValueError) as exc:
            log.debug("client error: %s", exc)
        finally:
            self.clients.discard(client)
            writer.close()
            if client.unsaved:
                log.info("editor closed without saving; restoring saved profile")
                self.reload_config(force=True)

    def handle_message(self, client: Client, msg: dict) -> None:
        """Dispatch one message from an editor (protocol in ipc.py)."""
        if msg.get("type") == "select_devices" and isinstance(msg.get("devices"), list):
            ids = {d for d in msg["devices"] if isinstance(d, str)}
            log.info("editor selected controllers: %s", ", ".join(sorted(ids)) or "none")
            self.set_selection(ids)
        elif msg.get("type") == "set_profile" and isinstance(msg.get("profile"), dict):
            client.unsaved = not msg.get("saved", False)
            if not client.unsaved:
                # The editor just wrote the file; record its mtime so the
                # scan loop does not reload (and re-broadcast) it again.
                try:
                    self.config_mtime = config_path().stat().st_mtime
                except FileNotFoundError:
                    pass
            self.apply_profile(Profile.from_dict(msg["profile"]))
            # Tell other editors; the sender already knows.
            state = self.state_message()
            for other in list(self.clients):
                if other is not client:
                    other.send(state)

    # ---------------------------------------------------------------- main
    async def run(self, handle_signals: bool = True) -> None:
        """Run until SIGINT/SIGTERM (or until ``stopping`` is set).

        ``handle_signals=False`` is for callers outside the main thread,
        where asyncio cannot install signal handlers.  On exit every
        controller is released, so the physical pads work normally again.
        """
        loop = asyncio.get_running_loop()
        if handle_signals:
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, self.stopping.set)

        # Refuse to start twice: a second daemon would delete the first
        # one's socket and then fail to grab the already-grabbed pads.
        sock = socket_path()
        if socket_in_use(sock):
            log.error("another gamepad-editor daemon is already running (%s)", sock)
            raise SystemExit(1)
        sock.unlink(missing_ok=True)  # stale socket from a crashed daemon
        self.reload_config(force=True)
        self.reload_devices(force=True)
        server = await asyncio.start_unix_server(self.handle_client, path=str(sock))
        os.chmod(sock, 0o600)
        log.info("listening on %s", sock)

        tasks = [asyncio.create_task(self.scan_loop()), asyncio.create_task(self.telemetry_loop())]
        try:
            await self.stopping.wait()
        finally:
            for t in tasks:
                t.cancel()
            server.close()
            for client in list(self.clients):
                client.writer.close()
            for c in list(self.controllers.values()):
                c.stop()
            self.controllers.clear()
            sock.unlink(missing_ok=True)
            log.info("stopped")


def socket_in_use(path: Path) -> bool:
    """True if a process is accepting connections on the Unix socket ``path``."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        s.close()


def main(forced_paths: list[str] | None = None, verbose: bool = False, autodetect: bool = True) -> None:
    """Entry point for ``python -m gamepad_editor daemon`` (see __main__.py).

    Logs go to stderr; under systemd they end up in the journal
    (``journalctl --user -u gamepad-curve``).
    """
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if not os.access("/dev/uinput", os.W_OK):
        log.error("/dev/uinput is not writable; install steam-devices or add a udev rule (see README)")
        raise SystemExit(1)
    asyncio.run(Daemon([str(Path(p).resolve()) for p in forced_paths or []], autodetect).run())
