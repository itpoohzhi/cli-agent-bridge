"""Persisted state migration (`A9`) and dual-run transitions for `canon-bridge/v1`."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from core import chat_key, hash_dual_run, resident_history, resident_identity
from core import resumed_tools_policy as rtp
from core import session_continuity as sc
from core.backend_routing_models import Transcript, TranscriptItem
from core.canonical_hash import CANON_VERSION, domain_hash
from core.resident_turn_envelope import ResidentTurnEnvelope
from core.runtime_env import _SNAPSHOTS  # pyright: ignore[reportPrivateUsage]
from core.stdio_resident.types import SlotBinding

_SECRET = b"0123456789abcdef0123456789abcdef"
_TOOLS = [{"type": "function", "function": {"name": "read", "parameters": {}}}]
_MSGS = [{"role": "user", "content": "hello"}]
_F_DUAL = hash_dual_run.FLAG_CANON_HASH_DUAL_RUN
_F_ENF = hash_dual_run.FLAG_CANON_HASH_ENFORCE


@pytest.fixture(autouse=True)
def _isolated_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _SNAPSHOTS.clear()
    cfg = tmp_path / "absent_dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    for flag in (_F_DUAL, _F_ENF, resident_identity.CODEX_PCK_V1_FLAG):
        monkeypatch.delenv(flag, raising=False)


def _set_mode(monkeypatch: pytest.MonkeyPatch, dual: bool, enforce: bool) -> None:
    monkeypatch.setenv(_F_DUAL, "1" if dual else "0")
    monkeypatch.setenv(_F_ENF, "1" if enforce else "0")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_dynamic_flags_defaults_precedence_and_corrupt_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert not hash_dual_run.is_canon_hash_dual_run_enabled()
    assert not hash_dual_run.is_canon_hash_enforce_enabled()
    cfg = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.setenv(_F_DUAL, "1")
    assert hash_dual_run.is_canon_hash_dual_run_enabled()
    _ = cfg.write_text(json.dumps({_F_DUAL: False, _F_ENF: True}), encoding="utf-8")
    _SNAPSHOTS.clear()
    assert not hash_dual_run.is_canon_hash_dual_run_enabled()
    assert hash_dual_run.is_canon_hash_enforce_enabled()
    _ = cfg.write_text("{corrupt", encoding="utf-8")
    _SNAPSHOTS.clear()
    assert not hash_dual_run.is_canon_hash_dual_run_enabled()
    assert not hash_dual_run.is_canon_hash_enforce_enabled()


def test_dual_digest_lifecycle_and_mismatch_callback() -> None:
    seen: list[hash_dual_run.DualDigestResult] = []
    payload = {"messages": _MSGS}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    exact_leg, drift_leg = _sha(raw), _sha("legacy-v0-bytes")
    compute, matches = (
        hash_dual_run.compute_dual_digest,
        hash_dual_run.matches_dual_digest,
    )
    r0 = compute("chat.head", payload, lambda: exact_leg, dual_run=False, enforce=False)
    assert r0.active_digest == exact_leg and not r0.canon_digest and not r0.mismatch
    r_same = compute(
        "chat.head",
        payload,
        lambda: exact_leg,
        dual_run=True,
        enforce=False,
        on_mismatch=seen.append,
    )
    assert not r_same.mismatch and seen == []
    r1 = compute(
        "chat.head",
        payload,
        lambda: drift_leg,
        dual_run=True,
        enforce=False,
        on_mismatch=seen.append,
    )
    assert r1.active_digest == drift_leg and r1.canon_version == CANON_VERSION
    assert r1.mismatch and seen == [r1]
    assert matches(drift_leg, "", drift_leg, r1.canon_digest, enforce=False)
    r2 = compute("chat.head", payload, lambda: drift_leg, dual_run=False, enforce=True)
    assert r2.active_digest == r1.canon_digest and r2.legacy_digest == drift_leg
    assert matches(drift_leg, "", drift_leg, r2.canon_digest, enforce=True)
    assert not matches(drift_leg, r1.canon_digest, drift_leg, "0" * 64, enforce=True)
    assert matches(drift_leg, r1.canon_digest, drift_leg, r2.canon_digest, enforce=True)
    assert matches(drift_leg, r2.canon_digest, drift_leg, "", enforce=False)


def _persisted_cases() -> list[tuple[str, str, Any, str]]:
    return [
        ("chat.head.json", "chat_head", {"items": _MSGS}, _sha("legacy-chat-head")),
        (
            "sessions.json",
            "tools_fingerprint",
            {"tools": _TOOLS, "tool_choice": "auto"},
            rtp.compute_tools_fingerprint(_TOOLS, "auto"),
        ),
        ("canon_seen.json", "canon_seen", {"doc": "AGENTS.md"}, _sha("legacy-seen")),
        (
            "conversations.v1/c1.json",
            "conversation",
            {"cid": "c1", "messages": _MSGS},
            sc.canonical_digest(_MSGS, "scope-1"),
        ),
        ("snapshot.json", "turn_snapshot", {"turn_id": "t1"}, _sha("legacy-snap")),
    ]


@pytest.mark.parametrize(("rel", "domain", "payload", "legacy"), _persisted_cases())
def test_persisted_state_migration_zero_invalidation_a9(
    tmp_path: Path, rel: str, domain: str, payload: Any, legacy: str
) -> None:
    path = tmp_path / "state" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(
        json.dumps({"leg": legacy, "can": "", "ver": ""}), encoding="utf-8"
    )
    stored: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))
    comp, match = hash_dual_run.compute_dual_digest, hash_dual_run.matches_dual_digest
    dual = comp(domain, payload, lambda: legacy, dual_run=True)
    assert match(stored["leg"], stored["can"], legacy, dual.canon_digest, enforce=False)
    stored.update(can=dual.canon_digest, ver=dual.canon_version)
    _ = path.write_text(json.dumps(stored), encoding="utf-8")
    up: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))
    enf = comp(domain, payload, lambda: legacy, dual_run=False, enforce=True)
    assert match(
        up["leg"], up["can"], enf.legacy_digest, enf.canon_digest, enforce=True
    )
    assert match(up["leg"], up["can"], legacy, "", enforce=False)


def _resident_env(items: tuple[TranscriptItem, ...]) -> ResidentTurnEnvelope:
    inp = resident_identity.IdentityInputs(
        request={"chat_id": "c1"},
        headers={},
        extra={},
        secret=_SECRET,
        trusted_principal_hash="p1",
    )
    return ResidentTurnEnvelope(
        identity=resident_identity.resolve_resident_identity(inp),
        backend_id="codex",
        model="m",
        effort="low",
        cwd_norm="/w",
        secret=_SECRET,
        rpc=Transcript(items=items, runnable=True),
        full_prompt="F",
    )


def test_resident_history_dual_digest_transitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracker, bind = resident_history.ResidentHistoryTracker(), SlotBinding("s1", 1)
    u = [TranscriptItem("user", f"U{i}", _sha(f"user:U{i}")) for i in range(4)]
    _set_mode(monkeypatch, False, False)
    a0 = resident_history.build_assistant_transcript_item("ok0")
    assert a0 is not None
    p0 = resident_history.plan_history_transition(None, _resident_env((u[0],)))
    _ = tracker.commit("k", p0, bind, a0)
    history: list[TranscriptItem] = [u[0], a0]
    for idx, (dual, enf) in enumerate(((True, False), (True, True), (False, False)), 1):
        _set_mode(monkeypatch, dual, enf)
        history.append(u[idx])
        plan = resident_history.plan_history_transition(
            tracker.get("k"), _resident_env(tuple(history)), bind
        )
        assert plan.action == "delta"
        if dual or enf:
            assert plan.next_state and plan.next_state.canon_version == CANON_VERSION
        asst = resident_history.build_assistant_transcript_item(f"ok{idx}")
        assert asst is not None
        _ = tracker.commit("k", plan, bind, asst)
        history.append(asst)


def test_resident_identity_64_hex_and_32_hex_compat_dual_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inp = resident_identity.IdentityInputs(
        request={"chat_id": "chat-42"},
        headers={},
        extra={},
        secret=_SECRET,
        trusted_principal_hash="owner-1",
    )
    resolve = resident_identity.resolve_resident_identity
    match = resident_identity.matches_scoped_session_id
    _set_mode(monkeypatch, False, False)
    leg = resolve(inp)
    assert len(leg.scoped_session_id) == 32 and len(leg.scoped_session_id_full) == 64
    assert leg.scoped_session_id_full.startswith(leg.scoped_session_id)
    _set_mode(monkeypatch, True, False)
    dual = resolve(inp)
    assert dual.scoped_session_id == leg.scoped_session_id
    assert dual.scoped_session_id_full == leg.scoped_session_id_full
    assert len(dual.canon_scoped_session_id) == 64
    assert dual.canon_version == CANON_VERSION
    assert match(leg.scoped_session_id, dual, enforce=False)
    assert match(leg.scoped_session_id_full, dual, enforce=False)
    assert not match(dual.canon_scoped_session_id, dual, enforce=False)
    _set_mode(monkeypatch, False, True)
    enf = resolve(inp)
    assert len(enf.scoped_session_id) == 64
    assert enf.scoped_session_id == dual.canon_scoped_session_id
    assert enf.legacy_scoped_session_id == leg.scoped_session_id
    assert match(enf.scoped_session_id, enf, enforce=True)
    assert match(leg.scoped_session_id, enf, enforce=True)
    assert not match(enf.scoped_session_id[:32], enf, enforce=True)


_Profile = tuple[dict[str, str], dict[str, str], tuple[str, ...], str, bool, int | None]
_PROFILES: list[_Profile] = [
    ({"prompt_cache_key": "ck-1"}, {}, chat_key.SOURCES_DEFAULT, "", False, None),
    (
        {},
        {"x-dsh-chat-id": "codex-1"},
        chat_key.SOURCES_SESSION_ID,
        "resident",
        False,
        None,
    ),
    ({"chat_id": "agy-1"}, {}, chat_key.SOURCES_SESSION_ID, "", False, None),
    (
        {"prompt_cache_key": "  spaced  "},
        {},
        chat_key.SOURCES_CACHE_KEY_ONLY,
        "muse",
        True,
        chat_key.NO_MAX_LEN,
    ),
]


@pytest.mark.parametrize("profile", _PROFILES)
def test_cache_key_invariance_across_profiles(
    monkeypatch: pytest.MonkeyPatch, profile: _Profile
) -> None:
    req, hdrs, src, ns, lenient, ml = profile
    _set_mode(monkeypatch, False, False)
    base = chat_key.resolve_chat_key(
        req, hdrs, namespace=ns, sources=src, lenient=lenient, max_len=ml
    )
    _set_mode(monkeypatch, True, False)
    dual = chat_key.resolve_chat_key(
        req, hdrs, namespace=ns, sources=src, lenient=lenient, max_len=ml
    )
    assert dual.digest == base.digest == chat_key.digest_of(dual.value, ns)
    assert dual.canon_digest == chat_key.canonical_digest_of(dual.value, ns)
    assert dual.canon_version == CANON_VERSION
    _set_mode(monkeypatch, True, True)
    enf = chat_key.resolve_chat_key(
        req, hdrs, namespace=ns, sources=src, lenient=lenient, max_len=ml
    )
    assert enf.digest == chat_key.canonical_digest_of(enf.value, ns)


def test_agy_continuity_and_tools_canon_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_mode(monkeypatch, True, False)
    assert sc.session_key_for("gemini-4-neon", "/tmp/x", "low", "agy-1") == (
        _sha("agy-1"),
        "gemini-4-neon",
        "/tmp/x",
        "low",
    )
    dual = sc.canonical_digest_dual(_MSGS, "agy")
    assert (
        dual.active_digest == dual.legacy_digest and dual.canon_version == CANON_VERSION
    )
    expected = domain_hash(
        "tools_fingerprint",
        {
            "attachment_tool": None,
            "has_attachments": False,
            "tool_choice": "auto",
            "tools": _TOOLS,
        },
    )
    assert rtp.compute_tools_fingerprint_canon(_TOOLS, "auto") == expected
