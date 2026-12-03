"""Plays a run recorded by udp-test/pc_receiver.py into the recorder over UDP.

    python tools/replay_udp.py runs/2026-12-01-1030.bin --port 5005 --speed 2 --loop

File format: records of <f64 arrival time><u16 length><datagram>. Each datagram is sent
to 127.0.0.1:<port> at the pace it was received, so jitter and stalls are reproduced.
"""

from __future__ import annotations

import argparse
import socket
import struct
import threading
import time
from collections.abc import Iterator
from pathlib import Path

_REC = struct.Struct("<dH")


def read_log(path: Path) -> Iterator[tuple[float, bytes]]:
    with Path(path).open("rb") as f:
        while head := f.read(_REC.size):
            if len(head) < _REC.size:
                return
            arrival, ln = _REC.unpack(head)
            data = f.read(ln)
            if len(data) < ln:
                return  # file cut in the middle of a record
            yield arrival, data


def write_log(path: Path, records: list[tuple[float, bytes]]) -> None:
    with Path(path).open("wb") as f:
        for arrival, data in records:
            f.write(_REC.pack(arrival, len(data)) + data)


def replay(
    path: Path,
    port: int,
    speed: float = 1.0,
    loop: bool = False,
    host: str = "127.0.0.1",
    stop: threading.Event | None = None,
) -> int:
    """Sends the file; returns the number of datagrams sent."""
    if speed <= 0:
        raise ValueError("speed must be positive")
    stop = stop or threading.Event()
    sent = 0
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        while not stop.is_set():
            first: float | None = None
            t0 = time.monotonic()
            for arrival, data in read_log(path):
                if first is None:
                    first = arrival
                wait = t0 + (arrival - first) / speed - time.monotonic()
                if wait > 0 and stop.wait(wait):
                    return sent
                sock.sendto(data, (host, port))
                sent += 1
            if not loop or first is None:
                break
    finally:
        sock.close()
    return sent


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("file", type=Path, help="a .bin run recorded by pc_receiver.py")
    ap.add_argument("--port", type=int, default=5005)
    ap.add_argument("--speed", type=float, default=1.0, help="1.0 = recorded pace")
    ap.add_argument("--loop", action="store_true", help="start over when the file ends")
    a = ap.parse_args()
    try:
        n = replay(a.file, a.port, a.speed, a.loop)
    except KeyboardInterrupt:
        print("stopped")
        return
    print(f"sent {n} packets")


if __name__ == "__main__":
    main()
