from __future__ import annotations

import hashlib
import json
import logging
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.config_validator import validate
from core.wave2_flags import FLAG_CONFIG_LOCK_MODE, resolved_mode


@dataclass(frozen=True, slots=True)
class LockReport:
    status: str
    reason: str = ""
    drifted: bool = False
    fleet_sha256: str = ""
    lock_fleet_sha256: str = ""
    violations: tuple[str, ...] = ()

    @classmethod
    def skipped(cls) -> LockReport:
        return cls(status="skipped")


def _schema_violations(doc: Any, schema_path: Path, label: str) -> tuple[str, ...]:
    if not schema_path.exists():
        return ()
    try:
        schema = json.loads(schema_path.read_bytes())
    except (OSError, ValueError) as exc:
        return (f"{label}:schema_load_error:{exc}",)
    if not isinstance(schema, Mapping):
        return (f"{label}:schema_must_be_object",)
    try:
        issues = validate(doc, schema)
    except ValueError as exc:
        return (f"{label}:schema_error:{exc}",)
    return tuple(
        f"{label}:{issue.path}:{issue.keyword}:{issue.message}"
        for issue in issues
    )


def check_lock(fleet_path: Path, lock_path: Path, providers_dir: Path) -> LockReport:
    if not fleet_path.exists():
        return LockReport(status="missing", reason="fleet_missing", drifted=True)
    if not lock_path.exists():
        return LockReport(status="missing", reason="lock_missing", drifted=True)
    try:
        raw = fleet_path.read_bytes()
        fleet_sha = hashlib.sha256(raw).hexdigest()
        fleet = json.loads(raw)
    except (OSError, ValueError) as exc:
        return LockReport(status="invalid", reason=f"fleet_json_error: {exc}", drifted=True)
    try:
        lock = json.loads(lock_path.read_bytes())
    except (OSError, ValueError) as exc:
        return LockReport(status="invalid", reason=f"lock_json_error: {exc}", drifted=True, fleet_sha256=fleet_sha)
    if not isinstance(lock, Mapping):
        return LockReport(status="invalid", reason="lock_json_must_be_object", drifted=True, fleet_sha256=fleet_sha)
    raw_lock_sha = lock.get("fleet_sha256", "")
    lock_sha = raw_lock_sha if isinstance(raw_lock_sha, str) else ""
    schema_dir = providers_dir / "_schema"
    violations = _schema_violations(fleet, schema_dir / "fleet.schema.json", "fleet")
    violations += _schema_violations(lock, schema_dir / "catalog-lock.schema.json", "catalog_lock")
    if fleet_sha != lock_sha:
        return LockReport("drift", "fleet_lock_sha256_mismatch", True, fleet_sha, lock_sha, violations)
    if violations:
        return LockReport("invalid", "config_schema_violation", True, fleet_sha, lock_sha, violations)
    return LockReport(status="ok", fleet_sha256=fleet_sha, lock_fleet_sha256=lock_sha)


def _auto_recompile(rep: LockReport, fleet_path: Path, lock_path: Path, providers_dir: Path) -> LockReport | None:
    """Одна попытка пересобрать управляемые артефакты из `providers.d/`; `None` — не вышло (fail-closed сохраняется).

    Только для управляемого каталога (без `DROID_DSH_BRIDGE_FLEET`); при неуспешной повторной проверке
    замка диск возвращается к исходным байтам обоих файлов.
    """
    from core import fleet_live_reload as flr

    if rep.status not in ("drift", "missing") or rep.reason not in flr.RECOMPILABLE_REASONS:
        return None
    if not flr.managed() or not flr.can_recompile(providers_dir):
        return None
    snapshot = flr.snapshot_files((fleet_path, lock_path))
    if not flr.recompile(providers_dir, fleet_path, lock_path):
        return None
    new_rep = check_lock(fleet_path, lock_path, providers_dir)
    if new_rep.status != "ok":
        restored = flr.restore_files(snapshot)
        logging.getLogger(__name__).warning(
            "config_lock_auto_recompile_failed reason=%s status=%s restored=%s", new_rep.reason, new_rep.status, restored
        )
        return None
    logging.getLogger(__name__).info(
        "config_lock_auto_recompiled reason=%s fleet_sha256=%s", rep.reason, new_rep.fleet_sha256
    )
    return new_rep


def startup(fleet_path: Path, lock_path: Path, providers_dir: Path, mode: str | None = None) -> LockReport:
    eff_mode = resolved_mode(FLAG_CONFIG_LOCK_MODE) if mode is None else mode
    if eff_mode == "off":
        return LockReport.skipped()
    rep = check_lock(fleet_path, lock_path, providers_dir)
    if rep.status == "ok":
        return rep
    logging.getLogger(__name__).warning(
        "config_lock_drift reason=%s status=%s violations=%d", rep.reason, rep.status, len(rep.violations)
    )
    if eff_mode == "enforce":
        recovered = _auto_recompile(rep, fleet_path, lock_path, providers_dir)  # единственная мутирующая ветка
        if recovered is not None:
            return recovered
        sys.stderr.write(f"config_lock_error: {rep.reason}\n")
        raise SystemExit(78)
    return rep
