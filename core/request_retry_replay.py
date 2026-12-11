"""Shared replay gate, including legacy behavior behind the rollout switch."""
from __future__ import annotations

from typing import Any
from core.route_attempts import BRIDGE_OWNER, STATELESS_REPLAY_ENDPOINTS, AttemptState, RouteFailover, evaluate_replay, normalize_replay_endpoint
from core.route_health_policy import RetryBudgetConfig


def replay_gate(route: Any, state: AttemptState | None, config: RetryBudgetConfig, declared: RouteFailover | None, effort: str) -> bool:
    """Fail-closed: без известного effort и без реальных фактов попытки replay запрещён."""
    if state is None:
        return True
    from core.runtime_env import flag_enabled
    fixed = flag_enabled("retry_replay_gate_fix_enabled")
    if (
        not fixed and not effort
        and declared is not None
        and declared.opt_in
        and (state.status_code in declared.statuses or state.status_code in (401, 429, 503))
        and not state.committed
    ):
        # Маршрут явно объявил этот статус отказом слота: переход к следующему
        # слоту того же объявления — не replay исполненного запроса, а failover.
        return True
    path = getattr(route.handler, "path", None)
    endpoint = normalize_replay_endpoint(path) if isinstance(path, str) else ""
    if not effort and not fixed:
        return False
    effects = state.tool_side_effects
    if fixed:
        effects |= getattr(getattr(route.handler, "_exec_plan", None), "execution_mode", None) == "server" or bool(getattr(getattr(route.handler, "_exec_lease", None), "possible_effect_reached", False)) or bool(getattr(getattr(route.handler, "_exec_request", None), "requested_profile", None))
    facts: dict[str, object] = {"status_code": state.status_code, "timed_out": state.timed_out, "truncated": state.truncated, "wire_send_started": state.body_sent, "endpoint": endpoint, "tool_side_effects": effects or endpoint not in STATELESS_REPLAY_ENDPOINTS, "downstream_committed": state.committed, "retry_owner": BRIDGE_OWNER, "max_total_attempts": config.max_attempts, "canonical_model_id": route.model_id, "effort": effort}
    facts["allow_empty_effort"] = fixed
    return evaluate_replay(facts)["replay_allowed"] is True
