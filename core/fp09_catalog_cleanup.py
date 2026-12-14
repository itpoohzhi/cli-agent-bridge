"""Archive derived catalogue quarantine fields through the shared FP05 gate."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from core.config_validator import validate
from core.shared_state_gate import (
    MutationAuditReport, MutationGateConfig, QuiescencePolicy, SharedStateMutationGate, SystemProbes,
)
from core.shared_state_lease import MutationGateError


@dataclass(frozen=True, slots=True)
class Fp09Config:
    catalog_lock: Path
    schema_path: Path
    adr_ref: str
    sq_checkpoint_ref: str
    updated_at_utc: str


def _assert_catalog_lock_only(path: Path) -> None:
    for candidate in (path.absolute(), path.resolve()):
        if any(part.lower() in ("fleet.json", "fleet.compiled.json", "models", "providers.d")
               for part in candidate.parts):
            raise ValueError("fleet files are outside FP09")
        if candidate.name != "catalog.lock.json":
            raise ValueError("FP09 requires catalog.lock.json")


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("JSON object required")
    return cast(dict[str, object], value)


def _validated(payload: bytes, schema: dict[str, object]) -> dict[str, object]:
    data = _object(json.loads(payload))
    violations = validate(data, schema)
    if violations:
        raise MutationGateError(f"catalog schema violations: {violations}")
    return data


def _archive(payload: bytes, config: Fp09Config, schema: dict[str, object]) -> bytes:
    data = _validated(payload, schema)
    inputs = _object(data.setdefault("inputs", {}))
    inputs["health_source_of_truth"] = {
        "mode": "derived_archived", "source_of_truth": "sq-checkpoint",
        "sq_checkpoint_path": config.sq_checkpoint_ref, "adr": config.adr_ref,
        "cleanup_fixpoint": "FP09", "updated_at_utc": config.updated_at_utc,
    }
    for value in _object(data.get("models", {})).values():
        model = _object(value)
        if model.get("status") != "quarantine":
            continue
        model["quarantine_archived"] = {
            "previous_status": "quarantine",
            "previous_quorum_eligible": model.get("quorum_eligible"),
            "archived_at_utc": config.updated_at_utc,
        }
        model["status"] = "confirmed"
        model["quorum_eligible"] = bool(
            model.get("family") and model.get("family_source") in ("exact_map", "owned_by", "prefix")
        )
    result = (json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n").encode()
    _validated(result, schema)
    return result


def _post_check(config: Fp09Config, backups: dict[Path, Path],
                schema: dict[str, object]) -> dict[str, object]:
    current = _validated(config.catalog_lock.read_bytes(), schema)
    previous = _validated(backups[config.catalog_lock].read_bytes(), schema)
    if set(current) != set(previous):
        raise MutationGateError("catalog top-level keys changed")
    if current["fleet_sha256"] != previous["fleet_sha256"]:
        raise MutationGateError("fleet_sha256 changed")
    if any(_object(model).get("status") == "quarantine"
           for model in _object(current.get("models", {})).values()):
        raise MutationGateError("quarantine models remain")
    return {"schema_violations": 0, "quarantine_models": 0, "fleet_sha256_unchanged": True}


def run_fp09(
    *, catalog_lock: Path, schema_path: Path, port_file: Path | None, backup_dir: Path,
    session_id: str, actor: str, ttl_s: float, quiet_window_s: float, lock_wait_s: float,
    lock_poll_s: float, adr_ref: str, sq_checkpoint_ref: str, probes: SystemProbes | None = None,
) -> MutationAuditReport:
    _assert_catalog_lock_only(catalog_lock)
    config = Fp09Config(catalog_lock, schema_path, adr_ref, sq_checkpoint_ref,
                       datetime.now(timezone.utc).isoformat())
    schema = _object(json.loads(schema_path.read_bytes()))
    policy = QuiescencePolicy(
        port_file, ("BRIDGE_QUARANTINE_V2_ENABLED",), (("BRIDGE_QUARANTINE_V2_ENABLED", "false"),),
        ("fleet_compile.py", "sync_codex_catalog.py"), quiet_window_s,
        (catalog_lock.with_suffix(".lock"),), lock_wait_s, lock_poll_s,
    )
    gate = SharedStateMutationGate(MutationGateConfig(
        catalog_lock.parent / "state.mutation-lease.json", backup_dir, actor, session_id,
        "FP09", ttl_s, policy,
    ), probes)
    return gate.run((catalog_lock,), lambda raw: {catalog_lock: _archive(raw[catalog_lock], config, schema)},
                    lambda backups: _post_check(config, backups, schema))
