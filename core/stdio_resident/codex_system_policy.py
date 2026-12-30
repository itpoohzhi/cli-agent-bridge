"""Native Codex system instructions and deterministic thread policy identity."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Final, cast

from core.claude_system_prompt import extract_leading_system_prompt
from core.stdio_resident.gateway_policy import resolve_live_flag_state

NATIVE_SYSTEM_INSTRUCTIONS_ENV: Final[str] = "BRIDGE_CODEX_NATIVE_SYSTEM_INSTRUCTIONS_ENABLED"
_ROLE_HEADER_RE: Final[re.Pattern[str]] = re.compile(
    r"\[(?:system|user|assistant|developer|tool(?:[ \t]+result[^\r\n\]]*)?|attachments)\](?:\r?\n|$)",
    re.IGNORECASE,
)


def read_native_system_flag(
    env: Mapping[str, str] | None = None,
    *,
    dynamic_config_reader: Callable[[], Mapping[str, object] | None] | None = None,
) -> bool:
    """Resolve the live flag, failing closed when configuration cannot be read."""
    try:
        enabled, _source = resolve_live_flag_state(
            NATIVE_SYSTEM_INSTRUCTIONS_ENV,
            environ=env,
            dynamic_config_reader=dynamic_config_reader,
        )
        return enabled is True
    except Exception:
        return False


def extract_codex_caller_system(messages: object) -> str:
    """Extract only the leading caller system/developer messages."""
    if not isinstance(messages, (list, tuple)):
        return ""
    records = [
        dict(cast(Mapping[str, object], message))
        for message in cast(Sequence[object], messages)
        if isinstance(message, Mapping)
    ]
    extracted = extract_leading_system_prompt(records)
    return extracted.system_text or ""


def compose_codex_instructions(
    *,
    base_suppression: str,
    dev_suppression: str,
    caller_system: str,
    native_enabled: bool,
) -> tuple[str, str]:
    """Preserve suppression instructions byte-for-byte on the legacy path."""
    if not native_enabled or not caller_system.strip():
        return base_suppression, dev_suppression
    return base_suppression, f"{dev_suppression}\n\n{caller_system.strip()}"


def strip_leading_system_block(prompt: str, caller_system: str) -> str:
    """Remove an exact leading caller block without rewriting the remaining bytes."""
    caller = caller_system.strip()
    if not prompt or not caller or "# Tool calling protocol" in caller:
        return prompt

    # Compare normalized lines while retaining offsets into the original prompt.
    prefix = "[system]\n" + caller.replace("\r\n", "\n")
    offset = 0
    for line in prefix.split("\n"):
        end = prompt.find("\n", offset)
        if end < 0 or prompt[offset:end].removesuffix("\r") != line:
            return prompt
        offset = end + 1

    remainder = prompt[offset:]
    if remainder.startswith(("\n", "\r\n")):
        remainder = remainder.partition("\n")[2]
    if not _ROLE_HEADER_RE.match(remainder):
        return prompt
    return remainder if remainder.strip() else prompt


def compute_codex_policy_fp(
    *,
    base_instructions: str | None,
    developer_instructions: str | None,
    suppress_tools: bool,
    zero_canon: bool,
    native_enabled: bool,
    mcp_policy_fp: str = "",
) -> str:
    """Fingerprint the effective thread instructions and policy switches."""
    policy: dict[str, object] = {
        "v": 1,
        "suppress_tools": suppress_tools,
        "zero_canon": zero_canon,
        "native_enabled": native_enabled,
        "base_instructions": base_instructions or "",
        "developer_instructions": developer_instructions or "",
    }
    if mcp_policy_fp:
        policy["mcp_policy_fp"] = mcp_policy_fp
    canonical = json.dumps(policy, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def should_restart_for_policy_drift(
    *,
    state_policy_fp: str,
    desired_policy_fp: str,
    state_suppress: bool,
    desired_suppress: bool,
    explicit_new_thread: bool,
) -> bool:
    """Compare known policies without forcing a restart for legacy empty fingerprints."""
    return (
        explicit_new_thread
        or state_suppress != desired_suppress
        or (bool(state_policy_fp) and state_policy_fp != desired_policy_fp)
    )


def can_reuse_codex_policy(
    *,
    explicit_new_thread: bool,
    state_suppress_tools: bool,
    desired_suppress_tools: bool,
    state_policy_fp: str,
    desired_policy_fp: str,
    state_mcp_policy_fp: str,
    desired_mcp_policy_fp: str,
    override_without_directive: bool,
    native_enabled: bool,
    thread_native_promoted: bool,
) -> bool:
    if state_mcp_policy_fp != desired_mcp_policy_fp:
        return False
    effective_state_fp = (
        ""
        if override_without_directive and not native_enabled and not thread_native_promoted
        else state_policy_fp
    )
    return not should_restart_for_policy_drift(
        state_policy_fp=effective_state_fp,
        desired_policy_fp=desired_policy_fp,
        state_suppress=state_suppress_tools,
        desired_suppress=desired_suppress_tools,
        explicit_new_thread=explicit_new_thread,
    )
