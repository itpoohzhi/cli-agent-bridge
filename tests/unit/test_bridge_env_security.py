"""FD-oriented POSIX security tests for bridge common-env loading (T-ISO-I1..I4)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from adapters.bridge_env_io import (
    BridgeEnvIOError,
    load_common_env,
    load_effective_bridge_config,
    read_secure_common_env_bytes,
)
from core.bridge_env_schema import MAX_COMMON_ENV_BYTES, BridgeEnvError


def _write_env(
    tmp_path: Path,
    payload: bytes = b'BRIDGE_MAX_CONCURRENT="4"\n',
    *,
    name: str = "common.env",
    mode: int = 0o600,
) -> Path:
    path = tmp_path.resolve() / name
    _ = path.write_bytes(payload)
    _ = path.chmod(mode)
    return path


def test_secure_regular_file_is_accepted_by_all_loading_entrypoints(tmp_path: Path) -> None:
    path = _write_env(tmp_path)
    original_stat = path.stat()
    data, device, inode = read_secure_common_env_bytes(path, expected_uid=os.getuid())
    assert data == b'BRIDGE_MAX_CONCURRENT="4"\n'
    assert (device, inode) == (original_stat.st_dev, original_stat.st_ino)

    parsed = load_common_env(path, profile="hub", expected_uid=os.getuid())
    assert parsed.as_dict() == {"BRIDGE_MAX_CONCURRENT": "4"}

    config = load_effective_bridge_config(
        profile="hub",
        generation_env={
            "BRIDGE_COMMON_ENV_FILE": str(path),
            "BRIDGE_MAX_CONCURRENT": "8",
        },
        defaults={"BRIDGE_EXIT_TIMEOUT_S": "30"},
        expected_uid=os.getuid(),
    )
    assert config.managed is True
    assert config.common_env_path == str(path)
    assert config.common_env_sha256 == parsed.sha256
    assert config.env_dict()["BRIDGE_MAX_CONCURRENT"] == "8"
    assert config.env_dict()["BRIDGE_EXIT_TIMEOUT_S"] == "30"


def test_relative_path_is_rejected() -> None:
    with pytest.raises(BridgeEnvIOError) as excinfo:
        _ = read_secure_common_env_bytes(Path("common.env"))
    assert excinfo.value.code == "RELATIVE_PATH"


def test_nofollow_rejects_symlink_leaf(tmp_path: Path) -> None:
    target = _write_env(tmp_path)
    link = tmp_path.resolve() / "link.env"
    link.symlink_to(target)
    with pytest.raises(BridgeEnvIOError) as excinfo:
        _ = read_secure_common_env_bytes(link)
    assert excinfo.value.code == "SYMLINK_FORBIDDEN"


def test_nofollow_rejects_symlink_parent_directory(tmp_path: Path) -> None:
    real_dir = tmp_path.resolve() / "real"
    real_dir.mkdir()
    _ = _write_env(real_dir)
    alias = tmp_path.resolve() / "alias"
    alias.symlink_to(real_dir, target_is_directory=True)
    with pytest.raises(BridgeEnvIOError) as excinfo:
        _ = read_secure_common_env_bytes(alias / "common.env")
    assert excinfo.value.code == "SYMLINK_FORBIDDEN"


@pytest.mark.parametrize("mode", (0o644, 0o640, 0o660, 0o604))
def test_permissions_must_be_exactly_0600(tmp_path: Path, mode: int) -> None:
    path = _write_env(tmp_path, mode=mode)
    with pytest.raises(BridgeEnvIOError) as excinfo:
        _ = read_secure_common_env_bytes(path)
    assert excinfo.value.code == "INSECURE_PERMISSIONS"
    with pytest.raises(BridgeEnvIOError) as excinfo:
        _ = load_common_env(path, profile="hub")
    assert excinfo.value.code == "INSECURE_PERMISSIONS"


def test_owner_must_match_expected_uid(tmp_path: Path) -> None:
    path = _write_env(tmp_path)
    expected_uid = os.getuid() + 1
    with pytest.raises(BridgeEnvIOError) as excinfo:
        _ = read_secure_common_env_bytes(path, expected_uid=expected_uid)
    assert excinfo.value.code == "WRONG_OWNER"
    with pytest.raises(BridgeEnvIOError) as excinfo:
        _ = load_effective_bridge_config(
            profile="hub",
            generation_env={"BRIDGE_COMMON_ENV_FILE": str(path)},
            expected_uid=expected_uid,
        )
    assert excinfo.value.code == "WRONG_OWNER"


def test_hardlink_with_nlink_two_is_rejected(tmp_path: Path) -> None:
    path = _write_env(tmp_path)
    os.link(path, tmp_path.resolve() / "hardlink.env")
    assert path.stat().st_nlink == 2
    with pytest.raises(BridgeEnvIOError) as excinfo:
        _ = read_secure_common_env_bytes(path)
    assert excinfo.value.code == "HARDLINK_FORBIDDEN"


@pytest.mark.parametrize("kind", ("directory", "fifo"))
def test_non_regular_file_is_rejected(tmp_path: Path, kind: str) -> None:
    path = tmp_path.resolve() / kind
    if kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(path, 0o600)
    assert not stat.S_ISREG(path.lstat().st_mode)
    with pytest.raises(BridgeEnvIOError) as excinfo:
        _ = read_secure_common_env_bytes(path)
    assert excinfo.value.code == "NOT_REGULAR_FILE"


def test_file_larger_than_65536_bytes_is_rejected(tmp_path: Path) -> None:
    path = _write_env(tmp_path, b"x" * (MAX_COMMON_ENV_BYTES + 1))
    with pytest.raises(BridgeEnvIOError) as excinfo:
        _ = read_secure_common_env_bytes(path)
    assert excinfo.value.code == "ENV_TOO_LARGE"
    with pytest.raises(BridgeEnvIOError) as excinfo:
        _ = load_common_env(path, profile="hub")
    assert excinfo.value.code == "ENV_TOO_LARGE"


def test_race_path_swap_after_open_still_reads_original_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_env(tmp_path, b'BRIDGE_MAX_CONCURRENT="4"\n')
    replacement = _write_env(tmp_path, b'BRIDGE_MAX_CONCURRENT="99"\n', name="new.env")
    original_stat = path.stat()
    extra_link = tmp_path.resolve() / "held-link.env"
    os.link(path, extra_link)
    real_open = os.open

    def swap_after_leaf_open(
        name: str | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        fd = real_open(name, flags, mode, dir_fd=dir_fd)
        if name == path.name and dir_fd is not None:
            _ = replacement.replace(path)
        return fd

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", swap_after_leaf_open)
        data, device, inode = read_secure_common_env_bytes(path)

    assert data == b'BRIDGE_MAX_CONCURRENT="4"\n'
    assert (device, inode) == (original_stat.st_dev, original_stat.st_ino)
    assert path.read_bytes() == b'BRIDGE_MAX_CONCURRENT="99"\n'
    assert extra_link.stat().st_nlink == 1


def test_race_detects_fd_identity_change_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_env(tmp_path)
    real_fstat = os.fstat
    calls = 0

    def changing_fstat(fd: int) -> os.stat_result:
        nonlocal calls
        calls += 1
        current = real_fstat(fd)
        if calls == 1:
            return current
        return os.stat_result(
            (
                current.st_mode,
                current.st_ino + 1,
                current.st_dev + 1,
                current.st_nlink,
                current.st_uid,
                current.st_gid,
                current.st_size,
                current.st_atime,
                current.st_mtime,
                current.st_ctime,
            )
        )

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", changing_fstat)
        with pytest.raises(BridgeEnvIOError) as excinfo:
            _ = read_secure_common_env_bytes(path)
    assert calls == 2
    assert excinfo.value.code == "IO_ERROR"
    assert "identity changed" in excinfo.value.message


def test_command_substitution_payload_never_creates_sentinel(tmp_path: Path) -> None:
    sentinel = tmp_path.resolve() / "sentinel"
    payload = f'BRIDGE_NOTE="$(touch {sentinel})"\n'.encode("utf-8")
    path = _write_env(tmp_path, payload)
    assert read_secure_common_env_bytes(path)[0] == payload
    assert not sentinel.exists()

    with pytest.raises(BridgeEnvError) as excinfo:
        _ = load_common_env(path, profile="hub")
    assert excinfo.value.code == "MALFORMED_LINE"
    assert not sentinel.exists()
