# pyright: strict
"""Безопасный FD-ориентированный адаптер чтения общего env-файла моста."""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from core.bridge_config_domain import EffectiveBridgeConfig, merge_bridge_env
from core.bridge_env_schema import (
    MAX_COMMON_ENV_BYTES,
    BridgeEnvError,
    BridgeProfileName,
    ParsedCommonEnv,
    parse_common_env,
)

_O_CLOEXEC: Final[int] = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK: Final[int] = getattr(os, "O_NONBLOCK", 0)
_ROOT_FLAGS: Final[int] = os.O_RDONLY | os.O_DIRECTORY | _O_CLOEXEC
_DIR_FLAGS: Final[int] = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC
_LEAF_FLAGS: Final[int] = os.O_RDONLY | os.O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC
_REQUIRED_MODE: Final[int] = 0o600


class BridgeEnvIOError(BridgeEnvError):
    """Ошибка безопасности или I/O при чтении общего env-файла."""


def _classify_open_error(exc: OSError, *, path: Path, comp: str, dir_fd: int) -> BridgeEnvIOError:
    """Преобразует `OSError` из `os.open` в строго типизированный `BridgeEnvIOError`."""
    err = exc.errno
    if err == errno.ELOOP:
        return BridgeEnvIOError("SYMLINK_FORBIDDEN", f"symlink component {comp!r} in {path}")
    if err == errno.ENOENT:
        return BridgeEnvIOError("FILE_NOT_FOUND", f"path not found at {comp!r}: {path}")
    if err == errno.EISDIR:
        return BridgeEnvIOError("NOT_REGULAR_FILE", f"path is a directory: {path}")
    if err == errno.ENOTDIR:
        # На macOS `O_DIRECTORY | O_NOFOLLOW` на симлинк возвращает ENOTDIR вместо ELOOP.
        try:
            lst = os.lstat(comp, dir_fd=dir_fd)
        except OSError:
            lst = None
        if lst is not None and stat.S_ISLNK(lst.st_mode):
            return BridgeEnvIOError("SYMLINK_FORBIDDEN", f"symlink component {comp!r} in {path}")
        return BridgeEnvIOError("IO_ERROR", f"non-directory parent {comp!r} in {path}: {exc}")
    return BridgeEnvIOError("IO_ERROR", f"failed to open {comp!r} in {path}: {exc}")


def _read_bounded_fd(fd: int, *, path: Path, max_bytes: int) -> bytes:
    """Читает не более `max_bytes` байт из дескриптора, отсекая переполнение."""
    chunks: list[bytes] = []
    total = 0
    limit = max_bytes + 1
    while total < limit:
        try:
            chunk = os.read(fd, limit - total)
        except OSError as exc:
            raise BridgeEnvIOError("IO_ERROR", f"failed to read {path}: {exc}") from exc
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if total > max_bytes:
        raise BridgeEnvIOError("ENV_TOO_LARGE", f"read size exceeds {max_bytes} bytes: {path}")
    return b"".join(chunks)


