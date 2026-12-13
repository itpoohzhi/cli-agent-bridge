"""Protocol policies, retry ingress and the registry of single state owners."""
from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import cast

from core.operation_ledger import AttemptOptions, LedgerConfig
from core.sse_terminal_contract import EmissionState, TerminalReasonCode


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
