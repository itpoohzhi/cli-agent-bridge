"""Dedicated Antigravity egress SSOT resolver for standalone agy_docker."""

from __future__ import annotations

import json
import subprocess
import urllib.parse
from collections.abc import Mapping
from pathlib import Path

LEGACY_EGRESS_PORTS: frozenset[int] = frozenset(
    {10820, 10821, 10827, 10828, 10829, 10830, 10831}
)


def url_port_is_legacy(url: str) -> bool:
    """Return True if URL explicitly targets a legacy leased proxy port."""
    candidate = url.strip()
    if not candidate:
        return False
    if "://" not in candidate and not candidate.startswith("//"):
        candidate = "http://" + candidate
    try:
        port = urllib.parse.urlparse(candidate).port
    except ValueError as exc:
        raise RuntimeError("Invalid proxy URL") from exc
    return port is not None and port in LEGACY_EGRESS_PORTS


def resolve_egress_front_port(env: Mapping[str, str], real_home: Path) -> int:
    """Resolve active Antigravity front port via agy-egress-env (fail-closed)."""
    explicit = env.get("AGY_EGRESS_ENV_BIN", "").strip()
    bin_path = (
        Path(explicit)
        if explicit
        else real_home / ".config" / "antigravity-egress" / "bin" / "agy-egress-env"
    )
    try:
        proc = subprocess.run(
            [str(bin_path), "--json"],
            env={**env, "AGY_EGRESS_NO_FALLBACK": "1"},
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
        raise RuntimeError("Unable to resolve Antigravity egress front port") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"agy-egress-env exited with {proc.returncode}")
    try:
        parsed: object = json.loads(proc.stdout)
    except (json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError("agy-egress-env returned invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("agy-egress-env returned non-object JSON")
    if parsed.get("front_alive") is not True:
        raise RuntimeError("Antigravity egress front contour is not alive")
    port = parsed.get("front_port")
    if type(port) is not int or not (1 <= port <= 65535):
        raise RuntimeError("agy-egress-env returned invalid front_port")
    if port in LEGACY_EGRESS_PORTS:
        raise RuntimeError(f"agy-egress-env returned legacy leased port {port}")
    return port


def resolve_live_proxy(
    eff_env: Mapping[str, str], home: Path, *, use_proxy: bool
) -> str:
    """Resolve Docker proxy URL without legacy :10820 fallback."""
    if not use_proxy:
        return ""
    explicit = eff_env.get("AGY_LIVE_PROXY", "").strip()
    if explicit:
        if url_port_is_legacy(explicit):
            raise RuntimeError("AGY_LIVE_PROXY uses a legacy leased port")
        return explicit
    return f"http://host.docker.internal:{resolve_egress_front_port(eff_env, home)}"
