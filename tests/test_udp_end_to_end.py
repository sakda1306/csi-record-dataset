"""Real Engine + UdpSource on a free port, fed by tools/replay_udp.py from a synthetic run."""

import json
import socket
import threading
import time

from test_core import STEP_FALL, frame, make_cfg
from test_transport_meta import only_json

from csirec.engine import Engine
from csirec.udp_packet import encode_packet, encode_text
from tools.replay_udp import read_log, replay, write_log

MAC = bytes.fromhex("90e5b1d0ba98")


def free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def synth_run(path, seconds=9.0):
    """100 Hz frames, 5 ms transit; every 2 s the link stalls for 0.6 s and then delivers the
    held frames at once (so no frame is lost, only late)."""
    recs = [(0.0, encode_text(0, 0, MAC, "#INFO,rx_mac=90:e5:b1:d0:ba:98,channel=6"))]
    seq = 1
    for i in range(int(seconds * 100)):
        cap = i * 0.01
        arr = cap + 0.005
        phase = cap % 2.0
        if phase < 0.6 and cap >= 2.0:
            arr = cap - phase + 0.6
        recs.append((arr, encode_packet(seq, int(cap * 1e6), MAC, frame(i, int(cap * 1e6)))))
        seq += 1
    recs.sort(key=lambda r: r[0])
    write_log(path, recs)
    return len(recs)


def test_replay_tool_roundtrip_and_pacing(tmp_path):
    p = tmp_path / "run.bin"
    n = synth_run(p, seconds=1.0)
    assert len(list(read_log(p))) == n
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rx:
        rx.bind(("127.0.0.1", 0))
        rx.settimeout(2.0)
        t0 = time.monotonic()
        sent = replay(p, rx.getsockname()[1], speed=4.0)
        took = time.monotonic() - t0
        assert sent == n and 0.15 < took < 0.6  # 1 s of data at 4x
        assert rx.recv(65535) == next(iter(read_log(p)))[1]


def test_read_log_ignores_truncated_tail(tmp_path):
    p = tmp_path / "cut.bin"
    write_log(p, [(1.0, b"abc"), (2.0, b"defg")])
    whole = p.read_bytes()
    p.write_bytes(whole[:-2])  # last datagram cut short
    assert [d for _, d in read_log(p)] == [b"abc"]
    p.write_bytes(whole[:-6])  # second header cut short
    assert [d for _, d in read_log(p)] == [b"abc"]


def test_udp_take_end_to_end(tmp_path):
    port = free_udp_port()
    run = tmp_path / "run.bin"
    synth_run(run)
    cfg = make_cfg(tmp_path, extra=f'[source]\nmode = "udp"\nudp_port = {port}\n')
    e = Engine(cfg, "TEST", mode="udp")
    stop = threading.Event()
    sender = threading.Thread(target=replay, args=(run, port), kwargs={"stop": stop}, daemon=True)
    e.start()
    try:
        assert e.sources["udp"].bound.wait(3.0)
        sender.start()
        deadline = time.monotonic() + 8
        while e.n_frames < 150 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert e.n_frames >= 150, "no frames arrived from the replay"
        e.command("start", {"room": "a", "volunteer": "p01", "step": STEP_FALL}, "local")
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            with e.lock:
                if e.batch_kept or e.pending or e.phase in ("review", "summary"):
                    break
            time.sleep(0.1)
        with e.lock:
            if e.pending:
                e.command("keep", {}, "local")
            e.command("stop", {}, "local")
    finally:
        stop.set()
        sender.join(3)
        e.stop()
    meta = json.loads(only_json(tmp_path).read_text(encoding="utf-8"))
    assert meta["transport"] == "udp" and meta["device"]["rx_mac"] == "90:e5:b1:d0:ba:98"
    assert meta["quality"]["verdict"] == "pass"
    assert abs(meta["cue"]["csv_row"] - 200) <= 2
