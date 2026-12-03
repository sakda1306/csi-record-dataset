from __future__ import annotations

import socket
import threading
import time

from csirec.csi_serial import Frame, encode_frame
from csirec.sources import SerialSource, UdpSource
from csirec.udp_packet import encode_packet, encode_text


def frame(i=1):
    return Frame(
        flags=0, uart_seq=i, rx_seq=i, t_us=1000 * i, rssi=-45, channel=6, csi=bytes(range(128))
    )


def free_udp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def send(port: int, datagrams: list[bytes]) -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for d in datagrams:
        s.sendto(d, ("127.0.0.1", port))
        time.sleep(0.01)
    s.close()


def wait_until(cond, timeout=4.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("timeout")


def start_udp(src: UdpSource) -> None:
    """Starts the source and waits until its socket is bound, so nothing sent is lost."""
    src.start()
    assert src.bound.wait(5), "UDP source did not bind"


def fake_opener(data: bytes):
    class Fake:
        def __init__(self):
            self.sent = False

        def read(self, n=1):
            if not self.sent:
                self.sent = True
                return data
            time.sleep(0.01)
            return b""

        def close(self):
            pass

    return lambda port, baud, timeout_s=0.05: Fake()


def test_udp_source_delivers_frames_text_and_gaps():
    got = []
    src = UdpSource(free_udp_port(), lambda *a: got.append(a), host="127.0.0.1")
    start_udp(src)
    send(
        src.port,
        [
            encode_text(0, 0, bytes(6), "#INFO,rx_mac=90:e5:b1:d0:ba:98"),
            encode_packet(1, 0, bytes(6), frame(1)),
            encode_packet(4, 0, bytes(6), frame(4)),
            encode_packet(4, 0, bytes(6), frame(4)),
            b"junk",
        ],
    )
    wait_until(lambda: len(got) >= 3 and src.status()["bad"] == 1)
    st = src.status()
    src.stop()
    assert [g[3] for g in got if g[3]] == [["#INFO,rx_mac=90:e5:b1:d0:ba:98"]]
    assert [(g[2][0].rx_seq, g[5]) for g in got if g[2]] == [(1, [0]), (4, [2])]
    assert st["ok"] and st["label"] == "127.0.0.1" and st["bad"] == 1 and src.gw_lost == 2


def test_udp_port_in_use_reports_and_retries():
    blocker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    blocker.bind(("127.0.0.1", 0))
    src = UdpSource(blocker.getsockname()[1], lambda *a: None, host="127.0.0.1")
    src.start()
    wait_until(lambda: src.status()["error"])
    assert "ถูกใช้อยู่" in src.status()["error"] and not src.status()["ok"]
    blocker.close()
    wait_until(lambda: not src.status()["error"], timeout=5)
    src.stop()


def test_status_and_stop_without_start():
    u = UdpSource(free_udp_port(), lambda *a: None, host="127.0.0.1")
    assert u.status()["ok"] is False and u.status()["label"] == ""
    assert not u.bound.is_set()
    u.stop()
    u.stop()
    s = SerialSource("FAKE", 921600, lambda *a: None)
    assert s.status()["kind"] == "serial" and not s.status()["ok"]
    s.stop()


def test_serial_source_auto_not_found_keeps_trying():
    calls = []
    src = SerialSource("auto", 921600, lambda *a: None, finder=lambda b, **kw: calls.append(b))
    src.start()
    wait_until(lambda: src.status()["error"])
    src.stop()
    assert "ไม่เจอบอร์ด Rx" in src.status()["error"] and calls


def test_serial_source_reads_frames_from_opener():
    data = b"".join(encode_frame(frame(i)) for i in range(5)) + b"# hello\n"
    got = []
    src = SerialSource("FAKE", 921600, lambda *a: got.append(a), opener=fake_opener(data))
    src.start()
    wait_until(lambda: sum(len(g[2]) for g in got) == 5)
    st = src.status()
    src.stop()
    assert any(g[3] == ["# hello"] for g in got) and st["label"] == "FAKE" and st["ok"]
    assert all(g[5] == [0] * len(g[2]) for g in got)


def test_serial_stop_during_finder_never_opens_port():
    opened = []
    entered = threading.Event()

    def finder(baud, quiet=False):
        entered.set()
        time.sleep(0.5)
        return "FAKE"

    def opener(port, baud, timeout_s=0.05):
        opened.append(port)
        return fake_opener(b"")(port, baud)

    src = SerialSource("auto", 921600, lambda *a: None, finder=finder, opener=opener)
    src.start()
    assert entered.wait(3)
    src.stop()
    wait_until(lambda: src._thread is None or not src._thread.is_alive())
    time.sleep(0.2)
    assert opened == []


def test_serial_source_restarts():
    data = b"".join(encode_frame(frame(i)) for i in range(3))
    got = []
    src = SerialSource("FAKE", 921600, lambda *a: got.append(a), opener=fake_opener(data))
    src.start()
    wait_until(lambda: sum(len(g[2]) for g in got) == 3)
    src.stop()
    assert not src.status()["ok"]
    src.start()
    wait_until(lambda: sum(len(g[2]) for g in got) == 6)
    assert src.status()["ok"] and not src.status()["error"]
    src.stop()


def test_udp_source_restarts_on_same_port():
    got = []
    src = UdpSource(free_udp_port(), lambda *a: got.append(a), host="127.0.0.1")
    start_udp(src)
    send(src.port, [encode_packet(1, 0, bytes(6), frame(1))])
    wait_until(lambda: len(got) == 1)
    src.stop()
    assert not src.status()["ok"] and not src.bound.is_set()
    start_udp(src)
    send(src.port, [encode_packet(1, 0, bytes(6), frame(1))])
    wait_until(lambda: len(got) == 2)
    st = src.status()
    src.stop()
    assert st["ok"] and not st["error"]


def test_udp_locks_onto_the_first_sender_until_it_goes_silent():
    got = []
    src = UdpSource(free_udp_port(), lambda *a: got.append(a), host="127.0.0.1", up_s=0.4)
    start_udp(src)
    a = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    b = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    a.bind(("127.0.0.1", 0))
    b.bind(("127.0.0.1", 0))
    try:
        dest = ("127.0.0.1", src.port)
        a.sendto(encode_packet(1, 0, bytes(6), frame(1)), dest)
        wait_until(lambda: len(got) == 1)
        for i in range(101, 104):  # a second sender (e.g. a replay left running)
            b.sendto(encode_packet(i, 0, bytes(6), frame(i)), dest)
            a.sendto(encode_packet(i - 99, 0, bytes(6), frame(i - 99)), dest)
        last_a = time.monotonic()  # the source gets A's last packet after this
        wait_until(lambda: src.status()["foreign"] == 3 and len(got) == 4)
        st = src.status()
        assert [g[2][0].rx_seq for g in got] == [1, 2, 3, 4]
        assert st["error"] == f"มีเครื่องอื่นส่งมาที่ UDP {src.port} (127.0.0.1)"
        assert st["label"] == "127.0.0.1" and st["ok"]
        took_over = []

        def b_delivers():
            b.sendto(encode_packet(200 + len(took_over), 0, bytes(6), frame(200)), dest)
            took_over.append(1)
            return any(g[2] and g[2][0].rx_seq == 200 for g in got)

        wait_until(b_delivers, timeout=5)
        assert time.monotonic() - last_a >= 0.4  # only after the first sender went silent
        wait_until(lambda: not src.status()["error"], timeout=5)
    finally:
        src.stop()
        a.close()
        b.close()


def test_serial_auto_probe_is_quiet_after_the_first_failed_pass():
    calls = []

    def finder(baud, quiet=False):
        calls.append(quiet)

    src = SerialSource("auto", 921600, lambda *a: None, finder=finder)
    src.retry_s = 0.02
    src.start()
    wait_until(lambda: len(calls) >= 3)
    src.stop()
    assert calls[0] is False and all(calls[1:])


def test_find_rx_quiet_prints_nothing(monkeypatch, capsys):
    from csirec import ports

    monkeypatch.setattr(ports, "candidates", lambda: ["COM98", "COM99"])
    monkeypatch.setattr(ports, "probe", lambda dev, baud: None)
    assert ports.find_rx(921600) is None
    assert "COM98" in capsys.readouterr().out
    assert ports.find_rx(921600, quiet=True) is None
    assert capsys.readouterr().out == ""
