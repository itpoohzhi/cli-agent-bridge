"""Apply balanced tool schema compaction to AGY prompts only."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false

import json
import logging
from typing import Any, cast

from core.stdio_resident.resident_accel_policy import load_resident_accel_policy
from core.tool_schema_balanced import compact_tool_schemas, verify_structural_equivalence

_LOG = logging.getLogger(__name__)


def maybe_compact_tools_for_prompt(
    tools: list[dict[str, Any]],
    *,
    emulate_tools: bool,
    backend: str = "",
    mode: str | None = None,
) -> list[dict[str, Any]]:
    """Return prompt-only schemas, preserving the original on policy or verification failure."""
    if not emulate_tools or not tools or backend != "agy":
        return tools
    if mode is None:
        try:
            mode = load_resident_accel_policy().compact_tool_schema_mode
        except Exception:
            return tools
    if mode != "balanced":
        return tools

    try:
        compacted, changed = compact_tool_schemas(tools, mode="balanced")
        equivalent = verify_structural_equivalence(tools, compacted)
    except Exception:
        _LOG.warning("compact_tools_rejected mode=balanced reason=exception", exc_info=True)
        return tools
    if equivalent is not True:
        _LOG.warning("compact_tools_rejected mode=balanced reason=structural_mismatch")
        return tools
    if changed and _LOG.isEnabledFor(logging.INFO):
        try:
            raw_bytes = len(json.dumps(tools, ensure_ascii=False).encode("utf-8"))
            compacted_bytes = len(json.dumps(compacted, ensure_ascii=False).encode("utf-8"))
            _LOG.info(
                "compact_tools_applied mode=balanced count=%d raw_bytes=%d "
                "compacted_bytes=%d saved_bytes=%d",
                len(tools),
                raw_bytes,
                compacted_bytes,
                raw_bytes - compacted_bytes,
            )
        except Exception:
            # Telemetry must not affect the verified result.
            pass
    return cast(list[dict[str, Any]], compacted)
