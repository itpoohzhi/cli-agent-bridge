from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Final, Literal

from core.launch_isolation_boundary import (
    EMULATE_ISOLATION_SETTINGS_JSON,
    IsolationDecision,
    LaunchIsolationRequest,
    LaunchLane,
    apply_isolation_flags,
    evaluate_launch_isolation,
    verify_argv,
)
from core.seatbelt_cwd_guard import maybe_wrap_seatbelt_argv

__all__ = [
    "AgyLaunchSpec",
    "EMULATE_ISOLATION_SETTINGS_JSON",
    "EMULATE_NO_ATTACHMENTS_SETTINGS_JSON",
    "IsolationDecision",
    "IsolationMode",
    "LaunchIsolationRequest",
    "apply_isolation_flags",
    "build_agy_argv",
    "build_agy_argv_spec",
    "evaluate_launch_isolation",
    "should_apply_emulate_isolation",
    "verify_argv",
    "verify_cold_launch_argv",
]

IsolationMode = Literal["off", "audit", "enforce"]

# Backwards-compatible name for the settings payload owned by the core boundary.
EMULATE_NO_ATTACHMENTS_SETTINGS_JSON: Final[str] = EMULATE_ISOLATION_SETTINGS_JSON

_LANES: Final[tuple[LaunchLane, ...]] = (
    "cold",
    "fallback",
    "resident",
    "standby",
    "zero_canon",
)


@dataclass(frozen=True, slots=True)
class AgyLaunchSpec:
    argv: tuple[str, ...]
    isolation_mode: str
    has_attachments: bool
    argv_digest: str


def should_apply_emulate_isolation(options: Mapping[str, object]) -> bool:
    return (
        bool(options.get("emulate_isolation_enabled"))
        and bool(options.get("emulate_tools"))
        and not bool(options.get("has_attachments"))
        and not bool(options.get("zero_canon"))
    )


def _option_str(options: Mapping[str, object], *keys: str) -> str:
    values = (options.get(k) for k in keys)
    return next((s for v in values if v is not None and (s := str(v).strip())), "")


def _option_cwd(options: Mapping[str, object]) -> str | Path | None:
    raw = options.get("cwd")
    if raw is None or isinstance(raw, (str, Path)):
        return raw
    return str(raw)


def _ensure_pair(argv: list[str], flag: str, value: str) -> None:
    if all(i != flag and not i.startswith(f"{flag}=") for i in argv):
        argv.extend((flag, value))


def _set_pair(argv: list[str], flag: str, value: str) -> None:
    prefix = f"{flag}="
    eq_idx = next((i for i, item in enumerate(argv) if item.startswith(prefix)), None)
    fl_idx = next((i for i, item in enumerate(argv) if item == flag), None)
    if eq_idx is not None:
        argv[eq_idx] = f"{flag}={value}"
    elif fl_idx is not None:
        pos = fl_idx + 1
        argv[pos : pos + 1] = [value]
    else:
        argv.extend((flag, value))


def _apply_emulate_isolation(argv: list[str]) -> None:
    idx = 0
    while idx < len(argv) and argv[idx] != "--":
        flag, separator, _ = argv[idx].partition("=")
        if flag not in {"--mode", "--settings", "--disable-slash-commands"}:
            idx += 1
            continue
        end = idx + 1
        if (
            flag != "--disable-slash-commands"
            and not separator
            and end < len(argv)
            and not argv[end].startswith("-")
        ):
            end += 1
        del argv[idx:end]
    argv[idx:idx] = [
        "--mode", "plan", "--disable-slash-commands",
        "--settings", EMULATE_NO_ATTACHMENTS_SETTINGS_JSON,
    ]


def _explicit_isolation_mode(options: Mapping[str, object]) -> IsolationMode:
    raw = _option_str(options, "isolation_mode").lower()
    if raw == "enforce":
        return "enforce"
    if raw == "audit":
        return "audit"
    return "off"


def _launch_lane(options: Mapping[str, object]) -> LaunchLane:
    raw = _option_str(options, "lane").lower()
    for lane in _LANES:
        if lane == raw:
            return lane
    return "cold"


