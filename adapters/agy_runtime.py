"""Изолированный stdio-рантайм AGY без HTTP и состояния legacy-моста."""

from __future__ import annotations

import contextlib
import io
import os
import select
import shutil
import signal
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from threading import Lock
from typing import TypedDict, Unpack, cast

# fmt: off
from adapters.agy_cid_binding import AgyCidBinder, BindRequest, CidProvenance, resolve_conversations_dir
from adapters.agy_config import AgyConfigResolver, AgyConfigSnapshot
from adapters.agy_image_names import staged_image_name as _staged_image_name
from adapters.agy_reasoning_runner import AgyReasoningRunner, RunnerConfig, evaluate_sqlite_reasoning_policy
from adapters.agy_sqlite_ro import SqliteReadStatus, read_sqlite_max_idx
from adapters.agy_state import AgyAdapterState
from adapters.agy_turn_resume import AgyLaunch, AgyTurnResume, ResumeAttempt, ResumeRequest
from adapters.agy_turn_stream import AgyTurnStream as _TurnStream, TurnStreamOptions
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from core.agy_clean_home import apply_agy_zero_canon_argv, prepare_agy_turn_isolation
from core.agy_egress_env import apply_agy_egress_env
from core.agy_reasoning_fsm import FsmConfig
from core.backend_adapter import BackendProtocolError, BackendUnavailable, StreamSink, TurnContext, TurnResult
from core.context_overflow_wire import build_context_overflow_request_error
from core.lossless_chunker import ChunkLimitExceededError
from core.lossless_turn_delivery import AckAction, SyntheticAckGate, TurnFramePlan, build_cold_turn_frames
from core.stdio_resident.terminal_reconcile import TerminalTextReconciler, should_reconcile_protocol
from core.tool_emulation import LiveParserError
# fmt: on

__all__ = ("AgyTurnPolicy", "AgyRuntime")


@dataclass(frozen=True, slots=True)
class AgyTurnPolicy:
    """Единая неизменяемая политика одного хода."""

    max_tool_calls: int
    tool_call_cap_cutoff_enabled: bool
    image_fallback_enabled: bool
    zero_canon_enabled: bool
    config_revision: int


class _Overrides(TypedDict, total=False):
    clock: Callable[[], float] | None
    resume: AgyTurnResume | None


# fmt: off
def _read_anchor(cid: str, directory: Path | None) -> int | None:
    if not directory or not cid:
        return None
    res = read_sqlite_max_idx(directory / f"{cid}.db", conv_dir=directory)
    return res.max_idx + 1 if res.status is SqliteReadStatus.OK and res.max_idx is not None else None

def _eligible_dir(ctx: TurnContext, launch: AgyLaunch) -> Path | None:
    iso, path = launch.iso, getattr(launch.snap, "dynamic_config_path", None)
    if not path or iso.is_zero_canon or getattr(ctx, "conversation_ephemeral", True):
        return None
    policy = evaluate_sqlite_reasoning_policy(config_path=path)
    return resolve_conversations_dir(iso.env, is_zero_canon=iso.is_zero_canon) if policy.enabled else None

