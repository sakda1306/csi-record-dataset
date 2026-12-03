"""CSI amplitude helpers and the per-take quality check."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np

from .csi_serial import Frame, LinkStats

# Raw CSI order from the ESP32 is subcarrier 0..31 then -32..-1.
# The 52 data subcarriers of HT20 L-LTF are -26..-1 and 1..26.
DATA_SC = np.r_[38:64, 1:27]
N_SC = 64
MOTION_BLOCK_S = 0.25


def amplitudes(f: Frame) -> np.ndarray:
    """|H| of all 64 subcarriers in raw order (float32)."""
    iq = np.frombuffer(f.csi[: 2 * N_SC], dtype=np.int8).astype(np.float32)
    amp = np.hypot(iq[0::2], iq[1::2])
    if amp.size < N_SC:
        amp = np.pad(amp, (0, N_SC - amp.size))
    return amp


def motion_blocks(amp_data: np.ndarray, rate_hz: float) -> np.ndarray:
    """Motion per 0.25 s block: std over time of each data subcarrier, averaged."""
    n = max(2, int(rate_hz * MOTION_BLOCK_S))
    k = amp_data.shape[0] // n
    if k == 0:
        return np.zeros(0)
    blocks = amp_data[: k * n].reshape(k, n, -1)
    return blocks.std(axis=1).mean(axis=1)


EARLY_S = 0.5  # movement this long before the cue = started too early
END_MARGIN_S = 0.5  # movement still going this close to the end = not finished in the take
SPAN_LEVEL = 0.3  # the movement is where motion is above this share of (peak - still)


def action_span(mb: np.ndarray, bt: np.ndarray, still: float, cue_s: float) -> tuple[float, float]:
    """Estimated start and end (s from the take start) of the movement after the cue.

    Searches from 1 s before the cue, around the strongest motion block after the cue, for the
    run of blocks above still + SPAN_LEVEL * (peak - still), allowing short dips of up to 0.5 s.
    """
    lo = int(np.searchsorted(bt, cue_s - 1.0))
    peak_i = lo + int(np.argmax(mb[lo:]))
    thr = still + SPAN_LEVEL * (float(mb[peak_i]) - still)
    above = mb > thr
    gap = round(0.5 / MOTION_BLOCK_S)
    s = peak_i
    while s - 1 >= lo and any(above[max(lo, s - 1 - gap) : s]):
        s -= 1
        while not above[s]:
            s -= 1
    e = peak_i
    while e + 1 < mb.size and any(above[e + 1 : e + 2 + gap]):
        e += 1
        while not above[e]:
            e += 1
    return round(float(bt[s]), 2), round(float(bt[e] + MOTION_BLOCK_S), 2)


def dedupe(frames: Sequence[tuple[float, Frame]], rate_hz: float):
    """Drops retransmissions; returns (kept frames, LinkStats)."""
    st = LinkStats(rate_hz=rate_hz)
    kept = [(t, f) for t, f in frames if st.add(f)]
    return kept, st


def evaluate(
    frames: Sequence[tuple[float, Frame]],
    duration_s: float,
    cue_offset_s: float | None,
    expect_motion: bool,
    cfg,
    checksum_errors: int = 0,
    ends_still: bool = True,
    gw_lost: int = 0,
    lags_s: Sequence[float] = (),
) -> dict:
    """Quality of one take. frames are (host time relative to take start, Frame)."""
    kept, st = dedupe(frames, cfg.rate_hz)
    # packets lost between the Pi and the PC also show up as air/uart gaps: split them out
    air_lost = max(0, st.air_lost - gw_lost)
    total = len(kept) + st.air_lost
    q: dict = {
        "frames": len(kept),
        "frames_expected": round(cfg.rate_hz * duration_s),
        "duplicates": st.duplicates,
        "air_lost": air_lost,
        "air_loss_pct": round(100.0 * air_lost / total if total else 0.0, 2),
        "gw_lost": gw_lost,
        "total_loss_pct": round(st.air_loss_pct, 2),
        "uart_lost": max(0, st.uart_lost - gw_lost),
        "lag_p99_ms": round(float(np.percentile(lags_s, 99)) * 1000, 1) if len(lags_s) else None,
        "resyncs": st.resyncs,
        "checksum_errors": checksum_errors,
        "first_word_invalid": st.first_word_invalid,
        "rate_hz": round(len(kept) / duration_s, 1),
    }
    reasons: list[str] = []
    warnings: list[str] = []

    if len(kept) < 3:
        q.update(
            verdict="fail",
            reasons=["ไม่มีข้อมูลจาก Rx"],
            warnings=[],
            motion_ratio=None,
            action_start_s=None,
            action_end_s=None,
        )
        return q

    # gaps by host time, including the start and end of the take
    t = np.array([x for x, _ in kept])
    edges = np.concatenate(([0.0], t, [duration_s]))
    gaps_ms = np.diff(edges) * 1000
    inner_ms = np.diff(t) * 1000
    rssi = np.array([f.rssi for _, f in kept])
    q.update(
        gap_max_ms=round(float(gaps_ms.max()), 1),
        gaps_over_50ms=int((inner_ms > 50).sum()),
        rssi_median=int(np.median(rssi)),
        rssi_min=int(rssi.min()),
    )

    if q["rate_hz"] < cfg.min_rate_hz:
        reasons.append(f"อัตรา {q['rate_hz']} Hz ต่ำกว่า {cfg.min_rate_hz:g} Hz")
    if q["total_loss_pct"] > cfg.max_air_loss_pct:
        reasons.append(f"เฟรมหาย {q['total_loss_pct']} % เกิน {cfg.max_air_loss_pct:g} %")
    if q["gap_max_ms"] > cfg.max_gap_ms:
        reasons.append(f"สัญญาณขาดช่วง {q['gap_max_ms']:.0f} ms เกิน {cfg.max_gap_ms:g} ms")
    if checksum_errors:
        reasons.append(f"checksum ผิด {checksum_errors} เฟรม (สาย USB?)")
    if q["uart_lost"]:
        warnings.append(f"เฟรมหายที่ serial {q['uart_lost']} เฟรม")
    if st.resyncs:
        warnings.append("Tx รีบูตหรือลำดับเฟรมกระโดดระหว่างบันทึก")

    q["motion_ratio"] = None
    q["action_start_s"] = q["action_end_s"] = None
    if cue_offset_s is not None:
        amp = np.array([amplitudes(f)[DATA_SC] for _, f in kept])
        mb = motion_blocks(amp, cfg.rate_hz)
        if mb.size:
            bt = np.arange(mb.size) * MOTION_BLOCK_S
            before = mb[(bt >= 0.5) & (bt + MOTION_BLOCK_S <= cue_offset_s)]
            after = mb[(bt >= cue_offset_s) & (bt < cue_offset_s + 4.0)]
            if before.size and after.size:
                ratio = float(after.max() / max(float(np.median(before)), 1e-6))
                q["motion_ratio"] = round(ratio, 2)
                if expect_motion and ratio < cfg.min_motion_ratio:
                    warnings.append(f"แทบไม่เห็นการเคลื่อนไหวหลังสัญญาณ (x{ratio:.1f}) ทำท่าทันไหม?")
                elif expect_motion:
                    span = action_span(mb, bt, float(np.median(before)), cue_offset_s)
                    q["action_start_s"], q["action_end_s"] = span
                    if span[0] < cue_offset_s - EARLY_S:
                        warnings.append(f"เริ่มขยับก่อนสัญญาณ ({span[0]:.1f} s) ยืนนิ่งรอสัญญาณ")
                    if ends_still and span[1] > duration_s - END_MARGIN_S:
                        warnings.append("ท่ายังไม่จบตอนหยุดบันทึก (ท่าอาจไม่ครบในช่วงบันทึก)")

    q["verdict"] = "fail" if reasons else "pass"
    q["reasons"] = reasons
    q["warnings"] = warnings
    return q
