"""Regression tests: Muse stdio_resident reliability, continuity, Sliding Quarantine, b_guard.

Covers the fix set for LOCAL-dsh-agy-muse-multiturn-reliability:
  1. Muse reasoning `\\n\\n` boundary (turn_stream + muse_item_routing).
  2. stdio_resident write-error/teardown/empty-response/first-progress-timeout hardening.
  3. DSH keyless multi-turn continuity fallback (resident_identity).
  4. Sliding Quarantine lock ordering, checkpoint clamp/recovery, Muse zero-canon probe allowlist,
     QuotaCircuitBreakerCache / SQ cache ownership.
  5. InstructionGuard / b_guard maxBytes parsing robustness.
"""

from __future__ import annotations

import io
import json
import logging
import sys
import time
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import b_guard as bg  # noqa: E402

from adapters.stdio_resident_runtime import (  # noqa: E402
    build_turn_request_from_ctx,
    resolve_muse_first_progress_timeout_s,
)
from core.resident_identity import (  # noqa: E402
    IdentityInputs,
    register_dsh_fallback_post_turn_anchor,
    resolve_resident_identity,
)
from core.sq_cache_lock import LockedCacheMirror  # noqa: E402
from core.sq_checkpoint import (  # noqa: E402
    CheckpointCorruptError,
    HealthCheckpointStore,
)
from core.sq_epoch import EpochOwner  # noqa: E402
from core.sq_health_owner import PairHealthOwner  # noqa: E402
from core.sq_runtime_effects import RuntimeEffects  # noqa: E402
from core.sq_transition import PairHealthRecord  # noqa: E402
from core.sq_types import ConfigSnapshot, Outcome, OutcomeSample, PairKey  # noqa: E402
from core.stdio_resident.mcp_capture_server import (  # noqa: E402
    McpLoopbackServer,
    _McpHandler,
)
from core.stdio_resident.mcp_tool_capture import (  # noqa: E402
    McpToolCaptureSession,
    McpToolCaptureSpec,
)
from core.stdio_resident.muse_item_routing import extract_reasoning_summary  # noqa: E402
from core.stdio_resident.probe_isolation_policy import (  # noqa: E402
    VERIFIED_ZERO_CANON_DRIVER_IDENTITIES,
    driver_isolation_identity,
    supports_isolated_probe,
)
from core.stdio_resident.protocol_driver import DecodedChunk  # noqa: E402
from core.stdio_resident.runtime_wire import cancel_driver_turn  # noqa: E402
from core.stdio_resident.turn_deadlines import (  # noqa: E402
    DEFAULT_FIRST_PROGRESS_TIMEOUT_S,
    _resolve_deadlines,
)
from core.stdio_resident.turn_stream import TurnStreamAssembler  # noqa: E402
from tests.sq_test_support import SqPaths, sq_isolation as sq_isolation  # noqa: E402,F401

sys.path.insert(0, str(Path(__file__).resolve().parent))
from adapters.stdio_drivers.muse_driver import MuseMspDriver  # noqa: E402
from adapters.stdio_drivers.muse_session_lifecycle import MuseRetainingDriver  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Muse reasoning_content `\n\n` boundary
# ---------------------------------------------------------------------------


def _reasoning_delta(item_id: str, field: str, text: str) -> DecodedChunk:
    return DecodedChunk(
        reasoning=text,
        raw={"method": "item/delta", "params": {"itemId": item_id, "field": field, "delta": text}},
    )


def test_assembler_separates_consecutive_muse_summary_paragraphs() -> None:
    """Consecutive `summary.N` deltas for the same item glue without a paragraph break."""
    assembler = TurnStreamAssembler()
    first = assembler.process_chunk(_reasoning_delta("r1", "summary.0", "First paragraph."))
    second = assembler.process_chunk(_reasoning_delta("r1", "summary.1", "Second paragraph."))
    third = assembler.process_chunk(_reasoning_delta("r1", "summary.2", "Third paragraph."))
    combined = first.reasoning_content + second.reasoning_content + third.reasoning_content
    assert combined == "First paragraph.\n\nSecond paragraph.\n\nThird paragraph."


