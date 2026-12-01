"""Heatmaps of recorded takes, with background subtraction."""

import base64
import json

import numpy as np

from csirec import heatmap
from csirec.csi_serial import Frame, encode_frame
from csirec.quality import DATA_SC, N_SC


def write_take(root, stem, levels, label="fall", baseline=None):
    """levels: one amplitude per sample, spread evenly over 4 s, same on every subcarrier."""
    folder = root / "s" / "p01"
    folder.mkdir(parents=True, exist_ok=True)
    head = "Timestamp,RSSI," + ",".join(f"Sub_{i}" for i in range(N_SC))
    rows = [
        f"{1000 + k * 4 / len(levels):.6f},-40," + ",".join([f"{v}"] * N_SC)
        for k, v in enumerate(levels)
    ]
    (folder / f"{stem}.csv").write_text("\n".join([head, *rows]) + "\n", encoding="utf-8")
    meta = {
        "t_start": 1000.0,
        "duration_s": 4.0,
        "label": label,
        "baseline_file": baseline,
        "recorded_at": "2026-12-01T10:00:00+07:00",
        "cue": None,
    }
    p = folder / f"{stem}.json"
    p.write_text(json.dumps(meta), encoding="utf-8")
    return p


def grid(view, key):
    return np.frombuffer(base64.b64decode(view[key]), np.uint8).reshape(view["bins"], view["nsc"])


def test_background_is_the_baseline_median(tmp_path):
    write_take(tmp_path, "base", [10, 10, 10, 90], label="none")  # median 10, mean 30
    p = write_take(tmp_path, "take", [15] * 8, baseline="s/p01/base.bin")
    v = heatmap.take_view(tmp_path, p)
    assert v["nsc"] == len(DATA_SC) == 52 and v["warning"] is None and v["error"] is None
    assert v["baseline"]["name"] == "base"
    assert (grid(v, "sub") == round((15 - 10 + 10) / 20 * 254)).all()
    assert (grid(v, "raw") == 254).all() and v["raw_max"] == 15


def test_no_baseline_warns_and_shows_raw(tmp_path):
    v = heatmap.take_view(tmp_path, write_take(tmp_path, "take", [15] * 8))
    assert v["sub"] is None and v["raw"] and "baseline" in v["warning"]


def test_missing_baseline_file_warns(tmp_path):
    p = write_take(tmp_path, "take", [15] * 8, baseline="s/p01/gone.bin")
    v = heatmap.take_view(tmp_path, p)
    assert v["sub"] is None and "gone" in v["warning"] and v["raw"]


def test_baseline_take_itself_does_not_warn(tmp_path):
    v = heatmap.take_view(tmp_path, write_take(tmp_path, "base", [10] * 8, label="none"))
    assert v["sub"] is None and v["warning"] is None


def test_long_take_is_binned_and_gaps_are_marked(tmp_path):
    p = write_take(tmp_path, "take", [10] * 1000)
    assert heatmap.take_view(tmp_path, p)["bins"] == 250
    csv_path = p.with_suffix(".csv")
    lines = csv_path.read_text(encoding="utf-8").splitlines()
    csv_path.write_text("\n".join(lines[:501]) + "\n", encoding="utf-8")  # only the first 2 s
    v = heatmap.take_view(tmp_path, p)
    assert v["bins"] == 250 and (grid(v, "raw")[-10:] == heatmap.GAP).all()
    assert (grid(v, "raw")[:100] != heatmap.GAP).all()


def test_reads_the_raw_frames_when_there_is_no_csv(tmp_path):
    p = write_take(tmp_path, "take", [10] * 8)
    p.with_suffix(".csv").unlink()
    iq = np.zeros(128, np.int8)
    iq[1::2] = 12  # |H| = 12 on every subcarrier
    frames = [Frame(0, i, i, i * 500_000, -40, 6, iq.tobytes()) for i in range(8)]
    p.with_suffix(".bin").write_bytes(b"".join(map(encode_frame, frames)))
    v = heatmap.take_view(tmp_path, p)
    assert v["error"] is None and v["raw_max"] == 12


def test_a_changed_file_is_read_again(tmp_path):
    p = write_take(tmp_path, "take", [10] * 8)
    assert heatmap.take_view(tmp_path, p)["raw_max"] == 10
    write_take(tmp_path, "take", [200] * 9)
    assert heatmap.take_view(tmp_path, p)["raw_max"] == 200


def test_empty_or_broken_files_give_an_error_not_an_exception(tmp_path):
    p = write_take(tmp_path, "take", [10] * 8)
    for text in ("", "Timestamp,RSSI\n1000,", "garbage"):
        p.with_suffix(".csv").write_text(text, encoding="utf-8")
        v = heatmap.take_view(tmp_path, p)
        assert v["error"] and v["raw"] is None
    p.write_text("{", encoding="utf-8")
    assert heatmap.take_view(tmp_path, p)["error"]


def test_baseline_outside_the_dataset_is_not_read(tmp_path):
    root = tmp_path / "data"
    write_take(tmp_path, "base", [10] * 8, label="none")  # outside root
    p = write_take(root, "take", [15] * 8, baseline="../s/p01/base.bin")
    v = heatmap.take_view(root, p)
    assert v["sub"] is None and v["warning"]
