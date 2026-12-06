"""Чистая zero-I/O политика SSE для claude-p моста: конфиг из env, фазы стрима, хвост stderr.

Модуль не выполняет ввод-вывод: только разборы значений, решения и форматирование.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from core.admission_idle_policy import sanitize_stderr_tail
from core.log_redaction import redact_log_text

_OVERLOAD_ACTIONS = ("fail_503", "commit_sse")
_TRUE_WORDS = ("1", "true", "yes", "on")
_FALSE_WORDS = ("0", "false", "no", "off")


def _env_float(env: Mapping[str, str], name: str, default: float) -> float:
    """Положительное float из env; некорректные значения откатываются к дефолту."""
    try:
        value = float(env.get(name, ""))
    except ValueError:
        return default
    return value if value > 0.0 else default


def _env_int(env: Mapping[str, str], name: str, default: int) -> int:
    """Положительное int из env; некорректные значения откатываются к дефолту."""
    try:
        value = int(env.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def _env_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    """Булево из env (1/0, true/false, yes/no, on/off); иначе дефолт."""
    raw = env.get(name, "").strip().lower()
    if raw in _TRUE_WORDS:
        return True
    if raw in _FALSE_WORDS:
        return False
    return default


@dataclass(frozen=True)
class ClaudeSsePolicyConfig:
    """Параметры SSE-политики: ожидание до заголовков, поведение при перегрузке, лог stderr."""

    pre_header_wait_s: float
    queue_overload_action: str
    log_stderr_on_fail: bool
    stderr_tail_bytes: int
    pre_header_keepalive_enabled: bool = False

    @classmethod
    def from_env(
        cls, env: Mapping[str, str] | None, *, keepalive_s: float = 15.0
    ) -> ClaudeSsePolicyConfig:
        """Строит конфиг из env с безопасными дефолтами, привязанными к keepalive."""
        src: Mapping[str, str] = env if env is not None else {}
        default_wait = min(12.0, max(1.0, 0.8 * keepalive_s))
        action = src.get("BRIDGE_CLAUDE_P_QUEUE_OVERLOAD_ACTION", "").strip().lower()
        return cls(
            pre_header_wait_s=_env_float(
                src, "BRIDGE_CLAUDE_P_PRE_HEADER_WAIT_S", default_wait
            ),
            queue_overload_action=action if action in _OVERLOAD_ACTIONS else "fail_503",
            log_stderr_on_fail=_env_bool(
                src, "BRIDGE_CLAUDE_P_LOG_STDERR_ON_FAIL_ENABLED", True
            ),
            stderr_tail_bytes=_env_int(src, "BRIDGE_CLAUDE_P_STDERR_TAIL_BYTES", 512),
            pre_header_keepalive_enabled=_env_bool(
                src, "BRIDGE_CLAUDE_P_PRE_HEADER_KEEPALIVE_ENABLED", False
            ),
        )


class SseStreamState:
    """Фазы SSE-стрима: queue_wait -> ttft_pre_header -> post_dispatch_live -> post_header."""

    def __init__(self) -> None:
        """Начальное состояние: заголовки не отправлены, фаза ожидания очереди."""
        self._headers_sent: bool = False
        self._phase: str = "queue_wait"

    @property
    def headers_sent(self) -> bool:
        """Отправлен ли уже HTTP/1.1 200 OK с заголовками."""
        return self._headers_sent

    @property
    def phase(self) -> str:
        """Текущая фаза стрима."""
        return self._phase

    def enter_ttft(self) -> None:
        """Переход к ожиданию первого токена (до отправки заголовков)."""
        if self._phase == "queue_wait":
            self._phase = "ttft_pre_header"

    def enter_post_dispatch_live(self) -> None:
        """Переход в post_dispatch_live после диспатча, не меняя _headers_sent."""
        if self._phase in ("queue_wait", "ttft_pre_header"):
            self._phase = "post_dispatch_live"

    def mark_headers_sent(self) -> None:
        """Фиксирует отправку заголовков: дальше допустимы только SSE-байты."""
        self._headers_sent = True
        self._phase = "post_header"

    def should_emit_keepalive(
        self,
        *,
        cfg: ClaudeSsePolicyConfig | None = None,
        child_alive: bool = True,
    ) -> bool:
        """Keepalive после заголовков всегда True; до заголовков — только в post_dispatch_live."""
        if self._headers_sent:
            return True
        if (
            self._phase == "post_dispatch_live"
            and cfg is not None
            and cfg.pre_header_keepalive_enabled
            and child_alive
        ):
            return True
        return False

    def queue_wait_decision(self, waited_s: float, cfg: ClaudeSsePolicyConfig) -> str:
        """Решение по перегрузке очереди: ждать либо действие из конфига."""
        if self._headers_sent or waited_s < cfg.pre_header_wait_s:
            return "wait"
        return cfg.queue_overload_action

    def on_done_decision(self, has_error: bool) -> str:
        """Финальное решение: HTTP-ошибка до заголовков, иначе SSE-ошибка или SSE-успех."""
        if has_error and not self._headers_sent:
            return "http_error"
        if has_error:
            return "sse_error"
        return "sse_ok"


def format_sanitized_stderr_tail(
    err_text: str, rc: int, *, cfg: ClaudeSsePolicyConfig
) -> str:
    """Однострочный отредактированный хвост stderr для лога неуспешного запуска."""
    if not (cfg.log_stderr_on_fail and rc != 0 and err_text):
        return ""
    tail = sanitize_stderr_tail(err_text, max_chars=cfg.stderr_tail_bytes)
    tail = redact_log_text(tail).replace("\r", " ").replace("\n", " ")
    return tail.encode("utf-8")[: cfg.stderr_tail_bytes].decode("utf-8", errors="ignore")
