from __future__ import annotations

import random
from itertools import pairwise

import pytest

from csirec.clock import TIMING, AnchorClock, make_clock


def test_constant_delay_with_jitter_keeps_rx_spacing():
    c = AnchorClock(10.0)
    rng = random.Random(1)
    jit = [0.0] + [rng.choice([0, 0, 0, 0.3, 0.8]) for _ in range(2999)]  # first frame on time
    out = [c.frame_time(100 + i / 100 + 0.005 + jit[i], i * 10_000) for i in range(3000)]
    assert all(abs((b - a) - 0.01) < 1e-6 for a, b in pairwise(out))  # jitter does not move
    assert abs(out[0] - 100.005) < 0.01


def test_drift_is_corrected():
    c = make_clock("udp")
    errs = []
    for i in range(360_000):  # 1 h at 100 Hz, Rx clock 100 ppm slow
        true = 1000 + i / 100
        t = c.frame_time(true + 0.005, int(i * 10_000 * (1 - 100e-6)))
        errs.append(abs(t - (true + 0.005)))
    assert max(errs[-1000:]) < 0.05


def test_rx_reboot_and_wrap_reanchor():
    c = AnchorClock(10.0)
    c.frame_time(50.0, 2**32 - 5_000)
    assert c.frame_time(50.01, 5_000) == pytest.approx(50.01, abs=1e-3)  # wrap: continuous
    assert c.frame_time(50.02, 3_000_000_000) == pytest.approx(50.02)  # reboot: jump, re-anchor


def test_serial_reanchors_beyond_max_lag():
    c = AnchorClock(TIMING["serial"].max_lag_s)
    c.frame_time(10.0, 0)
    assert c.frame_time(20.5, 10_000) == pytest.approx(20.5)  # > 10 s late: re-anchor
    assert c.frame_time(20.51, 20_000) == pytest.approx(20.51)


def congested(c, lag_s=0.15):
    """30 s at 100 Hz: on time (5 ms), then 8 s with every frame lag_s later, then on time.
    Returns |mapped time - true host time| of every frame."""
    errs = []
    for i in range(3000):
        true = 100 + i / 100 + 0.005
        late = lag_s if 1000 <= i < 1800 else 0.0
        errs.append(abs(c.frame_time(true + late, i * 10_000) - true))
    return errs


def test_udp_sustained_lag_moves_the_clock_by_at_most_the_cap():
    errs = congested(make_clock("udp"))
    assert max(errs) < 0.003  # one capped step (1 ms) at most, not the whole 150 ms


def test_serial_has_no_drift_step():
    c = make_clock("serial")
    errs = congested(c, lag_s=0.1)  # 0.1 s late stays inside the 0.25 s re-anchor limit
    assert max(errs) < 1e-6
    c = make_clock("serial")
    c.frame_time(10.0, 0)
    anchor = c._anchor
    for i in range(1, 2000):  # 20 s, every frame 50 ms late
        c.frame_time(10.0 + i / 100 + 0.05, i * 10_000)
    assert c._anchor == anchor


def test_udp_tracks_slow_drift_with_the_cap():
    c = make_clock("udp")
    errs = []
    for i in range(180_000):  # 30 min at 100 Hz, Rx clock 100 ppm slow
        true = 1000 + i / 100
        t = c.frame_time(true + 0.005, int(i * 10_000 * (1 - 100e-6)))
        errs.append(abs(t - (true + 0.005)))
    assert max(errs[-1000:]) < 0.03


def test_mode_timing_keeps_serial_limits():
    assert TIMING["serial"].max_lag_s == 10.0 and TIMING["serial"].finish_grace_s == 0.25
    assert TIMING["serial"].drift_step_max_s is None
    assert TIMING["udp"].drift_step_max_s == 0.001


def test_serial_survives_3s_pc_stall_without_compressing_timestamps():
    c = make_clock("serial")
    out = []
    # 1 s normal at 100 Hz (frames 0..99)
    for i in range(100):
        out.append(c.frame_time(100.0 + i * 0.01, i * 10_000))
    # PC stalls for 3 s; frames 100..399 arrive together in one burst at t=104.0
    for i in range(100, 400):
        out.append(c.frame_time(104.0, i * 10_000))
    # 1 s normal after stall (frames 400..499)
    for i in range(400, 500):
        out.append(c.frame_time(100.0 + i * 0.01, i * 10_000))
    assert all(abs((b - a) - 0.01) < 1e-6 for a, b in pairwise(out))
