"""Subscription leases scoped to individual passthrough attempts."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Mapping
from copy import copy, replace
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Final

from core import runtime_env
from core.bridge_revocation_cache import PoolResilienceRuntime, failover_runtime_from_config, resolve_pool_purpose
from core.failover_chain import FailoverTierPolicy, strip_internal_pool_headers, tier_policy_for_purpose
from core.waf_403_classifier import classify_http_403, extract_exception_http_meta, extract_runtime_http_meta
from core.passthrough_client_gone import latch_client_gone
from core.pool_presend_refusal import PoolSocketTransientError, build_pool_capacity_refusal
from core.session_affinity import cache_series_affinity_enabled, session_affinity
from core.subscription_pool_client import (
    LeaseAcquisition, PoolClientConfig, PoolLeaseUnavailableError, SubscriptionPoolClient,
    _env_setting as _setting,  # pyright: ignore[reportPrivateUsage]
    redact_secrets,
)

_LOG = logging.getLogger(__name__)
_SECRET_PREFIXES: tuple[str, ...] = ("oc_sk_", "sk-", "bearer ")
_CAPACITY_RETRY_AFTER_S: Final = 5.0
_SOCKET_FAILURE: Final = "pool_rpc_unavailable"
# Отказы, которые освобождение чужого слота не исправит: ждать их в очереди незачем.
_NOT_CAPACITY: Final = (
    _SOCKET_FAILURE, "pool_credential_missing", "egress_profile_mismatch", "pool_client_config_",
    "pool_timeout_", "pool_line_limit_", "pool_descriptor_", "pool_response_", "pool_result_",
)


def pool_lease_enabled() -> bool:
    return runtime_env.flag_enabled("BRIDGE_SUBSCRIPTION_POOL_ENABLED")


def pool_fallback_mode() -> str:
    mode = _setting("BRIDGE_SUBSCRIPTION_POOL_FALLBACK_MODE", "static_fallback")
    return mode if mode in ("static_fallback", "fail_closed") else "fail_closed"


def pool_vendors() -> frozenset[str]:
    names = _setting("BRIDGE_SUBSCRIPTION_POOL_VENDORS", "opencode-go").split(",")
    return frozenset(name.strip() for name in names if name.strip())


def resolve_pool_vendor(config: Mapping[str, object], adapter_name: str | None = None) -> str | None:
    failover = config.get("failover")
    details = failover if isinstance(failover, Mapping) else {}
    pools = (config.get("failover_pool"), details.get("pool"))
    names = (config.get("quota_group"), config.get("id"), config.get("name"), adapter_name)
    # Явный opt-out важнее совпадения по префиксу: аварийный слот не входит в пул вендора.
    if (details.get("quota_failover_opt_in") is False
            or any(isinstance(value, str) and value.strip().lower() == "none" for value in pools)
            or any(isinstance(value, str) and value.strip().lower().endswith("-breakglass") for value in names)):
        return None
    vendors = sorted(pool_vendors(), key=lambda value: (-len(value), value))
    candidates = (names[0], *pools, config.get("owned_by"), *names[1:])
    for candidate in candidates:
        for vendor in vendors if isinstance(candidate, str) else ():
            if f"{candidate}-".startswith(f"{vendor}-"):
                return vendor
    return None


def pool_credential_ready(config: Mapping[str, object]) -> bool:
    return pool_lease_enabled() and resolve_pool_vendor(config) is not None


def parse_retry_after(header: str | None) -> str | None:
    if not header:
        return None
    try:
        value = header.strip()
        if value.isascii() and value.isdigit():
            moment = datetime.now(UTC) + timedelta(seconds=int(value))
        else:
            moment = parsedate_to_datetime(value)
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
        return moment.astimezone(UTC).isoformat()
    except (ValueError, TypeError, OverflowError):
        return None


class AttemptPoolLease:
    def __init__(
        self, adapter: Any, lease: LeaseAcquisition | None,
        client: SubscriptionPoolClient | None = None,
        shortage: PoolLeaseUnavailableError | None = None,
    ) -> None:
        self.adapter, self.lease = adapter, lease
        self.shortage = shortage  # причина static fallback
        self.status_code: int | None = None
        self.retry_after: str | None = None
        self.content_type: str | None = None
        self.error_body: bytes | None = None
        self.failed_exc: BaseException | None = None
        self._client = client
        self._closed = False

    def record_status(self, status_code: int, retry_after_header: str | None = None, *, content_type: str | None = None, body: bytes | None = None) -> None:
        self.status_code, self.retry_after, self.content_type, self.error_body = status_code, retry_after_header, content_type, body

    def record_error(self, exc: BaseException) -> None:
        self.failed_exc = exc

    def _outcome(self) -> tuple[bool, str, str]:
        status = self.status_code
        if status is not None and 200 <= status < 300:
            return True, "ACCOUNT", "ok"
        if status == 403:
            return classify_http_403(self.content_type, self.error_body)
        if status in (429, 401, 402):
            return False, "ACCOUNT", f"http_{status}"
        if status is not None and status >= 500:
            return False, "TRANSIENT", f"http_{status}"
        if self.failed_exc is not None:
            return False, "TRANSIENT", type(self.failed_exc).__name__
        if status is None:
            return False, "TRANSIENT", "unobserved_response"
        return True, "ACCOUNT", "completed"

    def close(self) -> None:
        if self._closed or self.lease is None:
            return
        self._closed = True
        try:
            client = self._client or SubscriptionPoolClient(PoolClientConfig.from_env())
            healthy, scope, reason = self._outcome()
            retry_at = parse_retry_after(self.retry_after) if self.status_code == 429 else None
            client.report_outcome(self.lease, healthy=healthy, scope=scope, reason=reason, retry_after=retry_at)
        except Exception as exc:
            reason = redact_secrets(str(exc), (self.lease.secret_value,))
            _LOG.warning("[pool-lease] report failed: %s", reason)


def _configured_egress_profile(config: Mapping[str, object]) -> str | None:
    values = (config.get(key) for key in ("egress_profile_id", "pool_egress_profile_id"))
    return next((v.strip() for v in values if isinstance(v, str) and v.strip()), None)


def _validate_egress_profile(
    client: SubscriptionPoolClient, lease: LeaseAcquisition, configured_egress: str | None,
) -> None:
    if configured_egress is None or lease.egress_profile_id == configured_egress:
        return
    try:
        client.report_outcome(lease, healthy=False, scope="EGRESS", reason="egress_profile_mismatch")
    except Exception as exc:
        reason = redact_secrets(str(exc), (lease.secret_value,))
        _LOG.warning("[pool-lease] egress mismatch report failed: %s", reason)
    raise PoolLeaseUnavailableError("egress_profile_mismatch")


def _record_lease_telemetry(exchange: Any, lease: LeaseAcquisition) -> None:
    handler = getattr(getattr(exchange, "sink", None), "_handler", None)
    if handler is not None:
        setattr(handler, "_slot_ref", lease_slot_ref(lease))
    slot_label = (lease.account_id or lease.slot_id or "").strip()
    is_secret = isinstance(secret := lease.secret_value, str) and slot_label in (secret, secret.strip())
    if callable(meta_fn := getattr(handler, "_telemetry_meta", None)) and slot_label and not (is_secret or "@" in slot_label or slot_label.lower().startswith(_SECRET_PREFIXES)):
        try:
            meta_fn(account_id=slot_label)
        except Exception as exc:
            _LOG.debug("[pool-lease] telemetry meta hook failed: %s", type(exc).__name__)

def lease_slot_ref(lease: LeaseAcquisition) -> str:
    from core.attempt_attribution import make_slot_ref
    return make_slot_ref((lease.account_id or lease.slot_id or "").strip(), trusted_owner=True)

def _cache_series_session_id(adapter: Any, exchange: Any, headers: Mapping[str, Any]) -> str | None:
    if not cache_series_affinity_enabled():
        return None
    config = getattr(adapter, "config", None)
    per_request = config.get("per_request_headers") if isinstance(config, Mapping) else None
    if not isinstance(per_request, Mapping) or not any(
        "{session_affinity}" in str(template) for template in per_request.values()
    ):
        return None
    raw_body = getattr(exchange, "raw_body", None)
    namespace = getattr(adapter, "id", None) or config.get("id")
    if not isinstance(raw_body, (bytes, bytearray)) or not isinstance(namespace, str):
        return None
    return session_affinity(bytes(raw_body), headers, namespace) if namespace else None


def acquire_attempt_lease(adapter: Any, exchange: Any) -> AttemptPoolLease:
    if not pool_lease_enabled():
        return AttemptPoolLease(adapter, None)
    vendor = resolve_pool_vendor(adapter.config, getattr(adapter, "name", None))
    if vendor is None:
        return AttemptPoolLease(adapter, None)
    headers = {str(key).lower(): value for key, value in exchange.headers.items()}
    session = (_cache_series_session_id(adapter, exchange, headers)
               or headers.get("x-opencode-session") or headers.get("x-subagent-id"))
    model = str(exchange.request.get("model") or "")
    ttl_s = max(60, min(720, int(adapter.config.get("timeout_s", 180)) + 60))
    configured_egress = _configured_egress_profile(adapter.config)
    try:
        client = SubscriptionPoolClient(PoolClientConfig.from_env())
        lease = client.acquire_lease(
            vendor_id=vendor, model_id=model, session_id=str(session or uuid.uuid4().hex),
            ttl_s=ttl_s, egress_profile_id=configured_egress,
        )
    except PoolLeaseUnavailableError as exc:
        if "pool_credential_missing" in str(exc) or pool_fallback_mode() == "fail_closed":
            raise
        _LOG.warning("[pool-lease] static fallback: %s", redact_secrets(str(exc)))
        return AttemptPoolLease(adapter, None, shortage=exc)
    _validate_egress_profile(client, lease, configured_egress)
    _record_lease_telemetry(exchange, lease)
    acquired = f"vendor={lease.vendor_id} slot={lease.slot_id} model={lease.model_id} lease={lease.lease_id}"
    _LOG.info("[pool-lease] acquired %s", redact_secrets(acquired, (lease.secret_value,)))
    leased_adapter = copy(adapter)
    leased_adapter.config = {
        **adapter.config, "_leased_credential": lease.secret_value,
        "_leased_slot_id": lease.slot_id, "_leased_egress_profile_id": lease.egress_profile_id,
    }
    return AttemptPoolLease(leased_adapter, lease, client)


class _TrackedRuntime:
    def __init__(self, runtime: Any, lease: AttemptPoolLease) -> None:
        self._runtime, self._lease = runtime, lease

    def __getattr__(self, name: str) -> Any:
        return getattr(self._runtime, name)

    def close(self) -> None:
        try:
            status, retry, content_type, body = extract_runtime_http_meta(self._runtime)
            if status is not None:
                self._lease.record_status(status, retry, content_type=content_type, body=body)
        finally:
            self._runtime.close()


def _record_exception(lease: AttemptPoolLease, exc: BaseException) -> None:
    lease.record_error(exc)
    status, retry, content_type, body = extract_exception_http_meta(exc)
    if status is not None:
        lease.record_status(status, retry, content_type=content_type, body=body)


def _acquire_with_policy(
    adapter: Any, exchange: Any, runtime: PoolResilienceRuntime | None, policy: FailoverTierPolicy,
) -> AttemptPoolLease | None:
    """Аренда с одним повтором после очереди; ``None`` — клиент ушёл во время ожидания."""
    queue = runtime.queue if runtime and policy.allow_queue_t1 else None
    while True:
        marker = queue.release_marker() if queue else None
        try:
            attempt = acquire_attempt_lease(adapter, exchange)
            shortage = attempt.shortage
        except PoolLeaseUnavailableError as exc:
            attempt, shortage = None, exc
        capacity = shortage is not None and not str(shortage).startswith(_NOT_CAPACITY)
        if not capacity or runtime is None or queue is None:
            break
        decision = runtime.wait_for_slot(exchange, marker, policy)
        if decision.reason == "client_disconnected":
            return None
        if not decision.admitted:
            break
        queue = None
    # Нехватка слотов при T2 важнее static fallback; сбой сокета оставляет его в силе.
    if shortage and (attempt is None or (capacity and policy.allow_cross_provider_t2)):
        raise shortage
    return attempt


def run_pool_attempt(adapter: Any, exchange: Any, invoke: Any, runtime_type: Any, fail_context: Any) -> None:
    resilience = failover_runtime_from_config() if pool_lease_enabled() else None
    purpose = resolve_pool_purpose(exchange.headers)
    policy = tier_policy_for_purpose(purpose, flags=resilience and resilience.config.flags)
    # Явный False: у запроса нет владельца failover, отказ некому перехватить.
    if getattr(exchange.sink, "accepts_presend_errors", True) is False:
        policy = replace(policy, allow_cross_provider_t2=False)
    try:
        lease = _acquire_with_policy(adapter, exchange, resilience, policy)
    except PoolLeaseUnavailableError as exc:
        if resilience and policy.allow_cross_provider_t2:
            if str(exc).startswith(_SOCKET_FAILURE):
                raise PoolSocketTransientError from exc
            raise build_pool_capacity_refusal(
                "route_unavailable", _CAPACITY_RETRY_AFTER_S, resilience.config.budgets,
            ) from exc
        model, request_id = fail_context(exchange.request, exchange.headers, adapter.host)
        adapter._fail(exchange.sink, 503, "route_unavailable",
                      "subscription pool lease unavailable", model=model, request_id=request_id)
        return
    if lease is None:
        latch_client_gone(exchange.sink)
        return
    acquired_s = time.monotonic()

    def runtime_factory(current: Any, request: Any, settings: Any) -> _TrackedRuntime:
        headers = strip_internal_pool_headers(request.headers)
        if len(headers) != len(request.headers):
            request = replace(request, headers=headers)
        return _TrackedRuntime(runtime_type(current, request, settings), lease)

    try:
        invoke(lease.adapter, runtime_factory)
    except BaseException as exc:
        _record_exception(lease, exc)
        raise
    finally:
        lease.close()
        if resilience and lease.lease is not None:
            resilience.on_lease_released(exchange, acquired_s, purpose)
