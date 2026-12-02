"""Живая перезагрузка каталога: ограниченная (1 попытка) перекомпиляция `providers.d/` и безопасный swap.

Ничего не ослабляет: проверка схем и SHA-сверка остаются в `config_lock.check_lock`;
здесь только пересобираются артефакты (`fleet.json` + `catalog.lock.json`) из манифестов.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

RECOMPILABLE_REASONS = frozenset({"fleet_lock_sha256_mismatch", "lock_missing", "fleet_missing"})
ROUTING_HASH_REASON = "routing_catalog_hash_invalid"
EXPLICIT_FLEET_ENV = "DROID_DSH_BRIDGE_FLEET"
LOCK_NAME = "catalog.lock.json"
_log = logging.getLogger(__name__)


def lock_path_for(fleet_path: Path) -> Path:
    """Сайдкар-замок рядом с каталогом (`ROOT/fleet.json` -> `ROOT/catalog.lock.json`)."""
    return Path(fleet_path).with_name(LOCK_NAME)


def can_recompile(providers_dir: Path) -> bool:
    """Есть реальный компилируемый `providers.d/` (а не синтетическая папка только со схемами)."""
    return (Path(providers_dir) / "_fleet.yaml").is_file()


def recompile(
    providers_dir: Path, fleet_path: Path, lock_path: Path, *, only_if_changed: bool = False
) -> bool:
    """Одна атомарная пересборка `providers.d/` в `fleet_path` + `lock_path`; сбой — откат и `False`.

    `only_if_changed`: артефакты уже соответствуют манифестам — ничего не пишем (`True`).
    """
    from core import catalog_flags
    from core.catalog_promote import REGISTRY_FILE, write_compiled_state
    from core.fleet_compiler import (
        atomic_write_bytes,
        compile_from_disk,
        default_kinds,
        load_receipts,
        render_fleet_json,
    )
    from core.model_lifecycle import LifecycleRegistry

    paths = (Path(fleet_path), Path(lock_path))
    snapshot = {p: p.read_bytes() if p.is_file() else None for p in paths}
    try:
        state = catalog_flags.state_dir()
        reg_path = state / REGISTRY_FILE
        result = compile_from_disk(
            Path(providers_dir),
            None,
            kinds=default_kinds(),
            registry=LifecycleRegistry.load(reg_path) if reg_path.is_file() else None,
            receipts=load_receipts(state / "probes"),
            now=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        if only_if_changed and paths[1].is_file() and snapshot[paths[0]] == render_fleet_json(result.fleet):
            return True
        write_compiled_state(result, *paths)
        return True
    except Exception as exc:  # noqa: BLE001 - любой сбой = fail-closed вызывающим слоем
        _log.warning("fleet_recompile_failed err=%s", type(exc).__name__)
        for path, data in snapshot.items():
            try:
                path.unlink(missing_ok=True) if data is None else atomic_write_bytes(path, data)
            except OSError:
                pass
        return False


def recompile_if_drifted(providers_dir: Path, fleet_path: Path, lock_path: Path) -> bool:
    """Перекомпилирует, если `check_lock` видит дрейф (sha/lock/fleet отсутствуют); `True` — артефакты обновлены."""
    from core.config_lock import check_lock

    if not can_recompile(providers_dir):
        return False
    rep = check_lock(fleet_path, lock_path, providers_dir)
    if rep.status == "ok" or rep.reason not in RECOMPILABLE_REASONS:
        return False
    return recompile(providers_dir, fleet_path, lock_path)


def managed(env: dict[str, str] | None = None) -> bool:
    """Каталог управляемый (не задан явный `DROID_DSH_BRIDGE_FLEET`): только такой можно перезаписывать."""
    return not (os.environ if env is None else env).get(EXPLICIT_FLEET_ENV)


def load_or_recover(load: Callable[[], Any], fleet_path: Path, providers_dir: Path) -> Any:
    """Старт: `load()`; при `routing_catalog_hash_invalid` — одна перекомпиляция и повтор; иначе отказ старта (exit 1)."""
    from core.catalog_flags import FleetViolation

    try:
        return load()
    except FleetViolation as first:
        violation = first
        if first.reason == ROUTING_HASH_REASON and managed() and can_recompile(providers_dir) and recompile(
            providers_dir, fleet_path, lock_path_for(fleet_path)
        ):
            try:
                return load()
            except FleetViolation as second:
                violation = second
        sys.stderr.write(f"fleet_invalid model={violation.model} reason={violation.reason}\n")
        sys.stderr.flush()
        raise SystemExit(1) from None


def refresh(
    load: Callable[[], Any], current: Any, fleet_path: Path, providers_dir: Path
) -> tuple[Any, list[str]]:
    """`(новый_каталог, failed)`; при сбое parse/compile/schema остаётся `current`, `failed == ["fleet"]`."""
    try:
        if managed() and can_recompile(providers_dir):
            if not recompile(providers_dir, fleet_path, lock_path_for(fleet_path), only_if_changed=True):
                return current, ["fleet"]
        new = load()
    except (Exception, SystemExit):  # noqa: BLE001 - FleetViolation/SystemExit(1) из загрузчика
        _log.warning("fleet_refresh_failed: keeping previous catalog")
        return current, ["fleet"]
    return new, []


def make_refresh(mod: Any, providers_dir: Path) -> Callable[[], list[str]]:
    """`_refresh_fleet` для хаба: состояние (`FLEET`, `FLEET_PATH`, `_load_fleet`) берётся из `mod` в момент вызова."""

    def _refresh_fleet() -> list[str]:
        current = mod.FLEET
        new, failed = refresh(mod._load_fleet, current, mod.FLEET_PATH, providers_dir)
        if not failed and new.get("sha256") != current.get("sha256"):
            mod.FLEET = new
            if (add := getattr(new, "add_listener", None)) is not None:
                add(mod._invalidate_effort_specs_cache)
            mod._invalidate_effort_specs_cache()
            mod._MODELS_CACHE.clear()  # атомарно; /v1/models сразу видит новые модели
        return failed

    return _refresh_fleet
