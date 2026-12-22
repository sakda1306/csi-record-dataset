"""Tests for automatic CAL_GAIN dispatch during empty-room (baseline) countdown."""

from __future__ import annotations

import socket
import time

from csirec import config as config_mod
from csirec.csi_serial import Frame
from csirec.engine import BASELINE_CAL_BEFORE_S, Engine
from csirec.sources import SerialSource, UdpSource
from csirec.udp_packet import encode_packet


class _FakeSerial:
    def __init__(self) -> None:
        self.written: list[bytes] = []
        self.flushed = 0

    def write(self, data: bytes) -> int:
        self.written.append(data)
        return len(data)

    def flush(self) -> None:
        self.flushed += 1

    def close(self) -> None:
        pass


class _StubSource:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.cmds: list[str] = []

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def status(self) -> dict:
        return {"kind": self.kind, "ok": True, "error": "", "label": "stub", "rate_hz": 100.0}

    def send_command(self, cmd: str) -> bool:
        self.cmds.append(cmd)
        return True


def _make_engine(tmp_path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"""
[serial]
rx_port = "COM1"
baud = 921600
rate_hz = 100

[source]
mode = "serial"
udp_port = 5005

[server]
host = "127.0.0.1"
port = 8765
pin = ""
open_browser = false

[storage]
data_dir = "{(tmp_path / "data").as_posix()}"
session = "2026-12-12"
location = "bathroom"
write_csv = false
keep_discarded = true

[timing]
countdown_s = 5
duration_s = 2
cue_s = 1
rest_s = 1

[quality]
min_rate_hz = 80
max_air_loss_pct = 20
max_gap_ms = 200
min_motion_ratio = 2.0
auto_keep_pass = true
review_warnings = false

[cue]
sound = false
speech = false
vibrate = false
flash_s = 0.5

[display]
window_s = 5

[[rooms]]
id = "a"
name = "Room A"
volunteers = ["p01"]
use = "train"
setup = ""

[[activities]]
id = "baseline"
name = "Empty room"
desc = "Leave room"
label = "none"
duration_s = 5
countdown_s = 15
cue_s = 0
expect_motion = false
no_volunteer = true

[[activities]]
id = "fall"
name = "Fall"
desc = "Fall"
label = "fall"
cue_text = "Fall!"

[[steps]]
activity = "baseline"
reps = 1

[[steps]]
activity = "fall"
reps = 1
""",
        encoding="utf-8",
    )
    cfg = config_mod.load(str(cfg_path))
    sources = {"serial": _StubSource("serial"), "udp": _StubSource("udp")}
    eng = Engine(cfg, "COM1", sources=sources)
    # Seed a recent frame so _cmd_start accepts the start command
    now = time.time()
    eng.recent.append((now, Frame(0, 1, 1, 1000, -45, 6, bytes(128))))
    return eng, sources


def test_serial_source_send_command():
    src = SerialSource("COM1", 921600, lambda *a: None)
    assert src.send_command("CAL_GAIN") is False  # closed

    fake = _FakeSerial()
    src._ser = fake
    src._open = True
    assert src.send_command("CAL_GAIN") is True
    assert fake.written == [b"CAL_GAIN\n"]
    assert fake.flushed == 1


def test_udp_source_send_command_to_locked_peer():
    src = UdpSource(0, lambda *a: None, host="127.0.0.1")
    src.start()
    try:
        assert src.bound.wait(2.0)
        assert src.send_command("CAL_GAIN") is False  # no peer yet

        port = src._sock.getsockname()[1]
        pi = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        pi.settimeout(2.0)
        try:
            pkt = encode_packet(1, 1000, bytes(6), Frame(0, 1, 1, 1000, -45, 6, bytes(128)))
            pi.sendto(pkt, ("127.0.0.1", port))
            deadline = time.monotonic() + 2.0
            while src._peer is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert src._peer is not None

            assert src.send_command("CAL_GAIN") is True
            reply, _ = pi.recvfrom(256)
            assert reply == b"CMD:CAL_GAIN\n"
        finally:
            pi.close()
    finally:
        src.stop()


def test_engine_sends_cal_gain_only_near_end_of_baseline_countdown(tmp_path):
    eng, sources = _make_engine(tmp_path)
    eng.command("start", {"room": "a", "volunteer": "p01", "activity": "baseline", "reps": 1})
    assert eng.phase == "countdown"
    t_start = eng.take["t_start"]

    # Early in the 15s countdown (people still leaving room): must NOT send yet
    eng._advance(t_start - BASELINE_CAL_BEFORE_S - 1.0)
    assert sources["serial"].cmds == []

    # At 3 s before baseline starts (room empty): sends CAL_GAIN exactly once
    eng._advance(t_start - BASELINE_CAL_BEFORE_S + 0.05)
    assert sources["serial"].cmds == ["CAL_GAIN"]

    # Subsequent ticks before t_start do not repeat it
    eng._advance(t_start - 1.0)
    assert sources["serial"].cmds == ["CAL_GAIN"]
    assert any("CAL_GAIN" in line for line in eng.log)


def test_engine_does_not_send_cal_gain_for_normal_activity(tmp_path):
    eng, sources = _make_engine(tmp_path)
    eng.command("start", {"room": "a", "volunteer": "p01", "activity": "fall", "reps": 1})
    t_start = eng.take["t_start"]

    eng._advance(t_start - 1.0)
    eng._advance(t_start + 0.1)
    assert eng.phase == "recording"
    assert sources["serial"].cmds == []
