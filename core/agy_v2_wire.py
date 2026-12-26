from __future__ import annotations

import json
import threading
from pathlib import Path

from core.agy_flag_config import read_agy_flag_bool
from core.agy_resume_policy import agy_resume_v2_enabled
from core.operation_ledger_v2 import (
    OP_LEDGER_V2_FLAG,
    OperationLedgerV2,
    agy_op_ledger_v2_enabled,
    resolve_ledger_v2_path,
)
from core.terminal_outcome_v2 import (
    LedgerAlreadyCompletedError,
    LedgerBlockedError,
    ResumeV2ConflictError,
    SubmissionUnknownError,
    TerminalOutcomeCode,
)
from core.tool_contract_v2 import (
    OPEN_TAG,
    TOOL_CONTRACT_V2_FLAG,
    ToolContractV2Config,
    parse_block_with_budget,
    parse_tool_block_v2,
    read_tool_contract_v2_config,
)


def is_tool_contract_v2_enabled() -> bool:
    return read_agy_flag_bool(TOOL_CONTRACT_V2_FLAG, default=False)

RESUME_V2_FLAG = "BRIDGE_AGY_RESUME_V2_ENABLED"

_LEDGER_LOCK = threading.Lock()
_shared_ledger: OperationLedgerV2 | None = None
_shared_ledger_path: Path | None = None
_recovered = False


def _split_open_tags(inner: str, open_tag: str) -> list[str]:
    if not open_tag:
        return [inner]

    segments: list[str] = []
    start = 0
    index = 0
    in_string = False
    escaped = False

    while index < len(inner):
        char = inner[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif inner.startswith(open_tag, index):
            segments.append(inner[start:index])
            index += len(open_tag)
            start = index
            continue
        elif char == '"':
            in_string = True
        index += 1

    segments.append(inner[start:])
    return segments


def parse_tool_block_if_v2(
    inner: str,
    *,
    config: ToolContractV2Config | None = None,
    v2_enabled: bool | None = None,
) -> tuple[bool, dict[str, object] | None]:
    enabled = is_tool_contract_v2_enabled() if v2_enabled is None else v2_enabled
    if not enabled:
        return False, None

    res = parse_tool_block_v2(inner, config or read_tool_contract_v2_config())
    if not res.tool_dispatch_allowed or len(res.calls) != 1:
        return True, None

    c = res.calls[0]
    return True, {"name": c.name, "arguments": json.loads(c.arguments_json)}


def parse_tool_blocks_if_v2(
    inner: str,
    *,
    open_tag: str = OPEN_TAG,
    config: ToolContractV2Config | None = None,
    v2_enabled: bool | None = None,
) -> tuple[bool, list[dict[str, object]] | None]:
    enabled = is_tool_contract_v2_enabled() if v2_enabled is None else v2_enabled
    if not enabled:
        return False, None

    cfg = config or read_tool_contract_v2_config()
    single = parse_tool_block_v2(inner, cfg)
    if single.tool_dispatch_allowed:
        return True, [
            {"name": c.name, "arguments": json.loads(c.arguments_json)}
            for c in single.calls
        ]

    if open_tag not in inner:
        return True, None

    segs = _split_open_tags(inner, open_tag)
    if len(segs) < 2 or len(segs) > cfg.max_calls:
        return True, None

    calls: list[dict[str, object]] = []
    keys_used = 0
    for seg in segs:
        res, keys_used = parse_block_with_budget(seg, cfg, keys_used=keys_used)
        if not res.tool_dispatch_allowed:
            return True, None
        calls.extend(
            {"name": c.name, "arguments": json.loads(c.arguments_json)}
            for c in res.calls
        )

    if len(calls) > cfg.max_calls:
        return True, None
    return True, calls


def get_shared_operation_ledger_v2(
    *, path: Path | None = None,
) -> OperationLedgerV2:
    global _shared_ledger, _shared_ledger_path, _recovered

    with _LEDGER_LOCK:
        if _shared_ledger is None:
            resolved = (path if path is not None else resolve_ledger_v2_path()).resolve()
            _shared_ledger = OperationLedgerV2(path=resolved)
            _shared_ledger_path = resolved
        elif path is not None and _shared_ledger_path is not None and path.resolve() != _shared_ledger_path:
            raise ValueError("shared OperationLedgerV2 already initialized with a different path")
        if _shared_ledger.is_enabled() and not _recovered:
            _shared_ledger.recover_on_restart()
            _recovered = True
        return _shared_ledger


def reset_shared_operation_ledger_v2_for_tests() -> None:
    global _shared_ledger, _shared_ledger_path, _recovered

    with _LEDGER_LOCK:
        _shared_ledger = None
        _shared_ledger_path = None
        _recovered = False


def map_v2_turn_error_outcome(exc: BaseException) -> dict[str, object] | None:
    if isinstance(
        exc,
        (
            LedgerAlreadyCompletedError,
            LedgerBlockedError,
            ResumeV2ConflictError,
            SubmissionUnknownError,
        ),
    ):
        return {
            "http_status": exc.outcome.http_status,
            "headers": exc.outcome.headers_dict(),
            "wire": exc.outcome.to_wire_dict(),
        }
    return None


def persist_v2_post_reserved_error(
    ledger: OperationLedgerV2 | None,
    operation_id: str,
    outcome_code: TerminalOutcomeCode | None,
) -> bool:
    if ledger is None or not operation_id:
        return False
    if outcome_code is None or outcome_code is TerminalOutcomeCode.SUBMISSION_UNKNOWN:
        return bool(ledger.mark_submission_unknown(operation_id))
    return bool(ledger.mark_terminal(operation_id, outcome_code))


def format_v2_effective_flags() -> dict[str, bool]:
    return {
        TOOL_CONTRACT_V2_FLAG: is_tool_contract_v2_enabled(),
        OP_LEDGER_V2_FLAG: agy_op_ledger_v2_enabled(),
        RESUME_V2_FLAG: agy_resume_v2_enabled(),
    }