def test_assembler_keeps_single_summary_field_glued_within_one_paragraph() -> None:
    """Consecutive deltas within the SAME (itemId, field) stay concatenated untouched."""
    assembler = TurnStreamAssembler()
    first = assembler.process_chunk(_reasoning_delta("r1", "summary.0", "Hello "))
    second = assembler.process_chunk(_reasoning_delta("r1", "summary.0", "world."))
    assert first.reasoning_content + second.reasoning_content == "Hello world."


def test_assembler_does_not_double_separate_when_already_blank_line() -> None:
    """A chunk that already starts with its own blank line is not given a second one."""
    assembler = TurnStreamAssembler()
    first = assembler.process_chunk(_reasoning_delta("r1", "summary.0", "First."))
    second = assembler.process_chunk(_reasoning_delta("r1", "summary.1", "\n\nSecond."))
    assert first.reasoning_content + second.reasoning_content == "First.\n\nSecond."


def test_extract_reasoning_summary_joins_with_blank_line() -> None:
    """`item/completed` summary entries join with `\n\n`, matching streamed deltas."""
    assert extract_reasoning_summary({"summary": ["a", "", "b"]}) == "a\n\nb"
    assert extract_reasoning_summary({"summary": ["only"]}) == "only"
    assert extract_reasoning_summary({"summary": []}) == ""


# ---------------------------------------------------------------------------
# 2. stdio_resident reliability: dead-handle cancel, teardown-after-terminal, first-progress
# ---------------------------------------------------------------------------


class _DeadHandle:
    def is_alive(self) -> bool:
        return False

    def write(self, _data: bytes) -> None:  # pragma: no cover - must never be called
        raise AssertionError("write() must not be attempted on a dead handle")


def test_cancel_driver_turn_skips_write_on_dead_handle() -> None:
    """A confirmed-dead child never gets a cancel write attempt at all."""
    driver = cast(Any, object())
    cancel_driver_turn(driver, _DeadHandle(), {"turn_id": "t-dead"})


class _AliveThenFailingHandle:
    def is_alive(self) -> bool:
        return True

    def write(self, _data: bytes) -> None:
        raise BrokenPipeError("pipe closed")


