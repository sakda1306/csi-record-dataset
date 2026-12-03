"""UDP packet format between the Raspberry Pi gateway and the recorder.

Packet = 26-byte header + payload. Flag bit0 (FLAG_TEXT) set: the payload is one UTF-8 text
line from the Rx ('#INFO ...', '#STAT ...'); otherwise it is exactly one serial frame v2.
The gateway sequence number advances by 1 per datagram of either kind.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from csirec.csi_serial import Frame, FrameReader, encode_frame

MAGIC = b"CS"
VERSION = 0xF0
FLAG_TEXT = 0x01
PKT_HDR_FMT = "<2sBBIQ6sbBH"  # magic, version, flags, seq, t_us, rx_mac, rssi, channel, len
PKT_HDR_LEN = 26
GW_SEQ_MOD = 2**32


@dataclass(frozen=True)
class Packet:
    """A decoded datagram; exactly one of frame and text is set."""

    seq: int
    t_us: int
    rx_mac: bytes
    frame: Frame | None
    text: str | None


def encode_packet(seq: int, t_us: int, rx_mac: bytes, frame: Frame) -> bytes:
    body = encode_frame(frame)
    hdr = struct.pack(
        PKT_HDR_FMT,
        MAGIC,
        VERSION,
        0,
        seq % GW_SEQ_MOD,
        t_us,
        rx_mac,
        frame.rssi,
        frame.channel,
        len(body),
    )
    return hdr + body


def encode_text(seq: int, t_us: int, rx_mac: bytes, line: str) -> bytes:
    body = line.encode()
    hdr = struct.pack(
        PKT_HDR_FMT, MAGIC, VERSION, FLAG_TEXT, seq % GW_SEQ_MOD, t_us, rx_mac, 0, 0, len(body)
    )
    return hdr + body


def decode_packet(data: bytes) -> Packet | None:
    """Returns None for anything that is not a well-formed packet."""
    if len(data) < PKT_HDR_LEN:
        return None
    magic, ver, flags, seq, t_us, mac, _rssi, _ch, ln = struct.unpack_from(PKT_HDR_FMT, data)
    if magic != MAGIC or ver != VERSION or len(data) != PKT_HDR_LEN + ln:
        return None
    payload = data[PKT_HDR_LEN:]
    if flags & FLAG_TEXT:
        try:
            return Packet(seq, t_us, bytes(mac), None, payload.decode("utf-8"))
        except UnicodeDecodeError:
            return None
    reader = FrameReader()
    frames, lines = reader.feed(payload)
    if len(frames) != 1 or lines or reader.skipped_bytes or reader.checksum_errors:
        return None
    return Packet(seq, t_us, bytes(mac), frames[0], None)


@dataclass
class SeqLoss:
    """Counts gaps in the gateway's uint32 sequence number (loss on the Pi→PC hop).

    A packet older than the newest one is late: it was counted as lost when the gap
    appeared, so it cancels one loss. A repeat of the newest one is a duplicate.
    A jump back by more than RESTART_WINDOW is the gateway restarting at 0: counting
    starts over from that packet.
    """

    RESTART_WINDOW = 1000  # 10 s at 100 Hz; UDP never reorders that far

    received: int = 0
    lost: int = 0
    late: int = 0
    duplicates: int = 0
    restarts: int = 0
    _last: int | None = None

    def add_kind(self, seq: int) -> str:
        """'new' for a new packet; 'late' or 'dup' for an old one."""
        if self._last is None:
            self._last = seq
            self.received += 1
            return "new"
        d = (seq - self._last) % GW_SEQ_MOD
        if d == 0:
            self.duplicates += 1
            return "dup"
        if d < GW_SEQ_MOD // 2:
            self.lost += d - 1
            self._last = seq
            self.received += 1
            return "new"
        if GW_SEQ_MOD - d > self.RESTART_WINDOW:
            self.restarts += 1
            self._last = seq
            self.received += 1
            return "new"
        self.late += 1
        self.received += 1
        if self.lost > 0:
            self.lost -= 1
        return "late"

    def add(self, seq: int) -> bool:
        """True for a new packet; False for a late or duplicate one."""
        return self.add_kind(seq) == "new"

    @property
    def loss_pct(self) -> float:
        total = self.received + self.lost
        return 100.0 * self.lost / total if total else 0.0
