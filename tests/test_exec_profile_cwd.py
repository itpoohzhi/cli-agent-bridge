"""Проверки реальной ФС с изоляцией системных предков pytest-каталога."""

from __future__ import annotations

import os
import stat
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from core.exec_profile_config import DEFAULT_SENSITIVE_ROOTS
from core.exec_profile_cwd import (
    CwdCheckInput,
    close_fd_safely,
    inspect_exec_cwd,
    open_dir_nofollow,
    open_verified_cwd_fd,
    verify_ancestor_chain_safe,
)

@pytest.fixture
def safe_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    original_stat, original_fstat = os.stat, os.fstat
    ancestors = frozenset(str(p) for p in tmp_path.parents)
    def safe_stat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        info = original_stat(path, *args, **kwargs)  # type: ignore[arg-type]
        if str(path) in ancestors:
            fields = list(info)
            fields[0], fields[4] = stat.S_IFDIR | 0o755, os.geteuid()
            return os.stat_result(fields)
        return info

    identities = {(original_stat(p).st_dev, original_stat(p).st_ino) for p in ancestors}

    def safe_fstat(fd: int) -> os.stat_result:
        info = original_fstat(fd)
        if (info.st_dev, info.st_ino) in identities:
            fields = list(info)
            fields[0], fields[4] = stat.S_IFDIR | 0o755, os.geteuid()
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(os, "fstat", safe_fstat)
    monkeypatch.setattr(os, "stat", safe_stat)
    tmp_path.chmod(0o700)
    return tmp_path

def request(root: Path, path: Path | str | None, profile: str = "coder") -> CwdCheckInput:
    return CwdCheckInput(profile, None if path is None else str(path), (str(root),))

@pytest.mark.parametrize("value", ["", "relative", "/repo/../elsewhere", "/repo/\x00bad"])
def test_invalid_cwd(value: str, safe_root: Path) -> None:
    facts = inspect_exec_cwd(request(safe_root, value))
    assert facts.provided and not facts.valid
    assert facts.error_code == "invalid_exec_cwd"

def test_coder_requires_cwd(safe_root: Path) -> None:
    facts = inspect_exec_cwd(request(safe_root, None))
    assert not facts.provided and not facts.valid
    assert facts.error_code == "exec_cwd_required"

def test_ro_uses_neutral_default(safe_root: Path) -> None:
    neutral = safe_root / "neutral"
    neutral.mkdir(mode=0o700)
    check = CwdCheckInput("ro", None, default_cwd=str(neutral))
    facts = inspect_exec_cwd(check)
    assert not facts.provided and facts.valid and facts.inside_allowed_roots
    assert facts.canonical_cwd == str(neutral)

@pytest.mark.parametrize("profile", ["coder", "ro", "direct-full"])
def test_symlink_below_root_rejected(profile: str, safe_root: Path) -> None:
    target = safe_root / "target"
    target.mkdir()
    link = safe_root / "link"
    link.symlink_to(target, target_is_directory=True)
    facts = inspect_exec_cwd(request(safe_root, link, profile))
    assert not facts.valid and facts.error_code == "cwd_outside_roots"

def test_symlink_escape_and_prefix_bypass(safe_root: Path) -> None:
    repo = safe_root / "repo"
    other = safe_root / "repo-other"
    repo.mkdir()
    other.mkdir()
    (repo / "escape").symlink_to(other, target_is_directory=True)
    for path in (repo / "escape", other):
        facts = inspect_exec_cwd(request(repo, path))
        assert not facts.valid and facts.error_code == "cwd_outside_roots"

@pytest.mark.parametrize("profile", ["coder", "ro", "direct-full"])
@pytest.mark.parametrize("location", ["secret", "secret/nested", "."])
@pytest.mark.parametrize("inode_only", [True, False])
def test_sensitive_overlap(
    profile: str, location: str, safe_root: Path,
    monkeypatch: pytest.MonkeyPatch, inode_only: bool,
) -> None:
    secret = safe_root / "secret"
    (secret / "nested").mkdir(parents=True)
    if inode_only:
        def unrelated(_path: str, _root: str) -> bool:
            return False

        monkeypatch.setattr("core.exec_profile_cwd._within", unrelated)
    check = replace(
        request(safe_root, safe_root / location, "direct-full" if inode_only else profile),
        sensitive_roots=(str(secret),),
        allowed_cwd_roots=() if inode_only else (str(safe_root),),
    )
    facts = inspect_exec_cwd(check)
    assert not facts.valid and facts.is_sensitive
    assert facts.error_code == "sensitive_cwd"

