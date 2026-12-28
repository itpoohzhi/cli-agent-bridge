"""Изолированные однократные stdio-пробы без неявного запуска процессов."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false

from collections.abc import Callable, Mapping
from typing import Any, override
from uuid import uuid4

from core.quota_classifier import QuotaRules, classify_429
from core.sq_outcome_classify import classify_stdio_outcome, terminal_reason_tag
from core.sq_probe_contract import (
    ProbeBackendAdapter,
    ProbeTarget,
    ProbeUnavailable,
    resolve_probe_effort,
)
from core.sq_types import Outcome, ProbeResult

ProbeRunner = Callable[[ProbeTarget, dict[str, object], float], tuple[int, str]]


def build_stdio_probe_request(
    target: ProbeTarget, model: Mapping[str, Any] | None = None
) -> dict[str, object]:
    """Строит временный ход без инструментов с явным коротким таймаутом."""
    return {
        "prompt": "Reply OK",
        "effort": resolve_probe_effort(model),
        "emulate_tools": False,
        "tools": None,
        "ephemeral": True,
        "chat_key": f"sq-probe-{uuid4().hex[:12]}",
        "trusted_owner_hash": "internal-quarantine-probe",
        "timeout_s": target.deadline_s,
        "idle_timeout_s": target.deadline_s,
        "safety_cap_s": target.deadline_s,
        "suppress_builtin_tools": True,
        "max_tokens": target.max_tokens,
        "max_output_bytes": target.response_max_bytes,
        "cancel_event": target.cancel_event,
    }


def _unconfigured_runner(
    target: ProbeTarget, options: dict[str, object], timeout_s: float
) -> tuple[int, str]:
    """Отказывает без запуска процесса, пока исполнитель явно не подключён."""
    del target, options, timeout_s
    raise ProbeUnavailable("probe_runner_not_configured")


def _stdio_outcome(code: int, output: str = "") -> Outcome:
    """Различает успешный выход, терминальные и транспортные исходы."""
    return classify_stdio_outcome(code, output)


class StdioProbeAdapter(ProbeBackendAdapter):
    """Передаёт одну изолированную пробу явно подключённому исполнителю."""

    def __init__(self, runner: ProbeRunner | None = None) -> None:
        """Использует безопасный отказ при отсутствии исполнителя."""
        self._runner: ProbeRunner = _unconfigured_runner if runner is None else runner

    @override
    def ready(self, target: ProbeTarget) -> bool:
        """Readiness precedes a physical lease."""
        return self._runner is not _unconfigured_runner and super().ready(target)

    @override
    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        """Выполняет одну попытку, не раскрывая вывод процесса и тексты ошибок."""
        code: int | None = None
        retry_after_s: float | None = None
        detail = ""
        try:
            target.check_cancelled()
            code, output = self._runner(
                target, build_stdio_probe_request(target), target.deadline_s
            )
            outcome = _stdio_outcome(code, output)
            if outcome is Outcome.FAIL_TERMINAL:
                detail = terminal_reason_tag(code, output)
            elif outcome is Outcome.FAIL_429:
                cls = classify_429(
                    {}, output.encode("utf-8", "replace"), QuotaRules.from_config(), now_s=now_s
                )
                retry_after_s = cls.reset_s if cls.is_quota else cls.retry_after_s
        except TimeoutError:
            outcome = Outcome.FAIL_TIMEOUT
            detail = "probe_timeout"
        except OSError:
            outcome = Outcome.FAIL_TRANSPORT
            detail = "probe_transport_error"
        target.check_cancelled()
        return ProbeResult(
            pair=target.pair,
            epoch=target.epoch,
            outcome=outcome,
            at_s=now_s,
            status_code=code,
            retry_after_s=retry_after_s,
            detail=detail,
        )
