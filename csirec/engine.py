"""Input sources, live link statistics and the recording state machine.

Phases:  idle -> countdown -> recording -> (review) -> rest -> countdown ... -> summary -> idle
(summary: the kept takes of the batch wait to be confirmed; nothing kept goes straight to idle)
Everything that changes state holds self.lock. Times are host time.time() seconds.
Frames come from one source at a time: the Rx on USB serial or a Raspberry Pi over UDP
(self.mode). Frame times come from the receiver's microsecond clock, anchored to host time,
so they are accurate to the frame even though data arrives in chunks or with Wi-Fi jitter.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import threading
import time
from collections import Counter, deque

import numpy as np

from . import local_state, plan
from .clock import TIMING, make_clock
from .config import NAME_RE, SOURCE_MODES, Config, ConfigError
from .csi_serial import Frame, LinkStats
from .quality import DATA_SC, amplitudes, dedupe, evaluate
from .sources import SerialSource, UdpSource
from .storage import Storage
from .version import recorder_info

LIVE_STATS_S = 5.0
ROW_STEP = 2  # monitor waterfall gets every 2nd frame (50 Hz)
SOURCE_NAMES = {"serial": "USB Serial", "udp": "Raspberry Pi (UDP)"}
SOURCE_SHORT = {"serial": "Rx", "udp": "Pi"}  # log name of a source without a label
PI_LOG_S = 10.0  # "ไม่มีข้อมูลจาก Pi" at most once per this long (Wi-Fi that flaps)
BASELINE_CAL_BEFORE_S = 3.0  # send CAL_GAIN this many seconds before a baseline take starts


class CommandError(Exception):
    pass


class Engine:
    def __init__(
        self,
        cfg: Config,
        port: str,
        view_only: bool = False,
        mode: str | None = None,
        sources: dict | None = None,
        finder=None,
    ):
        cfg, plan_msg = plan.with_saved_extra(cfg)  # the PDF plan + additions from the web
        self.cfg = cfg
        self.plan_rev = 0  # +1 on every plan change: pages reload /api/config
        self.port = port
        self.view_only = view_only  # history only: no source is opened, nothing is recorded
        self.recorder = recorder_info()
        self.store = Storage(cfg)
        self.lock = threading.RLock()
        self._switch_lock = threading.Lock()  # one start/stop/switch of sources at a time
        self.stop_evt = threading.Event()

        # sources: built here, opened only in start()
        self.state_path = cfg.path.parent / "local-state.json"
        if mode is None:
            mode = local_state.load(self.state_path).get("source")
        self.mode: str = mode if mode in SOURCE_MODES else cfg.source_mode
        self.clock = make_clock(self.mode)
        if sources is None:
            serial_kw = {"finder": finder} if finder is not None else {}
            sources = {
                "serial": SerialSource(port, cfg.baud, self._on_source_data, **serial_kw),
                "udp": UdpSource(cfg.udp_port, self._on_source_data),
            }
        self.sources = sources
        self._running = False
        self._src_seen: tuple[bool, str] = (False, "")  # (ok, error) last logged
        self._reset_pi_log()

        # capture
        self.device: dict = {}
        self.device_stat = ""
        self.checksum_errors = 0
        maxlen = int(cfg.rate_hz * max(cfg.window_s, LIVE_STATS_S) * 1.5) + 50
        self.recent: deque[tuple[float, Frame]] = deque(maxlen=maxlen)
        self.lags: deque[tuple[float, float]] = deque(maxlen=maxlen)  # (arrival, arrival - t)
        self.rows: deque[tuple[int, float, list[int]]] = deque(maxlen=maxlen // ROW_STEP + 10)
        self.amp_recent: deque[np.ndarray] = deque(maxlen=int(cfg.rate_hz * 0.5))
        self.n_frames = 0

        # session
        self.phase = "idle"
        self.phase_end: float | None = None
        self._cal_gain_due: float | None = None
        self.batch: dict | None = None
        self.take: dict | None = None
        self.take_frames: list[tuple[float, Frame]] = []
        self.take_lags: list[float] = []  # arrival - frame time of each frame in the take
        self.take_gw_lost = 0  # gateway (UDP) packets lost right before frames in the take
        self.take_ck_start = 0
        self.take_seq = 0
        self.pending: dict | None = None  # finished take waiting for keep/redo
        self.last_result: dict | None = None
        self.batch_kept: list[dict] = []  # metadata of the takes kept in this batch
        self.summary: dict | None = None  # shown on both screens while phase == "summary"
        self.summary_seq = 0
        self.counts: Counter
        self.baselines: dict[tuple[str, str], str]  # (room, volunteer) -> baseline file
        self.counts, self.baselines = self.store.load_counts()
        self.volunteers: list[str] = []
        for v in [v for r in cfg.rooms for v in r.volunteers] + [v for _, v, _ in self.counts]:
            if v not in self.volunteers:
                self.volunteers.append(v)
        self.round: dict | None = None  # room + volunteer of the last start
        self.log: deque[str] = deque(maxlen=30)
        self._snapshot: dict = {}
        self.note(f"session {cfg.session} -> {self.store.session_dir}")
        if plan_msg:
            self.note(plan_msg)

    # ================================================================== threads
    def start(self) -> None:
        if not self.view_only:
            with self._switch_lock:
                self._running = True
                self.sources["udp"].start()  # always listening, so the page can show the Pi
                if self.mode == "serial":
                    self.sources["serial"].start()
        threading.Thread(target=self._tick_loop, name="tick", daemon=True).start()

    def stop(self) -> None:
        with self.lock:
            if self.pending:
                self.store.discard(self.pending["paths"])
                self.note("เทคที่ยังไม่ได้ตัดสินถูกย้ายไป _discarded")
                self.pending = None
            if self.batch_kept:
                self.note(f"ปิดก่อนยืนยันสรุปผล: {len(self.batch_kept)} ครั้งที่เก็บแล้วยังอยู่ใน dataset")
        self.stop_evt.set()
        with self._switch_lock:  # not under self.lock: a source thread may be waiting for it
            self._running = False
            for src in self.sources.values():
                src.stop()

    def note(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        self.log.append(line)
        print(line, flush=True)

    # ================================================================== capture
    def _on_source_data(
        self,
        kind: str,
        now: float,
        frames: list[Frame],
        lines: list[str],
        checksum_delta: int,
        gw_gaps: list[int],
    ) -> None:
        """Called from a source's thread. Data of the source that is not selected is dropped."""
        with self.lock:
            if kind != self.mode:
                return
            self.checksum_errors += checksum_delta
            for line in lines:
                self._on_line(line)
            for i, f in enumerate(frames):
                gap = gw_gaps[i] if i < len(gw_gaps) else 0
                if self._on_frame(now, f) and gap:
                    self.take_gw_lost += gap

    def _on_line(self, line: str) -> None:
        if line.startswith("#INFO"):
            for part in line.split(",")[1:]:
                if "=" in part:
                    k, v = part.split("=", 1)
                    self.device[k.strip()] = v.strip()
        elif line.startswith("#STAT"):
            self.device_stat = line
        elif line.startswith("#") and line.strip("# "):
            self.note(f"Rx: {line.lstrip('# ')}")

    def _on_frame(self, now: float, f: Frame) -> bool:
        """Adds one frame that arrived at host time now; True if it belongs to the take."""
        t = self.clock.frame_time(now, f.t_us)
        self.n_frames += 1
        self.recent.append((t, f))
        self.lags.append((now, now - t))
        amp = amplitudes(f)[DATA_SC]
        self.amp_recent.append(amp)
        if self.n_frames % ROW_STEP == 0:
            self.rows.append((self.n_frames, t, amp.round().astype(int).tolist()))
        tk = self.take
        if tk is not None and self.phase in ("countdown", "recording"):
            if tk["t_start"] <= t < tk["t_end"]:
                self.take_frames.append((t - tk["t_start"], f))
                self.take_lags.append(now - t)
                return True
        return False

    # ================================================================== state machine
    def _tick_loop(self) -> None:
        last_snap = 0.0
        while not self.stop_evt.is_set():
            now = time.time()
            with self.lock:
                try:
                    self._advance(now)
                except Exception as e:  # never let the state machine thread die
                    self.note(f"ERROR {type(e).__name__}: {e}")
                    self._end_batch()
                if now - last_snap >= 0.1:
                    if not self.view_only:
                        self._watch_source(now)
                    self._snapshot = self._build_snapshot(now)
                    last_snap = now
            self.stop_evt.wait(0.02)

    def _watch_source(self, now: float | None = None) -> None:
        """Logs changes of the active source's state (opened, error, lost), once each."""
        now = time.time() if now is None else now
        st = self.sources[self.mode].status()
        ok, error, label = bool(st.get("ok")), st.get("error", ""), st.get("label", "")
        was_ok, was_error = self._src_seen
        if error and error != was_error:
            self.note(f"{label or SOURCE_SHORT[self.mode]}: {error}")
        if self.mode == "udp":
            self._watch_pi(now, ok, error, label, was_ok)
        elif ok and not was_ok:
            self.note(f"เปิดพอร์ต {label} แล้ว")
        elif was_ok and not ok and not error:
            self.note(f"พอร์ต {label} หลุด")
        self._src_seen = (ok, error)

    def _reset_pi_log(self) -> None:
        self._pi_shown = False  # what the log last said: True = "ได้ข้อมูลจาก Pi"
        self._pi_down_t = float("-inf")  # when "ไม่มีข้อมูลจาก Pi" was last logged
        self._pi_hidden = 0  # drops not logged because of PI_LOG_S

    def _watch_pi(self, now: float, ok: bool, error: str, label: str, was_ok: bool) -> None:
        """Logs "ได้/ไม่มีข้อมูลจาก Pi": the first change each way at once, later drops at most
        once per PI_LOG_S, so a flapping Wi-Fi can't push everything else out of the log.
        Drops not logged are counted; a drop that lasts is still logged when the limit ends."""
        if ok:
            if not self._pi_shown:
                self.note(f"ได้ข้อมูลจาก Pi {label}")
                self._pi_shown = True
            elif self._pi_hidden and now - self._pi_down_t >= PI_LOG_S:
                self.note(f"ข้อมูลจาก Pi ขาดสั้นๆ อีก {self._pi_hidden} ครั้ง (Wi-Fi ไม่นิ่ง)")
                self._pi_hidden = 0
        elif error:
            self._pi_shown = False  # the error was logged; data again logs "ได้ข้อมูลจาก Pi"
        elif self._pi_shown:
            if now - self._pi_down_t >= PI_LOG_S:
                others = self._pi_hidden if was_ok else max(0, self._pi_hidden - 1)
                more = f" (ก่อนหน้านี้ขาดสั้นๆ อีก {others} ครั้ง)" if others else ""
                self.note(f"ไม่มีข้อมูลจาก Pi{more}")
                self._pi_shown, self._pi_down_t, self._pi_hidden = False, now, 0
            elif was_ok:
                self._pi_hidden += 1

    def _advance(self, now: float) -> None:
        if self.phase == "countdown":
            if self._cal_gain_due is not None and now >= self._cal_gain_due:
                self._cal_gain_due = None
                self._send_cal_gain()
            if now >= self.take["t_start"]:
                self.phase = "recording"
                self.phase_end = self.take["t_end"]
        elif self.phase == "recording" and now >= self.take["t_end"] + self._grace():
            self._finish_take()
        elif self.phase == "rest" and now >= self.phase_end:
            self._begin_countdown(now)

    def _send_cal_gain(self) -> None:
        src = self.sources.get(self.mode)
        send = getattr(src, "send_command", None)
        if send is not None and send("CAL_GAIN"):
            self.note("ส่ง CAL_GAIN ไปที่ Rx (ปรับ Gain ห้องว่างก่อนเริ่ม baseline)")

    def _grace(self) -> float:
        """How long to wait after a take for its last frames (late UDP packets)."""
        return TIMING[self.mode].finish_grace_s

    def _pick_activity(self, b: dict) -> str:
        """The activity of the next take. In a step with several activities, the one with the
        most takes still to do goes next (first in the list on a tie), so they take turns."""
        acts = b["acts"]
        if len(acts) == 1:
            return acts[0]
        if not b.get("need"):
            return acts[b["done"] % len(acts)]
        left = [b["need"][a] - self.counts[(b["room"], b["volunteer"], a)] for a in acts]
        return acts[left.index(max(left))]

    def _begin_countdown(self, now: float) -> None:
        b = self.batch
        act = self.cfg.activity(self._pick_activity(b))
        self.take_seq += 1
        t_start = now + act.countdown_s
        self.take = {
            "seq": self.take_seq,
            "activity": act.id,
            "name": act.name,
            "desc": act.desc,
            "label": act.label,
            "cue_text": act.cue_text,
            "room": b["room"],
            "volunteer": b["volunteer"],
            "step_name": b["step_name"],
            "rep": b["done"] + 1,
            "reps": b["reps"],
            "t_start": t_start,
            "t_end": t_start + act.duration_s,
            "cue_at": t_start + act.cue_s if act.cue_s else None,
            "duration_s": act.duration_s,
        }
        self.take_frames = []
        self.take_lags = []
        self.take_gw_lost = 0
        self.take_ck_start = self.checksum_errors
        self.phase = "countdown"
        self.phase_end = t_start
        self._cal_gain_due = (t_start - BASELINE_CAL_BEFORE_S) if act.no_volunteer else None

    def _finish_take(self) -> None:
        tk, b = self.take, self.batch
        act = self.cfg.activity(tk["activity"])
        frames = sorted(self.take_frames, key=lambda x: x[0])
        cue_off = act.cue_s if act.cue_s else None
        q = evaluate(
            frames,
            act.duration_s,
            cue_off,
            act.expect_motion,
            self.cfg,
            self.checksum_errors - self.take_ck_start,
            act.ends_still,
            self.take_gw_lost,
            self.take_lags if self.mode == "udp" else (),  # lag_p99_ms is null for serial
        )
        kept, _ = dedupe(frames, self.cfg.rate_hz)
        room = self.cfg.room(tk["room"])
        rnd = (room.id, tk["volunteer"])
        meta = {
            "schema": 2,
            "recorder": dict(self.recorder),
            "frame_format": "csi_rx serial frame v2 (see firmware/csi_rx/csi_rx.ino)",
            "session": self.cfg.session,
            "location": self.cfg.location,
            "room": room.id,
            "room_name": room.name,
            "room_use": room.use,
            "room_setup": room.setup,
            "test_only": room.test_only,
            "recorded_at": dt.datetime.fromtimestamp(tk["t_start"])
            .astimezone()
            .isoformat(timespec="milliseconds"),
            "t_start": tk["t_start"],
            "volunteer": tk["volunteer"],
            "people_in_room": 0 if act.no_volunteer else 1,
            "activity": act.id,
            "activity_name": act.name,
            "activity_desc": act.desc,
            "label": act.label,
            "train": act.train,
            "step": tk["step_name"],
            # inside the PDF plan: a PDF room and a take still within the PDF target
            "in_plan": not room.extra and self.counts[(*rnd, act.id)] < act.target,
            "plan_extra_updated": self.cfg.plan_extra.get("updated"),
            "note": b.get("note", ""),
            "duration_s": act.duration_s,
            "countdown_s": act.countdown_s,
            "cue": None,
            "action_start_s": q.get("action_start_s"),
            "action_end_s": q.get("action_end_s"),
            "action_times": "estimated from CSI motion (0.25 s blocks)",
            "baseline_file": None if act.no_volunteer else self.baselines.get(rnd),
            "rate_hz_target": self.cfg.rate_hz,
            "device": dict(self.device),
            "transport": self.mode,
            "gateway": (
                {"ip": self.sources["udp"].status().get("label", "")}
                if self.mode == "udp"
                else None
            ),
            "quality": q,
        }
        if cue_off is not None:
            times = np.array([t for t, _ in kept]) if kept else np.zeros(0)
            meta["cue"] = {
                "offset_s": cue_off,
                "timestamp": tk["cue_at"],
                "csv_row": int(np.searchsorted(times, cue_off)) if times.size else None,
                "note": "sound/flash at this time; the movement starts right after it",
            }
        try:
            trial = self.store.next_trial(*rnd, act.id)
        except (OSError, ValueError, KeyError, AttributeError, csv.Error) as e:
            # the frames are only in memory here: never lose a take over labels.csv
            trial = self.counts[(*rnd, act.id)] + 1
            self.note(f"อ่าน labels.csv ไม่ได้ ตั้งเลขครั้งจากยอดนับ (ตรวจไฟล์นี้ด้วย): {e}")
        paths = self.store.write_take(meta, frames, kept, min_trial=trial)
        self.pending = {"meta": meta, "paths": paths}
        self.last_result = {
            "seq": tk["seq"],
            "take_id": meta["take_id"],
            "activity": act.id,
            "name": act.name,
            "room": room.id,
            "volunteer": tk["volunteer"],
            "rep": tk["rep"],
            "reps": tk["reps"],
            "status": "pending",
            **{
                k: q.get(k)
                for k in (
                    "verdict",
                    "reasons",
                    "warnings",
                    "rate_hz",
                    "air_loss_pct",
                    "gap_max_ms",
                    "rssi_median",
                    "motion_ratio",
                    "frames",
                    "frames_expected",
                    "action_start_s",
                    "action_end_s",
                )
            },
        }
        self.note(
            f"{meta['take_id']}: {q['verdict'].upper()} {q['rate_hz']} Hz "
            f"loss {q['air_loss_pct']} % {' '.join(q['reasons'] + q['warnings'])}"
        )
        held = self.cfg.review_warnings and q["warnings"]
        if q["verdict"] == "pass" and self.cfg.auto_keep_pass and not held:
            self._keep("auto")
        else:
            self.phase, self.phase_end = "review", None

    def _keep(self, by: str) -> None:
        p = self.pending
        m = p["meta"]
        self.store.keep(m, by)
        self.counts[(m["room"], m["volunteer"], m["activity"])] += 1
        if self.cfg.activity(m["activity"]).no_volunteer:
            self.baselines[(m["room"], m["volunteer"])] = m["file"]
        self.last_result["status"] = "kept"
        self.batch_kept.append(m)
        self.pending = None
        self.batch["done"] += 1
        self._next_or_idle()

    def _next_or_idle(self) -> None:
        b = self.batch
        if b["done"] >= b["reps"]:
            self.note(f"ครบ {b['reps']} เทค: {b['step_name']} / {b['room']} {b['volunteer']}")
            self._end_batch()
        else:
            act = self.cfg.activity(self.take["activity"])
            self.phase, self.phase_end, self.take = "rest", time.time() + act.rest_s, None

    # ================================================================== plan
    def plan_info(self) -> dict:
        """The applied additions and how many kept takes each room / activity has."""
        with self.lock:
            rooms: Counter = Counter()
            acts: Counter = Counter()
            for (r, _, a), n in self.counts.items():
                rooms[r] += n
                acts[a] += n
            return {
                "extra": self.cfg.plan_extra,
                "used": {"rooms": dict(rooms), "activities": dict(acts)},
            }

    def set_plan(self, extra: dict) -> None:
        with self.lock:
            self._need_recorder()
            self._idle_for_plan()
            try:
                new = plan.build(self.cfg, extra)
            except ConfigError as e:
                raise CommandError(str(e)) from None
            used = self.plan_info()["used"]
            for kind, key, old, now in (
                ("ห้อง", "rooms", self.cfg.rooms, new.rooms),
                ("ท่า", "activities", self.cfg.activities, new.activities),
            ):
                kept = {x.id for x in now}
                for x in old:
                    n = used[key].get(x.id, 0)
                    if x.id not in kept and n:
                        raise CommandError(f"ลบ{kind} '{x.id}' ไม่ได้ มีข้อมูล {n} ครั้ง — ให้ซ่อนแทน")
            try:
                new = plan.save_extra(self.cfg, extra)
            except OSError as e:
                raise CommandError(f"บันทึกแผนไม่ได้: {e}") from None
            self._swap_cfg(new, f"แก้แผน -> {plan.extra_path(new)}")

    def reset_plan(self) -> None:
        with self.lock:
            self._need_recorder()
            self._idle_for_plan()
            try:
                new = plan.reset_extra(self.cfg)
            except OSError as e:
                raise CommandError(f"รีเซ็ตแผนไม่ได้: {e}") from None
            self._swap_cfg(new, "กลับไปใช้แผน PDF (ไฟล์แผนเดิมย้ายไปเป็น plan-extra_old_*)")

    def _need_recorder(self) -> None:
        if self.view_only:
            raise CommandError("โหมดดูอย่างเดียว บันทึกหรือแก้แผนไม่ได้")

    def _idle_for_plan(self) -> None:
        if self.phase != "idle":
            raise CommandError("หยุดบันทึกก่อนแก้แผน")

    def _swap_cfg(self, new: Config, msg: str) -> None:
        self.cfg = new
        self.store.cfg = new
        for v in [v for r in new.rooms for v in r.volunteers]:
            if v not in self.volunteers:
                self.volunteers.append(v)
        self.plan_rev += 1
        self.note(msg)
        self._snapshot = self._build_snapshot(time.time())

    # ================================================================== commands
    def command(self, action: str, args: dict, who: str = "remote") -> dict:
        if action == "source":  # stops a source thread, so it can't run under self.lock
            return self._cmd_source(args, who)
        with self.lock:
            self._need_recorder()
            fn = {
                "start": self._cmd_start,
                "stop": self._cmd_stop,
                "keep": self._cmd_keep,
                "redo": self._cmd_redo,
                "discard": self._cmd_discard,
                "mark": self._cmd_mark,
                "confirm": self._cmd_confirm,
            }.get(action)
            if fn is None:
                raise CommandError(f"unknown action {action!r}")
            fn(args, who)
            self._snapshot = self._build_snapshot(time.time())
            return {"ok": True}

    def _cmd_source(self, a: dict, who: str) -> dict:
        """Switches between the Rx on USB serial and the Raspberry Pi over UDP.

        The new mode is set under self.lock, so from then on the old source's data is
        dropped by _on_source_data. The old source is stopped after the lock is released:
        its thread may be blocked on self.lock inside on_data, and joining it while holding
        the lock would hang until the join timeout. _switch_lock keeps two switches (or a
        switch and start/stop) from interleaving their start()/stop() calls."""
        with self._switch_lock:
            with self.lock:
                self._need_recorder()
                if self.phase != "idle":
                    raise CommandError("หยุดบันทึกก่อนเปลี่ยนแหล่งข้อมูล")
                mode = a.get("mode")
                if mode not in SOURCE_MODES:
                    raise CommandError(f"ไม่รู้จักแหล่งข้อมูล {mode!r} (serial หรือ udp)")
                if mode == self.mode:
                    return {"ok": True}
                old, self.mode = self.mode, mode
                self.clock = make_clock(mode)
                for buf in (self.recent, self.rows, self.amp_recent, self.lags):
                    buf.clear()
                self.device = {}
                self.device_stat = ""
                self._src_seen = (False, "")  # log the new source's state from the start
                self._reset_pi_log()
                try:
                    local_state.save(self.state_path, {"source": mode})
                except OSError as e:
                    self.note(f"บันทึก {self.state_path.name} ไม่ได้: {e}")
                self.note(f"แหล่งข้อมูล: {SOURCE_NAMES[mode]}")
                running = self._running
            if old == "serial":
                self.sources["serial"].stop()
            if mode == "serial" and running:
                self.sources["serial"].start()
        with self.lock:
            self._snapshot = self._build_snapshot(time.time())
        return {"ok": True}

    def _cmd_start(self, a: dict, who: str) -> None:
        if self.phase == "summary":
            raise CommandError("ยืนยันหน้าสรุปผลก่อน")
        if self.phase != "idle":
            raise CommandError("กำลังทำงานอยู่ กดหยุดก่อน")
        try:
            room = self.cfg.room(str(a.get("room") or self.cfg.rooms[0].id))
        except KeyError:
            raise CommandError("ไม่รู้จักห้องนี้") from None
        if room.hidden:
            raise CommandError("ห้องนี้ถูกซ่อนในแผน")
        vol = str(a.get("volunteer", "")).strip()
        if not NAME_RE.match(vol):
            raise CommandError("รหัสอาสาสมัครใช้ได้แค่ A-Z a-z 0-9 _ - (ใช้รหัสแทนชื่อ)")
        need = step_i = None
        if a.get("step") is not None:
            try:
                step_i = int(a["step"])
                if step_i < 0:
                    raise IndexError
                step = self.cfg.steps[step_i]
            except (TypeError, ValueError, IndexError):
                raise CommandError("ไม่รู้จักขั้นนี้ในแผน") from None
            if all(self.cfg.activity(x).hidden for x in step.acts):
                raise CommandError("ขั้นนี้ถูกซ่อนในแผน")
            acts, name, need = list(step.acts), step.name, dict(step.cum)
            left = sum(
                max(0, min(step.per[x], step.cum[x] - self.counts[(room.id, vol, x)]))
                for x in step.acts
            )
            default_reps = left or step.reps
        else:
            try:
                act = self.cfg.activity(str(a.get("activity", "")))
            except KeyError:
                raise CommandError("ไม่รู้จักท่านี้") from None
            acts, name, default_reps = [act.id], act.name, 1
        try:
            reps = int(a.get("reps") or default_reps)
        except (TypeError, ValueError):
            raise CommandError("จำนวนเทคต้องเป็นตัวเลข") from None
        if not 1 <= reps <= 200:
            raise CommandError("จำนวนเทค 1-200")
        if not self.recent or time.time() - self.recent[-1][0] > 2.0:
            raise CommandError("ยังไม่มีสัญญาณจาก Rx — เช็ก Tx/Rx ก่อน")
        if vol not in self.volunteers:
            self.volunteers.append(vol)
        self.batch = {
            "room": room.id,
            "volunteer": vol,
            "acts": acts,
            "need": need,
            "step": step_i,  # index in cfg.steps, None for a single activity
            "step_name": name,
            "reps": reps,
            "done": 0,
            "note": str(a.get("note", ""))[:200],
        }
        self.round = {"room": room.id, "volunteer": vol}
        self.batch_kept = []
        self.note(f"เริ่ม {name} x{reps} / ห้อง {room.id} / {vol} (สั่งจาก {who})")
        has_baseline_act = any(self.cfg.activity(x).no_volunteer for x in acts)
        if not has_baseline_act and (room.id, vol) not in self.baselines:
            self.note(f"ยังไม่มี baseline ของรอบ {room.id} {vol} — บันทึกห้องว่างก่อน")
        elif not has_baseline_act:
            was = self._baseline_transport(self.baselines[(room.id, vol)])
            if was is not None and was != self.mode:
                self.note(f"รอบนี้ baseline เก็บผ่าน {was} แต่ตอนนี้ใช้ {self.mode}")
        self._begin_countdown(time.time())

    def _baseline_transport(self, rel: str) -> str | None:
        """Transport the round's baseline was recorded with; None when its json can't be read."""
        try:
            path = (self.cfg.data_dir / rel).with_suffix(".json")
            meta = json.loads(path.read_text(encoding="utf-8"))
            return str(meta.get("transport", "serial"))
        except (OSError, ValueError, AttributeError):
            return None

    def _cmd_stop(self, a: dict, who: str) -> None:
        if self.phase == "review":
            raise CommandError("เลือก เก็บ / บันทึกใหม่ / ทิ้ง ก่อน")
        if self.phase == "summary":
            raise CommandError("ยืนยันหน้าสรุปผลก่อน")
        if self.phase != "idle":
            self.note(f"หยุด (สั่งจาก {who}) — เทคที่กำลังบันทึกไม่ถูกเก็บ")
        self._end_batch()

    def _need_review(self) -> None:
        if self.phase != "review" or not self.pending:
            raise CommandError("ไม่มีเทคที่รอตัดสิน")

    def _cmd_keep(self, a: dict, who: str) -> None:
        self._need_review()
        self.note(f"เก็บ {self.pending['meta']['take_id']} (สั่งจาก {who})")
        self._keep(who)

    def _cmd_redo(self, a: dict, who: str) -> None:
        self._need_review()
        self.store.discard(self.pending["paths"])
        self.note(f"ทิ้ง {self.pending['meta']['take_id']} แล้วบันทึกใหม่ (สั่งจาก {who})")
        self.last_result["status"] = "discarded"
        self.pending = None
        self._begin_countdown(time.time())

    def _cmd_discard(self, a: dict, who: str) -> None:
        self._need_review()
        self.store.discard(self.pending["paths"])
        self.note(f"ทิ้ง {self.pending['meta']['take_id']} และหยุด (สั่งจาก {who})")
        self.last_result["status"] = "discarded"
        self.pending = None
        self._end_batch()

    # ================================================================== summary
    def _end_batch(self) -> None:
        """Every way a batch ends: kept takes are shown for a last check before idle."""
        b = self.batch
        self.phase_end, self.take, self.batch = None, None, None
        self._cal_gain_due = None
        if not b or not self.batch_kept:
            self.phase = "idle"
            return
        self.summary_seq += 1
        self.summary = {
            "id": self.summary_seq,
            "step_name": b["step_name"],
            "room": b["room"],
            "volunteer": b["volunteer"],
            "reps": b["reps"],
            "takes": [
                {
                    "id": f"{m['session']}/{m['volunteer']}/{m['files']['json']}",
                    "take_id": m["take_id"],
                    "activity": m["activity"],
                    "name": m["activity_name"],
                    "trial": m["trial"],
                    "verdict": m["quality"]["verdict"],
                    "reasons": list(m["quality"]["reasons"]),
                    "warnings": list(m["quality"]["warnings"]),
                    "keep": True,
                }
                for m in self.batch_kept
            ],
        }
        self.phase = "summary"

    def _need_summary(self, a: dict) -> dict:
        if self.phase != "summary" or not self.summary or a.get("summary_id") != self.summary["id"]:
            raise CommandError("หน้าสรุปผลนี้ปิดไปแล้ว")
        return self.summary

    def _cmd_mark(self, a: dict, who: str) -> None:
        for t in self._need_summary(a)["takes"]:
            if t["take_id"] == a.get("take_id"):
                t["keep"] = bool(a.get("keep"))
                return
        raise CommandError("ไม่มีรายการนี้ในหน้าสรุปผล")

    def _cmd_confirm(self, a: dict, who: str) -> None:
        takes = self._need_summary(a)["takes"]
        drop = {t["take_id"] for t in takes if not t["keep"]}
        seen = a.get("drop")  # what the confirming screen showed; the other one may have changed
        if not isinstance(seen, list) or sorted(map(str, seen)) != sorted(drop):
            raise CommandError("รายการที่เลือกเปลี่ยนแล้ว ดูอีกครั้งก่อนยืนยัน")
        metas = [m for m in self.batch_kept if m["take_id"] in drop]
        if metas:
            try:
                problems = self.store.reject(metas, who)
            except OSError as e:
                raise CommandError(
                    f"แก้ labels.csv / manifest.csv ไม่ได้ ปิดโปรแกรมที่เปิดไฟล์อยู่แล้วลองใหม่: {e}"
                ) from None
            for msg in problems:
                self.note(msg)
            self.counts, self.baselines = self.store.load_counts()
            if self.last_result and self.last_result["take_id"] in drop:
                self.last_result["status"] = "discarded"
        self.note(f"ยืนยันสรุปผล: เก็บ {len(takes) - len(drop)} ทิ้ง {len(drop)} (สั่งจาก {who})")
        self.phase, self.summary, self.batch_kept = "idle", None, []

    # ================================================================== snapshots
    def _live(self, now: float) -> dict:
        frames = [(t, f) for t, f in self.recent if now - t <= LIVE_STATS_S]
        last_age = now - self.recent[-1][0] if self.recent else None
        sources = {k: src.status() for k, src in self.sources.items()}
        active = sources[self.mode]
        lags = [lag for t, lag in self.lags if now - t <= LIVE_STATS_S]
        live = {
            "source": self.mode,
            "sources": sources,
            "port": active.get("label", ""),
            "port_ok": bool(active.get("ok")),
            "port_error": active.get("error", ""),
            "lag_p99_ms": round(float(np.percentile(lags, 99)) * 1000, 0) if lags else None,
            "gw_loss_pct": active.get("gw_loss_pct") if self.mode == "udp" else None,
            "last_frame_age_s": None if last_age is None else round(last_age, 2),
            "rate_hz": 0,
            "rssi": None,
            "air_loss_pct": None,
            "gap_max_ms": None,
            "uart_lost": 0,
            "checksum_errors": self.checksum_errors,
            "motion": None,
            "rx_ch": None,  # channel the Rx is receiving CSI on (from the frames)
            "status": "none",
        }
        if frames:
            live["rx_ch"] = Counter(f.channel for _, f in frames).most_common(1)[0][0]
        if len(frames) >= 3:
            st = LinkStats(rate_hz=self.cfg.rate_hz)
            kept = [(t, f) for t, f in frames if st.add(f)]
            last1 = [f for t, f in kept if now - t <= 1.0]
            t = np.array([x for x, _ in kept])
            gaps = np.diff(np.append(t, now)) * 1000
            live.update(
                rate_hz=len(last1),
                rssi=int(np.median([f.rssi for f in last1])) if last1 else None,
                air_loss_pct=round(st.air_loss_pct, 2),
                gap_max_ms=round(float(gaps.max()), 0),
                uart_lost=st.uart_lost,
            )
            q = self.cfg
            if (
                live["rate_hz"] >= q.min_rate_hz
                and st.air_loss_pct <= q.max_air_loss_pct
                and gaps.max() <= q.max_gap_ms
            ):
                live["status"] = "ok"
            elif live["rate_hz"] >= 0.8 * q.min_rate_hz:
                live["status"] = "warn"
            else:
                live["status"] = "bad"
        if len(self.amp_recent) >= 10 and last_age is not None and last_age < 1.0:
            live["motion"] = round(float(np.std(np.array(self.amp_recent), axis=0).mean()), 3)
        return live

    def _build_snapshot(self, now: float) -> dict:
        counts: dict[str, dict[str, dict[str, int]]] = {}  # room -> volunteer -> activity
        for (r, v, a), n in self.counts.items():
            counts.setdefault(r, {}).setdefault(v, {})[a] = n
        return {
            "server_time": now,
            "view_only": self.view_only,
            "phase": self.phase,
            "phase_end": self.phase_end,
            "take": dict(self.take) if self.take else None,
            "batch": dict(self.batch) if self.batch else None,
            "last_result": dict(self.last_result) if self.last_result else None,
            "summary": {**self.summary, "takes": [dict(t) for t in self.summary["takes"]]}
            if self.summary
            else None,
            "link": self._live(now),
            "device": dict(self.device),
            "counts": counts,
            "baselines": sorted(f"{r}/{v}" for r, v in self.baselines),
            "round": dict(self.round) if self.round else None,
            "volunteers": list(self.volunteers),
            "plan_rev": self.plan_rev,
            "log": list(self.log)[-8:],
            "session_dir": str(self.store.session_dir),
        }

    def snapshot(self) -> dict:
        with self.lock:
            return self._snapshot

    def rows_since(self, cursor: int) -> tuple[list, int]:
        with self.lock:
            out = [[round(t, 3), *amp] for n, t, amp in self.rows if n > cursor]
            return out, (self.rows[-1][0] if self.rows else cursor)
