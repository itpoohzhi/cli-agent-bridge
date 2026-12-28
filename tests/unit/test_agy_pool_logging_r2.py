from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from adapters.agy_adapter import AgyBackendAdapter
from adapters.agy_live_bridge import log_effective_policy_if_enabled
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_eligibility import (
    bind_log_model_checker,
    classify_eligibility,
    log_pool_decision,
    sanitize_model_for_log,
)
from adapters.stdio_drivers.agy_pool_session import PoolFrame
from adapters.stdio_drivers.agy_stream_driver import _log_frame_decision
from core.agy_resident_home import PoolPolicy
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import TurnContext
from core.resident_identity import ResidentIdentity
from core.telemetry_log_wiring import (
    RESIDENT_INFO_LOGGERS,
    configure_resident_info_loggers,
)

MODEL = "gemini-4-neon"
CHAT = "chat-42"
SESSION = "sess-9"
CONVERSATION = "conv-7"
HEADER_SESSION = "hdr-sess"
PROMPT = "private-prompt-never-log"
SECRET = "secret-credential-never-log"


def _identity(conversation_id: str, ephemeral: bool) -> ResidentIdentity:
    if not conversation_id:
        return ResidentIdentity("owner", "", True, "", "t", "agy", "", "h")
    return ResidentIdentity("owner", conversation_id, ephemeral, "", "t", "agy", "", SESSION)


def _context(
    *,
    model: str = MODEL,
    conversation_id: str = CONVERSATION,
    ephemeral: bool = False,
    scoped: bool = True,
    chat: str = CHAT,
) -> TurnContext:
    headers = {
        "X-DSH-Chat-ID": chat,
        "X-Session-Id": HEADER_SESSION,
        "Authorization": f"Bearer {SECRET}",
    }
    identity = _identity(conversation_id, ephemeral) if scoped else None
    return TurnContext(
        model=model,
        effort="high",
        prompt=PROMPT,
        owner_hash="owner",
        handler=SimpleNamespace(headers=headers),
        conversation_id=conversation_id,
        conversation_ephemeral=ephemeral,
        resident_identity=identity,
    )


def pool_case(
    *, conversation_id: str, scoped: bool, ephemeral: bool = False, chat: str = "chat-1",
) -> SimpleNamespace:
    ctx = _context(
        conversation_id=conversation_id, ephemeral=ephemeral, scoped=scoped, chat=chat,
    )
    return SimpleNamespace(ctx=ctx, driver=AgyStreamJsonDriver(), policy=PoolPolicy())


@pytest.mark.parametrize(
    ("ephemeral", "conversation_id", "scoped", "expected_source"),
    [
        pytest.param(False, "", False, None, id="persistent-no-identity"),
        pytest.param(False, "", True, None, id="persistent-empty-identity"),
        pytest.param(False, "chat-1", True, "scoped", id="persistent-scoped"),
        pytest.param(True, "", False, "chat_header", id="ephemeral-header"),
    ],
)
def test_non_ephemeral_conversation_matrix(
    ephemeral: bool,
    conversation_id: str,
    scoped: bool,
    expected_source: str | None,
) -> None:
    case = pool_case(conversation_id=conversation_id, ephemeral=ephemeral, scoped=scoped)
    decision = classify_eligibility(case.ctx, case.driver, case.policy, check_frame=False)
    if expected_source is None:
        assert not decision.eligible
        assert decision.reason == "non_ephemeral_conversation"
    else:
        assert decision.eligible
        assert decision.affinity_src == expected_source


def _known(model: str) -> bool:
    return model == MODEL


def _catalog() -> dict[str, object]:
    return {"models": {MODEL: {"id": MODEL, "backend": "agy", "context_window": 1_000_000}}}


def test_model_redaction_against_identifiers_and_catalog() -> None:
    for value in (CHAT, SESSION, CONVERSATION, HEADER_SESSION, "evil\naction=hit_cold"):
        ctx = _context(model=value)
        assert sanitize_model_for_log(ctx) == "invalid", repr(value)
        assert sanitize_model_for_log(ctx, is_known_model=lambda _m: True) == "invalid"

    unknown = _context(model="unlisted-model")
    assert sanitize_model_for_log(unknown, is_known_model=_known) == "invalid"
    assert sanitize_model_for_log(_context(), is_known_model=_known) == MODEL

    with bind_log_model_checker(_known):
        assert sanitize_model_for_log(_context()) == MODEL
        assert sanitize_model_for_log(_context(model=CHAT)) == "invalid"
        assert sanitize_model_for_log(_context(model="unlisted")) == "invalid"
        with bind_log_model_checker(None):
            for value in (CHAT, "sk-prod-ABC123", "AIzaSyDummy123456", "12345678-1234-1234-1234-1234567890ab", "a" * 49):
                assert sanitize_model_for_log(_context(model=value)) == "invalid", repr(value)
        assert sanitize_model_for_log(unknown) == "invalid"

    adapter = cast(Any, AgyBackendAdapter)(catalog_source=_catalog)
    assert adapter._is_known_pool_model("gemini-4-neon-high") is True
    assert adapter._is_known_pool_model("chat-1") is False
    checker = adapter._pool_model_checker()
    assert checker is not None and checker(MODEL)
    without_catalog = cast(Any, AgyBackendAdapter)()
    no_cat = without_catalog._pool_model_checker()
    assert no_cat is not None and not no_cat("sk-prod-ABC123") and not no_cat(MODEL)


