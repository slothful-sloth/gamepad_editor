"""GTK4 / libadwaita response-curve editor.

The editor edits a :class:`~gamepad_editor.config.Profile`, previews every
change live through the daemon, and saves it to
``~/.config/gamepad-editor/config.json``.  Without a running daemon it still
works; changes are then saved but not previewed.

Widget tree
-----------
::

    EditorApp (Adw.Application)
    └─ EditorWindow (Adw.ApplicationWindow)
       └─ Adw.ToolbarView
          ├─ Adw.HeaderBar: [Revert] [ViewSwitcher: one tab per axis group] [Save] [Menu]
          └─ Adw.ToastOverlay
             └─ Gtk.Box (vertical)
                ├─ Adw.Banner        "daemon not running" / "no controller" [Choose…]
                ├─ Adw.ViewStack     one AxisPage per axis group
                │  └─ AxisPage
                │     ├─ CurveView   the plot with draggable handles
                │     └─ side panel  live StickView/TriggerView + settings rows
                └─ Gtk.Label         "Reshaping: <controller names>"

    DeviceDialog (Adw.Dialog)  "Choose Controllers": opened from the menu, the
                               banner, or at startup when no default
                               controller is connected

Controller selection
--------------------
The chooser lists the connected gamepads from sysfs (devices.py), so it
works without the daemon.  "Use" sends ``select_devices`` to the daemon,
which takes over exactly those controllers; with "Set as default" ticked the
choice is also written to devices.json, which the daemon reads whenever it
starts.

Model and change flow
---------------------
``EditorWindow.profile`` is the single source of truth.  Each AxisPage holds
a reference to its own AxisProfile inside that Profile (never a copy) and
mutates it in place.  After every edit the page calls
:meth:`AxisPage.changed`, which rebuilds the page's ResponseCurve (for
drawing) and calls :meth:`EditorWindow.profile_changed`.  That updates the
"unsaved" indicators and, coalesced to at most one message per
SEND_COALESCE_MS, sends the whole profile to the daemon.

"Unsaved" is determined by comparing ``profile.to_dict()`` with the dict
recorded at the last load or save (``EditorWindow.saved``), so undoing an
edit by hand also clears the indicator.

Signal guard
------------
Setting a widget's value from code (for example when loading a profile)
emits the same ``notify::`` signals as user input.  AxisPage sets
``self._updating`` around such programmatic updates, and every signal
handler returns early while it is set.
"""

from __future__ import annotations

import math
import socket
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import devices, ipc  # noqa: E402
from .config import (  # noqa: E402
    AXIS_GROUPS,
    GROUP_LABELS,
    PRESETS,
    AxisProfile,
    Profile,
    load_default_devices,
    load_profile,
    save_default_devices,
    save_profile,
    socket_path,
)
from .curves import MAX_POINTS, ResponseCurve  # noqa: E402

#: Application ID (D-Bus name).  Adw.Application is single-instance: starting
#: the editor again only raises the existing window.
APP_ID = "local.gamepadeditor.Curves"
HANDLE_RADIUS = 7  # px, drawn radius of a draggable handle
HIT_RADIUS = 14  # px, how close the pointer must be to grab a handle
RECONNECT_MS = 2000  # retry interval while the daemon is unreachable
SEND_COALESCE_MS = 16  # at most one set_profile per frame while dragging
DEVICE_REFRESH_MS = 1000  # how often the controller chooser looks for hotplugged pads


# --------------------------------------------------------------------------
# Daemon connection
# --------------------------------------------------------------------------
class DaemonLink:
    """Non-blocking JSON-lines client for the daemon, driven by the GLib main loop.

    ``on_message(msg)`` is called for every message received;
    ``on_connection_changed(connected)`` whenever the connection is made or
    lost.  Call :meth:`start` once the callbacks' owner is fully built: the
    first connection attempt calls ``on_connection_changed`` synchronously.

    While disconnected, :meth:`send` silently does nothing; the window
    re-sends its profile when it next receives a "state" message.
    """

    def __init__(self, on_message, on_connection_changed) -> None:
        self.on_message = on_message
        self.on_connection_changed = on_connection_changed
        self.sock: socket.socket | None = None
        self.watch_id = 0  # GLib source ID of the socket watch, 0 if none
        self.decoder = ipc.LineDecoder()
        self.outbox = b""  # bytes not yet accepted by the socket

    def start(self) -> None:
        """Connect now and keep retrying in the background."""
        self.try_connect()
        GLib.timeout_add(RECONNECT_MS, self._reconnect_tick)

    @property
    def connected(self) -> bool:
        return self.sock is not None

    def _reconnect_tick(self) -> bool:
        if not self.connected:
            self.try_connect()
        return True  # keep the timer running

    def try_connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.connect(str(socket_path()))
        except OSError:
            s.close()
            return  # daemon not running; the timer retries
        s.setblocking(False)
        self.sock = s
        self.decoder = ipc.LineDecoder()
        self.outbox = b""
        # GLib.io_add_watch with an IOChannel works on every PyGObject 3.x,
        # unlike unix_fd_add_full, which moved to GLibUnix in newer GLib.
        channel = GLib.IOChannel.unix_new(s.fileno())
        self.watch_id = GLib.io_add_watch(
            channel,
            GLib.PRIORITY_DEFAULT,
            GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR,
            self._on_io,
        )
        self.on_connection_changed(True)

    def _disconnect(self) -> None:
        if self.sock is None:
            return
        if self.watch_id:
            GLib.source_remove(self.watch_id)
            self.watch_id = 0
        self.sock.close()
        self.sock = None
        self.on_connection_changed(False)

    def _on_io(self, *_args) -> bool:
        """Socket watch callback; returning False removes the watch."""
        try:
            data = self.sock.recv(65536)
        except BlockingIOError:
            return True
        except OSError:
            data = b""
        if not data:  # EOF: the daemon stopped
            self.watch_id = 0  # returning False removes the source
            self._disconnect()
            return False
        try:
            for msg in self.decoder.feed(data):
                self.on_message(msg)
        except ValueError:
            pass
        return True

    def send(self, msg: dict) -> None:
        """Send a message without blocking the UI.

        Whatever the socket does not accept immediately stays in ``outbox``
        and goes out ahead of the next message.  Messages are small and the
        daemon reads continuously, so in practice everything is sent at once.
        """
        if self.sock is None:
            return
        self.outbox += ipc.encode(msg)
        try:
            sent = self.sock.send(self.outbox)
            self.outbox = self.outbox[sent:]
        except BlockingIOError:
            pass
        except OSError:
            self._disconnect()


