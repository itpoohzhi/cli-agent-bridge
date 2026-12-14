"""Unit-тесты stateless runtime-конфигурации телеметрии (`core/telemetry_config.py`)."""

from __future__ import annotations

import ast
import json
import math
import subprocess
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from core import telemetry_config as tc
from core.telemetry_contracts import TelemetryBackendKind

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CONFIG_PATH = _REPO_ROOT / "core" / "telemetry_config.py"


def test_defaults_and_immutability() -> None:
    """Все новые флаги по умолчанию False, движок AUTO, конфиг неизменяем."""
    cfg = tc.resolve_runtime_config({})
    assert cfg == tc.TelemetryRuntimeConfig()
    assert cfg.master_enabled is False
    assert cfg.per_sink_ack_enabled is False
    assert cfg.quality_guards_enabled is False
    assert cfg.session_index_enabled is False
    assert cfg.db_backend is TelemetryBackendKind.AUTO
    assert cfg.backend_config_warning == ""
    assert cfg.overflow_policy == tc.DEFAULT_OVERFLOW_POLICY
    assert cfg.sessions_dir == tc.DEFAULT_SESSIONS_DIR
    assert cfg.session_index_db_path == ""
    assert cfg.session_index_interval_s == tc.DEFAULT_SESSION_INDEX_INTERVAL_S
    assert cfg.hash_retention_max_rows == tc.DEFAULT_HASH_RETENTION_MAX
    assert cfg.recovery_tail_limit == tc.DEFAULT_RECOVERY_TAIL_LIMIT
    with pytest.raises(FrozenInstanceError, match="cannot assign to field"):
        setattr(cfg, "master_enabled", True)


