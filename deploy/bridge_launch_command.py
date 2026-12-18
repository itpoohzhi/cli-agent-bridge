# pyright: strict
"""Детерминированный построитель команды запуска и CWD моста (Phase 1 thin blue/green)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from adapters.bridge_env_io import load_effective_bridge_config
from core.bridge_config_domain import EffectiveBridgeConfig
from core.bridge_env_schema import BridgeEnvError, BridgeProfileName, is_secret_key

_HUB_ENTRYPOINT: Final[str] = "server.py"
_AGY_ENTRYPOINT: Final[str] = "server.py"


def _entrypoint_filename(profile: str) -> str:
    """Возвращает имя файла точки входа сервера для профиля моста."""
    if profile == "hub":
        return _HUB_ENTRYPOINT
    if profile == "agy":
        return _AGY_ENTRYPOINT
    raise BridgeEnvError("INVALID_PROFILE", f"unsupported bridge profile: {profile!r}")


def _resolve_receipt_path(effective: EffectiveBridgeConfig) -> Path | None:
    """Извлекает опциональный `BRIDGE_RUNTIME_RECEIPT_PATH` из эффективного окружения."""
    raw = effective.env_dict().get("BRIDGE_RUNTIME_RECEIPT_PATH", "").strip()
    if not raw:
        return None
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        raise BridgeEnvError("INVALID_RECEIPT_PATH", "receipt path contains control character")
    return Path(raw)


def _build_argv(
    *,
    profile: BridgeProfileName,
    repo_root: Path,
    python_bin: str,
    extra_args: Sequence[str],
    server_cmd: Sequence[str] | None,
) -> tuple[str, ...]:
    """Собирает argv запуска: либо явный `server_cmd`, либо `<python> <root>/server.py`."""
    if server_cmd is not None:
        cmd = tuple(server_cmd)
        if not cmd or not cmd[0].strip():
            raise BridgeEnvError("INVALID_SERVER_CMD", "server override command must be non-empty")
        return (*cmd, *extra_args)
    clean_python = python_bin.strip()
    if not clean_python:
        raise BridgeEnvError("INVALID_PYTHON_BIN", "python_bin must be non-empty")
    entrypoint = repo_root / _entrypoint_filename(profile)
    return (clean_python, str(entrypoint), *extra_args)


@dataclass(frozen=True)
class LaunchSpec:
    """Иммутабельная спецификация запуска процесса моста."""

    profile: BridgeProfileName
    argv: tuple[str, ...]
    cwd: Path
    effective: EffectiveBridgeConfig
    receipt_path: Path | None

    def to_dry_run_payload(self) -> dict[str, object]:
        """Несекретная JSON-сводка запуска (argv, cwd, метаданные, несекретный env)."""
        non_secret_env = {
            key: value
            for key, value in self.effective.non_secret_snapshot().items()
            if not is_secret_key(key)
        }
        return {
            "profile": self.profile,
            "argv": list(self.argv),
            "cwd": str(self.cwd),
            "managed": self.effective.managed,
            "common_env_path": self.effective.common_env_path,
            "common_env_sha256": self.effective.common_env_sha256,
            "non_secret_snapshot_sha256": self.effective.non_secret_snapshot_sha256,
            "operation_ledger_path": self.effective.operation_ledger_path,
            "durable_retry_ledger": self.effective.durable_retry_ledger,
            "receipt_path": str(self.receipt_path) if self.receipt_path is not None else None,
            "non_secret_env": non_secret_env,
        }


def build_launch_spec(
    *,
    profile: BridgeProfileName,
    repo_root: Path,
    python_bin: str,
    base_env: Mapping[str, str],
    extra_args: Sequence[str] = (),
    server_cmd: Sequence[str] | None = None,
) -> LaunchSpec:
    """Строит `LaunchSpec`: безопасно читает common env (если задан) и формирует argv/cwd."""
    _ = _entrypoint_filename(profile)
    effective = load_effective_bridge_config(
        profile=profile,
        generation_env=base_env,
    )
    argv = _build_argv(
        profile=profile,
        repo_root=repo_root,
        python_bin=python_bin,
        extra_args=extra_args,
        server_cmd=server_cmd,
    )
    receipt_path = _resolve_receipt_path(effective)
    return LaunchSpec(
        profile=profile,
        argv=argv,
        cwd=repo_root,
        effective=effective,
        receipt_path=receipt_path,
    )