# --------------------------------------------------------------------------
# Drawing helpers
# --------------------------------------------------------------------------
def accent_rgba() -> Gdk.RGBA:
    """The desktop's accent colour, or GNOME blue.

    ``Adw.StyleManager.get_accent_color_rgba`` exists since libadwaita 1.6.
    Older versions (1.5 on Ubuntu 24.04 / Linux Mint 22) use the fallback.
    """
    try:
        return Adw.StyleManager.get_default().get_accent_color_rgba()
    except (AttributeError, TypeError):
        c = Gdk.RGBA()
        c.parse("#3584e4")
        return c


def set_rgba(cr, color: Gdk.RGBA, alpha: float = 1.0) -> None:
    """Set a cairo source colour, optionally with extra transparency."""
    cr.set_source_rgba(color.red, color.green, color.blue, color.alpha * alpha)


# --------------------------------------------------------------------------
# Curve plot with draggable handles
# --------------------------------------------------------------------------
class CurveView(Gtk.DrawingArea):
    """Plots output magnitude against stick travel for one axis group.

    Three coordinate systems are involved:

    screen
        Widget pixels, y pointing down.  :meth:`to_screen` / :meth:`from_screen`
        convert to and from display space.
    display
        The plotted space: x = physical stick travel in [0, 1], y = output in
        [0, 1], **including** deadzones and anti-deadzone.  The plotted line
        is exactly ``ResponseCurve.apply(x)``, what the daemon outputs.
    curve
        The space of the stored control points (t, f(t)), **excluding**
        deadzones.  A curve point (t, y) appears in display space at
        ``(inner + t * (saturation - inner), anti + (1 - anti) * y)``, with
        saturation = 1 - outer_deadzone.  :meth:`_display_to_curve` is the
        inverse used while dragging.

    Handles: in exponent mode there is a single handle at t = 0.5; dragging
    it vertically sets the exponent k so that 0.5 ** k equals the handle
    height.  In points mode every interior point is a handle; the end
    points (0, 0) and (1, 1) are drawn smaller and are fixed.
    """

    MARGIN = 44  # px around the plot square, for the axis labels

    def __init__(self, page: "AxisPage") -> None:
        super().__init__()
        self.page = page
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_content_width(420)
        self.set_content_height(420)
        self.set_draw_func(self._draw)
        self.drag_index: int | None = None  # handle being dragged
        self.hover_index: int | None = None  # handle under the pointer
        self.live: tuple[float, float] | None = None  # live (input, output) in display space

        drag = Gtk.GestureDrag(button=Gdk.BUTTON_PRIMARY)
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        self.add_controller(drag)

        click = Gtk.GestureClick(button=0)  # 0 = any button
        click.connect("pressed", self._on_click)
        self.add_controller(click)

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", lambda *_: self._set_hover(None))
        self.add_controller(motion)

        self.set_tooltip_text(
            "Drag a handle to shape the curve.\n"
            "Custom points: double-click to add a point, right-click a point to remove it."
        )

    # ---------------------------------------------------------------- geometry
    def _plot_rect(self) -> tuple[float, float, float]:
        """Top-left corner and side length (px) of the square plot area."""
        w, h = self.get_width(), self.get_height()
        size = max(10.0, min(w, h) - 2 * self.MARGIN)
        # Shifted right/up slightly to leave room for the y and x axis titles.
        x0 = (w - size) / 2 + 8
        y0 = (h - size) / 2 - 8
        return x0, y0, size

    def to_screen(self, x: float, y: float) -> tuple[float, float]:
        """Display space -> widget pixels."""
        x0, y0, s = self._plot_rect()
        return x0 + x * s, y0 + (1 - y) * s

    def from_screen(self, px: float, py: float) -> tuple[float, float]:
        """Widget pixels -> display space (not clamped)."""
        x0, y0, s = self._plot_rect()
        return (px - x0) / s, 1 - (py - y0) / s

    def _handles(self) -> list[tuple[float, float]]:
        """Handle positions in display space.

        In points mode, index i corresponds to ``profile.points[i]``.
        """
        p = self.page.profile
        inner, sat, anti = p.inner_deadzone, 1 - p.outer_deadzone, p.anti_deadzone
        if p.mode == "exponent":
            y = 0.5 ** p.exponent
            return [(inner + 0.5 * (sat - inner), anti + (1 - anti) * y)]
        out = []
        for t, y in p.points:
            # The origin stays at output 0: the anti-deadzone only lifts
            # non-zero output (see ResponseCurve.apply).
            dy = 0.0 if (t == 0 and y == 0) else anti + (1 - anti) * y
            out.append((inner + t * (sat - inner), dy))
        return out

    def _draggable(self, i: int) -> bool:
        p = self.page.profile
        return p.mode == "exponent" or 0 < i < len(p.points) - 1

    def _hit(self, px: float, py: float) -> int | None:
        """Index of the nearest draggable handle within HIT_RADIUS px, or None."""
        best, best_d = None, HIT_RADIUS
        for i, (x, y) in enumerate(self._handles()):
            if not self._draggable(i):
                continue
            sx, sy = self.to_screen(x, y)
            d = math.hypot(sx - px, sy - py)
            if d <= best_d:
                best, best_d = i, d
        return best

    def _display_to_curve(self, x: float, y: float) -> tuple[float, float]:
        """Display space -> curve space, clamped to [0, 1] (see class docstring)."""
        p = self.page.profile
        inner, sat, anti = p.inner_deadzone, 1 - p.outer_deadzone, p.anti_deadzone
        t = (x - inner) / max(1e-6, sat - inner)
        cy = (y - anti) / max(1e-6, 1 - anti)
        return max(0.0, min(1.0, t)), max(0.0, min(1.0, cy))

    # ---------------------------------------------------------------- input
    def _set_hover(self, idx: int | None) -> None:
        if idx != self.hover_index:
            self.hover_index = idx
            self.set_cursor_from_name("grab" if idx is not None else None)
            self.queue_draw()

    def _on_motion(self, _ctl, x, y) -> None:
        if self.drag_index is None:
            self._set_hover(self._hit(x, y))

    def _on_drag_begin(self, gesture, x, y) -> None:
        self.drag_index = self._hit(x, y)
        if self.drag_index is None:
            # Not on a handle: let the click gesture have the event instead.
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return
        self.set_cursor_from_name("grabbing")

    def _on_drag_update(self, gesture, dx, dy) -> None:
        """Move the dragged handle to the pointer, within allowed bounds.

        Points mode: a point stays strictly between its neighbours in x (at
        least 0.01 apart) and between their heights in y, so the curve stays
        monotone and the point keeps its index during the drag.
        """
        if self.drag_index is None:
            return
        ok, sx, sy = gesture.get_start_point()
        if not ok:
            return
        x, y = self.from_screen(sx + dx, sy + dy)
        t, cy = self._display_to_curve(x, y)
        p = self.page.profile
        if p.mode == "exponent":
            # Solve 0.5 ** k = cy for k; keep cy away from 0 and 1, where
            # k would be infinite or zero.
            cy = max(0.002, min(0.998, cy))
            p.exponent = round(max(0.05, min(10.0, math.log(cy) / math.log(0.5))), 3)
        else:
            i = self.drag_index
            prev_t, prev_y = p.points[i - 1]
            next_t, next_y = p.points[i + 1]
            t = max(prev_t + 0.01, min(next_t - 0.01, t))
            cy = max(prev_y, min(next_y, cy))
            p.points[i] = [round(t, 4), round(cy, 4)]
        self.page.changed(from_curve=True)

    def _on_drag_end(self, *_args) -> None:
        self.drag_index = None
        self.set_cursor_from_name("grab" if self.hover_index is not None else None)
        self.page.changed(from_curve=True, final=True)

    def _on_click(self, gesture, n_press, x, y) -> None:
        """Points mode only: right-click removes a point, double-click adds one.

        A new point is inserted in x order, at the clicked height clamped
        between its neighbours (so the curve stays monotone).  Clicks within
        0.01 of an existing point, or of the ends, are ignored.
        """
        p = self.page.profile
        if p.mode != "points":
            return
        button = gesture.get_current_button()
        if button == Gdk.BUTTON_SECONDARY:
            idx = self._hit(x, y)
            if idx is not None:
                del p.points[idx]
                self.hover_index = None
                self.page.changed(from_curve=True, final=True)
        elif button == Gdk.BUTTON_PRIMARY and n_press == 2 and self._hit(x, y) is None:
            if len(p.points) >= MAX_POINTS:
                self.page.window.toast(f"A curve can have at most {MAX_POINTS} points")
                return
            t, cy = self._display_to_curve(*self.from_screen(x, y))
            if not 0.01 < t < 0.99:
                return
            for i in range(1, len(p.points)):
                if p.points[i][0] > t:
                    if t - p.points[i - 1][0] < 0.01 or p.points[i][0] - t < 0.01:
                        return
                    cy = max(p.points[i - 1][1], min(p.points[i][1], cy))
                    p.points.insert(i, [round(t, 4), round(cy, 4)])
                    break
            self.page.changed(from_curve=True, final=True)

    # ---------------------------------------------------------------- draw
    def _draw(self, _area, cr, _w, _h) -> None:
        """Draw the plot.  Layers, back to front: deadzone shading, grid,
        linear reference, labels, the curve, handles, live input dot.

        Colours come from the widget's foreground colour (so light and dark
        styles both work) and the accent colour.
        """
        fg = self.get_color()
        accent = accent_rgba()
        p = self.page.profile
        curve = self.page.curve
        x0, y0, s = self._plot_rect()

        # Deadzone shading.
        set_rgba(cr, fg, 0.07)
        if p.inner_deadzone > 0:
            cr.rectangle(x0, y0, p.inner_deadzone * s, s)
            cr.fill()
        if p.outer_deadzone > 0:
            cr.rectangle(x0 + (1 - p.outer_deadzone) * s, y0, p.outer_deadzone * s, s)
            cr.fill()

        # Grid (quarters) and frame.
        cr.set_line_width(1)
        set_rgba(cr, fg, 0.12)
        for i in range(1, 4):
            v = i / 4
            cr.move_to(x0 + v * s, y0)
            cr.line_to(x0 + v * s, y0 + s)
            cr.move_to(x0, y0 + v * s)
            cr.line_to(x0 + s, y0 + v * s)
        cr.stroke()
        set_rgba(cr, fg, 0.35)
        cr.rectangle(x0, y0, s, s)
        cr.stroke()

        # Linear reference (output = input).
        set_rgba(cr, fg, 0.3)
        cr.set_dash([4, 4])
        cr.move_to(*self.to_screen(0, 0))
        cr.line_to(*self.to_screen(1, 1))
        cr.stroke()
        cr.set_dash([])

        # Tick labels and axis titles.
        cr.select_font_face("Sans")
        cr.set_font_size(11)
        set_rgba(cr, fg, 0.7)
        for v, text in ((0, "0"), (0.5, "50 %"), (1, "100 %")):
            ext = cr.text_extents(text)
            sx, sy = self.to_screen(v, 0)
            cr.move_to(sx - ext.width / 2, sy + 16)
            cr.show_text(text)
            sx, sy = self.to_screen(0, v)
            cr.move_to(sx - ext.width - 8, sy + ext.height / 2)
            cr.show_text(text)
        title = "Stick travel" if self.page.is_stick else "Trigger travel"
        ext = cr.text_extents(title)
        cr.move_to(x0 + s / 2 - ext.width / 2, y0 + s + 34)
        cr.show_text(title)
        cr.save()
        cr.translate(x0 - 34, y0 + s / 2)
        cr.rotate(-math.pi / 2)
        ext = cr.text_extents("Output")
        cr.move_to(-ext.width / 2, 0)
        cr.show_text("Output")
        cr.restore()

        # The full pipeline: deadzones + curve + anti-deadzone, sampled
        # densely enough that the deadzone steps look sharp.
        set_rgba(cr, accent)
        cr.set_line_width(2.5)
        n = 240
        for i in range(n + 1):
            x = i / n
            sx, sy = self.to_screen(x, curve.apply(x))
            if i == 0:
                cr.move_to(sx, sy)
            else:
                cr.line_to(sx, sy)
        cr.stroke()

        # Handles: large accent discs for draggable ones, small dots otherwise.
        for i, (hx, hy) in enumerate(self._handles()):
            sx, sy = self.to_screen(hx, hy)
            draggable = self._draggable(i)
            active = i in (self.hover_index, self.drag_index) and draggable
            r = HANDLE_RADIUS + (2 if active else 0) if draggable else 4
            cr.arc(sx, sy, r, 0, 2 * math.pi)
            if draggable:
                set_rgba(cr, accent)
                cr.fill_preserve()
                cr.set_source_rgba(1, 1, 1, 0.9)
                cr.set_line_width(2)
                cr.stroke()
            else:
                set_rgba(cr, fg, 0.5)
                cr.fill()

        # Live input from the controller, with crosshairs to both axes.
        if self.live is not None:
            lx, ly = self.live
            sx, sy = self.to_screen(lx, ly)
            set_rgba(cr, fg, 0.35)
            cr.set_line_width(1)
            cr.move_to(sx, y0 + s)
            cr.line_to(sx, sy)
            cr.line_to(x0, sy)
            cr.stroke()
            set_rgba(cr, fg)
            cr.arc(sx, sy, 5, 0, 2 * math.pi)
            cr.fill()


