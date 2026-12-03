"""Source picker helpers (web/source.js), run through node. Skipped without node."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parent.parent / "web" / "source.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def run_js(expr: str):
    script = f"const S = require({json.dumps(str(JS))});\nconsole.log(JSON.stringify({expr}));"
    out = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, check=True, encoding="utf-8"
    )
    return json.loads(out.stdout)


UDP_LINK = {
    "source": "udp",
    "sources": {
        "serial": {"ok": False, "label": "", "error": "ไม่เจอบอร์ด Rx", "rate_hz": 0},
        "udp": {"ok": True, "label": "192.168.1.50", "error": "", "rate_hz": 99},
    },
}


def test_buttons_disabled_while_recording():
    b = run_js(f"S.sourceButtons({json.dumps(UDP_LINK)}, 'recording')")
    assert [x["enabled"] for x in b] == [False, False] and [x["active"] for x in b] == [False, True]
    assert "ไม่เจอบอร์ด Rx" in b[0]["detail"] and "192.168.1.50" in b[1]["detail"]
    assert [x["mode"] for x in b] == ["serial", "udp"]
    assert [x["title"] for x in b] == ["USB Serial", "Raspberry Pi"]


def test_buttons_enabled_when_idle_and_detail_with_rate():
    b = run_js(f"S.sourceButtons({json.dumps(UDP_LINK)}, 'idle')")
    assert [x["enabled"] for x in b] == [True, True]
    assert b[1]["detail"] == "192.168.1.50 · 99 Hz" and b[1]["ok"] is True


def test_detail_without_label_or_error():
    serial = {"ok": True, "label": "", "error": "", "rate_hz": 0}
    link = {"source": "serial", "sources": {"serial": serial, "udp": {}}}
    b = run_js(f"S.sourceButtons({json.dumps(link)}, 'idle')")
    assert b[0]["detail"] == "ไม่มีข้อมูล" and b[1]["detail"] == "ไม่มีข้อมูล"


def test_link_line_udp():
    link = {"source": "udp", "port": "192.168.1.50", "port_ok": True, "status": "ok", "rate_hz": 99,
            "gw_loss_pct": 0.1, "lag_p99_ms": 120}
    want = "Pi 192.168.1.50: 99 Hz · หาย Pi→คอม 0.1% · หน่วง 120 ms"
    assert run_js(f"S.linkLine({json.dumps(link)})") == want


def test_link_line_serial():
    base = {"source": "serial", "port": "COM10", "port_ok": True, "status": "ok", "rate_hz": 100}
    def line(**kw):
        return run_js(f"S.linkLine({json.dumps({**base, **kw})})")

    assert line() == "Rx COM10: 100 Hz"
    assert line(port_ok=False) == "Rx COM10: ไม่ได้เชื่อมต่อ"
    assert line(status="none") == "Rx COM10: ไม่มีสัญญาณจาก Tx"


def test_link_line_udp_not_connected():
    link = {"source": "udp", "port": "", "port_ok": False, "status": "none", "rate_hz": 0}
    assert run_js(f"S.linkLine({json.dumps(link)})") == "Pi: ไม่ได้เชื่อมต่อ"


def test_phone_line_serial_keeps_the_old_strings():
    base = {"source": "serial", "port": "COM10", "port_ok": True, "status": "ok",
            "rate_hz": 100, "air_loss_pct": 1.4}

    def line(**kw):
        return run_js(f"S.phoneLinkLine({json.dumps({**base, **kw})})")

    assert line(port_ok=False) == "Rx ไม่ได้เชื่อมต่อ"
    assert line(status="none") == "ไม่มีสัญญาณจาก Tx"
    assert line() == "100 Hz · หาย 1%"
    assert line(air_loss_pct=None) == "100 Hz · หาย –%"


def test_phone_line_udp():
    link = {"source": "udp", "port": "192.168.1.50", "port_ok": True, "status": "ok",
            "rate_hz": 99, "gw_loss_pct": 0.1, "lag_p99_ms": 120}
    want = "Pi 192.168.1.50: 99 Hz · หาย Pi→คอม 0.1% · หน่วง 120 ms"
    assert run_js(f"S.phoneLinkLine({json.dumps(link)})") == want


FAKE_DOM = r"""
class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.attrs = {};
    this._text = ""; this.className = ""; this.disabled = false; this.onclick = null; }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() { return this._text + this.children.map((c) => c.textContent).join(""); }
  append(...nodes) { this.children.push(...nodes); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  querySelector(sel) { for (const c of this.children) { if (c.tag === sel) return c;
    const f = c.querySelector(sel); if (f) return f; } return null; }
}
globalThis.document = { createElement: (tag) => new Node(tag) };
const el = new Node("div");
const picked = [];
const link = (rate, udpOk) => ({ source: "serial", sources: {
  serial: { ok: true, label: "COM10", error: "", rate_hz: rate },
  udp: { ok: udpOk, label: "", error: udpOk ? "" : "ไม่มีข้อมูล", rate_hz: 0 } } });
"""


def run_dom(body: str):
    script = (
        f"const S = require({json.dumps(str(JS))});\n{FAKE_DOM}\n"
        f"const out = (() => {{ {body} }})();\nconsole.log(JSON.stringify(out));"
    )
    out = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, check=True, encoding="utf-8"
    )
    return json.loads(out.stdout)


def test_picker_updates_buttons_in_place_while_the_rate_changes():
    r = run_dom("""
      S.renderSourcePicker(el, link(99, false), "idle", (m) => picked.push(m));
      const [a, b] = el.children;
      S.renderSourcePicker(el, link(101, true), "idle", (m) => picked.push(m));
      const same = el.children[0] === a && el.children[1] === b;
      const detail = a.querySelector("small").textContent;
      const warn = b.querySelector("small").className;
      S.renderSourcePicker(el, link(100, true), "recording", (m) => picked.push(m));
      const disabled = el.children.map((x) => x.disabled);
      el.children[1].onclick(); el.children[0].onclick();
      return { same, detail, warn, disabled, picked, n: el.children.length };
    """)
    assert r["same"] is True and r["n"] == 2
    assert r["detail"] == "COM10 · 101 Hz" and r["warn"] == ""
    assert r["disabled"] == [True, True]
    assert r["picked"] == ["udp"]  # the active one (serial) does nothing


def test_picker_follows_the_active_source_without_rebuilding():
    r = run_dom("""
      S.renderSourcePicker(el, link(99, true), "idle", (m) => picked.push(m));
      const a = el.children[0];
      const l = link(99, true); l.source = "udp";
      S.renderSourcePicker(el, l, "idle", (m) => picked.push(m));
      el.children[0].onclick(); el.children[1].onclick();
      return { same: el.children[0] === a, cls: el.children.map((x) => x.className),
               pressed: el.children.map((x) => x.getAttribute("aria-pressed")), picked };
    """)
    assert r["same"] is True
    assert r["cls"] == ["src-btn btn-ghost", "src-btn btn-ok"]
    assert r["pressed"] == ["false", "true"] and r["picked"] == ["serial"]


def test_picker_rebuilds_only_when_the_buttons_change():
    assert run_js("S.pickerNeedsRebuild('serial,udp', [{mode: 'serial'}, {mode: 'udp'}])") is False
    assert run_js("S.pickerNeedsRebuild(undefined, [{mode: 'serial'}, {mode: 'udp'}])") is True
    assert run_js("S.pickerNeedsRebuild('serial', [{mode: 'serial'}, {mode: 'udp'}])") is True
