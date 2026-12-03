"""Engine with two input sources: USB serial and UDP from a Raspberry Pi."""

import heapq
import json
import socket
import threading
import time

import numpy as np
import pytest
from test_core import STEP_FALL, frame, make_cfg

from csirec import local_state
from csirec.config import ConfigError
from csirec.engine import CommandError, Engine


# ---------------------------------------------------------------- fakes and helpers
class FakeSource:
    def __init__(self, kind, label=""):
        self.kind = kind
        self.label = label
        self.started = 0
        self.stopped = False
        self.gw_lost = 0
        self.override: dict = {}  # forced status fields

    def start(self):
        self.started += 1
        self.stopped = False

    def stop(self):
        self.stopped = True

    def status(self):
        st = {
            "kind": self.kind,
            "ok": self.started > 0 and not self.stopped,
            "label": self.label,
            "error": "" if self.started else "not started",
            "rate_hz": 0.0,
            "last_age_s": None,
        }
        if self.kind == "udp":
            st.update(gw_loss_pct=1.5, bad=0)
        st.update(self.override)
        return st


class ThreadSource(FakeSource):
    """Delivers serial frames from its own thread as fast as the engine takes them."""

    on_data = None

    def start(self):
        super().start()
        self._evt = threading.Event()
        self._th = threading.Thread(target=self._run, daemon=True)
        self._th.start()

    def _run(self):
        i = 0
        while not self._evt.is_set():
            now = time.time()
            self.on_data("serial", now, [frame(i, int(now * 1e6))], [], 0, [0])
            i += 1
            time.sleep(0.001)

    def stop(self):
        super().stop()
        if hasattr(self, "_evt"):
            self._evt.set()
            self._th.join(1.5)


def make_engine(tmp_path, mode=None, udp_label="192.168.1.50", duration=10, extra="", **kw):
    cfg = make_cfg(tmp_path, duration=duration, extra=extra)
    sources = {"serial": FakeSource("serial", "COM10"), "udp": FakeSource("udp", udp_label)}
    return Engine(cfg, "TEST", mode=mode, sources=sources, **kw)


class Sim:
    """Rx captures a frame every 10 ms; each frame reaches the engine after delay(i) s.
    Time is simulated: _advance runs every 10 ms of simulated host time."""

    def __init__(self, e, t0):
        self.e = e
        self.t = t0
        self.c0 = t0
        self.i = 0
        self.heap: list = []
        self.delay = lambda i: 0.005
        self.stop_at: float | None = None

    def step(self):
        self.t += 0.01
        while self.c0 + self.i * 0.01 <= self.t:
            cap = self.c0 + self.i * 0.01
            if self.stop_at is None or cap < self.stop_at:
                heapq.heappush(self.heap, (cap + self.delay(self.i), self.i, cap))
            self.i += 1
        while self.heap and self.heap[0][0] <= self.t:
            arrival, i, cap = heapq.heappop(self.heap)
            self.e._on_source_data(self.e.mode, arrival, [frame(i, int(cap * 1e6))], [], 0, [0])
        self.e._advance(self.t)


def start_batch(e):
    now = time.time()
    e._sim = Sim(e, now - 1.0)
    while e._sim.t < now:
        e._sim.step()
    e.command("start", {"room": "a", "volunteer": "p01", "step": STEP_FALL}, "local")


def run_take(e, delay=None, stop_after_s=None):
    """Runs the current (or a new) take until it closes; returns its t_end."""
    if e.phase == "idle":
        start_batch(e)
    sim = e._sim
    if delay is not None:
        sim.delay = delay
    tk = e.take
    sim.stop_at = None if stop_after_s is None else tk["t_start"] + stop_after_s
    for _ in range(100_000):
        sim.step()
        if e.phase not in ("countdown", "recording"):
            break
    sim.stop_at = None
    return tk["t_end"]


def start_next_take(e):
    for _ in range(100_000):
        if e.phase == "countdown":
            return
        e._sim.step()
    pytest.fail("no next take")


def rx_us_at(e, host_t):
    h0, u0 = e.clock._anchor
    return round(u0 + (host_t - h0) * 1e6) % 2**32


def last_quality(e):
    m = e.pending["meta"] if e.pending else e.batch_kept[-1]
    return m["quality"]


