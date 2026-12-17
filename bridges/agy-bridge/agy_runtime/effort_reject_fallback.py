"""Флаг-фолбэк: одноразовый повтор без --effort при отказе модели (default OFF)."""
from __future__ import annotations

import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from agy_runtime.capability_guard import (
    capability_policy_v2_enabled,
    is_scoped_effort_rejected,
    record_scoped_effort_event,
    reset_capability_guard,
)
from agy_runtime.live_catalog_guard import CatalogAdmission, admit_agy_request
from agy_runtime.long_session_config import read_bool_setting
from core.agy_catalog_probe import AgyCatalogProbe, CatalogScope

FLAG_EFFORT_REJECT_FALLBACK = "AGY_BRIDGE_EFFORT_REJECT_FALLBACK_ENABLED"
CONFIG_KEY_EFFORT_REJECT_FALLBACK = "effort_reject_fallback_enabled"
_EFFORT_REJECT_MARKER = "--effort is not supported for model"
_REJECTED_PAIRS_MAX = 64
_REJECTED_LOCK = threading.Lock()
_REJECTED_PAIRS: OrderedDict[tuple[str, str], None] = OrderedDict()


def is_effort_reject_fallback_enabled(config_path: Path | None = None) -> bool:
    """OFF по умолчанию."""
    return read_bool_setting(
        CONFIG_KEY_EFFORT_REJECT_FALLBACK, FLAG_EFFORT_REJECT_FALLBACK, False, config_path=config_path
    )


def _norm_pair(model: str, effort: str) -> tuple[str, str]:
    return (str(model or "").strip(), str(effort or "").strip().lower())


def scope_key_from_catalog(catalog_scope: Any) -> tuple[str, str]:
    """Return the same catalog identity for rejection writes and reads."""
    if catalog_scope is None:
        return ("default", "default")
    if isinstance(catalog_scope, tuple) and len(catalog_scope) == 2:
        return (str(catalog_scope[0] or "default"), str(catalog_scope[1] or "default"))
    return (
        str(getattr(catalog_scope, "binary_fingerprint", "") or "default"),
        f"{getattr(catalog_scope, 'execution_kind', 'host')}:"
        f"{getattr(catalog_scope, 'slot_id', None) or 'host'}:"
        f"{getattr(catalog_scope, 'config_generation', '')}",
    )


def record_effort_rejection(
    model: str, effort: str, *, catalog_scope: Any = None,
    is_origin_error: bool = False,
) -> None:
    """Record a legacy rejection or a scoped v2 capability observation."""
    if capability_policy_v2_enabled():
        scope_binary_sha, scope_account = scope_key_from_catalog(catalog_scope)
        record_scoped_effort_event(model, effort, scope_binary_sha, scope_account, is_origin_error)
        return
    pair = _norm_pair(model, effort)
    with _REJECTED_LOCK:
        _REJECTED_PAIRS[pair] = None
        _REJECTED_PAIRS.move_to_end(pair)
        while len(_REJECTED_PAIRS) > _REJECTED_PAIRS_MAX:
            _REJECTED_PAIRS.popitem(last=False)


def is_effort_rejected(
    model: str, effort: str, *, scope_binary_sha: str = "default",
    scope_account: str = "default",
) -> bool:
    """Query the active cache without mixing legacy and scoped entries."""
    if capability_policy_v2_enabled():
        return is_scoped_effort_rejected(model, effort, scope_binary_sha, scope_account)
    with _REJECTED_LOCK:
        return _norm_pair(model, effort) in _REJECTED_PAIRS


def clear_effort_rejections() -> None:
    """Clear both generations regardless of the current feature switch."""
    with _REJECTED_LOCK:
        _REJECTED_PAIRS.clear()
    reset_capability_guard()


def clear_effort_rejections_for_tests() -> None:
    """Сброс кэша отказов (только для тестов)."""
    clear_effort_rejections()


def resolve_effort_with_fallback(
    model: str, effort: str, effort_source: str, *, config_path: Path | None = None,
    scope: tuple[str, str] = ("default", "default"),
) -> tuple[str, str]:
    """Turn 2+: уже отказавшая пара сразу идёт без --effort, не ломая hot-resume."""
    if is_effort_reject_fallback_enabled(config_path):
        if is_effort_rejected(
            model, effort, scope_binary_sha=scope[0], scope_account=scope[1],
        ):
            return ("off", "effort_reject_fallback")
    return (effort, effort_source)