def _stat_and_read_fd(
    fd: int,
    *,
    path: Path,
    expected_uid: int | None,
    max_bytes: int,
) -> tuple[bytes, int, int]:
    """Проверяет инварианты `fstat` на открытом `fd` и читает байты с повторным `fstat`."""
    try:
        st = os.fstat(fd)
    except OSError as exc:
        raise BridgeEnvIOError("IO_ERROR", f"fstat failed for {path}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise BridgeEnvIOError("NOT_REGULAR_FILE", f"not a regular file: {path}")
    target_uid = os.getuid() if expected_uid is None else expected_uid
    if st.st_uid != target_uid:
        raise BridgeEnvIOError("WRONG_OWNER", f"uid {st.st_uid} != expected {target_uid}: {path}")
    mode = stat.S_IMODE(st.st_mode)
    if mode != _REQUIRED_MODE:
        raise BridgeEnvIOError("INSECURE_PERMISSIONS", f"mode {oct(mode)} != 0o600: {path}")
    if st.st_nlink != 1:
        raise BridgeEnvIOError("HARDLINK_FORBIDDEN", f"st_nlink={st.st_nlink} != 1: {path}")
    if st.st_size > max_bytes:
        raise BridgeEnvIOError("ENV_TOO_LARGE", f"size {st.st_size} > {max_bytes}: {path}")

    data = _read_bounded_fd(fd, path=path, max_bytes=max_bytes)
    try:
        st2 = os.fstat(fd)
    except OSError as exc:
        raise BridgeEnvIOError("IO_ERROR", f"post-read fstat failed for {path}: {exc}") from exc
    if (st2.st_dev, st2.st_ino) != (st.st_dev, st.st_ino):
        raise BridgeEnvIOError("IO_ERROR", f"file identity changed during read: {path}")
    return data, st.st_dev, st.st_ino


def read_secure_common_env_bytes(
    path: Path,
    *,
    expected_uid: int | None = None,
    max_bytes: int = MAX_COMMON_ENV_BYTES,
) -> tuple[bytes, int, int]:
    """Покомпонентно открывает от `/` без симлинков и читает байты общего env-файла."""
    if not path.is_absolute():
        raise BridgeEnvIOError("RELATIVE_PATH", f"common env path must be absolute: {path}")
    if max_bytes < 0:
        raise BridgeEnvIOError("ENV_TOO_LARGE", f"max_bytes must be >= 0, got {max_bytes}")
    parts = path.parts
    if len(parts) < 2:
        raise BridgeEnvIOError("NOT_REGULAR_FILE", f"not a regular file: {path}")

    dir_fd: int | None = None
    leaf_fd: int | None = None
    try:
        try:
            dir_fd = os.open("/", _ROOT_FLAGS)
        except OSError as exc:
            raise BridgeEnvIOError("IO_ERROR", f"failed to open root '/': {exc}") from exc
        for comp in parts[1:-1]:
            try:
                next_fd = os.open(comp, _DIR_FLAGS, dir_fd=dir_fd)
            except OSError as exc:
                raise _classify_open_error(exc, path=path, comp=comp, dir_fd=dir_fd) from exc
            old_fd = dir_fd
            dir_fd = next_fd
            os.close(old_fd)
        leaf = parts[-1]
        try:
            leaf_fd = os.open(leaf, _LEAF_FLAGS, dir_fd=dir_fd)
        except OSError as exc:
            raise _classify_open_error(exc, path=path, comp=leaf, dir_fd=dir_fd) from exc
        return _stat_and_read_fd(leaf_fd, path=path, expected_uid=expected_uid, max_bytes=max_bytes)
    finally:
        try:
            if leaf_fd is not None:
                os.close(leaf_fd)
        finally:
            if dir_fd is not None:
                os.close(dir_fd)


def load_common_env(
    path: Path,
    *,
    profile: BridgeProfileName,
    expected_uid: int | None = None,
) -> ParsedCommonEnv:
    """Безопасно читает и строго разбирает общий env-файл для профиля."""
    data, _dev, _ino = read_secure_common_env_bytes(path, expected_uid=expected_uid)
    return parse_common_env(data, profile=profile)


def load_effective_bridge_config(
    *,
    profile: BridgeProfileName,
    generation_env: Mapping[str, str],
    defaults: Mapping[str, str] | None = None,
    expected_uid: int | None = None,
) -> EffectiveBridgeConfig:
    """Загружает `BRIDGE_COMMON_ENV_FILE` (если задан) и собирает `EffectiveBridgeConfig`."""
    raw_common = generation_env.get("BRIDGE_COMMON_ENV_FILE", "").strip()
    if not raw_common:
        return merge_bridge_env(
            profile=profile,
            generation_env=generation_env,
            common_env=None,
            common_env_path=None,
            defaults=defaults,
        )
    parsed = load_common_env(Path(raw_common), profile=profile, expected_uid=expected_uid)
    return merge_bridge_env(
        profile=profile,
        generation_env=generation_env,
        common_env=parsed,
        common_env_path=raw_common,
        defaults=defaults,
    )


def read_dotenv_for_parity(path: Path, *, required: bool) -> str | None:
    """Read a regular non-symlink dotenv without exposing its contents in errors."""
    invalid = BridgeEnvError(
        "DOTENV_PARITY_SOURCE_INVALID",
        f"dotenv parity path must be a regular non-symlink file: {path}",
    )
    fd: int | None = None
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise invalid
        fd = os.open(path, _LEAF_FLAGS)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise invalid
        with os.fdopen(fd, encoding="utf-8-sig", errors="replace", closefd=False) as source:
            return source.read()
    except FileNotFoundError:
        if required:
            raise BridgeEnvError(
                "DOTENV_PARITY_SOURCE_MISSING", f"dotenv parity path not found: {path}",
            ) from None
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR):
            raise invalid from None
        raise BridgeEnvError(
            "DOTENV_PARITY_READ_ERROR", f"cannot read dotenv parity path {path}: {exc.strerror or exc}",
        ) from None
    finally:
        if fd is not None:
            os.close(fd)