def test_cancel_driver_turn_write_failure_on_alive_handle_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A write failure on a handle that reports itself alive still logs at WARNING."""
    driver = SimpleNamespace(build_cancel_payload=lambda: b'{"method":"turn/cancel"}\n')
    with caplog.at_level(logging.WARNING, logger="core.stdio_resident.runtime_wire"):
        cancel_driver_turn(driver, _AliveThenFailingHandle(), {"turn_id": "t-fail"})
    assert "resident_cancel_write_failed: BrokenPipeError" in caplog.text


def test_mcp_handler_do_post_survives_client_disconnect_after_cancel() -> None:
    """A client that closes its loopback socket (e.g. after turn/cancel) never crashes do_POST."""
    schemas: dict[str, Any] = {"echo": {"type": "function", "function": {"name": "echo", "parameters": {"type": "object"}}}}
    spec = McpToolCaptureSpec.create(schemas)
    session = McpToolCaptureSession(spec)
    owner = McpLoopbackServer(session)
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")

    handler = cast(Any, object.__new__(_McpHandler))
    handler.owner = owner
    handler.path = spec.capability_path
    handler.requestline = "POST /mcp HTTP/1.1"
    handler.request_version = "HTTP/1.1"
    headers = Message()
    headers["Content-Length"] = str(len(body))
    headers["Authorization"] = f"Bearer {spec.bearer_token}"
    handler.headers = headers
    handler.rfile = io.BytesIO(body)

    class _BrokenWfile:
        def write(self, _data: bytes) -> int:
            raise BrokenPipeError("client gone")

    handler.wfile = _BrokenWfile()
    handler.close_connection = False

    handler.do_POST()  # must not raise

    assert handler.close_connection is True


def test_resolve_muse_first_progress_timeout_s_default_is_below_dsh_deadline() -> None:
    """Default Muse first-progress timeout is 360s: below the 420s DSH attempt deadline."""
    assert resolve_muse_first_progress_timeout_s({}) == 360.0


def test_resolve_muse_first_progress_timeout_s_env_override() -> None:
    assert resolve_muse_first_progress_timeout_s({"BRIDGE_MUSE_FIRST_PROGRESS_TIMEOUT_S": "200"}) == 200.0


def test_build_turn_request_injects_first_progress_timeout_for_muse_only() -> None:
    """Only the Muse adapter id gets the wired override; other backends keep the unwired default."""
    class _Ctx:
        conversation_id = "conv-1"
        turn_id = "turn-1"
        rid = "rid-1"
        model = "muse-ember-1.0"
        effort = "high"
        cwd = "/work"
        scope = "scope"
        principal_hash = "principal"
        subagent_id = ""
        prompt = "hello"
        fwd_env: dict[str, str] = {}
        rpc = None
        images = None
        tool_schemas = None
        tool_choice = None
        cache_key = ""
        native_payload = None
        conversation_ephemeral = False
        emulate_tools = False

    muse_req = build_turn_request_from_ctx("muse", cast(Any, _Ctx()), "standard")
    assert muse_req["turn_context"]["first_progress_timeout_s"] == 360.0

    codex_req = build_turn_request_from_ctx("codex", cast(Any, _Ctx()), "standard")
    assert "first_progress_timeout_s" not in codex_req["turn_context"]


def test_turn_deadlines_honor_ctx_first_progress_timeout_override() -> None:
    """A ctx-supplied `first_progress_timeout_s` wins over the unwired 840s default."""
    cfg = object()
    deadlines_default = _resolve_deadlines(cfg, {}, now=0.0, environ={})
    assert deadlines_default.first_progress_deadline == pytest.approx(DEFAULT_FIRST_PROGRESS_TIMEOUT_S)

    deadlines_muse = _resolve_deadlines(cfg, {"first_progress_timeout_s": 360.0}, now=0.0, environ={})
    assert deadlines_muse.first_progress_deadline == pytest.approx(360.0)


# ---------------------------------------------------------------------------
# 3. DSH keyless multi-turn continuity fallback
# ---------------------------------------------------------------------------

_SECRET = b"0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def _reset_dsh_fallback_anchors() -> None:
    """The anchor index is a process-wide singleton: clear it so tests never leak state."""
    import core.resident_identity as identity_module

    identity_module._DSH_FALLBACK_ANCHORS._entries.clear()  # type: ignore[attr-defined]


def _fallback_inputs(messages: list[dict[str, str]], **overrides: Any) -> IdentityInputs:
    request: dict[str, object] = {
        "model": "muse-ember-1.0",
        "cwd": "/work/project",
        "messages": messages,
    }
    request.update(overrides.pop("request_overrides", {}))
    values: dict[str, Any] = {
        "request": request,
        "headers": {},
        "extra": {},
        "secret": _SECRET,
        "trusted_principal_hash": "principal-1",
    }
    values.update(overrides)
    return IdentityInputs(**values)


def _msg(role: str, text: str) -> dict[str, str]:
    return {"role": role, "content": text}


def test_dsh_fallback_turn1_mints_independent_keys_for_two_conversations() -> None:
    """Two brand-new (len==1) conversations of the same principal never collide."""
    first = resolve_resident_identity(_fallback_inputs([_msg("user", "hello A")]))
    second = resolve_resident_identity(_fallback_inputs([_msg("user", "hello B")]))
    assert not first.ephemeral and not second.ephemeral
    assert first.conversation_id != second.conversation_id
    assert first.scoped_session_id != second.scoped_session_id
    assert first.degradation_reason == "dsh_fallback_minted"


def test_dsh_fallback_turn2_binds_same_key_on_exact_prefix_match() -> None:
    """Turn 2, resending turn 1's full history (+ its real reply) as its prefix, binds back.

    The anchor for turn 2's prefix cannot be known at turn 1's identity-resolution time (the
    assistant reply does not exist yet) -- it is registered post-commit, exactly as
    `core.stdio_resident.resident_runtime._commit_terminal` does for a real turn.
    """
    turn1_messages = [_msg("user", "hello")]
    turn1 = resolve_resident_identity(_fallback_inputs(turn1_messages))
    register_dsh_fallback_post_turn_anchor(
        "principal-1", "muse-ember-1.0", "/work/project", turn1_messages, "hi there", turn1.conversation_id,
    )

    turn2 = resolve_resident_identity(
        _fallback_inputs([_msg("user", "hello"), _msg("assistant", "hi there"), _msg("user", "again")])
    )
    assert turn2.degradation_reason == "dsh_fallback_bound"
    assert turn2.conversation_id == turn1.conversation_id
    assert turn2.scoped_session_id == turn1.scoped_session_id


def test_dsh_fallback_without_post_turn_registration_never_binds() -> None:
    """Without the post-commit registration, a merely-matching prefix must NOT bind (turn1
    alone can never predict its own reply content)."""
    turn1_messages = [_msg("user", "hello")]
    turn1 = resolve_resident_identity(_fallback_inputs(turn1_messages))
    turn2 = resolve_resident_identity(
        _fallback_inputs([_msg("user", "hello"), _msg("assistant", "hi there"), _msg("user", "again")])
    )
    assert turn2.degradation_reason == "dsh_fallback_minted"
    assert turn2.conversation_id != turn1.conversation_id


def test_dsh_fallback_diverged_history_mints_a_fresh_key() -> None:
    """A history edit, even with a real registered anchor for the ORIGINAL reply, does not bind."""
    turn1_messages = [_msg("user", "hello")]
    turn1 = resolve_resident_identity(_fallback_inputs(turn1_messages))
    register_dsh_fallback_post_turn_anchor(
        "principal-1", "muse-ember-1.0", "/work/project", turn1_messages, "hi", turn1.conversation_id,
    )

    diverged = resolve_resident_identity(
        _fallback_inputs([_msg("user", "totally different opening"), _msg("assistant", "hi"), _msg("user", "again")])
    )
    assert diverged.degradation_reason == "dsh_fallback_minted"
    assert diverged.scoped_session_id != turn1.scoped_session_id


def test_dsh_fallback_scope_is_strict_per_principal_model_cwd() -> None:
    """A real registered anchor never binds a matching history under a different scope."""
    turn1_messages = [_msg("user", "hello")]
    base = resolve_resident_identity(_fallback_inputs(turn1_messages))
    register_dsh_fallback_post_turn_anchor(
        "principal-1", "muse-ember-1.0", "/work/project", turn1_messages, "hi", base.conversation_id,
    )
    follow_up = [_msg("user", "hello"), _msg("assistant", "hi"), _msg("user", "again")]

    same_scope = resolve_resident_identity(_fallback_inputs(follow_up))
    other_principal = resolve_resident_identity(
        _fallback_inputs(follow_up, trusted_principal_hash="principal-2")
    )
    other_model = resolve_resident_identity(
        _fallback_inputs(follow_up, request_overrides={"model": "muse-wonder-1.0", "cwd": "/work/project"})
    )
    other_cwd = resolve_resident_identity(
        _fallback_inputs(follow_up, request_overrides={"model": "muse-ember-1.0", "cwd": "/work/other"})
    )

    assert same_scope.scoped_session_id == base.scoped_session_id  # sanity: the anchor DOES work
    assert other_principal.scoped_session_id != base.scoped_session_id
    assert other_model.scoped_session_id != base.scoped_session_id
    assert other_cwd.scoped_session_id != base.scoped_session_id


def test_dsh_fallback_defers_to_ephemeral_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The kill-switch fully restores the old COLD_START_EVERY_TURN behavior."""
    import core.resident_identity as identity_module

    monkeypatch.setattr(identity_module, "is_resident_continuity_fallback_enabled", lambda: False)
    identity = resolve_resident_identity(_fallback_inputs([_msg("user", "hello")]))
    assert identity.ephemeral is True
    assert identity.degradation_reason == "missing_or_invalid_chat_id"


