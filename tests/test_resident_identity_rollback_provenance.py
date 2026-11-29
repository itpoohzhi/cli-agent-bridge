"""Cycle 4 F-102 rollback-provenance & F-001 shadow-safety tests for resident_identity."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core import hash_dual_run, resident_identity
from core.canonical_hash import CANON_VERSION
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


def _make_inputs(
    chat_id: str = "chat-f102", principal: str = "owner-f102"
) -> resident_identity.IdentityInputs:
    return resident_identity.IdentityInputs(
        request={"chat_id": chat_id},
        headers={},
        extra={},
        secret=_SECRET,
        trusted_principal_hash=principal,
    )


def test_f102_rollback_enforce_to_dual_run_with_stored_canon_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inp = _make_inputs()
    match = resident_identity.matches_scoped_session_id
    _set_flags(monkeypatch, False, True)
    id_enf = resident_identity.resolve_resident_identity(inp)
    id_other = resident_identity.resolve_resident_identity(
        _make_inputs(chat_id="chat-other")
    )
    assert len(id_enf.scoped_session_id) == 64
    assert id_enf.canon_version == CANON_VERSION

    _set_flags(monkeypatch, True, False)
    id_dual = resident_identity.resolve_resident_identity(inp)
    assert id_dual.canon_scoped_session_id == id_enf.scoped_session_id
    assert match(
        id_enf.scoped_session_id,
        id_dual,
        enforce=False,
        stored_canon_version=CANON_VERSION,
    )
    assert match(
        id_enf.scoped_session_id,
        id_dual,
        stored_canon_version=CANON_VERSION,
    )
    assert not match(
        id_enf.scoped_session_id[:32],
        id_dual,
        enforce=False,
        stored_canon_version=CANON_VERSION,
    )
    assert not match(
        id_other.scoped_session_id,
        id_dual,
        enforce=False,
        stored_canon_version=CANON_VERSION,
    )
    assert not match(
        "привет-не-ascii\ud800",
        id_dual,
        enforce=False,
        stored_canon_version=CANON_VERSION,
    )


def test_f102_full_rollback_enforce_to_off_with_stored_legacy_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inp = _make_inputs()
    match = resident_identity.matches_scoped_session_id
    _set_flags(monkeypatch, False, True)
    id_enf = resident_identity.resolve_resident_identity(inp)
    id_other = resident_identity.resolve_resident_identity(
        _make_inputs(principal="other-owner")
    )

    _set_flags(monkeypatch, False, False)
    id_rb = resident_identity.resolve_resident_identity(inp)
    assert id_rb.canon_scoped_session_id == ""
    assert match(
        id_enf.scoped_session_id,
        id_rb,
        enforce=False,
        stored_legacy_id=id_enf.legacy_scoped_session_id_full,
    )
    assert match(
        id_enf.scoped_session_id,
        id_rb,
        stored_legacy_id=id_enf.legacy_scoped_session_id,
    )
    assert match(
        id_enf.scoped_session_id,
        id_rb,
        enforce=False,
        stored_canon_version=CANON_VERSION,
        stored_legacy_id=id_enf.legacy_scoped_session_id_full,
    )
    assert not match(
        id_enf.scoped_session_id,
        id_rb,
        enforce=False,
        stored_legacy_id=id_other.legacy_scoped_session_id_full,
    )
    assert not match(
        id_enf.scoped_session_id,
        id_rb,
        enforce=False,
        stored_legacy_id=id_enf.canon_scoped_session_id,
    )
    assert not match(
        id_enf.scoped_session_id,
        id_rb,
        enforce=False,
        stored_legacy_id="привет\ud800",
    )


def test_f001_shadow_safety_and_fail_closed_provenance_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inp = _make_inputs()
    match = resident_identity.matches_scoped_session_id
    _set_flags(monkeypatch, False, True)
    id_enf = resident_identity.resolve_resident_identity(inp)

    _set_flags(monkeypatch, True, False)
    id_dual = resident_identity.resolve_resident_identity(inp)
    assert not match(id_dual.canon_scoped_session_id, id_dual, enforce=False)
    assert not match(
        id_dual.canon_scoped_session_id,
        id_dual,
        enforce=False,
        stored_canon_version="canon-bridge/v0",
    )
    assert not match(
        "",
        id_dual,
        enforce=False,
        stored_legacy_id=id_enf.legacy_scoped_session_id_full,
    )
    assert not match(
        "   ",
        id_dual,
        enforce=False,
        stored_legacy_id=id_enf.legacy_scoped_session_id,
    )
    assert not match(
        "",
        id_dual,
        enforce=False,
        stored_canon_version=CANON_VERSION,
    )
    assert not match(
        "   ",
        id_dual,
        enforce=False,
        stored_canon_version=CANON_VERSION,
    )
    assert not match(
        "wrong-stored-id",
        id_enf,
        enforce=True,
        stored_legacy_id=id_enf.legacy_scoped_session_id_full,
    )


def test_f102_single_column_legacy_store_rollback_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inp = _make_inputs()
    match = resident_identity.matches_scoped_session_id
    _set_flags(monkeypatch, False, False)
    id_off = resident_identity.resolve_resident_identity(inp)
    _set_flags(monkeypatch, False, True)
    id_enf = resident_identity.resolve_resident_identity(inp)

    _set_flags(monkeypatch, False, False)
    id_rb = resident_identity.resolve_resident_identity(inp)
    assert not match(id_enf.scoped_session_id, id_rb, enforce=False)
    assert not match(
        id_enf.scoped_session_id,
        id_rb,
        enforce=False,
        stored_canon_version=CANON_VERSION,
    )
    assert match(id_off.scoped_session_id, id_rb, enforce=False)
    assert match(id_off.scoped_session_id_full, id_rb, enforce=False)


def test_f102_e2e_persisted_store_multi_stage_rollback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    inp = _make_inputs(chat_id="chat-e2e")
    match = resident_identity.matches_scoped_session_id
    _set_flags(monkeypatch, False, False)
    id_off = resident_identity.resolve_resident_identity(inp)
    _set_flags(monkeypatch, False, True)
    id_enf = resident_identity.resolve_resident_identity(inp)

    store = tmp_path / "session_store.json"
    _ = store.write_text(
        json.dumps(
            {
                "legacy_born": {"sid": id_off.scoped_session_id},
                "enforce_born": {
                    "sid": id_enf.scoped_session_id,
                    "canon_version": id_enf.canon_version,
                    "legacy_id": id_enf.legacy_scoped_session_id_full,
                },
            }
        ),
        encoding="utf-8",
    )
    saved: dict[str, dict[str, str]] = json.loads(store.read_text(encoding="utf-8"))

    _set_flags(monkeypatch, True, False)
    id_dual = resident_identity.resolve_resident_identity(inp)
    assert match(saved["legacy_born"]["sid"], id_dual)
    assert match(
        saved["enforce_born"]["sid"],
        id_dual,
        stored_canon_version=saved["enforce_born"]["canon_version"],
    )

    _set_flags(monkeypatch, False, False)
    id_rb = resident_identity.resolve_resident_identity(inp)
    assert match(saved["legacy_born"]["sid"], id_rb)
    assert match(
        saved["enforce_born"]["sid"],
        id_rb,
        stored_canon_version=saved["enforce_born"]["canon_version"],
        stored_legacy_id=saved["enforce_born"]["legacy_id"],
    )
