"""Проверки до Phase A и pre-drain Phase C для профилей со строгой изоляцией."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
import re
import sys
import time
from typing import Protocol

try:  # прямой запуск с `PYTHONPATH=deploy` не видит пакет `deploy`
    from deploy.rollout_model import Generation, NotReady, RolloutError, ServiceProfile, validate_finite_float
except ImportError:
    from rollout_model import Generation, NotReady, RolloutError, ServiceProfile, validate_finite_float  # type: ignore[no-redef]
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # корень репозитория для `core`
from core.subbridge_drain_control import DrainStatusDTO, parse_drain_status  # noqa: E402

Runner = Callable[[Sequence[str], float], str]
_PAGES = re.compile(r"^Pages (free|inactive|speculative):\s+(\d+)\.", re.MULTILINE)


class Prober(Protocol):
    """Часть `Rollout`, нужная pre-drain: HTTP-проба и конфигурация ожидания."""

    def probe(self, port: int, path: str, timeout: float, token: str = "", data: bytes | None = None) -> tuple[object, tuple[str, str], bool]: ...


def free_memory_mb(runner: Runner, timeout: float) -> float:
    """Доступная память по `vm_stat`: free + inactive + speculative страницы."""
    output = runner(["vm_stat"], timeout)
    size = re.search(r"page size of (\d+) bytes", output)
    pages = sum(int(count) for _, count in _PAGES.findall(output))
    if size is None or pages <= 0:
        raise RolloutError("STOP: vm_stat output is not recognized")
    return pages * int(size.group(1)) / (1024 * 1024)


def _env_float(raw: str, key: str) -> float:
    try:
        number = float(raw)
    except ValueError:
        raise RolloutError(f"STOP: {key} is not a number") from None
    return validate_finite_float(number, key, allow_zero=True)


def required_memory_mb(env: dict[str, str], override: float | None) -> float:
    """Порог из plist кандидата: бюджет standby, иначе один resident-слот; явный override главнее (`0.0` отключает)."""
    if override is not None:
        return validate_finite_float(override, "min_free_memory_mb", allow_zero=True)
    keys = ("BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB", "AGY_RESIDENT_MAX_RSS_MB")
    return next((_env_float(env[key], key) for key in keys if env.get(key)), 0.0)


def check_identity(profile: ServiceProfile, item: Generation) -> None:
    """Entrypoint и корень моста в plist обязаны совпадать с `<release>/<release_subpath>/<entrypoint>`."""
    expected_root = (item.release / profile.release_subpath).resolve()
    start = expected_root / profile.entrypoint_name
    if (item.entrypoint is None or item.entrypoint != start.resolve() or not start.is_file()
            or not start.resolve().is_relative_to(expected_root)):
        raise RolloutError(f"STOP: entrypoint of {item.label} is not {profile.entrypoint_name} of its release")
    declared = dict(item.env).get(profile.root_env or "")
    if profile.root_env and (not declared or Path(declared).resolve() != expected_root):
        raise RolloutError(f"STOP: {profile.root_env} of {item.label} does not match its release")


def overlaps(first: Generation, second: Generation) -> bool:
    return any(a == b or a.is_relative_to(b) or b.is_relative_to(a) for a in first.writes for b in second.writes)


def preflight(profile: ServiceProfile, blue: Generation, green: Generation, runner: Runner, timeout: float,
              min_free_mb: float | None) -> None:
    """Остановить rollout до любых мутаций, если кандидат небезопасен для строгого профиля."""
    _ = validate_finite_float(timeout, "preflight timeout", allow_zero=False)
    if not profile.strict:
        return
    need = required_memory_mb(dict(green.env), min_free_mb)  # битый/нефинитный порог — STOP до любых мутаций
    if blue.release == green.release:
        raise RolloutError("STOP: blue and green share one release")
    if overlaps(blue, green):
        raise RolloutError("STOP: blue and green write sets overlap")
    for item in (blue, green):
        check_identity(profile, item)
    for item in (blue, green):
        top = runner(["git", "-C", str(item.release), "rev-parse", "--show-toplevel"], timeout).strip()
        if item.entrypoint is None or not item.entrypoint.is_relative_to(item.release):
            raise RolloutError(f"STOP: entrypoint of {item.label} is outside its release")
        if not top or Path(top).resolve() != item.release:
            raise RolloutError(f"STOP: release of {item.label} is not a git worktree root")
    if need and (free := free_memory_mb(runner, timeout)) < need:
        raise RolloutError(f"STOP: free memory {free:.0f} MB < required {need:.0f} MB")


def pre_drain(rollout: Prober, port: int, path: str, token: str, *, request_s: float, total_s: float, poll_s: float) -> None:
    """POST drain на старое поколение и ожидание `drain_completed`; сбой не ведёт к молчаливому bootout.

    `NotReady` (таймаут/5xx/сеть) — транзиентный: ретраится до общего дедлайна; успех — только валидный статус
    с `drain_completed is True` и `active == 0`.
    """
    request_s = validate_finite_float(request_s, "request_s", allow_zero=False)
    total_s = validate_finite_float(total_s, "pre_drain_timeout_s", allow_zero=False)
    poll_s = validate_finite_float(poll_s, "poll_interval_s", allow_zero=False)
    deadline = time.monotonic() + total_s

    def wait_or_fail(reason: str) -> None:
        if (remaining := deadline - time.monotonic()) <= 0:
            raise RolloutError(f"pre-drain timeout: {reason}")
        time.sleep(min(poll_s, remaining))

    def request(data: bytes | None) -> DrainStatusDTO:
        while True:
            try:
                body, _, _ = rollout.probe(port, path, request_s, token, data)
            except NotReady as exc:
                wait_or_fail(str(exc))
                continue
            except RolloutError as exc:
                raise RolloutError(f"pre-drain failed: {exc}") from None
            try:
                return parse_drain_status(body)
            except ValueError as exc:
                raise RolloutError(f"pre-drain failed: {exc}") from None

    if not request(b"{}").draining:
        raise RolloutError("pre-drain failed: drain was not accepted")
    while True:
        status = request(None)
        if not status.draining:
            raise RolloutError("pre-drain failed: drain is not in progress")
        if status.drain_completed and status.active == 0:
            return
        wait_or_fail(f"active={status.active}")
