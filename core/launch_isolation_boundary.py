"""Portable launch isolation policy and argv verifier shared by all lanes.

Pure decision logic: no I/O, no process spawning, no adapter imports.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Final, Literal

from core.turn_outcome_contract import IsolationMode

EMULATE_ISOLATION_SETTINGS_JSON: Final[str] = (
    '{"allowNonWorkspaceAccess":false,"permissions":{"allow":[],"deny":["*"]},'
    '"toolPermission":"request-review","trustedWorkspaces":[]}'
)

LaunchLane = Literal["cold", "fallback", "resident", "standby", "zero_canon"]
IsolationVerdictKind = Literal[
    "ok", "audit_violation", "enforced_refusal", "images_refused"
]

_ARGV_TERMINATOR: Final[str] = "--"
_MODE_FLAG: Final[str] = "--mode"
_MODE_VALUE: Final[str] = "plan"
_SETTINGS_FLAG: Final[str] = "--settings"
_NO_SLASH_FLAG: Final[str] = "--disable-slash-commands"
_VALUE_FLAGS: Final[frozenset[str]] = frozenset({_MODE_FLAG, _SETTINGS_FLAG})
_OWNED_FLAGS: Final[frozenset[str]] = _VALUE_FLAGS | {_NO_SLASH_FLAG}

_REASON_IMAGES: Final[str] = "emulate_images_requires_opt_in"
_REASON_MISSING_FLAGS: Final[str] = "isolation_argv_missing_flags"


@dataclass(frozen=True, slots=True)
class LaunchIsolationRequest:
    """Inputs that fully determine the isolation policy for one launch."""

    lane: LaunchLane
    emulate_tools: bool
    has_images: bool = False
    has_documents: bool = False
    zero_canon: bool = False
    mode: IsolationMode = "off"
    allow_emulate_images: bool = False


@dataclass(frozen=True, slots=True)
class IsolationDecision:
    """Outcome of policy evaluation or argv verification."""

    allowed: bool
    verdict: IsolationVerdictKind
    should_isolate_argv: bool
    isolation_tag: str
    fingerprint: str
    reason: str = ""
    missing_flags: tuple[str, ...] = ()


def compute_isolation_fingerprint(
    req: LaunchIsolationRequest, *, should_isolate: bool, tag: str
) -> str:
    """Return a length-prefixed SHA-256 hex digest of the policy inputs."""
    fields: tuple[str | bool, ...] = (
        req.lane,
        req.emulate_tools,
        req.has_images,
        req.has_documents,
        req.zero_canon,
        req.mode,
        req.allow_emulate_images,
        should_isolate,
        tag,
    )
    digest = hashlib.sha256()
    for field in fields:
        encoded = str(field).encode("utf-8")
        digest.update(f"{len(encoded)}:".encode("ascii"))
        digest.update(encoded)
    return digest.hexdigest()


def _ok_decision(
    req: LaunchIsolationRequest, *, should_isolate: bool, tag: str
) -> IsolationDecision:
    return IsolationDecision(
        allowed=True,
        verdict="ok",
        should_isolate_argv=should_isolate,
        isolation_tag=tag,
        fingerprint=compute_isolation_fingerprint(
            req, should_isolate=should_isolate, tag=tag
        ),
    )


def _images_decision(req: LaunchIsolationRequest) -> IsolationDecision:
    enforce = req.mode == "enforce"
    tag = "emulate_images_blocked" if enforce else "emulate_images_audit"
    return IsolationDecision(
        allowed=not enforce,
        verdict="images_refused" if enforce else "audit_violation",
        should_isolate_argv=True,
        isolation_tag=tag,
        fingerprint=compute_isolation_fingerprint(req, should_isolate=True, tag=tag),
        reason=_REASON_IMAGES,
    )


def evaluate_launch_isolation(req: LaunchIsolationRequest) -> IsolationDecision:
    """Evaluate the isolation policy for a launch request."""
    if req.mode == "off":
        return _ok_decision(req, should_isolate=False, tag="off")
    if req.zero_canon:
        return _ok_decision(req, should_isolate=True, tag="zero_canon")
    if not req.emulate_tools:
        return _ok_decision(req, should_isolate=False, tag="off")
    if req.has_images and not req.allow_emulate_images:
        return _images_decision(req)
    return _ok_decision(req, should_isolate=True, tag="emulate_no_attachments")


def _split_argv(argv: Sequence[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split argv into (before terminator, terminator and everything after)."""
    tokens = tuple(argv)
    if _ARGV_TERMINATOR not in tokens:
        return tokens, ()
    index = tokens.index(_ARGV_TERMINATOR)
    return tokens[:index], tokens[index:]


