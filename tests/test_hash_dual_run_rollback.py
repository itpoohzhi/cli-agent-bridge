"""Cycle 2 drift telemetry, shadow-only matching, alignment, and rollback E2E tests."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from core import (
    chat_key,
    hash_dual_run,
    resident_history,
    resident_identity,
)
from core.backend_routing_models import Transcript, TranscriptItem
from core.canonical_hash import CANON_VERSION
from core.resident_turn_envelope import ResidentTurnEnvelope
from core.runtime_env import _SNAPSHOTS  # pyright: ignore[reportPrivateUsage]
from core.stdio_resident.types import SlotBinding

_SECRET = b"0123456789abcdef0123456789abcdef"
_F_DUAL = hash_dual_run.FLAG_CANON_HASH_DUAL_RUN
_F_ENF = hash_dual_run.FLAG_CANON_HASH_ENFORCE


@pytest.fixture(autouse=True)
def _iso_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _SNAPSHOTS.clear()
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    for flag in (_F_DUAL, _F_ENF, resident_identity.CODEX_PCK_V1_FLAG):
        monkeypatch.delenv(flag, raising=False)


def _set_flags(monkeypatch: pytest.MonkeyPatch, dual: bool, enforce: bool) -> None:
    monkeypatch.setenv(_F_DUAL, "1" if dual else "0")
    monkeypatch.setenv(_F_ENF, "1" if enforce else "0")


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def test_f004_f014_drift_signal_and_callback_isolation() -> None:
    plain = {"k": "ok", "n": 1}
    plain_leg = _sha(
        json.dumps(
            plain, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    )
    res_ok = hash_dual_run.compute_dual_digest(
        "d", plain, lambda: plain_leg, dual_run=True, enforce=False
    )
    assert not res_ok.mismatch and res_ok.canon_digest != res_ok.legacy_digest
    drift = {"k": "cafe\u0301", "n": 1.0}
    drift_leg = _sha(
        json.dumps(
            drift, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    )
    before = hash_dual_run.mismatch_hook_error_count()

    def _boom(_res: hash_dual_run.DualDigestResult) -> None:
        raise RuntimeError("telemetry down")

    res_drift = hash_dual_run.compute_dual_digest(
        "d", drift, lambda: drift_leg, dual_run=True, enforce=False, on_mismatch=_boom
    )
    assert (
        res_drift.mismatch and hash_dual_run.mismatch_hook_error_count() == before + 1
    )


def test_f005_f006_f007_f009_chat_key_and_persist_enforce_rollback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_flags(monkeypatch, False, False)
    ck_off = chat_key.resolve_chat_key({"prompt_cache_key": "k-1"}, namespace="ns")
    _set_flags(monkeypatch, True, False)
    ck_dual = chat_key.resolve_chat_key({"prompt_cache_key": "k-1"}, namespace="ns")
    assert ck_off == ck_dual and hash(ck_off) == hash(ck_dual)
    assert ck_dual == chat_key.ChatKey(
        True,
        chat_key.ROUTE_KEYED,
        "k-1",
        ck_off.digest,
        False,
        chat_key.SRC_PROMPT_CACHE_KEY,
    )
    _set_flags(monkeypatch, False, True)
    ck_enf = chat_key.resolve_chat_key({"prompt_cache_key": "k-1"}, namespace="ns")
    assert (
        ck_enf.digest == ck_enf.canon_digest and ck_enf.legacy_digest == ck_off.digest
    )
    store = tmp_path / "chat_key.json"
    _ = store.write_text(
        json.dumps({"legacy": ck_enf.legacy_digest, "canon": ck_enf.canon_digest}),
        encoding="utf-8",
    )
    _set_flags(monkeypatch, False, False)
    ck_rb = chat_key.resolve_chat_key({"prompt_cache_key": "k-1"}, namespace="ns")
    saved: dict[str, str] = json.loads(store.read_text(encoding="utf-8"))
    assert hash_dual_run.matches_dual_digest(
        saved["legacy"],
        saved["canon"],
        ck_rb.legacy_digest,
        ck_rb.canon_digest,
        enforce=False,
    )
    assert hash_dual_run.matches_dual_digest(
        "L1", "C_OLD", "L1", "C_NEW", enforce=False
    )
    assert not hash_dual_run.matches_dual_digest(
        "L1", "C_SAME", "L2", "C_SAME", enforce=False
    )
    assert not hash_dual_run.matches_dual_digest(
        "привет", "мир", "L1", "C1", enforce=False
    )
    assert not hash_dual_run.safe_compare_digest("привет\ud800", "abc")


def test_f005_f008_f009_f025_resident_identity_enforce_rollback_and_non_ascii(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    inp = resident_identity.IdentityInputs(
        request={"chat_id": "chat-99"},
        headers={},
        extra={},
        secret=_SECRET,
        trusted_principal_hash="owner",
    )
    _set_flags(monkeypatch, False, False)
    id_off = resident_identity.resolve_resident_identity(inp)
    _set_flags(monkeypatch, False, True)
    id_enf = resident_identity.resolve_resident_identity(inp)
    assert id_enf.legacy_scoped_session_id == id_off.scoped_session_id
    assert resident_identity.matches_scoped_session_id(
        id_off.scoped_session_id, id_enf, enforce=True
    )
    assert resident_identity.matches_scoped_session_id(
        id_off.scoped_session_id_full, id_enf, enforce=True
    )
    assert not resident_identity.matches_scoped_session_id(
        id_enf.scoped_session_id[:32], id_enf, enforce=True
    )
    assert not resident_identity.matches_scoped_session_id(
        "привет-не-ascii", id_enf, enforce=True
    )
    store = tmp_path / "identity.json"
    _ = store.write_text(
        json.dumps(
            {
                "leg": id_enf.legacy_scoped_session_id,
                "can": id_enf.scoped_session_id,
            }
        ),
        encoding="utf-8",
    )
    _set_flags(monkeypatch, False, False)
    id_rb = resident_identity.resolve_resident_identity(inp)
    saved: dict[str, str] = json.loads(store.read_text(encoding="utf-8"))
    assert resident_identity.matches_scoped_session_id(
        saved["leg"], id_rb, enforce=False
    )
    assert hash_dual_run.matches_dual_digest(
        saved["leg"], saved["can"], id_rb.legacy_scoped_session_id, "", enforce=False
    )


def _env_for(items: tuple[TranscriptItem, ...]) -> ResidentTurnEnvelope:
    ident = resident_identity.ResidentIdentity("p", "c", False, "", "t", "", "", "sid")
    return ResidentTurnEnvelope(
        identity=ident,
        backend_id="codex",
        model="m",
        effort="low",
        cwd_norm="/w",
        secret=_SECRET,
        rpc=Transcript(items=items, runnable=True),
        full_prompt="F",
    )


def test_f010_f011_f026_f028_resident_history_alignment_and_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bind = SlotBinding("s1", 1)
    u0 = TranscriptItem("user", "u0", _sha(b"u0"))
    u1 = TranscriptItem("user", "u1", _sha(b"u1"))
    _set_flags(monkeypatch, True, False)
    p0 = resident_history.plan_history_transition(None, _env_for((u0,)))
    assert p0.next_state is not None
    committed = replace(
        p0.next_state, slot_id="s1", generation=1, canon_v1_digests=("CORRUPTED",)
    )
    assert (
        resident_history.plan_history_transition(
            committed, _env_for((u0, u1)), bind
        ).action
        == "delta"
    )
    _set_flags(monkeypatch, False, True)
    misaligned = replace(
        committed, item_digests=(u0.digest, "extra"), canon_v1_digests=("only-one",)
    )
    next_plan = resident_history.plan_history_transition(None, _env_for((u0, u1)))
    assert next_plan.next_state is not None
    assert (
        resident_history._select_warm_digests(misaligned, next_plan.next_state)  # pyright: ignore[reportPrivateUsage]
        == ((), ())
    )
    assert (
        resident_history.plan_history_transition(
            misaligned, _env_for((u0, u1)), bind
        ).action
        == "rebase"
    )
    empty_v1 = replace(committed, canon_version=CANON_VERSION, canon_v1_digests=())
    assert (
        resident_history.plan_history_transition(
            empty_v1, _env_for((u0, u1)), bind
        ).action
        == "rebase"
    )
    legacy_only = replace(committed, canon_version="", canon_v1_digests=())
    assert (
        resident_history.plan_history_transition(
            legacy_only, _env_for((u0, u1)), bind
        ).action
        == "delta"
    )


def test_f010_resident_history_tracker_commit_rebind_alignment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bind = SlotBinding("s1", 1)
    u0 = TranscriptItem("user", "u0", _sha(b"u0"))
    a0 = TranscriptItem("assistant", "a0", _sha(b"a0"))
    a1 = TranscriptItem("assistant", "a1", _sha(b"a1"))
    _set_flags(monkeypatch, False, True)
    tracker = resident_history.ResidentHistoryTracker()
    p_enf = resident_history.plan_history_transition(None, _env_for((u0,)))
    _ = tracker.commit("k", p_enf, bind, a0)
    st = tracker.get("k")
    assert st is not None and len(st.canon_v1_digests) == len(st.item_digests) == 2
    assert tracker.rebind_assistant_item("k", bind, a1)
    st2 = tracker.get("k")
    assert st2 is not None and len(st2.canon_v1_digests) == len(st2.item_digests) == 2


def test_c3_f001_identity_shadow_authoritative_and_enforce_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inp = resident_identity.IdentityInputs(
        request={"chat_id": "chat-c3"},
        headers={},
        extra={},
        secret=_SECRET,
        trusted_principal_hash="owner-c3",
    )
    match = resident_identity.matches_scoped_session_id
    _set_flags(monkeypatch, False, False)
    id_off = resident_identity.resolve_resident_identity(inp)
    _set_flags(monkeypatch, True, False)
    id_dual = resident_identity.resolve_resident_identity(inp)
    assert id_dual.scoped_session_id == id_off.scoped_session_id
    assert id_dual.scoped_session_id_full == id_off.scoped_session_id_full
    assert id_dual.scoped_session_id == id_dual.scoped_session_id_full[:32]
    assert len(id_dual.canon_scoped_session_id) == 64
    assert match(id_off.scoped_session_id, id_dual, enforce=False)
    assert match(id_off.scoped_session_id_full, id_dual, enforce=False)
    assert not match(id_dual.canon_scoped_session_id, id_dual, enforce=False)
    assert not match(id_dual.canon_scoped_session_id[:32], id_dual, enforce=False)
    _set_flags(monkeypatch, False, True)
    id_enf = resident_identity.resolve_resident_identity(inp)
    assert (
        id_enf.scoped_session_id
        == id_enf.scoped_session_id_full
        == id_enf.canon_scoped_session_id
        == id_dual.canon_scoped_session_id
    )
    assert id_enf.legacy_scoped_session_id == id_off.scoped_session_id
    assert id_enf.legacy_scoped_session_id_full == id_off.scoped_session_id_full
    assert match(id_enf.scoped_session_id, id_enf, enforce=True)
    assert match(id_off.scoped_session_id, id_enf, enforce=True)
    assert match(id_off.scoped_session_id_full, id_enf, enforce=True)
    assert not match(id_enf.scoped_session_id[:32], id_enf, enforce=True)
    assert not match(id_enf.scoped_session_id, id_enf, enforce=False)
    _set_flags(monkeypatch, False, False)
    id_rb = resident_identity.resolve_resident_identity(inp)
    assert id_rb.scoped_session_id == id_off.scoped_session_id
    assert id_rb.scoped_session_id_full == id_off.scoped_session_id_full
    assert match(id_enf.legacy_scoped_session_id, id_rb, enforce=False)
    assert match(id_enf.legacy_scoped_session_id_full, id_rb, enforce=False)