def test_multi_chunk_prefix_guard_catches_split_t1_prefix(tmp_path: Path) -> None:
    from adapters.stdio_drivers.agy_pool_reasoning import PoolReasoningLane, ResumeFloor, SlotReasoningState
    from core.agy_reasoning_fsm import EmitReasoningDelta

    state = SlotReasoningState(
        home_dir=tmp_path, cid="cid-1", generation=1,
        t1_delivered_texts=frozenset({"Previously delivered reasoning text"}),
    )
    floor = ResumeFloor(start_idx=1, generation=2, epoch=2, cid="cid-1", db_identity=None)
    lane = PoolReasoningLane(
        state, epoch=2, on_emit=lambda _t: True,
        policy_eval=cast(Any, lambda: SimpleNamespace(enabled=True)), warm_floor=floor,
    )
    cast(Any, lane)._handle_effects([EmitReasoningDelta(1, "Previous", 2, True)])
    cast(Any, lane)._handle_effects([EmitReasoningDelta(1, "ly deliv", 2, False)])
    assert lane.late_commit_detected is True and lane.retire_required is True


@contextmanager
def _isolated_loggers() -> Iterator[tuple[logging.Logger, ...]]:
    loggers = tuple(logging.getLogger(name) for name in RESIDENT_INFO_LOGGERS)
    saved = [
        (logger, logger.handlers[:], logger.level, logger.propagate, logger.disabled)
        for logger in loggers
    ]
    try:
        for logger in loggers:
            for handler in logger.handlers[:]:
                logger.removeHandler(handler)
            logger.disabled = False
            logger.propagate = True
            logger.setLevel(logging.WARNING)
        yield loggers
    finally:
        for logger, handlers, level, propagate, disabled in saved:
            for handler in logger.handlers[:]:
                logger.removeHandler(handler)
                if handler not in handlers:
                    handler.close()
            for handler in handlers:
                logger.addHandler(handler)
            logger.setLevel(level)
            logger.propagate = propagate
            logger.disabled = disabled


class _RootCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.name in RESIDENT_INFO_LOGGERS:
            self.records.append(record)


def _assert_safe_lines(path: Path) -> None:
    contents = path.read_text(encoding="utf-8")
    lines = contents.splitlines()
    assert [line.partition(" ")[0] for line in lines] == [
        "agy_resident_pool_decision",
        "agy_resume_info_probe",
        "agy_resident_frame_decision",
        "agy_effective_policy",
    ]
    assert MODEL in lines[0]
    assert "'encoded_frame_bytes': 113070" in lines[2]
    assert "'fallback_category': 'frame_oversize'" in lines[2]
    assert "'D': True" in lines[3]
    for forbidden in (
        PROMPT, SECRET, CHAT, SESSION, CONVERSATION, HEADER_SESSION,
        "session_id", "chat_id", "Authorization",
    ):
        assert forbidden not in contents


def test_configure_resident_info_loggers_single_record_in_rotating_sink(
    tmp_path: Path,
) -> None:
    path = tmp_path / "bridge.log"
    rotating = RotatingFileHandler(path, maxBytes=65536, backupCount=2, encoding="utf-8")
    destination = logging.Logger("test.resident.rotating", logging.INFO)
    destination.propagate = False
    destination.addHandler(rotating)
    capture = _RootCapture()
    root = logging.getLogger()
    root.addHandler(capture)

    def sink(message: str) -> None:
        destination.info("%s", message)

    try:
        with _isolated_loggers() as loggers:
            assert configure_resident_info_loggers(sink) == loggers
            assert configure_resident_info_loggers(sink) == loggers
            assert all(logger.isEnabledFor(logging.INFO) for logger in loggers)
            assert not any(logger.propagate for logger in loggers)
            with bind_log_model_checker(_known):
                log_pool_decision(
                    _context(), "scoped", "hit_cold", "eligible",
                    delta_len=17, frame_bytes=128,
                )
            logging.getLogger("adapters.agy_turn_resume").info("agy_resume_info_probe")
            policy = AgyTurnPolicy(diagnostics_enabled=True, sources=(("diagnostics", SECRET),))
            _log_frame_decision(
                PoolFrame(reason="frame_oversize", encoded_frame_bytes=113070),
                action="fallback", policy=PoolPolicy(), turn_policy=policy,
            )
            log_effective_policy_if_enabled(policy)
            rotating.flush()
            assert capture.records == []
            _assert_safe_lines(path)
            assert tuple(logger.name for logger in loggers) == (
                "adapters.agy_turn_resume",
                "adapters.stdio_drivers.agy_pool_eligibility",
                "adapters.stdio_drivers.agy_stream_driver",
                "adapters.agy_live_bridge",
            )
    finally:
        root.removeHandler(capture)
        capture.close()
        destination.removeHandler(rotating)
        rotating.close()