class _Delivery:
    """Общее окно активности stdout и SQLite одной попытки."""

    def __init__(self, attempt: ResumeAttempt, snap: AgyConfigSnapshot, writer: StreamSink | None,
                 directory: Path | None) -> None:
        self.attempt, self.snap, self.directory = attempt, snap, directory
        self.driver = AgyStreamJsonDriver(snap.resident)
        self.lock, self.deadline = Lock(), float("-inf")
        self.runner: AgyReasoningRunner | None = None
        self.cid, self.existing = "", frozenset[str]()
        self.post_ack_done = False
        self.source = CidProvenance.PRE_SPAWN_RESUME if attempt.is_resume else CidProvenance.NATIVE_CONTROL_FRAME
        self.policy = partial(evaluate_sqlite_reasoning_policy, config_path=getattr(snap, "dynamic_config_path", None))
        options = TurnStreamOptions(sqlite_lane=directory is not None, mark_emitted=attempt.mark_emitted,
                                    extend_deadline=self.extend, policy_eval=self.policy)
        self.stream = _TurnStream(attempt.ctx, writer, options=options)

    def extend(self, deadline: float) -> None:
        with self.lock:
            self.deadline = max(self.deadline, deadline)

    def prepare(self, binder: AgyCidBinder, clock: Callable[[], float], plan: TurnFramePlan, resume: AgyTurnResume) -> None:
        assert self.directory is not None
        fsm = FsmConfig(idle_timeout_s=self.snap.ext_idle_timeout_s, safety_cap_deadline_s=clock() + self.snap.ext_max_timeout_s)
        self.runner = AgyReasoningRunner(RunnerConfig(fsm_config=fsm), self.stream.handle_runner_effects,
                                         binder, self.policy, clock)
        if self.attempt.is_resume:
            cid = self.attempt.ctx.conversation_id
            if self.attempt.anchor_idx is None and getattr(resume, "_anchor_provider", None) is None:
                self.attempt.anchor_idx = _read_anchor(cid, self.directory)
            self.bind(cid, self.attempt.anchor_idx, plan.synthetic_count)
        else:
            try:
                self.existing = frozenset(n[:-3] for n in os.listdir(self.directory) if n.endswith(".db"))
            except OSError as exc:
                if not isinstance(exc, FileNotFoundError):
                    self.runner.cancel("namespace_unreadable")

    def bind(self, cid: str, anchor: int | None, synthetic: int) -> None:
        if not self.runner or not cid or anchor is None or anchor < 0:
            return
        resumed = self.attempt.is_resume
        request = BindRequest(uuid.uuid4().hex, cid, self.source, self.directory, watermark=anchor,
                              is_resumed=resumed, preexisting_db_exists=cid in self.existing)
        if self.runner.arm(request):
            self.cid = cid
            self.stream.attach_runner(self.runner)
            if synthetic and not self.post_ack_done:
                self.runner.begin_ack()
            elif not resumed or self.post_ack_done:
                self.runner.start()

    def post_ack(self) -> None:
        self.post_ack_done = True
        if not self.runner or not self.cid:
            return
        anchor = _read_anchor(self.cid, self.directory) if self.policy().enabled else None
        if anchor is None:
            return self.runner.cancel("ack_anchor_failed")
        self.attempt.note_post_ack_anchor(anchor)
        self.runner.complete_ack(1, anchor)

    def guarded(self, lines: Iterator[str], synthetic: int) -> Iterator[str]:
        extract = getattr(self.driver, "extract_control_cid", None)
        cold = self.runner is not None and not self.attempt.is_resume
        for line in self.attempt.guard.wrap(lines):
            if cold and extract and (cid := extract(line)):
                self.bind(cid, 0, synthetic)
                cold = False
            yield line