def test_env_switching_without_cache_and_gigarc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Переключение env и GigaRC отражается сразу на следующем вызове без кэша."""
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "missing_dyn.json"))
    monkeypatch.delenv(tc.ENV_MASTER_ENABLED, raising=False)
    monkeypatch.delenv(tc.ENV_PER_SINK_ACK_ENABLED, raising=False)
    monkeypatch.delenv(tc.ENV_DB_BACKEND, raising=False)

    assert tc.resolve_runtime_config().master_enabled is False
    monkeypatch.setenv(tc.ENV_MASTER_ENABLED, "1")
    monkeypatch.setenv(tc.ENV_DB_BACKEND, "duckdb")
    cfg_on = tc.resolve_runtime_config()
    assert cfg_on.master_enabled is True
    assert cfg_on.db_backend is TelemetryBackendKind.DUCKDB

    dyn_path = tmp_path / "active_dyn.json"
    dyn_path.write_text(json.dumps({tc.ENV_PER_SINK_ACK_ENABLED: True}), encoding="utf-8")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(dyn_path))
    assert tc.resolve_runtime_config().per_sink_ack_enabled is True

    # Изолированный env игнорирует os.environ и GigaRC
    isolated = tc.resolve_runtime_config({tc.ENV_MASTER_ENABLED: "false", tc.ENV_DB_BACKEND: "sqlite"})
    assert isolated.master_enabled is False
    assert isolated.per_sink_ack_enabled is False
    assert isolated.db_backend is TelemetryBackendKind.SQLITE

    monkeypatch.setenv(tc.ENV_MASTER_ENABLED, "0")
    assert tc.resolve_runtime_config().master_enabled is False


def test_invalid_backend_and_overflow_policy_fallback() -> None:
    """Невалидный backend падает на AUTO с предупреждением; валидные — без него."""
    bad = tc.resolve_runtime_config(
        {tc.ENV_DB_BACKEND: "postgres", tc.ENV_OVERFLOW_POLICY: "block_forever"}
    )
    assert bad.db_backend is TelemetryBackendKind.AUTO
    assert tc.ENV_DB_BACKEND in bad.backend_config_warning
    assert "postgres" in bad.backend_config_warning
    assert bad.overflow_policy == tc.DEFAULT_OVERFLOW_POLICY

    for raw, expected in (
        (" AUTO ", TelemetryBackendKind.AUTO),
        ("DuckDB", TelemetryBackendKind.DUCKDB),
        ("sqlite", TelemetryBackendKind.SQLITE),
    ):
        good = tc.resolve_runtime_config({tc.ENV_DB_BACKEND: raw, tc.ENV_OVERFLOW_POLICY: "BACKOFF"})
        assert good.db_backend is expected
        assert good.backend_config_warning == ""
        assert good.overflow_policy == tc.OVERFLOW_POLICY_BACKOFF


@pytest.mark.parametrize("bad_num", ["nan", "NaN", "inf", "-inf", "abc", ""])
def test_numeric_non_finite_and_invalid_strings_use_defaults(bad_num: str) -> None:
    """NaN, бесконечность и мусорные строки безопасно возвращают дефолты."""
    cfg = tc.resolve_runtime_config(
        {
            tc.ENV_SESSION_INDEX_INTERVAL_S: bad_num,
            tc.ENV_HASH_RETENTION_MAX: bad_num,
            tc.ENV_RECOVERY_TAIL_LIMIT: bad_num,
        }
    )
    assert math.isfinite(cfg.session_index_interval_s)
    assert cfg.session_index_interval_s == tc.DEFAULT_SESSION_INDEX_INTERVAL_S
    assert cfg.hash_retention_max_rows == tc.DEFAULT_HASH_RETENTION_MAX
    assert cfg.recovery_tail_limit == tc.DEFAULT_RECOVERY_TAIL_LIMIT


@pytest.mark.parametrize("low_val", ["0", "-5", "-0.5"])
def test_numeric_lower_bounds_enforced(low_val: str) -> None:
    """Значения <= 0 и ниже минимума ограничиваются минимальными порогами."""
    int_val = "0" if "." in low_val else low_val
    cfg = tc.resolve_runtime_config(
        {
            tc.ENV_SESSION_INDEX_INTERVAL_S: low_val,
            tc.ENV_HASH_RETENTION_MAX: int_val,
            tc.ENV_RECOVERY_TAIL_LIMIT: int_val,
        }
    )
    assert cfg.session_index_interval_s == tc.MIN_SESSION_INDEX_INTERVAL_S
    assert cfg.hash_retention_max_rows == tc.MIN_HASH_RETENTION_MAX
    assert cfg.recovery_tail_limit == tc.MIN_RECOVERY_TAIL_LIMIT

    mid = tc.resolve_runtime_config(
        {
            tc.ENV_SESSION_INDEX_INTERVAL_S: "0.25",
            tc.ENV_HASH_RETENTION_MAX: "50",
            tc.ENV_RECOVERY_TAIL_LIMIT: "12",
            tc.ENV_QUALITY_GUARDS_ENABLED: "yes",
            tc.ENV_SESSION_INDEX_ENABLED: "on",
            tc.ENV_SESSIONS_DIR: " /tmp/sess ",
            tc.ENV_SESSION_INDEX_DB: " /tmp/idx.sqlite3 ",
        }
    )
    assert mid.session_index_interval_s == tc.MIN_SESSION_INDEX_INTERVAL_S
    assert mid.hash_retention_max_rows == tc.MIN_HASH_RETENTION_MAX
    assert mid.recovery_tail_limit == 12
    assert mid.quality_guards_enabled is True
    assert mid.session_index_enabled is True
    assert mid.sessions_dir == "/tmp/sess"
    assert mid.session_index_db_path == "/tmp/idx.sqlite3"


def test_resolve_session_index_db_path(tmp_path: Path) -> None:
    """Пустой путь кладёт session_index.sqlite3 рядом с main_db_path; явный сохраняется."""
    main_db = tmp_path / "telemetry" / "bridge_telemetry.duckdb"
    sibling = tc.resolve_session_index_db_path(tc.TelemetryRuntimeConfig(), str(main_db))
    assert sibling == str(main_db.parent / "session_index.sqlite3")
    assert tc.resolve_session_index_db_path(tc.TelemetryRuntimeConfig(), "bridge.db") == "session_index.sqlite3"

    explicit_path = tmp_path / "custom" / "my_index.sqlite3"
    cfg = tc.TelemetryRuntimeConfig(session_index_db_path=str(explicit_path))
    assert tc.resolve_session_index_db_path(cfg, str(main_db)) == str(explicit_path)


def test_defaults_untouched_and_module_stateless() -> None:
    """core/defaults.py не изменён, а core/telemetry_config.py не содержит Any/dict-кэшей."""
    diff = subprocess.run(
        ["git", "diff", "--name-only", "--", "core/defaults.py"],
        cwd=_REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert diff.stdout.strip() == ""

    tree = ast.parse(_CONFIG_PATH.read_text(encoding="utf-8"), filename=str(_CONFIG_PATH))
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            assert not isinstance(node.value, (ast.Dict, ast.List, ast.Set))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert "Any" not in names
