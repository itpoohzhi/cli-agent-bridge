"""Матрица read-anywhere и файловой изоляции для инструментов exec-loop."""

# pyright: strict

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import exec_loop_tools_exec
from core.exec_loop_paths import resolve_confined_path
from core.exec_loop_tools_exec import ExecLoopToolRuntime
from core.exec_loop_types import (
    ERR_EXEC_LOOP_TOOL_FORBIDDEN, ExecLoopContext, ExecLoopLimits,
    ToolCallRequest, ToolExecutionResult,
)


def _ctx(
    cwd: Path, *, profile: str = "coder", unrestricted: bool = True,
    sensitive_roots: tuple[str, ...] = (),
) -> ExecLoopContext:
    """Собрать контекст выполнения с реальным рабочим каталогом."""
    return ExecLoopContext(
        profile=profile, canonical_cwd=str(cwd.resolve()),
        sensitive_roots=sensitive_roots, unrestricted_coder=unrestricted,
        limits=ExecLoopLimits(), model_id="gemini-4-neon-high",
        stream=False, request_id="test-read-anywhere",
    )


def _run(ctx: ExecLoopContext, name: str, **arguments: object) -> ToolExecutionResult:
    """Выполнить инструмент через реальный ExecLoopToolRuntime и закрыть ресурсы."""
    runtime = ExecLoopToolRuntime()
    try:
        return runtime.execute(ToolCallRequest("read-anywhere", name, json.dumps(arguments)), ctx)
    finally:
        runtime.close()


def _make_workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Создать изолированную раскладку: cwd, внешний каталог и чувствительный корень."""
    cwd, outside = tmp_path / "cwd", tmp_path / "outside"
    vault = tmp_path / "parent_secret" / "Vault"
    cwd.mkdir()
    outside.mkdir()
    (vault / "nested").mkdir(parents=True)
    _ = (cwd / "local.txt").write_text("local-old\n", encoding="utf-8")
    _ = (outside / "note.txt").write_text("outside-note\n", encoding="utf-8")
    _ = (outside / "other.txt").write_text("other\n", encoding="utf-8")
    _ = (vault / "nested" / "secret.txt").write_text("top-secret\n", encoding="utf-8")
    return cwd, outside, vault


def _darwin_uname() -> SimpleNamespace:
    """Имитировать macOS (Darwin) для проверки регистронезависимого сопоставления."""
    return SimpleNamespace(sysname="Darwin")


def test_unrestricted_coder_reads_outside_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unrestricted coder читает и перечисляет нечувствительные пути вне cwd."""
    cwd, outside, _ = _make_workspace(tmp_path)
    (cwd / "note_link").symlink_to(outside / "note.txt")
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _ctx(cwd, profile="coder", unrestricted=True)

    for read_path in (str(outside / "note.txt"), "../outside/note.txt",
                      "note_link", "~/outside/note.txt"):
        result = _run(ctx, "read_file", path=read_path)
        assert result.ok and result.output == "outside-note\n", read_path

    for list_path in (str(outside), "../outside"):
        result = _run(ctx, "list_directory", path=list_path)
        assert result.ok and result.output.splitlines() == ["note.txt", "other.txt"], list_path


def test_unrestricted_coder_blocks_sensitive_roots(tmp_path: Path) -> None:
    """Чувствительные корни, их потомки, симлинки и предки (AD-003) запрещены."""
    cwd, _, vault = _make_workspace(tmp_path)
    (cwd / "link_vault").symlink_to(vault, target_is_directory=True)
    (cwd / "link_secret").symlink_to(vault / "nested" / "secret.txt")
    ctx = _ctx(cwd, profile="coder", unrestricted=True, sensitive_roots=(str(vault),))

    read_targets = (str(vault), str(vault / "nested" / "secret.txt"),
                    "link_secret", str(vault.parent))
    list_targets = (str(vault), str(vault / "nested"), "link_vault", str(vault.parent))
    for target in read_targets:
        result = _run(ctx, "read_file", path=target)
        assert not result.ok and "sensitive_path" in result.output, target
    for target in list_targets:
        result = _run(ctx, "list_directory", path=target)
        assert not result.ok and "sensitive_path" in result.output, target


