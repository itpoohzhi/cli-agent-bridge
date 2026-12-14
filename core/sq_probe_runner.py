"""Isolated resident probes using a private adapter, pool, and ephemeral home."""
from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false, reportUninitializedInstanceVariable=false

from collections.abc import Generator, Iterator
from contextlib import closing
from dataclasses import replace
from functools import partial
from tempfile import TemporaryDirectory
from threading import Event
from typing import Any, cast, final, override
from uuid import uuid4

from adapters.stdio_resident_adapter import StdioResidentAdapter
from adapters.stdio_resident_delta import stream_assembled_deltas
from adapters.stdio_resident_runtime import ResidentTrustConfig
from core.backend_adapter import TurnContext
from core.exec_profile_resident import prepare_resident_chat, resident_chat_gate
from core.sq_probe_contract import (
    ProbeTarget,
    ProbeUnavailable,
    resolve_probe_effort,
    resolve_probe_model,
)
from core.stdio_resident.process_pool import ResidentProcessPool
from core.stdio_resident.probe_isolation_policy import (
    supports_isolated_probe,
    wrap_for_isolated_probe,
)
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.resident_runtime import ResidentBridgeRuntime
from core.stdio_resident.runtime_types import PreDispatchResidentError


@final
class _ProbeAdapter(StdioResidentAdapter):
    """Private adapter instance; no mutation or shutdown of the registry adapter."""

    def configure_probe(self, target: ProbeTarget, cancelled: Event) -> None:
        self._probe_target = target
        self._binding_cancelled = cancelled
        self._config = replace(
            self._config,
            max_slots=1,
            max_ephemeral_slots=1,
            turn_idle_timeout_s=target.deadline_s,
            turn_total_timeout_s=target.deadline_s,
            handshake_timeout_s=target.deadline_s,
            lease_wait_s=target.deadline_s,
            shutdown_timeout_s=target.cleanup_s,
            cancel_grace_s=target.cleanup_s,
            leave_timeout_s=target.cleanup_s,
            max_turn_output_bytes=target.response_max_bytes,
        )
        self._pool = ResidentProcessPool(self._config)
        self._driver = wrap_for_isolated_probe(self._driver)
        self._runtime = ResidentBridgeRuntime(self._pool, self._driver, self._config)
        self._options = {**self._options, "suppress_builtin_tools": True}

    @override
    def execute_chat(
        self,
        request: Any,
        *,
        trusted_owner_hash: Any = None,
        auth_owner_hash: Any = None,
        trusted_identity: Any = None,
        **_kwargs: Any,
    ) -> Iterator[dict[str, Any]]:
        target = self._probe_target
        target.check_cancelled()
        prepared = prepare_resident_chat(
            self,
            request,
            ResidentTrustConfig(
                trusted_owner_hash=trusted_owner_hash,
                require_auth=False,
                protocol=self._protocol,
            ),
        )
        # Invoke runtime directly: zero-canon isolation here cannot select an HTTP proxy.
        envelope = replace(
            prepared.envelope,
            secret=self._hmac_secret,
            review_profile="zero-canon",
            slot_profile="tools-suppressed",
        )
        options = self._probe_stream_options(prepared, envelope, target)
        stream = cast(
            Generator[DecodedChunk, None, None],
            self._runtime.execute_turn(envelope, options),
        )
        with resident_chat_gate(self, prepared), closing(stream) as chunks:
            yield from stream_assembled_deltas(chunks, usage_enabled=False)

    def _probe_stream_options(
        self, prepared: Any, envelope: Any, target: ProbeTarget
    ) -> Any:
        """Собирает options хода с zero-canon контекстом и обеими отменами."""
        context = {
            **prepared.extra_turn_context,
            "zero_canon": True,
            "ephemeral": True,
            "suppress_builtin_tools": True,
            "turn_idle_timeout_s": target.deadline_s,
            "turn_total_timeout_s": target.deadline_s,
            "first_progress_timeout_s": target.deadline_s,
            "safety_cap_s": target.deadline_s,
        }

        def alive() -> bool:
            """Проверяет отмену target и снятие binding probe."""
            return (
                not target.cancel_event.is_set()
                and not self._binding_cancelled.is_set()
            )

        return replace(
            prepared.options,
            argv_builder=partial(self._build_argv, envelope),
            extra_turn_context=context,
            cancel_event=target.cancel_event,
            max_output_bytes=target.response_max_bytes,
            keepalive=alive,
        )


