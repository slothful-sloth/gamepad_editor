"""Command-line entry point.

    python -m gamepad_editor daemon [--device /dev/input/eventN] [--no-autodetect] [-v]
    python -m gamepad_editor editor

The daemon and the editor are separate processes that talk over a Unix
socket (see ipc.py), so either can be restarted independently.  Modules are
imported lazily: the daemon never loads GTK, and the editor never loads
python-evdev.
"""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gamepad_editor", description="Gamepad response-curve editor")
    sub = parser.add_subparsers(dest="command", required=True)

    d = sub.add_parser("daemon", help="grab the chosen controllers and apply response curves")
    d.add_argument(
        "--device",
        action="append",
        default=[],
        metavar="PATH",
        help="also take over this event device even if it is not a chosen controller (repeatable)",
    )
    d.add_argument(
        "--no-autodetect",
        action="store_true",
        help="ignore the chosen controllers; only take over the devices given with --device",
    )
    d.add_argument("-v", "--verbose", action="store_true", help="debug logging")

    sub.add_parser("editor", help="open the graphical curve editor")

    args = parser.parse_args(argv)
    if args.command == "daemon":
        from . import daemon

        daemon.main(args.device, args.verbose, autodetect=not args.no_autodetect)
    else:
        from . import editor

        return editor.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
