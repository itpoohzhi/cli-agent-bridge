# pyright: strict
"""Транзакционные примитивы blue/green rollout: конфигурация, снимки, атомарная запись и env-снимок."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import hashlib
from http.client import HTTPResponse
import math
import os
from pathlib import Path
import plistlib
import signal
import subprocess
import sys
from tempfile import NamedTemporaryFile
from typing import NamedTuple, cast
from urllib.request import HTTPHandler, OpenerDirector, Request

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from core.bridge_env_schema import is_secret_key  # noqa: E402
from deploy.rollout_model import (  # noqa: E402
    HUB_PROFILE,
    Generation,
    RolloutError,
    ServiceProfile,
    generation,
    validate_finite_float,
)

Identity = tuple[str, str]  # SHA, boot timestamp
Runner = Callable[[Sequence[str], float], str]
Opener = Callable[[Request, float], HTTPResponse]
ReplaceFn = Callable[[Path, bytes], None]


@dataclass(frozen=True)
class Config:
    control_file: Path
    proxy_plist: Path
    blue_plist: Path
    green_plist: Path
    launch_agents: Path
    domain: str
    public_port: int
    ready_timeout_s: float
    poll_interval_s: float
    response_bytes: int
    proxy_pid: int | None = None
    chat_probe_model: str | None = None
    dry_run: bool = False
    profile: ServiceProfile = HUB_PROFILE
    pre_drain_timeout_s: float = 900.0
    min_free_memory_mb: float | None = None


class Snapshot(NamedTuple):
    path: Path
    data: bytes | None

    @classmethod
    def read(cls, path: Path) -> Snapshot:
        if path.is_symlink():
            raise RolloutError("STOP: symlink at rollout file")
        return cls(path, path.read_bytes() if path.exists() else None)


def choose_generation(port: int, blue: Generation, green: Generation) -> tuple[Generation, Generation]:
    if blue.port != green.port and port in (blue.port, green.port):
        return (blue, green) if port == blue.port else (green, blue)
    raise ValueError("STOP: control port does not identify a unique generation")


def decide_recovery(phase: str) -> bool:
    if phase == "C":
        raise RolloutError("phase C: old bootout started; recovery required")
    return phase == "B"


def check_exit_timeout(print_timeout: int, plist_timeout: int) -> None:
    if not 0 < print_timeout <= plist_timeout:
        raise RolloutError(f"candidate ExitTimeOut mismatch (launchd {print_timeout}s, plist {plist_timeout}s)")
    if print_timeout < plist_timeout:
        print(f"WARNING: effective launchd exit timeout {print_timeout}s < plist ExitTimeOut {plist_timeout}s")


def argument_index(args: list[str], flag: str) -> int:
    if args.count(flag) != 1 or any(arg.startswith(flag + "=") for arg in args):
        raise RolloutError(f"STOP: ambiguous proxy {flag}")
    return args.index(flag) + 1


def active_generation(config: Config) -> tuple[Generation, Generation]:
    proxy_plist = cast(dict[str, object], plistlib.loads(config.proxy_plist.read_bytes()))
    args = cast(list[str], proxy_plist["ProgramArguments"])
    port = int(config.control_file.read_text(encoding="ascii"))
    backend = int(args[argument_index(args, "--backend-port")])
    if (
        Path(args[argument_index(args, "--control-file")]).resolve() != config.control_file.resolve()
        or int(args[argument_index(args, "--listen-port")]) != config.public_port
    ):
        raise RolloutError("STOP: proxy control file or listener mismatch")
    if port != backend:
        if not config.dry_run:
            raise RolloutError("STOP: port.txt / --backend-port mismatch")
        print("STOP: port.txt / --backend-port mismatch")
    blue = generation(config.blue_plist, config.profile)
    green = generation(config.green_plist, config.profile)
    ports = (blue.port, green.port, config.public_port)
    if (
        len(set(ports)) != 3
        or not all(0 < item <= 65535 for item in ports)
        or blue.label == green.label
        or blue.state == green.state
    ):
        raise RolloutError("STOP: invalid or overlapping generation configuration")
    return choose_generation(port, blue, green)


def replace(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            os.fchmod(handle.fileno(), path.stat().st_mode & 0o777 if path.exists() else 0o600)
            _ = handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


_DEFAULT_REPLACE: ReplaceFn = replace


def resolve_replace(local_replace: ReplaceFn | None = None) -> ReplaceFn:
    """Вернуть активный `replace`, учитывая monkeypatch на driver/transaction/blue_green_rollout."""
    if local_replace is not None and local_replace is not _DEFAULT_REPLACE:
        return local_replace
    if replace is not _DEFAULT_REPLACE:
        return replace
    for module_name in ("deploy.blue_green_rollout", "blue_green_rollout"):
        facade = sys.modules.get(module_name)
        if facade is None:
            continue
        hook: object = getattr(facade, "replace", None)
        if callable(hook) and hook is not _DEFAULT_REPLACE:
            is_legacy_def = (
                getattr(hook, "__module__", None) in ("deploy.blue_green_rollout", "blue_green_rollout")
                and getattr(hook, "__qualname__", None) == "replace"
            )
            if not is_legacy_def:
                return cast(ReplaceFn, hook)
    return _DEFAULT_REPLACE


def publish(port_txt: Path, port: int, pid: int) -> None:
    resolve_replace()(port_txt, f"{port}\n".encode("ascii"))
    os.kill(pid, signal.SIGHUP)


def run_command(argv: Sequence[str], timeout: float) -> str:
    try:
        return subprocess.check_output(argv, timeout=timeout, stderr=subprocess.DEVNULL, text=True)
    except (OSError, subprocess.SubprocessError):
        raise RolloutError(f"{argv[0]} {argv[1]} failed") from None


def open_local(request: Request, timeout: float) -> HTTPResponse:
    director = OpenerDirector()  # Без редиректов и прокси из окружения.
    director.add_handler(HTTPHandler())
    return cast(HTTPResponse, director.open(request, timeout=timeout))


def validate_numbers(config: Config) -> None:
    """Конечные положительные таймауты и неотрицательный порог памяти — до любых мутаций."""
    for name, value in (
        ("ready_timeout_s", config.ready_timeout_s),
        ("poll_interval_s", config.poll_interval_s),
        ("pre_drain_timeout_s", config.pre_drain_timeout_s),
    ):
        _ = validate_finite_float(value, name, allow_zero=False)
    if config.min_free_memory_mb is not None:
        _ = validate_finite_float(config.min_free_memory_mb, "min_free_memory_mb", allow_zero=True)
    if not (math.isfinite(config.response_bytes) and config.response_bytes > 0):
        raise RolloutError("response size must be positive and finite")


def _generation_env_snapshot(item: Generation) -> dict[str, object]:
    if item.effective is not None:
        return {
            "label": item.label,
            "port": item.port,
            "managed": item.effective.managed,
            "common_env_path": item.effective.common_env_path,
            "common_env_sha256": item.effective.common_env_sha256,
            "non_secret_snapshot_sha256": item.effective.non_secret_snapshot_sha256,
        }
    items = tuple(sorted((key, val) for key, val in item.env if not is_secret_key(key)))
    digest = hashlib.sha256("\n".join(f"{key}={val}" for key, val in items).encode("utf-8")).hexdigest()
    return {
        "label": item.label,
        "port": item.port,
        "managed": False,
        "common_env_path": None,
        "common_env_sha256": None,
        "non_secret_snapshot_sha256": digest,
    }


def capture_effective_env_snapshot(active: Generation, candidate: Generation) -> dict[str, object]:
    """Несекретный снимок SHA-256 эффективного окружения active/candidate (OPEN-20)."""
    active_info = _generation_env_snapshot(active)
    candidate_info = _generation_env_snapshot(candidate)
    active_common = active_info["common_env_sha256"]
    candidate_common = candidate_info["common_env_sha256"]
    common_match = active_common == candidate_common
    return {
        "active": active_info,
        "candidate": candidate_info,
        "common_env_sha256": candidate_common if common_match else None,
        "common_env_sha256_match": common_match,
        "active_non_secret_snapshot_sha256": active_info["non_secret_snapshot_sha256"],
        "candidate_non_secret_snapshot_sha256": candidate_info["non_secret_snapshot_sha256"],
    }
