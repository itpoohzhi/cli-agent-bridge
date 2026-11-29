"""Golden legacy-OFF byte-for-byte parity tests across all 8 modified PR-1 sites."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
from pathlib import Path

import pytest

from core import (
    chat_key,
    compile_routes_pipeline,
    continuity_anchor_policy,
    hash_dual_run,
    resident_history,
    resident_identity,
    resumed_tools_policy,
    routing_contract,
    session_continuity,
)
from core.backend_routing_models import TranscriptItem
from core.canonical_hash import CANON_VERSION, domain_hash, domain_hmac
from core.runtime_env import _SNAPSHOTS  # pyright: ignore[reportPrivateUsage]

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


class _CustomObj:
    def __str__(self) -> str:
        return "custom-legacy-repr"


def test_f001_session_continuity_legacy_off_byte_parity_and_dual_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    msgs: list[object] = [
        {"role": "user", "content": "cafe\u0301"},
        {"role": "assistant", "content": [{"type": "text", "text": "x\ud800y"}]},
        {"role": "tool", "name": _CustomObj(), "content": 1.0, "tool_call_id": -0.0},
    ]
    canon = [
        {"role": "user", "content": "cafe\u0301"},
        {"role": "assistant", "content": [{"type": "text", "text": "x\ud800y"}]},
        {"role": "tool", "content": 1.0, "tool_call_id": -0.0, "name": _CustomObj()},
    ]
    raw = json.dumps(
        {"scope": "s\u0301", "messages": canon},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    golden = _sha(raw.encode("utf-8", "surrogatepass"))
    assert session_continuity.canonical_digest(msgs, "s\u0301") == golden
    _set_flags(monkeypatch, True, False)
    dual = session_continuity.canonical_digest_dual(msgs, "s\u0301")
    assert dual.active_digest == golden and dual.legacy_digest == golden
    assert dual.canon_digest == "" and dual.mismatch
    _set_flags(monkeypatch, False, True)
    with pytest.raises((ValueError, TypeError)):
        session_continuity.canonical_digest(msgs, "s\u0301")


def test_f002_continuity_anchor_policy_legacy_off_and_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cid = continuity_anchor_policy.mint_bridge_call_id()
    payload = {"scope": "cafe\u0301", "prefix": "p" * 64, "call_ids": [cid]}
    golden = _sha(
        json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    )
    assert (
        continuity_anchor_policy.build_post_turn_anchor_key(
            "cafe\u0301", "p" * 64, [cid]
        )
        == golden
    )
    _set_flags(monkeypatch, True, False)
    dual = continuity_anchor_policy.build_post_turn_anchor_key_dual(
        "cafe\u0301", "p" * 64, [cid]
    )
    assert dual is not None and dual.active_digest == golden and dual.mismatch
    _set_flags(monkeypatch, False, True)
    enf = continuity_anchor_policy.build_post_turn_anchor_key_dual(
        "cafe\u0301", "p" * 64, [cid]
    )
    assert enf is not None
    assert enf.active_digest == domain_hash("continuity_anchor", payload)
    assert enf.legacy_digest == golden
    _set_flags(monkeypatch, False, False)
    assert (
        continuity_anchor_policy.build_post_turn_anchor_key(
            "cafe\u0301", "p" * 64, [cid]
        )
        == golden
    )


def test_f003_routes_pipeline_and_routing_contract_legacy_off_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    int_keys: dict[object, object] = {2: "b", 1: "cafe\u0301"}
    floats: dict[object, object] = {"a": "cafe\u0301", "f": 1.0, "z": -0.0}
    exp_int = json.dumps(
        int_keys, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    exp_flt = json.dumps(
        floats, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    assert compile_routes_pipeline.canonical_json(int_keys) == exp_int
    assert routing_contract.canonical_json(int_keys) == exp_int
    assert compile_routes_pipeline.canonical_json(floats) == exp_flt
    assert routing_contract.canonical_json(floats) == exp_flt
    assert compile_routes_pipeline.canonical_json({"nan": math.nan}) == b'{"nan":NaN}'
    with pytest.raises(ValueError):
        routing_contract.canonical_json({"nan": math.nan})
    _set_flags(monkeypatch, True, False)
    assert compile_routes_pipeline.canonical_json(int_keys) == exp_int
    assert routing_contract.canonical_json(floats) == exp_flt
    _set_flags(monkeypatch, False, True)
    with pytest.raises(ValueError, match="non-string dict key"):
        compile_routes_pipeline.canonical_json(int_keys)
    with pytest.raises(ValueError, match="non-string dict key"):
        routing_contract.canonical_json(int_keys)
    assert (
        routing_contract.canonical_json({"a": 1.0, "s": "cafe\u0301"})
        == b'{"a":1,"s":"caf\xc3\xa9"}'
    )


def test_f027_resumed_tools_policy_legacy_off_dual_enforce_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools: list[dict[str, object]] = [
        {
            "type": "function",
            "function": {
                "name": "t",
                "description": "cafe\u0301",
                "parameters": {"minimum": 0.0},
            },
        }
    ]
    payload = {
        "attachment_tool": None,
        "has_attachments": False,
        "tool_choice": "auto",
        "tools": tools,
    }
    golden = _sha(
        json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    )
    assert resumed_tools_policy.compute_tools_fingerprint(tools, "auto") == golden
    _set_flags(monkeypatch, True, False)
    dual = resumed_tools_policy.compute_tools_fingerprint_dual(tools, "auto")
    assert (
        dual.active_digest == golden
        and dual.mismatch
        and dual.canon_version == CANON_VERSION
    )
    _set_flags(monkeypatch, False, True)
    enf = resumed_tools_policy.compute_tools_fingerprint_dual(tools, "auto")
    assert (
        enf.active_digest == domain_hash("tools_fingerprint", payload)
        and enf.legacy_digest == golden
    )
    _set_flags(monkeypatch, False, False)
    assert resumed_tools_policy.compute_tools_fingerprint(tools, "auto") == golden


def test_legacy_off_parity_chat_key_identity_and_resident_history() -> None:
    ck = chat_key.resolve_chat_key({"prompt_cache_key": "cafe\u0301"}, namespace="ns")
    assert ck.digest == _sha("ns\x00cafe\u0301".encode("utf-8"))
    inp = resident_identity.IdentityInputs(
        request={"chat_id": "cafe\u0301"},
        headers={},
        extra={},
        secret=_SECRET,
        trusted_principal_hash="owner",
    )
    ident = resident_identity.resolve_resident_identity(inp)
    raw_id = json.dumps(
        ["", "owner", "", "cafe\u0301"], separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")
    expected_full = hmac.new(_SECRET, raw_id, hashlib.sha256).hexdigest()
    assert ident.scoped_session_id == expected_full[:32]
    assert ident.scoped_session_id_full == expected_full
    item = TranscriptItem(
        "assistant",
        '<tool_call>{"name":"f","arguments":{"b":1.0,"a":"cafe\\u0301"}}</tool_call>',
        "d0",
    )
    legacy_txt = '<tool_call>{"name": "f", "arguments": {"a": "cafe\u0301", "b": 1.0}}</tool_call>'
    assert (
        resident_history._canonical_item_digest(item)  # pyright: ignore[reportPrivateUsage]
        == _sha(f"[assistant]\n{legacy_txt}".encode("utf-8"))
    )


def test_c3_f001_identity_shadow_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    inp = resident_identity.IdentityInputs(
        request={"chat_id": "cafe\u0301"},
        headers={},
        extra={},
        secret=_SECRET,
        trusted_principal_hash="owner",
    )
    _set_flags(monkeypatch, False, False)
    id_off = resident_identity.resolve_resident_identity(inp)
    _set_flags(monkeypatch, True, False)
    id_dual = resident_identity.resolve_resident_identity(inp)
    assert id_off == id_dual
    assert hash(id_off) == hash(id_dual)
    assert id_dual.scoped_session_id == id_off.scoped_session_id
    assert id_dual.scoped_session_id_full == id_off.scoped_session_id_full
    assert id_dual.scoped_session_id == id_dual.scoped_session_id_full[:32]
    exp_canon = domain_hmac(
        _SECRET, "resident_identity", ["", "owner", "", "cafe\u0301"]
    )
    assert id_dual.canon_scoped_session_id == exp_canon
    assert id_dual.canon_version == CANON_VERSION
    assert id_off.canon_scoped_session_id == ""


def test_c3_f017_identity_lone_surrogate_and_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad_parts = ["", "owner", "", "bad\ud800id"]
    _set_flags(monkeypatch, False, False)
    off_t = resident_identity._hmac_scoped(_SECRET, bad_parts)  # pyright: ignore[reportPrivateUsage]
    _set_flags(monkeypatch, True, False)
    dual_t = resident_identity._hmac_scoped(_SECRET, bad_parts)  # pyright: ignore[reportPrivateUsage]
    assert dual_t == off_t
    assert dual_t[0] == dual_t[1][:32]
    assert dual_t[2] == ""
    assert dual_t[5] == ""
    seen: list[hash_dual_run.DualDigestResult] = []
    before_err = resident_identity.identity_mismatch_hook_error_count()

    def _boom(_res: hash_dual_run.DualDigestResult) -> None:
        raise RuntimeError("hook boom")

    d_surr = resident_identity.compute_scoped_hmac_dual(
        _SECRET, bad_parts, dual_run=True, enforce=False, on_mismatch=_boom
    )
    assert d_surr.mismatch
    assert d_surr.canon_digest == ""
    assert d_surr.canon_version == ""
    assert d_surr.active_digest == d_surr.legacy_digest == off_t[1]
    assert resident_identity.identity_mismatch_hook_error_count() == before_err + 1
    d_nfd = resident_identity.compute_scoped_hmac_dual(
        _SECRET,
        ["", "owner", "", "cafe\u0301"],
        dual_run=True,
        enforce=False,
        on_mismatch=seen.append,
    )
    assert d_nfd.mismatch
    assert seen == [d_nfd]
    d_ok = resident_identity.compute_scoped_hmac_dual(
        _SECRET, ["", "owner", "", "plain"], dual_run=True, enforce=False
    )
    assert not d_ok.mismatch
    assert len(d_ok.canon_digest) == 64
    for dual_flag in (False, True):
        _set_flags(monkeypatch, dual_flag, True)
        with pytest.raises(ValueError, match="lone surrogate"):
            resident_identity._hmac_scoped(_SECRET, bad_parts)  # pyright: ignore[reportPrivateUsage]
