"""Закрытый перечень reason_detail: от проверки ФС до тела HTTP 400."""

from __future__ import annotations

# pyright: reportAny=false

import errno
import hashlib
import os
import stat
from dataclasses import fields, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Final, get_args
from unittest.mock import Mock

import pytest

from core.exec_profile_capabilities import lookup_backend_capabilities
from core.exec_profile_config import ExecProfileConfigStore
from core.exec_profile_cwd import CwdCheckInput, inspect_exec_cwd, open_verified_cwd_fd
from core.exec_profile_dispatch import authorize_route_execution
from core.exec_profile_host import ExecProfileService
from core.exec_profile_http import reject_exec_error
from core.exec_profile_policy import resolve_exec_plan
from core.exec_profile_types import (
    ALLOWED_EXEC_PROFILES,
    CwdFacts,
    CwdReasonDetail,
    ExecConfigSnapshot,
    ExecGrant,
    ExecPolicyInput,
    ExecReject,
    ExecRequest,
)
from core.http_post_context import PostRequestContext
from core.http_post_routing import PostRoute

OUTSIDE: Final = "cwd_outside_roots"
TOKEN: Final = "TOKEN-SENTINEL"
# Перечень продублирован намеренно: расширение контракта должно ронять тест.
CLOSED_DETAILS: Final[tuple[CwdReasonDetail, ...]] = (
    "not_in_granted_roots",
    "root_chain_unsafe",
    "cwd_chain_unsafe",
    "identity_changed",
    "neutral_chain_unsafe",
    "cwd_missing",
    "not_a_directory_or_symlink",
    "io_denied",
)


def _trusted(info: os.stat_result) -> os.stat_result:
    values = list(info)
    values[0], values[4] = stat.S_IFDIR | 0o755, os.geteuid()
    return os.stat_result(values)


@pytest.fixture
def safe_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Делает доверенными только системных предков pytest-каталога."""
    original_stat, original_fstat = os.stat, os.fstat
    ancestors = frozenset(str(parent) for parent in tmp_path.parents)
    infos = [original_stat(parent) for parent in ancestors]
    identities = {(info.st_dev, info.st_ino) for info in infos}

    def safe_stat(
        path: str | Path | int, *, dir_fd: int | None = None, follow_symlinks: bool = True
    ) -> os.stat_result:
        info = original_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        return _trusted(info) if str(path) in ancestors else info

    def safe_fstat(fd: int) -> os.stat_result:
        info = original_fstat(fd)
        return _trusted(info) if (info.st_dev, info.st_ino) in identities else info

    monkeypatch.setattr(os, "stat", safe_stat)
    monkeypatch.setattr(os, "fstat", safe_fstat)
    tmp_path.chmod(0o700)
    return tmp_path


def _coder(root: Path, path: Path) -> CwdCheckInput:
    return CwdCheckInput("coder", str(path), (str(root),))


def _mkdir(path: Path, mode: int = 0o700) -> Path:
    path.mkdir(parents=True)
    path.chmod(mode)
    return path


def _swap_directory(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Подменяет каталог после открытия fd, но до сверки inode."""

    def swap(_path: str, _roots: tuple[str, ...], _fd: int) -> bool:
        _ = path.rename(path.with_name("old"))
        _ = _mkdir(path)
        return False

    monkeypatch.setattr("core.exec_profile_cwd._sensitive", swap)