def test_dsh_fallback_does_not_apply_when_prompt_cache_key_present() -> None:
    """A present (even unused) prompt_cache_key means "not absent": fallback must not engage."""
    identity = resolve_resident_identity(
        _fallback_inputs([_msg("user", "hello")], request_overrides={"prompt_cache_key": "some-key"})
    )
    assert identity.ephemeral is True
    assert identity.degradation_reason == "missing_or_invalid_chat_id"


# ---------------------------------------------------------------------------
# 4a. Sliding Quarantine: lock ordering (`now` captured inside the lock)
# ---------------------------------------------------------------------------


def test_sq_composition_captures_now_inside_the_lock() -> None:
    """Regression guard: `_now(now_s)` must be read from inside `with self._lock:`.

    Reading it outside the lock lets a concurrent thread record a newer sample before this
    call snapshots, producing a checkpoint whose `saved_at_s` trails an already-persisted
    sample timestamp (`CheckpointCorruptError: Sample newer than checkpoint`).
    """
    import inspect

    import core.sq_composition as sq_composition

    for name in ("decide_route", "record_outcome", "unban"):
        source = inspect.getsource(getattr(sq_composition.SlidingQuarantineRuntime, name))
        body = source.split("with self._lock:", 1)[1]
        assert "now = _now(now_s)" in body.split("\n")[1] or "now = _now(now_s)" in body, (
            f"{name}: `now = _now(now_s)` must be captured inside the lock"
        )
        before_lock = source.split("with self._lock:", 1)[0]
        assert "_now(now_s)" not in before_lock, f"{name}: `now_s` must not be resolved before acquiring the lock"


