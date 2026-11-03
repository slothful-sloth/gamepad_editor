"""uinput helpers that work around python-evdev limitations.

Both problems below exist in python-evdev 1.7.0 (Ubuntu 24.04 / Linux Mint
22.x) and 2.0.0 (Arch / CachyOS), so the workarounds are always used.

1. Broken force-feedback (rumble) request handling
   ``UInput.begin_upload()`` and ``UInput.begin_erase()`` store the request
   number in a field called ``effect_id`` instead of ``request_id``.  The
   kernel therefore always receives request 0 and rejects real requests with
   EINVAL.  The functions below issue the four ioctls from <linux/uinput.h>
   directly with the correct field.

2. A 30-second deadlock when a virtual pad is created
   ``UInput.__init__`` opens the newly created ``/dev/input/eventN`` node to
   fill in ``UInput.device``.  If a game uploads a rumble effect to that node
   at the same moment, the kernel holds the node's evdev mutex while it waits
   for the uinput owner (us) to answer the upload, and our ``open()`` waits
   for that same mutex.  Neither side proceeds until the kernel's 30 s
   upload timeout.  :class:`QuietUInput` never opens its own event node.
   For the same reason the daemon identifies its own virtual pads from sysfs
   instead of opening them (see ``daemon.sysfs_phys``).

How a rumble upload flows through uinput (see the comment block at the end
of <linux/uinput.h> for the authoritative description):

1. A game calls EVIOCSFF on the virtual pad's event node.  The kernel queues
   an ``EV_UINPUT / UI_FF_UPLOAD`` event, whose value is a request ID, on our
   uinput file descriptor, and blocks the game.
2. We read that event, call UI_BEGIN_FF_UPLOAD with the request ID to receive
   the effect, upload the effect to the physical pad, then call
   UI_END_FF_UPLOAD with a return code.  That unblocks the game.
3. Erasing follows the same pattern with UI_FF_ERASE / UI_BEGIN_FF_ERASE /
   UI_END_FF_ERASE.
"""

from __future__ import annotations

import ctypes
import fcntl
import os

from evdev import UInput, ff

_UINPUT_IOCTL_BASE = ord("U")


def _ioc(direction: int, nr: int, size: int) -> int:
    """Linux _IOC() macro: encode an ioctl request number."""
    return (direction << 30) | (size << 16) | (_UINPUT_IOCTL_BASE << 8) | nr


# ioctl numbers from <linux/uinput.h>.  The struct layouts come from
# python-evdev's ctypes definitions (ff.UInputUpload is 104 bytes and
# ff.UInputErase 12 bytes on x86-64, matching the kernel structs).
_IOW, _IOR, _IOWR = 1, 2, 3
SYSNAME_LEN = 64
UI_GET_SYSNAME = _ioc(_IOR, 44, SYSNAME_LEN)
UI_BEGIN_FF_UPLOAD = _ioc(_IOWR, 200, ctypes.sizeof(ff.UInputUpload))
UI_END_FF_UPLOAD = _ioc(_IOW, 201, ctypes.sizeof(ff.UInputUpload))
UI_BEGIN_FF_ERASE = _ioc(_IOWR, 202, ctypes.sizeof(ff.UInputErase))
UI_END_FF_ERASE = _ioc(_IOW, 203, ctypes.sizeof(ff.UInputErase))


def begin_upload(fd: int, request_id: int) -> ff.UInputUpload:
    """Fetch the effect a game is uploading (step 2 of the flow above).

    ``request_id`` is the value of the EV_UINPUT/UI_FF_UPLOAD event.  The
    returned struct's ``effect`` field holds the effect, with the virtual
    pad's effect ID in ``effect.id``.  Raises OSError (EINVAL) if the
    request no longer exists, for example because it already timed out.
    """
    upload = ff.UInputUpload()
    upload.request_id = request_id
    # mutate_flag=True: the kernel writes the effect back into the struct.
    fcntl.ioctl(fd, UI_BEGIN_FF_UPLOAD, upload, True)
    return upload


def end_upload(fd: int, upload: ff.UInputUpload) -> None:
    """Finish an upload; set ``upload.retval`` (0 or -errno) first.

    The game's EVIOCSFF call returns this result.
    """
    fcntl.ioctl(fd, UI_END_FF_UPLOAD, upload)


def begin_erase(fd: int, request_id: int) -> ff.UInputErase:
    """Fetch an erase request; the returned ``effect_id`` is the virtual pad's ID."""
    erase = ff.UInputErase()
    erase.request_id = request_id
    fcntl.ioctl(fd, UI_BEGIN_FF_ERASE, erase, True)
    return erase


def end_erase(fd: int, erase: ff.UInputErase) -> None:
    """Finish an erase; set ``erase.retval`` (0 or -errno) first."""
    fcntl.ioctl(fd, UI_END_FF_ERASE, erase)


class QuietUInput(UInput):
    """A UInput that never opens its own event node (problem 2 above).

    Consequences: ``self.device`` is always None, so the UInput methods that
    rely on it (``capabilities()``) are unavailable.  Writing events
    (``write``/``syn``), reading feedback requests (``read``) and ``close``
    only use the uinput file descriptor and work normally.  Use
    :attr:`event_path` to learn which /dev/input/eventN the device received.
    """

    def _find_device(self, *_args):
        # Called from UInput.__init__ (with the fd as argument in python-evdev
        # 1.7 and 2.0).  Accept any arguments so other versions work as well.
        return None

    @property
    def event_path(self) -> str | None:
        """/dev/input/eventN of this virtual device, looked up through sysfs.

        UI_GET_SYSNAME returns the input device's sysfs name ("inputNN");
        the event node is listed in /sys/devices/virtual/input/inputNN/.
        Returns None if it cannot be determined (the result is only logged).
        """
        buf = bytearray(SYSNAME_LEN)
        try:
            fcntl.ioctl(self.fd, UI_GET_SYSNAME, buf, True)
        except OSError:
            return None
        sysname = buf.split(b"\0", 1)[0].decode()
        try:
            entries = os.listdir(f"/sys/devices/virtual/input/{sysname}")
        except OSError:
            return None
        events = [n for n in entries if n.startswith("event")]
        return f"/dev/input/{events[0]}" if events else None
