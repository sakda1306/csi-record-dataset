"""The history of recorded takes and what serves it."""

import pytest
from test_core import make_cfg
from test_summary import meta_of, recorded

from csirec import history


def test_scan_reports_status_of_each_take(tmp_path):
    cfg, e, _ = recorded(tmp_path, reps=3)
    e.store.reject([meta_of(cfg, 1)], "คอม")
    labels = cfg.data_dir / "labels.csv"
    lines = labels.read_text(encoding="utf-8").splitlines(keepends=True)
    labels.write_text("".join(lines[:-1]), encoding="utf-8")  # take 3 left unlisted
    items = history.scan(cfg.data_dir)
    assert {(t["trial"], t["status"]) for t in items} == {
        (1, "discarded"),
        (2, "kept"),
        (3, "unlisted"),
    }
    assert all(t["volunteer"] == "p01" and t["date"] and not t["error"] for t in items)
    assert [t["recorded_at"] for t in items] == sorted(
        (t["recorded_at"] for t in items), reverse=True
    )


def test_broken_json_and_edited_exports(tmp_path):
    cfg, _, _ = recorded(tmp_path, reps=1)
    (cfg.data_dir / "test" / "p01" / "bad.json").write_text("{", encoding="utf-8")
    (cfg.data_dir / "test" / "p01" / "list.json").write_text("[]", encoding="utf-8")
    other = cfg.data_dir / "p01_edited_20261201" / "p01"
    other.mkdir(parents=True)
    (other / "x.json").write_text("{}", encoding="utf-8")
    items = history.scan(cfg.data_dir)
    assert len(items) == 3 and sum(bool(t["error"]) for t in items) == 2
    assert all(t["volunteer"] == "p01" for t in items)


def test_resolve_stays_inside_the_dataset(tmp_path):
    cfg, _, _ = recorded(tmp_path, reps=1)
    ok = "test/p01/a_p01_fall_01.json"
    assert history.resolve(cfg.data_dir, ok).name == "a_p01_fall_01.json"
    (tmp_path / "secret.json").write_text("{}", encoding="utf-8")
    for bad in (
        "../secret.json",
        "test/p01/../../../secret.json",
        str(tmp_path / "secret.json"),
        "test/p01/a_p01_fall_01.csv",
        "labels.csv",
        "",
        "test/p01/\0.json",
    ):
        with pytest.raises(ValueError):
            history.resolve(cfg.data_dir, bad)


def test_scan_of_an_empty_folder(tmp_path):
    assert history.scan(make_cfg(tmp_path).data_dir) == []
