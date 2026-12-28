from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from typing import Final

__all__ = [
    "AgyLaunchSpec",
    "EMULATE_NO_ATTACHMENTS_SETTINGS_JSON",
    "build_agy_argv",
    "build_agy_argv_spec",
    "should_apply_emulate_isolation",
]

EMULATE_NO_ATTACHMENTS_SETTINGS_JSON: Final[str] = (
    '{"allowNonWorkspaceAccess":false,"permissions":{"allow":[]},'
    '"toolPermission":"request-review","trustedWorkspaces":[]}'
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
    # Убираем конфликтующие флаги и дубли до разделителя аргументов.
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

    isolation_mode = "off"
    has_attachments = bool(options.get("has_attachments"))
    if should_apply_emulate_isolation(options):
        _apply_emulate_isolation(argv)
        isolation_mode = "emulate_no_attachments"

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
