"""Адаптер AGY для общего движка с изолированным владением ресурсами."""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast, override

from adapters.agy_config import AgyConfigResolver
from adapters.agy_runtime import AgyRuntime
from adapters.agy_state import AgyAdapterState, NamespaceLockError
from adapters.stdio_drivers.agy_pool_eligibility import ModelAllowedFn, bind_log_model_checker
from adapters.stdio_drivers.agy_stream_driver import PoolDeps, ResidentAgyPool
from dataclasses import replace
from core.agy_flag_config import read_agy_flag_bool
from core.bridge_v1_flags import load_bridge_v1_flags
from core.agy_native_tools_slip_policy import audit_turn_native_slip
from core.agy_resident_home import ResidentHomeStore, load_pool_policy
from core.agy_resume_policy import agy_resume_enabled
from core.adapter_hooks import (
    DrainStatus, HealthDetails, LifecycleDescriptor, LifecycleOwnership, LifecyclePhase,
    ResponseHeaderContext, ResponseHeaders, StartupResult,
)
from core.backend_adapter import (
    BackendAdapter, BackendModel, BackendNotSupported, Capabilities, Qualification,
    SESSIONS_RESIDENT, STREAMING_NATIVE, StreamSink, TurnContext, TurnResult,
)

__all__ = ("AGY_RESIDENT_POOL_ENABLED", "AgyBackendAdapter", "AgyAdapter")

AGY_RESIDENT_POOL_ENABLED = "AGY_RESIDENT_POOL_ENABLED"


class AgyBackendAdapter(BackendAdapter):
    """Тонкая реализация SPI v2; HTTP и SSE принадлежат общему движку."""

    kind: str = "agy"
    _protocol: str = "agy-stream-json"
    adapter_api: int = 2
    capabilities: Capabilities = Capabilities(
        sessions=SESSIONS_RESIDENT, streaming=STREAMING_NATIVE, autonomy=True, usage="exact",
    )

    # Any на входе сохраняет SPI; внутри конфигурация сужается до object.
    def __init__(
        self, backend_id: str = "agy", config: Mapping[str, Any] | None = None,  # pyright: ignore[reportExplicitAny]
        catalog_source: Callable[[], Mapping[str, Any]] | None = None,  # pyright: ignore[reportExplicitAny]
        host: Any = None, *,  # pyright: ignore[reportAny, reportExplicitAny]
        release_root: Path | None = None, namespace_dir: Path | None = None,
        env: Mapping[str, str] | None = None, runtime: AgyRuntime | None = None,
        startup_hook: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(backend_id, config or {}, catalog_source or self._empty_catalog, host)
        settings = cast(Mapping[str, object], self.config)
        self._owns_temp_ns: bool
        selected_ns, self._owns_temp_ns = self._select_namespace((backend_id, settings), namespace_dir, runtime)
        self._state: AgyAdapterState = runtime.state if runtime else AgyAdapterState(uuid.uuid4().hex, selected_ns)
        self._config_resolver: AgyConfigResolver = runtime.config_resolver if runtime else AgyConfigResolver(
            release_root or Path(__file__).resolve().parents[1], env,
        )
        self._runtime: AgyRuntime = runtime or AgyRuntime(
            self._state, self._config_resolver, launcher_path=self._launcher(settings, env),
        )
        self._env: Mapping[str, str] | None = env
        self._resident_pool: ResidentAgyPool | None = None
        self._draining: bool = False
        self._startup_hook: Callable[[], None] | None = startup_hook
        self._started: bool = False
        self._closed: bool = False
        self._lifecycle_lock: threading.RLock = threading.RLock()
        self._identity_secret: bytes = os.urandom(32)

    @staticmethod
    def _select_namespace(
        configuration: tuple[str, Mapping[str, object]], namespace_dir: Path | None, runtime: AgyRuntime | None,
    ) -> tuple[Path, bool]:
        """Не создаёт лишний каталог при инъекции готового рантайма."""
        if runtime is not None:
            return runtime.state.namespace_dir, False
        backend_id, settings = configuration
        configured = settings.get("namespace_dir")
        selected = namespace_dir or (Path(str(configured)) if configured else None)
        if selected is not None:
            return selected, False
        return Path(tempfile.mkdtemp(prefix=f"agy-ns-{backend_id}-")).resolve(), True

    @staticmethod
    def _empty_catalog() -> Mapping[str, object]:
        """Пустой каталог для прямого создания адаптера общим движком."""
        return {"models": {}}

    @staticmethod
    def _launcher(settings: Mapping[str, object], env: Mapping[str, str] | None) -> str:
        """Разрешает явный лончер без запуска и без обращения к legacy-коду."""
        source = os.environ if env is None else env
        return str(settings.get("launcher_path") or settings.get("wrapper")
                   or source.get("AGY_LAUNCHER_PATH") or "agy")

    def attach_resident_pool(self, pool: ResidentAgyPool | None) -> None:
        """Подключает внешний ResidentAgyPool (DI для L1/L2 проверок)."""
        with self._lifecycle_lock:
            self._resident_pool = pool

    def _pool_enabled(self) -> bool:
        return read_agy_flag_bool(AGY_RESIDENT_POOL_ENABLED, default=False, env=self._env)

    def _sync_pool_flag(self) -> ResidentAgyPool | None:
        with self._lifecycle_lock:
            enabled = self._pool_enabled()
            if not enabled:
                if self._resident_pool is not None:
                    _ = self._resident_pool.set_enabled(False)
                return None
            if self._draining or self._state.admission.draining or self._closed:
                return None
            if self._resident_pool is None:
                env_map = os.environ if self._env is None else self._env
                store = ResidentHomeStore(self._state.namespace_dir / "resident-homes")
                deps = PoolDeps(base_env=env_map)
                self._resident_pool = ResidentAgyPool(
                    self._runtime.launcher_path, store, policy=load_pool_policy(env_map), deps=deps,
                )
            _ = self._resident_pool.set_enabled(True)
            return self._resident_pool

    @property
    @override
    def uses_resident_identity(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Идентичность чата нужна при включённом resume или resident-пуле."""
        return agy_resume_enabled() or self._pool_enabled()

    @override
    def resident_identity_config(self) -> tuple[bytes, str, bool]:
        """Включает HMAC-подпись identity без новых 401; без principal ход остаётся эфемерным."""
        return (self._identity_secret, "agy-stream-json", False)

    @override
    def get_models(self) -> list[BackendModel]:
        """Читает актуальный каталог через стандартную проекцию движка."""
        return self._catalog_models()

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
        """Регистрирует сессию в собственном namespace экземпляра."""
        with self._lifecycle_lock:
            if self._state.admission.draining:
                raise BackendNotSupported("agy_draining")
            sid = ctx.conversation_id or uuid.uuid4().hex
            self._state.sessions.sessions[sid] = ctx.model
            return sid

    def _is_known_pool_model(self, model: str) -> bool:
        models = self.get_models()
        if not models:
            return False
        cand = model.strip().lower()
        ids = {m.id.strip().lower() for m in models if m.id.strip()}
        if cand in ids:
            return True
        base, sep, effort = cand.rpartition("-")
        return bool(sep) and base in ids and effort in (
            "low", "medium", "high", "xhigh", "max", "minimal", "off",
        )

    def _pool_model_checker(self) -> ModelAllowedFn:
        if self._catalog_source is self._empty_catalog:
            return lambda _m: False
        return self._is_known_pool_model

    @override
    def execute_turn(self, ctx: TurnContext, sse_writer: StreamSink | None) -> TurnResult:
        """Синхронизирует kill-switch под lock; при ON пробует resident-пул, иначе legacy."""
        pool = self._sync_pool_flag()
        result: TurnResult | None = None
        if pool is not None:
            with bind_log_model_checker(self._pool_model_checker()):
                result = pool.execute_if_eligible(ctx, sse_writer)
        if result is None:
            result = self._runtime.execute_turn(ctx, sse_writer)
        audit_enabled = ctx.emulate_tools and load_bridge_v1_flags(
            env=self._env).native_event_audit_enabled
        if audit_enabled and (slip_err := audit_turn_native_slip(ctx, result)):
            return replace(result, state="error", rc=1, err=slip_err, error_kind="native_slip")
        return result

    @override
    def close_session(self, sid: str) -> None:
        """Повторное закрытие уже удалённой сессии безопасно."""
        with self._lifecycle_lock:
            _ = self._state.sessions.sessions.pop(sid, None)

    @override
    def startup(self) -> StartupResult:
        """Берёт lock ровно один раз; ошибка хука откатывает захват."""
        with self._lifecycle_lock:
            if self._closed:
                return StartupResult(ok=False, reason="adapter_shutdown")
            if self._started:
                return StartupResult(ok=True)
            try:
                self._state.acquire_namespace()
            except NamespaceLockError:
                return StartupResult(ok=False, reason="namespace_locked")
            try:
                if self._startup_hook is not None:
                    self._startup_hook()
                self._started = True
            except Exception as exc:
                self._state.release_namespace()
                self._started = False
                return StartupResult(ok=False, reason=type(exc).__name__)
            return StartupResult(ok=True)

    @override
    def begin_drain(self) -> DrainStatus:
        """Запрещает новые ходы и возвращает поколение drain."""
        with self._lifecycle_lock:
            self._draining = True
            gen, active = self._runtime.begin_drain()
            if self._resident_pool is not None:
                _, pool_active = self._resident_pool.begin_drain()
                active += pool_active
        return DrainStatus(draining=True, active_count=active, reason=f"gen:{gen}")

    @override
    def active_count(self) -> int:
        """Возвращает число активных ходов за O(1)."""
        pool_active = self._resident_pool.active_count() if self._resident_pool is not None else 0
        return self._runtime.active_count() + pool_active

    @override
    def health_details(self) -> HealthDetails:
        """Обогащает снимок транспорта фактом успешного startup без I/O."""
        fields = self._runtime.health_snapshot(draining=self._state.admission.draining)
        fields["ok"] = self.is_healthy()
        return HealthDetails(ready=self.is_healthy(), active_count=self.active_count(), fields=fields)

    @override
    def response_headers(self, ctx: ResponseHeaderContext | None = None) -> ResponseHeaders:
        """Отдаёт только разрешённый заголовок эффективного ограничения."""
        snap = self._runtime.effective_policy()
        if snap.tool_call_cap_cutoff_enabled and snap.max_tool_calls > 0:
            return ResponseHeaders.from_pairs((("X-Agy-Tool-Cap", str(snap.max_tool_calls)),))
        return ResponseHeaders()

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

    @override
    def shutdown(self) -> None:
        """Останавливает пул, рантайм и удаляет только собственный временный namespace."""
        with self._lifecycle_lock:
            try:
                if self._resident_pool is not None:
                    self._resident_pool.shutdown()
            finally:
                try:
                    self._runtime.shutdown()
                finally:
                    self._state.close()
                    has_unreaped = self._resident_pool is not None and self._resident_pool.has_unreaped()
                    if self._owns_temp_ns and not has_unreaped:
                        shutil.rmtree(self._state.namespace_dir, ignore_errors=True)
                    self._started = False
                    self._closed = True


AgyAdapter = AgyBackendAdapter
