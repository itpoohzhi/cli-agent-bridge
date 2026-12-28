"""Protocol policies, retry ingress and the registry of single state owners."""
from __future__ import annotations

import hashlib
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import cast

from core.operation_ledger import AttemptOptions, LedgerConfig
from core.sse_terminal_contract import EmissionState, TerminalReasonCode


TYPED_TOOL_ERROR_ENV = "BRIDGE_SSE_TYPED_TOOL_ERROR_ENABLED"


def is_typed_tool_error_enabled(
    env: Mapping[str, str] | None = None,
    dynamic: Mapping[str, object] | None = None,
) -> bool:
    source = os.environ if env is None else env
    value: object = source.get(TYPED_TOOL_ERROR_ENV)
    if TYPED_TOOL_ERROR_ENV not in source and dynamic is not None:
        value = dynamic.get(TYPED_TOOL_ERROR_ENV)
    return value is True or (
        isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"}
    )


@dataclass(frozen=True, slots=True)
class SlotRetentionVerdict:
    keep_slot: bool
    reason: str


def should_keep_slot_on_parse_error(
    *,
    is_alive: bool,
    owns_slot: bool,
    lane_poisoned: bool,
    clean_boundary: bool,
    parse_error: bool,
    typed_error_enabled: bool,
) -> SlotRetentionVerdict:
    if not typed_error_enabled:
        return SlotRetentionVerdict(False, "disabled")
    if not parse_error:
        return SlotRetentionVerdict(False, "not_parse_error")
    if not is_alive:
        return SlotRetentionVerdict(False, "dead_transport")
    if not owns_slot:
        return SlotRetentionVerdict(False, "not_owner")
    if lane_poisoned:
        return SlotRetentionVerdict(False, "lane_poisoned")
    if not clean_boundary:
        return SlotRetentionVerdict(False, "dirty_boundary")
    return SlotRetentionVerdict(True, "ok")


def is_parse_error_payload(out: Mapping[str, object]) -> bool:
    if out.get("error_kind") == "tool_parse_error":
        return True
    err = str(out.get("err") or "")
    return any(marker in err for marker in ("malformed tool_call", "tool_parse_error", "LiveParserError"))


def build_sse_terminal_error(
    out: Mapping[str, object],
    label: str,
    *,
    typed_enabled: bool | None = None,
) -> dict[str, object]:
    if typed_enabled is None:
        typed_enabled = is_typed_tool_error_enabled()
    if typed_enabled and is_parse_error_payload(out):
        return {
            "message": f"{label} tool_call parse error",
            "detail": str(out.get("err"))[:500],
            "type": TerminalReasonCode.TOOL_PARSE_ERROR.value,
            "reason_code": TerminalReasonCode.TOOL_PARSE_ERROR.value,
            "retryable": False,
            "code": 502,
        }
    return {
        "message": f"{label} exec exited rc={out.get('rc')}",
        "detail": str(out.get("err"))[:500],
        "type": "proxy_error",
        "code": 502,
    }


@dataclass(frozen=True)
class StateOwnerEntry:
    domain: str
    single_owner: str
    persisted_in: str
    forbidden_secondary_owners: tuple[str, ...] = ()


STATE_OWNER_TABLE: Mapping[str, StateOwnerEntry] = MappingProxyType({
    'retry_budget_and_operation_ledger': StateOwnerEntry(
        'retry_budget_and_operation_ledger', 'main-bridge', 'SQLite WAL core/operation_ledger.py',
        ('agy-bridge', 'deepseek-harness', 'model-georouter')),
    'sse_framing_and_tool_delta': StateOwnerEntry(
        'sse_framing_and_tool_delta', 'core/sse_tool_delta_split.py + core/stream_resilience_runtime.py', 'request'),
    'terminal_error_contract': StateOwnerEntry(
        'terminal_error_contract', 'core/sse_terminal_contract.py', 'request'),
    'compaction_thresholds': StateOwnerEntry(
        'compaction_thresholds', 'deepseek-harness/configs/dsh-projection.yaml', 'configuration'),
})


@dataclass(frozen=True)
class MalformedToolDecision:
    should_retry: bool
    action: str
    reason_code: TerminalReasonCode | None


def decide_malformed_tool_action(emission_state: EmissionState, parse_error: bool) -> MalformedToolDecision:
    if not parse_error:
        return MalformedToolDecision(False, 'OK', None)
    if emission_state == EmissionState.NONE:
        return MalformedToolDecision(True, 'RETRY_PRE_EMISSION', TerminalReasonCode.TOOL_PARSE_ERROR)
    if emission_state == EmissionState.REASONING:
        return MalformedToolDecision(False, 'TERMINAL_ERROR_AFTER_REASONING', TerminalReasonCode.TOOL_PARSE_ERROR)
    return MalformedToolDecision(False, 'TERMINAL_ERROR_POST_EMISSION_NO_RETRY', TerminalReasonCode.TOOL_PARSE_ERROR)


@dataclass(frozen=True)
class RetryContext:
    operation_id: str
    request_id: str
    body_sha256: str
    options: AttemptOptions
    retry_owner: str = ''
    request_hash: str = ''


def _headers(headers: Mapping[str, str] | Iterable[tuple[str, str]]) -> dict[str, str]:
    normalized: dict[str, str] = {}
    pairs = cast(Mapping[str, str], headers).items() if isinstance(headers, Mapping) else headers
    for key, value in pairs:
        name = key.lower()
        if not name.startswith("x-bridge-"):
            continue
        if name in normalized and normalized[name] != value:
            raise ValueError('conflicting retry headers')
        normalized[name] = value
    return normalized


def _budget(value: str | None) -> int | None:
    if value is None:
        return None
    if not value.isascii() or not value.isdecimal():
        return 1
    try:
        return min(int(value), LedgerConfig().hard_attempt_cap)
    except (ValueError, OverflowError):
        return 1


def extract_retry_context(headers: Mapping[str, str] | Iterable[tuple[str, str]], body_bytes: bytes,
                          trusted_caller: bool = False) -> RetryContext:
    values = _headers(headers)
    digest = hashlib.sha256(body_bytes).hexdigest()
    supplied_hash = values.get('x-bridge-request-hash', '')
    budget = _budget(values.get('x-bridge-retry-budget'))
    mismatch = bool(supplied_hash and supplied_hash != digest)
    return RetryContext(
        values.get('x-bridge-operation-id', ''), values.get('x-bridge-request-id', ''), digest,
        AttemptOptions(budget, trusted_caller, mismatch), values.get('x-bridge-retry-owner', ''), supplied_hash)


def build_downstream_retry_headers(operation_id: str, attempt: int,
                                   owner: str = 'main-bridge') -> dict[str, str]:
    if any(ord(char) < 32 or ord(char) > 126 for char in owner):
        raise ValueError('invalid owner header')
    headers = {'X-Bridge-No-Retry': '1', 'X-Bridge-Retry-Budget': '0',
               'X-Bridge-Retry-Owner': owner, 'X-Bridge-Retry-Attempt': str(attempt)}
    if operation_id:
        if any(ord(char) < 32 or ord(char) > 126 for char in operation_id):
            raise ValueError('invalid operation id header')
        headers['X-Bridge-Operation-Id'] = operation_id
    return headers
