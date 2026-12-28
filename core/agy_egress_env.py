"""SSOT-фасад выделенного egress-контура Antigravity для дочерних процессов agy."""

from __future__ import annotations

import ipaddress
import json
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast
from urllib.parse import urlparse

from core.agy_storage_policy import apply_agy_storage_policy

LEGACY_LEASED_PORTS: Final[frozenset[int]] = frozenset({10820, 10821, 10827, 10828, 10829, 10830, 10831})
DEFAULT_NO_PROXY: Final[str] = "localhost,127.0.0.1,::1"
EGRESS_ENV_BIN_ENV: Final[str] = "AGY_EGRESS_ENV_BIN"

_PROXY_KEYS: Final[tuple[str, ...]] = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
_GOOGLE_TARGET_DOMAINS: Final[tuple[str, ...]] = (
    "googleapis.com",
    "google.com",
    "antigravity.google",
    "accounts.google",
    "daily-cloudcode-pa.googleapis.com",
)
_HOST_LABEL_RE: Final[re.Pattern[str]] = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)


class AgyEgressUnavailableError(RuntimeError):
    """Выделенный egress-контур Antigravity недоступен или невалиден."""


@dataclass(frozen=True, slots=True)
class AgyEgressContour:
    """Разрешённые адреса выделенного egress-контура Antigravity."""

    front_host: str
    front_port: int
    georouter_host: str
    georouter_port: int
    proxy_url: str
    cloud_code_url: str


def resolve_agy_egress_env_bin(env: Mapping[str, str]) -> Path:
    """Возвращает путь к SSOT-резолверу egress-контура Antigravity."""
    explicit = env.get(EGRESS_ENV_BIN_ENV)
    if explicit:
        return Path(explicit)
    home = env.get("AGY_REAL_HOME") or env.get("HOME") or Path.home()
    return Path(home) / ".config" / "antigravity-egress" / "bin" / "agy-egress-env"


