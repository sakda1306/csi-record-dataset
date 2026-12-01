"""Rejecting kept takes and the review of a finished batch."""

import csv
import json
import os

import pytest
from test_core import make_cfg, read_labels, run_batch, started


def recorded(tmp_path, reps=2):
    cfg = make_cfg(tmp_path)
    e, i = started(cfg)
    e.command("start", {"room": "a", "volunteer": "p01", "activity": "fall", "reps": reps})
    i, _ = run_batch(e, i)
    return cfg, e, i


def meta_of(cfg, n):
    p = cfg.data_dir / "test" / "p01" / f"a_p01_fall_{n:02d}.json"
    return json.loads(p.read_text(encoding="utf-8"))


def test_reject_removes_rows_and_moves_files(tmp_path):
    cfg, e, _ = recorded(tmp_path, reps=3)
    labels = cfg.data_dir / "labels.csv"
    before = labels.read_bytes().splitlines(keepends=True)
    assert e.store.reject([meta_of(cfg, 2)], "คอม") == []
    assert labels.read_bytes().splitlines(keepends=True) == [before[0], before[1], before[3]]
    sess = cfg.data_dir / "test"
    rows = list(csv.DictReader((sess / "manifest.csv").open(encoding="utf-8")))
    assert [r["trial"] for r in rows] == ["1", "3"]
    assert not list((sess / "p01").glob("a_p01_fall_02.*"))
    moved = sorted((sess / "_discarded").glob("p01__a_p01_fall_02__*"))
    assert [p.suffix for p in moved] == [".bin", ".csv", ".json"]
    assert json.loads(moved[2].read_text(encoding="utf-8"))["discarded"]["by"] == "คอม"


def test_reject_keeps_a_quoted_multiline_note_intact(tmp_path):
    cfg, e, _ = recorded(tmp_path, reps=2)
    labels = cfg.data_dir / "labels.csv"
    text = labels.read_bytes().decode("utf-8")
    lines = text.splitlines(keepends=True)
    lines[2] = lines[2].rstrip("\r\n") + '"line one\nline two"\r\n'
    labels.write_bytes("".join(lines).encode("utf-8"))
    e.store.reject([meta_of(cfg, 1)], "คอม")
    assert labels.read_bytes() == (lines[0] + lines[2]).encode("utf-8")


def test_reject_moves_even_without_keep_discarded(tmp_path):
    cfg, e, _ = recorded(tmp_path, reps=1)
    object.__setattr__(e.store.cfg, "keep_discarded", False)
    e.store.reject([meta_of(cfg, 1)], "คอม")
    assert len(list((cfg.data_dir / "test" / "_discarded").iterdir())) == 3


def test_reject_changes_nothing_when_a_csv_is_locked(tmp_path, monkeypatch):
    cfg, e, _ = recorded(tmp_path)
    labels = cfg.data_dir / "labels.csv"
    manifest = cfg.data_dir / "test" / "manifest.csv"
    before = labels.read_bytes(), manifest.read_bytes()
    real = os.replace

    def locked(src, dst):
        if str(dst).endswith("manifest.csv"):
            raise PermissionError("in use")
        real(src, dst)

    monkeypatch.setattr(os, "replace", locked)
    with pytest.raises(OSError):
        e.store.reject([meta_of(cfg, 1)], "คอม")
    assert (labels.read_bytes(), manifest.read_bytes()) == before
    assert (cfg.data_dir / "test" / "p01" / "a_p01_fall_01.bin").exists()
    assert not list(cfg.data_dir.rglob("*.tmp"))


def test_labels_with_bom_still_work(tmp_path):
    cfg, e, _ = recorded(tmp_path)
    labels = cfg.data_dir / "labels.csv"
    labels.write_bytes(b"\xef\xbb\xbf" + labels.read_bytes())
    assert e.store.load_counts()[0][("a", "p01", "fall")] == 2
    assert e.store.next_trial("a", "p01", "fall") == 3
    e.store.reject([meta_of(cfg, 1)], "คอม")
    assert labels.read_bytes().startswith(b"\xef\xbb\xbffile,")
    assert e.store.load_counts()[0][("a", "p01", "fall")] == 1


def test_trial_does_not_repeat_after_a_gap_in_a_new_session(tmp_path):
    cfg, e, _ = recorded(tmp_path)
    e.store.reject([meta_of(cfg, 1)], "คอม")
    e2, i = started(make_cfg(tmp_path, session="test2"))
    e2.command("start", {"room": "a", "volunteer": "p01", "activity": "fall", "reps": 1})
    run_batch(e2, i)
    assert [r["trial"] for r in read_labels(cfg)] == ["2", "3"]