def test_unrestricted_coder_blocks_darwin_case_insensitive_sensitive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """На Darwin проверка sensitive_roots выполняется без учёта регистра."""
    cwd, _, vault = _make_workspace(tmp_path)
    monkeypatch.setattr(os, "uname", _darwin_uname)
    upper_vault = tmp_path / "parent_secret" / "VAULT"
    ctx = _ctx(cwd, profile="coder", unrestricted=True, sensitive_roots=(str(vault),))

    read_res = _run(ctx, "read_file", path=str(upper_vault / "nested" / "secret.txt"))
    list_res = _run(ctx, "list_directory", path=str(upper_vault))
    assert not read_res.ok and "sensitive_path" in read_res.output
    assert not list_res.ok and "sensitive_path" in list_res.output

    # Обратное направление: корень задан в верхнем регистре, запрос в исходном.
    upper_ctx = _ctx(cwd, profile="coder", unrestricted=True, sensitive_roots=(str(upper_vault),))
    reverse_res = _run(upper_ctx, "read_file", path=str(vault / "nested" / "secret.txt"))
    assert not reverse_res.ok and "sensitive_path" in reverse_res.output


def test_unrestricted_coder_rejects_nul_byte_in_read_file(tmp_path: Path) -> None:
    """Путь с NUL-байтом отклоняется с кодом invalid_path."""
    cwd, outside, _ = _make_workspace(tmp_path)
    ctx = _ctx(cwd, profile="coder", unrestricted=True)

    for bad_path in (f"{outside / 'note.txt'}\x00.txt", "local\x00.txt"):
        result = _run(ctx, "read_file", path=bad_path)
        assert not result.ok and "invalid_path" in result.output, bad_path


def test_unrestricted_coder_blocks_writes_outside_cwd(tmp_path: Path) -> None:
    """Запись и патч вне cwd отклоняются без какой-либо мутации диска."""
    cwd, outside, _ = _make_workspace(tmp_path)
    note = outside / "note.txt"
    (cwd / "leaf_existing").symlink_to(note)
    (cwd / "leaf_new").symlink_to(outside / "created_link.txt")
    ctx = _ctx(cwd, profile="coder", unrestricted=True)

    write_targets = (str(outside / "created_abs.txt"), str(note), "../outside/created_rel.txt",
                     "../outside/note.txt", "leaf_existing", "leaf_new")
    for target in write_targets:
        res = _run(ctx, "write_file", path=target, content="mutated")
        assert not res.ok and "path_outside_cwd" in res.output, target

    for target in (str(note), "../outside/note.txt", "leaf_existing"):
        res = _run(ctx, "apply_patch", path=target, target="outside", replacement="hacked")
        assert not res.ok and "path_outside_cwd" in res.output, target

    # Явная проверка отсутствия мутации диска.
    assert not (outside / "created_abs.txt").exists()
    assert not (outside / "created_rel.txt").exists()
    assert not (outside / "created_link.txt").exists()
    assert note.read_text(encoding="utf-8") == "outside-note\n"
    assert (cwd / "leaf_existing").is_symlink() and (cwd / "leaf_new").is_symlink()


def test_unrestricted_coder_writes_and_patches_inside_cwd(tmp_path: Path) -> None:
    """Запись и патч внутри cwd работают и подтверждаются на диске."""
    cwd, _, _ = _make_workspace(tmp_path)
    ctx = _ctx(cwd, profile="coder", unrestricted=True)

    assert _run(ctx, "write_file", path="created.txt", content="alpha\n").ok
    assert (cwd / "created.txt").read_text(encoding="utf-8") == "alpha\n"
    assert _run(ctx, "apply_patch", path="created.txt", target="alpha", replacement="beta").ok
    assert (cwd / "created.txt").read_text(encoding="utf-8") == "beta\n"


