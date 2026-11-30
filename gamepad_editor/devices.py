"""Find game controllers through sysfs, without opening any event node.

Why sysfs
---------
Every evdev node ``/dev/input/eventN`` has a sysfs directory
``/sys/class/input/eventN/device/`` (the parent ``inputM`` device) with its
name, ``phys`` and ``uniq`` strings, bus/vendor/product IDs and capability
bitmaps.  Reading these files

* needs no permission on the event node, so the editor can list controllers
  without python-evdev and without read access to ``/dev/input``;
* never opens a node, so the daemon does not open every keyboard and mouse
  on each scan, and never touches one of its own virtual pads (opening those
  can block; see uinput_util.py, problem 2).

The input subsystem is used rather than ``/sys/bus/usb``: USB descriptors do
not say whether a HID device is a gamepad (Xbox pads even use a vendor
specific class), and Bluetooth controllers are not USB devices at all.

What counts as a gamepad
------------------------
A device with a south face button (``BTN_SOUTH``, the "A" button) and a left
stick (``ABS_X`` and ``ABS_Y``), which is not one of this program's virtual
pads.  This excludes keyboards, mice, touchpads and the separate motion
sensor and touchpad nodes some controllers (DualShock 4, DualSense) create.

Device IDs
----------
Event node numbers change between boots and replugs, so a saved selection
uses :func:`device_id`: ``vvvv:pppp`` (USB vendor and product, lower-case
hex), followed by ``/<uniq>`` when the driver reports a unique ID (usually a
Bluetooth MAC address or a serial number).  Identical controllers without a
``uniq`` (for example two wired Xbox pads using xpad) share one ID and are
therefore selected together.

This module imports neither evdev nor GTK, so both the daemon and the editor
use it, and it can be tested with a fake sysfs tree.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from pathlib import Path

#: Root of the input class in sysfs.  Functions take it as a parameter so
#: tests can point them at a fake tree.
SYSFS_INPUT = Path("/sys/class/input")

# Event codes from linux/input-event-codes.h (stable kernel ABI), so this
# module does not need python-evdev.
BTN_SOUTH = 0x130
ABS_X = 0x00
ABS_Y = 0x01

#: Bus types from linux/input.h, for display.
BUS_LABELS = {
    0x01: "PCI",
    0x03: "USB",
    0x05: "Bluetooth",
    0x06: "Virtual",
    0x11: "PS/2",
    0x19: "Host",
}

#: Markers that identify the virtual pads created by the daemon.  ``phys``
#: is checked first; the name suffix covers a kernel that does not report
#: ``phys`` for uinput devices.
VIRTUAL_PHYS_PREFIX = "gamepad-editor/"
VIRTUAL_NAME_SUFFIX = " (curved)"

#: Bits per word in sysfs capability bitmaps: the kernel prints arrays of
#: ``unsigned long``, whose size matches the C ``long`` of this process on
#: every common Linux system (32-bit userland on a 64-bit kernel aside).
BITS_PER_LONG = struct.calcsize("l") * 8


def parse_bitmap(text: str) -> set[int]:
    """Decode a sysfs capability bitmap such as ``"7fdb 0 0 1"``.

    The kernel prints the words most significant first, separated by
    spaces, each in unpadded hex (``%lx``), and omits leading zero words.
    Bit n of the whole bitmap is set when event code n is supported.
    """
    words = text.split()
    if not words:
        return set()
    digits = BITS_PER_LONG // 4
    value = int("".join(w.zfill(digits) for w in words), 16)
    return {bit for bit in range(value.bit_length()) if value >> bit & 1}


def device_id(vendor: int, product: int, uniq: str = "") -> str:
    """Stable identifier of a controller (see the module docstring)."""
    base = f"{vendor:04x}:{product:04x}"
    uniq = uniq.strip()
    return f"{base}/{uniq}" if uniq else base


@dataclass(frozen=True)
class InputInfo:
    """What sysfs says about one event node.

    ``path`` is the node in /dev (``/dev/input/eventN``); ``keys`` and
    ``abs_axes`` are the supported EV_KEY and EV_ABS codes.
    """

    path: str
    name: str
    phys: str
    uniq: str
    bustype: int
    vendor: int
    product: int
    keys: frozenset[int]
    abs_axes: frozenset[int]

    @property
    def id(self) -> str:
        return device_id(self.vendor, self.product, self.uniq)

    @property
    def bus_label(self) -> str:
        return BUS_LABELS.get(self.bustype, f"bus {self.bustype:#04x}")

    @property
    def is_virtual(self) -> bool:
        """True for a virtual pad created by this program (any instance)."""
        return self.phys.startswith(VIRTUAL_PHYS_PREFIX) or self.name.endswith(VIRTUAL_NAME_SUFFIX)

    @property
    def is_gamepad(self) -> bool:
        """True for a real gamepad: south button and left stick, not ours."""
        return BTN_SOUTH in self.keys and {ABS_X, ABS_Y} <= self.abs_axes and not self.is_virtual


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace").strip()


def read_info(event_path: str, root: Path = SYSFS_INPUT) -> InputInfo | None:
    """Describe ``/dev/input/eventN`` from sysfs; None if it cannot be read.

    Never raises: a node can disappear between listing and reading.
    """
    node = os.path.basename(event_path)
    dev = root / node / "device"
    try:
        return InputInfo(
            path=f"/dev/input/{node}",
            name=_read(dev / "name"),
            phys=_read(dev / "phys"),
            uniq=_read(dev / "uniq"),
            bustype=int(_read(dev / "id" / "bustype"), 16),
            vendor=int(_read(dev / "id" / "vendor"), 16),
            product=int(_read(dev / "id" / "product"), 16),
            keys=frozenset(parse_bitmap(_read(dev / "capabilities" / "key"))),
            abs_axes=frozenset(parse_bitmap(_read(dev / "capabilities" / "abs"))),
        )
    except (OSError, ValueError):
        return None


def list_gamepads(root: Path = SYSFS_INPUT) -> list[InputInfo]:
    """All connected gamepads, sorted by name and then by node."""
    try:
        nodes = [p.name for p in root.iterdir() if p.name.startswith("event")]
    except OSError:
        return []
    found = [info for n in nodes if (info := read_info(n, root)) is not None and info.is_gamepad]
    return sorted(found, key=lambda i: (i.name.lower(), _node_number(i.path)))


def _node_number(path: str) -> int:
    digits = path.rsplit("event", 1)[-1]
    return int(digits) if digits.isdigit() else 0
