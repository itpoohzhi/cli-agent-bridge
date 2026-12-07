from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path


@dataclass(frozen=True, slots=True)
class StateMountSpec:
    source: Path
    target: Path
    writable: bool = True


@dataclass(frozen=True, slots=True)
class RuntimeStateConfig:
    enabled: bool
    root: Path
    mode: str = "live"
    snapshot_rw: bool = False
    source: str = "default"

    @property
    def config_digest(self) -> str:
        return sha256(
            f"{int(self.enabled)}|{self.root}|{self.mode}|{int(self.snapshot_rw)}".encode(
                "utf-8"
            )
        ).hexdigest()[:12]


@dataclass(frozen=True, slots=True)
class RuntimeStateProfile:
    name: str = "agy-cli"
    target_subdir: str = ".gemini/antigravity-cli"
    leaves: tuple[str, ...] = ("conversations", "brain", "implicit")


@dataclass(frozen=True, slots=True)
class RuntimeStateIdentity:
    slot_name: str
    generation: str
    config_digest: str = ""

    @property
    def safe_slot(self) -> str:
        return _sanitize_state_segment(self.slot_name)

    @property
    def safe_generation(self) -> str:
        return _sanitize_state_segment(self.generation)

    @property
    def namespace(self) -> str:
        return _digest_parts(
            (self.slot_name, self.generation, self.safe_slot, self.safe_generation)
        )


@dataclass(frozen=True, slots=True)
class RuntimeStateLayout:
    identity: RuntimeStateIdentity
    root: Path
    container_home: Path
    mount_specs: tuple[StateMountSpec, ...]
    reader_dirs: tuple[tuple[str, Path], ...]
    storage_scope_key: str
    layout_digest: str


@dataclass(frozen=True, slots=True)
class RuntimeStatePlan:
    config: RuntimeStateConfig
    identity: RuntimeStateIdentity
    profile: RuntimeStateProfile
    layout: RuntimeStateLayout
    guard_ok: bool = True
    reason: str = "ok"


def _sanitize_state_segment(raw: str, max_len: int = 64) -> str:
    suffix = "-" + sha256(raw.encode("utf-8")).hexdigest()[:8]
    if max_len <= len(suffix):
        raise ValueError("max_len must leave room for a slug and hash suffix")
    slug = re.sub(r"[^A-Za-z0-9._-]", "_", raw).strip(".") or "state"
    return slug[: max_len - len(suffix)] + suffix


def _digest_parts(parts: tuple[str, ...]) -> str:
    payload = "".join(f"{len(part)}:{part}" for part in parts)
    return sha256(payload.encode("utf-8")).hexdigest()
