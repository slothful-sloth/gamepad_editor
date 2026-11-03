"""Unit tests for the curve maths (curves.py) and profile handling (config.py).

No hardware, evdev or GTK is needed; these run anywhere.
"""

import math

import pytest

from gamepad_editor.config import PRESETS, AxisProfile, Profile, load_profile, save_profile
from gamepad_editor.curves import (
    AxisRange,
    ResponseCurve,
    denormalize_bipolar,
    denormalize_unipolar,
    normalize_bipolar,
    normalize_unipolar,
    pchip_eval,
    pchip_slopes,
    sanitize_points,
)

XPAD_STICK = AxisRange(-32768, 32767)
BT_STICK = AxisRange(0, 65535)
XPAD_TRIGGER = AxisRange(0, 1023)


# ---------------------------------------------------------------- ranges
@pytest.mark.parametrize("rng", [XPAD_STICK, BT_STICK])
def test_bipolar_endpoints(rng):
    assert normalize_bipolar(rng.min, rng) == -1.0
    assert normalize_bipolar(rng.max, rng) == 1.0
    assert denormalize_bipolar(-1.0, rng) == rng.min
    assert denormalize_bipolar(1.0, rng) == rng.max


def test_bipolar_rest_value_is_exact():
    assert denormalize_bipolar(0.0, XPAD_STICK) == 0
    assert denormalize_bipolar(0.0, BT_STICK) in (32767, 32768)


@pytest.mark.parametrize("rng", [XPAD_STICK, BT_STICK])
def test_bipolar_round_trip(rng):
    for raw in range(rng.min, rng.max + 1, 997):
        assert abs(denormalize_bipolar(normalize_bipolar(raw, rng), rng) - raw) <= 1


def test_out_of_range_is_clamped():
    assert normalize_bipolar(10**6, XPAD_STICK) == 1.0
    assert denormalize_bipolar(5.0, XPAD_STICK) == 32767


def test_unipolar_round_trip():
    for raw in range(0, 1024):
        assert denormalize_unipolar(normalize_unipolar(raw, XPAD_TRIGGER), XPAD_TRIGGER) == raw


# ---------------------------------------------------------------- splines
def test_pchip_is_monotone_for_monotone_data():
    xs = [0.0, 0.2, 0.25, 0.8, 1.0]
    ys = [0.0, 0.0, 0.9, 0.95, 1.0]
    ms = pchip_slopes(xs, ys)
    prev = -1.0
    for i in range(2001):
        y = pchip_eval(xs, ys, ms, i / 2000)
        assert y >= prev - 1e-12
        prev = y


def test_pchip_interpolates_points():
    xs, ys = [0.0, 0.3, 0.7, 1.0], [0.0, 0.1, 0.9, 1.0]
    ms = pchip_slopes(xs, ys)
    for x, y in zip(xs, ys):
        assert pchip_eval(xs, ys, ms, x) == pytest.approx(y)


def test_sanitize_pins_endpoints_and_enforces_monotonicity():
    pts = sanitize_points([[0.5, 0.8], [0.3, 0.9], [0.0, 0.4], [1.0, 0.2]])
    assert pts[0] == (0.0, 0.0)
    assert pts[-1] == (1.0, 1.0)
    ys = [p[1] for p in pts]
    assert ys == sorted(ys)


def test_sanitize_limits_point_count():
    pts = sanitize_points([[i / 20, i / 20] for i in range(1, 20)])
    assert len(pts) <= 8


# ---------------------------------------------------------------- curves
@pytest.mark.parametrize("preset", list(PRESETS))
def test_presets_hit_endpoints_and_are_monotone(preset):
    profile = AxisProfile.from_dict(PRESETS[preset])
    c = ResponseCurve.from_profile(profile)
    assert c.apply(0.0) == 0.0
    assert c.apply(1.0) == pytest.approx(1.0)
    prev = 0.0
    for i in range(1001):
        y = c.apply(i / 1000)
        assert 0.0 <= y <= 1.0
        assert y >= prev - 1e-9
        prev = y


def test_exponent_two_at_half_travel_is_a_quarter():
    c = ResponseCurve(mode="exponent", exponent=2.0)
    assert c.apply(0.5) == pytest.approx(0.25, abs=1e-4)


def test_inner_deadzone():
    c = ResponseCurve(inner_deadzone=0.1)
    assert c.apply(0.1) == 0.0
    assert c.apply(0.0999) == 0.0
    assert c.apply(0.1001) > 0.0
    assert c.apply(0.55) == pytest.approx(0.5, abs=1e-4)


def test_outer_deadzone_saturates():
    c = ResponseCurve(outer_deadzone=0.1)
    assert c.apply(0.9) == pytest.approx(1.0)
    assert c.apply(0.95) == pytest.approx(1.0)
    assert c.apply(0.45) == pytest.approx(0.5, abs=1e-4)


def test_anti_deadzone_offsets_nonzero_output_only():
    c = ResponseCurve(anti_deadzone=0.2)
    assert c.apply(0.0) == 0.0
    assert c.apply(0.01) == pytest.approx(0.2 + 0.8 * 0.01, abs=1e-4)
    assert c.apply(1.0) == pytest.approx(1.0)


def test_radial_preserves_angle_and_caps_magnitude():
    c = ResponseCurve(mode="exponent", exponent=2.0)
    for angle in (0.1, 0.785, 2.0, -2.5):
        x, y = 0.6 * math.cos(angle), 0.6 * math.sin(angle)
        ox, oy = c.apply_stick(x, y)
        assert math.atan2(oy, ox) == pytest.approx(angle)
        assert math.hypot(ox, oy) == pytest.approx(0.36, abs=1e-4)
    # A square-gate corner (r > 1) never exceeds full output.
    ox, oy = c.apply_stick(1.0, 1.0)
    assert math.hypot(ox, oy) == pytest.approx(1.0)


def test_radial_center_is_zero():
    assert ResponseCurve().apply_stick(0.0, 0.0) == (0.0, 0.0)


# ---------------------------------------------------------------- config
def test_profile_round_trip(tmp_path):
    p = Profile()
    p.right_stick = AxisProfile(mode="points", points=[[0, 0], [0.4, 0.1], [1, 1]], inner_deadzone=0.05)
    path = tmp_path / "c.json"
    save_profile(p, path)
    q = load_profile(path)
    assert q.to_dict() == p.to_dict()


def test_invalid_config_falls_back_to_defaults(tmp_path):
    path = tmp_path / "c.json"
    path.write_text("{not json")
    assert load_profile(path).to_dict() == Profile().to_dict()
