"""Subscription leases scoped to individual passthrough attempts."""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Mapping
from copy import copy
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

from core import runtime_env
from core.session_affinity import cache_series_affinity_enabled, session_affinity
from core.subscription_pool_client import (
    LeaseAcquisition,
    PoolClientConfig,
    PoolLeaseUnavailableError,
    SubscriptionPoolClient,
    redact_secrets,
)

_LOG = logging.getLogger(__name__)
_SECRET_PREFIXES: tuple[str, ...] = ("oc_sk_", "sk-", "bearer ")


def pool_lease_enabled() -> bool:
    return runtime_env.flag_enabled("BRIDGE_SUBSCRIPTION_POOL_ENABLED")


def _setting(name: str, default: str) -> str:
    reader = getattr(runtime_env, "get_hot_env_value", None)
    value = reader(name) if callable(reader) else None
    if value in (None, ""):
        value = os.environ.get(name)
    return str(value) if value not in (None, "") else default


def pool_fallback_mode() -> str:
    mode = _setting("BRIDGE_SUBSCRIPTION_POOL_FALLBACK_MODE", "static_fallback")
    return mode if mode in ("static_fallback", "fail_closed") else "fail_closed"


def pool_vendors() -> frozenset[str]:
    return frozenset(
        item.strip() for item in
        _setting("BRIDGE_SUBSCRIPTION_POOL_VENDORS", "opencode-go").split(",")
        if item.strip()
    )


