"""Resolve OAuth client credentials and configure proxy-aware HTTP openers."""

from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from .contracts import _real_home
from .egress import (
    LEGACY_EGRESS_PORTS,
    parse_proxy_url,
    resolve_egress_front_port,
    url_port_is_legacy as url_port_is_legacy,
)


def _pairs(value: Any) -> Iterator[tuple[str, str]]:
    if not isinstance(value, Mapping):
        return
    for item in (value, value.get("installed"), value.get("web")):
        if isinstance(item, Mapping):
            cid, secret = item.get("client_id"), item.get("client_secret")
            yield (
                cid if isinstance(cid, str) else "",
                secret if isinstance(secret, str) else "",
            )


def _sources(token: Mapping[str, Any], root: Path, home: Path) -> Iterator[Any]:
    yield token.get("token")
    yield token
    yield {
        "client_id": os.environ.get("AGY_OAUTH_CLIENT_ID")
        or os.environ.get("GOOGLE_CLIENT_ID"),
        "client_secret": os.environ.get("AGY_OAUTH_CLIENT_SECRET")
        or os.environ.get("GOOGLE_CLIENT_SECRET"),
    }
    configured = os.environ.get("AGY_OAUTH_CLIENT_FILE")
    paths = ([Path(configured)] if configured else []) + [root / "oauth-client.json"]
    for path in paths:
        try:
            yield json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            continue
    path = (
        home / ".dsh" / "profiles" / "desktop" / "node_modules"
        / "dsh-plugin-subscriptions" / "lib" / "providers" / "antigravity-oauth-client.js"
    )
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return
    found = {}
    for key in ("ID", "SECRET"):
        match = re.search(rf"ANTIGRAVITY_DEFAULT_CLIENT_{key}\s*=\s*['\"]([^'\"]+)['\"]", text)
        found[f"client_{key.lower()}"] = match.group(1) if match else ""
    yield found


def resolve_oauth_client(
    token: Mapping[str, Any], auth_root: Path | None = None, *,
    real_home: Path | None = None,
) -> tuple[str, str]:
    home = real_home if real_home is not None else _real_home(os.environ)
    root = auth_root or home / ".config" / "antigravity-account-switch"
    cid = csec = ""
    for source in _sources(token, root, home):
        for candidate_id, candidate_secret in _pairs(source):
            cid, csec = cid or candidate_id, csec or candidate_secret
            if cid and csec:
                return cid, csec
    return cid, csec


def oauth_opener(url: str) -> urllib.request.OpenerDirector:
    if urllib.parse.urlparse(url).hostname in {"127.0.0.1", "localhost"}:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    proxy = ""
    for name in ("HTTPS_PROXY", "HTTP_PROXY"):
        value = os.environ.get(name, "")
        canonical, port_val = parse_proxy_url(value)
        if not canonical or (port_val is not None and port_val in LEGACY_EGRESS_PORTS):
            continue
        proxy = canonical
        break
    if not proxy:
        port = os.environ.get("AGY_PROXY_PORT", "").strip()
        if port and port.isascii() and port.isdecimal():
            normalized_port = port.lstrip("0") or "0"
            if len(normalized_port) <= 5:
                port_number = int(normalized_port)
                if 1 <= port_number <= 65535 and port_number not in LEGACY_EGRESS_PORTS:
                    proxy = f"http://127.0.0.1:{port_number}"
    if not proxy:
        proxy = f"http://127.0.0.1:{resolve_egress_front_port(os.environ, _real_home(os.environ))}"
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )
