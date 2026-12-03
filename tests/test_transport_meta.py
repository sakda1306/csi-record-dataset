"""Quality and saved files record the transport (serial or UDP)."""

import csv
import json
import time

import pytest
from test_core import STEP_BASELINE, frame, make_cfg
from test_engine_source import Sim, make_engine, run_take, start_batch

from csirec.quality import evaluate
from csirec.storage import MANIFEST_FIELDS


def frames_with_rx_gap(gap, n=1000):
    """n frames at 100 Hz where `gap` rx_seq/uart_seq values are missing after frame 500."""
    out = []
    for i in range(n):
        k = i + (gap if i >= 500 else 0)
        out.append((i * 0.01, frame(k, k * 10_000)))
    return out


def manifest_dir(tmp_path):
    return tmp_path / "data" / "test"


def read_manifest(tmp_path):
    with (manifest_dir(tmp_path) / "manifest.csv").open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def only_json(tmp_path):
    (p,) = (tmp_path / "data").rglob("*_fall_*.json")
    return p


def write_old_manifest(tmp_path, rows):
    old = MANIFEST_FIELDS[:-1]
    d = manifest_dir(tmp_path)
    d.mkdir(parents=True, exist_ok=True)
    with (d / "manifest.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=old)
        w.writeheader()
        for i in range(rows):
            w.writerow({k: f"old{i}" for k in old})


def confirm_summary(e):
    if e.phase == "summary":
        e.command("confirm", {"summary_id": e.summary["id"], "drop": []}, "local")
    assert e.phase == "idle"


def record_baseline(e):
    now = time.time()
    e._sim = Sim(e, now - 1.0)
    while e._sim.t < now:
        e._sim.step()
    e.command("start", {"room": "a", "volunteer": "p01", "step": STEP_BASELINE}, "local")
    run_take(e)
    assert ("a", "p01") in e.baselines
    confirm_summary(e)


def test_evaluate_splits_gateway_loss(tmp_path):
    frames = frames_with_rx_gap(gap=30)
    q = evaluate(
        frames, 10.0, None, False, make_cfg(tmp_path), gw_lost=30, lags_s=[0.01] * 98 + [0.8] * 2
    )
    assert (q["gw_lost"], q["air_lost"], q["uart_lost"]) == (30, 0, 0)
    assert q["total_loss_pct"] == pytest.approx(100 * 30 / (len(frames) + 30), abs=0.01)
    assert q["lag_p99_ms"] == pytest.approx(800, abs=10)


def test_evaluate_serial_unchanged(tmp_path):
    frames = frames_with_rx_gap(gap=5)
    q = evaluate(frames, 10.0, None, False, make_cfg(tmp_path))
    assert q["air_lost"] == 5 and q["gw_lost"] == 0 and q["total_loss_pct"] == q["air_loss_pct"]
    assert q["lag_p99_ms"] is None


def test_gateway_loss_still_fails_on_total(tmp_path):
    frames = frames_with_rx_gap(gap=300)
    q = evaluate(frames, 10.0, None, False, make_cfg(tmp_path), gw_lost=300)
    assert q["air_loss_pct"] == 0 and q["verdict"] == "fail"
    assert any(r.startswith("เฟรมหาย") for r in q["reasons"])


def test_udp_take_json_and_manifest(tmp_path):
    e = make_engine(tmp_path, mode="udp", udp_label="192.168.1.50")
    run_take(e)
    meta = json.loads(only_json(tmp_path).read_text(encoding="utf-8"))
    assert meta["transport"] == "udp" and meta["gateway"] == {"ip": "192.168.1.50"}
    assert meta["quality"]["lag_p99_ms"] is not None
    assert read_manifest(tmp_path)[-1]["transport"] == "udp"


def test_serial_take_json_has_no_gateway(tmp_path):
    e = make_engine(tmp_path, mode="serial")
    run_take(e)
    meta = json.loads(only_json(tmp_path).read_text(encoding="utf-8"))
    assert meta["transport"] == "serial" and meta["gateway"] is None


def test_old_manifest_gets_transport_column(tmp_path):
    write_old_manifest(tmp_path, rows=2)
    e = make_engine(tmp_path, mode="serial")
    run_take(e)
    rows = read_manifest(tmp_path)
    assert [r["transport"] for r in rows] == ["serial", "serial", "serial"]
    assert rows[0]["take_id"] == "old0"
    assert not list(manifest_dir(tmp_path).glob("manifest_old_*"))


def test_other_header_mismatch_is_still_set_aside(tmp_path):
    d = manifest_dir(tmp_path)
    d.mkdir(parents=True)
    (d / "manifest.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    e = make_engine(tmp_path, mode="serial")
    run_take(e)
    assert len(list(d.glob("manifest_old_*"))) == 1
    assert len(read_manifest(tmp_path)) == 1


def test_mixed_round_warns(tmp_path):
    e = make_engine(tmp_path, mode="serial")
    record_baseline(e)
    e.command("source", {"mode": "udp"}, "local")
    start_batch(e)
    assert any("baseline เก็บผ่าน" in line for line in e.log)
    assert e.phase == "countdown"


def test_same_transport_round_does_not_warn(tmp_path):
    e = make_engine(tmp_path, mode="serial")
    record_baseline(e)
    start_batch(e)
    assert not any("baseline เก็บผ่าน" in line for line in e.log)


def test_missing_baseline_json_does_not_warn_or_fail(tmp_path):
    e = make_engine(tmp_path, mode="serial")
    record_baseline(e)
    (tmp_path / "data" / e.baselines[("a", "p01")]).with_suffix(".json").unlink()
    e.command("source", {"mode": "udp"}, "local")
    start_batch(e)
    assert not any("baseline เก็บผ่าน" in line for line in e.log)


def test_old_manifest_row_longer_than_header_is_set_aside_not_crashing(tmp_path):
    write_old_manifest(tmp_path, rows=1)
    path = manifest_dir(tmp_path) / "manifest.csv"
    with path.open("a", encoding="utf-8", newline="") as fh:
        fh.write(",".join(["x"] * (len(MANIFEST_FIELDS) + 2)) + "\r\n")  # extra cells
    e = make_engine(tmp_path, mode="serial")
    run_take(e)
    assert len(list(manifest_dir(tmp_path).glob("manifest_old_*"))) == 1
    assert [r["transport"] for r in read_manifest(tmp_path)] == ["serial"]


def test_failed_manifest_upgrade_leaves_file_intact_and_take_pending(tmp_path, monkeypatch):
    write_old_manifest(tmp_path, rows=2)
    path = manifest_dir(tmp_path) / "manifest.csv"
    before = path.read_bytes()

    def locked(src, dst):
        raise PermissionError("file is open in Excel")

    monkeypatch.setattr("csirec.storage.os.replace", locked)
    e = make_engine(tmp_path, mode="serial")
    with pytest.raises(PermissionError):
        run_take(e)
    assert path.read_bytes() == before
    assert not list(manifest_dir(tmp_path).glob("manifest_old_*"))
    assert not list(manifest_dir(tmp_path).glob("*.tmp"))
    assert e.pending is not None
