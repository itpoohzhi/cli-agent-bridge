"""Тесты безопасной диагностики причин сбоя компиляции и логирования отката."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path

import pytest

from core import fleet_compiler
from core import fleet_live_reload as flr
from core.compile_diagnostics import _ALLOWED_CAUSE_CODES, root_cause_code
from core.fleet_compiler import CompileError
from core.provider_manifest import ManifestError


def _chain_error(outer: BaseException, *causes: BaseException) -> BaseException:
    """Связывает исключения цепочкой `__cause__` от внешнего к глубочайшему."""
    current = outer
    for cause in causes:
        current.__cause__ = cause
        current = cause
    return outer


def test_root_cause_code_extracts_yaml_unavailable_from_compile_chain() -> None:
    """Цепочка `CompileError -> ManifestError(yaml_unavailable) -> ModuleNotFoundError`."""
    exc = _chain_error(
        CompileError("header_unreadable"),
        ManifestError("yaml_unavailable"),
        ModuleNotFoundError("No module named 'yaml'"),
    )
    assert root_cause_code(exc) == "yaml_unavailable"


def test_root_cause_code_distinguishes_provider_yaml_invalid_from_yaml_unavailable() -> None:
    """Сбой парсинга YAML даёт `provider_yaml_invalid` и отличается от `yaml_unavailable`."""
    exc = _chain_error(
        CompileError("header_unreadable"),
        ManifestError("provider_yaml_invalid"),
        ValueError("bad yaml"),
    )
    code = root_cause_code(exc)
    assert code == "provider_yaml_invalid"
    assert code != "yaml_unavailable"


def test_root_cause_code_handles_cause_and_context_cycles() -> None:
    """Циклы в `__cause__` и `__context__` завершаются без зависания."""
    first = RuntimeError("cycle-a")
    second = ValueError("cycle-b")
    first.__cause__ = second
    second.__cause__ = first
    assert root_cause_code(first) == "ValueError"

    ctx_a = RuntimeError("ctx-a")
    ctx_b = KeyError("ctx-b")
    ctx_a.__context__ = ctx_b
    ctx_b.__context__ = ctx_a
    assert root_cause_code(ctx_a) == "KeyError"


def test_root_cause_code_never_leaks_exception_message_or_secret() -> None:
    """Произвольное исключение возвращает только имя класса без секрета из сообщения."""
    secret = "sk-secret12345"
    code = root_cause_code(RuntimeError(f"Bearer {secret}"))
    assert code == "RuntimeError"
    assert secret not in code
    assert "Bearer" not in code


def test_root_cause_code_ignores_unlisted_slug() -> None:
    """Неразрешённый `.slug` не попадает в результат (закрытый список кодов)."""
    unlisted = ManifestError("Bearer sk-secret999")
    assert unlisted.slug not in _ALLOWED_CAUSE_CODES
    assert root_cause_code(unlisted) == "ManifestError"

    wrapped = _chain_error(CompileError("header_unreadable"), unlisted)
    assert root_cause_code(wrapped) == "header_unreadable"


def test_root_cause_code_maps_stdlib_leaf_exceptions() -> None:
    """Классификация stdlib-исключений без `.slug` без чтения их текста."""
    assert root_cause_code(ModuleNotFoundError("secret", name="yaml")) == "yaml_unavailable"
    assert root_cause_code(ImportError("secret", name="yaml")) == "yaml_unavailable"
    assert root_cause_code(ModuleNotFoundError("secret", name="other")) == "ModuleNotFoundError"
    assert root_cause_code(FileNotFoundError("/private/secret/file")) == "file_not_found"
    assert root_cause_code(PermissionError("/private/secret/key")) == "permission_denied"
    assert root_cause_code(json.JSONDecodeError("secret", "{", 0)) == "json_decode_error"


def test_root_cause_code_falls_back_to_context_when_cause_is_none() -> None:
    """При `exc.__cause__ is None` обход продолжается через `__context__`."""
    outer = CompileError("header_unreadable")
    outer.__context__ = ManifestError("yaml_unavailable")
    assert root_cause_code(outer) == "yaml_unavailable"


def _make_yaml_unavailable_failure(fleet_path: Path) -> Callable[..., object]:
    """Фабрика сбойного компилятора: портит `fleet.json` и бросает цепочку `yaml_unavailable`."""

    def _fail(*_args: object, **_kwargs: object) -> object:
        fleet_path.write_bytes(b"corrupted-during-compile")
        raise _chain_error(
            CompileError("header_unreadable"),
            ManifestError("yaml_unavailable"),
            ModuleNotFoundError("No module named 'yaml'"),
        )

    return _fail


def test_fleet_live_reload_logs_yaml_unavailable_cause_and_restores_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """При сбое перекомпиляции логируется `cause=yaml_unavailable`, а файлы откатываются."""
    providers_dir = tmp_path / "providers.d"
    providers_dir.mkdir()
    fleet_path, lock_path = tmp_path / "fleet.json", tmp_path / "catalog.lock.json"
    original_fleet, original_lock = b'{"original": "fleet"}\n', b'{"original": "lock"}\n'
    fleet_path.write_bytes(original_fleet)
    lock_path.write_bytes(original_lock)
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))

    restore_calls: list[dict[Path, bytes | None]] = []
    real_restore = flr.restore_files

    def _spy_restore(snapshot: dict[Path, bytes | None]) -> bool:
        restore_calls.append(dict(snapshot))
        return real_restore(snapshot)

    monkeypatch.setattr(flr, "restore_files", _spy_restore)
    monkeypatch.setattr(fleet_compiler, "default_kinds", lambda: {})
    monkeypatch.setattr(fleet_compiler, "compile_from_disk", _make_yaml_unavailable_failure(fleet_path))

    with caplog.at_level(logging.WARNING, logger="core.fleet_live_reload"):
        ok = flr.recompile(providers_dir, fleet_path, lock_path)

    assert ok is False
    assert "fleet_recompile_failed err=CompileError cause=yaml_unavailable" in caplog.text
    assert len(restore_calls) == 1
    assert fleet_path.read_bytes() == original_fleet
    assert lock_path.read_bytes() == original_lock
