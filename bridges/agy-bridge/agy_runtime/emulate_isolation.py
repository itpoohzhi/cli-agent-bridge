"""Pure zero-I/O settings and CWD isolation policy for agy-bridge emulate turns."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import Final

FLAG_EMULATE_SETTINGS_ISOLATION: Final[str] = (
    "AGY_BRIDGE_EMULATE_SETTINGS_ISOLATION_ENABLED"
)
_FALSY_VALUES: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})

# Verified live on agy.real 1.5.27: auto-denies built-in tools in headless mode
# without hanging even when user settings.json sets toolPermission=always-proceed.
EMULATE_SETTINGS_NO_ATTACHMENTS_JSON: Final[str] = json.dumps(
    {
        "allowNonWorkspaceAccess": False,
        "permissions": {"allow": [], "deny": ["*"]},
        "toolPermission": "request-review",
        "trustedWorkspaces": [],
    },
    separators=(",", ":"),
    sort_keys=True,
)
EMULATE_SETTINGS_WITH_ATTACHMENTS_JSON: Final[str] = json.dumps(
    {
        "allowNonWorkspaceAccess": False,
        "trustedWorkspaces": [],
    },
    separators=(",", ":"),
    sort_keys=True,
)


def is_emulate_settings_isolation_enabled(
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Enabled by default; kill-switch 0/false/no/off restores legacy behavior."""
    source = os.environ if environ is None else environ
    raw = str(source.get(FLAG_EMULATE_SETTINGS_ISOLATION, "")).strip().lower()
    return raw not in _FALSY_VALUES


def resolve_emulate_settings_arg(
    *,
    mode: str,
    zero_canon: bool,
    has_attachments: bool,
    restrict_tools: bool = False,
    zero_canon_settings_arg: str = "{}",
    environ: Mapping[str, str] | None = None,
) -> str:
    """Return inline JSON for `agy.real --settings`, or '' when no override applies."""
    if zero_canon:
        return zero_canon_settings_arg
    if restrict_tools:
        return (
            EMULATE_SETTINGS_WITH_ATTACHMENTS_JSON
            if has_attachments
            else EMULATE_SETTINGS_NO_ATTACHMENTS_JSON
        )
    if (mode or "").strip().lower() != "emulate":
        return ""
    if not is_emulate_settings_isolation_enabled(environ):
        return ""
    return (
        EMULATE_SETTINGS_WITH_ATTACHMENTS_JSON
        if has_attachments
        else EMULATE_SETTINGS_NO_ATTACHMENTS_JSON
    )


def should_use_emulate_empty_cwd(
    *,
    emulate_tools: bool,
    zero_canon: bool,
    has_attachments: bool,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Use static empty 0o555 CWD for tool-emulation turns without image attachments."""
    return bool(
        emulate_tools
        and not zero_canon
        and not has_attachments
        and is_emulate_settings_isolation_enabled(environ)
    )