# --------------------------------------------------------------------------
# Live stick / trigger views
# --------------------------------------------------------------------------
class StickView(Gtk.DrawingArea):
    """Raw (hollow) and shaped (filled) stick position in the unit circle.

    Dashed circles mark the inner deadzone and the outer saturation radius.
    evdev's y axis points down, like the screen's, so values are drawn
    without flipping: pushing the stick up moves the dots up.
    """

    def __init__(self, page: "AxisPage") -> None:
        super().__init__()
        self.page = page
        self.raw = (0.0, 0.0)
        self.out = (0.0, 0.0)
        self.set_content_width(200)
        self.set_content_height(200)
        self.set_draw_func(self._draw)

    def set_values(self, raw, out) -> None:
        """Update from telemetry: ``raw`` and ``out`` are (x, y) in [-1, 1]."""
        self.raw, self.out = tuple(raw), tuple(out)
        self.queue_draw()

    def _draw(self, _a, cr, w, h) -> None:
        fg = self.get_color()
        accent = accent_rgba()
        p = self.page.profile
        cx, cy, r = w / 2, h / 2, min(w, h) / 2 - 8

        # Background disc, outline and crosshair.
        set_rgba(cr, fg, 0.05)
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.fill()
        set_rgba(cr, fg, 0.35)
        cr.set_line_width(1)
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.stroke()
        cr.move_to(cx - r, cy)
        cr.line_to(cx + r, cy)
        cr.move_to(cx, cy - r)
        cr.line_to(cx, cy + r)
        set_rgba(cr, fg, 0.12)
        cr.stroke()

        # Deadzone circles.
        cr.set_dash([3, 3])
        set_rgba(cr, fg, 0.4)
        if p.inner_deadzone > 0:
            cr.arc(cx, cy, r * p.inner_deadzone, 0, 2 * math.pi)
            cr.stroke()
        if p.outer_deadzone > 0:
            cr.arc(cx, cy, r * (1 - p.outer_deadzone), 0, 2 * math.pi)
            cr.stroke()
        cr.set_dash([])

        # Raw position (hollow), shaped position (filled), and a connecting line.
        rx, ry = cx + self.raw[0] * r, cy + self.raw[1] * r
        ox, oy = cx + self.out[0] * r, cy + self.out[1] * r
        set_rgba(cr, fg, 0.4)
        cr.move_to(rx, ry)
        cr.line_to(ox, oy)
        cr.stroke()
        set_rgba(cr, fg, 0.8)
        cr.set_line_width(2)
        cr.arc(rx, ry, 6, 0, 2 * math.pi)
        cr.stroke()
        set_rgba(cr, accent)
        cr.arc(ox, oy, 6, 0, 2 * math.pi)
        cr.fill()


