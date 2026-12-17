"""Универсальный graceful-drain саб-мостов (agy / claude-p / opencode-zen): барьер `503`, ожидание ходов, уборка сирот; `SIGTERM`/`SIGINT` только присваивают атрибуты (RW-007)."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from core.dataclass_compat import DC_SLOTS
from core import subbridge_drain_control as drain_control
from core.drain_listener import close_listener_early
from core.drain_policy import DEFAULT_RETRY_AFTER_S, resolve_retry_after_s
from core.lifecycle import DrainState, HubLifecycleManager
from core.proc_groups import child_process_groups, spawn_registered, terminate_proc_groups_parallel
from core.subbridge_config import SubbridgeDrainConfig
from core.subbridge_drain import DrainCompleted, DrainObsEvent, DrainObsState, transition as drain_transition
from core.subbridge_http import install_http_guards

WORKSPACE_ENV = "BRIDGE_WORKSPACE"
DEFAULT_WORKSPACE = Path.home() / ".cache" / "cli-agent-bridge"
# Суффиксы управляющих путей вне барьера `503`; точные пути (`/v1/drain`) задаёт мост: `admission_exempt_exact_paths`.
ADMISSION_EXEMPT_SUFFIXES = ("/cancel",)
Rejection = tuple[int, dict[str, str], dict[str, Any]]
_block_spawns: Callable[[bool], None] = getattr(spawn_registered, "set_blocked")


@dataclass(frozen=True, **DC_SLOTS)
class SubbridgeHooks:
    procs_fn: Callable[[], list[subprocess.Popen[Any]]] | None = None
    active_procs_fn: Callable[[], int] | None = None
    force_kill_fn: Callable[[], None] | None = None
    cleanup_fn: Callable[[], None] | None = None
    log_fn: Callable[[str], None] | None = None
    on_drain_start_fn: Callable[[], None] | None = None


class SubbridgeLifecycle(HubLifecycleManager):
    def __init__(
        self, config: SubbridgeDrainConfig | None = None, hooks: SubbridgeHooks | None = None,
        workspace: Path | str | None = None, config_path: Path | None = None,
        admission_exempt_exact_paths: tuple[str, ...] = (),
    ) -> None:
        self.config, self.hooks = config or SubbridgeDrainConfig.from_env(), hooks or SubbridgeHooks()
        self.config_path, self.admission_exempt_exact_paths = config_path, admission_exempt_exact_paths
        self._turns_lock, self._reset_gen = threading.Lock(), 0
        self.drain_entered: threading.Event = threading.Event()  # worker вошёл в DRAINING (или завершился)
        self._reset_flags()
        ws = workspace or os.environ.get(WORKSPACE_ENV) or DEFAULT_WORKSPACE
        super().__init__(
            workspace=ws, active_turns_fn=self.active_count, force_kill_fn=self.force_kill,
            drain_timeout_s=self.config.effective_drain_timeout_s,
            retry_after_s=self.config.retry_after_s, log_fn=self.hooks.log_fn,
        )

    def handle_signal(self, signum: int, _frame: Any = None) -> None:
        self._signal_received = self._shutdown_requested = True  # bool (RW-007)
        self.last_signal = signum

    @property
    def turns_lock(self) -> threading.Lock: return self._turns_lock

    @property
    def reset_gen(self) -> int: return self._reset_gen

    @property
    def drain_poll_interval_s(self) -> float: return self.config.poll_interval_s

    @property
    def shutdown_succeeded(self) -> bool: return self._shutdown_succeeded

    def emit_log(self, msg: str) -> None: self._log(msg)

    def watch_state(self, expected_gen: int, server: Any = None) -> drain_control.WatchSnapshot:
        with self._turns_lock:
            target = self._server if server is None else server
            return drain_control.WatchSnapshot(self._reset_gen == expected_gen, self._signal_received,
                    self._shutdown_requested, self.async_drain_started, target, int(self.last_signal or 0))

    def try_claim_shutdown(self, expected_gen: int | None) -> int:
        with self._turns_lock:
            if expected_gen is not None and self._reset_gen != expected_gen:
                return -1  # устарела эпоха (F-001/F-007)
            if self._shutdown_in_progress:
                return -2  # уже выполняется другим вызовом
            if self._shutdown_succeeded:
                return 0
            self._shutdown_in_progress = True
            return 1

    def release_shutdown(self, expected_gen: int | None, ok: bool) -> None:
        with self._turns_lock:
            if expected_gen is None or self._reset_gen == expected_gen:
                self._shutdown_in_progress, self._shutdown_succeeded = False, self._shutdown_succeeded or ok

    def is_draining(self) -> bool: return self._signal_received or self._shutdown_requested or super().is_draining()

    def reset(self) -> None:
        with self._turns_lock:
            self._reset_gen += 1
            super().reset()
            self._reset_flags()
            self.drain_entered.clear()
            self._drain_obs, _ = drain_transition(self._drain_obs, DrainObsEvent("reset_epoch"))
            _block_spawns(False)  # новый цикл остановки не наследует барьер spawn

    def _reset_flags(self) -> None:
        self._signal_received = self._shutdown_requested = self._shutdown_succeeded = self._shutdown_in_progress = False
        self.forced_kill = self._cleanup_done = self.async_drain_started = self.keep_listener_open = False
        self.active_http_turns, self._drain_obs, self.drain_log_errors = 0, DrainObsState(), 0

    def enter_turn(self, path: str) -> Rejection | None:
        """Атомарный допуск: проверка drain и учёт хода под одним замком."""
        with self._turns_lock:
            rejection = self.admission_rejection(path)
            if rejection is None:
                self.active_http_turns += 1
            return rejection

    @contextlib.contextmanager
    def track_turn(self, path: str = "") -> Iterator[Rejection | None]:
        rejection = self.enter_turn(path)
        try:
            yield rejection
        finally:
            if rejection is None:
                with self._turns_lock:
                    self.active_http_turns -= 1

    def active_procs(self) -> int:
        try:
            return self.hooks.active_procs_fn() if self.hooks.active_procs_fn is not None else (len(self.hooks.procs_fn()) if self.hooks.procs_fn else 0)
        except Exception:  # noqa: BLE001 — гонка с мутацией реестра не должна ронять drain
            return 0

    def active_count(self) -> int:
        return max(self.active_http_turns, self.active_procs())

    def drain_status(self) -> dict[str, Any]:
        """Снимок для management pre-drain endpoint (без секретов)."""
        return drain_control.status(self)

    def trigger_async_drain(self, server: Any = None) -> bool:
        """Идемпотентно запускает drain в фоне; `True` только у вызова, начавшего drain."""
        return drain_control.trigger(self, server)

    def apply_health(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {**payload, "ok": False, "draining": True} if self.is_draining() else payload

    def admission_rejection(self, path: str) -> Rejection | None:
        clean = path.split("?", 1)[0]
        if not self.is_draining() or clean in self.admission_exempt_exact_paths or clean.endswith(ADMISSION_EXEMPT_SUFFIXES):
            return None
        ra = self.config.retry_after_s
        use_env = "BRIDGE_RETRY_AFTER_S" in os.environ or ra == DEFAULT_RETRY_AFTER_S
        retry_s = resolve_retry_after_s(os.environ, explicit=None if use_env else ra, is_subagent=False, legacy_default=ra)
        headers = {"Retry-After": str(retry_s), "X-Bridge-Draining": "true"}
        body = {"error": {"message": "Bridge is draining for restart, please retry", "type": "overloaded", "code": 503}}
        return 503, headers, body

    def _log(self, message: str) -> None:
        if self.hooks.log_fn is not None:
            with contextlib.suppress(Exception):  # сбой лога не должен срывать drain
                self.hooks.log_fn(message)

    def _emit_drain_line(self, message: str) -> None:
        if message and self.hooks.log_fn is not None:
            try:
                self.hooks.log_fn(message)
            except Exception:  # noqa: BLE001 — сбой лога не срывает drain
                self.drain_log_errors += 1

    def _cleanup(self) -> None:
        if self._cleanup_done:
            return
        self._cleanup_done = True
        if self.hooks.cleanup_fn is not None:
            with contextlib.suppress(Exception):
                self.hooks.cleanup_fn()

    def force_kill(self) -> None:
        if self.forced_kill:
            return
        self.forced_kill = True
        _block_spawns(True)
        try:
            if self.hooks.force_kill_fn is not None:
                self.hooks.force_kill_fn()
            else:
                term, kill, _ = self.config.effective_timers()
                own = self.hooks.procs_fn() if self.hooks.procs_fn else []
                terminate_proc_groups_parallel(list({p.pid: p for p in [*child_process_groups(), *own]}.values()), term, kill)
        except Exception as exc:  # noqa: BLE001 — остановка не должна падать на зачистке
            self._log(f"drain_force_kill_error err={type(exc).__name__}")

    def _wait_until(self, done: Callable[[], bool], budget_s: float) -> bool:
        end = time.monotonic() + budget_s
        while not done():
            if time.monotonic() >= end:
                return False
            time.sleep(self.config.poll_interval_s)
        return True

    def run_drain_once(self, server: Any = None, expected_gen: int | None = None) -> dict[str, Any]:
        """Drain: ждать ходы, при таймауте погасить процессы, дать дописать кадры, остановить сервер."""
        with self._turns_lock:  # барьер: допущенные ходы посчитаны, новые получат 503
            if expected_gen is not None and self._reset_gen != expected_gen:
                return {"active_turns_before": 0, "state": self.state, "drain_log_errors": self.drain_log_errors}
            gen, sig = self._reset_gen, self.last_signal or 0
            if self.state in (DrainState.DRAINING, DrainState.STOPPED):
                ev, dup_state = DrainObsEvent("reentry", signal=sig), self.state
            else:
                self._shutdown_requested, self.state = True, DrainState.DRAINING
                ev, dup_state = DrainObsEvent("start", signal=sig), ""
            self._drain_obs, effs = drain_transition(self._drain_obs, ev)
        if dup_state:
            self._emit_drain_line(effs[0].line)  # строго вне `_turns_lock`
            return {"active_turns_before": 0, "state": dup_state, "drain_log_errors": self.drain_log_errors}
        cfg, target = self.config, self._server if server is None else server
        _block_spawns(True)  # новых процессов не порождаем
        self.shutdown_requested.set()
        started_ms, active_before = time.monotonic(), self.active_count()
        try:
            self._on_drain_started(target)
            self.drain_entered.set()  # статус `draining` уже честный: можно отвечать на POST /v1/drain
            budget = cfg.effective_drain_timeout_s if cfg.enabled else 0.0
            self._log(f"drain_started signal={sig} active={active_before}")
            if not self._wait_until(lambda: self.active_count() == 0, budget):
                self._log(f"drain_timeout active={self.active_count()} budget_s={budget:.1f}")
                self.force_kill()
                self._wait_until(lambda: self.active_http_turns == 0, cfg.effective_timers()[2])
                self._cleanup()  # после flush: не режем каталоги живых ходов
        finally:  # без shutdown мост застрял бы в вечном 503
            result = self._finish_drain(target, started_ms, active_before, gen)
        return result

    def _on_drain_started(self, target: Any) -> None:
        """Закрывает listener (opt-in) и останавливает пополнение пулов до ожидания ходов."""
        if not self.keep_listener_open:
            close_listener_early(cast(object, target), self._log, config_path=self.config_path)
        if self.hooks.on_drain_start_fn is not None:
            try:
                self.hooks.on_drain_start_fn()
            except Exception as exc:  # noqa: BLE001 — сбой хука не срывает drain
                self._log(f"drain_start_hook_error err={type(exc).__name__}")

    def _stale_finish_result(self, before: int) -> dict[str, Any]:
        return {"active_turns_before": before, "state": self.state, "shutdown_ok": False, "stale": True, "drain_log_errors": self.drain_log_errors}

    def _finish_drain(self, target: Any, t0: float, before: int, expected_gen: int | None = None) -> dict[str, Any]:
        left = self.active_count()  # F-014: вне `_turns_lock` — не блокирует нерекурсивный замок
        with self._turns_lock:
            if expected_gen is not None and self._reset_gen != expected_gen:
                return self._stale_finish_result(before)
            defer = self.keep_listener_open and not self._signal_received  # F-003/008/012
        ok = False if defer else drain_control.shutdown_server_once(self, target, expected_gen=expected_gen)
        with self._turns_lock:  # F-001: устаревшая эпоха не трогает state/_drain_obs/drain_completed новой эпохи
            if expected_gen is not None and self._reset_gen != expected_gen:
                return self._stale_finish_result(before)
            sig, epoch, fk = self.last_signal or 0, self._drain_obs.epoch, self.forced_kill
            outcome = DrainCompleted(sig, before, left, fk, int((time.monotonic() - t0) * 1000), ok, epoch)
            self._drain_obs, effs = drain_transition(self._drain_obs, DrainObsEvent("complete", outcome=outcome))
        self._emit_drain_line(effs[0].line)  # F-015: строго вне `_turns_lock` — исключает deadlock через `log_fn`
        with self._turns_lock:  # защита от `reset()` между логированием строки и публикацией STOPPED
            if expected_gen is not None and self._reset_gen != expected_gen:
                return self._stale_finish_result(before)
            self.state = DrainState.STOPPED
            self.drain_completed.set()
            return {"state": self.state, "active_turns_before": before, "remaining": left, "forced_kill": fk, "shutdown_ok": ok, "shutdown_deferred": defer, "drain_log_errors": self.drain_log_errors}

    def _watch(self, server: Any) -> None: drain_control.watch_lifecycle(self, server)

    def serve_forever(self, server: Any, install_signals: bool = True) -> int:
        self._server = server
        if install_signals and threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, self.handle_signal)
            signal.signal(signal.SIGINT, self.handle_signal)
        with contextlib.suppress(Exception):  # сироты не должны мешать старту моста
            self.reap_orphans_on_startup()
        threading.Thread(target=self._watch, args=(server,), daemon=True, name="subbridge-drain").start()
        try:
            server.serve_forever()
        finally:
            server.server_close()
            if not self.forced_kill and (not self._signal_received or self.active_count() > 0):
                self.force_kill()
            self._cleanup()
        return 0

    def install(self, handler_cls: Any) -> Any: return install_http_guards(self, handler_cls)
