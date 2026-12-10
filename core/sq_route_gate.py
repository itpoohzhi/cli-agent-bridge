"""SQ admission for catalog model identities and selected transport pairs."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from core.sq_types import PairKey

if TYPE_CHECKING:
    from core.http_post_routing import PostRoute
    from core.sq_composition import SlidingQuarantineRuntime


def _pairs_allowed(
    runtime: SlidingQuarantineRuntime,
    model_id: str,
    transport_id: str | None,
) -> bool:
    """Reconcile and publish expiry effects before deciding, under the runtime lock.

    The bridge record is a compatibility restriction only. Its history stays
    separate from the selected transport's samples and admission capacity.
    """
    with runtime._lock:
        now = time.time()
        if not runtime._reload(now):
            return True
        aggregate = PairKey(model_id, "bridge")
        pairs = [aggregate] if runtime.owner.snapshot(aggregate) is not None else []
        if transport_id is not None:
            actual = PairKey(model_id, transport_id)
            if actual not in pairs:
                pairs.append(actual)
        epoch = runtime.epoch_owner.epoch
        for pair in pairs:
            effects = runtime.owner.reconcile_expiries(now, epoch, pair)
            if effects:
                runtime._effects(effects, now)
            if not runtime.owner.decide(pair, now, epoch).allow:
                return False
        return True


def aggregate_route_allowed(route: PostRoute, requested_id: str) -> bool | None:
    """Check only an existing bridge record; None delegates to legacy policy."""
    from core.sq_composition import get_runtime

    runtime = get_runtime()
    if not runtime.is_enabled():
        return None
    if _pairs_allowed(runtime, route.model_id, None):
        return True
    return route.reject(
        503, "model_penalized", f"Model '{requested_id}' is temporarily quarantined"
    )


def selected_pair_allowed(route: PostRoute) -> bool:
    """Check the actual adapter ID for canonical and provider-scoped ingress alike.

    Rejections use the existing HTTP terminal path; no transport has run and no
    failure observation is recorded by admission.
    """
    from core.sq_composition import get_runtime

    runtime = get_runtime()
    if not runtime.is_enabled():
        return True
    selected = route.host.BACKENDS.get(route.model["backend"])
    transport_id = getattr(selected, "id", None)
    if _pairs_allowed(runtime, route.model_id, transport_id):
        return True
    return route.reject(
        503, "model_penalized", f"Model '{route.model_id}' is temporarily quarantined"
    )