# fmt: on
class AgyRuntime:
    """Владеет только процессами и ресурсами собственного namespace."""

    # fmt: off
    def __init__(self, state: AgyAdapterState, config_resolver: AgyConfigResolver, *,
        launcher_path: str = "", spawn_fn: Callable[..., subprocess.Popen[bytes]] | None = None,
        **overrides: Unpack[_Overrides]) -> None:
        self._state, self._config_resolver = state, config_resolver
        self.launcher_path, self.has_injected_spawn = launcher_path or "agy", spawn_fn is not None
        self._spawn_fn = spawn_fn or subprocess.Popen
        self._clock = overrides.get("clock") or time.monotonic
        self._directory = ContextVar[Path | None]("agy_conversations", default=None)
        self._cid_binder, self._metrics_lock = AgyCidBinder(), Lock()
        self._sqlite_breaker_open, self._sqlite_drain_deadline_count = False, 0
        self._resume = overrides.get("resume") or AgyTurnResume(anchor_provider=lambda cid: _read_anchor(cid, self._directory.get()))
        self._boot = time.time(), self._clock()

    @property
    def state(self) -> AgyAdapterState:
        """Владелец состояния для согласованной инъекции рантайма."""
        return self._state

    @property
    def config_resolver(self) -> AgyConfigResolver:
        """Резолвер того же владельца, без копирования конфигурации."""
        return self._config_resolver

    def effective_policy(self, snap: AgyConfigSnapshot | None = None) -> AgyTurnPolicy:
        """Соединяет независимые домены AGY и P12 в одном снимке."""
        snap = snap or self._config_resolver.snapshot()
        return AgyTurnPolicy(snap.max_tool_calls, snap.tool_call_cap_cutoff_enabled,
                             snap.image_fallback_enabled, snap.zero_canon_enabled, snap.revision)

    def prepare_child_env(self, base_env: Mapping[str, str], extra_env: Mapping[str, str] | None = None) -> dict[str, str]:
        """Санитизирует окружение после наложения всех дополнений."""
        return self._config_resolver.scrubbed_child_env({**base_env, **(extra_env or {})})

    def build_command(self, ctx: TurnContext, snap: AgyConfigSnapshot) -> list[str]:
        """Делегирует транспортные флаги каноническому драйверу."""
        options = dict(model=ctx.target_model or ctx.model, effort=ctx.effort,
                       conversation=ctx.conversation_id, print_timeout_s=snap.timeout_s)
        return AgyStreamJsonDriver(snap.resident).build_argv([self.launcher_path], options)

    def stage_workspace_images(self, ctx: TurnContext, turn_id: str) -> Path | None:
        """Готовит изображения согласно текущему снимку для отдельного вызова."""
        return self._stage_images(ctx, turn_id, self._config_resolver.snapshot())

    # fmt: on
    def _stage_images(self, ctx: TurnContext, turn_id: str, snap: AgyConfigSnapshot) -> Path | None:  # fmt: skip
        """Создаёт приватный staging без доверия именам файлов клиента."""
        if not ctx.images or not snap.image_fallback_enabled:
            return None
        if turn_id in ("", ".", "..") or Path(turn_id).name != turn_id:
            raise BackendProtocolError("invalid_turn_id")
        img_dir = self._state.namespace_dir / "img" / f"img-{turn_id}"
        img_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if img_dir.parent.is_symlink():
            raise BackendProtocolError("unsafe_image_namespace")
        img_dir.mkdir(mode=0o700)
        self._state.hygiene_images.active_img_dirs.add(str(img_dir))
        try:
            for index, image in enumerate(ctx.images):
                path = img_dir / _staged_image_name(getattr(image, "name", ""), index)
                while path.exists():
                    path = img_dir / f"image-{index}-{path.name}"
                with path.open("xb") as output:
                    _ = output.write(image.data)
                path.chmod(0o600)
        except BaseException:
            self.cleanup_staged_images(img_dir)
            raise
        return img_dir

    def cleanup_staged_images(self, img_dir: Path | None) -> None:
        """Удаляет только каталог, зарегистрированный этим экземпляром."""
        active = self._state.hygiene_images.active_img_dirs
        if img_dir is not None and str(img_dir) in active:
            shutil.rmtree(img_dir, ignore_errors=True)
            active.discard(str(img_dir))

    # fmt: off
    def execute_turn(self, ctx: TurnContext, sse_writer: StreamSink | None) -> TurnResult:
        """Фиксирует конфигурацию и освобождает ресурсы при любом исходе."""
        snap, turn_id = self._config_resolver.snapshot(), uuid.uuid4().hex
        if not self._state.admission.try_admit(turn_id, snap.max_concurrent):
            raise BackendUnavailable("agy_draining_or_overloaded")
        img_dir: Path | None = None
        try:
            img_dir, prompt = self._stage_images(ctx, turn_id, snap), ctx.prompt
            if img_dir is not None:
                paths = "\n".join(str(p) for p in sorted(img_dir.iterdir()))
                prompt += f"\n\nOpen the attached image file(s) using these exact absolute paths:\n{paths}"
            plan = self._build_delivery_plan(prompt, ctx, snap)
            base_env = self.prepare_child_env(os.environ, ctx.fwd_env)
            zc_on = bool(getattr(snap, "zero_canon_enabled", False))
            isolation = prepare_agy_turn_isolation(ctx, base_env, zc_on, source_env=os.environ)
            with isolation as iso, contextlib.ExitStack() as scope:
                cwd = iso.cwd if iso.is_zero_canon else (str(img_dir) if img_dir else ctx.cwd or None)
                launch = AgyLaunch(snap, plan, iso, cwd)
                scope.callback(self._directory.reset, self._directory.set(_eligible_dir(ctx, launch)))
                request = ResumeRequest(ctx, prompt, str(cwd or ""), iso.is_zero_canon)
                result = self._resume.run(request, lambda attempt: self._run_attempt(attempt, launch, sse_writer))
                return replace(result, zero_canon_clean_home=iso.zero_canon_clean_home)
        except OSError as exc:
            raise BackendUnavailable("agy_spawn_or_io_failed") from exc
        finally:
            self.cleanup_staged_images(img_dir)
            self._state.admission.release_turn(turn_id)

    def _run_attempt(self, attempt: ResumeAttempt, launch: AgyLaunch, sse_writer: StreamSink | None) -> TurnResult:
        ctx, snap, p = attempt.ctx, launch.snap, subprocess.PIPE
        plan = self._build_delivery_plan(attempt.prompt, ctx, snap) if attempt.is_resume else launch.plan
        directory = self._directory.get()
        delivery = _Delivery(attempt, snap, sse_writer, directory) if directory else None
        with contextlib.ExitStack() as cleanup:
            try:
                if delivery:
                    delivery.prepare(self._cid_binder, self._clock, plan, self._resume)
                process = self._resume.run_spawn(lambda: self._spawn_fn(
                    apply_agy_zero_canon_argv(self.build_command(ctx, snap), launch.iso.extra_cli_flags), stdin=p, stdout=p,
                    stderr=subprocess.DEVNULL, start_new_session=True,
                    env=apply_agy_egress_env(launch.iso.env, source_env=os.environ), cwd=launch.cwd),
                    self._state.supervisor_lossless.supervisor_pgids.add, is_replay=attempt._is_replay)
                cleanup.callback(self._release_process, process, snap)
                delivery = delivery or _Delivery(attempt, snap, sse_writer, None)
                return attempt.settle(process, self._deliver_framed(process, delivery, plan))
            except BaseException:
                if delivery:
                    delivery.stream.cancel_hard("attempt_failed")
                raise
            finally:
                if delivery and delivery.runner:
                    self._join(delivery.runner)

    def _join(self, runner: AgyReasoningRunner) -> None:
        while not runner.stop_and_drain(allow_final_drain=False):
            runner.cancel("join_timeout")
        metrics = runner.metrics()
        with self._metrics_lock:
            self._sqlite_breaker_open = metrics.breaker_state == "open"
            self._sqlite_drain_deadline_count += metrics.drain_deadline_hits

    def _build_delivery_plan(self, prompt: str, ctx: TurnContext, snap: AgyConfigSnapshot) -> TurnFramePlan:
        """Строит план кадров ДО спавна: переполнение даёт 413 без лишнего процесса."""
        try:
            return build_cold_turn_frames(prompt, single_frame_encoder=AgyStreamJsonDriver(snap.resident).encode_turn,
                limits=snap.lossless, framing_enabled=snap.chunk_framing_enabled, tool_emulation=ctx.emulate_tools)
        except ChunkLimitExceededError as exc:
            # RATCHET-CTX-OVERFLOW-001: единственный эмиттер фасада, без текста промпта.
            raise build_context_overflow_request_error(
                detail=f"resident prompt exceeds lossless max_chunks ({exc.max_chunks}) capacity",
                prompt_raw=prompt.encode("utf-8"), reason="lossless_max_chunks_exceeded") from exc

    # fmt: on
    def _deliver_framed(self, process: subprocess.Popen[bytes], delivery: _Delivery, plan: TurnFramePlan) -> TurnResult:  # fmt: skip
        """Пишет кадры по одному, дожидаясь ACK каждого synthetic-кадра.

        Interleaved-доставка исключает pipe-дедлок: следующий кадр не пишется, пока не прочитано
        подтверждение предыдущего, поэтому stdout CLI дренируется непрерывно и не может переполнить буфер пайпа."""
        if process.stdin is None:
            raise BackendProtocolError("agy_missing_stdin")
        gate = SyntheticAckGate(plan.synthetic_count)
        lines = delivery.guarded(self._lines(process, delivery), plan.synthetic_count)
        for index, frame in enumerate(plan.frames):
            if index and index == plan.synthetic_count:
                delivery.post_ack()
            _ = process.stdin.write(frame)
            process.stdin.flush()
            if index < plan.synthetic_count:
                gate = self._await_ack(lines, gate, delivery.driver)
        process.stdin.close()
        if delivery.runner and delivery.cid:
            delivery.runner.start()
        return self._consume(delivery, gate, lines)

    def _await_ack(self, lines: Iterator[str], gate: SyntheticAckGate, driver: AgyStreamJsonDriver) -> SyntheticAckGate:  # fmt: skip
        """Поглощает события фазы ACK до подтверждения одного synthetic-кадра.

        EOF или ошибка до ACK — протокольный отказ хода (fail-closed): финальный
        результат никогда не выдаётся молча проглоченным как чужое ACK."""
        for chunk in filter(None, map(driver.decode_line, lines)):
            action = gate.feed(chunk.is_terminal, chunk.error is not None)
            if action is AckAction.SUPPRESS_DELTA:
                continue
            if action is AckAction.ACK_ERROR:
                raise BackendProtocolError("agy_stream_error")
            if action is AckAction.ACK_CONSUMED:
                return gate.consume_ack()
            raise BackendProtocolError("agy_ack_phase_unexpected_event")
        raise BackendProtocolError("agy_ack_phase_eof")

    def _lines(self, process: subprocess.Popen[bytes], delivery: _Delivery) -> Iterator[str]:  # fmt: skip
        """Читает NDJSON со скользящим окном полезной активности."""
        if process.stdout is None:
            raise BackendProtocolError("agy_missing_stdout")
        start, snap = self._clock(), delivery.snap
        safety, buffer = start + snap.ext_max_timeout_s, b""
        delivery.extend(start + snap.first_token_timeout_s)
        size = max(1, int(os.getenv("AGY_STREAM_READ_BYTES", io.DEFAULT_BUFFER_SIZE)))
        while True:
            with delivery.lock:
                remaining = min(delivery.deadline, safety) - self._clock()
            if remaining <= 0:
                raise BackendProtocolError("agy_stream_timeout")
            if not select.select([process.stdout], [], [], remaining)[0]:
                continue  # SQLite мог продлить окно во время select.
            data = os.read(process.stdout.fileno(), size)
            if not data:
                yield from filter(str.strip, (buffer.decode("utf-8"),))
                return
            *lines, buffer = (buffer + data).split(b"\n")
            for line in lines:
                text = line.decode("utf-8")
                chunk = delivery.driver.decode_line(text)
                if chunk and any((chunk.text, chunk.reasoning, chunk.tool_calls)):
                    delivery.extend(self._clock() + delivery.snap.ext_idle_timeout_s)
                yield text

    def _consume(self, target: _Delivery | tuple[TurnContext, StreamSink | None], *rest: object) -> TurnResult:  # fmt: skip
        """Принимает финальный ответ только после всех ACK. EOF до терминала — отказ.

        Аргументы: (delivery, gate, lines) или ((ctx, writer), snap, gate, lines, driver).
        В agy-stream-json терминал повторяет ответ после дельт: ядро снимает дубль (инцидент dsh-agy-content-leak)."""
        if isinstance(target, _Delivery):
            gate, lines = cast("tuple[SyntheticAckGate, Iterator[str]]", rest)
            stream, snap, driver = target.stream, target.snap, target.driver
        else:
            snap, gate, lines, driver = cast("tuple[AgyConfigSnapshot, SyntheticAckGate, Iterator[str], AgyStreamJsonDriver]", rest)  # fmt: skip
            stream = _TurnStream(*target)
        if gate.pending_acks > 0:
            raise BackendProtocolError("agy_ack_gate_not_exhausted")
        try:
            return self._pump(stream, snap, lines, driver)
        except LiveParserError as exc:
            # strict_live отклонил битый вызов инструмента: сырой текст клиенту не уходит.
            stream.cancel_hard("live_invalidated")
            return TurnResult(state="live_invalidated", rc=1, err=str(exc)[:500], events=(), usage=stream.usage)  # fmt: skip

    def _pump(self, stream: _TurnStream, snap: AgyConfigSnapshot, lines: Iterator[str], driver: AgyStreamJsonDriver) -> TurnResult:  # fmt: skip
        """Читает кадры до терминала или отсечки по лимиту вызовов."""
        reconciler = TerminalTextReconciler(enabled=should_reconcile_protocol(self._driver_protocol(driver)))  # fmt: skip
        cap, calls = snap.max_tool_calls if snap.tool_call_cap_cutoff_enabled else 0, 0
        for decoded in filter(None, map(driver.decode_line, lines)):
            chunk = reconciler.apply(decoded)
            if chunk.error:
                raise BackendProtocolError("agy_stream_error")
            if cap > 0:
                chunk.tool_calls = chunk.tool_calls[: max(0, cap - calls)]
            calls += len(chunk.tool_calls)
            stream.delta("content", chunk.text)
            stream.delta("reasoning_content", chunk.reasoning)
            stream.tool_calls(chunk.tool_calls)
            stream.observe_usage(chunk.usage)
            if cap > 0 and calls >= cap:
                return replace(stream.result(), state="tool_calls")
            if chunk.is_terminal:
                return stream.result()
        raise BackendProtocolError("agy_missing_terminal")

    @staticmethod
    def _driver_protocol(driver: AgyStreamJsonDriver) -> str | None:
        """Протокол драйвера для allowlist терминальной реконсиляции (паритет с resident-лейном)."""
        proto = getattr(driver, "protocol", None)
        if not isinstance(proto, str):
            proto = getattr(getattr(driver, "capabilities", None), "protocol_name", None)  # fmt: skip
        return proto if isinstance(proto, str) else None

    @staticmethod
    def _terminate_group(pgid: int, sig: signal.Signals = signal.SIGTERM) -> None:
        """Сигнализирует только группе собственного дочернего процесса."""
        with contextlib.suppress(OSError):
            os.killpg(pgid, sig)

    def _release_process(self, process: subprocess.Popen[bytes], snap: AgyConfigSnapshot) -> None:  # fmt: skip
        """Завершает процесс, закрывает каналы и освобождает регистрацию."""
        try:
            self._terminate_group(process.pid)
            try:
                _ = process.wait(timeout=snap.keepalive_s)
            except subprocess.TimeoutExpired:
                self._terminate_group(process.pid, signal.SIGKILL)
                _ = process.wait()
        finally:
            self._state.supervisor_lossless.supervisor_pgids.discard(process.pid)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()

    def begin_drain(self) -> tuple[int, int]:
        """Атомарно запрещает новые ходы без ожидания активных."""
        self._resume.begin_drain()
        return self._state.admission.begin_drain()

    def active_count(self) -> int:
        """Возвращает счётчик без обхода коллекций."""
        return self._state.admission.active_count

    def health_snapshot(self, *, draining: bool) -> dict[str, object]:
        """Возвращает golden-снимок `:9887` из кэша состояния и политики без I/O БД."""
        if draining:
            return {"ok": False, "draining": True, "active": self.active_count()}
        active, st, snap = self.active_count(), self.state, self.config_resolver.snapshot()  # fmt: skip
        path = getattr(snap, "dynamic_config_path", None)
        enabled = path and evaluate_sqlite_reasoning_policy(config_path=path).enabled
        with self._metrics_lock:
            opened, hits = self._sqlite_breaker_open, self._sqlite_drain_deadline_count
        return {
            "ok": True, "active": active, "slots_active": active, "queued": 0, "agy_binary_sha256": "", "docker_slot": "",
            "agy_home": str(st.namespace_dir), "boot_ts": self._boot[0], "uptime_s": int(self._clock() - self._boot[1]),
            "git_head_sha": "", "transport": "agy-stream-json", "last_turn_resolved": "", "model": "", "native_tools": False, "tool_emulation": True, "tool_translation": True,
            "hot_sessions": len(st.sessions.sessions), "max_concurrent": snap.max_concurrent, "max_tool_calls": snap.max_tool_calls,
            "flags_snapshot": {"zero_canon_enabled": snap.zero_canon_enabled, "revision": snap.revision},
            "resilience_flags": {"cutoff": snap.tool_call_cap_cutoff_enabled}, "hygiene_health": {"runs": st.hygiene_images.hygiene_runs},
            "image_fallback": {"enabled": snap.image_fallback_enabled}, "images": snap.image_fallback_enabled,
            "image_input_mode": "fallback" if snap.image_fallback_enabled else "off", "lossless_timeouts": {"max_s": snap.ext_max_timeout_s},
            "stream_deadlines": {"first_token_s": snap.first_token_timeout_s, "idle_s": snap.ext_idle_timeout_s, "safety_cap_s": snap.ext_max_timeout_s},
            "sqlite_breaker_state": "open" if opened else "closed", "sqlite_divergence_count": 0, "sqlite_drain_deadline_count": hits,
            "sqlite_reasoning_mode": "off" if not enabled else "breaker_open" if opened else "live",
        }  # fmt: skip

    def shutdown(self) -> None:
        """Завершает собственные группы и освобождает namespace."""
        self._resume.close()
        _ = self.begin_drain()
        for pgid in tuple(self._state.supervisor_lossless.supervisor_pgids):
            self._terminate_group(pgid)
        for path in tuple(self._state.hygiene_images.active_img_dirs):
            self.cleanup_staged_images(Path(path))
        self._state.close()
