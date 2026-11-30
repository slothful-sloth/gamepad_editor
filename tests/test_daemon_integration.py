"""End-to-end test of the daemon with a fake Xbox-layout pad created via uinput.

Roles, each in its own process where blocking matters:
  * fake   - this process: stands in for the physical controller.  A thread
             services rumble uploads to it, as a kernel driver would.
  * daemon - subprocess: ``python -m gamepad_editor daemon --device <fake>
             --no-autodetect`` (never touches real controllers).  The
             selection test instead saves a devices.json that selects only
             the fake pad's ID, which equally keeps real controllers out.
  * game   - subprocess for rumble: python-evdev's upload_effect() holds the
             GIL during its blocking ioctl, so it must not share a process
             with the fake driver thread.

Skipped automatically when /dev/uinput is not writable.
"""

import json
import os
import select
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

evdev = pytest.importorskip("evdev")
from evdev import AbsInfo, InputDevice, UInput  # noqa: E402
from evdev import ecodes as e  # noqa: E402

from gamepad_editor import uinput_util  # noqa: E402
from gamepad_editor.config import AxisProfile, Profile, save_default_devices, save_profile  # noqa: E402
from gamepad_editor.devices import device_id  # noqa: E402

pytestmark = pytest.mark.skipif(not os.access("/dev/uinput", os.W_OK), reason="/dev/uinput not writable")

ROOT = Path(__file__).resolve().parents[1]
# A non-Microsoft vendor ID and no "Xbox" in the name, so an installed daemon
# running on this machine does not take over the fake pad.
FAKE_NAME = "Test Fake Curve Pad"
FAKE_VENDOR, FAKE_PRODUCT = 0x1209, 0x0001  # pid.codes test IDs
STICK = AbsInfo(value=0, min=-32768, max=32767, fuzz=16, flat=128, resolution=0)
TRIGGER = AbsInfo(value=0, min=0, max=1023, fuzz=0, flat=0, resolution=0)
HAT = AbsInfo(value=0, min=-1, max=1, fuzz=0, flat=0, resolution=0)

GAME_SCRIPT = """
import sys, time
from evdev import InputDevice, ff, ecodes as e
d = InputDevice(sys.argv[1])
eff = ff.Effect(e.FF_RUMBLE, -1, 0, ff.Trigger(0, 0), ff.Replay(200, 0),
                ff.EffectType(ff_rumble_effect=ff.Rumble(strong_magnitude=0xC000, weak_magnitude=0x4000)))
eid = d.upload_effect(eff)
d.write(e.EV_FF, eid, 1)
time.sleep(0.2)
d.erase_effect(eid)
print("ok", eid)
"""


def make_fake_pad() -> UInput:
    caps = {
        e.EV_KEY: [e.BTN_SOUTH, e.BTN_EAST, e.BTN_NORTH, e.BTN_WEST, e.BTN_TL, e.BTN_TR,
                   e.BTN_SELECT, e.BTN_START, e.BTN_MODE, e.BTN_THUMBL, e.BTN_THUMBR],
        e.EV_ABS: [(e.ABS_X, STICK), (e.ABS_Y, STICK), (e.ABS_RX, STICK), (e.ABS_RY, STICK),
                   (e.ABS_Z, TRIGGER), (e.ABS_RZ, TRIGGER), (e.ABS_HAT0X, HAT), (e.ABS_HAT0Y, HAT)],
        e.EV_FF: [e.FF_RUMBLE, e.FF_PERIODIC, e.FF_SQUARE, e.FF_TRIANGLE, e.FF_SINE, e.FF_GAIN],
    }
    return UInput(caps, name=FAKE_NAME, vendor=FAKE_VENDOR, product=FAKE_PRODUCT,
                  version=0x0114, bustype=e.BUS_USB, phys="test-fake-xbox/input0", max_effects=16)


class FakeDriver(threading.Thread):
    """Services rumble uploads arriving at the fake pad, like a kernel driver."""

    def __init__(self, fake: UInput):
        super().__init__(daemon=True)
        self.fake = fake
        self.uploads: list[int] = []
        self.erases = 0
        self.plays: list[tuple[int, int]] = []
        self.running = True

    def run(self):
        while self.running:
            r, _, _ = select.select([self.fake.fd], [], [], 0.05)
            if not r:
                continue
            try:
                events = list(self.fake.read())
            except BlockingIOError:
                continue
            for ev in events:
                if ev.type == e.EV_UINPUT and ev.code == e.UI_FF_UPLOAD:
                    up = uinput_util.begin_upload(self.fake.fd, ev.value)
                    self.uploads.append(up.effect.type)
                    up.retval = 0
                    uinput_util.end_upload(self.fake.fd, up)
                elif ev.type == e.EV_UINPUT and ev.code == e.UI_FF_ERASE:
                    er = uinput_util.begin_erase(self.fake.fd, ev.value)
                    self.erases += 1
                    er.retval = 0
                    uinput_util.end_erase(self.fake.fd, er)
                elif ev.type == e.EV_FF and ev.code != e.FF_GAIN:
                    self.plays.append((ev.code, ev.value))


