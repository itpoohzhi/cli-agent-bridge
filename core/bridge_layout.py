# pyright: strict
"""Чистая доменная раскладка путей blue/green профилей моста (Phase 1 thin blue/green).

Без I/O, без `os.environ`, без обращений к ФС и без импортов `adapters`/`deploy`.
Только stdlib (`PurePosixPath`, `posixpath.normpath`) и `core.bridge_env_schema`.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final

from core.bridge_env_schema import BridgeProfileName

_VALID_PROFILES: Final[frozenset[str]] = frozenset({"hub", "agy"})
_COMMON_ENV_FILENAME: Final[str] = "common.env"
_LEDGER_FILENAME: Final[str] = "operation_ledger.sqlite3"


@dataclass(frozen=True)
class ProfileLayout:
    """Детерминированная раскладка shared- и поколенческих путей профиля моста."""

    profile: BridgeProfileName
    shared_root: str
    common_env_path: str
    operation_ledger_path: str
    blue_workspace: str
    green_workspace: str
    blue_state_dir: str
    green_state_dir: str


def normalize_posix_path(raw: str) -> str:
    """Нормализовать POSIX-путь без обращения к ФС (свёртка `.`, `..`, лишних `/`)."""
    stripped = raw.strip()
    if not stripped:
        raise ValueError("path must be non-empty")
    if "\x00" in stripped:
        raise ValueError("path must not contain NUL byte")
    normalized = posixpath.normpath(stripped)
    if normalized.startswith("//"):
        normalized = "/" + normalized.lstrip("/")
    return normalized


def paths_overlap(path_a: str, path_b: str) -> bool:
    """Чистая проверка перекрытия двух POSIX-путей (равенство или родитель/потомок)."""
    if not path_a.strip() or not path_b.strip():
        return False
    norm_a = PurePosixPath(normalize_posix_path(path_a))
    norm_b = PurePosixPath(normalize_posix_path(path_b))
    return (
        norm_a == norm_b
        or norm_a.is_relative_to(norm_b)
        or norm_b.is_relative_to(norm_a)
    )


def _join_posix(base: str, *parts: str) -> str:
    """Детерминированная склейка нормализованного POSIX-пути."""
    return normalize_posix_path(str(PurePosixPath(base, *parts)))


def default_profile_layout(
    profile: BridgeProfileName,
    *,
    shared_root: str,
    blue_root: str,
    green_root: str,
) -> ProfileLayout:
    """Построить детерминированную раскладку путей для профиля (`hub` или `agy`).

    Проверяет изоляцию пространства имён профиля (`hub` и `agy` не могут делить
    путь к ledger), непересечение `blue_root`/`green_root` и вынос shared-путей
    за пределы поколенческих каталогов workspace/state.
    """
    if profile not in _VALID_PROFILES:
        raise ValueError(f"unsupported bridge profile: {profile!r}")

    norm_shared = normalize_posix_path(shared_root)
    norm_blue = normalize_posix_path(blue_root)
    norm_green = normalize_posix_path(green_root)

    if paths_overlap(norm_blue, norm_green):
        raise ValueError(
            f"blue_root {norm_blue!r} overlaps green_root {norm_green!r}"
        )

    common_env_path = _join_posix(norm_shared, profile, _COMMON_ENV_FILENAME)
    operation_ledger_path = _join_posix(norm_shared, profile, _LEDGER_FILENAME)
    blue_workspace = _join_posix(norm_blue, "workspace")
    green_workspace = _join_posix(norm_green, "workspace")
    blue_state_dir = _join_posix(norm_blue, "state")
    green_state_dir = _join_posix(norm_green, "state")

    sibling_profile: BridgeProfileName = "agy" if profile == "hub" else "hub"
    sibling_ledger_path = _join_posix(norm_shared, sibling_profile, _LEDGER_FILENAME)
    if paths_overlap(operation_ledger_path, sibling_ledger_path):
        raise ValueError(
            f"profile {profile!r} ledger {operation_ledger_path!r} collides with {sibling_profile!r} ledger {sibling_ledger_path!r}"
        )

    gen_dirs = (blue_workspace, green_workspace, blue_state_dir, green_state_dir)
    for gen_dir in gen_dirs:
        if paths_overlap(operation_ledger_path, gen_dir):
            raise ValueError(
                f"operation_ledger_path {operation_ledger_path!r} overlaps generation dir {gen_dir!r}"
            )
        if paths_overlap(common_env_path, gen_dir):
            raise ValueError(
                f"common_env_path {common_env_path!r} overlaps generation dir {gen_dir!r}"
            )

    return ProfileLayout(
        profile=profile,
        shared_root=norm_shared,
        common_env_path=common_env_path,
        operation_ledger_path=operation_ledger_path,
        blue_workspace=blue_workspace,
        green_workspace=green_workspace,
        blue_state_dir=blue_state_dir,
        green_state_dir=green_state_dir,
    )