def _run_resolver(bin_path: Path, env: Mapping[str, str]) -> object:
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
        raise AgyEgressUnavailableError(f"не удалось запустить {bin_path}: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise AgyEgressUnavailableError(f"резолвер egress вернул код {proc.returncode}: {detail}")
    try:
        return cast(object, json.loads(proc.stdout))
    except (json.JSONDecodeError, ValueError) as exc:
        raise AgyEgressUnavailableError(f"резолвер egress вернул некорректный JSON: {exc}") from exc


def _require_alive(data: Mapping[str, object], key: str) -> None:
    if data.get(key) is not True:
        raise AgyEgressUnavailableError(f"контур egress не активен: {key} != true")


def _require_host(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise AgyEgressUnavailableError(f"некорректный {key}: ожидается непустая строка")
    host = value
    if any(char.isspace() or char in "/@?#[]" for char in host):
        raise AgyEgressUnavailableError(f"некорректный {key}: {host!r}")
    try:
        ipaddress.ip_address(host)
    except ValueError as exc:
        if len(host) > 253 or _HOST_LABEL_RE.fullmatch(host) is None:
            raise AgyEgressUnavailableError(f"некорректный {key}: {host!r}") from exc
    return host


def _format_host_for_url(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _require_port(data: Mapping[str, object], key: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise AgyEgressUnavailableError(f"некорректный {key}: ожидается целый порт")
    if value <= 0 or value > 65535:
        raise AgyEgressUnavailableError(f"некорректный {key}: порт вне диапазона 1..65535")
    if value in LEGACY_LEASED_PORTS:
        raise AgyEgressUnavailableError(f"{key} указывает на legacy-арендованный порт {value}")
    return value


def _require_proxy_url(
    data: Mapping[str, object], *, front_host: str, front_port: int
) -> str:
    value = data.get("proxy_url")
    if not isinstance(value, str) or not value.strip():
        raise AgyEgressUnavailableError("некорректный proxy_url: ожидается непустая строка")
    proxy_url = value.strip()
    if not proxy_url.startswith(("http://", "https://")):
        raise AgyEgressUnavailableError(f"некорректный proxy_url: {proxy_url!r}")
    try:
        parsed = urlparse(proxy_url)
        hostname = parsed.hostname
        port = parsed.port
        username = parsed.username
        password = parsed.password
    except ValueError as exc:
        raise AgyEgressUnavailableError(f"некорректный proxy_url: {proxy_url!r}") from exc
    if not hostname or username is not None or password is not None:
        raise AgyEgressUnavailableError(f"некорректный proxy_url: {proxy_url!r}")
    if port is None or not 1 <= port <= 65535:
        raise AgyEgressUnavailableError(f"некорректный порт в proxy_url: {proxy_url!r}")
    if port in LEGACY_LEASED_PORTS:
        raise AgyEgressUnavailableError(f"proxy_url указывает на legacy-арендованный порт {port}")
    if port != front_port or hostname.lower() != front_host.lower():
        raise AgyEgressUnavailableError(f"proxy_url не соответствует front: {proxy_url!r}")
    return proxy_url


def resolve_agy_egress_contour(env: Mapping[str, str]) -> AgyEgressContour:
    """Разрешает выделенный egress-контур Antigravity через SSOT-резолвер."""
    bin_path = resolve_agy_egress_env_bin(env)
    raw = _run_resolver(bin_path, env)
    if not isinstance(raw, dict):
        raise AgyEgressUnavailableError("резолвер egress вернул не объект JSON")
    data = cast(dict[str, object], raw)
    _require_alive(data, "front_alive")
    _require_alive(data, "georouter_alive")
    front_host = _require_host(data, "front_host")
    front_port = _require_port(data, "front_port")
    georouter_host = _require_host(data, "georouter_host")
    georouter_port = _require_port(data, "georouter_port")
    proxy_url = _require_proxy_url(data, front_host=front_host, front_port=front_port)
    cloud_code_url = f"http://{_format_host_for_url(georouter_host)}:{georouter_port}/cloudcode"
    try:
        parsed = urlparse(cloud_code_url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise AgyEgressUnavailableError(f"некорректный CLOUD_CODE_URL: {cloud_code_url!r}") from exc
    if (
        hostname != georouter_host.lower()
        or port != georouter_port
        or port in LEGACY_LEASED_PORTS
    ):
        raise AgyEgressUnavailableError(f"некорректный CLOUD_CODE_URL: {cloud_code_url!r}")
    return AgyEgressContour(
        front_host=front_host,
        front_port=front_port,
        georouter_host=georouter_host,
        georouter_port=georouter_port,
        proxy_url=proxy_url,
        cloud_code_url=cloud_code_url,
    )


def strip_google_from_no_proxy(value: str, *, extra_loopback: tuple[str, ...] = ()) -> str:
    """Удаляет Google-домены из NO_PROXY, чтобы трафик Antigravity шёл через выделенный контур."""
    def normalize(item: str) -> tuple[str, str]:
        entry = item.strip().lower()
        port = ""
        bracketed = re.fullmatch(r"\[([^\]]+)\](?::([0-9]*))?", entry)
        if bracketed is not None:
            entry = bracketed.group(1)
            explicit_port = bracketed.group(2)
            if explicit_port is not None:
                port = explicit_port or ":"
        elif entry.count(":") == 1:
            host, _, explicit_port = entry.rpartition(":")
            if not explicit_port or explicit_port.isdecimal():
                entry = host
                port = explicit_port or ":"
        entry = entry.rstrip(".")
        while entry.startswith("*."):
            entry = entry[2:]
        # An empty explicit port must not suppress a required bare loopback.
        return entry.lstrip("."), port

    kept: list[str] = []
    seen: set[tuple[str, str]] = set()
    for raw_item in re.split(r"[,\s]+", value):
        item = raw_item.strip()
        key = normalize(item)
        entry, _ = key
        if not entry or "*" in entry:
            continue
        if any(
            entry == domain
            or entry.endswith("." + domain)
            or domain.endswith("." + entry)
            for domain in _GOOGLE_TARGET_DOMAINS
        ):
            continue
        if key not in seen:
            kept.append(item)
            seen.add(key)
    for raw_item in ("localhost", "127.0.0.1", "::1", *extra_loopback):
        item = raw_item.strip()
        key = normalize(item)
        entry, _ = key
        if entry and key not in seen:
            kept.append(item)
            seen.add(key)
    return ",".join(kept)


def apply_agy_egress_env(
    env: Mapping[str, str], *, source_env: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Возвращает копию окружения с параметрами выделенного egress-контура Antigravity."""
    contour = resolve_agy_egress_contour(source_env if source_env is not None else env)
    out = dict(env)
    for key in _PROXY_KEYS:
        out[key] = contour.proxy_url
    out["CLOUD_CODE_URL"] = contour.cloud_code_url
    out["AGY_PROXY_PORT"] = str(contour.front_port)
    out["AGY_GEOROUTER_PORT"] = str(contour.georouter_port)
    out.pop("ALL_PROXY", None)
    out.pop("all_proxy", None)
    no_proxy = strip_google_from_no_proxy(
        out.get("NO_PROXY") or out.get("no_proxy") or DEFAULT_NO_PROXY,
        extra_loopback=(contour.georouter_host,),
    )
    out["NO_PROXY"] = no_proxy
    out["no_proxy"] = no_proxy
    out = apply_agy_storage_policy(out)
    return out
