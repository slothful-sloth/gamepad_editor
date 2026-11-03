"""Response-curve mathematics.

This module is pure computation: no I/O, no evdev, no GTK.  The daemon (which
reshapes live input), the editor (which draws the curve) and the unit tests
all import it, so the curve a user sees in the editor is, by construction,
exactly the curve the daemon applies.

Terminology used throughout the project
----------------------------------------
raw
    Integer value reported by the kernel for one axis, in the range given by
    the device's ``absinfo`` (for example -32768..32767 for an xpad stick).
normalized
    Float in [-1, 1] for a stick axis, or [0, 1] for a trigger.
magnitude
    Distance of a stick from its centre, ``hypot(x, y)``, clamped to [0, 1].
travel / t
    Position along the curve's input axis after deadzones are removed, [0, 1].

Processing pipeline (implemented by :class:`ResponseCurve`)
------------------------------------------------------------
::

    magnitude --> inner deadzone --> outer deadzone --> rescale to t in [0, 1]
              --> f(t) from the lookup table --> anti-deadzone --> output in [0, 1]

``f`` is the user's curve.  It always satisfies f(0) = 0, f(1) = 1 and is
monotonically non-decreasing, so pushing a stick further never produces less
output.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass
from typing import Callable, Sequence

#: Number of samples in each baked curve.  1024 entries with linear
#: interpolation keep the error far below one raw unit of a 16-bit axis
#: while keeping a rebuild (on every editor drag) cheap.
LUT_SIZE = 1024

#: Limits on the number of control points of a custom curve, endpoints
#: included.  The editor enforces the same limits.
MIN_POINTS = 2
MAX_POINTS = 8


# --------------------------------------------------------------------------
# Raw <-> normalized conversion
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class AxisRange:
    """Range of a raw kernel axis, taken from the device's absinfo.

    Ranges are not always symmetric around zero: xpad sticks report
    -32768..32767 (centre -0.5), Bluetooth Xbox pads report 0..65535
    (centre 32767.5), triggers report 0..1023 or 0..255.  All conversions
    therefore work from ``min``/``max`` and never assume a particular range.
    """

    min: int
    max: int

    @property
    def center(self) -> float:
        return (self.min + self.max) / 2.0

    @property
    def half_span(self) -> float:
        return (self.max - self.min) / 2.0

    def clamp(self, value: int) -> int:
        return max(self.min, min(self.max, value))


def normalize_bipolar(raw: int, rng: AxisRange) -> float:
    """Map a raw stick value to [-1, 1] (values outside the range are clamped)."""
    if rng.half_span <= 0:
        return 0.0
    n = (raw - rng.center) / rng.half_span
    return max(-1.0, min(1.0, n))


def denormalize_bipolar(n: float, rng: AxisRange) -> int:
    """Map a value in [-1, 1] back to the raw stick range."""
    n = max(-1.0, min(1.0, n))
    if n == 0.0:
        # Return the integer closest to the centre so that a stick at rest
        # (or inside the deadzone) reports exactly the device's rest value.
        # For -32768..32767 the centre is -0.5, and round() gives 0.
        return rng.clamp(round(rng.center))
    return rng.clamp(round(rng.center + n * rng.half_span))


def normalize_unipolar(raw: int, rng: AxisRange) -> float:
    """Map a raw trigger value to [0, 1]."""
    span = rng.max - rng.min
    if span <= 0:
        return 0.0
    return max(0.0, min(1.0, (raw - rng.min) / span))


def denormalize_unipolar(n: float, rng: AxisRange) -> int:
    """Map a value in [0, 1] back to the raw trigger range."""
    n = max(0.0, min(1.0, n))
    return rng.clamp(round(rng.min + n * (rng.max - rng.min)))


# --------------------------------------------------------------------------
# Monotone cubic interpolation (Fritsch–Carlson / PCHIP)
# --------------------------------------------------------------------------
# Why PCHIP rather than an ordinary cubic spline?  A natural cubic spline
# through monotone points can overshoot between them, so the curve could dip
# (pushing the stick further would *reduce* output) or exceed 100 %.  PCHIP
# chooses the tangents so that the interpolant is monotone whenever the data
# is, and it still passes exactly through every control point.
#
# Reference: F. N. Fritsch and R. E. Carlson, "Monotone Piecewise Cubic
# Interpolation", SIAM J. Numer. Anal. 17(2), 1980.  The interior-slope and
# end-slope formulas below are the ones SciPy's PchipInterpolator uses.


def pchip_slopes(xs: Sequence[float], ys: Sequence[float]) -> list[float]:
    """Return the tangent slope at each point for a monotone Hermite spline.

    ``xs`` must be strictly increasing; ``ys`` may have any shape, but the
    result is only guaranteed monotone where ``ys`` is.
    """
    n = len(xs)
    if n < 2:
        raise ValueError("at least two points are required")
    h = [xs[i + 1] - xs[i] for i in range(n - 1)]  # interval widths
    delta = [(ys[i + 1] - ys[i]) / h[i] for i in range(n - 1)]  # secant slopes

    if n == 2:
        return [delta[0], delta[0]]  # a straight line

    m = [0.0] * n
    # Interior points: weighted harmonic mean of the neighbouring secants.
    # If the secants differ in sign (a local extremum) or one is flat, the
    # tangent must be zero to avoid overshoot.
    for i in range(1, n - 1):
        d0, d1 = delta[i - 1], delta[i]
        if d0 * d1 <= 0:
            m[i] = 0.0
        else:
            w1 = 2 * h[i] + h[i - 1]
            w2 = h[i] + 2 * h[i - 1]
            m[i] = (w1 + w2) / (w1 / d0 + w2 / d1)

    # End points: one-sided three-point estimate, clamped to stay monotone.
    m[0] = _pchip_end_slope(h[0], h[1], delta[0], delta[1])
    m[-1] = _pchip_end_slope(h[-1], h[-2], delta[-1], delta[-2])
    return m


def _pchip_end_slope(h0: float, h1: float, d0: float, d1: float) -> float:
    """Slope at an end point (h0/d0: the end interval, h1/d1: its neighbour)."""
    s = ((2 * h0 + h1) * d0 - h0 * d1) / (h0 + h1)
    if math.copysign(1, s) != math.copysign(1, d0) or d0 == 0:
        return 0.0
    if math.copysign(1, d0) != math.copysign(1, d1) and abs(s) > abs(3 * d0):
        return 3 * d0
    return s


def pchip_eval(xs: Sequence[float], ys: Sequence[float], ms: Sequence[float], x: float) -> float:
    """Evaluate the cubic Hermite spline defined by points and slopes at ``x``.

    Outside [xs[0], xs[-1]] the end values are returned (no extrapolation).
    """
    if x <= xs[0]:
        return ys[0]
    if x >= xs[-1]:
        return ys[-1]
    i = bisect_right(xs, x) - 1  # interval [xs[i], xs[i+1]] contains x
    h = xs[i + 1] - xs[i]
    t = (x - xs[i]) / h
    t2, t3 = t * t, t * t * t
    # Cubic Hermite basis functions.
    h00 = 2 * t3 - 3 * t2 + 1
    h10 = t3 - 2 * t2 + t
    h01 = -2 * t3 + 3 * t2
    h11 = t3 - t2
    return h00 * ys[i] + h10 * h * ms[i] + h01 * ys[i + 1] + h11 * h * ms[i + 1]


def sanitize_points(points: Sequence[Sequence[float]]) -> list[tuple[float, float]]:
    """Normalise user control points into a valid curve definition.

    Guarantees on the result:

    * the first point is (0, 0) and the last is (1, 1); any endpoints in the
      input are replaced, because the deadzone and anti-deadzone settings
      (not the curve) are responsible for offsets at either end;
    * x values are strictly increasing, at least 0.001 apart (points closer
      than that are dropped);
    * y values are non-decreasing (a point lower than its predecessor is
      raised to it), which keeps the PCHIP spline monotone;
    * all coordinates are within [0, 1];
    * at most :data:`MAX_POINTS` points (extra interior points are dropped
      from the high end).

    Input is accepted in any order and with any numeric types.
    """
    inner = []
    for p in points:
        x = max(0.0, min(1.0, float(p[0])))
        y = max(0.0, min(1.0, float(p[1])))
        if 0.0 < x < 1.0:
            inner.append((x, y))
    inner.sort()

    pts: list[tuple[float, float]] = [(0.0, 0.0)]
    for x, y in inner:
        if x - pts[-1][0] < 1e-3:
            continue
        pts.append((x, max(y, pts[-1][1])))
    if 1.0 - pts[-1][0] < 1e-3 and len(pts) > 1:
        pts.pop()
    pts.append((1.0, 1.0))
    if len(pts) > MAX_POINTS:
        # Keep the first MAX_POINTS - 2 interior points.
        pts = [pts[0], *pts[1 : MAX_POINTS - 1], pts[-1]]
    return pts


# --------------------------------------------------------------------------
# Response curves
# --------------------------------------------------------------------------
def make_shape_function(mode: str, exponent: float, points: Sequence[Sequence[float]]) -> Callable[[float], float]:
    """Return the bare curve f: [0, 1] -> [0, 1] with f(0) = 0 and f(1) = 1.

    mode "exponent"
        f(t) = t ** exponent.  The exponent is floored at 0.05 because
        t ** 0 would be a step function.
    mode "points"
        PCHIP spline through :func:`sanitize_points` (``points``).
    """
    if mode == "exponent":
        k = max(0.05, float(exponent))
        return lambda t: t**k
    if mode == "points":
        pts = sanitize_points(points)
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        ms = pchip_slopes(xs, ys)
        return lambda t: max(0.0, min(1.0, pchip_eval(xs, ys, ms, t)))
    raise ValueError(f"unknown curve mode: {mode!r}")


def bake_lut(fn: Callable[[float], float], size: int = LUT_SIZE) -> list[float]:
    """Sample ``fn`` at ``size`` evenly spaced points on [0, 1] (both ends included)."""
    return [fn(i / (size - 1)) for i in range(size)]


def lut_lookup(lut: Sequence[float], t: float) -> float:
    """Linearly interpolate a table produced by :func:`bake_lut` at ``t``."""
    if t <= 0.0:
        return lut[0]
    if t >= 1.0:
        return lut[-1]
    pos = t * (len(lut) - 1)
    i = int(pos)
    frac = pos - i
    return lut[i] + (lut[i + 1] - lut[i]) * frac


class ResponseCurve:
    """The complete magnitude-shaping pipeline for one stick or trigger.

    Construct one per axis group whenever the profile changes; the daemon
    then calls :meth:`apply_stick` or :meth:`apply` for every input frame
    (hundreds per second), and the editor calls :meth:`apply` to draw the
    plot.  The curve is baked into a lookup table at construction time so the
    per-event cost does not depend on the curve type.

    Deadzone parameters are fractions of full travel (0.08 = 8 %):

    inner_deadzone
        Magnitudes at or below this output exactly 0 (hides stick drift).
    outer_deadzone
        The last fraction of travel already counts as 100 %, so worn sticks
        that never reach the physical edge can still produce full output.
        Saturation point = 1 - outer_deadzone.
    anti_deadzone
        Any non-zero output is lifted to at least this value.  Games that
        apply their own deadzone ignore small inputs; starting at, say, 0.1
        makes the first millimetre of stick travel register in such games.

    Out-of-range parameters are clamped rather than rejected, so a
    hand-edited configuration file can never crash the daemon.
    """

    __slots__ = ("inner", "outer", "anti", "lut", "_shape")

    def __init__(
        self,
        mode: str = "exponent",
        exponent: float = 1.0,
        points: Sequence[Sequence[float]] = (),
        inner_deadzone: float = 0.0,
        outer_deadzone: float = 0.0,
        anti_deadzone: float = 0.0,
    ) -> None:
        self.inner = max(0.0, min(0.9, float(inner_deadzone)))
        # Keep at least 10 % of travel between the two deadzones so the
        # rescale in apply() never divides by (nearly) zero.
        self.outer = max(0.0, min(0.9 - self.inner, float(outer_deadzone)))
        self.anti = max(0.0, min(0.9, float(anti_deadzone)))
        self._shape = make_shape_function(mode, exponent, points)
        self.lut = bake_lut(self._shape)

    def curve(self, t: float) -> float:
        """The bare curve f(t), without deadzones (exact, not from the LUT)."""
        return self._shape(max(0.0, min(1.0, t)))

    def apply(self, magnitude: float) -> float:
        """Run the full pipeline on a magnitude in [0, 1]; returns output in [0, 1]."""
        if magnitude <= self.inner:
            return 0.0
        saturation = 1.0 - self.outer
        t = (magnitude - self.inner) / (saturation - self.inner)  # may exceed 1; the LUT clamps
        y = lut_lookup(self.lut, t)
        if y <= 0.0:
            # Keep exact zero as zero so the anti-deadzone does not make a
            # stick that is just outside the inner deadzone jump.
            return 0.0
        return self.anti + (1.0 - self.anti) * y

    def apply_stick(self, x: float, y: float) -> tuple[float, float]:
        """Radially shape a stick position; each component is in [-1, 1].

        Only the distance from the centre is reshaped; the direction is kept.
        Per-axis curves would instead bend diagonal movements towards the
        axes and make the deadzone a square.

        Square-gate corners can report a magnitude above 1 (for example
        (1, 1) has magnitude 1.41); that is clamped to 1 before shaping, so
        the output never leaves the unit circle.
        """
        r = math.hypot(x, y)
        if r == 0.0:
            return 0.0, 0.0
        out = self.apply(min(r, 1.0))
        scale = out / r
        return x * scale, y * scale

    @classmethod
    def from_profile(cls, profile) -> "ResponseCurve":
        """Build from a :class:`gamepad_editor.config.AxisProfile` (or any object
        with the same attributes; typed loosely to avoid an import cycle)."""
        return cls(
            mode=profile.mode,
            exponent=profile.exponent,
            points=profile.points,
            inner_deadzone=profile.inner_deadzone,
            outer_deadzone=profile.outer_deadzone,
            anti_deadzone=profile.anti_deadzone,
        )
