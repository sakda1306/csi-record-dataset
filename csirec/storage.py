"""Writes takes to disk and keeps the session manifest and the dataset labels.

Layout (the data plan §9, recordings/<session>/<volunteer>/):
    <data_dir>/labels.csv                       one row per kept take, the whole dataset
    <data_dir>/<session>/manifest.csv           one row per kept take of this session + quality
    <data_dir>/<session>/<volunteer>/<room>_<volunteer>_<action>_<NN>.bin   raw frames (csi_rx v2)
                                                                 ....json  metadata + quality
                                                                 ....csv   amplitude (exp7/exp8)
    <data_dir>/<session>/_discarded/            takes thrown away (if keep_discarded)
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import shutil
import time
from collections import Counter
from pathlib import Path

from .csi_serial import Frame, encode_frame
from .quality import N_SC, amplitudes

LABEL_FIELDS = [  # the columns the data plan asks for (§9)
    "file",
    "room",
    "volunteer",
    "action",
    "label",
    "trial",
    "action_start_s",
    "action_end_s",
    "baseline_file",
    "note",
]
MANIFEST_FIELDS = [
    "take_id",
    "recorded_at",
    "room",
    "volunteer",
    "activity",
    "label",
    "trial",
    "duration_s",
    "cue_offset_s",
    "cue_row",
    "action_start_s",
    "action_end_s",
    "frames",
    "rate_hz",
    "air_loss_pct",
    "rssi_median",
    "motion_ratio",
    "verdict",
    "kept_by",
    "note",
    "bin",
    "csv",
    "json",
    "transport",
]


def _blank(v) -> object:
    return "" if v is None else v


def _rows(path: Path) -> list[dict]:
    """Rows of a dataset CSV. Excel saves them with a BOM, which utf-8-sig drops."""
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _without_rows(path: Path, column: str, values: set[str]) -> tuple[bytes, bytes] | None:
    """(bytes now, bytes without the records whose column is in values), None if none match.
    Other records keep their exact bytes; a quoted field may span several lines."""
    if not path.exists():
        return None
    old = path.read_bytes()
    used: list[str] = []

    def lines():
        for line in io.StringIO(old.decode("utf-8"), newline=""):
            used.append(line)
            yield line

    reader = csv.reader(lines())
    kept: list[str] = []
    header: list[str] | None = None
    dropped = False
    for row in reader:
        if header is None:
            header = [row[0].removeprefix("\ufeff"), *row[1:]]
            at = header.index(column) if column in header else len(header)
            kept += used
        elif at < len(row) and row[at] in values:
            dropped = True
        else:
            kept += used
        used.clear()
    return (old, "".join(kept).encode("utf-8")) if dropped else None


def _replace_all(changes: list[tuple[Path, bytes, bytes]]) -> None:
    """Swaps in every new file, or none of them (e.g. one is open in Excel on Windows)."""
    temps = [path.with_name(path.name + ".tmp") for path, _, _ in changes]
    done: list[tuple[Path, bytes]] = []
    try:
        for tmp, (_, _, new) in zip(temps, changes, strict=True):
            tmp.write_bytes(new)
        for tmp, (path, old, _) in zip(temps, changes, strict=True):
            os.replace(tmp, path)
            done.append((path, old))
    except OSError:
        for path, old in done:
            path.write_bytes(old)
        raise
    finally:
        for tmp in temps:
            tmp.unlink(missing_ok=True)


class Storage:
    def __init__(self, cfg):
        self.cfg = cfg
        self.session_dir: Path = cfg.data_dir / cfg.session
        self.manifest: Path = self.session_dir / "manifest.csv"
        self.labels: Path = cfg.data_dir / "labels.csv"

    # ------------------------------------------------------------------ counts
    def load_counts(self) -> tuple[Counter, dict]:
        """Kept takes per (room, volunteer, action) over the whole dataset, and the latest
        baseline file of each round (room, volunteer)."""
        counts: Counter = Counter()
        baselines: dict[tuple[str, str], str] = {}
        for row in _rows(self.labels):
            key = (row["room"], row["volunteer"])
            counts[(*key, row["action"])] += 1
            if self._is_baseline(row["action"]):
                baselines[key] = row["file"]
        return counts, baselines

    def next_trial(self, room: str, volunteer: str, action: str) -> int:
        """One more than the highest trial kept for this room, volunteer and action. Counting
        rows is not enough: a rejected take leaves a gap and would repeat a number."""
        used = [
            int(row["trial"])
            for row in _rows(self.labels)
            if (row["room"], row["volunteer"], row["action"]) == (room, volunteer, action)
            and row["trial"].isdigit()
        ]
        return max(used, default=0) + 1

    def _is_baseline(self, action: str) -> bool:
        try:
            return self.cfg.activity(action).no_volunteer
        except KeyError:
            return False

    def _next_index(self, folder: Path, stem_prefix: str) -> int:
        pat = re.compile(re.escape(stem_prefix) + r"_(\d{2,})\.json$")
        used = [
            int(m.group(1))
            for p in folder.glob(stem_prefix + "_*.json")
            if (m := pat.match(p.name))
        ]
        return max(used, default=0) + 1

    # ------------------------------------------------------------------ write
    def write_take(
        self,
        take: dict,
        frames: list[tuple[float, Frame]],
        kept: list[tuple[float, Frame]],
        min_trial: int = 1,
    ) -> dict:
        """Writes .bin (all frames), .csv (retries removed) and .json. Returns file paths.
        min_trial: trial numbers continue from takes kept in earlier sessions."""
        folder = self.session_dir / take["volunteer"]
        folder.mkdir(parents=True, exist_ok=True)
        prefix = f"{take['room']}_{take['volunteer']}_{take['activity']}"
        idx = max(self._next_index(folder, prefix), min_trial)
        stem = f"{prefix}_{idx:02d}"
        paths = {k: folder / f"{stem}.{k}" for k in ("bin", "csv", "json")}

        with paths["bin"].open("wb") as fh:
            for _, f in frames:
                fh.write(encode_frame(f))

        t0 = take["t_start"]
        if self.cfg.write_csv:
            with paths["csv"].open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["Timestamp", "RSSI"] + [f"Sub_{i}" for i in range(N_SC)])
                for t, f in kept:
                    amp = amplitudes(f)
                    w.writerow([f"{t0 + t:.6f}", f.rssi] + [f"{a:.4f}" for a in amp])
        else:
            paths.pop("csv")

        take["trial"] = idx
        take["take_id"] = f"{take['volunteer']}/{stem}"
        take["file"] = f"{self.cfg.session}/{take['volunteer']}/{stem}.bin"  # from data_dir
        take["files"] = {k: p.name for k, p in paths.items()}
        paths["json"].write_text(json.dumps(take, ensure_ascii=False, indent=2), encoding="utf-8")
        return {k: str(p) for k, p in paths.items()}

    # ------------------------------------------------------------------ keep / discard
    def _append(
        self, path: Path, fields: list[str], row: dict, defaults: dict | None = None
    ) -> None:
        """Appends a row. A file whose header is a strict prefix of `fields` is upgraded in
        place when `defaults` (values for the new columns) is given; any other header
        mismatch sets the old file aside."""
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            with path.open(encoding="utf-8-sig", newline="") as fh:
                header = next(csv.reader(fh), None)
            if header and header != fields:
                upgraded = defaults is not None and fields[: len(header)] == header
                if upgraded:
                    upgraded = self._upgrade(path, fields, defaults)
                if not upgraded:  # written by an older version: keep it aside
                    stamp = time.strftime("%Y%m%d%H%M%S")
                    path.rename(path.with_name(f"{path.stem}_old_{stamp}.csv"))
        new = not path.exists()
        with path.open("a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=fields)
            if new:
                w.writeheader()
            w.writerow(row)

    @staticmethod
    def _upgrade(path: Path, fields: list[str], defaults: dict) -> bool:
        """Rewrites a CSV with the new trailing columns. False when a row can't be carried over
        cleanly (nothing is changed then). OSError from the file swap propagates."""
        raw = path.read_bytes()
        with path.open(encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        if any(None in r for r in rows):  # a hand-edited row longer than the header
            return False
        out = io.StringIO(newline="")
        w = csv.DictWriter(out, fieldnames=fields, lineterminator="\r\n")
        w.writeheader()
        for r in rows:
            w.writerow({**defaults, **{k: ("" if v is None else v) for k, v in r.items()}})
        _replace_all([(path, raw, out.getvalue().encode("utf-8"))])
        return True

    def keep(self, take: dict, kept_by: str) -> None:
        q = take["quality"]
        cue = take.get("cue") or {}
        vol = take["volunteer"]
        self._append(
            self.manifest,
            MANIFEST_FIELDS,
            {
                "take_id": take["take_id"],
                "recorded_at": take["recorded_at"],
                "room": take["room"],
                "volunteer": vol,
                "activity": take["activity"],
                "label": take["label"],
                "trial": take["trial"],
                "duration_s": take["duration_s"],
                "cue_offset_s": cue.get("offset_s", ""),
                "cue_row": _blank(cue.get("csv_row")),
                "action_start_s": _blank(take.get("action_start_s")),
                "action_end_s": _blank(take.get("action_end_s")),
                "frames": q.get("frames", ""),
                "rate_hz": q.get("rate_hz", ""),
                "air_loss_pct": q.get("air_loss_pct", ""),
                "rssi_median": q.get("rssi_median", ""),
                "motion_ratio": _blank(q.get("motion_ratio")),
                "verdict": q["verdict"],
                "kept_by": kept_by,
                "note": take.get("note", ""),
                "bin": f"{vol}/{take['files']['bin']}",
                "csv": f"{vol}/{take['files']['csv']}" if "csv" in take["files"] else "",
                "json": f"{vol}/{take['files']['json']}",
                "transport": take.get("transport", "serial"),
            },
            {"transport": "serial"},
        )
        notes = [take.get("note", "")]
        if not take.get("train", True):
            notes.append("ไม่ใช้ฝึก")
        if take.get("label") == "none":
            notes.append("ห้องว่าง")
        if take.get("in_plan") is False:
            notes.append("นอกแผน")
        self._append(
            self.labels,
            LABEL_FIELDS,
            {
                "file": take["file"],
                "room": take["room"],
                "volunteer": vol,
                "action": take["activity"],
                "label": take["label"],
                "trial": take["trial"],
                "action_start_s": _blank(take.get("action_start_s")),
                "action_end_s": _blank(take.get("action_end_s")),
                "baseline_file": take.get("baseline_file") or "",
                "note": "; ".join(n for n in notes if n),
            },
        )

    def reject(self, metas: list[dict], by: str) -> list[str]:
        """Takes kept takes out of the dataset: their rows leave labels.csv and the manifests,
        their files move to _discarded/. Raises OSError with nothing changed when a CSV can't
        be rewritten; returns messages for files that could not be moved afterwards."""
        wanted = [(self.labels, "file", {m["file"] for m in metas})]
        for session in sorted({m["session"] for m in metas}):
            ids = {m["take_id"] for m in metas if m["session"] == session}
            wanted.append((self.cfg.data_dir / session / "manifest.csv", "take_id", ids))
        changes = []
        for path, column, values in wanted:
            found = _without_rows(path, column, values)
            if found:
                changes.append((path, *found))
        _replace_all(changes)

        problems: list[str] = []
        at = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        for m in metas:
            session_dir = self.cfg.data_dir / m["session"]
            paths = {k: session_dir / m["volunteer"] / name for k, name in m["files"].items()}
            try:
                meta = {**m, "discarded": {"at": at, "by": by}}
                if paths["json"].exists():
                    paths["json"].write_text(
                        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                self._move_to_discarded(session_dir, paths.values())
            except OSError as e:
                problems.append(f"ย้าย {m['take_id']} ไป _discarded ไม่ได้: {e}")
        return problems

    def discard(self, paths: dict) -> None:
        if not self.cfg.keep_discarded:
            for p in paths.values():
                Path(p).unlink(missing_ok=True)
            return
        self._move_to_discarded(self.session_dir, paths.values())

    def _move_to_discarded(self, session_dir: Path, paths) -> None:
        dest = session_dir / "_discarded"
        dest.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%H%M%S")
        for p in map(Path, paths):
            if p.exists():
                target = dest / f"{p.parent.name}__{p.stem}__{stamp}{p.suffix}"
                shutil.move(str(p), target)
