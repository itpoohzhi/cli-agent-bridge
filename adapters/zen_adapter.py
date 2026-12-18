"""Адаптер `opencode-zen` для общего движка с изолированным владением ресурсами."""
from __future__ import annotations

import os
import shutil
import tempfile
import threading
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast, override

from adapters.zen_config import ZenConfigResolver
from adapters.zen_runtime import ZenRuntime
from adapters.zen_state import ZenAdapterState, ZenNamespaceLockError
from core.adapter_hooks import (
    DrainStatus, HealthDetails, LifecycleDescriptor, LifecycleOwnership, LifecyclePhase,
    ResponseHeaderContext, ResponseHeaders, StartupResult,
)
from core.backend_adapter import (
    SESSIONS_NONE, STREAMING_EMULATED, BackendAdapter, BackendModel, BackendNotSupported,
    Capabilities, Qualification, StreamSink, TurnContext, TurnResult,
)
from core.engine_profile import ZEN_ADAPTER_HEADER_ALLOWLIST

__all__ = ("ZenBackendAdapter", "ZenAdapter")


class ZenBackendAdapter(BackendAdapter):
    """Тонкая реализация SPI v2; HTTP, SSE и список моделей читает общий движок."""

    kind: str = "opencode-zen"
    adapter_api: int = 2
    capabilities: Capabilities = Capabilities(
        sessions=SESSIONS_NONE, streaming=STREAMING_EMULATED, autonomy=True, usage="estimated",
    )

    # Any на входе сохраняет SPI; внутри конфигурация сужается до object.
    def __init__(
        self, backend_id: str = "opencode-zen", config: Mapping[str, Any] | None = None,  # pyright: ignore[reportExplicitAny]
        catalog_source: Callable[[], Mapping[str, Any]] | None = None,  # pyright: ignore[reportExplicitAny]
        host: Any = None, *,  # pyright: ignore[reportAny, reportExplicitAny]
        release_root: Path | None = None, namespace_dir: Path | None = None,
        env: Mapping[str, str] | None = None, runtime: ZenRuntime | None = None,
        startup_hook: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(backend_id, config or {}, catalog_source or self._empty_catalog, host)
        settings = cast(Mapping[str, object], self.config)
        self._owns_temp_ns: bool
        selected_ns, self._owns_temp_ns = self._select_namespace((backend_id, settings), namespace_dir, runtime)
        root = release_root or Path(__file__).resolve().parents[1]
        self._config_resolver: ZenConfigResolver = runtime.config_resolver if runtime else ZenConfigResolver(
            root, env, dynamic_config_path=Path(str(settings["dynamic_config_path"])) if settings.get("dynamic_config_path") else None,
            catalog_path=Path(str(settings["catalog_path"])) if settings.get("catalog_path") else None,
        )
        initial_snap = self._config_resolver.snapshot()
        self._state: ZenAdapterState = runtime.state if runtime else ZenAdapterState(
            uuid.uuid4().hex, selected_ns, catalog_path=initial_snap.catalog_path,
            max_concurrent=initial_snap.max_concurrent, cb_fail_threshold=initial_snap.cb_fail_threshold,
            cb_reset_s=initial_snap.cb_reset_s,
        )
        if runtime is None:
            _ = self._state.catalog.reload_now()
        self._runtime: ZenRuntime = runtime or ZenRuntime(
            self._state, self._config_resolver, launcher_path=self._launcher(settings, env),
        )
        self._startup_hook: Callable[[], None] | None = startup_hook
        self._started: bool = False
        self._closed: bool = False
        self._lifecycle_lock: threading.RLock = threading.RLock()

    @staticmethod
    def _select_namespace(
        configuration: tuple[str, Mapping[str, object]], namespace_dir: Path | None, runtime: ZenRuntime | None,
    ) -> tuple[Path, bool]:
        """Не создаёт лишний каталог при инъекции готового рантайма."""
        if runtime is not None:
            return runtime.state.namespace_dir, False
        backend_id, settings = configuration
        configured = settings.get("namespace_dir")
        selected = namespace_dir or (Path(str(configured)) if configured else None)
        if selected is not None:
            return selected, False
        return Path(tempfile.mkdtemp(prefix=f"zen-ns-{backend_id}-")), True

    @staticmethod
    def _empty_catalog() -> Mapping[str, object]:
        """Пустой каталог fleet-слоя: реальный каталог моделей — `ZenCatalogState`."""
        return {"models": {}}

    @staticmethod
    def _launcher(settings: Mapping[str, object], env: Mapping[str, str] | None) -> str:
        """Разрешает явный лончер без запуска и без обращения к legacy-коду."""
        source = os.environ if env is None else env
        return str(settings.get("launcher_path") or settings.get("wrapper")
                   or source.get("OPENCODE_ZEN_LAUNCHER_PATH") or "opencode")

    @override
    def get_models(self) -> list[BackendModel]:
        """Читает живой каталог `ZenCatalogState`, а не статичный fleet-слой."""
        return [
            BackendModel(id=spec.model_id, backend=self.id, context_window=spec.context_length)
            for spec in self._state.catalog.models.values()
        ]

    @override
    def qualify(self) -> Qualification:
        """Проверяет доступность транспорта, не запуская процесс."""
        if self._runtime.has_injected_spawn:
            return Qualification(True, "")
        available = shutil.which(self._runtime.launcher_path) is not None
        return Qualification(available, "" if available else "launcher_unavailable")

    @override
    def is_healthy(self) -> bool:
        """Готовность определяется только локальным состоянием."""
        return self._started and not self._state.admission.draining

    @override
    def spawn_session(self, ctx: TurnContext) -> object:
        """Ход `opencode-zen` безсессионный: см. `capabilities.sessions`."""
        raise BackendNotSupported("sessions_none")

    @override
    def close_session(self, sid: str) -> None:
        """Нет резидентных сессий — закрывать нечего."""
        return None

    @override
    def execute_turn(self, ctx: TurnContext, sse_writer: StreamSink | None) -> TurnResult:
        """Передаёт ход рантайму, сохраняя точную типизацию SPI."""
        if self._closed:
            return TurnResult(state="error", rc=1, err="zen_closed")
        return self._runtime.execute_turn(ctx, sse_writer)

    @override
    def startup(self) -> StartupResult:
        """Берёт namespace-lock ровно один раз; ошибка хука откатывает захват."""
        with self._lifecycle_lock:
            if self._closed:
                return StartupResult(ok=False, reason="adapter_shutdown")
            if self._started:
                return StartupResult(ok=True)
            try:
                self._state.lock.acquire()
            except ZenNamespaceLockError:
                return StartupResult(ok=False, reason="namespace_locked")
            try:
                if self._startup_hook is not None:
                    self._startup_hook()
                self._started = True
            except Exception as exc:
                self._state.lock.release()
                self._started = False
                return StartupResult(ok=False, reason=type(exc).__name__)
            return StartupResult(ok=True)

    @override
    def begin_drain(self) -> DrainStatus:
        """Запрещает новые ходы и возвращает число ещё активных."""
        with self._lifecycle_lock:
            active = self._state.admission.begin_drain()
        return DrainStatus(draining=True, active_count=active)

    @override
    def active_count(self) -> int:
        """Возвращает число активных ходов за O(1)."""
        return self._state.admission.active

    @override
    def health_details(self) -> HealthDetails:
        """Обогащает снимок рантайма фактом успешного startup без I/O."""
        fields = self._runtime.health_snapshot()
        fields["ok"] = self.is_healthy()
        return HealthDetails(ready=self.is_healthy(), active_count=self.active_count(), fields=fields)

    @override
    def response_headers(self, ctx: ResponseHeaderContext | None = None) -> ResponseHeaders:
        """Публикует только разрешённые Zen-заголовки (`ZEN_ADAPTER_HEADER_ALLOWLIST`)."""
        pairs: list[tuple[str, str]] = []
        if "x-zen-catalog-mode" in ZEN_ADAPTER_HEADER_ALLOWLIST:
            pairs.append(("x-zen-catalog-mode", self._state.catalog.mode))
        if "x-zen-transport" in ZEN_ADAPTER_HEADER_ALLOWLIST:
            pairs.append(("x-zen-transport", self._runtime.last_transport))
        if self._runtime.last_tool_sanitized and "x-zen-tool-sanitized" in ZEN_ADAPTER_HEADER_ALLOWLIST:
            pairs.append(("x-zen-tool-sanitized", "1"))
        return ResponseHeaders.from_pairs(tuple(pairs))

    @override
    def lifecycle_descriptors(self) -> tuple[LifecycleDescriptor, ...]:
        """Явно закрепляет drain и shutdown за адаптером."""
        return (
            LifecycleDescriptor(
                name="begin_drain", ownership=LifecycleOwnership.ADAPTER,
                phase=LifecyclePhase.PRE_DRAIN, hook=self.begin_drain,
            ),
            LifecycleDescriptor(
                name="shutdown", ownership=LifecycleOwnership.ADAPTER,
                phase=LifecyclePhase.SHUTDOWN, hook=self.shutdown,
            ),
        )

    def reload_models(self) -> dict[str, object]:
        """Реализует `SupportsModelReload` (`core/zen_reload_route.py`) структурно."""
        return self._runtime.reload_catalog()

    @override
    def shutdown(self) -> None:
        """Останавливает рантайм и удаляет только собственный временный namespace."""
        with self._lifecycle_lock:
            try:
                _ = self.begin_drain()
            finally:
                try:
                    self._state.close()
                finally:
                    try:
                        if self._owns_temp_ns:
                            shutil.rmtree(self._state.namespace_dir, ignore_errors=True)
                    finally:
                        self._started = False
                        self._closed = True

    close = shutdown


ZenAdapter = ZenBackendAdapter
