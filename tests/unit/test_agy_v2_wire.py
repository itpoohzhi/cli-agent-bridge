from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest

from core.agy_v2_wire import (
    RESUME_V2_FLAG,
    format_v2_effective_flags,
    get_shared_operation_ledger_v2,
    map_v2_turn_error_outcome,
    parse_tool_block_if_v2,
    parse_tool_blocks_if_v2,
    persist_v2_post_reserved_error,
    reset_shared_operation_ledger_v2_for_tests,
)
from core.operation_ledger_v2 import OP_LEDGER_V2_FLAG, OperationLedgerV2
from core.terminal_outcome_v2 import (
    LedgerBlockedError,
    ResumeV2ConflictError,
    SubmissionUnknownError,
    TerminalOutcomeCode,
    resolve_outcome,
)
from core.tool_contract_v2 import TOOL_CONTRACT_V2_FLAG, ToolContractV2Config

_OPEN_TAG: Final[str] = "<" + "tool_call>"
_CLOSE_TAG: Final[str] = "</" + "tool_call>"


def _set_flags(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    **flags: bool,
) -> Path:
    cfg_path = tmp_path / "agy.json"
    cfg_path.write_text(json.dumps(flags), encoding="utf-8")
    monkeypatch.setenv("AGY_BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg_path))
    for key in (TOOL_CONTRACT_V2_FLAG, OP_LEDGER_V2_FLAG, RESUME_V2_FLAG):
        monkeypatch.delenv(key, raising=False)
    return cfg_path


@pytest.fixture(autouse=True)
def _reset_shared_ledger() -> Iterator[None]:
    reset_shared_operation_ledger_v2_for_tests()
    yield
    reset_shared_operation_ledger_v2_for_tests()


def test_flags_default_off_and_zero_io(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _set_flags(monkeypatch, tmp_path)
    assert RESUME_V2_FLAG == "BRIDGE_AGY_RESUME_V2_ENABLED"
    effective = format_v2_effective_flags()
    assert len(effective) == 3
    assert all(value is False for value in effective.values())
    sample = '{"name":"read_file","arguments":{"path":"a"}}'
    assert parse_tool_block_if_v2(sample) == (False, None)
    assert parse_tool_blocks_if_v2(sample, open_tag=_OPEN_TAG) == (False, None)
    db_path = tmp_path / "l.sqlite3"
    ledger = get_shared_operation_ledger_v2(path=db_path)
    assert isinstance(ledger, OperationLedgerV2)
    assert ledger.is_enabled() is False
    assert not db_path.exists()


@pytest.mark.parametrize(
    ("case", "bad_inner"),
    [
        ("invalid_escape", '{"name":"read_file","arguments":{"path":"a\\x20b"}}'),
        (
            "trailing_after_json",
            '{"name":"read_file","arguments":{"path":"a"}} trailing',
        ),
        (
            "duplicate_key",
            '{"name":"read_file","name":"other","arguments":{"path":"a"}}',
        ),
        ("wrong_envelope_other", '{"foo":1}'),
        (
            "unexpected_service_tag",
            _CLOSE_TAG + '{"name":"read_file","arguments":{"path":"a"}}',
        ),
    ],
)
def test_v2_block_accept_and_rejects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: str,
    bad_inner: str,
) -> None:
    _set_flags(monkeypatch, tmp_path, **{TOOL_CONTRACT_V2_FLAG: True})
    valid = '{"name":"read_file","arguments":{"path":"a"}}'
    assert parse_tool_block_if_v2(valid) == (
        True,
        {"name": "read_file", "arguments": {"path": "a"}},
    )
    assert parse_tool_block_if_v2(bad_inner) == (True, None), case


def test_v2_blocks_multi_call_and_limits(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _set_flags(monkeypatch, tmp_path, **{TOOL_CONTRACT_V2_FLAG: True})
    seg1 = '{"name":"read_file","arguments":{"a":1,"b":2,"c":3}}'
    seg2 = '{"name":"read_file","arguments":{"d":4,"e":5,"f":6}}'
    multi = seg1 + _OPEN_TAG + seg2
    ok_cfg = ToolContractV2Config(max_calls=2, max_keys=12)
    assert parse_tool_blocks_if_v2(multi, open_tag=_OPEN_TAG, config=ok_cfg) == (
        True,
        [
            {"name": "read_file", "arguments": {"a": 1, "b": 2, "c": 3}},
            {"name": "read_file", "arguments": {"d": 4, "e": 5, "f": 6}},
        ],
    )
    calls_cfg = ToolContractV2Config(max_calls=1, max_keys=12)
    assert parse_tool_blocks_if_v2(multi, open_tag=_OPEN_TAG, config=calls_cfg) == (
        True,
        None,
    )
    keys_cfg = ToolContractV2Config(max_calls=2, max_keys=5)
    assert parse_tool_blocks_if_v2(multi, open_tag=_OPEN_TAG, config=keys_cfg) == (
        True,
        None,
    )
    embedded = f'{{"name":"write_file","arguments":{{"text":"a {_OPEN_TAG} b"}}}}'
    assert parse_tool_blocks_if_v2(embedded, open_tag=_OPEN_TAG, config=ok_cfg) == (
        True,
        [{"name": "write_file", "arguments": {"text": f"a {_OPEN_TAG} b"}}],
    )


def test_shared_ledger_singleton_recovers_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls = 0
    original_recover = OperationLedgerV2.recover_on_restart

    def _counting_recover(self: OperationLedgerV2) -> int:
        nonlocal calls
        calls += 1
        return original_recover(self)

    monkeypatch.setattr(OperationLedgerV2, "recover_on_restart", _counting_recover)
    _set_flags(monkeypatch, tmp_path, **{OP_LEDGER_V2_FLAG: True})
    db_path = tmp_path / "shared.sqlite3"
    first = get_shared_operation_ledger_v2(path=db_path)
    second = get_shared_operation_ledger_v2(path=db_path)
    assert first is second
    assert calls == 1


def test_map_v2_turn_error_outcome(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _set_flags(monkeypatch, tmp_path)
    conflict = map_v2_turn_error_outcome(
        ResumeV2ConflictError(resolve_outcome(TerminalOutcomeCode.RESUME_CONFLICT))
    )
    assert conflict is not None
    assert conflict["http_status"] == 409
    headers = conflict["headers"]
    assert isinstance(headers, dict)
    assert headers["X-Resume-Reset"] == "cold"

    unknown = map_v2_turn_error_outcome(
        SubmissionUnknownError(
            resolve_outcome(TerminalOutcomeCode.SUBMISSION_UNKNOWN)
        )
    )
    assert unknown is not None
    assert unknown["http_status"] == 502

    blocked = map_v2_turn_error_outcome(
        LedgerBlockedError(
            resolve_outcome(TerminalOutcomeCode.QUEUE_OVERFLOW),
            submit_count=0,
        )
    )
    assert blocked is not None
    assert blocked["http_status"] == 503
    assert map_v2_turn_error_outcome(RuntimeError("x")) is None


def test_persist_v2_post_reserved_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _set_flags(monkeypatch, tmp_path, **{OP_LEDGER_V2_FLAG: True})
    ledger = OperationLedgerV2(tmp_path / "persist.sqlite3")
    assert persist_v2_post_reserved_error(None, "op-1", None) is False
    assert persist_v2_post_reserved_error(ledger, "", None) is False
    assert ledger.reserve("op-1", "d1").allowed is True
    assert persist_v2_post_reserved_error(ledger, "op-1", None) is True
    rec_unknown = ledger.get_record("op-1")
    assert rec_unknown is not None
    assert rec_unknown.phase.name == "SUBMISSION_UNKNOWN"
    assert rec_unknown.outcome_code == TerminalOutcomeCode.SUBMISSION_UNKNOWN.value
    assert rec_unknown.submit_count == 1
    assert (
        persist_v2_post_reserved_error(ledger, "op-1", TerminalOutcomeCode.TURN_FAILED)
        is True
    )
    rec_failed = ledger.get_record("op-1")
    assert rec_failed is not None
    assert rec_failed.phase.name == "TERMINAL"
    assert rec_failed.outcome_code == TerminalOutcomeCode.TURN_FAILED.value
    assert rec_failed.submit_count == 1


def test_default_open_tag_matches_explicit_and_single_flag_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _set_flags(monkeypatch, tmp_path, **{TOOL_CONTRACT_V2_FLAG: True})
    seg1 = '{"name":"read_file","arguments":{"path":"a"}}'
    seg2 = '{"name":"read_file","arguments":{"path":"b"}}'
    multi = seg1 + _OPEN_TAG + seg2
    assert parse_tool_blocks_if_v2(multi) == parse_tool_blocks_if_v2(multi, open_tag=_OPEN_TAG)
    assert parse_tool_block_if_v2(seg1, v2_enabled=False) == (False, None)
    assert parse_tool_blocks_if_v2(multi, v2_enabled=False) == (False, None)


def test_shared_ledger_rejects_conflicting_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _set_flags(monkeypatch, tmp_path, **{OP_LEDGER_V2_FLAG: True})
    get_shared_operation_ledger_v2(path=tmp_path / "a.sqlite3")
    with pytest.raises(ValueError, match="different path"):
        get_shared_operation_ledger_v2(path=tmp_path / "b.sqlite3")