class TriggerView(Gtk.DrawingArea):
    """Raw and shaped trigger values as two horizontal bars ("In" and "Out")."""

    def __init__(self, page: "AxisPage") -> None:
        super().__init__()
        self.page = page
        self.raw = 0.0
        self.out = 0.0
        self.set_content_width(200)
        self.set_content_height(70)
        self.set_draw_func(self._draw)

    def set_values(self, raw, out) -> None:
        """Update from telemetry: ``raw`` and ``out`` are floats in [0, 1]."""
        self.raw, self.out = float(raw), float(out)
        self.queue_draw()

    def _draw(self, _a, cr, w, _h) -> None:
        fg = self.get_color()
        accent = accent_rgba()
        cr.set_font_size(11)
        for row, (label, value, color, alpha) in enumerate(
            (("In", self.raw, fg, 0.6), ("Out", self.out, accent, 1.0))
        ):
            y = 8 + row * 30
            set_rgba(cr, fg, 0.8)
            cr.move_to(0, y + 13)
            cr.show_text(label)
            bx, bw = 36, w - 40
            set_rgba(cr, fg, 0.08)
            cr.rectangle(bx, y, bw, 18)
            cr.fill()
            set_rgba(cr, color, alpha)
            cr.rectangle(bx, y, bw * max(0.0, min(1.0, value)), 18)
            cr.fill()