def read_abs(dev: InputDevice, timeout=1.0) -> dict[int, int]:
    """Collect EV_ABS values until the stream goes quiet."""
    values: dict[int, int] = {}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r, _, _ = select.select([dev.fd], [], [], 0.15)
        if not r:
            if values:
                break
            continue
        for ev in dev.read():
            if ev.type == e.EV_ABS:
                values[ev.code] = ev.value
    return values


def find_device(name: str, timeout=5.0) -> InputDevice:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for path in evdev.list_devices():
            try:
                dev = InputDevice(path)
            except OSError:
                continue
            if dev.name == name:
                return dev
            dev.close()
        time.sleep(0.1)
    pytest.fail(f"device {name!r} did not appear")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path), PYTHONPATH=str(ROOT))
    profile = Profile()
    profile.left_stick = AxisProfile(mode="exponent", exponent=2.0)  # no deadzone
    profile.right_trigger = AxisProfile(mode="exponent", exponent=2.0)
    save_profile(profile)

    fake = make_fake_pad()
    driver = FakeDriver(fake)
    driver.start()
    time.sleep(0.3)  # let udev apply permissions to the new node
    proc = subprocess.Popen(
        [sys.executable, "-m", "gamepad_editor", "daemon", "--device", fake.device.path, "--no-autodetect", "-v"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        virtual = find_device(FAKE_NAME + " (curved)")
        yield fake, driver, virtual, env, tmp_path
        virtual.close()
    finally:
        proc.terminate()
        out, _ = proc.communicate(timeout=5)
        print(out)
        driver.running = False
        driver.join(timeout=2)
        fake.close()
        assert proc.returncode == 0, out


def test_virtual_pad_identity(setup):
    _, _, virtual, _, _ = setup
    assert virtual.info.vendor == FAKE_VENDOR and virtual.info.product == FAKE_PRODUCT
    assert virtual.absinfo(e.ABS_X).fuzz == 0 and virtual.absinfo(e.ABS_X).flat == 0
    assert virtual.absinfo(e.ABS_HAT0X).max == 1
    assert e.EV_FF in virtual.capabilities()
    # The daemon recognises its own pad from sysfs, without opening it.
    from gamepad_editor.daemon import VIRTUAL_PHYS_PREFIX, sysfs_phys
    assert sysfs_phys(virtual.path).startswith(VIRTUAL_PHYS_PREFIX)


def test_reshape_passthrough_and_grab(setup):
    fake, _, virtual, _, _ = setup
    physical_reader = InputDevice(fake.device.path)
    read_abs(virtual, timeout=0.3)  # drain the initial state

    # Half-way right on the left stick: k = 2 gives a quarter.
    fake.write(e.EV_ABS, e.ABS_X, 16384)
    fake.write(e.EV_ABS, e.ABS_RZ, 512)
    fake.syn()
    out = read_abs(virtual)
    assert out[e.ABS_X] == pytest.approx(32767 * 0.25, abs=40)
    assert out[e.ABS_RZ] == pytest.approx(1023 * 0.25, abs=3)

    # Right stick has the default 8 % radial deadzone.
    fake.write(e.EV_ABS, e.ABS_RX, 2000)
    fake.syn()
    assert read_abs(virtual, timeout=0.4).get(e.ABS_RX, 0) == 0

    # The D-pad hat and buttons pass through unchanged.
    fake.write(e.EV_ABS, e.ABS_HAT0X, 1)
    fake.write(e.EV_KEY, e.BTN_SOUTH, 1)
    fake.syn()
    got = []
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline and len(got) < 2:
        if select.select([virtual.fd], [], [], 0.1)[0]:
            got += [(ev.type, ev.code, ev.value) for ev in virtual.read() if ev.type != e.EV_SYN]
    assert (e.EV_ABS, e.ABS_HAT0X, 1) in got
    assert (e.EV_KEY, e.BTN_SOUTH, 1) in got

    # The grab hides the physical pad from other readers.
    assert not select.select([physical_reader.fd], [], [], 0.2)[0], "physical pad is not grabbed"
    physical_reader.close()


def test_rumble_is_relayed(setup):
    _, driver, virtual, env, _ = setup
    res = subprocess.run([sys.executable, "-c", GAME_SCRIPT, virtual.path],
                         env=env, capture_output=True, text=True, timeout=20)
    assert res.returncode == 0, res.stderr
    assert e.FF_RUMBLE in driver.uploads
    assert any(v == 1 for _, v in driver.plays)
    assert driver.erases >= 1


def test_live_profile_over_socket(setup):
    fake, _, virtual, _, tmp_path = setup
    sock = socket.socket(socket.AF_UNIX)
    sock.connect(str(tmp_path / "gamepad-editor.sock"))
    sock.settimeout(3)
    f = sock.makefile("rwb")
    state = json.loads(f.readline())
    assert state["type"] == "state"
    assert state["controllers"][0]["name"] == FAKE_NAME

    read_abs(virtual, timeout=0.3)
    fake.write(e.EV_ABS, e.ABS_X, 16384)
    fake.syn()
    assert read_abs(virtual)[e.ABS_X] == pytest.approx(32767 * 0.25, abs=40)

    # Switch the left stick to linear while the stick is held: the virtual
    # pad updates immediately, without new physical input.
    profile = Profile.from_dict(state["profile"])
    profile.left_stick = AxisProfile(mode="exponent", exponent=1.0)
    f.write(json.dumps({"type": "set_profile", "profile": profile.to_dict(), "saved": False}).encode() + b"\n")
    f.flush()
    assert read_abs(virtual)[e.ABS_X] == pytest.approx(16384, abs=40)

    # Telemetry reports the stick position.
    fake.write(e.EV_ABS, e.ABS_X, 24576)
    fake.syn()
    deadline = time.monotonic() + 2
    telemetry = None
    while time.monotonic() < deadline:
        msg = json.loads(f.readline())
        if msg["type"] == "telemetry" and msg["data"].get("left_stick", {}).get("in", [0])[0] > 0.7:
            telemetry = msg["data"]["left_stick"]
            break
    assert telemetry, "no telemetry for the held stick"
    assert telemetry["in"][0] == pytest.approx(0.75, abs=0.01)
    assert telemetry["out"][0] == pytest.approx(0.75, abs=0.01)  # linear now

    # Closing the editor without saving restores the saved (k = 2) curve.
    read_abs(virtual, timeout=0.3)
    f.close()
    sock.close()
    assert read_abs(virtual)[e.ABS_X] == pytest.approx(32767 * 0.5625, abs=40)


def wait_for(predicate, timeout=5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def device_present(name: str) -> bool:
    """Whether an input device of this name exists, checked through sysfs
    (opening a virtual pad's node is what the daemon avoids, too)."""
    return any(p.read_text().strip() == name for p in Path("/sys/class/input").glob("event*/device/name"))


def next_state(f) -> dict:
    """Skip telemetry and return the next "state" message."""
    while True:
        msg = json.loads(f.readline())
        if msg["type"] == "state":
            return msg


def test_selection_saved_and_over_socket(tmp_path, monkeypatch):
    """Without --no-autodetect the daemon takes over exactly the chosen IDs."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    env = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path), PYTHONPATH=str(ROOT))
    fake_id = device_id(FAKE_VENDOR, FAKE_PRODUCT)
    save_default_devices([{"id": fake_id, "name": FAKE_NAME}])
    virtual_name = FAKE_NAME + " (curved)"

    fake = make_fake_pad()
    time.sleep(0.3)  # let udev apply permissions to the new node
    proc = subprocess.Popen(
        [sys.executable, "-m", "gamepad_editor", "daemon", "-v"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        assert wait_for(lambda: device_present(virtual_name)), "saved default was not taken over"

        sock = socket.socket(socket.AF_UNIX)
        assert wait_for(lambda: (tmp_path / "gamepad-editor.sock").exists())
        sock.connect(str(tmp_path / "gamepad-editor.sock"))
        sock.settimeout(3)
        f = sock.makefile("rwb")
        state = next_state(f)
        assert state["selection"] == [fake_id]
        assert [c["id"] for c in state["controllers"]] == [fake_id]

        def select(ids):
            f.write(json.dumps({"type": "select_devices", "devices": ids}).encode() + b"\n")
            f.flush()

        # Deselecting releases the pad and removes its virtual twin.
        select([])
        state = next_state(f)
        while state["controllers"]:
            state = next_state(f)
        assert state["selection"] == []
        assert wait_for(lambda: not device_present(virtual_name)), "virtual pad was not removed"

        # Selecting it again takes it over again.
        select([fake_id])
        assert wait_for(lambda: device_present(virtual_name)), "pad was not taken over again"
        state = next_state(f)
        while not state["controllers"]:
            state = next_state(f)
        assert state["selection"] == [fake_id]
        f.close()
        sock.close()
    finally:
        proc.terminate()
        out, _ = proc.communicate(timeout=5)
        print(out)
        fake.close()
    assert proc.returncode == 0, out
