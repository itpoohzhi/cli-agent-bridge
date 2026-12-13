'''Тесты доставки Retry-After и отсутствия самоподпитки SQ-счётчиков на гейте.'''
from __future__ import annotations

# pyright: reportPrivateUsage=false

import inspect
import math
from dataclasses import dataclass, field
from threading import Lock
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from core.drain_policy import MIN_RETRY_AFTER_S
from core.http_post_routing import PostRequestContext, PostRoute
from core.route_attempts import AttemptPhase, AttemptState, _record_sq_outcome
from core.sq_route_gate import (
    _evaluate_pairs,
    _reject_quarantined,
    _supports_extra_headers,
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
    def __init__(self, snapshots: dict[PairKey, _Snapshot], denied: set[PairKey], retry_after_s: int) -> None:
        self.snapshots = snapshots
        self.denied = denied
        self.retry_after_s = retry_after_s

    def snapshot(self, pair: PairKey) -> _Snapshot | None:
        return self.snapshots.get(pair)

    def reconcile_expiries(self, now: float, epoch: int, pair: PairKey) -> list[object]:
        del now, epoch, pair
        return []

    def decide(self, pair: PairKey, now: float, epoch: int) -> SimpleNamespace:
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
        self._config = SimpleNamespace(single_route_protection_enabled=False)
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
        self.path = '/v1/chat/completions'

    def _reject(
        self, status: int, kind: str, *rest: object,
        extra_headers: dict[str, str] | None = None, **kwargs: object,
    ) -> bool:
        '''Фиксирует отказ гейта с позиционным или именованным extra_headers.'''
        del kwargs
        message = str(rest[0]) if rest else ''
        headers = extra_headers if extra_headers is not None or not rest[3:] else cast('dict[str, str] | None', rest[3])
        self.calls.append((status, kind, message, headers))
        return False


class _OldHandler:
    def __init__(self) -> None:
        self.calls: list[tuple[int, str, str]] = []
        self.path = '/v1/chat/completions'

    def _reject(self, status: int, kind: str, message: str, model: object, size: int) -> bool:
        del model, size
        self.calls.append((status, kind, message))
        return False


def _make_route(handler: object, model_id: str = _MODEL_ID, transport_id: str = _TRANSPORT_ID) -> PostRoute:
    model = {'backend': _BACKEND_ID, 'id': model_id, 'model': model_id, 'name': model_id}
    host = SimpleNamespace(BACKENDS={_BACKEND_ID: SimpleNamespace(id=transport_id)})
    ctx = PostRequestContext(handler=cast(Any, handler), host=cast(Any, host))
    return PostRoute(ingress=ctx, request={}, model_id=model_id, raw_model=model_id, model_len=2, model=model)


def _install_runtime(monkeypatch: pytest.MonkeyPatch, owner: _Owner) -> _Runtime:
    runtime = _Runtime(owner)
    monkeypatch.setattr('core.sq_composition.get_runtime', lambda: runtime)
    monkeypatch.setattr('core.route_attempts.get_runtime', lambda: runtime, raising=False)
    return runtime


def _owner_for(branch: str, retry_after_s: int) -> _Owner:
    bridge = PairKey(_MODEL_ID, 'bridge')
    transport = PairKey(_MODEL_ID, _TRANSPORT_ID)
    snapshots = {bridge: _Snapshot(consecutive_failures=4), transport: _Snapshot(consecutive_failures=3)}
    denied = {bridge} if branch == 'aggregate' else {transport}
    return _Owner(snapshots, denied, retry_after_s)


def _run_gate(branch: str, route: PostRoute) -> bool | None:
    if branch == 'aggregate':
        return aggregate_route_allowed(route, 'public-alias')
    return selected_pair_allowed(route)


@pytest.mark.parametrize('branch', ['aggregate', 'selected'])
@pytest.mark.parametrize('retry_after_s', [1, 3, 5])
def test_retry_after_on_both_gate_branches(monkeypatch: pytest.MonkeyPatch, branch: str, retry_after_s: int) -> None:
    '''Обе ветки гейта возвращают отказ с согласованным Retry-After.'''
    probe_interval_s = 5.0
    owner = _owner_for(branch, retry_after_s)
    _install_runtime(monkeypatch, owner)
    handler = _ModernHandler()
    route = _make_route(handler)

    assert _run_gate(branch, route) is False
    assert len(handler.calls) == 1
    status, kind, message, headers = handler.calls[0]
    assert (status, kind) == (503, 'model_penalized')
    assert ('public-alias' if branch == 'aggregate' else _MODEL_ID) in message
    assert headers == {'Retry-After': str(retry_after_s)}
    assert MIN_RETRY_AFTER_S <= retry_after_s <= math.ceil(probe_interval_s)
    assert headers == {'Retry-After': str(max(MIN_RETRY_AFTER_S, owner.min_review_after_s([], 0.0)))}


def test_retry_after_clamps_lower_bound() -> None:
    '''Локальный SQ-отказ не отдаёт неположительный Retry-After.'''
    refusal = build_sq_gate_refusal(0, 'quarantined')
    assert dict(refusal.response_headers) == {'Retry-After': str(MIN_RETRY_AFTER_S)}


@pytest.mark.parametrize('branch', ['aggregate', 'selected'])
def test_gate_retry_after_fallback(monkeypatch: pytest.MonkeyPatch, branch: str) -> None:
    '''При отсутствии расчётного интервала гейт использует безопасный fallback.'''
    _install_runtime(monkeypatch, _Owner({}, set(), 5))
    monkeypatch.setattr('core.sq_route_gate._evaluate_pairs', lambda _r, _m, _t, **_kw: (False, None))
    handler = _ModernHandler()
    assert _run_gate(branch, _make_route(handler)) is False
    assert handler.calls[-1][3] == {'Retry-After': str(MIN_RETRY_AFTER_S)}


@pytest.mark.parametrize('branch', ['aggregate', 'selected'])
def test_old_handler_reject_without_send_raises(monkeypatch: pytest.MonkeyPatch, branch: str) -> None:
    '''Старый 5-аргументный _reject без _send вызывает явную RuntimeError.'''
    _install_runtime(monkeypatch, _owner_for(branch, 3))
    handler = _OldHandler()
    with pytest.raises(RuntimeError, match='headerless 503'):
        _run_gate(branch, _make_route(handler))
    assert handler.calls == []


@pytest.mark.parametrize('branch', ['aggregate', 'selected'])
def test_repeated_gate_refusals_do_not_feed_sq_counters(monkeypatch: pytest.MonkeyPatch, branch: str) -> None:
    '''Сто отказов не меняют samples и не самоподписывают SQ через outcome.'''
    owner = _owner_for(branch, 4)
    runtime = _install_runtime(monkeypatch, owner)
    handler = _ModernHandler()
    route = _make_route(handler)
    initial_failures = {pair: snapshot.consecutive_failures for pair, snapshot in owner.snapshots.items()}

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
        _record_sq_outcome(_MODEL_ID, transport, state, error=refusal)

    runtime.record_outcome.assert_not_called()
    for pair, snapshot in owner.snapshots.items():
        assert snapshot.samples == []
        assert snapshot.consecutive_failures == initial_failures[pair]


def test_evaluate_pairs_allows_when_reload_fails() -> None:
    """Сбой перезагрузки состояния SQ не блокирует запрос (fail-open гейта)."""
    runtime = SimpleNamespace(_lock=Lock(), _reload=lambda _now: False)
    assert _evaluate_pairs(cast(Any, runtime), _MODEL_ID, None) == (True, None)


@pytest.mark.parametrize('handler', [None, SimpleNamespace(), SimpleNamespace(_reject=None)])
def test_missing_handler_reject_raises_without_route_fallback(handler: object) -> None:
    calls: list[tuple[int, str, str]] = []

    def reject(status: int, kind: str, message: str) -> bool:
        calls.append((status, kind, message))
        return False

    route = SimpleNamespace(handler=handler, reject=reject)
    with pytest.raises(RuntimeError, match='headerless 503'):
        _reject_quarantined(cast(Any, route), 'quarantined', 5)
    assert calls == []


@pytest.mark.parametrize('branch', ['aggregate', 'selected'])
def test_gate_adapter_uses_send_when_reject_lacks_extra_headers(
    monkeypatch: pytest.MonkeyPatch, branch: str
) -> None:
    '''При несовместимом _reject гейт доставляет 503 + Retry-After через _send.'''
    _install_runtime(monkeypatch, _owner_for(branch, 3))
    sent: list[tuple[int, dict[str, object], dict[str, str] | None]] = []

    class _SendAdapter(_OldHandler):
        def _send(self, code: int, payload: dict[str, object], extra_headers: dict[str, str] | None = None) -> None:
            sent.append((code, payload, extra_headers))

    handler = _SendAdapter()
    assert _run_gate(branch, _make_route(handler)) is False
    assert handler.calls == []
    assert len(sent) == 1 and sent[0][0] == 503 and sent[0][2] == {'Retry-After': '3'}
    err = cast(dict[str, object], sent[0][1]['error'])
    assert (err['type'], err['code']) == ('model_penalized', 'model_penalized')


def test_reject_with_var_keyword_receives_extra_headers() -> None:
    '''Handler._reject с **kwargs получает extra_headers с Retry-After.'''
    seen: list[dict[str, str] | None] = []

    def _reject(*_args: object, **kwargs: object) -> bool:
        seen.append(cast('dict[str, str] | None', kwargs.get('extra_headers')))
        return False

    handler = SimpleNamespace(path='/v1/chat/completions', _reject=_reject)
    assert _reject_quarantined(_make_route(handler), 'quarantined', 4) is False
    assert seen == [{'Retry-After': '4'}]


def test_positional_only_extra_headers_rejected_and_memoized(monkeypatch: pytest.MonkeyPatch) -> None:
    '''POSITIONAL_ONLY extra_headers отвергается; проверка сигнатуры мемоизируется.'''
    reject_calls: list[object] = []
    sent: list[tuple[int, dict[str, str] | None]] = []

    def _pos_only(status: int, kind: str, msg: str, extra_headers: object = None, /) -> bool:
        reject_calls.append((status, kind, msg, extra_headers))
        return False

    def _send(code: int, _payload: object, extra_headers: dict[str, str] | None = None) -> None:
        sent.append((code, extra_headers))

    with pytest.raises(RuntimeError, match='headerless 503'):
        _reject_quarantined(_make_route(SimpleNamespace(path='/v1/chat/completions', _reject=_pos_only)), 'q', 6)
    ok_handler = SimpleNamespace(path='/v1/chat/completions', _reject=_pos_only, _send=_send)
    assert _reject_quarantined(_make_route(ok_handler), 'q', 6) is False
    assert reject_calls == [] and sent == [(503, {'Retry-After': '6'})]
    sig_calls, orig_sig = 0, inspect.signature

    def _counting_sig(obj: object) -> inspect.Signature:
        nonlocal sig_calls
        sig_calls += 1
        return orig_sig(cast(Any, obj))

    class _FreshHandler:
        def _reject(self, *_a: object, extra_headers: dict[str, str] | None = None) -> bool:
            return bool(extra_headers)

    monkeypatch.setattr(inspect, 'signature', _counting_sig)
    assert _supports_extra_headers(_FreshHandler()._reject) is True
    assert _supports_extra_headers(_FreshHandler()._reject) is True
    assert sig_calls == 1