# ---------------------------------------------------------------- the brief's tests
def test_frames_from_inactive_source_are_ignored(tmp_path):
    e = make_engine(tmp_path, mode="udp")
    e._on_source_data("serial", 100.0, [frame(1, 0)], [], 0, [0])
    assert e.n_frames == 0
    e._on_source_data("udp", 100.0, [frame(1, 0)], ["#INFO,rx_mac=90:e5:b1:d0:ba:98"], 0, [0])
    assert e.n_frames == 1 and e.device["rx_mac"] == "90:e5:b1:d0:ba:98"


def test_switch_only_when_idle_and_persisted(tmp_path):
    e = make_engine(tmp_path, mode="serial")
    e.command("source", {"mode": "udp"}, "local")
    assert e.mode == "udp" and e.sources["serial"].stopped
    assert json.loads((tmp_path / "local-state.json").read_text())["source"] == "udp"
    start_batch(e)  # phase countdown
    with pytest.raises(CommandError, match="หยุดบันทึกก่อน"):
        e.command("source", {"mode": "serial"}, "local")
    with pytest.raises(CommandError):
        e.command("source", {"mode": "wifi"}, "local")


def test_udp_take_with_jitter_has_rx_spacing_and_waits_for_late_frames(tmp_path):
    e = make_engine(tmp_path, mode="udp")
    # 2 % of the packets arrive 0.7 s late (Wi-Fi retries / Pi buffering)
    run_take(e, delay=lambda i: 0.005 + (0.7 if i % 50 == 0 else 0))
    lags = list(e.take_lags)  # read before the next countdown resets them
    q = last_quality(e)
    assert q["verdict"] == "pass" and q["frames"] >= 995
    assert np.percentile(lags, 99) > 0.5
    assert q["lag_p99_ms"] > 500


def test_serial_take_has_no_lag_p99(tmp_path):
    e = make_engine(tmp_path, mode="serial")
    run_take(e)
    assert last_quality(e)["lag_p99_ms"] is None


def test_pi_stops_mid_take_fails_on_gap_and_batch_goes_on(tmp_path):
    e = make_engine(tmp_path, mode="udp")
    run_take(e, stop_after_s=6.0)
    assert last_quality(e)["verdict"] == "fail" and e.phase in ("rest", "review")


def test_late_packet_after_take_is_not_in_next_take(tmp_path):
    e = make_engine(tmp_path, mode="udp")
    end = run_take(e)  # returns the closed take's t_end; engine is resting
    start_next_take(e)  # phase countdown, take_frames empty
    # a frame captured 0.5 s before the old take ended, arriving 3 s after it ended
    e._on_source_data("udp", end + 3.0, [frame(999, rx_us_at(e, end - 0.5))], [], 0, [0])
    assert all(f.rx_seq != 999 for _, f in e.take_frames)


def test_config_source_keys(tmp_path):
    assert make_cfg(tmp_path).source_mode == "serial" and make_cfg(tmp_path).udp_port == 5005
    with pytest.raises(ConfigError):
        make_cfg(tmp_path, extra='[source]\nmode = "wifi"\n')


# ---------------------------------------------------------------- more
def test_config_source_values(tmp_path):
    cfg = make_cfg(tmp_path, extra='[source]\nmode = "udp"\nudp_port = 6000\n')
    assert cfg.source_mode == "udp" and cfg.udp_port == 6000
    with pytest.raises(ConfigError):
        make_cfg(tmp_path, extra="[source]\nudp_port = 70000\n")
    with pytest.raises(ConfigError):
        make_cfg(tmp_path, extra="[source]\nport = 5005\n")  # unknown key


def test_local_state_load_and_save(tmp_path):
    p = tmp_path / "local-state.json"
    assert local_state.load(p) == {}
    p.write_text("{broken", encoding="utf-8")
    assert local_state.load(p) == {}
    p.write_text("[1, 2]", encoding="utf-8")
    assert local_state.load(p) == {}
    local_state.save(p, {"source": "udp"})
    assert local_state.load(p) == {"source": "udp"}
    assert not list(tmp_path.glob("*.tmp"))


def test_mode_comes_from_local_state_then_config(tmp_path):
    assert make_engine(tmp_path).mode == "serial"
    assert make_engine(tmp_path, extra='[source]\nmode = "udp"\n').mode == "udp"
    (tmp_path / "local-state.json").write_text('{"source": "udp"}', encoding="utf-8")
    assert make_engine(tmp_path).mode == "udp"
    assert make_engine(tmp_path, mode="serial").mode == "serial"  # --source for this run
    (tmp_path / "local-state.json").write_text('{"source": "wifi"}', encoding="utf-8")
    assert make_engine(tmp_path).mode == "serial"