def _isolation_request(
    options: Mapping[str, object], mode: IsolationMode
) -> LaunchIsolationRequest:
    # Callers that only know "has_attachments" are treated as carrying images,
    # unless they state that the attachments are documents.
    has_attachments = bool(options.get("has_attachments"))
    images_default = has_attachments and not bool(options.get("has_documents"))
    has_images = bool(options.get("has_images", images_default))
    documents_default = has_attachments and not has_images
    return LaunchIsolationRequest(
        lane=_launch_lane(options),
        emulate_tools=bool(options.get("emulate_tools")),
        has_images=has_images,
        has_documents=bool(options.get("has_documents", documents_default)),
        zero_canon=bool(options.get("zero_canon")),
        mode=mode,
        allow_emulate_images=bool(options.get("allow_emulate_images")),
    )


def _require_allowed(decision: IsolationDecision, mode: IsolationMode) -> None:
    if mode == "enforce" and not decision.allowed:
        raise ValueError(decision.reason)


def _apply_isolation(argv: list[str], options: Mapping[str, object]) -> str:
    """Apply isolation flags to ``argv`` in place and return the isolation tag."""
    mode = _explicit_isolation_mode(options)
    if mode == "off":
        if not should_apply_emulate_isolation(options):
            return "off"
        _apply_emulate_isolation(argv)
        return "emulate_no_attachments"

    request = _isolation_request(options, mode)
    decision = evaluate_launch_isolation(request)
    _require_allowed(decision, mode)
    isolated = apply_isolation_flags(tuple(argv), decision)
    _require_allowed(verify_argv(isolated, request), mode)
    argv[:] = isolated
    return decision.isolation_tag or "off"


def _apply_seatbelt(
    argv: list[str],
    options: Mapping[str, object],
    *,
    has_attachments: bool,
    isolation_mode: str,
) -> str:
    if not bool(options.get("seatbelt_deny_cwd_write_enabled")):
        return isolation_mode
    wrapped_argv, wrapped = maybe_wrap_seatbelt_argv(
        argv,
        cwd=_option_cwd(options),
        enabled=True,
        emulate_tools=bool(options.get("emulate_tools")),
        has_attachments=has_attachments,
        zero_canon=bool(options.get("zero_canon")),
    )
    if not wrapped:
        return isolation_mode
    argv[:] = wrapped_argv
    if isolation_mode == "off":
        return "seatbelt_ro_cwd"
    return f"{isolation_mode}+seatbelt_ro_cwd"


def verify_cold_launch_argv(
    argv: Sequence[str],
    *,
    emulate_tools: bool,
    has_images: bool,
    zero_canon: bool,
    mode: IsolationMode = "off",
) -> IsolationDecision:
    """Check a cold-lane argv against the isolation boundary without changing it."""
    request = LaunchIsolationRequest(
        lane="cold",
        emulate_tools=emulate_tools,
        has_images=has_images,
        zero_canon=zero_canon,
        mode=mode,
    )
    return verify_argv(tuple(argv), request)


def build_agy_argv_spec(
    base_argv: Sequence[str], options: Mapping[str, object], *, print_timeout: str
) -> AgyLaunchSpec:
    argv = list(base_argv)
    _ensure_pair(argv, "--input-format", "stream-json")
    _ensure_pair(argv, "--output-format", "stream-json")
    _set_pair(argv, "--print-timeout", print_timeout)
    if model := _option_str(options, "model"):
        _ensure_pair(argv, "--model", model)
    if effort := _option_str(options, "effort"):
        if effort.strip().lower() not in {"", "off"}:
            _ensure_pair(argv, "--effort", effort)
    if cid := _option_str(options, "conversation", "conversation_id", "cid"):
        _ensure_pair(argv, "--conversation", cid)

    has_attachments = bool(options.get("has_attachments"))
    isolation_mode = _apply_isolation(argv, options)
    isolation_mode = _apply_seatbelt(
        argv, options, has_attachments=has_attachments, isolation_mode=isolation_mode
    )

    canonical_json = json.dumps(
        {"argv": argv, "isolation_mode": isolation_mode, "has_attachments": has_attachments},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    argv_digest = sha256(canonical_json.encode("utf-8")).hexdigest()
    return AgyLaunchSpec(tuple(argv), isolation_mode, has_attachments, argv_digest)


def build_agy_argv(
    base_argv: Sequence[str], options: Mapping[str, object], *, print_timeout: str
) -> list[str]:
    return list(build_agy_argv_spec(base_argv, options, print_timeout=print_timeout).argv)
