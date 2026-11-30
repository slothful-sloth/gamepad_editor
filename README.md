# Gamepad Curves

System-wide response curves for game controllers on Linux, with a GTK4 editor.

```
Physical pad ──evdev (grabbed)──▶ curve daemon ──uinput──▶ "<name> (curved)" pad ──▶ games
                                     ▲   │
                                     │   └─ live stick telemetry ──▶ editor
                                     └───── curve updates (Unix socket) ◀─┘
```

The daemon grabs the controllers you choose exclusively, reshapes the sticks
and triggers, and re-emits everything on a virtual controller with the same
vendor/product IDs. To every game, emulator, Wine or Proton title, that
virtual controller is just the original pad. Buttons, the D-pad and rumble pass straight through.

## Requirements

- Python 3.11 or newer, python-evdev 1.7 or newer, GTK 4.10 or newer,
  libadwaita 1.5 or newer, and PyGObject with cairo support.
- Write access to `/dev/uinput` for your user (see
  [Checking /dev/uinput access](#checking-devuinput-access)).
- systemd (for the background service) and a graphical session for the editor.
  X11 and Wayland both work.

### Arch Linux / CachyOS

```sh
sudo pacman -S --needed python-evdev python-gobject gtk4 libadwaita python-cairo
sudo pacman -S --needed steam-devices    # optional: grants /dev/uinput access; needs the multilib repository
```

### Linux Mint 22.x / Ubuntu 24.04

Linux Mint 22.2 is based on Ubuntu 24.04 and ships python-evdev 1.7.0,
libadwaita 1.5 and Python 3.12, which meet the requirements.

1. Install the dependencies:

   ```sh
   sudo apt install python3-evdev python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1
   ```

   `python3-gi-cairo` is easy to miss. Without it, the editor opens, but the
   curve plot cannot draw. On Arch-based systems this support is part of
   `python-gobject`.

2. Check `/dev/uinput` access (next section). If you use Steam, it is usually
   already granted.

3. Continue with [Install](#install).

Differences from the GNOME/CachyOS setup:

- The editor is a libadwaita app, so it uses GNOME's Adwaita style rather
  than the Mint theme.
- libadwaita 1.5 cannot read the desktop accent colour, so the curve is drawn
  in blue.
- Everything else behaves the same. The daemon works below the display
  server, so it does not matter whether Cinnamon runs on X11 or Wayland.

### Checking /dev/uinput access

The daemon creates the virtual controller through `/dev/uinput`. Check that
your user may write to it:

```sh
getfacl /dev/uinput
```

You need a line `user:<your user name>:rw-`. If it is missing, the daemon
exits with "/dev/uinput is not writable". Fix it in one of two ways:

- Install the `steam-devices` package, which contains the rule below along
  with rules for many controllers.
- Or add only the rule this project needs:

  ```sh
  echo 'KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput"' \
    | sudo tee /etc/udev/rules.d/60-gamepad-editor-uinput.rules
  sudo udevadm control --reload
  sudo udevadm trigger --name-match=uinput
  ```

`TAG+="uaccess"` gives the user logged in at the local seat access to the
device, which is the same mechanism the system uses for gamepads.
If `getfacl` still shows no user entry, log out and back in.

## Install

```sh
./install.sh                                  # user service + app launcher, under $HOME only
systemctl --user enable --now gamepad-curve   # start now and at every login
```

Then open **Gamepad Curves** from the app grid, or run
`python3 -m gamepad_editor editor` from this directory. On first start the
editor asks which controllers to reshape (see
[Choosing controllers](#choosing-controllers)); until you choose, the daemon
leaves every controller alone.

### Choosing controllers

The **Choose Controllers** screen lists every connected gamepad, wired or
Bluetooth, with its bus, ID and event node. Tick the controllers the daemon
should take over and press **Use**; it releases the others at once.

- **Set as default** also saves the choice to
  `~/.config/gamepad-editor/devices.json`, so the daemon takes these
  controllers over every time it starts. Without the tick, the choice lasts
  until the daemon restarts (for example at the next login).
- The screen opens by itself when the editor starts and no default
  controller is connected. Open it at any time from the main menu (☰ →
  **Choose Controllers…**), for example to add a second controller, or with
  the **Choose…** button in the banner.
- New controllers appear in the list within a second of being connected.
  Default controllers that are switched off are listed as *Not connected*, so
  you can untick them.

Controllers are identified by USB vendor and product ID, plus the unique ID
the driver reports, if any (usually the Bluetooth address). Two identical
controllers without a unique ID, for example two wired Xbox pads, share one
entry and are selected together.

A gamepad is any input device with a south face button (A / ✕) and a left
stick. The sticks and triggers are mapped as on an Xbox pad (see
`detect_layout()` in `daemon.py`); DualShock 4, DualSense and most XInput
pads use that layout. On a pad that maps its axes differently, a curve may
end up on the wrong stick or trigger.

**Upgrading from an earlier version:** earlier versions took over every
Xbox pad automatically. Now no controller is taken over until you choose
one, so open the editor once and save your pad as the default.

### Steam

Turn off **Steam → Settings → Controller → Enable Steam Input for Xbox
controllers**. Steam reads the controller's raw HID node directly, which
bypasses the grab, so with Steam Input enabled, Steam games receive the
uncurved input. For other controllers, turn off Steam Input for that kind of
controller on the same settings page.

### If a game shows two controllers

SDL can open a Bluetooth controller through its own HID driver (hidraw), next
to the curved evdev pad. Start that game with `SDL_JOYSTICK_HIDAPI=0`
(Steam: *Properties → Launch options*: `SDL_JOYSTICK_HIDAPI=0 %command%`).

## Uninstall

```sh
./uninstall.sh            # stop and disable the service, remove the launcher
./uninstall.sh --purge    # the same, and also delete saved curve profiles
```

The script stops the daemon. That releases the controller and removes the
virtual pad, so games see the controller directly again. It then removes
`~/.config/systemd/user/gamepad-curve.service` and
`~/.local/share/applications/gamepad-curves.desktop`. Running it more than once
is harmless. Your profiles in `~/.config/gamepad-editor/` are kept unless you
pass `--purge`. The project directory is not touched; delete it yourself if
you no longer want the code.

Afterwards, turn **Enable Steam Input for Xbox controllers** back on in Steam
if you turned it off for this tool.

To pause the curves temporarily without uninstalling, stop the service
instead:

```sh
systemctl --user stop gamepad-curve      # controller returns to normal input
systemctl --user start gamepad-curve     # curves active again
```

## How the curve is applied

For each stick, the daemon normalises the raw values to −1…1 using the
device's own axis range. USB `xpad` reports −32768…32767; Bluetooth reports
0…65535. The stick is processed **radially**: the curve reshapes the distance
from the centre and keeps the direction, so diagonals behave the same as
cardinal directions.

```
distance r ─▶ inner deadzone ─▶ outer deadzone ─▶ rescale 0…1 ─▶ curve f ─▶ anti-deadzone ─▶ output
```

| Setting | Effect |
|---|---|
| **Exponent** k | f(t) = tᵏ. k = 2 gives 25 % output at half travel (finer aim); k < 1 is quicker off-centre. |
| **Custom points** | 2–8 points joined by a monotone cubic spline (PCHIP), so more travel never gives less output. |
| **Inner deadzone** | Travel around the centre that outputs zero (hides stick drift). |
| **Outer deadzone** | Travel at the edge that already counts as 100 %. |
| **Anti-deadzone** | Minimum output once outside the deadzone, to cancel a game's own deadzone. |

Triggers use the same pipeline in one dimension.

Profiles are stored in `~/.config/gamepad-editor/config.json`. The daemon
reloads the file within about 1 s when it changes, so you can also edit it by
hand.

## Editor

- Drag the handle (exponent mode) or the points (custom mode) to shape the curve.
- Custom mode: double-click to add a point, right-click a point to remove it.
- The small dot with crosshairs shows where your stick currently sits on the curve; the circle
  view shows raw (hollow) against curved (filled) stick position.
- Changes are previewed live. **Save** (Ctrl+S) writes the file. Closing
  without saving restores the saved profile.

## Command line

```sh
python3 -m gamepad_editor daemon [-v] [--device /dev/input/eventN] [--no-autodetect]
python3 -m gamepad_editor editor
journalctl --user -u gamepad-curve -f      # daemon log
```

The daemon takes over the controllers chosen in the editor. `--device` also
takes over the given event node, whether it was chosen or not;
`--no-autodetect` ignores the chosen controllers and takes over only the
`--device` paths.

## Development tooling

### There is no build step

The project is plain Python and runs directly from the source tree with
`python3 -m gamepad_editor …`. Nothing is compiled or generated:

- the GTK interface is built in code, with no `.ui` files, GResources or
  Meson;
- no wheel or distribution package is built;
- `install.sh` only copies two small files into your home directory.

`pyproject.toml` holds project metadata and the pytest settings; it does not
declare dependencies, because they come from the distribution (see
[Requirements](#requirements)). Installing PyGObject from PyPI instead means
building it from source, which needs a C compiler and the GLib/GObject
development headers. The distribution packages avoid that.

### Tools

| Tool | Needed for | Arch / CachyOS | Mint 22 / Ubuntu 24.04 |
|---|---|---|---|
| Python 3.11+ and the runtime packages | running anything | see [Requirements](#requirements) | see [Requirements](#requirements) |
| pytest 7.0+ | running the tests | `python-pytest` | `python3-pytest` (7.4.4) |
| Bash, sed, systemd (`systemctl --user`) | `install.sh`, `uninstall.sh` | preinstalled | preinstalled |
| git | version control | `git` | `git` |
| desktop-file-validate, systemd-analyze | optional: checking `contrib/` files after editing them | `desktop-file-utils`, systemd | `desktop-file-utils`, systemd |
| uv | optional: an isolated test environment | `uv` | not packaged; see [docs.astral.sh/uv](https://docs.astral.sh/uv/) |

No code formatter or linter is configured.

### Running the tests

Run the tests from the project directory:

```sh
# Option 1: distribution pytest
sudo apt install python3-pytest          # Mint / Ubuntu
sudo pacman -S --needed python-pytest    # Arch / CachyOS
python3 -m pytest

# Option 2: a virtual environment that still sees the distribution packages
python3 -m venv --system-site-packages .venv    # Mint / Ubuntu: needs python3-venv
.venv/bin/pip install pytest
.venv/bin/python -m pytest
```

The virtual environment must use `--system-site-packages`. Otherwise it cannot
see python-evdev and PyGObject, and the integration tests are skipped.
`.venv/` is already listed in `.gitignore`.

What the tests need:

- **`tests/test_curves.py`** (25 tests) and **`tests/test_devices.py`**
  (9 tests, against a fake sysfs tree) need only Python, so they run
  anywhere, including CI containers.
- **`tests/test_daemon_integration.py`** (5 tests) creates a real virtual
  device, so it needs:
  - write access to `/dev/uinput`;
  - read access to the new `/dev/input/event*` nodes.

  Both are granted through `uaccess` to the user logged in at the local seat.
  Run these tests in a local desktop session, not over SSH or in a container.
  Without `/dev/uinput` access they are skipped.

The integration tests create a fake Xbox-layout pad through uinput and run a
separate daemon with `--no-autodetect`. They therefore work alongside an
installed daemon and never touch a real controller. They check:

- the reshaped output;
- button and hat pass-through;
- the exclusive grab;
- rumble relay;
- live profile changes over the socket;
- taking over the saved default controller, and releasing and re-taking it
  when the selection changes over the socket. This test runs the daemon
  without `--no-autodetect`, but its saved selection contains only the fake
  pad's ID, so real controllers are still left alone.

A virtual pad named "Test Fake Curve Pad" briefly appears while they run.

## Developer guide

### Layout

```
gamepad_editor/
  curves.py       pure maths: normalisation, deadzones, exponent and PCHIP curves, lookup tables
  config.py       Profile / AxisProfile data model, presets, file and socket paths, JSON load/save
  devices.py      finds gamepads through sysfs without opening event nodes; stable controller IDs
  ipc.py          JSON-lines protocol between daemon and editor (message reference in the docstring)
  uinput_util.py  rumble ioctls and QuietUInput (python-evdev workarounds, see below)
  daemon.py       asyncio daemon: controller selection, hotplug, grab, reshape, rumble relay, IPC server
  editor.py       GTK4 / libadwaita editor and controller chooser
  __main__.py     command line
tests/
  test_curves.py              maths, presets, config round trip (no hardware needed)
  test_devices.py             gamepad enumeration on a fake sysfs tree, saved selection (no hardware needed)
  test_daemon_integration.py  end-to-end with a fake uinput pad (needs /dev/uinput access)
contrib/          systemd user unit and desktop file templates (@PROJECT_DIR@ is filled in by install.sh)
install.sh, uninstall.sh
```

Every module starts with a docstring that explains its role, and the
non-obvious decisions are commented where they are made. Recommended reading
order: `curves.py`, `config.py`, `devices.py`, `ipc.py`, `daemon.py`, `editor.py`.

### Design rules

- **One curve implementation.** The daemon and the editor both use
  `curves.ResponseCurve`, so the plot always shows exactly what the daemon
  applies. Change curve behaviour only in `curves.py`.
- **The daemon is single-threaded and must never block.** Everything runs in
  one asyncio loop. A game uploading a rumble effect waits for that loop to
  answer, so a blocking call stalls the game too.
- **Never open your own virtual pad's event node** from the daemon, not even
  briefly. See the python-evdev notes below.
- **Configuration loading never fails.** Bad or missing values are clamped or
  replaced with defaults (`AxisProfile.validate`), so a hand-edited file
  cannot stop the daemon.
- **Protocol changes are additive.** Both sides ignore unknown message types
  and keys (see `ipc.py`).

### Common changes

| Change | Where |
|---|---|
| Add a preset | `PRESETS` in `config.py`. The editor and the preset test pick it up automatically. |
| List another kind of controller in the chooser | `InputInfo.is_gamepad` in `devices.py`. If its axes differ, also change `detect_layout()` in `daemon.py`. |
| New curve setting | Add a field to `AxisProfile` (with clamping in `validate()`), use it in `ResponseCurve`, and add a row in `AxisPage`. Old config files keep working because missing keys take the default. |
| New message | Document it in `ipc.py`. Handle it in `Daemon.handle_message` and `EditorWindow._on_message`. |

### Running from the source tree

```sh
python3 -m gamepad_editor daemon -v      # stop the installed service first: systemctl --user stop gamepad-curve
python3 -m gamepad_editor editor
```

Only one daemon can run per user. A second one exits with "another
gamepad-editor daemon is already running". The editor is single-instance, so
starting it again raises the open window.

## Notes on python-evdev

`gamepad_editor/uinput_util.py` works around two problems. Both exist in
python-evdev 1.7.0 (Ubuntu 24.04 / Mint 22) and in 2.0.0 (Arch / CachyOS):

1. `UInput.begin_upload()` and `begin_erase()` store the request number in a
   field named `effect_id` instead of `request_id`. The kernel therefore
   rejects every rumble request from a game with EINVAL. The module issues
   the uinput ioctls directly.
2. `UInput()` opens its own new event node. If a game uploads a rumble effect
   at that moment, both sides wait on the same kernel lock until the kernel's
   30 s timeout. `QuietUInput` never opens the node, and the daemon recognises
   its own pads from sysfs.
