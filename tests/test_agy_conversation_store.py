from __future__ import annotations

import threading
from dataclasses import FrozenInstanceError

import pytest

from core.agy_conversation_store import (
    AgyConversationStore,
    ConversationRecord,
    PromptCheckpoint,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _record(cid: str) -> ConversationRecord:
    return ConversationRecord(
        cid=cid,
        checkpoint=PromptCheckpoint(length=len(cid), digest=f'digest-{cid}', echo=(cid,)),
        input_tokens=7,
    )


def _insert(
    store: AgyConversationStore,
    key: tuple[str, str],
    record: ConversationRecord,
) -> int:
    epoch = store.current_epoch()
    assert store.commit(key, record, expected_epoch=epoch, is_enabled=lambda: True)
    return epoch


def test_default_capacity_is_256_with_peek_and_claim() -> None:
    clock = FakeClock()
    store = AgyConversationStore(clock=clock)
    keys = [('default', str(index)) for index in range(257)]
    records = [_record(str(index)) for index in range(257)]
    for index in range(256):
        _insert(store, keys[index], records[index])
    epoch = store.current_epoch()
    assert store.size() == 256
    assert store.peek(keys[0]) == records[0]
    _insert(store, keys[256], records[256])
    assert store.size() == 256
    assert store.peek(keys[1]) is None
    assert store.claim(keys[1], records[1]) is None
    assert store.claim(keys[0], records[0]) == epoch


def test_default_ttl_is_1800_seconds() -> None:
    clock = FakeClock()
    store = AgyConversationStore(clock=clock)
    key = ('ttl', 'default')
    record = _record('default')
    _insert(store, key, record)
    clock.now = 1799.9
    assert store.peek(key) == record
    clock.now = 1800.0
    assert store.peek(key) is None
    assert store.size() == 0


def test_peek_removes_entry_at_explicit_ttl() -> None:
    clock = FakeClock()
    store = AgyConversationStore(ttl_s=1800.0, clock=clock)
    key = ('ttl', 'peek')
    record = _record('peek')
    _insert(store, key, record)
    clock.now = 1799.9
    assert store.peek(key) == record
    assert store.size() == 1
    clock.now = 1800.0
    assert store.peek(key) is None
    assert store.size() == 0


def test_claim_succeeds_before_ttl_and_removes_expired_entry() -> None:
    clock = FakeClock()
    store = AgyConversationStore(ttl_s=1800.0, clock=clock)
    live_key = ('ttl', 'live')
    expired_key = ('ttl', 'expired')
    live_record = _record('live')
    expired_record = _record('expired')
    epoch = _insert(store, live_key, live_record)
    _insert(store, expired_key, expired_record)
    clock.now = 1799.9
    assert store.claim(live_key, live_record) == epoch
    assert store.size() == 1
    clock.now = 1800.0
    assert store.claim(expired_key, expired_record) is None
    assert store.size() == 0


def test_peek_moves_key_to_lru_tail() -> None:
    store = AgyConversationStore(max_entries=2, clock=FakeClock())
    first_key, second_key, third_key = ('lru', 'a'), ('lru', 'b'), ('lru', 'c')
    first, second, third = _record('a'), _record('b'), _record('c')
    _insert(store, first_key, first)
    _insert(store, second_key, second)
    assert store.peek(first_key) == first
    _insert(store, third_key, third)
    assert store.peek(second_key) is None
    assert store.peek(first_key) == first
    assert store.peek(third_key) == third


def test_claim_commit_update_moves_key_to_lru_tail() -> None:
    store = AgyConversationStore(max_entries=2, clock=FakeClock())
    first_key, second_key, third_key = ('lru', 'a'), ('lru', 'b'), ('lru', 'c')
    first, second, third = _record('a'), _record('b'), _record('c')
    _insert(store, first_key, first)
    _insert(store, second_key, second)
    epoch = store.claim(first_key, first)
    assert epoch is not None
    updated = _record('a-updated')
    assert store.commit(first_key, updated, expected_epoch=epoch, is_enabled=lambda: True)
    _insert(store, third_key, third)
    assert store.peek(second_key) is None
    assert store.peek(first_key) == updated
    assert store.peek(third_key) == third


def test_claim_requires_matching_record() -> None:
    store = AgyConversationStore(clock=FakeClock())
    key = ('claim', 'identity')
    record = _record('original')
    other = ConversationRecord(
        cid=record.cid,
        checkpoint=record.checkpoint,
        input_tokens=record.input_tokens + 1,
    )
    epoch = _insert(store, key, record)
    assert store.claim(key, other) is None
    assert store.peek(key) == record
    assert store.size() == 1
    assert store.claim(key, record) == epoch
    assert store.peek(key) is None


def test_concurrent_claim_has_exactly_one_winner() -> None:
    store = AgyConversationStore(clock=FakeClock())
    key = ('concurrent', 'claim')
    record = _record('concurrent')
    epoch = _insert(store, key, record)
    barrier = threading.Barrier(32)
    results: list[int | None] = [None] * 32

    def worker(index: int) -> None:
        barrier.wait(timeout=5)
        results[index] = store.claim(key, record)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(32)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [result for result in results if result is not None]
    assert winners == [epoch]
    assert results.count(None) == 31
    assert store.size() == 0


def test_clear_removes_all_and_advances_epoch() -> None:
    store = AgyConversationStore(clock=FakeClock())
    for index in range(3):
        _insert(store, ('clear', str(index)), _record(str(index)))
    previous_epoch = store.current_epoch()
    assert store.clear() == 3
    assert store.size() == 0
    assert store.epoch >= previous_epoch + 1
    assert store.current_epoch() == store.epoch


def test_late_commit_after_clear_is_rejected() -> None:
    store = AgyConversationStore(clock=FakeClock())
    key = ('late', 'commit')
    record = _record('late')
    old_epoch = _insert(store, key, record)
    assert store.clear() == 1
    assert not store.commit(
        key, record, expected_epoch=old_epoch, is_enabled=lambda: True
    )
    assert store.peek(key) is None
    assert store.size() == 0


def test_disabled_commit_does_not_insert() -> None:
    store = AgyConversationStore(clock=FakeClock())
    key = ('disabled', 'commit')
    record = _record('disabled')
    epoch = store.current_epoch()
    assert not store.commit(key, record, expected_epoch=epoch, is_enabled=lambda: False)
    assert store.peek(key) is None
    assert store.size() == 0


def test_commit_after_long_move_refreshes_ttl() -> None:
    clock = FakeClock()
    store = AgyConversationStore(ttl_s=1800.0, clock=clock)
    key = ('long', 'move')
    old_record = _record('old')
    epoch = _insert(store, key, old_record)
    assert store.claim(key, old_record) == epoch
    clock.now = 2000.0
    fresh_record = _record('fresh')
    assert store.commit(
        key, fresh_record, expected_epoch=epoch, is_enabled=lambda: True
    )
    assert store.peek(key) == fresh_record
    assert store.size() == 1


def test_records_are_frozen_and_slotted() -> None:
    checkpoint = PromptCheckpoint(length=3, digest='digest', echo=('echo',))
    record = ConversationRecord(cid='cid', checkpoint=checkpoint, input_tokens=7)
    with pytest.raises(FrozenInstanceError):
        setattr(checkpoint, 'length', 4)
    with pytest.raises(FrozenInstanceError):
        setattr(record, 'cid', 'other')
    assert not hasattr(checkpoint, '__dict__')
    assert not hasattr(record, '__dict__')
