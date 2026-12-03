#!/usr/bin/env python3
"""Records the CSI dataset.

    python record.py                     uses config.toml next to this file
    python record.py --config other.toml
    python record.py --list-ports        shows the serial ports of this computer
    python record.py --port COM10        overrides serial.rx_port for this run
    python record.py --source udp        frames from the Raspberry Pi (UDP) for this run
    python record.py --test              experiment mode: saves under tests/<date>/ (no Drive sync)
    python record.py --view-only         shows the recorded takes, no board needed

Open the printed /m address on a phone in the same Wi-Fi to control the recording.
"""

from __future__ import annotations

import argparse
import dataclasses
import sys
import threading
import time
import webbrowser
from pathlib import Path

if sys.version_info < (3, 11):  # noqa: UP036  (friends may run an older Python)
    sys.exit("ต้องใช้ Python 3.11 ขึ้นไป (needs Python 3.11+ for tomllib)")

from csirec import config as config_mod
from csirec.engine import Engine
from csirec.ports import all_ports, find_rx
from csirec.server import lan_addresses, make_server

HERE = Path(__file__).resolve().parent

for _stream in (sys.stdout, sys.stderr):  # Thai text in a Windows console
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def main() -> int:
    ap = argparse.ArgumentParser(description="CSI dataset recorder")
    ap.add_argument("--config", default=str(HERE / "config.toml"))
    ap.add_argument("--port", help="serial port of the Rx, overrides the config")
    ap.add_argument(
        "--source",
        choices=["serial", "udp"],
        help="input for this run: the Rx on USB serial or the Raspberry Pi over UDP "
        "(default: the one chosen last on the web page, else [source] mode)",
    )
    ap.add_argument("--list-ports", action="store_true", help="list serial ports and exit")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument(
        "--test",
        action="store_true",
        help="experiment mode: save locally under tests/<date>/ instead of data_dir",
    )
    ap.add_argument("--view-only", action="store_true", help="history only, without a board")
    a = ap.parse_args()

    if a.list_ports:
        for dev, desc in all_ports():
            print(f"{dev:28s} {desc}")
        return 0

    try:
        cfg = config_mod.load(a.config)
    except config_mod.ConfigError as e:
        print(f"config ผิด: {e}")
        return 2

    if a.test:
        cfg = dataclasses.replace(cfg, data_dir=HERE / "tests")

    session_dir = cfg.data_dir / cfg.session
    try:  # fail now, not after the first take, if the folder can't be written
        if not a.view_only:
            session_dir.mkdir(parents=True, exist_ok=True)
            probe = session_dir / ".write-test"
            probe.write_bytes(b"")
            probe.unlink()
    except OSError as e:
        print(f"เขียนโฟลเดอร์เก็บข้อมูลไม่ได้: {session_dir}\n  ({e})")
        print("แก้ [storage] data_dir ใน config.toml (ไดรฟ์นั้นมีอยู่ไหม? มีสิทธิ์เขียนไหม?)")
        return 2

    # Take the web port before opening any source: a second copy stops here. Nothing is
    # opened until engine.start(); with rx_port "auto" the serial source looks for the board
    # in its own thread (and keeps looking), and only while the serial mode is selected.
    port = "" if a.view_only else a.port or cfg.rx_port
    engine = Engine(cfg, port, view_only=a.view_only, mode=a.source, finder=find_rx)
    try:
        srv = make_server(engine)
    except OSError as e:
        print(
            f"เปิดเว็บที่พอร์ต {cfg.port} ไม่ได้ ({e}) — มีโปรแกรมนี้เปิดอยู่แล้วหรือเปล่า? "
            "หรือเปลี่ยน server.port ใน config.toml"
        )
        return 1

    if a.view_only:
        print("โหมดดูอย่างเดียว (ไม่เปิดพอร์ต Rx)")
    elif engine.mode == "udp":
        print(f"แหล่งข้อมูล: Raspberry Pi (UDP พอร์ต {cfg.udp_port})")
    else:
        where = "หาบอร์ดเอง" if port == "auto" else port
        print(f"แหล่งข้อมูล: USB Serial ({where}) — Raspberry Pi รอที่ UDP {cfg.udp_port}")
    engine.start()
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    page, remote = ("history", "history") if a.view_only else ("", "m")
    local = f"http://127.0.0.1:{cfg.port}/{page}"
    print("\n" + "=" * 60)
    print(f"{'จอคอม (ประวัติ)' if a.view_only else 'จอคอม (สัญญาณ)'}:  {local}")
    if cfg.host in ("0.0.0.0", "::"):
        for ip in lan_addresses():
            print(f"มือถือ:            http://{ip}:{cfg.port}/{remote}")
        print("  มือถือต้องต่อ Wi-Fi วงเดียวกับคอมนี้" + (f" — PIN {cfg.pin}" if cfg.pin else ""))
    else:
        print(f'server.host = {cfg.host}: มือถือเข้าไม่ได้ (ตั้งเป็น "0.0.0.0" ถ้าจะใช้รีโมต)')
    if a.test:
        print("โหมดทดลอง (--test): เก็บข้อมูลในเครื่องเท่านั้น (ไม่ส่งขึ้น Google Drive)")
    print(f"ข้อมูลเก็บที่:    {cfg.data_dir if a.view_only else engine.store.session_dir}")
    print("กด Ctrl+C เพื่อปิด")
    print("=" * 60 + "\n")
    if cfg.open_browser and not a.no_browser:
        webbrowser.open(local)

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nกำลังปิด ...")
    finally:
        engine.stop()
        srv.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