def test_default_sources_open_nothing_until_start(tmp_path):
    cfg = make_cfg(tmp_path, extra="[source]\nudp_port = 5999\n")
    e = Engine(cfg, "TEST")
    assert set(e.sources) == {"serial", "udp"}
    assert e.sources["udp"].port == 5999 and e.sources["serial"].port == "TEST"
    names = {t.name for t in threading.enumerate()}
    assert not any(n.startswith("src-") for n in names)
    # the UDP port is still free
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("0.0.0.0", 5999))


def test_start_runs_udp_always_and_serial_only_in_serial_mode(tmp_path):
    e = make_engine(tmp_path, mode="udp")
    e.start()
    try:
        assert e.sources["udp"].started == 1 and e.sources["serial"].started == 0
    finally:
        e.stop()
    assert e.sources["udp"].stopped
    e = make_engine(tmp_path, mode="serial")
    e.start()
    e.stop()
    assert e.sources["udp"].started == 1 and e.sources["serial"].started == 1
    e = make_engine(tmp_path, mode="serial", view_only=True)
    e.start()
    e.stop()
    assert e.sources["udp"].started == 0 and e.sources["serial"].started == 0


def test_switch_starts_serial_when_running_and_clears_live_data(tmp_path):
    e = make_engine(tmp_path, mode="udp")
    e.start()
    try:
        e._on_source_data("udp", 100.0, [frame(1, 0)], ["#INFO,rx_mac=aa"], 0, [0])
        e.command("source", {"mode": "serial"}, "local")
        assert e.mode == "serial" and e.sources["serial"].started == 1
        assert not e.recent and not e.amp_recent and not e.device
        assert e.clock.max_lag_s == 10.0 and e.clock.drift_step_max_s is None
        assert json.loads((tmp_path / "local-state.json").read_text())["source"] == "serial"
        assert "แหล่งข้อมูล: USB Serial" in e.log[-1]
        e.command("source", {"mode": "serial"}, "local")  # same mode: nothing happens
        assert e.sources["serial"].started == 1
        e.command("source", {"mode": "udp"}, "local")
        assert (
            e.clock.max_lag_s == 10.0
            and e.clock.drift_step_max_s == 0.001
            and "แหล่งข้อมูล: Raspberry Pi (UDP)" in e.log[-1]
        )
        assert e.sources["serial"].stopped and not e.sources["udp"].stopped  # UDP stays on
    finally:
        e.stop()


def test_switch_while_serial_delivers_does_not_deadlock(tmp_path):
    cfg = make_cfg(tmp_path)
    serial_src = ThreadSource("serial", "COM10")
    e = Engine(cfg, "TEST", mode="serial", sources={"serial": serial_src, "udp": FakeSource("udp")})
    serial_src.on_data = e._on_source_data
    e.start()
    try:
        deadline = time.monotonic() + 3.0
        while e.n_frames < 20 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert e.n_frames >= 20
        t0 = time.monotonic()
        e.command("source", {"mode": "udp"}, "local")
        assert time.monotonic() - t0 < 1.0
        assert e.mode == "udp" and not serial_src._th.is_alive()
        n = e.n_frames
        e._on_source_data("serial", time.time(), [frame(1, 0)], [], 0, [0])
        assert e.n_frames == n
    finally:
        e.stop()


def test_finish_grace_follows_the_mode(tmp_path):
    for mode, grace in (("serial", 0.25), ("udp", 1.0)):
        (tmp_path / mode).mkdir()
        e = make_engine(tmp_path / mode, mode=mode)
        start_batch(e)
        tk = e.take
        e._advance(tk["t_start"] + 0.01)
        assert e.phase == "recording"
        e._advance(tk["t_end"] + grace - 0.01)
        assert e.phase == "recording", mode
        e._advance(tk["t_end"] + grace)
        assert e.phase != "recording", mode


