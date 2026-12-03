"""Rejecting kept takes and the review of a finished batch."""

import contextlib
import csv
import json
import os
import time

import pytest
from test_core import STEP_FALL, make_cfg, read_labels, run_batch, run_take, started

from csirec.engine import CommandError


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


def snap(e):
    return e._build_snapshot(time.time())


def in_summary(tmp_path, reps=2):
    cfg = make_cfg(tmp_path)
    e, i = started(cfg)
    e.command("start", {"room": "a", "volunteer": "p01", "activity": "fall", "reps": reps})
    for k in range(reps):
        i = run_take(e, i)
        if k < reps - 1:
            e._advance(e.phase_end + 0.01)
    return cfg, e, i


def test_full_batch_opens_summary_with_everything_ticked(tmp_path):
    _, e, _ = in_summary(tmp_path)
    s = snap(e)["summary"]
    assert e.phase == "summary"
    assert [(t["take_id"], t["keep"]) for t in s["takes"]] == [
        ("p01/a_p01_fall_01", True),
        ("p01/a_p01_fall_02", True),
    ]
    assert s["takes"][0]["id"] == "test/p01/a_p01_fall_01.json"
    for action in ("start", "stop"):
        with pytest.raises(CommandError, match="สรุปผล"):
            e.command(action, {"room": "a", "volunteer": "p01", "activity": "fall"})
    with pytest.raises(CommandError):
        e.set_plan({})


def test_unticked_take_is_discarded_on_confirm(tmp_path):
    cfg, e, _ = in_summary(tmp_path)
    sid = snap(e)["summary"]["id"]
    e.command("mark", {"summary_id": sid, "take_id": "p01/a_p01_fall_02", "keep": False})
    assert len(read_labels(cfg)) == 2  # nothing moves before confirm
    e.command("confirm", {"summary_id": sid, "drop": ["p01/a_p01_fall_02"]})
    assert e.phase == "idle" and e.snapshot()["summary"] is None
    assert [r["trial"] for r in read_labels(cfg)] == ["1"]
    assert e.counts[("a", "p01", "fall")] == 1
    assert e.last_result["status"] == "discarded"


def test_stale_confirm_is_refused(tmp_path):
    cfg, e, _ = in_summary(tmp_path)
    sid = snap(e)["summary"]["id"]
    e.command("mark", {"summary_id": sid, "take_id": "p01/a_p01_fall_01", "keep": False})
    with pytest.raises(CommandError):
        e.command("confirm", {"summary_id": sid, "drop": []})
    with pytest.raises(CommandError):
        e.command("confirm", {"summary_id": sid + 1, "drop": ["p01/a_p01_fall_01"]})
    with pytest.raises(CommandError):
        e.command("confirm", {"summary_id": sid})  # no list at all
    assert e.phase == "summary" and len(read_labels(cfg)) == 2


def test_locked_csv_keeps_the_summary_open(tmp_path, monkeypatch):
    _, e, _ = in_summary(tmp_path)
    sid = snap(e)["summary"]["id"]
    e.command("mark", {"summary_id": sid, "take_id": "p01/a_p01_fall_01", "keep": False})

    def locked(*a):
        raise PermissionError("in use")

    monkeypatch.setattr(e.store, "reject", locked)
    with pytest.raises(CommandError):
        e.command("confirm", {"summary_id": sid, "drop": ["p01/a_p01_fall_01"]})
    assert e.phase == "summary"


def test_stop_after_one_kept_take_still_shows_summary(tmp_path):
    cfg = make_cfg(tmp_path)
    e, i = started(cfg)
    e.command("start", {"room": "a", "volunteer": "p01", "step": STEP_FALL})
    run_take(e, i)
    e.command("stop", {})
    assert e.phase == "summary" and len(snap(e)["summary"]["takes"]) == 1


def test_discard_and_stop_shows_summary_of_the_kept_takes(tmp_path):
    cfg = make_cfg(tmp_path, auto="false")
    e, i = started(cfg)
    e.command("start", {"room": "a", "volunteer": "p01", "activity": "fall", "reps": 3})
    i = run_take(e, i)
    e.command("keep", {})
    e._advance(e.phase_end + 0.01)
    run_take(e, i)
    e.command("discard", {})
    assert e.phase == "summary" and len(snap(e)["summary"]["takes"]) == 1


def test_batch_with_nothing_kept_goes_straight_to_idle(tmp_path):
    cfg = make_cfg(tmp_path, auto="false")
    e, i = started(cfg)
    e.command("start", {"room": "a", "volunteer": "p01", "activity": "fall", "reps": 1})
    run_take(e, i)
    e.command("discard", {})
    assert e.phase == "idle" and snap(e)["summary"] is None


def test_closing_during_summary_keeps_the_takes(tmp_path):
    cfg, e, _ = in_summary(tmp_path)
    e.stop()
    assert len(read_labels(cfg)) == 2
    assert any("ยังอยู่ใน dataset" in line for line in e.log)


@pytest.mark.parametrize(
    "broken",
    [
        b"file,room,volunteer,action,label,trial\r\nx,a,p01,fall\r\n",  # a short row
        "file,room,volunteer,action,label,trial,note\r\nx,a,p01,fall,fall,1,ลื่น\r\n".encode(
            "cp874"
        ),  # re-saved by Excel in the Thai code page
        None,  # the synced drive refuses the read
    ],
)
def test_take_is_saved_when_labels_cannot_be_read(tmp_path, monkeypatch, broken):
    cfg = make_cfg(tmp_path)
    e, i = started(cfg)
    e.command("start", {"room": "a", "volunteer": "p01", "activity": "fall", "reps": 1})
    if broken is None:

        def refuse(*_):
            raise OSError(35, "Resource deadlock avoided")

        monkeypatch.setattr(e.store, "next_trial", refuse)
    else:
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        (cfg.data_dir / "labels.csv").write_bytes(broken)
    with contextlib.suppress(UnicodeDecodeError):  # appending the row: the tick loop catches it
        run_take(e, i)
    assert (cfg.data_dir / "test" / "p01" / "a_p01_fall_01.bin").exists()
    assert any("labels.csv" in line for line in e.log)