def test_restricted_coder_blocks_all_ops_outside_cwd(tmp_path: Path) -> None:
    """Ограниченный coder (unrestricted=False) не выходит за cwd ни на чтение, ни на запись."""
    cwd, outside, _ = _make_workspace(tmp_path)
    ctx = _ctx(cwd, profile="coder", unrestricted=False)

    for target in (str(outside / "note.txt"), "../outside/note.txt"):
        res = _run(ctx, "read_file", path=target)
        assert not res.ok and "path_outside_cwd" in res.output, target
    for target in (str(outside), "../outside"):
        res = _run(ctx, "list_directory", path=target)
        assert not res.ok and "path_outside_cwd" in res.output, target
    for target in (str(outside / "new.txt"), "../outside/new.txt"):
        res = _run(ctx, "write_file", path=target, content="nope")
        assert not res.ok and "path_outside_cwd" in res.output, target
    for target in (str(outside / "note.txt"), "../outside/note.txt"):
        res = _run(ctx, "apply_patch", path=target, target="outside", replacement="x")
        assert not res.ok and "path_outside_cwd" in res.output, target

    assert not (outside / "new.txt").exists()
    assert (outside / "note.txt").read_text(encoding="utf-8") == "outside-note\n"


@pytest.mark.parametrize("unrestricted", [False, True])
def test_ro_profile_confinement_and_mutating_tools_forbidden(
    tmp_path: Path, unrestricted: bool,
) -> None:
    """Профиль ro всегда ограничен cwd и запрещает все мутирующие инструменты."""
    cwd, outside, _ = _make_workspace(tmp_path)
    ctx = _ctx(cwd, profile="ro", unrestricted=unrestricted)

    for target in (str(outside / "note.txt"), "../outside/note.txt"):
        res = _run(ctx, "read_file", path=target)
        assert not res.ok and "path_outside_cwd" in res.output, target
    for target in (str(outside), "../outside"):
        res = _run(ctx, "list_directory", path=target)
        assert not res.ok and "path_outside_cwd" in res.output, target

    mutating = (
        _run(ctx, "write_file", path="local.txt", content="nope"),
        _run(ctx, "apply_patch", path="local.txt", target="old", replacement="new"),
        _run(ctx, "bash", command="pwd"),
    )
    for res in mutating:
        assert not res.ok and res.error_code == ERR_EXEC_LOOP_TOOL_FORBIDDEN
    assert (cwd / "local.txt").read_text(encoding="utf-8") == "local-old\n"


@pytest.mark.parametrize("unrestricted", [False, True])
def test_direct_full_profile_cannot_read_outside_cwd(
    tmp_path: Path, unrestricted: bool,
) -> None:
    """Регрессия AD-001: профиль direct-full не получает read-anywhere вне cwd."""
    cwd, outside, _ = _make_workspace(tmp_path)
    ctx = _ctx(cwd, profile="direct-full", unrestricted=unrestricted)

    for target in (str(outside / "note.txt"), "../outside/note.txt"):
        res = _run(ctx, "read_file", path=target)
        assert not res.ok and "path_outside_cwd" in res.output, target
    for target in (str(outside), "../outside"):
        res = _run(ctx, "list_directory", path=target)
        assert not res.ok and "path_outside_cwd" in res.output, target


def test_resolve_confined_path_backwards_compatibility(tmp_path: Path) -> None:
    """resolve_confined_path строго удерживает путь в cwd даже для unrestricted coder."""
    cwd, outside, _ = _make_workspace(tmp_path)
    (cwd / "escape_link").symlink_to(outside / "note.txt")
    ctx = _ctx(cwd, profile="coder", unrestricted=True)

    assert exec_loop_tools_exec.resolve_confined_path is resolve_confined_path
    assert resolve_confined_path("local.txt", ctx) == (cwd / "local.txt").resolve()

    for allow_missing_leaf in (False, True):
        for outside_path in (str(outside / "note.txt"), "../outside/note.txt", "escape_link"):
            with pytest.raises(ValueError, match="^path_outside_cwd$"):
                _ = resolve_confined_path(
                    outside_path, ctx, allow_missing_leaf=allow_missing_leaf,
                )
