'''Тесты доставки Retry-After и отсутствия самоподпитки SQ-счётчиков на гейте.'''

from __future__ import annotations

# pyright: reportPrivateUsage=false

import inspect
import math
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from threading import Lock
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from core.http_post_routing import PostRoute
from core.route_attempts import AttemptPhase, AttemptState, _record_sq_outcome
from core.sq_route_gate import (
    aggregate_route_allowed,
    build_sq_gate_refusal,
    selected_pair_allowed,
)
from core.sq_types import PairKey

_MODEL_ID = 'canonical-model'
_TRANSPORT_ID = 'test-transport'
_BACKEND_ID = 'test-backend'


@dataclass
class _Snapshot:
    samples: list[object] = field(default_factory=list)
    consecutive_failures: int = 0


class _Owner:
    def __init__(
        self,
        snapshots: dict[PairKey, _Snapshot],
        denied: set[PairKey],
        retry_after_s: int,
    ) -> None:
        self.snapshots = snapshots
        self.denied = denied
        self.retry_after_s = retry_after_s

    def snapshot(self, pair: PairKey) -> _Snapshot | None:
        return self.snapshots.get(pair)

    def reconcile_expiries(
        self,
        now: float,
        epoch: int,
        pair: PairKey,
    ) -> list[object]:
        del now, epoch, pair
        return []

    def decide(
        self,
        pair: PairKey,
        now: float,
        epoch: int,
    ) -> SimpleNamespace:
        del now, epoch
        return SimpleNamespace(allow=pair not in self.denied)

    def min_review_after_s(self, pairs: list[PairKey], now: float) -> int:
        del pairs, now
        return self.retry_after_s


class _Runtime:
    def __init__(self, owner: _Owner) -> None:
        self._lock = Lock()
        self.owner = owner
        self.epoch_owner = SimpleNamespace(epoch=7)
        self.record_outcome: Mock = Mock()

    def is_enabled(self) -> bool:
        return True

    def _reload(self, now: float) -> bool:
        del now
        return True

    def _effects(self, effects: list[object], now: float) -> None:
        del effects, now


class _ModernHandler:
    def __init__(self) -> None:
        self.calls: list[tuple[int, str, str, dict[str, str] | None]] = []

    def _reject(
        self,
        status: int,
        kind: str,
        message: str,
        model: object,
        size: int,
        extra_headers: dict[str, str] | None = None,
    ) -> bool:
        del model, size
        self.calls.append((status, kind, message, extra_headers))
        return False


class _OldHandler:
    def __init__(self) -> None:
        self.calls: list[tuple[int, str, str]] = []

    def _reject(
        self,
        status: int,
        kind: str,
        message: str,
        model: object,
        size: int,
    ) -> bool:
        del model, size
        self.calls.append((status, kind, message))
        return False


def _make_route(
    handler: object,
    model_id: str = _MODEL_ID,
    transport_id: str = _TRANSPORT_ID,
) -> PostRoute:
    model = {
        'backend': _BACKEND_ID,
        'id': model_id,
        'model': model_id,
        'name': model_id,
    }
    host = SimpleNamespace(
        BACKENDS={_BACKEND_ID: SimpleNamespace(id=transport_id)},
    )
    context = SimpleNamespace(
        raw_body=b'',
        body=b'',
        payload={},
        requested_id=model_id,
        model=model,
        size=0,
        body_size=0,
        raw=b'{}',
        request={},
        handler=handler,
        host=host,
    )
    values: dict[str, object] = {
        'handler': handler,
        '_handler': handler,
        'host': host,
        '_host': host,
        'model': model,
        '_model': model,
        'model_id': model_id,
        '_model_id': model_id,
        'requested_id': model_id,
        '_requested_id': model_id,
        'context': context,
        '_context': context,
        'request_context': context,
        'ctx': context,
        'request': context,
        'payload': {},
        'raw_body': b'',
        'body': b'',
        'size': 0,
        'transport_id': transport_id,
    }
    constructor = cast(Callable[..., PostRoute], PostRoute)
    signature = inspect.signature(constructor)
    kwargs = {
        name: values[name]
        for name in signature.parameters
        if name in values
    }
    for name, parameter in signature.parameters.items():
        if name in kwargs:
            continue
        if parameter.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        if parameter.default is inspect.Parameter.empty:
            kwargs[name] = context
    try:
        return constructor(**kwargs)
    except (TypeError, ValueError):
        route = object.__new__(PostRoute)
        for name, value in values.items():
            with suppress(AttributeError, TypeError):
                object.__setattr__(route, name, value)
        return route


def _install_runtime(
    monkeypatch: pytest.MonkeyPatch,
    owner: _Owner,
) -> _Runtime:
    runtime = _Runtime(owner)
    monkeypatch.setattr('core.sq_composition.get_runtime', lambda: runtime)
    monkeypatch.setattr(
        'core.route_attempts.get_runtime',
        lambda: runtime,
        raising=False,
    )
    return runtime


