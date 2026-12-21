"""Изолированный stdio-рантайм AGY без HTTP и состояния legacy-моста."""

from __future__ import annotations

import contextlib
import os
import io
import json
import select
import shutil
import signal
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from adapters.agy_config import AgyConfigResolver, AgyConfigSnapshot
from adapters.agy_state import AgyAdapterState
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from core.backend_adapter import (
    BackendProtocolError, BackendUnavailable, StreamSink, TurnContext, TurnResult, Usage,
)
from core.context_overflow_wire import build_context_overflow_request_error
from core.lossless_chunker import ChunkLimitExceededError
from core.lossless_turn_delivery import AckAction, SyntheticAckGate, TurnFramePlan, build_cold_turn_frames
from core.stdio_resident.terminal_reconcile import TerminalTextReconciler, should_reconcile_protocol

__all__ = ("AgyTurnPolicy", "AgyRuntime")


@dataclass(frozen=True, slots=True)
class AgyTurnPolicy:
    """Единая неизменяемая политика одного хода."""

    max_tool_calls: int
    tool_call_cap_cutoff_enabled: bool
    image_fallback_enabled: bool
    zero_canon_enabled: bool
    config_revision: int


class AgyRuntime:
    """Владеет только процессами и ресурсами собственного namespace."""

    def __init__(
        self, state: AgyAdapterState, config_resolver: AgyConfigResolver, *,
        launcher_path: str = "", spawn_fn: Callable[..., subprocess.Popen[bytes]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._state: AgyAdapterState = state
        self._config_resolver: AgyConfigResolver = config_resolver
        self.launcher_path: str = launcher_path or "agy"
        self.has_injected_spawn: bool = spawn_fn is not None
        self._spawn_fn: Callable[..., subprocess.Popen[bytes]] = spawn_fn or subprocess.Popen
        self._clock: Callable[[], float] = clock or time.monotonic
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
                path = img_dir / f"image-{index}"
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
        process: subprocess.Popen[bytes] | None = None
        try:
            img_dir = self._stage_images(ctx, turn_id, snap)
            prompt = ctx.prompt
            if img_dir is not None:
                prompt += "\n\n" + "\n".join(str(p) for p in sorted(img_dir.iterdir()))
            plan = self._build_delivery_plan(prompt, ctx, snap)
            process = self._spawn_fn(
                self.build_command(ctx, snap), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env=self.prepare_child_env(os.environ, ctx.fwd_env),
                cwd=ctx.cwd or None, start_new_session=True,
            )
            self._state.supervisor_lossless.supervisor_pgids.add(process.pid)
            return self._deliver_framed(process, (ctx, sse_writer), snap, plan)
        except OSError as exc:
            raise BackendUnavailable("agy_spawn_or_io_failed") from exc
        finally:
            try:
                if process is not None:
                    self._release_process(process, snap)
            finally:
                self.cleanup_staged_images(img_dir)
                self._state.admission.release_turn(turn_id)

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
        snap: AgyConfigSnapshot, plan: TurnFramePlan,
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
        ctx, writer = delivery
        reconciler = TerminalTextReconciler(
            enabled=should_reconcile_protocol(self._driver_protocol(driver))
        )
        texts: list[str] = []
        thoughts: list[str] = []
        usage, calls = Usage(), 0
        for line in lines:
            decoded = driver.decode_line(line)
            if decoded is None:
                continue
            chunk = reconciler.apply(decoded)
            if chunk.error:
                raise BackendProtocolError("agy_stream_error")
            if snap.tool_call_cap_cutoff_enabled and snap.max_tool_calls > 0:
                chunk.tool_calls = chunk.tool_calls[:max(0, snap.max_tool_calls - calls)]
            calls += len(chunk.tool_calls)
            self._append_delta(texts, delivery, "content", chunk.text)
            self._append_delta(thoughts, delivery, "reasoning_content", chunk.reasoning)
            if chunk.tool_calls:
                self._deliver(ctx, writer, "tool_calls", json.dumps(chunk.tool_calls))
            if chunk.usage is not None:
                usage = Usage(chunk.usage.input_tokens or 0, chunk.usage.output_tokens or 0,
                              chunk.usage.cache_read_tokens, chunk.usage.cache_creation_tokens)
            if snap.tool_call_cap_cutoff_enabled and snap.max_tool_calls > 0 and calls >= snap.max_tool_calls:
                return TurnResult(state="tool_calls", text="".join(texts), reasoning="".join(thoughts), usage=usage)
            if chunk.is_terminal:
                return TurnResult(text="".join(texts), reasoning="".join(thoughts), usage=usage)
        raise BackendProtocolError("agy_missing_terminal")

    @staticmethod
    def _driver_protocol(driver: AgyStreamJsonDriver) -> str | None:
        """Протокол драйвера для allowlist терминальной реконсиляции (паритет с resident-лейном)."""
        proto = getattr(driver, "protocol", None)
        if not isinstance(proto, str):
            proto = getattr(getattr(driver, "capabilities", None), "protocol_name", None)
        return proto if isinstance(proto, str) else None

    @staticmethod
    def _append_delta(
        target: list[str], delivery: tuple[TurnContext, StreamSink | None], kind: str, value: str,
    ) -> None:
        """Сохраняет и передаёт непустую текстовую дельту."""
        if value:
            target.append(value)
            AgyRuntime._deliver(*delivery, kind, value)

    @staticmethod
    def _deliver(ctx: TurnContext, writer: StreamSink | None, kind: str, value: str) -> None:
        """Сохраняет обратную связь доставки и уведомления об активности."""
        if ctx.on_activity is not None:
            ctx.on_activity(kind)
        if writer is not None and not writer(kind, value):
            raise BackendProtocolError("client_disconnected")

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
        _ = self.begin_drain()
        for pgid in tuple(self._state.supervisor_lossless.supervisor_pgids):
            self._terminate_group(pgid)
        for path in tuple(self._state.hygiene_images.active_img_dirs):
            self.cleanup_staged_images(Path(path))
        self._state.close()
