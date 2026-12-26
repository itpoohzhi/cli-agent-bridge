"""Изолированный stdio-рантайм AGY без HTTP и состояния legacy-моста."""

from __future__ import annotations

import contextlib
import os
import io
import select
from adapters.agy_image_names import staged_image_name as _staged_image_name
from adapters.agy_resume_guard import ResumeLineGuard
from adapters.agy_turn_resume import AgyLaunch, AgyTurnResume, ResumeAttempt, ResumeRequest
import shutil
import signal
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast, final

from adapters.agy_config import AgyConfigResolver, AgyConfigSnapshot
from adapters.agy_live_bridge import build_agy_live_bridge, get_default_flag_store
from adapters.agy_state import AgyAdapterState
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from core.agy_clean_home import apply_agy_zero_canon_argv, prepare_agy_turn_isolation
from core.agy_egress_env import apply_agy_egress_env
from core.backend_adapter import BackendProtocolError, BackendUnavailable, StreamSink, TurnContext, TurnResult, Usage
from core.backend_routing_models import TurnEvent
from core.context_overflow_wire import build_context_overflow_request_error
from core.lossless_chunker import ChunkLimitExceededError
from core.lossless_turn_delivery import AckAction, SyntheticAckGate, TurnFramePlan, build_cold_turn_frames
from core.stdio_resident.terminal_reconcile import TerminalTextReconciler, should_reconcile_protocol
from core.tool_emulation import LiveParserError
from core.turn_usage import UsageUpdate
from core.turn_usage_accumulator import UsageAccumulator
from core.turn_usage_result import make_turn_result, turn_usage_to_legacy

__all__ = ("AgyTurnPolicy", "AgyRuntime")


@dataclass(frozen=True, slots=True)
class AgyTurnPolicy:
    """Единая неизменяемая политика одного хода."""

    max_tool_calls: int
    tool_call_cap_cutoff_enabled: bool
    image_fallback_enabled: bool
    zero_canon_enabled: bool
    config_revision: int


@final
class _TurnStream:
    """Дельты одного хода: при эмуляции через LiveToolStreamBridge, иначе напрямую."""

    def __init__(self, ctx: TurnContext, writer: StreamSink | None) -> None:
        self._ctx: TurnContext = ctx
        self._writer: StreamSink | None = writer
        self._texts: list[str] = []
        self._thoughts: list[str] = []
        self.usage: Usage = Usage()
        self._usage_accumulator: UsageAccumulator = UsageAccumulator()
        self._bridge = build_agy_live_bridge(
            emulate_tools=True, sse_writer=self._forward,
            tool_schemas=ctx.tool_schemas, tool_choice=getattr(ctx, "tool_choice", None),
        ) if ctx.emulate_tools else None

    def _forward(self, kind: str, value: str) -> bool:
        """Единственный выход к клиенту; отказ доставки прерывает ход."""
        lane = "reasoning_content" if kind == "reasoning" else kind
        if self._writer is not None and not self._writer(lane, value):
            raise BackendProtocolError("client_disconnected")
        return True

    def _notify(self, kind: str) -> None:
        if self._ctx.on_activity is not None:
            self._ctx.on_activity(kind)

    def delta(self, kind: str, value: str) -> None:
        """Сохраняет и передаёт непустую текстовую дельту."""
        if not value:
            return
        (self._texts if kind == "content" else self._thoughts).append(value)
        self._notify(kind)
        if self._bridge is None:
            _ = self._forward(kind, value)
        else:
            _ = self._bridge.on_sse_event("content" if kind == "content" else "reasoning", value)

    def tool_calls(self, calls: Sequence[object]) -> None:
        """Структурные вызовы не пишутся в SSE: сервер отправил бы их в reasoning_content."""
        if not calls:
            return
        self._notify("tool_calls")
        if self._bridge is not None:
            self._bridge.on_delta_tool_calls(cast("Sequence[Mapping[str, object]]", calls))

    def observe_usage(self, update: UsageUpdate | None) -> None:
        """Берёт последний валидный снимок хода; накопленный счётчик сессии отклоняется."""
        turn_usage = self._usage_accumulator.observe(update)
        if turn_usage is not None:
            self.usage = turn_usage_to_legacy(turn_usage)

    def result(self) -> TurnResult:
        """Собирает результат с events, совпадающими с уже отданным live-потоком."""
        if self._bridge is not None:
            # raw_text не передаётся: fallback вернул бы клиенту подавленную разметку вызова.
            final_result = self._bridge.finalize()
            return make_turn_result(
                final_result.text, final_result.reasoning, self._usage_accumulator.current,
                tool_calls=final_result.tool_calls, events=final_result.events,
            )
        text, reasoning = "".join(self._texts), "".join(self._thoughts)
        events: list[TurnEvent] = []
        if reasoning:
            events.append(TurnEvent("reasoning", reasoning))
        if text:
            events.append(TurnEvent("content", text))
        return make_turn_result(
            text, reasoning, self._usage_accumulator.current, events=tuple(events),
        )


