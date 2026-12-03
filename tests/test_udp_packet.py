from __future__ import annotations

from csirec.csi_serial import Frame
from csirec.udp_packet import SeqLoss, decode_packet, encode_packet, encode_text


def frame(i=1):
    return Frame(
        flags=0, uart_seq=i, rx_seq=i, t_us=1000 * i, rssi=-45, channel=6, csi=bytes(range(128))
    )


def test_frame_packet_roundtrip():
    mac = bytes.fromhex("90e5b1d0ba98")
    p = decode_packet(encode_packet(7, 123, mac, frame()))
    assert (p.seq, p.t_us, p.rx_mac, p.frame, p.text) == (7, 123, mac, frame(), None)


def test_text_packet_roundtrip():
    line = "#INFO,fw=csi_rx,frame_ver=2,rx_mac=90:e5:b1:d0:ba:98,ch=6"
    p = decode_packet(encode_text(8, 5, bytes(6), line))
    assert (p.seq, p.frame, p.text) == (8, None, line)


def test_decode_rejects_garbage():
    good = encode_packet(1, 1, bytes(6), frame())
    for bad in (b"", b"XX" + good[2:], good[:2] + b"\x01" + good[3:], good[:-1]):
        assert decode_packet(bad) is None
    flipped = bytearray(good)
    flipped[-1] ^= 0xFF
    assert decode_packet(bytes(flipped)) is None
    t = bytearray(encode_text(1, 1, bytes(6), "#x"))
    t[-1] = 0xFF
    assert decode_packet(bytes(t)) is None  # not UTF-8


def test_seqloss_kinds():
    s = SeqLoss()
    assert [s.add_kind(x) for x in (0, 1, 4, 2, 4)] == ["new", "new", "new", "late", "dup"]
    assert (s.lost, s.late, s.duplicates) == (1, 1, 1)
