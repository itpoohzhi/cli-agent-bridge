"""Интеграция native system instructions с resident-контекстом и Codex FSM."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

import json
import os
import threading
import unittest
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from core import exec_profile_codex_context as codex
from core.exec_profile_resident import _resident_context
from core.exec_profile_types import ExecPlan
from core.stdio_resident.codex_commentary_policy import COMMENTARY_NO_STOP_DIRECTIVE
from core.stdio_resident.codex_protocol_fsm import (
    EffectKind,
    EventKind,
    ProtocolEvent,
    ProtocolPhase,
    ProtocolState,
    transition,
)
from core.stdio_resident.codex_system_policy import (
    NATIVE_SYSTEM_INSTRUCTIONS_ENV,
    compute_codex_policy_fp,
    read_native_system_flag,
)
from core.stdio_resident.codex_tool_suppression import (
    SUPPRESSION_BASE_INSTRUCTIONS,
    SUPPRESSION_DEVELOPER_INSTRUCTIONS,
)
from core.stdio_resident.gateway_policy import ConfigSnapshotError
from core.stdio_resident.types import SLOT_PROFILE_TOOLS_SUPPRESSED


def _context(caller: str = "Policy v1") -> dict[str, Any]:
    return {
        "model": "gpt-5",
        "cwd": "/tmp",
        "suppress_builtin_tools": True,
        "codex_caller_system": caller,
        "_full_prompt_fallback": f"[system]\n{caller}\n\n[user]\nHello",
    }


def _thread_params(ctx: dict[str, Any], zc: bool = False) -> dict[str, Any]:
    event = codex._thread_event(ctx, zc)
    match event:
        case ProtocolEvent(EventKind.START_THREAD, params):
            return dict(params)
        case _:
            raise AssertionError("Expected START_THREAD")


class _Driver:
    """Реальный FSM; транспорт и подтверждение thread/start выполняются в памяти."""

    def __init__(self) -> None:
        self._state = ProtocolState(phase=ProtocolPhase.THREAD_READY)
        self._tls: SimpleNamespace | threading.local = SimpleNamespace(ctx=SimpleNamespace(
            bound_handle=None, turn_proof=None, commentary_tracker=None,
        ))
        self._last_turn_state = None
        self.frames: list[dict[str, Any]] = []

    def _ctx(self) -> Any:
        return self._tls.ctx

    def _lookup_handle_state(self, handle: Any) -> Any:
        return self._ctx()

    def _apply(self, event: ProtocolEvent) -> Any:
        result: Any = transition(self._state, event)
        if isinstance(result, tuple):
            self._state, effects = result[:2]
            return effects
        self._state = result.state if hasattr(result, "state") else result.next_state
        return result.effects

    def _send_effects(self, handle: Any, effects: Any) -> None:
        self.frames.extend(effect.payload for effect in effects if effect.kind is EffectKind.SEND_FRAME)

    def _await_phase(self, handle: Any, phase: ProtocolPhase, timeout_s: float) -> bool:
        if phase is not ProtocolPhase.THREAD_READY or self.frames[-1]["method"] != "thread/start":
            return False
        rid = self.frames[-1]["id"]
        reply = {"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": f"thread-{len(self.frames)}"}}}
        self._apply(ProtocolEvent(EventKind.SERVER_FRAME, reply))
        return self._state.phase is phase


def _prepare(driver: _Driver, ctx: dict[str, Any]) -> bool:
    return codex.prepare_codex_v2_turn(driver, None, ctx, 1.0, usage_guard_enabled=False)


def _input(driver: _Driver, prompt: str, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    frame = json.loads(codex.encode_codex_v2_turn(driver, prompt, ctx))
    return frame["params"]["input"]


class CodexNativeSystemIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        env = patch.dict(os.environ, {NATIVE_SYSTEM_INSTRUCTIONS_ENV: "1"})
        env.start()
        self.addCleanup(env.stop)
        flag = patch.object(
            codex, "read_native_system_flag",
            side_effect=lambda env: read_native_system_flag(env, dynamic_config_reader=lambda: {}),
        )
        flag.start()
        self.addCleanup(flag.stop)
        mode = patch.object(codex, "read_commentary_mode", return_value="observe")
        mode.start()
        self.addCleanup(mode.stop)
        legacy = patch.object(
            codex, "resolve_suppression_developer_instructions",
            return_value=SUPPRESSION_DEVELOPER_INSTRUCTIONS,
        )
        legacy.start()
        self.addCleanup(legacy.stop)

    def test_default_preserves_legacy_instructions_and_input(self) -> None:
        os.environ.pop(NATIVE_SYSTEM_INSTRUCTIONS_ENV, None)
        ctx = _context()
        params = _thread_params(ctx)
        self.assertFalse(params["native_system_enabled"])
        self.assertEqual(params["base_instructions"], SUPPRESSION_BASE_INSTRUCTIONS)
        self.assertEqual(params["developer_instructions"], SUPPRESSION_DEVELOPER_INSTRUCTIONS)
        driver = _Driver()
        self.assertTrue(_prepare(driver, ctx))
        prompt = ctx["_full_prompt_fallback"]
        self.assertEqual(_input(driver, prompt, ctx)[0]["text"], prompt)

    def test_native_instructions_and_full_fsm_lifecycle(self) -> None:
        ctx = _context()
        params = _thread_params(ctx)
        dev = SUPPRESSION_DEVELOPER_INSTRUCTIONS + "\n\nPolicy v1"
        self.assertTrue(params["native_system_enabled"])
        self.assertEqual(params["base_instructions"], SUPPRESSION_BASE_INSTRUCTIONS)
        self.assertEqual(params["developer_instructions"], dev)
        driver = _Driver()
        self.assertTrue(_prepare(driver, ctx))
        expected = compute_codex_policy_fp(
            base_instructions=SUPPRESSION_BASE_INSTRUCTIONS, developer_instructions=dev,
            suppress_tools=True, zero_canon=False, native_enabled=True,
        )
        self.assertEqual(driver._state.policy_fp, expected)
        self.assertEqual(driver.frames[0]["params"]["developerInstructions"], dev)
        frame = json.loads(codex.encode_codex_v2_turn(driver, ctx["_full_prompt_fallback"], ctx))
        self.assertEqual(frame["params"]["input"][0]["text"], "[user]\nHello")
        self.assertEqual(driver._state.policy_fp, expected)
        tid = driver._state.thread_id
        driver._apply(ProtocolEvent(EventKind.SERVER_FRAME, {"jsonrpc": "2.0", "id": frame["id"], "result": {"turn": {"id": "turn-1"}}}))
        self.assertEqual(driver._state.policy_fp, expected)
        done = {"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": "turn-1", "status": "completed"}}}
        driver._apply(ProtocolEvent(EventKind.SERVER_FRAME, done))
        self.assertEqual(driver._state.phase, ProtocolPhase.COMPLETED)
        self.assertEqual(driver._state.policy_fp, expected)

    def test_warm_policy_drift_6c1b7f64(self) -> None:
        driver = _Driver()
        self.assertTrue(_prepare(driver, _context()))
        first_fp, first_id = driver._state.policy_fp, driver._state.thread_id
        self.assertTrue(first_fp)
        self.assertTrue(_prepare(driver, _context()))
        self.assertEqual(len(driver.frames), 1)
        self.assertEqual((driver._state.thread_id, driver._state.policy_fp), (first_id, first_fp))
        self.assertTrue(_prepare(driver, _context("Policy v2")))
        self.assertEqual([frame["method"] for frame in driver.frames], ["thread/start"] * 2)
        self.assertNotEqual(driver._state.thread_id, first_id)
        self.assertNotEqual(driver._state.policy_fp, first_fp)
        self.assertEqual(
            driver.frames[-1]["params"]["developerInstructions"],
            SUPPRESSION_DEVELOPER_INSTRUCTIONS + "\n\nPolicy v2",
        )

    def test_developer_instructions_override_preserves_caller_system_b1(self) -> None:
        ctx = {**_context("Policy secret"), "developer_instructions": "Custom override"}
        params = _thread_params(ctx)
        self.assertFalse(params["native_system_enabled"])
        driver = _Driver()
        self.assertTrue(_prepare(driver, ctx))
        self.assertEqual(driver.frames[0]["params"]["developerInstructions"], "Custom override")
        parts = _input(driver, ctx["_full_prompt_fallback"], ctx)
        self.assertIn("[system]\nPolicy secret", parts[0]["text"])
        self.assertEqual(parts[0]["text"], ctx["_full_prompt_fallback"])

    def test_caller_directive_in_off_mode_reuses_warm_thread_b3(self) -> None:
        ctx = _context(f"Caller rule: {COMMENTARY_NO_STOP_DIRECTIVE}")
        driver = _Driver()
        with patch.object(codex, "read_commentary_mode", return_value="off"):
            self.assertTrue(_prepare(driver, ctx))
            first_id = driver._state.thread_id
            self.assertFalse(driver._state.developer_instructions_enforce)
            self.assertIn(COMMENTARY_NO_STOP_DIRECTIVE, driver.frames[0]["params"]["developerInstructions"])
            self.assertTrue(_prepare(driver, ctx))
        self.assertEqual(len(driver.frames), 1)
        self.assertEqual(driver._state.thread_id, first_id)

    def test_pinned_decision_survives_flag_flip_or_snapshot_error_b4(self) -> None:
        ctx = _context()
        for kind in ("flip_off", "snapshot_error"):
            with self.subTest(kind=kind):
                os.environ[NATIVE_SYSTEM_INSTRUCTIONS_ENV] = "1"
                driver = _Driver()
                self.assertTrue(_prepare(driver, ctx))
                if kind == "flip_off":
                    os.environ[NATIVE_SYSTEM_INSTRUCTIONS_ENV] = "0"
                    parts = _input(driver, ctx["_full_prompt_fallback"], ctx)
                else:
                    with patch.object(codex, "read_native_system_flag", side_effect=ConfigSnapshotError("down")):
                        parts = _input(driver, ctx["_full_prompt_fallback"], ctx)
                self.assertEqual(parts[0]["text"], "[user]\nHello")

    def test_stale_or_missing_fingerprint_uses_full_fallback(self) -> None:
        for fp in ("", "stale"):
            with self.subTest(fp=fp):
                ctx = _context()
                driver = _Driver()
                self.assertTrue(_prepare(driver, ctx))
                driver._state = replace(driver._state, policy_fp=fp)
                parts = _input(driver, "[user]\nHello", ctx)
                self.assertEqual(parts[0]["text"], ctx["_full_prompt_fallback"])

    def test_image_input_uses_effective_prompt(self) -> None:
        ctx = _context()
        driver = _Driver()
        self.assertTrue(_prepare(driver, ctx))
        image = {"type": "image", "url": "data:image/png;base64,AA=="}
        with patch("core.stdio_resident.inline_image_wire.codex_turn_image_parts", return_value=[image]):
            parts = _input(driver, ctx["_full_prompt_fallback"], ctx)
        self.assertEqual(parts, [{"type": "text", "text": "[user]\nHello"}, image])

    def test_resident_extracts_only_trusted_leading_messages(self) -> None:
        identity = SimpleNamespace(ephemeral=False, principal_hash="p", scoped_session_id="s", zero_canon=False)
        envelope = SimpleNamespace(identity=identity, review_profile="", slot_profile=SLOT_PROFILE_TOOLS_SUPPRESSED)
        data: dict[str, Any] = {
            "turn_context": {"codex_caller_system": "forged", "_full_prompt_fallback": "forged"},
            "messages": [{"role": "system", "content": "Policy v1"}, {"role": "user", "content": "Hello"}],
        }
        for protocol in ("codex-app-server-v2", "codex-app-server"):
            adapter = SimpleNamespace(_protocol=protocol)
            ctx = _resident_context(adapter, data, envelope, "original")
            self.assertEqual(ctx["codex_caller_system"], "Policy v1")
            self.assertEqual(ctx["_full_prompt_fallback"], "original")
            empty = _resident_context(adapter, {**data, "messages": []}, envelope, "original")
            self.assertNotIn("codex_caller_system", empty)
        identity.zero_canon = True
        ctx = _resident_context(adapter, data, envelope, "original")
        self.assertTrue(ctx["zero_canon"])
        self.assertNotIn("codex_caller_system", ctx)
        self.assertEqual(ctx["_full_prompt_fallback"], "original")

    def test_zero_canon_server_exec_and_unsuppressed_do_not_promote(self) -> None:
        plan = Mock(spec=ExecPlan, execution_mode="server", canonical_cwd="/tmp")
        for ctx, zc in (
            ({**_context(), "zero_canon": True}, True),
            ({**_context(), "exec_plan": plan}, False),
            ({**_context(), "suppress_builtin_tools": False}, False),
        ):
            with self.subTest(zc=zc, server="exec_plan" in ctx):
                params = _thread_params(ctx, zc)
                self.assertNotIn("native_system_enabled", params)
                self.assertNotIn("Policy v1", str(params.get("developer_instructions", "")))

    def test_commentary_continuation_never_clobbered_by_fallback(self) -> None:
        cases: tuple[tuple[str, bool, dict[str, Any], bool], ...] = (
            ("default-off", False, {}, False),
            ("override", True, {"developer_instructions": "Custom override"}, False),
            ("stale-fp", True, {}, True),
        )
        for name, native, extra, stale in cases:
            with self.subTest(case=name), patch(
                "core.exec_profile_codex_context.read_native_system_flag", return_value=native,
            ):
                ctx: dict[str, Any] = {
                    **_context(), "codex_caller_system": "Policy", "_full_prompt_fallback": "Turn 1 full", **extra,
                }
                driver = _Driver()
                self.assertTrue(_prepare(driver, ctx))
                if stale:
                    driver._state = replace(driver._state, policy_fp="stale")
                parts = _input(driver, "Continue nudge", {**ctx, "_commentary_continuation": True})
                self.assertEqual(parts[0]["text"], "Continue nudge")

    def test_native_on_to_off_with_override_restarts_thread(self) -> None:
        driver = _Driver()
        ctx: dict[str, Any] = {**_context(), "codex_caller_system": "Policy A"}
        starts: list[dict[str, Any]] = []
        original_send = driver._send_effects

        def record(handle: Any, effects: Any) -> Any:
            for effect in effects:
                payload = getattr(effect, "payload", None)
                if isinstance(payload, dict) and payload.get("method") == "thread/start":
                    starts.append(payload["params"])
            return original_send(handle, effects)

        flag = "core.exec_profile_codex_context.read_native_system_flag"
        with patch.object(driver, "_send_effects", side_effect=record):
            with patch(flag, return_value=True):
                self.assertTrue(_prepare(driver, ctx))
            self.assertEqual(driver._state.thread_id, "thread-1")
            self.assertIn("Policy A", str(starts[-1]))
            with patch(flag, return_value=False):
                self.assertTrue(_prepare(driver, {**ctx, "developer_instructions": "Custom override"}))
        self.assertEqual(driver._state.thread_id, "thread-2")
        self.assertEqual(len(starts), 2)
        self.assertEqual(starts[-1]["developerInstructions"], "Custom override")

    def test_native_promoted_survives_thread_handoff_and_interleaved_handles(self) -> None:
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from types import SimpleNamespace

        from core import exec_profile_codex_context as context

        driver, h1, h2 = _Driver(), object(), object()
        initial, original_send = driver._state, driver._send_effects
        driver._tls = threading.local()
        slots = {h: SimpleNamespace(handshake_acked=False, turn_proof=None, state=initial) for h in (h1, h2)}
        starts: list[dict[str, Any]] = []

        def bind(_driver: Any, handle: Any, _guard: Any = None) -> Any:
            slot = driver._lookup_handle_state(handle)
            driver._state = slot.state
            return slot

        def record(handle: Any, effects: Any) -> Any:
            payloads = [getattr(effect, "payload", None) for effect in effects]
            starts.extend(p["params"] for p in payloads if isinstance(p, dict) and p.get("method") == "thread/start")
            return original_send(handle, effects)

        def turn(handle: Any, native: bool, **extra: Any) -> Any:
            with patch.object(context, "read_native_system_flag", return_value=native):
                self.assertTrue(context.prepare_codex_v2_turn(driver, handle, {**_context(), **extra}, 1.0))
            slots[handle].state = driver._state
            return driver._state

        with patch.object(driver, "_lookup_handle_state", slots.__getitem__, create=True), patch.object(
            context, "_bind_turn_slot", side_effect=bind,
        ), patch.object(driver, "_send_effects", side_effect=record), ThreadPoolExecutor(1) as a, ThreadPoolExecutor(1) as b:
            first = a.submit(turn, h1, True, codex_caller_system="Policy A").result()
            self.assertEqual((first.thread_id, first.native_promoted), ("thread-1", True))
            self.assertIn("Policy A", str(starts[-1]))
            other = a.submit(turn, h2, False, codex_caller_system="Policy B").result()
            self.assertIs(other.native_promoted, False)
            slots[h2].state = replace(other, thread_id="thread-h2")
            final = b.submit(
                turn, h1, False, codex_caller_system="Policy A", developer_instructions="Custom override",
            ).result()
        self.assertNotIn(final.thread_id, (None, "thread-1", "thread-h2"))
        self.assertIs(final.native_promoted, False)
        self.assertEqual(slots[h2].state.thread_id, "thread-h2")
        self.assertEqual(len(starts), 3)
        self.assertEqual(starts[-1]["developerInstructions"], "Custom override")
        self.assertNotIn("Policy A", str(starts[-1]))
        self.assertFalse(any("native_promoted" in params for params in starts))

    def test_pin_cleared_after_single_consume(self) -> None:
        from importlib import import_module

        from core import exec_profile_codex_context as context

        read_pin = import_module(context._set_pinned_policy.__module__)._read_pinned_policy
        driver, real_bind = _Driver(), context._bind_turn_slot
        slots: list[Any] = []
        ctx: dict[str, Any] = {**_context(), "codex_caller_system": "Policy"}

        def bind(*args: Any, **kwargs: Any) -> Any:
            slots.append(real_bind(*args, **kwargs))
            return slots[-1]

        with patch.object(context, "read_native_system_flag", return_value=True), patch.object(
            context, "_bind_turn_slot", side_effect=bind,
        ):
            self.assertTrue(_prepare(driver, ctx))
            slot = slots[-1]
            self.assertIsNotNone(read_pin(slot, driver))
            _input(driver, "User turn", ctx)
            self.assertIsNone(read_pin(slot, driver))


if __name__ == "__main__":
    unittest.main()
