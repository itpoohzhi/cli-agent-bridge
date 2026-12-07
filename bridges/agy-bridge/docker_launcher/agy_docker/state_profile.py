"""CLI runtime state profile and path validation."""

from __future__ import annotations

import re
from pathlib import PurePosixPath, PureWindowsPath

from runtime_state.contracts import RuntimeStateProfile

AGY_CLI_STATE_PROFILE = RuntimeStateProfile(
    name="agy-cli",
    target_subdir=".gemini/antigravity-cli",
    leaves=("conversations", "brain", "implicit"),
)

_FORBIDDEN_LEAF_TOKENS = (
    "oauth",
    "token",
    "log",
    "logs",
    "jetski",
    "secret",
    "credential",
    ".env",
)


def _verify_leaf(leaf: str) -> None:
    if leaf in ("", ".", "..") or re.search(r"[/\\\x00]", leaf):
        raise ValueError("State leaves must be simple directory names")
    if any(token in leaf.casefold() for token in _FORBIDDEN_LEAF_TOKENS):
        raise ValueError("State leaves must not contain forbidden tokens")


def _verify_target_subdir(target: str) -> None:
    if not target or re.search(r"[\\\x00]", target):
        raise ValueError("State target must be a safe relative path")
    if PurePosixPath(target).is_absolute() or PureWindowsPath(target).drive:
        raise ValueError("State target must be relative")
    if any(part in ("", ".", "..") for part in target.split("/")):
        raise ValueError("State target must not contain unsafe path components")


def verify_state_profile(profile: RuntimeStateProfile) -> None:
    """Reject unsafe paths and sensitive runtime state leaves."""
    if not profile.leaves:
        raise ValueError("State profile must include at least one leaf")
    if len(set(profile.leaves)) != len(profile.leaves):
        raise ValueError("State profile leaves must be unique")
    for leaf in profile.leaves:
        _verify_leaf(leaf)
    _verify_target_subdir(profile.target_subdir)
