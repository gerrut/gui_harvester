"""Persistent harvest state per endpoint (data/<endpoint>/state.json).

The state holds the resumption token of an unfinished harvest, so a harvest
that failed or was stopped can be resumed where it was left off, and the date
of the last successful harvest, used for incremental ("check new records")
harvests.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class HarvestState:
    status: str = "idle"  # idle | queued | running | completed | failed | stopped
    mode: str = ""  # full | incremental
    run_id: str = ""
    run_started: str | None = None
    from_date: str | None = None
    resumption_token: str | None = None
    run_response_date: str | None = None  # responseDate of the first request of the run
    page: int = 0
    run_records: int = 0
    run_deleted: int = 0
    run_retries: int = 0
    complete_list_size: int | None = None
    cursor: int | None = None
    total_records: int = 0
    total_deleted: int = 0
    total_retries: int = 0
    last_successful_harvest: str | None = None  # used as 'from' for incremental harvests
    last_successful_run_finished: str | None = None
    last_successful_run_records: int | None = None
    last_error: str = ""
    granularity: str | None = None
    run_set: str | None = None  # set and metadataPrefix of the current run: a resumption token
    run_prefix: str | None = None  # is only valid for the list it was issued for
    updated: str | None = None

    @property
    def resumable(self) -> bool:
        return bool(self.resumption_token) and self.status in ("failed", "stopped", "running", "queued")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "HarvestState":
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in (d or {}).items() if k in names})


def state_path(endpoint_dir: Path) -> Path:
    return endpoint_dir / "state.json"


def load_state(endpoint_dir: Path) -> HarvestState:
    path = state_path(endpoint_dir)
    if not path.exists():
        return HarvestState()
    try:
        with open(path, encoding="utf-8") as fh:
            return HarvestState.from_dict(json.load(fh))
    except (OSError, ValueError):
        return HarvestState()


def save_state(endpoint_dir: Path, state: HarvestState) -> None:
    endpoint_dir.mkdir(parents=True, exist_ok=True)
    state.updated = utcnow_iso()
    path = state_path(endpoint_dir)
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state.to_dict(), fh, indent=2)
    os.replace(tmp, path)
