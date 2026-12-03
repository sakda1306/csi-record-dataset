"""Frame clock: maps the receiver's microsecond clock (uint32, wraps) to host time."""

from __future__ import annotations

from dataclasses import dataclass

DRIFT_MIN_S = 0.02  # a window whose least lag is above this is treated as clock drift


@dataclass(frozen=True)
class ModeTiming:
    max_lag_s: float  # a frame later than this behind its arrival time starts a new anchor
    finish_grace_s: float  # how long to wait for late frames after a take ends
    # most the anchor may move per drift window (None: no drift step, as serial always was).
    # 1 ms per 5 s follows a receiver clock off by up to 200 ppm, but a burst of late
    # frames (Wi-Fi congestion) can only shift the frame times by that much.
    drift_step_max_s: float | None


TIMING = {"serial": ModeTiming(0.25, 0.25, None), "udp": ModeTiming(10.0, 1.0, 0.001)}


class AnchorClock:
    """Host time of a frame from the receiver clock. A frame can't be later than its
    arrival, so the anchor follows the least-delayed frame; a big jump (receiver
    reboot) starts a new anchor, and slow receiver-clock drift is trimmed per window
    (by at most drift_step_max_s; None turns the trim off)."""

    def __init__(
        self,
        max_lag_s: float,
        drift_step_max_s: float | None = None,
        drift_window_s: float = 5.0,
    ) -> None:
        self.max_lag_s = max_lag_s
        self.drift_step_max_s = drift_step_max_s
        self.drift_window_s = drift_window_s
        self.reset()

    def reset(self) -> None:
        self._anchor: tuple[float, int] | None = None
        self._win_start = 0.0
        self._win_min = float("inf")

    def frame_time(self, now: float, t_us: int) -> float:
        if self._anchor is not None:
            h0, u0 = self._anchor
            d = (t_us - u0) % 2**32
            if d >= 2**31:
                d -= 2**32
            t = h0 + d / 1e6
            if now - self.max_lag_s <= t <= now:
                if self.drift_step_max_s is not None:
                    self._trim_drift(now, h0, u0, now - t)
                return t
        self._anchor = (now, t_us)
        self._win_start, self._win_min = now, float("inf")
        return now

    def _trim_drift(self, now: float, h0: float, u0: int, lag: float) -> None:
        self._win_min = min(self._win_min, lag)
        if now - self._win_start >= self.drift_window_s:
            if self._win_min > DRIFT_MIN_S:
                self._anchor = (h0 + min(self._win_min, self.drift_step_max_s), u0)
            self._win_start, self._win_min = now, float("inf")


def make_clock(mode: str) -> AnchorClock:
    """The frame clock with the limits of a source mode ("serial" or "udp")."""
    timing = TIMING[mode]
    return AnchorClock(timing.max_lag_s, timing.drift_step_max_s)
