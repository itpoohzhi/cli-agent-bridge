"""Fail-closed наблюдение успеха и ограниченный `_versions` в interactive-bypass SQ."""

from __future__ import annotations

import gc
import threading
import weakref
from collections.abc import Iterator
from typing import Any, cast

import pytest

from core import sq_interactive_policy as sqp
from core.request_id import current_request_id
from core.sq_types import Outcome, PairKey
from tests.sq_test_support import SqPaths
from tests.sq_test_support import sq_isolation as sq_isolation
from tests.sq_test_support import sq_publish_config as sq_publish_config
from tests.sq_test_support import sq_runtimes as sq_runtimes
from tests.test_sq_routing import MODEL, SqEnv, resolved, sq_env as sq_env

FLAG = "BRIDGE_SLIDING_QUARANTINE_INTERACTIVE_BYPASS_ENABLED"
MAX_REQUESTS = "BRIDGE_SQ_INTERACTIVE_BYPASS_MAX_REQUESTS"
WINDOW_S = "BRIDGE_SQ_INTERACTIVE_BYPASS_WINDOW_S"
_MODEL = MODEL.strip().lower()


class _Req:
    """Слабо-ссылаемый заменитель HTTP-запроса (`object()` не поддерживает weakref)."""


@pytest.fixture(autouse=True)
def bypass_env(monkeypatch: pytest.MonkeyPatch, sq_isolation: SqPaths) -> Iterator[None]:
    """Изолирует флаг, лимит=1 запрос/окно и singleton политики от рабочего стенда."""
    del sq_isolation
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv(MAX_REQUESTS, "1")
    monkeypatch.setenv(WINDOW_S, "60")
    sqp.reset_interactive_bypass_state()
    yield
    sqp.reset_interactive_bypass_state()


def _arm(route: Any) -> Any:
    """Довешивает penalty-tracker=None и quarantine denial на уже резолвленный маршрут.

    Маршрут обязан быть получен через `resolved()` ДО карантина пары: `resolve_post_route`
    сам вызывает `try_allow_interactive("selected")`, и повторный резолв УЖЕ закарантиненной
    пары с исчерпанным бюджетом вернёт 503 вместо маршрута (resolve-gate — тоже потребитель).
    """
    host = cast(Any, route.host)
    host._PENALTY_TRACKER = None
    host._quarantine_denial = lambda *_a: object()
    return route


def _quarantine_pair(sq_env: SqEnv) -> None:
    sq_env.runtime.record_outcome(
        PairKey(MODEL, "bridge"), Outcome.FAIL_503, now_s=sq_env.clock()
    )


def _enter(req_id: str, route: Any) -> bool:
    token = current_request_id.set(req_id)
    try:
        return sqp.try_allow_interactive(route, "selected", transport_id="bridge")
    finally:
        current_request_id.reset(token)


def _stale_success_from_other_thread(req_id: str) -> None:
    """Эмулирует запоздавший успех в потоке без скопированного ContextVar-контекста."""

    def run() -> None:
        token = current_request_id.set(req_id)
        try:
            sqp.record_interactive_success(MODEL)
        finally:
            current_request_id.reset(token)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()


def test_evicted_rid_cross_thread_success_cannot_wipe_bypass_budget(sq_env: SqEnv) -> None:
    pending_b, pending_c = resolved(), resolved()  # резолв ДО карантина: resolve-gate не тратит токен
    assert _enter("req-evict-a", resolved()) is False  # наблюдение до карантина, бюджет не тратится
    for i in range(520):
        assert _enter(f"req-evict-filler-{i}", resolved()) is False
    assert (_MODEL, "req-evict-a") not in sqp._LIMITER._obs_by_rid  # вытеснена из _obs_by_rid
    _quarantine_pair(sq_env)
    assert _enter("req-evict-b", _arm(pending_b)) is True  # единственный токен достаётся B
    _stale_success_from_other_thread("req-evict-a")
    assert _enter("req-evict-c", _arm(pending_c)) is False  # бюджет B остался цел


def test_post_full_reset_cross_thread_success_cannot_wipe_bypass_budget(
    sq_env: SqEnv,
) -> None:
    pending_b, pending_c = resolved(), resolved()  # резолв ДО карантина: resolve-gate не тратит токен
    assert _enter("req-reset-a", resolved()) is False
    sqp.reset_interactive_bypass_state()
    _quarantine_pair(sq_env)
    assert _enter("req-reset-b", _arm(pending_b)) is True
    _stale_success_from_other_thread("req-reset-a")
    assert _enter("req-reset-c", _arm(pending_c)) is False


