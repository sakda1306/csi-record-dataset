"""Every saved take JSON records the recorder version and git state."""

from __future__ import annotations

import json
import subprocess

from test_engine_source import make_engine, run_take


def test_take_json_includes_recorder_info(tmp_path):
    e = make_engine(tmp_path, mode="serial")
    run_take(e)
    (p,) = (tmp_path / "data").rglob("*_fall_*.json")
    meta = json.loads(p.read_text(encoding="utf-8"))
    rec = meta["recorder"]
    assert rec["version"] == "0.2.0"
    assert "commit" in rec and "dirty" in rec


def test_recorder_info_handles_missing_git(monkeypatch):
    from csirec.version import recorder_info

    def no_git(*args, **kwargs):
        raise FileNotFoundError("git not found")

    monkeypatch.setattr(subprocess, "run", no_git)
    info = recorder_info()
    assert info == {"version": "0.2.0", "commit": None, "dirty": None}


def test_recorder_info_handles_non_git_dir(tmp_path):
    from csirec.version import recorder_info

    info = recorder_info(repo_root=tmp_path)
    assert info["commit"] is None
    assert info["dirty"] is None