def _deny_open(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original_open = os.open

    def denied(name: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if name == path.name:
            raise PermissionError(errno.EACCES, "secret exception text", str(path))
        return original_open(name, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", denied)


def _arrange(detail: CwdReasonDetail, root: Path, monkeypatch: pytest.MonkeyPatch) -> CwdCheckInput:
    """Готовит реальное состояние ФС, ведущее ровно к одной причине отказа."""
    project = root / "project"
    match detail:
        case "not_in_granted_roots":
            return _coder(_mkdir(project), _mkdir(root / "project-other"))
        case "root_chain_unsafe":
            child = _mkdir(_mkdir(project, 0o777) / "child")
            return _coder(child, child)
        case "cwd_chain_unsafe":
            return _coder(root, _mkdir(_mkdir(project, 0o777) / "child"))
        case "identity_changed":
            _swap_directory(_mkdir(project), monkeypatch)
            return _coder(root, project)
        case "neutral_chain_unsafe":
            monkeypatch.setenv("HOME", str(root))
            _ = _mkdir(root / ".cache", 0o777)
            return CwdCheckInput("ro", None)
        case "cwd_missing":
            return _coder(root, root / "missing")
        case "not_a_directory_or_symlink":
            _ = project.write_text("data")
            return _coder(root, project)
        case "io_denied":
            _deny_open(_mkdir(project), monkeypatch)
            return _coder(root, project)


def _policy_input(facts: CwdFacts) -> ExecPolicyInput:
    return ExecPolicyInput(
        request=ExecRequest("coder", requested_cwd="/repo"),
        feature_enabled=True,
        snapshot_valid=True,
        config_generation=1,
        principal_id="principal",
        grant=ExecGrant("grant", ALLOWED_EXEC_PROFILES, ("/repo",)),
        capabilities=lookup_backend_capabilities("stdio_resident", "codex-app-server-v2"),
        cwd_facts=facts,
    )


def _payload(detail: CwdReasonDetail | None) -> dict[str, dict[str, str]]:
    error = {"message": OUTSIDE, "type": OUTSIDE, "code": OUTSIDE}
    return {"error": error if detail is None else {**error, "reason_detail": detail}}


def test_closed_set_is_exact_and_path_free() -> None:
    assert get_args(CwdReasonDetail.__value__) == CLOSED_DETAILS
    assert all("/" not in detail for detail in CLOSED_DETAILS)


@pytest.mark.parametrize("detail", CLOSED_DETAILS)
def test_each_detail_is_emitted_without_leaks(
    detail: CwdReasonDetail, safe_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facts = inspect_exec_cwd(_arrange(detail, safe_root, monkeypatch), keep_dir_fd=True)
    # Точное равенство литералу исключает путь, корни, inode и текст исключения.
    assert facts.reason_detail == detail
    # Инвариант производителя: невалидный cwd_outside_roots не бывает без причины.
    assert facts.reason_detail is not None and facts.reason_detail in CLOSED_DETAILS
    assert facts.valid is False and facts.error_code == OUTSIDE
    assert facts.canonical_cwd is None and facts.dev_ino is None and facts.dir_fd is None


def test_symlink_component_shares_not_a_directory_detail(safe_root: Path) -> None:
    link = safe_root / "link"
    link.symlink_to(_mkdir(safe_root / "target"), target_is_directory=True)
    facts = inspect_exec_cwd(_coder(safe_root, link))
    assert (facts.valid, facts.error_code) == (False, OUTSIDE)
    assert facts.reason_detail == "not_a_directory_or_symlink"


@pytest.mark.parametrize("granted", [True, False])
def test_sticky_ancestor_detail(granted: bool, safe_root: Path) -> None:
    child = _mkdir(_mkdir(safe_root / "sticky", 0o1777) / "child")
    facts = inspect_exec_cwd(_coder(child if granted else safe_root, child))
    assert (facts.valid, facts.error_code) == (False, OUTSIDE)
    assert facts.reason_detail == ("root_chain_unsafe" if granted else "cwd_chain_unsafe")


@pytest.mark.parametrize("path", ["/tmp", os.path.realpath("/tmp")])
@pytest.mark.parametrize("roots", [("/tmp",), ()])
def test_system_tmp_detail(path: str, roots: tuple[str, ...]) -> None:
    facts = inspect_exec_cwd(CwdCheckInput("direct-full", path, roots))
    assert (facts.valid, facts.error_code) == (False, OUTSIDE)
    assert facts.reason_detail == ("root_chain_unsafe" if roots else "cwd_chain_unsafe")


@pytest.mark.parametrize("code", ["sensitive_cwd", "invalid_exec_cwd", "exec_cwd_required"])
def test_other_codes_have_no_detail(code: str, safe_root: Path) -> None:
    valid = _coder(safe_root, safe_root)
    check = {
        "sensitive_cwd": replace(valid, sensitive_roots=(str(safe_root),)),
        "invalid_exec_cwd": replace(valid, requested_cwd="relative"),
        "exec_cwd_required": replace(valid, requested_cwd=None),
    }[code]
    facts = inspect_exec_cwd(check)
    assert (facts.valid, facts.error_code, facts.reason_detail) == (False, code, None)
    reject = resolve_exec_plan(_policy_input(facts)).reject
    assert reject == ExecReject(400, code, code)


@pytest.mark.parametrize("valid", [False, True])
@pytest.mark.parametrize("detail", [*CLOSED_DETAILS, None])
def test_policy_propagates_detail(valid: bool, detail: CwdReasonDetail | None) -> None:
    """valid=True покрывает вторую ветку: cwd цел, но вне разрешённых корней."""
    facts = CwdFacts(True, valid, "/repo" if valid else None, error_code=OUTSIDE, reason_detail=detail)
    decision = resolve_exec_plan(_policy_input(facts))
    assert not decision.allowed and decision.reject is not None
    assert decision.reject.http_status == 400
    assert decision.reject.code == decision.reject.reason == OUTSIDE
    # Отказ cwd_outside_roots всегда несёт закрытый токен, даже при detail=None.
    expected: CwdReasonDetail = detail or ("not_in_granted_roots" if valid else "io_denied")
    assert decision.reject.detail == expected


@pytest.mark.parametrize("headers", [None, {"Retry-After": "1"}])
@pytest.mark.parametrize("detail", ["cwd_missing", None])
def test_reject_payload_detail_key(detail: CwdReasonDetail | None, headers: dict[str, str] | None) -> None:
    handler = Mock()
    reject_exec_error(handler, 400, OUTSIDE, OUTSIDE, extra_headers=headers, reason_detail=detail)
    extra = {} if headers is None else {"extra_headers": headers}
    handler._send.assert_called_once_with(400, _payload(detail), **extra)


@pytest.mark.parametrize("detail", CLOSED_DETAILS)
def test_dispatch_sends_detail(
    detail: CwdReasonDetail, safe_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = _arrange(detail, safe_root, monkeypatch)
    grant = ExecGrant("grant", ALLOWED_EXEC_PROFILES, check.allowed_cwd_roots)
    digest = hashlib.sha256(TOKEN.encode()).hexdigest()
    snapshot = ExecConfigSnapshot(True, True, 1, "config", {digest: grant}, ())
    store = ExecProfileConfigStore()
    monkeypatch.setattr(store, "is_enabled", Mock(return_value=True))
    monkeypatch.setattr(store, "load_snapshot", Mock(return_value=snapshot))
    service = ExecProfileService(store)
    handler, host = Mock(path="/v1/chat/completions"), Mock()
    handler.server = SimpleNamespace(_exec_profiles=service)
    handler._exec_request = ExecRequest(check.profile, requested_cwd=check.requested_cwd)
    host.PassthroughAdapter = type("PassthroughAdapter", (), {})
    host._extract_auth_token.return_value = TOKEN
    adapter = SimpleNamespace(
        kind="stdio_resident", _protocol="codex-app-server-v2", preflight_check=lambda: True
    )
    route = PostRoute(PostRequestContext(handler, host), {}, "test", "test", 4)
    assert authorize_route_execution(route, adapter) is None
    handler._send.assert_called_once_with(400, _payload(detail))
    assert service.sessions.active_leases_snapshot() == ()


@pytest.mark.parametrize("case", ["missing", "sensitive", "mismatch"])
def test_open_verified_preserves_bare_code(case: str, safe_root: Path) -> None:
    check = _coder(safe_root, safe_root / "missing" if case == "missing" else safe_root)
    if case == "sensitive":
        check = replace(check, sensitive_roots=(str(safe_root),))
    with pytest.raises(ValueError) as caught:
        _ = open_verified_cwd_fd(str(safe_root), (0, 0), check)
    assert str(caught.value) == ("sensitive_cwd" if case == "sensitive" else OUTSIDE)


def test_positional_constructors_stay_compatible() -> None:
    facts = CwdFacts(True, False, "/repo", True, False, OUTSIDE, (1, 2), 3)
    assert (facts.error_code, facts.dev_ino, facts.dir_fd) == (OUTSIDE, (1, 2), 3)
    reject = ExecReject(400, OUTSIDE, OUTSIDE, (("Retry-After", "1"),))
    assert reject.headers == (("Retry-After", "1"),)
    assert facts.reason_detail is None and reject.detail is None
    assert fields(CwdFacts)[-1].name == "reason_detail"
    assert fields(ExecReject)[-1].name == "detail"
