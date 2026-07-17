"""Live run status — "always show what's being done".

The night/run loop continuously upserts `runs/status.json` as it moves through items and tasks;
`pipe status` reads it. Everything here is best-effort and never raises: a status write must not
be able to break a dispatch. Timestamps use wall-clock (`datetime.now`) since this is the harness
process, not a resumable workflow.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path


def _path(runs_dir: str | Path) -> Path:
    return Path(runs_dir) / "status.json"


def update(runs_dir: str | Path, **fields: object) -> None:
    """Merge `fields` into the status file and stamp `updated`. Never raises."""
    try:
        p = _path(runs_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        cur: dict = {}
        if p.exists():
            try:
                cur = json.loads(p.read_text())
            except (json.JSONDecodeError, OSError):
                cur = {}
        cur.update(fields)
        cur["updated"] = datetime.now().isoformat(timespec="seconds")
        p.write_text(json.dumps(cur, indent=2, default=str))
    except Exception:  # noqa: BLE001 — a status write must NEVER break a dispatch
        pass


def read(runs_dir: str | Path) -> dict:
    """Current status dict (empty if none written yet)."""
    p = _path(runs_dir)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
