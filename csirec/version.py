"""Recorder version and git revision recorded into every take JSON."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _read_version(root: Path) -> str:
    try:
        data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        return str(data["project"]["version"])
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return "unknown"


def _git(args: list[str], cwd: Path) -> str | None:
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return res.stdout.strip() if res.returncode == 0 else None


def recorder_info(repo_root: Path | None = None) -> dict[str, str | bool | None]:
    """Returns version, short git commit, and dirty flag. Never raises if git is absent."""
    root = _REPO_ROOT if repo_root is None else repo_root
    commit = _git(["rev-parse", "--short", "HEAD"], root)
    status = _git(["status", "--porcelain"], root) if commit is not None else None
    return {
        "version": _read_version(root),
        "commit": commit,
        "dirty": None if status is None else bool(status),
    }
