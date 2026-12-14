"""Archive expired legacy quarantine records through FP05; never mutate SQ state."""
from __future__ import annotations

import json
import math
import stat
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from core.quarantine_machine.ledger import validate_ledger_data
from core.shared_state_gate import (
    MutationAuditReport, MutationGateConfig, QuiescencePolicy, SharedStateMutationGate, SystemProbes,
)
from core.shared_state_lease import MutationGateError, snapshot_regular_file


@dataclass(frozen=True, slots=True)
class Fp08Config:
    quarantine_dir: Path
    sentinel_ts: float
    now_ts: float
    backup_dir: Path


def _assert_not_sq_checkpoint(paths: Sequence[Path]) -> None:
    for path in paths:
        names = (str(path.absolute()).lower(), str(path.resolve()).lower())
        if any(part in name for name in names for part in ("sq-checkpoint", "sq-quota", "429-cache")):
            raise ValueError(f"protected SQ checkpoint: {path}")


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("JSON object required")
    return cast(dict[str, object], value)


def _expired(record: object, now_ts: float) -> bool:
    rec = _object(record)
    ts = rec.get("quarantine_until")
    return (rec.get("state") == "QUARANTINE" and isinstance(ts, (int, float))
            and not isinstance(ts, bool) and ts <= now_ts)


def _sentinel(line: bytes, sentinel_ts: float) -> bool:
    value: object = json.loads(line)
    if not isinstance(value, dict):
        return False
    ts = _object(value).get("ts")
    return (isinstance(ts, (int, float)) and not isinstance(ts, bool)
            and abs(ts - sentinel_ts) < 1e-6)


def _clean_journal(payload: bytes, sentinel_ts: float) -> bytes:
    lines = payload.splitlines(keepends=True)
    kept = [line for line in lines if not _sentinel(line, sentinel_ts)]
    result = b"".join(kept)
    if payload and not result and any(not _sentinel(line, sentinel_ts) for line in lines):
        raise MutationGateError("refusing empty non-sentinel journal")
    return result


def _clean_ledger(payload: bytes, config: Fp08Config) -> bytes:
    data = _object(json.loads(payload))
    validate_ledger_data(data)
    records = _object(data["records"])
    data["records"] = {key: rec for key, rec in records.items() if not _expired(rec, config.now_ts)}
    _object(data["meta"]).update({
        "archived_at_utc": datetime.fromtimestamp(config.now_ts, timezone.utc).isoformat(),
        "archive_backup_dir": str(config.backup_dir), "decommissioned_by": "FP08",
        "health_source_of_truth": "sq-checkpoint",
    })
    validate_ledger_data(data)
    return (json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n").encode()


def _post_check(config: Fp08Config, backups: dict[Path, Path]) -> dict[str, object]:
    ledger = config.quarantine_dir / "ledger-v2.json"
    journal = config.quarantine_dir / "journal.jsonl"
    data = _object(json.loads(ledger.read_bytes()))
    validate_ledger_data(data)
    if any(_expired(rec, config.now_ts) for rec in _object(data["records"]).values()):
        raise MutationGateError("expired QUARANTINE records remain")
    payload = journal.read_bytes()
    if any(_sentinel(line, config.sentinel_ts) for line in payload.splitlines(keepends=True)):
        raise MutationGateError("sentinel journal lines remain")
    if payload != _clean_journal(backups[journal].read_bytes(), config.sentinel_ts):
        raise MutationGateError("non-sentinel journal bytes changed")
    manifest = _object(json.loads((config.backup_dir / "backup-manifest.json").read_bytes()))
    entries = cast(list[dict[str, object]], manifest["files"])
    for entry in entries:
        if stat.S_IMODE(snapshot_regular_file(Path(str(entry["target"]))).mode) != stat.S_IMODE(int(str(entry["mode"]))):
            raise MutationGateError("target mode changed")
    return {"expired_quarantine": 0, "sentinel_lines": 0, "mode_preserved": True}


def run_fp08(
    *, quarantine_dir: Path, port_file: Path | None, backup_dir: Path, session_id: str,
    actor: str, ttl_s: float, quiet_window_s: float, lock_wait_s: float, lock_poll_s: float,
    sentinel_ts: float, now_ts: float | None = None, probes: SystemProbes | None = None,
) -> MutationAuditReport:
    _assert_not_sq_checkpoint((quarantine_dir, backup_dir))
    now = time.time() if now_ts is None else now_ts
    if not math.isfinite(now) or not math.isfinite(sentinel_ts):
        raise ValueError("finite now_ts and sentinel_ts required")
    config = Fp08Config(quarantine_dir, sentinel_ts, now, backup_dir)
    ledger, journal = quarantine_dir / "ledger-v2.json", quarantine_dir / "journal.jsonl"
    _assert_not_sq_checkpoint((ledger, journal))
    policy = QuiescencePolicy(
        port_file, ("BRIDGE_QUARANTINE_V2_ENABLED",), (("BRIDGE_QUARANTINE_V2_ENABLED", "false"),),
        (), quiet_window_s, (quarantine_dir / "ledger-v2.lock", quarantine_dir / "journal.lock"),
        lock_wait_s, lock_poll_s,
    )
    gate = SharedStateMutationGate(MutationGateConfig(
        quarantine_dir / "state.mutation-lease.json", backup_dir, actor, session_id, "FP08", ttl_s, policy,
    ), probes)

    def transform(raw: dict[Path, bytes]) -> dict[Path, bytes]:
        return {ledger: _clean_ledger(raw[ledger], config),
                journal: _clean_journal(raw[journal], sentinel_ts)}

    return gate.run((ledger, journal), transform, lambda backups: _post_check(config, backups))
