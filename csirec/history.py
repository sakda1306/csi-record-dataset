"""Every take recorded into the dataset folder, read fresh from disk so takes made on other
days (or synced in by Google Drive) show up.

    <data_dir>/<session>/<volunteer>/*.json   "kept" if labels.csv lists it, else "unlisted"
    <data_dir>/<session>/_discarded/*.json    "discarded"

Folders exported by tools/action-editor (*_edited_*) are not part of the dataset.
"""

from __future__ import annotations

import csv
import json
import threading
from pathlib import Path, PurePosixPath

DISCARDED = "_discarded"

_cache: dict[str, tuple[tuple, dict]] = {}  # path -> ((mtime, size), metadata)
_cache_lock = threading.Lock()


def resolve(data_dir: Path, take_id: str) -> Path:
    """The json file of an id from scan(). ValueError for anything else, so a request can
    never read outside the dataset folder."""
    rel = PurePosixPath(take_id)
    if rel.is_absolute() or len(rel.parts) != 3 or ".." in rel.parts or rel.suffix != ".json":
        raise ValueError(f"bad take id {take_id!r}")
    root = data_dir.resolve()
    path = (root / rel).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f"no such take {take_id!r}")
    return path


def _meta(path: Path) -> dict:
    st = path.stat()
    stamp = (st.st_mtime_ns, st.st_size)
    with _cache_lock:
        hit = _cache.get(str(path))
    if hit and hit[0] == stamp:
        return hit[1]
    meta = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise ValueError("ไม่ใช่ข้อมูลของการบันทึก")
    with _cache_lock:
        _cache[str(path)] = (stamp, meta)
    return meta


def _listed(data_dir: Path) -> set[str]:
    try:
        with (data_dir / "labels.csv").open(encoding="utf-8-sig", newline="") as fh:
            return {row.get("file") or "" for row in csv.DictReader(fh)}
    except FileNotFoundError:
        return set()


def _entry(data_dir: Path, path: Path, listed: set[str]) -> dict:
    session, folder = path.parts[-3], path.parts[-2]
    discarded = folder == DISCARDED
    error = None
    try:
        m = _meta(path)
    except (OSError, ValueError) as e:
        m, error = {}, f"อ่านไฟล์ไม่ได้: {e}"
    recorded_at = str(m.get("recorded_at") or "")
    quality = m.get("quality") if isinstance(m.get("quality"), dict) else {}
    volunteer = m.get("volunteer") or (path.name.split("__")[0] if discarded else folder)
    return {
        "id": path.relative_to(data_dir).as_posix(),
        "date": recorded_at[:10],
        "recorded_at": recorded_at,
        "session": session,
        "room": m.get("room") or "",
        "volunteer": volunteer,
        "activity": m.get("activity") or "",
        "name": m.get("activity_name") or m.get("activity") or path.stem,
        "label": m.get("label") or "",
        "trial": m.get("trial"),
        "verdict": quality.get("verdict") or "",
        "warnings": quality.get("warnings") or [],
        "status": "discarded" if discarded else "kept" if m.get("file") in listed else "unlisted",
        "error": error,
    }


def scan(data_dir: Path) -> list[dict]:
    """All takes, newest first."""
    listed = _listed(data_dir)
    items = [
        _entry(data_dir, p, listed)
        for p in data_dir.glob("*/*/*.json")
        if "_edited_" not in p.parts[-3] and not p.name.startswith(".")
    ]
    items.sort(key=lambda t: (t["recorded_at"], t["id"]), reverse=True)
    return items
