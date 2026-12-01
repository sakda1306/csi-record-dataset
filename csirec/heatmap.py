"""Heatmap of one recorded take for the web pages, with background subtraction.

Background subtraction is the same as tools/action-editor in the project repo: every data
subcarrier minus its median in the take's baseline_file (the empty room), drawn on a fixed
±10 scale so takes can be compared. The raw view spans 0 to the 98th percentile of the take.

Values are sent as one byte each (0..254, 255 = no frames), time first, so a page only has to
map bytes to colours.
"""

from __future__ import annotations

import base64
import csv
import json
import threading
from collections import OrderedDict
from pathlib import Path

import numpy as np

from .csi_serial import FrameReader
from .quality import DATA_SC, amplitudes, dedupe

N_BINS = 250
BG_RANGE = 10.0
GAP = 255
TOP = 254
CACHE_SIZE = 256

NO_BASELINE = "ยังไม่มี baseline ของห้องนี้ — แสดงสัญญาณดิบ"
_BAD_FILE = (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, csv.Error)

_cache: OrderedDict[tuple, dict] = OrderedDict()
_cache_lock = threading.Lock()


def _signal_path(take: Path) -> Path:
    p = take.with_suffix(".csv")
    return p if p.exists() else take.with_suffix(".bin")


def _load(path: Path, meta: dict) -> tuple[np.ndarray, np.ndarray]:
    """(seconds from the take start, amplitude of the data subcarriers) of every sample."""
    if path.suffix == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as fh:
            rows = csv.reader(fh)
            header = next(rows, [])
            cols = [header.index("Timestamp")] + [header.index(f"Sub_{i}") for i in DATA_SC]
            table = np.array([[float(r[c]) for c in cols] for r in rows if r])
        if not table.size:
            raise ValueError("ไฟล์ว่าง")
        return table[:, 0] - float(meta["t_start"]), table[:, 1:]
    frames, _ = FrameReader().feed(path.read_bytes())
    if not frames:
        raise ValueError("ไม่มีเฟรมในไฟล์")
    timed = [(((f.t_us - frames[0].t_us) % 2**32) / 1e6, f) for f in frames]
    kept, _ = dedupe(timed, float(meta.get("rate_hz_target") or 100.0))
    return (
        np.array([t for t, _ in kept]),
        np.array([amplitudes(f)[DATA_SC] for _, f in kept], dtype=float),
    )


def _bin(t: np.ndarray, amp: np.ndarray, duration_s: float) -> np.ndarray:
    """Mean amplitude per time bin over 0..duration_s; NaN where there are no samples."""
    n = min(N_BINS, len(t))
    at = np.clip((t / duration_s * n + 1e-6).astype(int), 0, n - 1)
    total = np.zeros((n, amp.shape[1]))
    count = np.zeros(n)
    np.add.at(total, at, amp)
    np.add.at(count, at, 1)
    with np.errstate(invalid="ignore", divide="ignore"):
        return total / count[:, None]


def _encode(grid: np.ndarray, lo: float, hi: float) -> str:
    q = np.round(np.clip((grid - lo) / (hi - lo), 0, 1) * TOP)
    q = np.where(np.isnan(grid), GAP, q)
    return base64.b64encode(q.astype(np.uint8).tobytes()).decode("ascii")


def _baseline_path(data_dir: Path, name: str) -> Path:
    path = (data_dir / name).resolve()
    if not path.is_relative_to(data_dir.resolve()):
        raise ValueError("อยู่นอกโฟลเดอร์ dataset")
    return path


def _stamp(path: Path | None) -> tuple:
    try:
        st = path.stat()
    except (OSError, AttributeError):
        return (str(path),)
    return (str(path), st.st_mtime_ns, st.st_size)


def _empty(error: str | None) -> dict:
    return {
        "duration_s": None,
        "cue_s": None,
        "action_start_s": None,
        "action_end_s": None,
        "bins": 0,
        "nsc": len(DATA_SC),
        "raw": None,
        "raw_max": 0,
        "sub": None,
        "baseline": None,
        "warning": None,
        "error": error,
    }


def _compute(data_dir: Path, json_path: Path, meta: dict, baseline: Path | None) -> dict:
    view = _empty(None)
    duration = float(meta["duration_s"])
    t, amp = _load(_signal_path(json_path), meta)
    top = max(float(np.percentile(amp, 98)), 1e-6)
    grid = _bin(t, amp, duration)
    view.update(
        duration_s=duration,
        cue_s=(meta.get("cue") or {}).get("offset_s"),
        action_start_s=meta.get("action_start_s"),
        action_end_s=meta.get("action_end_s"),
        bins=len(grid),
        raw=_encode(grid, 0.0, top),
        raw_max=round(top, 2),
    )
    if meta.get("label") == "none":  # the empty room itself
        return view
    name = meta.get("baseline_file")
    if not name:
        view["warning"] = NO_BASELINE
        return view
    stem = Path(name).stem
    try:
        if baseline is None:
            baseline = _baseline_path(data_dir, name)
        base_meta = json.loads(baseline.with_suffix(".json").read_text(encoding="utf-8"))
        _, base_amp = _load(_signal_path(baseline), base_meta)
    except _BAD_FILE as e:
        reason = "ไม่พบไฟล์" if isinstance(e, FileNotFoundError) else str(e)
        view["warning"] = f"อ่าน baseline {stem} ไม่ได้ ({reason}) — แสดงสัญญาณดิบ"
        return view
    view["sub"] = _encode(grid - np.median(base_amp, axis=0), -BG_RANGE, BG_RANGE)
    view["baseline"] = {"name": stem, "recorded_at": base_meta.get("recorded_at")}
    return view


def take_view(data_dir: Path, json_path: Path) -> dict:
    """What a page needs to draw one take. A broken or missing file is reported in "error",
    never raised: one bad take must not break the page."""
    try:
        meta = json.loads(json_path.read_text(encoding="utf-8"))
        name = meta.get("baseline_file")
        try:
            baseline = _baseline_path(data_dir, name) if name else None
        except _BAD_FILE:
            baseline = None
        signal = _signal_path(json_path)
        key = (
            _stamp(json_path),
            _stamp(signal),
            _stamp(_signal_path(baseline)) if baseline else (),
        )
        with _cache_lock:
            if key in _cache:
                _cache.move_to_end(key)
                return _cache[key]
        view = _compute(data_dir, json_path, meta, baseline)
    except _BAD_FILE as e:
        reason = "ไม่พบไฟล์" if isinstance(e, FileNotFoundError) else str(e)
        return _empty(f"อ่านข้อมูลไม่ได้: {reason}")
    with _cache_lock:
        _cache[key] = view
        while len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)
    return view