# --------------------------------------------------------------------------
# One tab: a stick or a trigger
# --------------------------------------------------------------------------
def percent_row(title: str, subtitle: str, maximum: int) -> Adw.SpinRow:
    """A whole-number spin row from 0 to ``maximum`` (used for percentages)."""
    row = Adw.SpinRow.new_with_range(0, maximum, 1)
    row.set_title(title)
    row.set_subtitle(subtitle)
    row.set_digits(0)
    return row


class AxisPage(Gtk.Box):
    """Editor tab for one axis group: the plot plus all settings.

    ``self.profile`` is the AxisProfile object inside the window's Profile;
    edits mutate it in place.  ``self.curve`` is a ResponseCurve rebuilt from
    it after every change and used for drawing.

    Settings are shown in percent while the model stores fractions
    (8 % <-> 0.08).  The deadzone rows allow 0–50 %; AxisProfile.validate()
    applies the model's own limits on top.
    """

    PRESET_PLACEHOLDER = "Choose…"

    def __init__(self, window: "EditorWindow", group: str) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=24)
        self.window = window
        self.group = group
        self.is_stick = group.endswith("stick")
        self.profile: AxisProfile = getattr(window.profile, group)
        self.curve = ResponseCurve.from_profile(self.profile)
        self._updating = False  # signal guard, see the module docstring
        for side in ("top", "bottom", "start", "end"):
            getattr(self, f"set_margin_{side}")(18)

        self.curve_view = CurveView(self)
        self.append(self.curve_view)

        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        side.set_size_request(340, -1)
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True)
        scroller.set_child(side)
        self.append(scroller)

        live_group = Adw.PreferencesGroup(title="Live input")
        self.live_view = StickView(self) if self.is_stick else TriggerView(self)
        self.live_view.set_halign(Gtk.Align.CENTER)
        live_group.add(self.live_view)
        side.append(live_group)

        curve_group = Adw.PreferencesGroup(title="Curve")
        self.mode_row = Adw.ComboRow(title="Type")
        self.mode_row.set_model(Gtk.StringList.new(["Exponent", "Custom points"]))  # index 0 / 1
        self.mode_row.connect("notify::selected", self._on_mode)
        curve_group.add(self.mode_row)

        self.exp_row = Adw.SpinRow.new_with_range(0.05, 10.0, 0.05)
        self.exp_row.set_title("Exponent")
        self.exp_row.set_subtitle("Above 1: finer near the centre. Below 1: quicker off-centre.")
        self.exp_row.set_digits(2)
        self.exp_row.connect("notify::value", self._on_exponent)
        curve_group.add(self.exp_row)

        # The preset row acts as a menu: picking an entry applies it, then
        # the row returns to the placeholder (index 0).
        self.preset_row = Adw.ComboRow(title="Preset")
        self.preset_names = list(PRESETS)
        self.preset_row.set_model(Gtk.StringList.new([self.PRESET_PLACEHOLDER, *self.preset_names]))
        self.preset_row.connect("notify::selected", self._on_preset)
        curve_group.add(self.preset_row)
        side.append(curve_group)

        dz_group = Adw.PreferencesGroup(title="Deadzones")
        self.inner_row = percent_row("Inner deadzone", "Travel ignored around the centre (%)", 50)
        self.outer_row = percent_row("Outer deadzone", "Travel at the edge that counts as full (%)", 50)
        self.anti_row = percent_row("Anti-deadzone", "Minimum output once outside the deadzone (%)", 50)
        for row in (self.inner_row, self.outer_row, self.anti_row):
            row.connect("notify::value", self._on_deadzone)
            dz_group.add(row)
        side.append(dz_group)

        self.load(self.profile)

    # ---------------------------------------------------------------- model
    def load(self, profile: AxisProfile) -> None:
        """Show ``profile`` (adopting the object) without emitting change signals.

        Used at construction, on Revert, on presets, and when the daemon
        reports a profile changed elsewhere.
        """
        self.profile = profile
        self._updating = True
        try:
            self.mode_row.set_selected(0 if profile.mode == "exponent" else 1)
            self.exp_row.set_value(profile.exponent)
            self.exp_row.set_sensitive(profile.mode == "exponent")
            self.inner_row.set_value(round(profile.inner_deadzone * 100))
            self.outer_row.set_value(round(profile.outer_deadzone * 100))
            self.anti_row.set_value(round(profile.anti_deadzone * 100))
            self.preset_row.set_selected(0)
        finally:
            self._updating = False
        self._rebuild()

    def _rebuild(self) -> None:
        """Rebuild the drawing curve from the model and redraw."""
        self.curve = ResponseCurve.from_profile(self.profile)
        self.curve_view.queue_draw()
        self.live_view.queue_draw()

    def changed(self, from_curve: bool = False, final: bool = False) -> None:
        """Called after every edit of ``self.profile``.

        from_curve
            The edit came from the plot.  The exponent row is synchronised
            (dragging the exponent handle changes it), guarded so that does
            not count as a second edit.
        final
            The edit is complete (drag released, point added or removed);
            the model is validated then rather than on every drag step, so
            :func:`sanitize_points` cannot reorder points mid-drag.
        """
        if from_curve:
            if final:
                self.profile.validate()
            self._updating = True
            try:
                self.exp_row.set_value(self.profile.exponent)
            finally:
                self._updating = False
        self._rebuild()
        self.window.profile_changed()

    # ---------------------------------------------------------------- signals
    def _on_mode(self, row, _pspec) -> None:
        if self._updating:
            return
        mode = "exponent" if row.get_selected() == 0 else "points"
        if mode == "points" and self.profile.mode == "exponent":
            # Start the custom curve from the current exponent curve, so
            # switching modes does not change the output.
            k = self.profile.exponent
            self.profile.points = [[t, round(t**k, 4)] for t in (0.0, 0.25, 0.5, 0.75, 1.0)]
        self.profile.mode = mode
        self.exp_row.set_sensitive(mode == "exponent")
        self.changed()

    def _on_exponent(self, row, _pspec) -> None:
        if self._updating:
            return
        self.profile.exponent = row.get_value()
        if self.profile.mode != "exponent":
            return  # stored, but it does not affect the current curve
        self.changed()

    def _on_preset(self, row, _pspec) -> None:
        if self._updating or row.get_selected() == 0:
            return
        preset = PRESETS[self.preset_names[row.get_selected() - 1]]
        # Presets replace the curve only; keep the user's deadzones.
        dz = (self.profile.inner_deadzone, self.profile.outer_deadzone, self.profile.anti_deadzone)
        new = AxisProfile.from_dict({**preset})
        new.inner_deadzone, new.outer_deadzone, new.anti_deadzone = dz
        new.validate()
        # Replace the object inside the window's Profile, then show it.
        setattr(self.window.profile, self.group, new)
        self.load(new)  # also resets the preset row to the placeholder
        self.window.profile_changed()

    def _on_deadzone(self, _row, _pspec) -> None:
        if self._updating:
            return
        p = self.profile
        p.inner_deadzone = self.inner_row.get_value() / 100
        p.outer_deadzone = self.outer_row.get_value() / 100
        p.anti_deadzone = self.anti_row.get_value() / 100
        p.validate()
        self.changed()

    # ---------------------------------------------------------------- live
    def set_telemetry(self, data: dict | None) -> None:
        """Show live input from the daemon; ``None`` resets to rest.

        ``data`` is one group's entry of an ipc "telemetry" message.  For
        sticks the plot dot uses magnitudes: x = |input| (clamped to 1, as
        the daemon does), y = |output|.
        """
        if data is None:
            self.curve_view.live = None
            rest = (0.0, 0.0) if self.is_stick else 0.0
            self.live_view.set_values(rest, rest)
        elif self.is_stick:
            self.live_view.set_values(data["in"], data["out"])
            self.curve_view.live = (min(1.0, math.hypot(*data["in"])), math.hypot(*data["out"]))
        else:
            self.live_view.set_values(data["in"], data["out"])
            self.curve_view.live = (data["in"], data["out"])
        self.curve_view.queue_draw()