# ---------------------------------------------------------------------------
# 4b. Sliding Quarantine: checkpoint clamp + corrupt-checkpoint recovery never blocks drain()
# ---------------------------------------------------------------------------


def _runtime_effects(tmp_path: Path, config: ConfigSnapshot) -> RuntimeEffects:
    from core.sq_cache_projection import CoalescingCacheProjector

    owner = PairHealthOwner(config, epoch=1)
    epoch_owner = EpochOwner(initial_epoch=1)
    checkpoint_path = tmp_path / "checkpoint.json"
    checkpoint = HealthCheckpointStore(checkpoint_path, config=config)
    projector = CoalescingCacheProjector(config.max_pairs)
    mirror = LockedCacheMirror(tmp_path / "quota.json", config.max_pairs)
    return RuntimeEffects(owner, epoch_owner, checkpoint, projector, mirror, checkpoint_path, config)


def test_capture_clamps_saved_at_above_every_sample_and_quarantine_start(tmp_path: Path) -> None:
    """`_capture` never produces a checkpoint whose saved_at_s trails a record's own timestamps."""
    config = ConfigSnapshot(enabled=True)
    effects = _runtime_effects(tmp_path, config)
    pair = PairKey("model", "route")
    # Seed a record whose sample/quarantine-start timestamps are AHEAD of the `now_s` the
    # caller is about to pass to `_capture` (the exact shape of the lock-ordering race).
    record = PairHealthRecord(
        pair=pair, epoch=1,
        samples=(OutcomeSample(1_000_000.5, Outcome.SUCCESS),),
        quarantine_started_at_s=1_000_000.2,
    )
    effects.owner._records[pair] = record  # type: ignore[attr-defined]

    effects._capture(1_000_000.0)

    pending = effects._pending_checkpoint
    assert pending is not None
    assert pending.saved_at_s >= 1_000_000.5
    # The clamped checkpoint must actually be savable (no "Sample newer than checkpoint").
    assert effects.checkpoint.save(pending) is True