def _check_probe_cancelled(target: ProbeTarget, binding_cancelled: Event) -> None:
    """Проверяет отмену target и снятие binding probe."""
    target.check_cancelled()
    if binding_cancelled.is_set():
        raise ProbeUnavailable("probe_binding_removed")


def _execute_probe_turn(
    probe: _ProbeAdapter,
    ctx: TurnContext,
    target: ProbeTarget,
    binding_cancelled: Event,
) -> tuple[int, str]:
    """Выполняет ход probe и проверяет отмену, завершённость и результат."""
    result = probe.execute_turn(ctx, None)
    _check_probe_cancelled(target, binding_cancelled)
    if result.state != "done" or result.rc != 0 or result.tool_calls:
        raise OSError("probe_turn_incomplete")
    if not (result.text.strip() or result.reasoning.strip()):
        raise OSError("probe_turn_empty")
    return 0, ""


@final
class IsolatedStdioProbeRunner:
    """Only drivers with isolation and explicit tool-suppression contracts qualify."""

    def __init__(self, adapter: Any) -> None:
        self.adapter = adapter
        self.cancel_event = Event()
        self.target: ProbeTarget | None = None

    def close(self) -> None:
        self.cancel_event.set()
        if target := self.target:
            target.cancel_event.set()

    def _probe_available(self, adapter: Any, target: ProbeTarget) -> bool:
        """Проверяет модель, ёмкость и isolation-контракт адаптера."""
        try:
            model = resolve_probe_model(adapter, target)
            _ = resolve_probe_effort(model)
            if adapter.kind != "stdio_resident" or not adapter.preflight_check():
                return False
            if (
                adapter.active_count() >= adapter.max_concurrent
                or not adapter._cli_argv
            ):
                return False
            return supports_isolated_probe(adapter._driver) and bool(
                adapter.qualify().ok
            )
        except Exception:
            return False

    def ready(self, target: ProbeTarget) -> bool:
        """Проверяет доступность probe с учётом отмены binding."""
        adapter = self.adapter
        if self.cancel_event.is_set() or target.cancel_event.is_set():
            return False
        return self._probe_available(adapter, target)

    def __call__(
        self, target: ProbeTarget, options: dict[str, object], timeout_s: float
    ) -> tuple[int, str]:
        if not self.ready(target):
            raise ProbeUnavailable("probe_stdio_isolation_unavailable")
        self.target = target
        source = self.adapter
        model = resolve_probe_model(source, target)
        effort = resolve_probe_effort(model)
        probe = _ProbeAdapter(
            source.id,
            source.config,
            source._catalog_source,
            cli_argv=list(source._cli_argv),
        )
        probe.configure_probe(target, self.cancel_event)
        identity = "sq-probe-" + uuid4().hex
        try:
            with TemporaryDirectory(prefix="sq-probe-") as cwd:
                ctx = TurnContext(
                    model=str(model.get("upstream_model") or target.pair.model_id),
                    effort=effort, prompt=str(options["prompt"]),
                    backend=source.id, cwd=cwd,
                    emulate_tools=False, tool_schemas=None, stream=True,
                    rid=identity, turn_id=identity, conversation_id=identity,
                    conversation_ephemeral=True, owner_hash=identity,
                    idle_timeout_s=timeout_s, safety_cap_s=timeout_s,
                    cancel_event=target.cancel_event,
                )
                return _execute_probe_turn(probe, ctx, target, self.cancel_event)
        except PreDispatchResidentError:
            raise ProbeUnavailable("probe_local_capacity_refused") from None
        finally:
            # This pool contains only probe processes, never user sessions.
            probe.shutdown(timeout_s=target.cleanup_s)