# --------------------------------------------------------------------------
# Controller chooser
# --------------------------------------------------------------------------
class DeviceDialog(Adw.Dialog):
    """Choose the controllers the daemon takes over.

    One row per controller ID (see devices.py), each with a check box:
    connected gamepads first, then saved defaults and selected controllers
    that are not connected (so they can be unticked).  The list is re-read
    from sysfs every DEVICE_REFRESH_MS and rebuilt only when it changed, so
    hotplugged controllers appear without losing the ticks, which are kept
    by ID in ``checked``.

    ``reason`` selects the explanation at the top: "no-default" and
    "default-missing" for the automatic prompt at startup, None when opened
    by the user.
    """

    DESCRIPTIONS = {
        None: "Choose the controllers whose sticks and triggers are reshaped.",
        "no-default": "No default controller is saved yet. Choose the controllers whose sticks and "
        "triggers are reshaped, and tick “Set as default” to use them automatically.",
        "default-missing": "None of the default controllers is connected. Connect one, or choose others.",
    }

    def __init__(self, window: "EditorWindow", reason: str | None = None) -> None:
        super().__init__(title="Choose Controllers", content_width=520)
        self.window = window
        self.defaults = load_default_devices()
        self.names: dict[str, str] = {d["id"]: d["name"] for d in self.defaults}
        self.rows: list[Gtk.Widget] = []
        self.signature: tuple | None = None  # what the rows currently show
        self.closed = False

        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        self.use_btn = Gtk.Button(label="Use", css_classes=["suggested-action"])
        self.use_btn.connect("clicked", lambda *_: self._on_use())
        header = Adw.HeaderBar(show_start_title_buttons=False, show_end_title_buttons=False)
        header.pack_start(cancel)
        header.pack_end(self.use_btn)

        group = Adw.PreferencesGroup(title="Game controllers", description=self.DESCRIPTIONS[reason])
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"])
        group.add(self.list)

        self.default_check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        default_row = Adw.ActionRow(
            title="Set as default",
            subtitle="Use these controllers automatically whenever the curve daemon starts",
        )
        default_row.add_prefix(self.default_check)
        default_row.set_activatable_widget(self.default_check)
        default_group = Adw.PreferencesGroup()
        default_group.add(default_row)

        page = Adw.PreferencesPage()
        page.add(group)
        page.add(default_group)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(page)
        self.set_child(toolbar)

        self.checked = self._initial_selection()
        self._refresh()
        self.timer = GLib.timeout_add(DEVICE_REFRESH_MS, self._refresh)
        self.connect("closed", self._on_closed)

    def _initial_selection(self) -> set[str]:
        """Ticks to start with: what the daemon uses now, else the saved
        defaults, else the only connected controller if there is just one."""
        if self.window.link.connected and self.window.selection:
            return set(self.window.selection)
        if self.defaults:
            return {d["id"] for d in self.defaults}
        ids = {p.id for p in devices.list_gamepads()}
        return ids if len(ids) == 1 else set()

    def _refresh(self) -> bool:
        """Timer callback: re-read the controllers and update the rows."""
        if self.closed:
            return False
        connected: dict[str, list[devices.InputInfo]] = {}
        for pad in devices.list_gamepads():
            connected.setdefault(pad.id, []).append(pad)
            self.names[pad.id] = pad.name
        ids = list(connected)
        ids += [d["id"] for d in self.defaults if d["id"] not in connected]
        ids += sorted(i for i in self.checked if i not in ids)
        in_use = {c.get("id") for c in self.window.controllers}
        signature = tuple(
            (i, self.names.get(i, i), tuple(p.path for p in connected.get(i, ())), i in in_use) for i in ids
        )
        if signature != self.signature:
            self.signature = signature
            self._rebuild(ids, connected, in_use)
        self.use_btn.set_sensitive(bool(self.checked))
        return True

    def _rebuild(self, ids: list[str], connected: dict, in_use: set) -> None:
        for row in self.rows:
            self.list.remove(row)
        self.rows = []
        if not ids:
            row = Adw.ActionRow(
                title="No game controllers found",
                subtitle="Connect a controller by USB or Bluetooth. It appears here automatically.",
            )
            self.list.append(row)
            self.rows.append(row)
            return
        default_ids = {d["id"] for d in self.defaults}
        for dev_id in ids:
            pads = connected.get(dev_id, [])
            if pads:
                parts = [pads[0].bus_label, dev_id, ", ".join(p.path.rsplit("/", 1)[-1] for p in pads)]
            else:
                parts = ["Not connected", dev_id]
            if dev_id in in_use:
                parts.append("in use")
            if dev_id in default_ids:
                parts.append("default")
            # Device names come from hardware and may contain "&" or "<".
            row = Adw.ActionRow(title=self.names.get(dev_id, dev_id), subtitle=" · ".join(parts), use_markup=False)
            check = Gtk.CheckButton(active=dev_id in self.checked, valign=Gtk.Align.CENTER)
            check.connect("toggled", self._on_toggled, dev_id)
            row.add_prefix(check)
            row.set_activatable_widget(check)
            self.list.append(row)
            self.rows.append(row)

    def _on_toggled(self, check: Gtk.CheckButton, dev_id: str) -> None:
        if check.get_active():
            self.checked.add(dev_id)
        else:
            self.checked.discard(dev_id)
        self.use_btn.set_sensitive(bool(self.checked))

    def _on_use(self) -> None:
        """Apply the choice through the daemon and, if asked, save it as default."""
        ids = sorted(self.checked)
        win = self.window
        as_default = self.default_check.get_active()
        if as_default:
            try:
                save_default_devices([{"id": i, "name": self.names.get(i, i)} for i in ids])
            except OSError as exc:
                win.toast(f"Could not save the default: {exc.strerror}")
                return
        names = ", ".join(self.names.get(i, i) for i in ids)
        if win.link.connected:
            win.link.send({"type": "select_devices", "devices": ids})
            text = f"Reshaping {names}" + (" (saved as default)" if as_default else "")
        elif as_default:
            text = "Saved as default. The curve daemon uses it when it starts."
        else:
            text = "The curve daemon is not running, so the choice was not applied."
        self.close()
        win.toast(text)

    def _on_closed(self, *_args) -> None:
        self.closed = True
        GLib.source_remove(self.timer)
        self.window.device_dialog = None


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------
class EditorWindow(Adw.ApplicationWindow):
    """Main window: owns the Profile, the daemon link and the four pages.

    Attributes
    ----------
    profile
        The profile being edited (single source of truth, see module docstring).
    saved
        ``profile.to_dict()`` as last loaded or saved; ``dirty`` compares to it.
    controllers
        Controller list from the daemon's last "state" message.
    selection
        Controller IDs the daemon takes over, from the same message; None
        while not connected.
    device_dialog
        The open DeviceDialog, if any.
    send_pending
        True while a coalesced set_profile send is scheduled.
    close_confirmed
        Set once the user chose Save or Discard in the close dialog, so the
        next close request goes through.
    """

    def __init__(self, app: Adw.Application) -> None:
        super().__init__(application=app, title="Gamepad Curves")
        self.set_default_size(1080, 680)
        self.profile = load_profile()
        self.saved = self.profile.to_dict()
        self.controllers: list[dict] = []
        self.selection: list[str] | None = None
        self.device_dialog: DeviceDialog | None = None
        self.send_pending = False
        self.close_confirmed = False
        # Created before the pages (they may call profile_changed, which
        # reads self.link), but connected only at the end of __init__.
        self.link = DaemonLink(self._on_message, self._on_connection)

        self.title = Adw.WindowTitle(title="Gamepad Curves")
        header = Adw.HeaderBar()
        self.stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        self.revert_btn = Gtk.Button(label="Revert", tooltip_text="Discard unsaved changes")
        self.revert_btn.connect("clicked", lambda *_: self.revert())
        header.pack_start(self.revert_btn)
        self.save_btn = Gtk.Button(label="Save", tooltip_text="Save (Ctrl+S)")
        self.save_btn.add_css_class("suggested-action")
        self.save_btn.connect("clicked", lambda *_: self.save())
        menu = Gio.Menu()
        menu.append("Choose Controllers…", "win.select-devices")
        menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, tooltip_text="Main menu")
        menu_btn.set_primary(True)  # F10 opens it
        header.pack_end(menu_btn)  # pack_end fills from the right: the menu is outermost
        header.pack_end(self.save_btn)
        action = Gio.SimpleAction.new("select-devices", None)
        action.connect("activate", lambda *_: self.show_device_dialog())
        self.add_action(action)

        self.banner = Adw.Banner()
        self.banner.connect("button-clicked", lambda *_: self.show_device_dialog())
        self.status = Gtk.Label(xalign=0, css_classes=["dim-label", "caption"])
        self.status.set_margin_start(18)
        self.status.set_margin_bottom(8)

        self.pages: dict[str, AxisPage] = {}
        icons = {
            "left_stick": "input-gaming-symbolic",
            "right_stick": "input-gaming-symbolic",
            "left_trigger": "go-previous-symbolic",
            "right_trigger": "go-next-symbolic",
        }
        for group in AXIS_GROUPS:
            page = AxisPage(self, group)
            self.pages[group] = page
            self.stack.add_titled_with_icon(page, group, GROUP_LABELS[group], icons[group])

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        body.append(self.banner)
        body.append(self.stack)
        body.append(self.status)
        self.toasts = Adw.ToastOverlay(child=body)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(self.toasts)
        self.set_content(toolbar)

        shortcuts = Gtk.ShortcutController()
        shortcuts.add_shortcut(
            Gtk.Shortcut.new(
                Gtk.ShortcutTrigger.parse_string("<Control>s"),
                Gtk.CallbackAction.new(lambda *_: self.save() or True),
            )
        )
        self.add_controller(shortcuts)
        self.connect("close-request", self._on_close_request)

        self._update_status()
        self.link.start()
        # After the window is shown: the dialog needs a mapped parent.
        GLib.idle_add(self._check_default_devices)

    # ---------------------------------------------------------------- state
    @property
    def dirty(self) -> bool:
        """True if the edited profile differs from the saved one."""
        return self.profile.to_dict() != self.saved

    def toast(self, text: str) -> None:
        # Toast titles are Pango markup; controller names may contain "&".
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=3))

    def show_device_dialog(self, reason: str | None = None) -> None:
        """Open the controller chooser (only one at a time)."""
        if self.device_dialog is None:
            self.device_dialog = DeviceDialog(self, reason)
            self.device_dialog.present(self)

    def _check_default_devices(self) -> bool:
        """At startup: open the chooser if no default controller is connected."""
        defaults = {d["id"] for d in load_default_devices()}
        if not defaults:
            self.show_device_dialog("no-default")
        elif not defaults & {p.id for p in devices.list_gamepads()}:
            self.show_device_dialog("default-missing")
        return False  # run once

    def _update_status(self) -> None:
        """Refresh everything that depends on dirty/connection state:
        title, Save/Revert sensitivity, banner and status line."""
        self.title.set_subtitle("Unsaved changes" if self.dirty else "")
        self.save_btn.set_sensitive(self.dirty)
        self.revert_btn.set_sensitive(self.dirty)
        self.set_title("Gamepad Curves" + (" •" if self.dirty else ""))
        if not self.link.connected:
            self.banner.set_title(
                "The curve daemon is not running: changes are saved but not previewed. "
                "Start it with “systemctl --user start gamepad-curve”."
            )
            self.banner.set_button_label(None)
            self.banner.set_revealed(True)
            self.status.set_text("")
        elif not self.controllers:
            if self.selection:
                text = "No chosen controller is connected. Connect one to preview the curves live."
            else:
                text = "No controller is chosen. Choose the controllers to reshape."
            self.banner.set_title(text)
            self.banner.set_button_label("Choose…")
            self.banner.set_revealed(True)
            self.status.set_text("")
        else:
            self.banner.set_revealed(False)
            names = ", ".join(c["name"] for c in self.controllers)
            self.status.set_text(f"Reshaping: {names}")

    def profile_changed(self) -> None:
        """Called by pages after every edit; schedules a live-preview send.

        Dragging produces many updates per frame; they are coalesced so the
        daemon receives at most one set_profile per SEND_COALESCE_MS.
        """
        self._update_status()
        if self.link.connected and not self.send_pending:
            self.send_pending = True
            GLib.timeout_add(SEND_COALESCE_MS, self._flush_send)

    def _flush_send(self) -> bool:
        self.send_pending = False
        self.link.send({"type": "set_profile", "profile": self.profile.to_dict(), "saved": not self.dirty})
        return False  # one-shot timer

    def _show_profile(self, profile: Profile) -> None:
        """Replace the edited profile and refresh every page."""
        self.profile = profile
        for group, page in self.pages.items():
            page.load(getattr(profile, group))
        self._update_status()

    def save(self) -> None:
        """Write the profile to disk and tell the daemon it is now saved."""
        try:
            save_profile(self.profile)
        except OSError as exc:
            self.toast(f"Could not save: {exc.strerror}")
            return
        self.saved = self.profile.to_dict()
        self.link.send({"type": "set_profile", "profile": self.saved, "saved": True})
        self._update_status()
        self.toast("Saved")

    def revert(self) -> None:
        """Discard edits: reload the file and make the daemon apply it again."""
        self._show_profile(load_profile())
        self.saved = self.profile.to_dict()
        self.link.send({"type": "set_profile", "profile": self.saved, "saved": True})
        self._update_status()

    # ---------------------------------------------------------------- daemon
    def _on_connection(self, connected: bool) -> None:
        if not connected:
            self.controllers = []
            self.selection = None
            for page in self.pages.values():
                page.set_telemetry(None)
        self._update_status()

    def _on_message(self, msg: dict) -> None:
        """Handle a daemon message (protocol in ipc.py).

        "state": with unsaved edits, re-send them (this also covers a daemon
        restart while editing); otherwise adopt the daemon's profile, which
        may have been changed by another editor or by a hand edit of the file.
        "telemetry": forward each group's values to its page.
        """
        kind = msg.get("type")
        if kind == "state":
            self.controllers = msg.get("controllers", [])
            selection = msg.get("selection")
            self.selection = selection if isinstance(selection, list) else None
            if self.dirty:
                # Keep previewing our unsaved edits.
                self.profile_changed()
            elif isinstance(msg.get("profile"), dict):
                incoming = Profile.from_dict(msg["profile"])
                if incoming.to_dict() != self.profile.to_dict():
                    self._show_profile(incoming)
                    self.saved = load_profile().to_dict()
            self._update_status()
        elif kind == "telemetry":
            for group, data in msg.get("data", {}).items():
                if group in self.pages:
                    self.pages[group].set_telemetry(data)

    # ---------------------------------------------------------------- close
    def _on_close_request(self, _win) -> bool:
        """Ask before closing with unsaved changes.

        Returning True cancels the close; the dialog's response then closes
        the window again with ``close_confirmed`` set.
        """
        if self.close_confirmed or not self.dirty:
            return False
        dialog = Adw.AlertDialog(
            heading="Save changes?",
            body="Unsaved curve changes are lost when the editor closes.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("discard", "Discard")
        dialog.add_response("save", "Save")
        dialog.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("save")
        dialog.set_close_response("cancel")

        def on_response(_d, response: str) -> None:
            if response == "cancel":
                return
            if response == "save":
                self.save()
                if self.dirty:
                    return  # saving failed; keep the window open
            self.close_confirmed = True
            self.close()

        dialog.connect("response", on_response)
        dialog.present(self)
        return True


class EditorApp(Adw.Application):
    """Single-instance application; activating it again raises the window."""

    def __init__(self) -> None:
        super().__init__(application_id=APP_ID)

    def do_activate(self) -> None:
        win = self.get_active_window() or EditorWindow(self)
        win.present()


def main() -> int:
    """Entry point for ``python -m gamepad_editor editor`` (see __main__.py)."""
    # Only argv[0] is passed on: GTK would otherwise try to interpret the
    # "editor" subcommand as a file to open.
    return EditorApp().run(sys.argv[:1])