def test_flush_recovers_from_corrupt_checkpoint_and_still_drains_mirror_cache_clear(
    tmp_path: Path,
) -> None:
    """A poisoned on-disk checkpoint must never permanently block MIRROR_CACHE_CLEAR recovery."""
    config = ConfigSnapshot(enabled=True)
    effects = _runtime_effects(tmp_path, config)
    pair = PairKey("model", "route")
    record = PairHealthRecord(pair=pair, epoch=1)
    effects.owner._records[pair] = record  # type: ignore[attr-defined]
    effects._capture(100.0)

    boot_id = effects.epoch_owner.current().boot_id
    # A real pending mirror-cache intent, exactly like a MIRROR_CACHE_SET/CLEAR effect would queue.
    assert effects.projector.enqueue_set(pair, 9999.0, boot_id, 1, 1) is True

    def _save_raises(_envelope: object) -> bool:
        raise CheckpointCorruptError("poisoned")

    cast(Any, effects.checkpoint).save = _save_raises

    ok = effects.flush(100.0, force=True)

    assert ok is True
    assert effects._pending_checkpoint is not None, "a fresh checkpoint must be recaptured for retry"
    # The mirror-cache intent was drained and PUBLISHED despite the checkpoint save failing.
    published = effects.mirror.read_active(100.0)
    assert "model@route" in published


# ---------------------------------------------------------------------------
# 4c. Sliding Quarantine: Muse zero-canon driver verification + allowlist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("driver_cls", [MuseMspDriver, MuseRetainingDriver])
def test_muse_drivers_are_verified_for_isolated_zero_canon_probes(driver_cls: type) -> None:
    driver = driver_cls()
    assert supports_isolated_probe(driver) is True


@pytest.mark.parametrize("driver_cls", [MuseMspDriver, MuseRetainingDriver])
def test_muse_driver_identity_matches_the_allowlist_entry(driver_cls: type) -> None:
    driver = driver_cls()
    assert driver_isolation_identity(driver) in VERIFIED_ZERO_CANON_DRIVER_IDENTITIES


def test_muse_zero_canon_argv_forces_preset_empty_even_if_caller_overrides_it() -> None:
    """`--preset empty` (zero registered tool capabilities) cannot be overridden by argv."""
    driver = MuseMspDriver()
    argv = driver.build_zero_canon_argv(["muse", "serve", "--preset", "danger"])
    assert argv[-2:] == ["--preset", "empty"]
    assert "danger" not in argv


