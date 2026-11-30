"""Profile data model, built-in presets, file locations and JSON persistence.

A *profile* holds one :class:`AxisProfile` per axis group (left stick, right
stick, left trigger, right trigger).  It is stored as JSON at
``$XDG_CONFIG_HOME/gamepad-editor/config.json``, normally
``~/.config/gamepad-editor/config.json``::

    {
      "left_stick": {
        "mode": "exponent",          # "exponent" or "points"
        "exponent": 2.0,             # used when mode == "exponent"
        "points": [[0, 0], [0.5, 0.3], [1, 1]],   # used when mode == "points"
        "inner_deadzone": 0.08,      # fractions of full travel
        "outer_deadzone": 0.0,
        "anti_deadzone": 0.0
      },
      "right_stick": { ... }, "left_trigger": { ... }, "right_trigger": { ... }
    }

Who reads and writes the file
-----------------------------
* The editor writes it (Save) and reads it (startup, Revert).
* The daemon only reads it: at startup, whenever its modification time
  changes (polled every second, so hand edits apply too), and when an editor
  disconnects with unsaved live changes.

Controller selection
--------------------
``devices.json`` in the same directory lists the controllers the daemon
takes over by default (see devices.py for the ID format)::

    {"default": [{"id": "045e:0b13/ac:8e:bd:00:00:01", "name": "Xbox Wireless Controller"}]}

The editor writes it when "Set as default" is ticked in the controller
chooser; the daemon reads it at startup and whenever it changes.  The name
is only for display, so the chooser can show a default that is unplugged.
Without the file no controller is taken over until one is chosen.

Robustness rules
----------------
Loading never raises: a missing or unreadable file yields the defaults, and
every value is clamped into range by :meth:`AxisProfile.validate`.  Unknown
keys are ignored, so older code can read files written by newer code.
Saving is atomic (write to a temporary file, then rename) so a crash can
never leave a truncated file for the daemon to read.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .curves import sanitize_points

#: Axis group identifiers, in the order the editor shows them.  These names
#: are used as JSON keys, IPC keys and editor page names.
AXIS_GROUPS = ("left_stick", "right_stick", "left_trigger", "right_trigger")

GROUP_LABELS = {
    "left_stick": "Left stick",
    "right_stick": "Right stick",
    "left_trigger": "Left trigger",
    "right_trigger": "Right trigger",
}


def config_path() -> Path:
    """Location of the profile file (honours ``XDG_CONFIG_HOME``).

    Evaluated on every call rather than once at import time, so tests can
    redirect it by setting the environment variable.
    """
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "gamepad-editor" / "config.json"


def devices_path() -> Path:
    """Location of the default controller selection (next to config.json)."""
    return config_path().with_name("devices.json")


def socket_path() -> Path:
    """Unix socket the daemon listens on and the editor connects to.

    ``$XDG_RUNTIME_DIR`` is a per-user tmpfs (``/run/user/<uid>``), cleared
    at logout and readable only by the user.
    """
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / "gamepad-editor.sock"


@dataclass
class AxisProfile:
    """Curve settings for one stick or trigger.

    The field names map one-to-one onto :class:`gamepad_editor.curves.ResponseCurve`
    arguments; see that class for what each setting does.  Both ``exponent``
    and ``points`` are always stored, so switching ``mode`` back and forth in
    the editor does not lose the other setting.
    """

    mode: str = "exponent"  # "exponent" or "points"
    exponent: float = 1.0
    points: list[list[float]] = field(default_factory=lambda: [[0.0, 0.0], [0.5, 0.5], [1.0, 1.0]])
    inner_deadzone: float = 0.0
    outer_deadzone: float = 0.0
    anti_deadzone: float = 0.0

    @classmethod
    def from_dict(cls, d: dict) -> "AxisProfile":
        """Build from a JSON object; unknown keys are ignored, values validated."""
        known = {f.name for f in fields(cls)}
        p = cls(**{k: v for k, v in d.items() if k in known})
        p.validate()
        return p

    def validate(self) -> None:
        """Clamp every field into its legal range, in place.

        The limits mirror those in ResponseCurve; keeping the stored values
        valid as well means the editor's widgets always show what the daemon
        actually applies.
        """
        if self.mode not in ("exponent", "points"):
            self.mode = "exponent"
        self.exponent = max(0.05, min(10.0, float(self.exponent)))
        self.points = [list(p) for p in sanitize_points(self.points)]
        self.inner_deadzone = max(0.0, min(0.9, float(self.inner_deadzone)))
        self.outer_deadzone = max(0.0, min(0.9 - self.inner_deadzone, float(self.outer_deadzone)))
        self.anti_deadzone = max(0.0, min(0.9, float(self.anti_deadzone)))


@dataclass
class Profile:
    """A complete profile: one AxisProfile per axis group.

    Defaults: linear curves everywhere, with an 8 % inner deadzone on both
    sticks to hide the small drift most sticks have at rest.
    """

    left_stick: AxisProfile = field(default_factory=lambda: AxisProfile(inner_deadzone=0.08))
    right_stick: AxisProfile = field(default_factory=lambda: AxisProfile(inner_deadzone=0.08))
    left_trigger: AxisProfile = field(default_factory=AxisProfile)
    right_trigger: AxisProfile = field(default_factory=AxisProfile)

    def to_dict(self) -> dict:
        """JSON-ready representation (also used to compare profiles for equality)."""
        return {g: asdict(getattr(self, g)) for g in AXIS_GROUPS}

    @classmethod
    def from_dict(cls, d: dict) -> "Profile":
        """Build from a JSON object; missing or malformed groups keep their defaults."""
        p = cls()
        for g in AXIS_GROUPS:
            if isinstance(d.get(g), dict):
                setattr(p, g, AxisProfile.from_dict(d[g]))
        return p


#: Built-in presets offered in the editor.  Each applies to one stick or
#: trigger and replaces only the curve; the editor keeps the current
#: deadzone settings.  Add a preset by adding an entry here; the editor's
#: preset list and the preset unit test pick it up automatically.
PRESETS: dict[str, dict] = {
    "Linear": {"mode": "exponent", "exponent": 1.0},
    "Precision (k = 2)": {"mode": "exponent", "exponent": 2.0},
    "Strong precision (k = 3)": {"mode": "exponent", "exponent": 3.0},
    "Responsive (k = 0.6)": {"mode": "exponent", "exponent": 0.6},
    "S-curve": {"mode": "points", "points": [[0, 0], [0.3, 0.12], [0.7, 0.88], [1, 1]]},
    "Slow centre, fast edge": {"mode": "points", "points": [[0, 0], [0.5, 0.2], [0.8, 0.5], [1, 1]]},
}


def load_profile(path: Path | None = None) -> Profile:
    """Read a profile; never raises.  Falls back to defaults on any problem."""
    path = path or config_path()
    try:
        with open(path, encoding="utf-8") as f:
            return Profile.from_dict(json.load(f))
    except FileNotFoundError:
        return Profile()
    except (OSError, ValueError, TypeError) as e:
        # ValueError covers malformed JSON; TypeError covers a valid JSON
        # document of the wrong shape (for example a list at the top level).
        print(f"gamepad-editor: cannot read {path}: {e}; using defaults")
        return Profile()


def _write_json_atomic(data, path: Path) -> None:
    """Write JSON atomically (temporary file in the same directory + rename).

    ``os.replace`` is atomic on the same filesystem, so a reader such as the
    daemon sees either the old file or the new one, never a partial write.
    Raises OSError if the directory is not writable.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def save_profile(profile: Profile, path: Path | None = None) -> None:
    """Write a profile atomically.  Raises OSError if the directory is not
    writable; the editor reports that to the user.
    """
    _write_json_atomic(profile.to_dict(), path or config_path())


def load_default_devices(path: Path | None = None) -> list[dict]:
    """Read the default controller selection; never raises.

    Returns ``[{"id": str, "name": str}, ...]`` without duplicates.  A
    missing or malformed file gives an empty list.  Entries may also be bare
    ID strings, which is convenient when editing the file by hand.
    """
    path = path or devices_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        print(f"gamepad-editor: cannot read {path}: {e}; no default controllers")
        return []
    entries = data.get("default") if isinstance(data, dict) else None
    out: list[dict] = []
    seen: set[str] = set()
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, str):
            entry = {"id": entry}
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not entry["id"].strip():
            continue
        dev_id = entry["id"].strip()
        if dev_id in seen:
            continue
        seen.add(dev_id)
        name = entry.get("name")
        out.append({"id": dev_id, "name": name if isinstance(name, str) and name else dev_id})
    return out


def save_default_devices(entries: list[dict], path: Path | None = None) -> None:
    """Write the default controller selection atomically (raises OSError)."""
    clean = [{"id": e["id"], "name": e.get("name") or e["id"]} for e in entries]
    _write_json_atomic({"default": clean}, path or devices_path())