def test_gateway_gaps_of_in_take_frames_are_counted(tmp_path):
    e = make_engine(tmp_path, mode="udp")
    start_batch(e)
    tk = e.take
    sim = e._sim
    while sim.t < tk["t_start"] + 1.0:
        sim.step()
    assert e.phase == "recording" and e.take_gw_lost == 0
    t_in = tk["t_start"] + 0.5
    e._on_source_data("udp", t_in + 0.6, [frame(5000, rx_us_at(e, t_in))], [], 0, [3])
    t_out = tk["t_start"] - 0.5  # before the take
    e._on_source_data("udp", t_out + 1.6, [frame(5001, rx_us_at(e, t_out))], [], 0, [7])
    assert e.take_gw_lost == 3
    assert e.take_lags and max(e.take_lags) == pytest.approx(0.6, abs=0.01)
    e._begin_countdown(sim.t)
    assert e.take_gw_lost == 0 and e.take_lags == []


def test_snapshot_link_shows_the_active_source(tmp_path):
    e = make_engine(tmp_path, mode="udp", udp_label="192.168.1.50")
    e.start()
    try:
        now = time.time()
        for k in range(100):
            t = now - 1.0 + k * 0.01
            e._on_source_data("udp", t + (0.3 if k % 10 == 0 else 0.0), [frame(k, int(t * 1e6))],
                              [], 0, [0])  # fmt: skip
        link = e._build_snapshot(now + 0.3)["link"]
        assert link["source"] == "udp"
        assert set(link["sources"]) == {"serial", "udp"}
        assert link["port"] == "192.168.1.50" and link["port_ok"] is True
        assert link["port_error"] == ""
        assert link["gw_loss_pct"] == 1.5
        assert link["lag_p99_ms"] is not None and link["lag_p99_ms"] > 100
        e.command("source", {"mode": "serial"}, "local")
        link = e._build_snapshot(time.time())["link"]
        assert link["source"] == "serial" and link["port"] == "COM10"
        assert link["gw_loss_pct"] is None and link["lag_p99_ms"] is None
    finally:
        e.stop()


