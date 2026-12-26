"""Dedicated Antigravity egress SSOT resolver for standalone agy_docker."""

from __future__ import annotations

import json
import re
import subprocess
import urllib.parse
from collections.abc import Mapping
from pathlib import Path

LEGACY_EGRESS_PORTS: frozenset[int] = frozenset(
    {10820, 10821, 10827, 10828, 10829, 10830, 10831}
)
_SINGLE_SLASH_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:/([^/]|$)")
_AUTHORITY_SPLIT_RE = re.compile(r"[/?#]")


def parse_proxy_url(url: str) -> tuple[str, int | None]:
    """Validate and canonicalize a proxy URL, returning ``(canonical_url, port)``."""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise RuntimeError("Invalid proxy URL")
    candidate = url.strip(" ")
    if not candidate:
        return "", None
    if any(ch.isspace() for ch in candidate):
        raise RuntimeError("Invalid proxy URL")
    if _SINGLE_SLASH_SCHEME_RE.match(candidate):
        raise RuntimeError("Invalid proxy URL")
    if candidate.startswith("//"):
        candidate = "http:" + candidate
    elif "://" not in candidate:
        candidate = "http://" + candidate
    scheme_raw, rest = candidate.split("://", 1)
    scheme = scheme_raw.lower()
    if scheme not in {"http", "https"}:
        raise RuntimeError("Invalid proxy URL")
    split_match = _AUTHORITY_SPLIT_RE.search(rest)
    if split_match is not None:
        authority, suffix = rest[: split_match.start()], rest[split_match.start() :]
    else:
        authority, suffix = rest, ""
    userinfo, sep, hostport = authority.rpartition("@")
    hostport = urllib.parse.unquote(hostport)
    if any(
        ch in "/?#@\\" or ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F
        for ch in hostport
    ):
        raise RuntimeError("Invalid proxy URL")
    canonical_candidate = f"{scheme}://{userinfo}{sep}{hostport}{suffix}"
    try:
        parsed = urllib.parse.urlsplit(canonical_candidate)
        port = parsed.port
    except ValueError:
        raise RuntimeError("Invalid proxy URL") from None
    if not parsed.netloc or not parsed.hostname:
        raise RuntimeError("Invalid proxy URL")
    return (
        urllib.parse.urlunsplit(
            (scheme, parsed.netloc, parsed.path, parsed.query, parsed.fragment)
        ),
        port,
    )


def url_port_is_legacy(url: str) -> bool:
    """Return True if URL explicitly targets a legacy leased proxy port."""
    _, port = parse_proxy_url(url)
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
    explicit = eff_env.get("AGY_LIVE_PROXY", "")
    canonical, port = parse_proxy_url(explicit)
    if canonical:
        if port is not None and port in LEGACY_EGRESS_PORTS:
            raise RuntimeError("AGY_LIVE_PROXY uses a legacy leased port")
        return canonical
    return f"http://host.docker.internal:{resolve_egress_front_port(eff_env, home)}"
