"""Checkpoint and incremental migration state management."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from just_rust_it.io_utils import atomic_write_json, read_json


STATE_FILENAME = ".just_rust_it_state.json"


@dataclass
class CheckpointState:
    """Tracks completed phases and per-file checksums for resumable runs."""

    schema_version: str = "1.0"
    source_root: str = ""
    last_updated_utc: str = ""
    completed_phases: list[str] = field(default_factory=list)
    file_checksums: dict[str, str] = field(default_factory=dict)
    generated_files: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CheckpointState:
        return cls(
            schema_version=data.get("schema_version", "1.0"),
            source_root=data.get("source_root", ""),
            last_updated_utc=data.get("last_updated_utc", ""),
            completed_phases=list(data.get("completed_phases", [])),
            file_checksums=dict(data.get("file_checksums", {})),
            generated_files=dict(data.get("generated_files", {})),
        )


def load_checkpoint(output_dir: Path) -> CheckpointState:
    state_path = output_dir / STATE_FILENAME
    if state_path.exists():
        return CheckpointState.from_dict(read_json(state_path))
    return CheckpointState()


def save_checkpoint(output_dir: Path, state: CheckpointState) -> Path:
    state.last_updated_utc = datetime.now(timezone.utc).isoformat()
    state_path = output_dir / STATE_FILENAME
    atomic_write_json(state_path, state.to_dict())
    return state_path
