"""Изолированный stdio/HTTP-независимый рантайм адаптера `opencode-zen` (Фаза 4).

Владеет только процессами/ресурсами собственного namespace (`ZenAdapterState`). Не
импортирует `bridges.*`, `server`, `http.server` или `socketserver`: транспорт и HTTP
принадлежат общему движку (`server.py`) и тонкому адаптеру (`zen_adapter.py`).
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from adapters.zen_config import ZenConfigResolver, ZenConfigSnapshot
from adapters.zen_state import ZEN_DEFAULT_ALIAS_TARGET, ZenAdapterState
from core.backend_adapter import StreamSink, TurnContext, TurnResult, Usage

__all__ = ("ZenTransportMode", "ZenSpawnRequest", "ZenSpawnOutcome", "ZenSpawnFn", "ZenRuntime")

ZenTransportMode = Literal["serve", "run", "google_direct"]


@dataclass(frozen=True, slots=True)
class ZenSpawnRequest:
    """Неизменяемое описание одного хода `opencode`, передаваемое `spawn_fn`."""

    argv: tuple[str, ...]
    env: dict[str, str]
    prompt: str
    model: str
    transport: ZenTransportMode
    timeout_s: float
    proxy_id: str


@dataclass(frozen=True, slots=True)
class ZenSpawnOutcome:
    """Неизменяемый итог одного вызова `spawn_fn`."""

    ok: bool
    text: str
    reasoning: str = ""
    error: str = ""
    status_code: int = 200
    rate_limited_429: bool = False
    tool_sanitized: bool = False
    usage: dict[str, int] | None = None
    chunks: tuple[str, ...] = ()


ZenSpawnFn = Callable[[ZenSpawnRequest], ZenSpawnOutcome]


def _usage_from_outcome(raw: dict[str, int] | None) -> Usage:
    """Проекция необязательного сырого usage в типизированный контракт движка."""
    u = raw or {}
    return Usage(
        input_tokens=int(u.get("input_tokens", 0)), output_tokens=int(u.get("output_tokens", 0)),
        cache_read_tokens=u.get("cache_read_tokens"), cache_creation_tokens=u.get("cache_creation_tokens"),
    )


def _fail(reason: str) -> TurnResult:
    """Единый формат fail-closed исхода хода (без исключений, для admission-гардов)."""
    return TurnResult(state="error", rc=1, err=reason)


@dataclass(slots=True)
class _LastTurnMeta:
    """Последние безопасные метаданные ответа для заголовков адаптера (instance-owned)."""

    transport: ZenTransportMode = "serve"
    tool_sanitized: bool = False


class ZenRuntime:
    """Выполняет ходы `opencode-zen`, владея только своим `ZenAdapterState`."""

    def __init__(
        self, state: ZenAdapterState, config_resolver: ZenConfigResolver, *,
        launcher_path: str = "opencode", spawn_fn: ZenSpawnFn | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._state: ZenAdapterState = state
        self._config_resolver: ZenConfigResolver = config_resolver
        self.launcher_path: str = launcher_path
        self.has_injected_spawn: bool = spawn_fn is not None
        self._spawn_fn: ZenSpawnFn | None = spawn_fn
        self._clock: Callable[[], float] = clock
        self._last: _LastTurnMeta = _LastTurnMeta()

    @property
    def state(self) -> ZenAdapterState:
        """Владелец состояния для согласованной инъекции рантайма в адаптер."""
        return self._state

    @property
    def config_resolver(self) -> ZenConfigResolver:
        """Резолвер того же владельца, без копирования конфигурации."""
        return self._config_resolver

    @property
    def last_transport(self) -> ZenTransportMode:
        """Транспорт последнего успешного хода (для `response_headers`)."""
        return self._last.transport

    @property
    def last_tool_sanitized(self) -> bool:
        """Был ли последний успешный ход санитизирован по tool-схеме."""
        return self._last.tool_sanitized

    def select_transport(self, model_id: str, *, disable_serve_file_exists: bool = False) -> ZenTransportMode:
        """Выбирает транспорт по виду модели и живому снимку конфигурации."""
        if model_id.startswith("google/") or model_id.startswith("gemini-"):
            return "google_direct"
        snap = self._config_resolver.snapshot()
        if snap.transport == "run" or not snap.realtime_serve_enabled or disable_serve_file_exists:
            return "run"
        return "serve"

    def effective_timeout_s(self, prompt_bytes: int, snap: ZenConfigSnapshot) -> float:
        """Укорачивает таймаут длинных промптов целевым суммарным бюджетом."""
        return min(snap.timeout_s, snap.targeted_total_s) if prompt_bytes > 8192 else snap.timeout_s

    def _build_request(
        self, ctx: TurnContext, model: str, transport: ZenTransportMode, snap: ZenConfigSnapshot,
    ) -> ZenSpawnRequest:
        """Собирает неизменяемый дескриптор хода без запуска процесса."""
        env = self._config_resolver.scrubbed_child_env(ctx.fwd_env)
        timeout_s = self.effective_timeout_s(len(ctx.prompt.encode("utf-8")), snap)
        argv = (self.launcher_path, transport, "--model", model)
        return ZenSpawnRequest(
            argv=argv, env=env, prompt=ctx.prompt, model=model, transport=transport,
            timeout_s=timeout_s, proxy_id=env.get("OPENCODE_ZEN_BRIDGE_PROXY_ID", "default"),
        )

    def _deliver(self, ctx: TurnContext, writer: StreamSink | None, outcome: ZenSpawnOutcome) -> None:
        """Проигрывает собранный ответ через `sse_writer`, уважая отключение клиента."""
        if writer is None:
            return
        if outcome.reasoning and not writer("reasoning_content", outcome.reasoning):
            return
        for chunk in (outcome.chunks or ((outcome.text,) if outcome.text else ())):
            if ctx.on_activity is not None:
                ctx.on_activity("content")
            if not writer("content", chunk):
                return

    def execute_turn(self, ctx: TurnContext, sse_writer: StreamSink | None) -> TurnResult:
        """Admission -> breaker -> разрешение модели -> `spawn_fn`, с гарантированным release."""
        snap = self._config_resolver.snapshot()
        if not self._state.admission.acquire(snap.max_concurrent):
            return _fail("zen_draining" if self._state.admission.draining else "zen_overloaded")
        try:
            now = self._clock()
            if self._state.breaker.is_open(now):
                return _fail("zen_circuit_open")
            _ = self._state.catalog.maybe_reload(now)
            resolved, _aliased = self._state.catalog.resolve_model(ctx.model)
            if resolved is None:
                return _fail("model_not_found")
            if self._spawn_fn is None:
                return _fail("launcher_not_configured")
            transport = self.select_transport(resolved)
            req = self._build_request(ctx, resolved, transport, snap)
            outcome = self._spawn_fn(req)
            if outcome.rate_limited_429:
                _ = self._state.breaker.quarantine_proxy(req.proxy_id, snap.proxy_quota_cooldown_s, now)
                _ = self._state.breaker.record_failure(now)
            elif not outcome.ok:
                _ = self._state.breaker.record_failure(self._clock())
            if not outcome.ok:
                return TurnResult(state="error", rc=1, err=outcome.error or "zen_spawn_failed")
            self._state.breaker.record_success()
            self._last = _LastTurnMeta(transport=transport, tool_sanitized=outcome.tool_sanitized)
            self._deliver(ctx, sse_writer, outcome)
            return TurnResult(text=outcome.text, reasoning=outcome.reasoning, usage=_usage_from_outcome(outcome.usage))
        finally:
            self._state.admission.release()

    def health_snapshot(self) -> dict[str, object]:
        """O(1) без I/O: читает только уже закэшированное состояние экземпляра."""
        cat = self._state.catalog
        return {
            "transport": "opencode-zen-cli", "models": sorted(cat.models), "default_model": ZEN_DEFAULT_ALIAS_TARGET,
            "catalog_mode": cat.mode, "catalog_source": cat.source, "active": self._state.admission.active,
            "max_concurrent": self._state.admission.max_concurrent, "stream": True, "tool_emulation": True,
            "uptime_s": self._clock() - self._state.boot_monotonic,
        }

    def reload_catalog(self) -> dict[str, object]:
        """Делегирует немедленную перезагрузку каталога владельцу состояния."""
        return self._state.catalog.reload_now()
