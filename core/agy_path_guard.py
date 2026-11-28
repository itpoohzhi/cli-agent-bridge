"""Pure zero-I/O sensitive path guard for agy-bridge cwd/--add-dir checks."""

from __future__ import annotations

import unicodedata
from pathlib import PurePosixPath


def _normalized_parts(path_str: str) -> tuple[str, ...]:
    norm = unicodedata.normalize("NFC", (path_str or "").strip())
    if not norm:
        return ()
    return tuple(part.casefold() for part in PurePosixPath(norm).parts if part not in ("", "."))


def is_sensitive_path(
    resolved_path: str,
    forbidden_roots: tuple[str, ...],
) -> tuple[bool, str]:
    """Check whether a caller-resolved path hits *.asar or any forbidden root."""
    target_parts = _normalized_parts(resolved_path)
    if not target_parts:
        return False, ""

    for part in target_parts:
        if part.endswith(".asar"):
            return True, "asar_archive"

    for root in forbidden_roots:
        root_parts = _normalized_parts(root)
        if root_parts and len(target_parts) >= len(root_parts):
            if target_parts[: len(root_parts)] == root_parts:
                return True, f"forbidden_root:{root}"

    return False, ""