def test_evicted_rid_cannot_hijack_same_context_grant(sq_env: SqEnv) -> None:
    pending_b, pending_c = resolved(), resolved()
    assert _enter("req-hijack-a", resolved()) is False  # A наблюдается до карантина
    for i in range(520):
        assert _enter(f"req-hijack-filler-{i}", resolved()) is False
    assert (_MODEL, "req-hijack-a") not in sqp._LIMITER._obs_by_rid  # A вытеснена
    _quarantine_pair(sq_env)
    assert _enter("req-hijack-b", _arm(pending_b)) is True  # единственный токен у B, тот же контекст
    obs_b = sqp._REQ_OBS.get()
    assert obs_b is not None and _MODEL in obs_b
    token = current_request_id.set("req-hijack-a")
    try:
        sqp.record_interactive_success(MODEL)  # A завершается в том же контексте
    finally:
        current_request_id.reset(token)
    assert sqp._REQ_OBS.get() == obs_b  # запись B не стёрта и не использована A
    assert _enter("req-hijack-c", _arm(pending_c)) is False  # бюджет B цел


def test_evicted_rid_reentering_with_same_route_keeps_birth_version(sq_env: SqEnv) -> None:
    route_a, pending_b, pending_c = resolved(), resolved(), resolved()
    assert _enter("req-reenter-a", route_a) is False  # A наблюдает v=0 до карантина
    for i in range(520):
        assert _enter(f"req-reenter-filler-{i}", resolved()) is False
    assert (_MODEL, "req-reenter-a") not in sqp._LIMITER._obs_by_rid  # rid A вытеснена
    birth = sqp._LIMITER.version(_MODEL)  # версия, наблюдённая A при первом ingress
    _quarantine_pair(sq_env)
    assert _enter("req-reenter-b", _arm(pending_b)) is True  # единственный токен у B
    assert sqp._LIMITER.version(_MODEL) > birth
    assert _enter("req-reenter-a", route_a) is False  # повторный ingress A: токена нет
    assert sqp._LIMITER._obs_by_rid[(_MODEL, "req-reenter-a")][1] == birth  # birth-версия, не версия B
    token = current_request_id.set("req-reenter-a")
    try:
        sqp.record_interactive_success(MODEL)  # успех A не должен стирать бюджет B
    finally:
        current_request_id.reset(token)
    assert _enter("req-reenter-c", _arm(pending_c)) is False  # бюджет B цел
    ing_a = weakref.ref(route_a.ingress)
    assert ing_a() in sqp._LIMITER._obs_by_ingress
    before = len(sqp._LIMITER._obs_by_ingress)
    del route_a
    _ = gc.collect()
    assert ing_a() is None  # weakref: ingress A освобождён, запись снята без reset
    assert len(sqp._LIMITER._obs_by_ingress) < before


def test_same_context_without_rid_reentry_cannot_wipe_other_grant(sq_env: SqEnv) -> None:
    route_a, pending_b, pending_c = resolved(), resolved(), resolved()
    assert current_request_id.get(None) is None  # без req_id, один и тот же контекст
    assert sqp.try_allow_interactive(route_a, "selected", transport_id="bridge") is False  # A: v=0
    birth = sqp._LIMITER.version(_MODEL)
    _quarantine_pair(sq_env)
    assert sqp.try_allow_interactive(_arm(pending_b), "selected", transport_id="bridge") is True
    obs_b = sqp._REQ_OBS.get()
    assert obs_b is not None and obs_b[_MODEL][1] > birth  # _REQ_OBS теперь версия B
    assert sqp.try_allow_interactive(route_a, "selected", transport_id="bridge") is False  # повторный ingress A
    assert sqp._LIMITER._obs_by_ingress[route_a.ingress][_MODEL][1] == birth  # birth A, не B
    assert sqp._REQ_OBS.get() is not None and sqp._REQ_OBS.get()[_MODEL][1] == birth  # pyright: ignore[reportOptionalSubscript]
    sqp.record_interactive_success(MODEL)  # CAS: birth != текущая версия -> бюджет B цел
    assert sqp.try_allow_interactive(_arm(pending_c), "selected", transport_id="bridge") is False


def test_versions_bounded_and_monotonic_no_aba() -> None:
    seen: list[int] = []
    for i in range(600):
        model = f"version-model-{i}"
        assert sqp._LIMITER.allow(model, _Req()) is True
        seen.append(sqp._LIMITER.version(model))
        sqp._LIMITER.reset(model)
    assert len(sqp._LIMITER._versions) <= 512
    assert seen == sorted(seen)
    assert len(seen) == len(set(seen))  # строго возрастают -- нет повторной (ABA) версии
    floor = sqp._LIMITER._evicted_version_floor
    assert all(sqp._LIMITER.version(f"version-model-{i}") >= floor for i in range(600))
