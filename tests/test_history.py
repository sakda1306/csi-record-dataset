"""The history of recorded takes and what serves it."""

import json
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from urllib.parse import quote

import pytest
from test_core import make_cfg
from test_summary import meta_of, recorded

from csirec import history
from csirec import server as server_mod
from csirec.engine import CommandError, Engine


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


TAKE = "test/p01/a_p01_fall_01.json"
HEAT = "/api/heatmap?id=" + quote(TAKE, safe="")


@contextmanager
def serve(cfg, monkeypatch, local, view_only=False):
    """The real server on a free port; yields get(path, headers) -> (status, headers, body)."""
    monkeypatch.setattr(server_mod, "_is_local", lambda addr: local)
    object.__setattr__(cfg, "host", "127.0.0.1")
    object.__setattr__(cfg, "port", 0)
    object.__setattr__(cfg, "pin", "1234")
    srv = server_mod.make_server(Engine(cfg, "", view_only=view_only))
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def get(path, headers=None):
        url = f"http://127.0.0.1:{srv.server_address[1]}{path}"
        try:
            with urllib.request.urlopen(
                urllib.request.Request(url, headers=headers or {}), timeout=5
            ) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    try:
        yield get
    finally:
        srv.shutdown()
        srv.server_close()


def test_history_needs_pin_from_other_devices(tmp_path, monkeypatch):
    cfg, _, _ = recorded(tmp_path, reps=1)
    with serve(cfg, monkeypatch, local=False) as get:
        for path in ("/api/history", HEAT):
            for headers in (None, {"X-Pin": "0000"}, {"X-Pin": "%E0%B8%81"}):
                status, _, body = get(path, headers)
                assert status == 403 and b"p01" not in body
            assert get(path, {"X-Pin": "1234"})[0] == 200


def test_local_needs_no_pin(tmp_path, monkeypatch):
    cfg, _, _ = recorded(tmp_path, reps=1)
    with serve(cfg, monkeypatch, local=True) as get:
        status, _, body = get("/api/history")
        assert status == 200 and [t["id"] for t in json.loads(body)["takes"]] == [TAKE]
        status, _, body = get(HEAT)
        assert status == 200 and json.loads(body)["raw"]


def test_heatmap_outside_dataset_is_404(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    (tmp_path / "secret.json").write_text('{"x": "TOPSECRET"}', encoding="utf-8")
    with serve(cfg, monkeypatch, local=True) as get:
        for bad in ("../secret.json", str(tmp_path / "secret.json"), ""):
            status, _, body = get("/api/heatmap?id=" + quote(bad, safe=""))
            assert status == 404 and b"TOPSECRET" not in body


def test_view_only_refuses_commands(tmp_path):
    e = Engine(make_cfg(tmp_path), "", view_only=True)
    for call in (
        lambda: e.command("start", {"room": "a", "volunteer": "p01", "activity": "fall"}),
        lambda: e.set_plan({}),
        e.reset_plan,
    ):
        with pytest.raises(CommandError, match="ดูอย่างเดียว"):
            call()
    assert e._build_snapshot(time.time())["view_only"] is True
    assert Engine(make_cfg(tmp_path), "TEST")._build_snapshot(time.time())["view_only"] is False


def test_view_only_does_not_open_a_port(tmp_path):
    e = Engine(make_cfg(tmp_path), "", view_only=True)
    e.start()
    try:
        names = {t.name for t in threading.enumerate()}
        assert "tick" in names and "capture" not in names
    finally:
        e.stop()


def test_record_view_only_creates_no_session_folder(tmp_path, monkeypatch):
    import record

    make_cfg(tmp_path)  # writes test.toml
    with (tmp_path / "test.toml").open("a", encoding="utf-8") as fh:
        fh.write("[server]\nport = 18799\n")  # not the port a running recorder holds
    opened = []

    def stop(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(record.time, "sleep", stop)
    monkeypatch.setattr(record.webbrowser, "open", opened.append)
    monkeypatch.setattr(record, "find_rx", lambda *_: pytest.fail("looked for a board"))
    argv = ["record.py", "--config", str(tmp_path / "test.toml"), "--view-only"]
    monkeypatch.setattr(record.sys, "argv", argv)
    assert record.main() == 0
    assert opened[0].endswith("/history")
    assert not (tmp_path / "data" / "test").exists()


def test_server_serves_takes_script(tmp_path, monkeypatch):
    with serve(make_cfg(tmp_path), monkeypatch, local=False) as get:
        status, headers, body = get("/takes.js")
        assert status == 200 and headers["Content-Type"].startswith("text/javascript")
        assert b"function heatColor" in body


def test_server_serves_history_page(tmp_path, monkeypatch):
    with serve(make_cfg(tmp_path), monkeypatch, local=False) as get:
        status, headers, body = get("/history")  # the page itself holds no data
        assert status == 200 and headers["Content-Type"].startswith("text/html")
        assert b"<html" in body and b"/takes.js" in body