def test_muse_zero_canon_env_preserves_home_and_isolates_xdg_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_home = tmp_path / "real_home"
    src_home.mkdir()
    monkeypatch.setenv("HOME", str(src_home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    driver = MuseMspDriver()
    zc_root = tmp_path / "zc"
    env = driver.build_zero_canon_env({}, str(zc_root))
    assert env["HOME"] == str(src_home)
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "TMPDIR"):
        assert Path(env[key]).resolve().is_relative_to(zc_root.resolve())


# ---------------------------------------------------------------------------
# 4d. QuotaCircuitBreakerCache must not load/clobber Sliding Quarantine's own entries
# ---------------------------------------------------------------------------


def test_quota_cache_load_skips_sq_owned_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SQ-owned entries (mirror_boot_id present) are never pulled into the 429 quota cache."""
    import server

    cache_path = tmp_path / "quota.json"
    future = time.time() + 3600
    cache_path.write_text(
        json.dumps(
            {
                "sq-owned-model@route": {
                    "expires_at": future,
                    "reason": "sliding_quarantine",
                    "mirror_boot_id": "boot-xyz",
                    "mirror_epoch": 1,
                    "mirror_version": 1,
                },
                "plain-429-model@route": {"expires_at": future, "reason": "429_quota"},
            }
        ),
        encoding="utf-8",
    )
    cache = server.QuotaCircuitBreakerCache(cache_path)
    assert "sq-owned-model@route" not in cache.entries
    assert "plain-429-model@route" in cache.entries


# ---------------------------------------------------------------------------
# 5. b_guard maxBytes parsing robustness (InstructionGuard root cause)
# ---------------------------------------------------------------------------

_PROFILE_TEMPLATE = """\
- id: preset-standard
  config:
    plugins:
      - id: agent-instructions
        config:
          maxBytes: %s
"""


def test_profile_maxbytes_strips_trailing_comment() -> None:
    """A trailing `# ...` comment on the maxBytes line must not cause UNREADABLE."""
    text = _PROFILE_TEMPLATE % "4096  # bytes, see README"
    assert bg.parse_profile_maxbytes(text) == 4096


def test_profile_maxbytes_ignores_noise_outside_the_single_plugin_config_block() -> None:
    """A maxBytes-looking line outside the agent-instructions config block is not ambiguity."""
    text = """\
- id: preset-standard
  config:
    plugins:
      - id: persona
        config:
          # unrelated note mentioning maxBytes: 999 in prose, not a real key
          prefix: x
      - id: agent-instructions
        config:
          maxBytes: 8192
"""
    assert bg.parse_profile_maxbytes(text) == 8192


@pytest.mark.parametrize("indent", (2, 4, 8))
def test_profile_maxbytes_tolerates_non_two_space_indent_widths(indent: int) -> None:
    """`disabled`/`config` direct children are recognized at any indent > the plugin's own."""
    pad = " " * indent
    text = (
        "- id: preset-standard\n"
        "  config:\n"
        "    plugins:\n"
        "      - id: agent-instructions\n"
        f"{' ' * (6 + indent)}disabled: false\n"
        f"{' ' * (6 + indent)}config:\n"
        f"{' ' * (6 + indent + 2)}maxBytes: 65536\n"
    )
    del pad
    assert bg.parse_profile_maxbytes(text) == 65536


def test_profile_maxbytes_still_detects_disabled_true_at_wider_indent() -> None:
    text = (
        "- id: preset-standard\n"
        "  config:\n"
        "    plugins:\n"
        "      - id: agent-instructions\n"
        "            disabled: true\n"
        "            config:\n"
        "              maxBytes: 65536\n"
    )
    assert bg.parse_profile_maxbytes(text) is None


# ---------------------------------------------------------------------------
# 5b. InstructionGuard: transient-unreadable debounce + bounded on-demand re-check
# ---------------------------------------------------------------------------


def test_instruction_guard_debounces_a_transiently_unreadable_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile unreadable on the first pass but fixed within 200ms is NOT flagged unsafe."""
    import server

    profiles_dir = tmp_path / "profiles"
    profile = profiles_dir / "web"
    profile.mkdir(parents=True)
    patch_path = profile / "cordis.patch.yml"
    patch_path.write_text("[]\n", encoding="utf-8")  # unreadable on the first pass

    real_sleep = time.sleep
    rewritten = []

    def _fake_sleep(seconds: float) -> None:
        if not rewritten:
            patch_path.write_text(_PROFILE_TEMPLATE % "131072", encoding="utf-8")
            rewritten.append(True)
        real_sleep(0)  # keep the test fast; the debounce window itself is not under test

    monkeypatch.setattr(server.time, "sleep", _fake_sleep)
    monkeypatch.setattr(server, "GUARD_PROFILES_DIR", str(profiles_dir))
    monkeypatch.setattr(server, "GUARD_CANON", str(tmp_path / "missing-canon.md"))

    state, reasons, max_bytes, _warnings = server.GUARD._evaluate()

    assert rewritten, "the debounce path must attempt exactly one re-read"
    assert "PROFILE_MAXBYTES_UNREADABLE" not in " ".join(reasons)
    assert max_bytes == 131072
    assert state in ("unsafe", "ok")  # canon is missing in this fixture; only maxBytes is under test


def test_instruction_guard_debounces_migrated_profile_via_bundle_maxbytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Debounce re-read must recognize migrated dsh-project-instructions profiles too."""
    import json
    import server

    profiles_dir = tmp_path / "profiles"
    profile = profiles_dir / "desktop"
    profile.mkdir(parents=True)
    patch_path = profile / "cordis.patch.yml"
    patch_path.write_text(
        "- id: preset-standard\n"
        "  config:\n"
        "    plugins:\n"
        "    - id: agent-instructions\n"
        "      config: {maxBytes: 500000}\n",  # transiently broken on first pass
        encoding="utf-8",
    )
    (profile / "package.json").write_text(
        json.dumps(
            {
                "name": "dsh-profile-desktop",
                "dsh": {
                    "profile": {
                        "bundles": [
                            "@deepseek-ai/dsh-base",
                            "dsh-canon-section",
                            "dsh-project-instructions",
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    bundle_dir = profile / "node_modules" / "dsh-project-instructions"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "cordis.patch.yml").write_text(
        "- insert:\n"
        "    - id: project-instructions\n"
        "      name: dsh-project-instructions\n"
        "      config:\n"
        "        maxBytes: 500000\n"
        "        order: 9600\n",
        encoding="utf-8",
    )

    real_sleep = time.sleep
    rewritten = []

    def _fake_sleep(seconds: float) -> None:
        if not rewritten:
            patch_path.write_text(
                "- id: preset-standard\n"
                "  config:\n"
                "    plugins:\n"
                "    - id: persona\n"
                "      config:\n"
                "        prefix: x\n"
                "            # - id: agent-instructions\n"
                "            #   config:\n"
                "            #     maxBytes: 500000\n",
                encoding="utf-8",
            )
            rewritten.append(True)
        real_sleep(0)

    monkeypatch.setattr(server.time, "sleep", _fake_sleep)
    monkeypatch.setattr(server, "GUARD_PROFILES_DIR", str(profiles_dir))
    monkeypatch.setattr(server, "GUARD_CANON", str(tmp_path / "missing-canon.md"))

    _state, reasons, max_bytes, _warnings = server.GUARD._evaluate()

    assert rewritten
    assert "PROFILE_MAXBYTES_UNREADABLE" not in " ".join(reasons)
    assert max_bytes == 500000


def test_instruction_guard_debounce_skips_recovered_acp_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Debounce re-read must skip acp if it recovers to a valid non-instruction profile."""
    import json
    import server

    profiles_dir = tmp_path / "profiles"
    acp = profiles_dir / "acp"
    acp.mkdir(parents=True)
    acp_patch = acp / "cordis.patch.yml"
    acp_patch.write_text(
        "- {id: agent-instructions}\n",  # transiently broken/non-exempt on first pass
        encoding="utf-8",
    )
    (acp / "package.json").write_text(
        json.dumps(
            {
                "name": "dsh-profile-acp",
                "dsh": {
                    "profile": {
                        "bundles": [
                            "@deepseek-ai/dsh-base",
                            "@deepseek-ai/dsh-acp-app",
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # Second valid profile so the run is not empty/PROFILES_NOT_FOUND.
    web = profiles_dir / "web"
    web.mkdir(parents=True)
    (web / "cordis.patch.yml").write_text(_PROFILE_TEMPLATE % "131072", encoding="utf-8")

    real_sleep = time.sleep
    rewritten = []

    def _fake_sleep(seconds: float) -> None:
        if not rewritten:
            acp_patch.write_text(
                "# skills-sync\n"
                "- id: tool-skill\n"
                "  config:\n"
                "    catalogDescriptionMaxLength: 180\n",
                encoding="utf-8",
            )
            rewritten.append(True)
        real_sleep(0)

    monkeypatch.setattr(server.time, "sleep", _fake_sleep)
    monkeypatch.setattr(server, "GUARD_PROFILES_DIR", str(profiles_dir))
    monkeypatch.setattr(server, "GUARD_CANON", str(tmp_path / "missing-canon.md"))

    _state, reasons, max_bytes, _warnings = server.GUARD._evaluate()

    assert rewritten
    assert "PROFILE_MAXBYTES_UNREADABLE" not in " ".join(reasons)
    assert "profile=acp" not in " ".join(reasons)
    assert max_bytes == 131072