def build_effort_telemetry(
    requested: str,
    effective: str,
    source: str,
    *,
    requested_source: str = "",
    reason: str = "effort_reject_fallback",
) -> dict[str, object]:
    """Явная телеметрия деградации effort: запрошено/применено/источник."""
    req = str(requested or "").strip().lower()
    eff = str(effective or "").strip().lower()
    return {
        "effort_requested": req,
        "effort_effective": eff,
        "effort_source": str(source or ""),
        "effort_requested_source": str(requested_source or ""),
        "effort_degraded": req != eff,
        "effort_degradation_reason": str(reason or ""),
    }


_CATALOG_OR_NET_ERR_RE = re.compile(
    "|".join(
        (
            r"fetchavailablemodels\s+failed",
            r"failed\s+to\s+poll\s+fetchavailablemodels",
            r"failed\s+to\s+get\s+load\s+code\s+assist",
            r"failed\s+to\s+get\s+model\s+(?:infos?|config)",
            r"singleflight\s+refresh\s+failed",
            r"empty_or_unparseable_catalog",
            r"route\s+circuit\s+breaker\s+open",
            r"route_unavailable",
            r"proxy_unavailable",
            r"proxy_connect_failed",
            r"upstream_unreachable",
            r"tls\s+handshake",
            r"sslerror",
            r"connectionreseterror",
            r"\b(?:http|code|status)\s*[:=]?\s*50[23]\b",
            r"\b502\s+server\s+error\b",
            r"\b503\s+service\s+unavailable\b",
        )
    ),
    re.IGNORECASE,
)


def is_catalog_or_network_error(text: object) -> bool:
    """Pure zero-I/O check for catalog/proxy/network errors masking effort rejection."""
    if not text:
        return False
    raw = text if isinstance(text, str) else str(text)
    return bool(_CATALOG_OR_NET_ERR_RE.search(raw))


def should_fallback_effortless(
    out: Mapping[str, object],
    effort: str,
    *,
    already_retried: bool,
    config_path: Path | None = None,
    catalog_status: str | None = None,
    stderr: str = "",
    catalog_healthy: Callable[[], bool] | None = None,
) -> bool:
    """True только для одноразового повтора без --effort при явном отказе модели."""
    if already_retried or str(effort or "").strip().lower() == "off":
        return False
    if out.get("state") != "agy_error":
        return False
    if _EFFORT_REJECT_MARKER not in str(out.get("err") or "").lower():
        return False
    if not is_effort_reject_fallback_enabled(config_path):
        return False
    if any(is_catalog_or_network_error(s) for s in (out.get("err"), stderr, out.get("stderr"))):
        return False
    if catalog_status is not None and str(catalog_status).strip().lower() != "ok":
        return False
    if catalog_healthy is not None and not catalog_healthy():
        return False
    return True


def preflight_agy_request(
    *,
    model_id: str,
    requested_effort: str | None,
    scope: CatalogScope,
    probe: AgyCatalogProbe,
    static_policy: Mapping[str, object],
    config_path: Path | None = None,
) -> CatalogAdmission:
    """Preflight: live-каталог (admit_agy_request) + кэш отказов effort (flag OFF по умолчанию).

    ``scope`` обязателен (non-optional): доступность модели всегда проверяется
    в явном каталожном scope. Кэш отказов применяется только к разрешённому
    запросу с эффективным effort и только при включённом флаге.
    """
    admission = admit_agy_request(
        model_id=model_id,
        requested_effort=requested_effort,
        scope=scope,
        probe=probe,
        static_policy=static_policy,
    )
    effective = admission.effective_effort
    if not admission.allowed or effective is None:
        return admission
    if not is_effort_reject_fallback_enabled(config_path):
        return admission
    resolved_effort, resolved_source = resolve_effort_with_fallback(
        model_id, effective, admission.effort_source, config_path=config_path,
        scope=scope_key_from_catalog(scope),
    )
    if resolved_effort != "off" or effective.strip().lower() == "off":
        return admission
    return replace(
        admission,
        effective_effort="off",
        effort_source=resolved_source,
        cli_effort_args=(),
    )