class AgyRuntime:
    """Владеет только процессами и ресурсами собственного namespace."""

    def __init__(
        self, state: AgyAdapterState, config_resolver: AgyConfigResolver, *,
        launcher_path: str = "", spawn_fn: Callable[..., subprocess.Popen[bytes]] | None = None,
        clock: Callable[[], float] | None = None, resume: AgyTurnResume | None = None,
    ) -> None:
        self._state: AgyAdapterState = state
        self._config_resolver: AgyConfigResolver = config_resolver
        self.launcher_path: str = launcher_path or "agy"
        self.has_injected_spawn: bool = spawn_fn is not None
        self._spawn_fn: Callable[..., subprocess.Popen[bytes]] = spawn_fn or subprocess.Popen
        self._clock: Callable[[], float] = clock or time.monotonic
        self._resume: AgyTurnResume = (
            resume if resume is not None else AgyTurnResume(flag_store=get_default_flag_store(), owns_flag_store=False)
        )
        self._boot: tuple[float, float] = (time.time(), self._clock())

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
        return AgyTurnPolicy(
            snap.max_tool_calls, snap.tool_call_cap_cutoff_enabled,
            snap.image_fallback_enabled, snap.zero_canon_enabled, snap.revision,
        )

    def prepare_child_env(
        self, base_env: Mapping[str, str], extra_env: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        """Санитизирует окружение после наложения всех дополнений."""
        return self._config_resolver.scrubbed_child_env({**base_env, **(extra_env or {})})

    def build_command(self, ctx: TurnContext, snap: AgyConfigSnapshot) -> list[str]:
        """Делегирует транспортные флаги каноническому драйверу."""
        options: dict[str, object] = {
            "model": ctx.target_model or ctx.model, "effort": ctx.effort,
            "conversation": ctx.conversation_id, "print_timeout_s": snap.timeout_s,
        }
        return AgyStreamJsonDriver(snap.resident).build_argv([self.launcher_path], options)

    def stage_workspace_images(self, ctx: TurnContext, turn_id: str) -> Path | None:
        """Готовит изображения согласно текущему снимку для отдельного вызова."""
        return self._stage_images(ctx, turn_id, self._config_resolver.snapshot())

    def _stage_images(
        self, ctx: TurnContext, turn_id: str, snap: AgyConfigSnapshot,
    ) -> Path | None:
        """Создаёт приватный staging без доверия именам файлов клиента."""
        if not ctx.images or not snap.image_fallback_enabled:
            return None
        if not turn_id or Path(turn_id).name != turn_id or turn_id in (".", ".."):
            raise BackendProtocolError("invalid_turn_id")
        root = self._state.namespace_dir / "img"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink():
            raise BackendProtocolError("unsafe_image_namespace")
        img_dir = root / f"img-{turn_id}"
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

    def execute_turn(self, ctx: TurnContext, sse_writer: StreamSink | None) -> TurnResult:
        """Фиксирует конфигурацию и освобождает ресурсы при любом исходе."""
        snap = self._config_resolver.snapshot()
        turn_id = uuid.uuid4().hex
        if not self._state.admission.try_admit(turn_id, snap.max_concurrent):
            raise BackendUnavailable("agy_draining_or_overloaded")
        img_dir: Path | None = None
        try:
            img_dir = self._stage_images(ctx, turn_id, snap)
            prompt = ctx.prompt
            if img_dir is not None:
                paths = "\n".join(str(p) for p in sorted(img_dir.iterdir()))
                prompt += f"\n\nOpen the attached image file(s) using these exact absolute paths:\n{paths}"
            plan = self._build_delivery_plan(prompt, ctx, snap)
            base_env = self.prepare_child_env(os.environ, ctx.fwd_env)
            zc_on = bool(getattr(snap, "zero_canon_enabled", False))
            with prepare_agy_turn_isolation(ctx, base_env, zc_on, source_env=os.environ) as iso:
                cwd = iso.cwd if iso.is_zero_canon else (str(img_dir) if img_dir else ctx.cwd or None)
                launch = AgyLaunch(snap, plan, iso, cwd)
                result = self._resume.run(
                    ResumeRequest(ctx, prompt, str(cwd or ""), iso.is_zero_canon),
                    lambda attempt: self._run_attempt(attempt, launch, sse_writer))
                return replace(result, zero_canon_clean_home=iso.zero_canon_clean_home)
        except OSError as exc:
            raise BackendUnavailable("agy_spawn_or_io_failed") from exc
        finally:
            self.cleanup_staged_images(img_dir)
            self._state.admission.release_turn(turn_id)

    def _run_attempt(self, attempt: ResumeAttempt, launch: AgyLaunch, sse_writer: StreamSink | None) -> TurnResult:
        ctx, snap, p = attempt.ctx, launch.snap, subprocess.PIPE
        plan = self._build_delivery_plan(attempt.prompt, ctx, snap) if attempt.is_resume else launch.plan
        process = self._resume.run_spawn(lambda: self._spawn_fn(
            apply_agy_zero_canon_argv(self.build_command(ctx, snap), launch.iso.extra_cli_flags), stdin=p, stdout=p,
            stderr=subprocess.DEVNULL, start_new_session=True,
            env=apply_agy_egress_env(launch.iso.env, source_env=os.environ), cwd=launch.cwd),
            self._state.supervisor_lossless.supervisor_pgids.add, is_replay=attempt._is_replay)
        try:
            return attempt.settle(process, self._deliver_framed(process, (ctx, sse_writer), snap, plan, attempt.guard))
        finally:
            self._release_process(process, snap)

    def _build_delivery_plan(
        self, prompt: str, ctx: TurnContext, snap: AgyConfigSnapshot,
    ) -> TurnFramePlan:
        """Строит план кадров ДО спавна: переполнение даёт 413 без лишнего процесса."""
        try:
            return build_cold_turn_frames(
                prompt,
                single_frame_encoder=AgyStreamJsonDriver(snap.resident).encode_turn,
                limits=snap.lossless,
                framing_enabled=snap.chunk_framing_enabled,
                tool_emulation=ctx.emulate_tools,
            )
        except ChunkLimitExceededError as exc:
            # RATCHET-CTX-OVERFLOW-001: единственный эмиттер фасада, без текста промпта.
            raise build_context_overflow_request_error(
                detail=(
                    f"resident prompt exceeds lossless max_chunks "
                    f"({exc.max_chunks}) capacity"
                ),
                prompt_raw=prompt.encode("utf-8"),
                reason="lossless_max_chunks_exceeded",
            ) from exc

    def _deliver_framed(
        self, process: subprocess.Popen[bytes], delivery: tuple[TurnContext, StreamSink | None],
        snap: AgyConfigSnapshot, plan: TurnFramePlan, guard: ResumeLineGuard | None = None,
    ) -> TurnResult:
        """Пишет кадры по одному, дожидаясь ACK каждого synthetic-кадра.

        Interleaved-доставка исключает pipe-дедлок: следующий кадр не пишется,
        пока не прочитано подтверждение предыдущего, поэтому stdout CLI
        дренируется непрерывно и не может переполнить буфер пайпа.
        """
        if process.stdin is None:
            raise BackendProtocolError("agy_missing_stdin")
        driver = AgyStreamJsonDriver(snap.resident)
        gate = SyntheticAckGate(plan.synthetic_count)
        lines = self._lines(process, snap)
        if guard is not None:
            lines = guard.wrap(lines)
        for index, frame in enumerate(plan.frames):
            _ = process.stdin.write(frame)
            process.stdin.flush()
            if index + 1 == plan.chunk_count:
                process.stdin.close()
            elif plan.synthetic_count:
                gate = self._await_ack(lines, gate, driver)
        return self._consume(delivery, snap, gate, lines, driver)

    def _await_ack(
        self, lines: Iterator[str], gate: SyntheticAckGate, driver: AgyStreamJsonDriver,
    ) -> SyntheticAckGate:
        """Поглощает события фазы ACK до подтверждения одного synthetic-кадра.

        EOF или ошибка до ACK — протокольный отказ хода (fail-closed): финальный
        результат никогда не выдаётся молча проглоченным как чужое ACK.
        """
        for line in lines:
            chunk = driver.decode_line(line)
            if chunk is None:
                continue
            action = gate.feed(chunk.is_terminal, chunk.error is not None)
            if action is AckAction.SUPPRESS_DELTA:
                continue
            if action is AckAction.ACK_ERROR:
                raise BackendProtocolError("agy_stream_error")
            if action is AckAction.ACK_CONSUMED:
                return gate.consume_ack()
            raise BackendProtocolError("agy_ack_phase_unexpected_event")
        raise BackendProtocolError("agy_ack_phase_eof")

    def _lines(
        self, process: subprocess.Popen[bytes], snap: AgyConfigSnapshot,
    ) -> Iterator[str]:
        """Читает NDJSON со скользящим окном полезной активности."""
        if process.stdout is None:
            raise BackendProtocolError("agy_missing_stdout")
        started = self._clock()
        deadline, safety = started + snap.first_token_timeout_s, started + snap.ext_max_timeout_s
        buffer = b""
        read_size = max(1, int(os.environ.get("AGY_STREAM_READ_BYTES", io.DEFAULT_BUFFER_SIZE)))
        driver = AgyStreamJsonDriver(snap.resident)
        while True:
            remaining = min(deadline, safety) - self._clock()
            if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                raise BackendProtocolError("agy_stream_timeout")
            data = os.read(process.stdout.fileno(), read_size)
            if not data:
                if buffer.strip():
                    yield buffer.decode("utf-8")
                return
            buffer += data
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                text = line.decode("utf-8")
                chunk = driver.decode_line(text)
                if chunk is not None and (chunk.text or chunk.reasoning or chunk.tool_calls):
                    deadline = self._clock() + snap.ext_idle_timeout_s
                yield text

    def _consume(
        self, delivery: tuple[TurnContext, StreamSink | None], snap: AgyConfigSnapshot,
        gate: SyntheticAckGate, lines: Iterator[str], driver: AgyStreamJsonDriver,
    ) -> TurnResult:
        """Переводит нормализованные кадры драйвера в контракт результата.

        Терминальная фаза: гейт обязан быть исчерпан (0 pending ACK), любой
        терминал без него — протокольный отказ; EOF до терминала — отказ.
        Протоколы с progressive-дельтами (agy-stream-json) шлют terminal-кадр
        с полным ответом: core-реконсилятор снимает дубль, чтобы контент
        уходил клиенту ровно один раз (инцидент dsh-agy-content-leak).
        """
        if gate.pending_acks > 0:
            raise BackendProtocolError("agy_ack_gate_not_exhausted")
        stream = _TurnStream(*delivery)
        try:
            return self._pump(stream, snap, lines, driver)
        except LiveParserError as exc:
            # strict_live отклонил битый вызов инструмента: сырой текст клиенту не уходит.
            return TurnResult(
                state="live_invalidated", rc=1, err=str(exc)[:500], events=(), usage=stream.usage,
            )

    def _pump(
        self, stream: _TurnStream, snap: AgyConfigSnapshot,
        lines: Iterator[str], driver: AgyStreamJsonDriver,
    ) -> TurnResult:
        """Читает кадры до терминала или отсечки по лимиту вызовов."""
        reconciler = TerminalTextReconciler(
            enabled=should_reconcile_protocol(self._driver_protocol(driver))
        )
        cap = snap.max_tool_calls if snap.tool_call_cap_cutoff_enabled else 0
        calls = 0
        for line in lines:
            decoded = driver.decode_line(line)
            if decoded is None:
                continue
            chunk = reconciler.apply(decoded)
            if chunk.error:
                raise BackendProtocolError("agy_stream_error")
            if cap > 0:
                chunk.tool_calls = chunk.tool_calls[:max(0, cap - calls)]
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
            proto = getattr(getattr(driver, "capabilities", None), "protocol_name", None)
        return proto if isinstance(proto, str) else None

    @staticmethod
    def _terminate_group(pgid: int, sig: signal.Signals = signal.SIGTERM) -> None:
        """Сигнализирует только группе собственного дочернего процесса."""
        with contextlib.suppress(OSError):
            os.killpg(pgid, sig)

    def _release_process(self, process: subprocess.Popen[bytes], snap: AgyConfigSnapshot) -> None:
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
                    try:
                        stream.close()
                    except OSError:
                        pass

    def begin_drain(self) -> tuple[int, int]:
        """Атомарно запрещает новые ходы без ожидания активных."""
        self._resume.begin_drain()
        return self._state.admission.begin_drain()

    def active_count(self) -> int:
        """Возвращает счётчик без обхода коллекций."""
        return self._state.admission.active_count

    def health_snapshot(self, *, draining: bool) -> dict[str, object]:
        """Возвращает golden-снимок `:9887` из кэша состояния: 0 I/O, O(1)."""
        if draining:
            return {"ok": False, "draining": True, "active": self.active_count()}
        snap, st, active = self._config_resolver.snapshot(), self._state, self.active_count()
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
            "sqlite_breaker_state": "closed", "sqlite_divergence_count": 0, "sqlite_drain_deadline_count": 0, "sqlite_reasoning_mode": "off",
        }

    def shutdown(self) -> None:
        """Завершает собственные группы и освобождает namespace."""
        self._resume.close()
        _ = self.begin_drain()
        for pgid in tuple(self._state.supervisor_lossless.supervisor_pgids):
            self._terminate_group(pgid)
        for path in tuple(self._state.hygiene_images.active_img_dirs):
            self.cleanup_staged_images(Path(path))
        self._state.close()
