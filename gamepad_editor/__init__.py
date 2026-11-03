"""System-wide response curves for Xbox controllers on Linux.

Modules
-------
curves       Pure maths: deadzones, exponent and spline curves, lookup tables.
config       Profile data model, presets, file and socket locations, JSON I/O.
ipc          JSON-lines protocol between the daemon and the editor.
uinput_util  Workarounds for python-evdev's uinput rumble handling.
daemon       Grabs the controller, reshapes its input, relays rumble (asyncio).
editor       GTK4 / libadwaita curve editor.
__main__     Command line: ``python -m gamepad_editor daemon|editor``.

Dependency direction: curves <- config <- {daemon, editor}; ipc is shared by
daemon and editor; uinput_util is used only by daemon.  curves and config
import neither evdev nor GTK, so they can be tested anywhere.
"""