@pytest.mark.parametrize("mode", [0o777, 0o775, 0o1777])
def test_writable_ancestor_rejected(mode: int, safe_root: Path) -> None:
    ancestor = safe_root / "unsafe"
    child = ancestor / "project"
    child.mkdir(parents=True)
    ancestor.chmod(mode)
    assert not verify_ancestor_chain_safe(str(child))
    facts = inspect_exec_cwd(request(child, child))
    assert not facts.valid and facts.error_code == "cwd_outside_roots"

def test_untrusted_owner_rejected(safe_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original_stat = os.stat

    def foreign_stat(path: str, *, follow_symlinks: bool = True) -> os.stat_result:
        info = original_stat(path, follow_symlinks=follow_symlinks)
        if path == str(safe_root):
            fields = list(info)
            fields[4] = max(os.geteuid(), 0) + 1
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(os, "stat", foreign_stat)
    assert not verify_ancestor_chain_safe(str(safe_root))

def test_direct_full_without_roots_and_default(safe_root: Path) -> None:
    explicit = inspect_exec_cwd(CwdCheckInput("direct-full", str(safe_root)))
    default = inspect_exec_cwd(CwdCheckInput("direct-full", None, default_cwd=str(safe_root)))
    missing = inspect_exec_cwd(CwdCheckInput("direct-full", None))
    assert explicit.valid and default.valid and not default.provided
    assert not missing.valid and missing.error_code == "invalid_exec_cwd"

def test_directory_type_and_existence(safe_root: Path) -> None:
    regular = safe_root / "file"
    _ = regular.write_text("data")
    for path in (regular, safe_root / "missing"):
        assert not inspect_exec_cwd(request(safe_root, path)).valid

def test_fd_retained_and_revalidated(safe_root: Path) -> None:
    check = request(safe_root, safe_root)
    facts = inspect_exec_cwd(check, keep_dir_fd=True)
    assert facts.valid and facts.dir_fd is not None and facts.dev_ino is not None
    try:
        info = os.fstat(facts.dir_fd)
        assert facts.dev_ino == (info.st_dev, info.st_ino)
        fd = open_verified_cwd_fd(str(safe_root), facts.dev_ino, check)
        close_fd_safely(fd)
        with pytest.raises(OSError):
            _ = os.fstat(fd)
    finally:
        close_fd_safely(facts.dir_fd)
    assert inspect_exec_cwd(check).dir_fd is None
    close_fd_safely(None)

def test_revalidation_rejects_replaced_directory(safe_root: Path) -> None:
    child = safe_root / "project"
    child.mkdir()
    check = request(safe_root, child)
    facts = inspect_exec_cwd(check)
    assert facts.dev_ino is not None
    _ = child.rename(safe_root / "old")
    child.mkdir()
    with pytest.raises(ValueError, match="cwd_outside_roots"):
        _ = open_verified_cwd_fd(str(child), facts.dev_ino, check)

@pytest.mark.parametrize("sensitive", [True, False])
def test_canonical_root(sensitive: bool, safe_root: Path) -> None:
    target = safe_root / "target"
    target.mkdir()
    alias = safe_root / "alias"
    alias.symlink_to(target, target_is_directory=True)
    check = (
        replace(request(safe_root, target), sensitive_roots=(str(alias),))
        if sensitive
        else request(alias, alias)
    )
    facts = inspect_exec_cwd(check)
    assert facts.valid != sensitive
    assert facts.error_code == ("sensitive_cwd" if sensitive else None)
    if not sensitive:
        assert facts.canonical_cwd == str(target)

def test_system_prefix_sticky_ancestor_rejected() -> None:
    facts = inspect_exec_cwd(CwdCheckInput("direct-full", "/tmp"))
    assert not facts.valid and facts.error_code == "cwd_outside_roots"

def test_fd_binds_actual_working_directory(safe_root: Path) -> None:
    check = request(safe_root, safe_root)
    facts = inspect_exec_cwd(check)
    assert facts.dev_ino is not None
    fd = open_verified_cwd_fd(str(safe_root), facts.dev_ino, check)
    previous_fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fchdir(fd)
        assert os.getcwd() == str(safe_root)
    finally:
        os.fchdir(previous_fd)
        close_fd_safely(previous_fd)
        close_fd_safely(fd)

def test_revalidation_rejects_retargeted_root(safe_root: Path) -> None:
    first = safe_root / "first"
    second = safe_root / "second"
    first.mkdir()
    second.mkdir()
    alias = safe_root / "alias"
    alias.symlink_to(first, target_is_directory=True)
    check = request(alias, alias)
    facts = inspect_exec_cwd(check)
    assert facts.dev_ino is not None and facts.canonical_cwd is not None
    alias.unlink()
    alias.symlink_to(second, target_is_directory=True)
    with pytest.raises(ValueError, match="cwd_outside_roots"):
        _ = open_verified_cwd_fd(facts.canonical_cwd, facts.dev_ino, check)

@pytest.mark.parametrize("parts", [("missing",), ("child", "missing")])
def test_open_failure_closes_intermediate_fd(
    safe_root: Path, monkeypatch: pytest.MonkeyPatch, parts: tuple[str, ...]
) -> None:
    child = safe_root / "child"
    child.mkdir()
    original_open = os.open
    opened: list[int] = []

    def track_open(path: str, flags: int, *, dir_fd: int | None = None) -> int:
        fd = original_open(path, flags, dir_fd=dir_fd)
        opened.append(fd)
        return fd

    monkeypatch.setattr(os, "open", track_open)
    with pytest.raises(OSError):
        _ = open_dir_nofollow(str(safe_root), parts)
    assert len(opened) == len(parts)
    for fd in opened:
        with pytest.raises(OSError):
            _ = os.fstat(fd)

@pytest.mark.parametrize("existing", [True, False])
def test_sensitive_case_alias(
    existing: bool, safe_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret, alias = safe_root / ".ssh", safe_root / ".SSH"
    if existing:
        secret.mkdir()
    alias.mkdir(exist_ok=True)
    monkeypatch.setattr(sys, "platform", "darwin")
    facts = inspect_exec_cwd(replace(request(safe_root, alias), sensitive_roots=(str(secret),)))
    assert not facts.valid and facts.error_code == "sensitive_cwd"

@pytest.mark.parametrize("location", ["repo", "other"])
@pytest.mark.parametrize("explicit", [True, False])
def test_direct_full_enforces_roots(location: str, explicit: bool, safe_root: Path) -> None:
    repo, other = safe_root / "repo", safe_root / "other"
    repo.mkdir()
    other.mkdir()
    path = str(safe_root / location)
    check = CwdCheckInput(
        "direct-full",
        path if explicit else None,
        (str(repo),),
        default_cwd=None if explicit else path,
    )
    facts = inspect_exec_cwd(check)
    assert facts.valid == facts.inside_allowed_roots == (location == "repo")
    assert facts.error_code == (None if location == "repo" else "cwd_outside_roots")

@pytest.mark.parametrize("obstacle", ["missing", "symlink", "unsafe"])
def test_ro_creates_safe_neutral(
    obstacle: str, safe_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    private_mode = stat.S_IRWXU
    monkeypatch.setenv("HOME", str(safe_root))
    cache = safe_root / ".cache"
    if obstacle == "symlink":
        cache.symlink_to(safe_root, target_is_directory=True)
    elif obstacle == "unsafe":
        cache.mkdir(mode=0o777)
        cache.chmod(0o777)
    roots = tuple(os.path.expanduser(root) for root in DEFAULT_SENSITIVE_ROOTS)
    facts = inspect_exec_cwd(CwdCheckInput("ro", None, sensitive_roots=roots))
    assert facts.valid == (obstacle == "missing")
    if facts.valid:
        neutral = cache / "cli-agent-bridge" / "neutral"
        assert facts.error_code is None and facts.canonical_cwd == str(neutral)
        assert stat.S_IMODE(neutral.stat().st_mode) == private_mode
    else:
        assert facts.error_code == "cwd_outside_roots"
        assert not (safe_root / "cli-agent-bridge").exists()