def resolve_pool_vendor(
    config: Mapping[str, object], adapter_name: str | None = None,
) -> str | None:
    failover = config.get("failover")
    pool = failover.get("pool") if isinstance(failover, Mapping) else None
    candidates = (
        config.get("quota_group"),
        config.get("failover_pool"),
        pool,
        config.get("owned_by"),
        config.get("id"),
        config.get("name"),
        adapter_name,
    )
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        for vendor in sorted(pool_vendors(), key=lambda value: (-len(value), value)):
            if candidate == vendor or candidate.startswith(f"{vendor}-"):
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
    ) -> None:
        self.adapter = adapter
        self.lease = lease
        self.status_code: int | None = None
        self.retry_after: str | None = None
        self.failed_exc: BaseException | None = None
        self._client = client
        self._closed = False

    def record_status(
        self, status_code: int, retry_after_header: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.retry_after = retry_after_header

    def record_error(self, exc: BaseException) -> None:
        self.failed_exc = exc

    def _outcome(self) -> tuple[bool, str, str]:
        status = self.status_code
        if status is not None and 200 <= status < 300:
            return True, "ACCOUNT", "ok"
        if status in (429, 401, 402, 403):
            return False, "ACCOUNT", f"http_{status}"
        if status is not None and status >= 500:
            return False, "TRANSIENT", f"http_{status}"
        if self.failed_exc is not None:
            return False, "TRANSIENT", type(self.failed_exc).__name__
        if status is None:
            return False, "TRANSIENT", "unobserved_response"
        return True, "ACCOUNT", "completed"

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.lease is None:
            return
        try:
            client = self._client or SubscriptionPoolClient(PoolClientConfig.from_env())
            healthy, scope, reason = self._outcome()
            client.report_outcome(
                self.lease, healthy=healthy, scope=scope, reason=reason,
                retry_after=parse_retry_after(self.retry_after)
                if self.status_code == 429 else None,
            )
        except Exception as exc:
            _LOG.warning("[pool-lease] report failed: %s", redact_secrets(
                str(exc), (self.lease.secret_value,)
            ))


def _configured_egress_profile(config: Mapping[str, object]) -> str | None:
    for key in ("egress_profile_id", "pool_egress_profile_id"):
        value = config.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _validate_egress_profile(
    client: SubscriptionPoolClient, lease: LeaseAcquisition, configured_egress: str | None,
) -> None:
    if configured_egress is None or lease.egress_profile_id == configured_egress:
        return
    try:
        client.report_outcome(
            lease, healthy=False, scope="EGRESS", reason="egress_profile_mismatch",
        )
    except Exception as exc:
        _LOG.warning("[pool-lease] egress mismatch report failed: %s", redact_secrets(
            str(exc), (lease.secret_value,),
        ))
    raise PoolLeaseUnavailableError("egress_profile_mismatch")


def _record_lease_telemetry(exchange: Any, lease: LeaseAcquisition) -> None:
    handler = getattr(getattr(exchange, "sink", None), "_handler", None)
    meta_fn = getattr(handler, "_telemetry_meta", None)
    if not callable(meta_fn):
        return
    slot_label = (lease.account_id or lease.slot_id or "").strip()
    secret = lease.secret_value if isinstance(lease.secret_value, str) else ""
    if (
        not slot_label
        or slot_label.lower().startswith(_SECRET_PREFIXES)
        or (secret and slot_label in (secret, secret.strip()))
    ):
        return
    try:
        meta_fn(account_id=slot_label)
    except Exception as exc:
        _LOG.debug("[pool-lease] telemetry meta hook failed: %s", type(exc).__name__)


def _cache_series_session_id(
    adapter: Any, exchange: Any, headers: Mapping[str, Any]
) -> str | None:
    if not cache_series_affinity_enabled():
        return None
    config = getattr(adapter, "config", None)
    if not isinstance(config, Mapping):
        return None
    per_request = config.get("per_request_headers")
    if not isinstance(per_request, Mapping):
        return None
    if not any(
        "{session_affinity}" in str(template) for template in per_request.values()
    ):
        return None
    raw_body = getattr(exchange, "raw_body", None)
    if not isinstance(raw_body, (bytes, bytearray)):
        return None
    namespace = getattr(adapter, "id", None)
    if not namespace:
        namespace = config.get("id")
    if not isinstance(namespace, str) or not namespace:
        return None
    return session_affinity(bytes(raw_body), headers, namespace)


def acquire_attempt_lease(adapter: Any, exchange: Any) -> AttemptPoolLease:
    if not pool_lease_enabled():
        return AttemptPoolLease(adapter, None)
    vendor = resolve_pool_vendor(adapter.config, getattr(adapter, "name", None))
    if vendor is None:
        return AttemptPoolLease(adapter, None)
    headers = {str(key).lower(): value for key, value in exchange.headers.items()}
    session = (
        _cache_series_session_id(adapter, exchange, headers)
        or headers.get("x-opencode-session")
        or headers.get("x-subagent-id")
    )
    model = str(exchange.request.get("model") or "")
    ttl_s = max(60, min(720, int(adapter.config.get("timeout_s", 180)) + 60))
    configured_egress = _configured_egress_profile(adapter.config)
    try:
        client = SubscriptionPoolClient(PoolClientConfig.from_env())
        lease = client.acquire_lease(
            vendor_id=vendor, model_id=model,
            session_id=str(session or uuid.uuid4().hex), ttl_s=ttl_s,
            egress_profile_id=configured_egress,
        )
    except PoolLeaseUnavailableError as exc:
        if "pool_credential_missing" in str(exc) or pool_fallback_mode() == "fail_closed":
            raise
        _LOG.warning("[pool-lease] static fallback: %s", redact_secrets(str(exc)))
        return AttemptPoolLease(adapter, None)
    _validate_egress_profile(client, lease, configured_egress)
    _record_lease_telemetry(exchange, lease)
    _LOG.info("%s", redact_secrets(
        "[pool-lease] acquired vendor=%s slot=%s model=%s lease=%s"
        % (lease.vendor_id, lease.slot_id, lease.model_id, lease.lease_id),
        (lease.secret_value,),
    ))
    leased_adapter = copy(adapter)
    leased_adapter.config = {
        **adapter.config, "_leased_credential": lease.secret_value,
        "_leased_slot_id": lease.slot_id,
        "_leased_egress_profile_id": lease.egress_profile_id,
    }
    return AttemptPoolLease(leased_adapter, lease, client)


class _TrackedRuntime:
    def __init__(self, runtime: Any, lease: AttemptPoolLease) -> None:
        self._runtime = runtime
        self._lease = lease

    def __getattr__(self, name: str) -> Any:
        return getattr(self._runtime, name)

    def close(self) -> None:
        try:
            response = self._runtime.response
            if response is not None:
                self._lease.record_status(response.status, response.getheader("Retry-After"))
        finally:
            self._runtime.close()


def _record_exception(lease: AttemptPoolLease, exc: BaseException) -> None:
    lease.record_error(exc)
    status = getattr(exc, "status", None)
    if isinstance(status, int):
        headers = getattr(exc, "headers", ())
        items = headers.items() if isinstance(headers, Mapping) else headers
        retry = next((str(value) for key, value in items
                      if str(key).lower() == "retry-after"), None)
        lease.record_status(status, retry)


def run_pool_attempt(
    adapter: Any, exchange: Any, invoke: Any, runtime_type: Any, fail_context: Any,
) -> None:
    try:
        lease = acquire_attempt_lease(adapter, exchange)
    except PoolLeaseUnavailableError:
        model, request_id = fail_context(exchange.request, exchange.headers, adapter.host)
        adapter._fail(
            exchange.sink, 503, "route_unavailable",
            "subscription pool lease unavailable", model=model, request_id=request_id,
        )
        return

    def runtime_factory(current: Any, request: Any, settings: Any) -> _TrackedRuntime:
        return _TrackedRuntime(runtime_type(current, request, settings), lease)

    try:
        invoke(lease.adapter, runtime_factory)
    except BaseException as exc:
        _record_exception(lease, exc)
        raise
    finally:
        lease.close()