def _strip_owned_flags(head: tuple[str, ...]) -> tuple[str, ...]:
    """Drop isolation-owned flags together with their values."""
    kept: list[str] = []
    index = 0
    while index < len(head):
        token = head[index]
        index += 1
        name, has_inline, _ = token.partition("=")
        if name not in _OWNED_FLAGS:
            kept.append(token)
            continue
        takes_next = name in _VALUE_FLAGS and not has_inline
        # A following option is not a value: never swallow an unrelated flag.
        if takes_next and index < len(head) and not head[index].startswith("-"):
            index += 1
    return tuple(kept)


def apply_isolation_flags(
    argv: Sequence[str], decision: IsolationDecision
) -> tuple[str, ...]:
    """Return argv with canonical isolation flags placed before ``--``."""
    if not decision.should_isolate_argv:
        return tuple(argv)
    head, tail = _split_argv(argv)
    return (
        *_strip_owned_flags(head),
        _MODE_FLAG,
        _MODE_VALUE,
        _NO_SLASH_FLAG,
        _SETTINGS_FLAG,
        EMULATE_ISOLATION_SETTINGS_JSON,
        *tail,
    )


def _flag_values(head: tuple[str, ...], flag: str) -> tuple[str, ...]:
    """Collect every value given for a flag; a missing value yields ``""``."""
    values: list[str] = []
    for index, token in enumerate(head):
        name, has_inline, inline = token.partition("=")
        if name != flag:
            continue
        if has_inline:
            values.append(inline)
            continue
        following = head[index + 1] if index + 1 < len(head) else ""
        values.append("" if following.startswith("-") else following)
    return tuple(values)


def _find_missing_flags(head: tuple[str, ...]) -> tuple[str, ...]:
    """Return required flags that are absent or carry an unsafe value."""
    missing: list[str] = []
    modes = _flag_values(head, _MODE_FLAG)
    # Every occurrence must comply, so a later duplicate cannot override it.
    if not modes or any(value != _MODE_VALUE for value in modes):
        missing.append(_MODE_FLAG)
    if _NO_SLASH_FLAG not in head and f"{_NO_SLASH_FLAG}=true" not in head:
        missing.append(_NO_SLASH_FLAG)
    settings = _flag_values(head, _SETTINGS_FLAG)
    if not settings or any(not value.strip() for value in settings):
        missing.append(_SETTINGS_FLAG)
    return tuple(missing)


def verify_argv(
    argv: Sequence[str], req: LaunchIsolationRequest
) -> IsolationDecision:
    """Verify that argv carries the isolation flags the policy requires."""
    decision = evaluate_launch_isolation(req)
    if not decision.allowed or not decision.should_isolate_argv:
        return decision
    head, _ = _split_argv(argv)
    missing = _find_missing_flags(head)
    if not missing:
        return decision
    enforce = req.mode == "enforce"
    verdict: IsolationVerdictKind = (
        "enforced_refusal" if enforce else "audit_violation"
    )
    return replace(
        decision,
        allowed=not enforce,
        verdict=verdict,
        reason=_REASON_MISSING_FLAGS,
        missing_flags=missing,
    )