def _owner_for(branch: str, retry_after_s: int) -> _Owner:
    bridge = PairKey(_MODEL_ID, 'bridge')
    transport = PairKey(_MODEL_ID, _TRANSPORT_ID)
    snapshots = {
        bridge: _Snapshot(consecutive_failures=4),
        transport: _Snapshot(consecutive_failures=3),
    }
    denied = {bridge} if branch == 'aggregate' else {transport}
    return _Owner(snapshots, denied, retry_after_s)


def _run_gate(branch: str, route: PostRoute) -> bool | None:
    if branch == 'aggregate':
        return aggregate_route_allowed(route, 'public-alias')
    return selected_pair_allowed(route)


@pytest.mark.parametrize('branch', ['aggregate', 'selected'])
@pytest.mark.parametrize('retry_after_s', [1, 3, 5])
def test_retry_after_on_both_gate_branches(
    monkeypatch: pytest.MonkeyPatch,
    branch: str,
    retry_after_s: int,
) -> None:
    '''Обе ветки гейта возвращают отказ с согласованным Retry-After.'''
    probe_interval_s = 5.0
    owner = _owner_for(branch, retry_after_s)
    _install_runtime(monkeypatch, owner)
    handler = _ModernHandler()
    route = _make_route(handler)

    result = _run_gate(branch, route)

    assert result is False
    assert len(handler.calls) == 1
    status, kind, message, headers = handler.calls[0]
    assert status == 503
    assert kind == 'model_penalized'
    expected_label = 'public-alias' if branch == 'aggregate' else _MODEL_ID
    assert expected_label in message
    assert headers == {'Retry-After': str(retry_after_s)}
    assert 1 <= retry_after_s <= math.ceil(probe_interval_s)
    expected = max(1, owner.min_review_after_s([], 0.0))
    assert headers == {'Retry-After': str(expected)}


def test_retry_after_clamps_lower_bound() -> None:
    '''Локальный SQ-отказ не отдаёт неположительный Retry-After.'''
    refusal = build_sq_gate_refusal(0, 'quarantined')

    assert dict(refusal.response_headers) == {'Retry-After': '1'}


@pytest.mark.parametrize('branch', ['aggregate', 'selected'])
def test_gate_retry_after_fallback(
    monkeypatch: pytest.MonkeyPatch,
    branch: str,
) -> None:
    '''При отсутствии расчётного интервала гейт использует безопасный fallback.'''
    owner = _Owner({}, set(), 5)
    _install_runtime(monkeypatch, owner)
    monkeypatch.setattr(
        'core.sq_route_gate._evaluate_pairs',
        lambda _runtime, _model_id, _transport_id: (False, None),
    )
    handler = _ModernHandler()
    route = _make_route(handler)

    result = _run_gate(branch, route)

    assert result is False
    assert handler.calls[-1][3] == {'Retry-After': '1'}


@pytest.mark.parametrize('branch', ['aggregate', 'selected'])
def test_old_handler_reject_signature_remains_supported(
    monkeypatch: pytest.MonkeyPatch,
    branch: str,
) -> None:
    '''Старая пятиаргументная заглушка Handler._reject не ломает гейт.'''
    owner = _owner_for(branch, 3)
    _install_runtime(monkeypatch, owner)
    handler = _OldHandler()
    route = _make_route(handler)

    result = _run_gate(branch, route)

    assert result is False
    assert len(handler.calls) == 1
    assert handler.calls[0][0:2] == (503, 'model_penalized')


@pytest.mark.parametrize('branch', ['aggregate', 'selected'])
def test_repeated_gate_refusals_do_not_feed_sq_counters(
    monkeypatch: pytest.MonkeyPatch,
    branch: str,
) -> None:
    '''Сто отказов не меняют samples и не самоподписывают SQ через outcome.'''
    owner = _owner_for(branch, 4)
    runtime = _install_runtime(monkeypatch, owner)
    handler = _ModernHandler()
    route = _make_route(handler)
    initial_failures = {
        pair: snapshot.consecutive_failures
        for pair, snapshot in owner.snapshots.items()
    }

    for _ in range(100):
        assert _run_gate(branch, route) is False

    runtime.record_outcome.assert_not_called()
    for pair, snapshot in owner.snapshots.items():
        assert snapshot.samples == []
        assert snapshot.consecutive_failures == initial_failures[pair]

    state = AttemptState(phase=AttemptPhase.COMMITTED)
    transport = 'bridge' if branch == 'aggregate' else _TRANSPORT_ID
    for _ in range(100):
        refusal = build_sq_gate_refusal(4, 'quarantined')
        _record_sq_outcome(
            _MODEL_ID,
            transport,
            state,
            error=refusal,
        )

    runtime.record_outcome.assert_not_called()
    for pair, snapshot in owner.snapshots.items():
        assert snapshot.samples == []
        assert snapshot.consecutive_failures == initial_failures[pair]