def test_record_in_udp_mode_never_probes_serial_ports(tmp_path, monkeypatch, capsys):
    import record

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        udp_port = s.getsockname()[1]
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("0.0.0.0", 0))  # the web server binds server.host = 0.0.0.0
        web_port = s.getsockname()[1]
    make_cfg(tmp_path, extra=f"[server]\nport = {web_port}\n[source]\nudp_port = {udp_port}\n")

    def stop(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(record.time, "sleep", stop)
    monkeypatch.setattr(record.webbrowser, "open", lambda *_: None)
    monkeypatch.setattr(record, "find_rx", lambda *_: pytest.fail("looked for a board"))
    argv = ["record.py", "--config", str(tmp_path / "test.toml"), "--source", "udp"]
    monkeypatch.setattr(record.sys, "argv", argv)
    assert record.main() == 0
    out = capsys.readouterr().out
    assert "Raspberry Pi" in out and str(udp_port) in out
    assert not (tmp_path / "local-state.json").exists()  # --source is for this run only


# ---------------------------------------------------------------- source state in the log
def log_count(e, text):
    return sum(text in line for line in e.log)


def test_serial_open_error_and_drop_are_logged_once(tmp_path):
    e = make_engine(tmp_path, mode="serial")
    src = e.sources["serial"]
    src.override = {"ok": False, "error": "ไม่เจอบอร์ด Rx", "label": ""}
    for _ in range(3):
        e._watch_source()
    assert log_count(e, "Rx: ไม่เจอบอร์ด Rx") == 1
    src.override = {"ok": True, "error": "", "label": "COM10"}
    for _ in range(3):
        e._watch_source()
    assert log_count(e, "เปิดพอร์ต COM10 แล้ว") == 1
    src.override = {"ok": False, "error": "device lost", "label": "COM10"}
    for _ in range(3):
        e._watch_source()
    assert log_count(e, "COM10: device lost") == 1
    src.override = {"ok": True, "error": "", "label": "COM10"}  # short USB drop, back again
    e._watch_source()
    assert log_count(e, "เปิดพอร์ต COM10 แล้ว") == 2
    src.override = {"ok": False, "error": "device lost", "label": "COM10"}
    e._watch_source()
    assert log_count(e, "COM10: device lost") == 2  # same error again after recovery


def test_udp_data_and_silence_are_logged_once(tmp_path):
    e = make_engine(tmp_path, mode="udp")
    src = e.sources["udp"]
    src.override = {"ok": False, "error": "", "label": ""}
    e._watch_source()
    assert not any("Pi" in line for line in e.log)  # nothing yet: no line
    src.override = {"ok": True, "error": "", "label": "192.168.1.50"}
    for _ in range(3):
        e._watch_source()
    assert log_count(e, "ได้ข้อมูลจาก Pi 192.168.1.50") == 1
    src.override = {"ok": False, "error": "", "label": "192.168.1.50"}  # silent > 2 s
    for _ in range(3):
        e._watch_source()
    assert log_count(e, "ไม่มีข้อมูลจาก Pi") == 1
    src.override = {"ok": False, "error": "UDP 5005 ถูกใช้อยู่", "label": ""}
    for _ in range(3):
        e._watch_source()
    assert log_count(e, "Pi: UDP 5005 ถูกใช้อยู่") == 1 and log_count(e, "Rx: UDP") == 0


def test_pi_flapping_is_rate_limited(tmp_path):
    e = make_engine(tmp_path, mode="udp")
    src = e.sources["udp"]
    up = {"ok": True, "error": "", "label": "10.0.0.4"}
    down = {"ok": False, "error": "", "label": "10.0.0.4"}
    t = 1000.0
    src.override = up
    e._watch_source(t)
    src.override = down
    e._watch_source(t + 0.1)
    # the first change each way is logged right away
    assert log_count(e, "ได้ข้อมูลจาก Pi 10.0.0.4") == 1 and log_count(e, "ไม่มีข้อมูลจาก Pi") == 1
    t += 0.2
    for _ in range(80):  # Wi-Fi flapping: up and down every 0.25 s for 20 s
        src.override = up
        e._watch_source(t)
        src.override = down
        e._watch_source(t + 0.125)
        t += 0.25
    pi_lines = [line for line in e.log if "Pi" in line]
    assert log_count(e, "ไม่มีข้อมูลจาก Pi") <= 3 and len(pi_lines) <= 8
    assert any("ขาดสั้นๆ" in line for line in pi_lines)  # the hidden drops are counted
    src.override = down  # then a real outage: still logged within the limit
    n = log_count(e, "ไม่มีข้อมูลจาก Pi")
    for k in range(120):
        e._watch_source(t + k * 0.1)
    assert log_count(e, "ไม่มีข้อมูลจาก Pi") <= n + 1 and "ไม่มีข้อมูลจาก Pi" in e.log[-1]


def test_pi_drop_hidden_by_the_limit_is_logged_later(tmp_path):
    e = make_engine(tmp_path, mode="udp")
    src = e.sources["udp"]
    up = {"ok": True, "error": "", "label": "10.0.0.4"}
    down = {"ok": False, "error": "", "label": "10.0.0.4"}
    for t, st in [(0.0, up), (1.0, down), (2.0, up), (3.0, down)]:
        src.override = st
        e._watch_source(1000 + t)
    assert log_count(e, "ไม่มีข้อมูลจาก Pi") == 1  # second drop hidden for now
    for k in range(4, 13):
        e._watch_source(1000 + k)
    assert log_count(e, "ไม่มีข้อมูลจาก Pi") == 2  # still silent after 10 s: shown
    assert e.log[-1].endswith("ไม่มีข้อมูลจาก Pi")  # no other drop was hidden


def test_only_the_active_source_is_logged_and_switch_starts_fresh(tmp_path):
    e = make_engine(tmp_path, mode="udp")
    e.sources["serial"].override = {"ok": False, "error": "busy", "label": "COM10"}
    e.sources["udp"].override = {"ok": True, "error": "", "label": "10.0.0.2"}
    e._watch_source()
    assert log_count(e, "COM10: busy") == 0 and log_count(e, "ได้ข้อมูลจาก Pi 10.0.0.2") == 1
    e.command("source", {"mode": "serial"}, "local")
    e._watch_source()
    assert log_count(e, "COM10: busy") == 1
    e.command("source", {"mode": "udp"}, "local")
    e._watch_source()
    assert log_count(e, "ได้ข้อมูลจาก Pi 10.0.0.2") == 2


def test_tick_loop_logs_source_state(tmp_path):
    e = make_engine(tmp_path, mode="udp")
    e.sources["udp"].override = {"ok": True, "error": "", "label": "10.0.0.3"}
    e.start()
    try:
        deadline = time.monotonic() + 3.0
        while not log_count(e, "ได้ข้อมูลจาก Pi 10.0.0.3") and time.monotonic() < deadline:
            time.sleep(0.02)
        assert log_count(e, "ได้ข้อมูลจาก Pi 10.0.0.3") == 1
    finally:
        e.stop()
