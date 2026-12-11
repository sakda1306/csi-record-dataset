"""Input sources: ESP32 Rx over USB serial, or CSI forwarded by a Raspberry Pi over UDP.

Both call on_data(kind, now, frames, lines, checksum_delta, gw_gaps) from their own thread.
gw_gaps[i] is the number of gateway packets lost right before frames[i] (0 for serial).
status() is safe from any thread at any time; the internal lock only guards counters and
is never held while on_data runs.
"""

from __future__ import annotations

import socket
import threading
import time
from collections import deque
from collections.abc import Callable

import serial

from .csi_serial import Frame, FrameReader, open_quiet
from .ports import find_rx
from .udp_packet import SeqLoss, decode_packet

OnData = Callable[[str, float, list[Frame], list[str], int, list[int]], None]

UDP_UP_S = 2.0  # UDP counts as up while a packet arrived this recently
NOT_FOUND_RETRY_S = 5.0
UDP_LOSS_WINDOW_S = 5.0
RATE_WINDOW_S = 1.0
JOIN_S = 1.5
NOT_FOUND = "ไม่เจอบอร์ด Rx (เสียบ USB แล้วหรือยัง?)"


class _Base:
    kind = ""

    def __init__(self, on_data: OnData):
        self._on_data = on_data
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._error = ""
        self._label = ""
        self._frame_times: deque[float] = deque()
        self._last_rx: float | None = None  # monotonic time of the last data

    def start(self) -> None:
        """Starts the thread; works again after stop(). A no-op while already running."""
        t = self._thread
        if t is not None and t.is_alive() and not self._stop.is_set():
            return
        if t is not None and t.is_alive():
            t.join(JOIN_S)  # a stopping thread keeps its own (set) event
        stop = threading.Event()  # fresh event per run: a late old thread cannot be revived
        with self._lock:
            self._stop = stop
            self._error = ""
            self._last_rx = None
            self._frame_times.clear()
            self._reset_run()
        self._thread = threading.Thread(
            target=self._run, args=(stop,), name=f"src-{self.kind}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._close()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(JOIN_S)
            if not t.is_alive():
                self._thread = None

    def _reset_run(self) -> None:
        pass

    def _run(self, stop: threading.Event) -> None:
        raise NotImplementedError

    def _close(self) -> None:
        pass

    def send_command(self, cmd: str) -> bool:
        """Sends a single control line (e.g. 'CAL_GAIN') to the Rx; False if unavailable."""
        return False

    def _set_error(self, error: str) -> None:
        with self._lock:
            self._error = error

    def _note_frames(self, n: int) -> None:
        mono = time.monotonic()
        with self._lock:
            self._last_rx = mono
            self._frame_times.extend([mono] * n)

    def _base_status(self) -> dict:
        mono = time.monotonic()
        while self._frame_times and mono - self._frame_times[0] > RATE_WINDOW_S:
            self._frame_times.popleft()
        age = None if self._last_rx is None else round(mono - self._last_rx, 2)
        return {
            "kind": self.kind,
            "error": self._error,
            "label": self._label,
            "rate_hz": len(self._frame_times) / RATE_WINDOW_S,
            "last_age_s": age,
        }


class SerialSource(_Base):
    kind = "serial"

    def __init__(
        self,
        port: str,
        baud: int,
        on_data: OnData,
        finder: Callable[..., str | None] = find_rx,  # finder(baud, quiet=bool)
        opener=open_quiet,
    ):
        super().__init__(on_data)
        self.port = port
        self.baud = baud
        self._finder = finder
        self._opener = opener
        self._ser = None
        self._open = False
        self._write_lock = threading.Lock()
        self.retry_s = NOT_FOUND_RETRY_S
        if port != "auto":
            self._label = port

    def _reset_run(self) -> None:
        self._open = False
        self._label = "" if self.port == "auto" else self.port

    def _close(self) -> None:
        ser = self._ser
        if ser is not None:
            try:
                ser.close()
            except (serial.SerialException, OSError):
                pass

    def _run(self, stop: threading.Event) -> None:
        quiet = False  # the probe prints its first pass only; the engine logs NOT_FOUND once
        while not stop.is_set():
            port = self.port
            if port == "auto":
                found = self._finder(self.baud, quiet=quiet)
                if stop.is_set():
                    break
                if not found:
                    quiet = True
                    self._set_error(NOT_FOUND)
                    stop.wait(self.retry_s)
                    continue
                quiet = False
                port = found
            if stop.is_set():
                break
            try:
                ser = self._opener(port, self.baud, timeout_s=0.02)
            except (serial.SerialException, OSError) as e:
                self._set_error(str(e))
                stop.wait(2.0)
                continue
            self._ser = ser
            with self._lock:
                self._error, self._label, self._open = "", port, True
            reader = FrameReader()
            try:
                while not stop.is_set():
                    data = ser.read(8192)
                    if not data:
                        continue
                    ck_before = reader.checksum_errors
                    frames, lines = reader.feed(data)
                    now = time.time()
                    self._note_frames(len(frames))
                    self._on_data(
                        "serial", now, frames, lines, reader.checksum_errors - ck_before,
                        [0] * len(frames),
                    )  # fmt: skip
            except (serial.SerialException, OSError) as e:
                if not stop.is_set():
                    self._set_error(str(e))
            finally:
                with self._lock:
                    self._open = False
                try:
                    ser.close()
                except (serial.SerialException, OSError):
                    pass
                self._ser = None
            stop.wait(1.0)

    def status(self) -> dict:
        with self._lock:
            st = self._base_status()
            st["ok"] = self._open and not self._error
            return st

    def send_command(self, cmd: str) -> bool:
        line = (cmd.strip() + "\n").encode("ascii")
        with self._write_lock:
            ser = self._ser
            if ser is None or not self._open:
                return False
            try:
                ser.write(line)
                ser.flush()
                return True
            except (serial.SerialException, OSError):
                return False


class UdpSource(_Base):
    """Takes packets from one sender (ip, port) at a time: the first one locks on, and
    packets of any other sender are dropped and counted until the locked one has been
    silent for up_s (two senders would mix two receiver clocks in one take)."""

    kind = "udp"

    def __init__(self, port: int, on_data: OnData, host: str = "0.0.0.0", up_s: float = UDP_UP_S):
        super().__init__(on_data)
        self.port = port
        self.host = host
        self.up_s = up_s
        self._sock: socket.socket | None = None
        self.bound = threading.Event()  # set while the socket is bound and receiving
        self._seq = SeqLoss()
        self._bad = 0
        self._loss: deque[tuple[float, int, int]] = deque()  # (mono, received, lost)
        self._peer: tuple[str, int] | None = None  # the sender locked onto
        self._peer_last = 0.0  # monotonic time of its last packet
        self._foreign = 0  # packets dropped from other senders
        self._foreign_ip = ""
        self._foreign_last: float | None = None

    def _reset_run(self) -> None:
        self.bound.clear()
        self._seq = SeqLoss()
        self._bad = 0
        self._loss.clear()
        self._label = ""
        self._peer = None
        self._foreign = 0
        self._foreign_ip = ""
        self._foreign_last = None

    @property
    def gw_lost(self) -> int:
        with self._lock:
            return self._seq.lost

    def _close(self) -> None:
        sock = self._sock
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.bind((self.host, self.port))
            except OSError:
                sock.close()
                self._set_error(f"UDP {self.port} ถูกใช้อยู่ (ปิด csi_viewer.py / pc_receiver.py ก่อน)")
                stop.wait(2.0)
                continue
            sock.settimeout(0.2)
            self._sock = sock
            self._set_error("")
            self.bound.set()
            try:
                while not stop.is_set():
                    try:
                        data, addr = sock.recvfrom(65535)
                    except TimeoutError:
                        continue
                    self._handle(data, (addr[0], addr[1]))
            except OSError as e:
                if not stop.is_set():
                    self._set_error(str(e))
            finally:
                self.bound.clear()
                self._sock = None
                sock.close()

    def _handle(self, data: bytes, sender: tuple[str, int]) -> None:
        pkt = decode_packet(data)
        mono = time.monotonic()
        if pkt is None:
            with self._lock:
                self._bad += 1
            return
        with self._lock:
            if sender != self._peer:
                if self._peer is not None and mono - self._peer_last <= self.up_s:
                    self._foreign += 1
                    self._foreign_ip, self._foreign_last = sender[0], mono
                    return
                self._peer = sender  # first sender, or the locked one went silent
                self._seq = SeqLoss()  # the new sender counts its own seq
            self._peer_last = mono
            lost_before = self._seq.lost
            kind = self._seq.add_kind(pkt.seq)
            gap = max(0, self._seq.lost - lost_before) if kind == "new" else 0
            if kind == "dup":
                return
            self._label = sender[0]
            self._last_rx = mono
            self._loss.append((mono, 1, gap))
            if pkt.frame is not None:
                self._frame_times.append(mono)
        frames = [pkt.frame] if pkt.frame is not None else []
        lines = [pkt.text] if pkt.text is not None else []
        self._on_data("udp", time.time(), frames, lines, 0, [gap] * len(frames))

    def status(self) -> dict:
        with self._lock:
            st = self._base_status()
            mono = time.monotonic()
            while self._loss and mono - self._loss[0][0] > UDP_LOSS_WINDOW_S:
                self._loss.popleft()
            rec = sum(r for _, r, _ in self._loss)
            lost = sum(g for _, _, g in self._loss)
            st["gw_loss_pct"] = round(100.0 * lost / (rec + lost), 2) if rec + lost else 0.0
            st["bad"] = self._bad
            st["foreign"] = self._foreign
            age = st["last_age_s"]
            up = age is not None and age <= self.up_s
            st["ok"] = up and not self._stop.is_set() and not self._error
            fl = self._foreign_last
            if not self._error and fl is not None and mono - fl <= self.up_s:
                # shown on the Pi button and logged once; the locked sender's data stays good
                st["error"] = f"มีเครื่องอื่นส่งมาที่ UDP {self.port} ({self._foreign_ip})"
            return st

    def send_command(self, cmd: str) -> bool:
        with self._lock:
            sock, peer, last = self._sock, self._peer, self._peer_last
        if sock is None or peer is None or time.monotonic() - last > self.up_s:
            return False
        try:
            sock.sendto(f"CMD:{cmd.strip()}\n".encode("ascii"), peer)
            return True
        except OSError:
            return False
