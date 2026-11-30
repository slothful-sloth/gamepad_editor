"""Unit tests for controller enumeration (devices.py) and the saved selection
(config.py), against a fake sysfs tree.  No hardware, evdev or GTK is needed.
"""

import json

import pytest

from gamepad_editor import devices
from gamepad_editor.config import devices_path, load_default_devices, save_default_devices
from gamepad_editor.devices import ABS_X, ABS_Y, BTN_SOUTH, device_id, list_gamepads, parse_bitmap, read_info

HEX = devices.BITS_PER_LONG // 4


def bitmap(*bits: int) -> str:
    """Format bits the way the kernel prints a capability bitmap."""
    value = sum(1 << b for b in bits)
    if not value:
        return "0"
    words = []
    while value:
        words.append(f"{value & ((1 << devices.BITS_PER_LONG) - 1):x}")
        value >>= devices.BITS_PER_LONG
    return " ".join(reversed(words))


def add_node(root, node, name, *, keys=(), abs_axes=(), vendor=0x1234, product=0x5678,
             bustype=0x03, phys="usb-0000:00:14.0-1/input0", uniq=""):
    dev = root / node / "device"
    (dev / "id").mkdir(parents=True)
    (dev / "capabilities").mkdir()
    (dev / "name").write_text(name + "\n")
    (dev / "phys").write_text(phys + "\n")
    (dev / "uniq").write_text(uniq + "\n")
    (dev / "id" / "bustype").write_text(f"{bustype:04x}\n")
    (dev / "id" / "vendor").write_text(f"{vendor:04x}\n")
    (dev / "id" / "product").write_text(f"{product:04x}\n")
    (dev / "capabilities" / "key").write_text(bitmap(*keys) + "\n")
    (dev / "capabilities" / "abs").write_text(bitmap(*abs_axes) + "\n")


PAD_KEYS = (BTN_SOUTH, 0x131, 0x133, 0x134)
PAD_ABS = (ABS_X, ABS_Y, 0x03, 0x04, 0x02, 0x05, 0x10, 0x11)


# ---------------------------------------------------------------- bitmaps
def test_parse_bitmap_single_and_multi_word():
    assert parse_bitmap("0") == set()
    assert parse_bitmap("") == set()
    assert parse_bitmap("3") == {0, 1}
    assert parse_bitmap(bitmap(0, 1, BTN_SOUTH, 0x2C0)) == {0, 1, BTN_SOUTH, 0x2C0}


def test_parse_bitmap_pads_unpadded_words():
    # "1 0" is bit BITS_PER_LONG, not bit 4: every word is a full long.
    assert parse_bitmap("1 0") == {devices.BITS_PER_LONG}


def test_parse_bitmap_real_keyboard_line():
    # A real keyboard's key bitmap (64-bit kernel); KEY_ESC = 1, KEY_A = 30.
    if devices.BITS_PER_LONG != 64:
        pytest.skip("sample is from a 64-bit kernel")
    keys = parse_bitmap("1000000000007 ff9f207ac14057ff febeffdfffefffff fffffffffffffffe")
    assert {1, 30} <= keys and BTN_SOUTH not in keys


# ---------------------------------------------------------------- ids
def test_device_id_with_and_without_uniq():
    assert device_id(0x045E, 0x028E) == "045e:028e"
    assert device_id(0x054C, 0x0CE6, " AA:BB:cc:00:11:22 \n") == "054c:0ce6/AA:BB:cc:00:11:22"


# ---------------------------------------------------------------- enumeration
@pytest.fixture
def sysfs(tmp_path):
    root = tmp_path / "input"
    add_node(root, "event3", "Some Keyboard", keys=(1, 30, 57))
    add_node(root, "event12", "Wireless Controller", keys=PAD_KEYS, abs_axes=PAD_ABS,
             vendor=0x054C, product=0x0CE6, bustype=0x05, uniq="aa:bb:cc:dd:ee:ff")
    # A DualSense's motion sensors: axes but no buttons.
    add_node(root, "event13", "Wireless Controller Motion Sensors", abs_axes=(0, 1, 2, 3, 4, 5),
             vendor=0x054C, product=0x0CE6, bustype=0x05, uniq="aa:bb:cc:dd:ee:ff")
    add_node(root, "event7", "Xbox 360 Controller", keys=PAD_KEYS, abs_axes=PAD_ABS,
             vendor=0x045E, product=0x028E)
    # One of our own virtual pads.
    add_node(root, "event20", "Xbox 360 Controller (curved)", keys=PAD_KEYS, abs_axes=PAD_ABS,
             vendor=0x045E, product=0x028E, bustype=0x03, phys="gamepad-editor/usb-0000:00:14.0-1/input0")
    (root / "mouse0").mkdir()  # not an event node
    return root


def test_list_gamepads_finds_only_real_pads(sysfs):
    pads = list_gamepads(sysfs)
    assert [(p.name, p.path) for p in pads] == [
        ("Wireless Controller", "/dev/input/event12"),
        ("Xbox 360 Controller", "/dev/input/event7"),
    ]
    assert pads[0].id == "054c:0ce6/aa:bb:cc:dd:ee:ff"
    assert pads[0].bus_label == "Bluetooth"
    assert pads[1].id == "045e:028e"
    assert pads[1].bus_label == "USB"


def test_read_info_marks_virtual_pad(sysfs):
    info = read_info("/dev/input/event20", sysfs)
    assert info.is_virtual and not info.is_gamepad


def test_read_info_missing_node(sysfs, tmp_path):
    assert read_info("/dev/input/event99", sysfs) is None
    assert list_gamepads(tmp_path / "nonexistent") == []


# ---------------------------------------------------------------- saved selection
def test_default_devices_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert devices_path() == tmp_path / "gamepad-editor" / "devices.json"
    assert load_default_devices() == []
    entries = [{"id": "045e:028e", "name": "Xbox 360 Controller"}, {"id": "054c:0ce6/aa", "name": "DualSense"}]
    save_default_devices(entries)
    assert load_default_devices() == entries


def test_default_devices_tolerates_bad_files(tmp_path):
    path = tmp_path / "devices.json"
    path.write_text("{not json")
    assert load_default_devices(path) == []
    path.write_text(json.dumps([1, 2]))
    assert load_default_devices(path) == []
    path.write_text(json.dumps({"default": ["045e:028e", {"id": "045e:028e"}, {"name": "no id"}, 7,
                                           {"id": "054c:0ce6", "name": ""}]}))
    assert load_default_devices(path) == [
        {"id": "045e:028e", "name": "045e:028e"},
        {"id": "054c:0ce6", "name": "054c:0ce6"},
    ]
