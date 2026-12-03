"""Small per-computer settings chosen on the web pages (local-state.json, not in git)."""

from __future__ import annotations

import json
import os
from pathlib import Path


def load(path: Path) -> dict:
    """The saved settings; a missing or broken file gives {}."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(path: Path, data: dict) -> None:
    """Writes the whole file at once (temp file + replace), so it is never half written."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
