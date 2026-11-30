"""Адверсариал W3-04: owner-изоляция, ротация соли, redaction и рестарт без salt-file (REQ-008, THREAT-001..003).

Все проверки идут поверх реальных ``TurnSessionManager`` + ``PassthroughTurnStore``; HTTP-статусы
GET-роута проецируются так же, как в ``server``: ``TurnForbiddenError`` -> 403, ``TurnNotFoundError`` -> 404.

Инварианты: значение соли и owner-токена НИКОГДА не попадает в ассерт-дампы и логи — утечки проверяются
хелпером ``_assert_no_leak`` с фиксированным сообщением (без подстановки значений); соли и токены —
синтетические (CSPRNG на каждый тест), окна store — явные тестовые фикстуры, не прод-константы.
"""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from core.passthrough_turn_store import PassthroughTurnStore
from core.turn_owner_policy import (
    OWNER_SALT_ENV,
    hash_owner_token,
    qualify_turn_id,
    redact_turn_snapshot,
    reset_process_owner_salt_state,
)
from core.turn_salt_loader import OWNER_SALT_FILE_ENV, load_owner_salt
from core.turn_session_manager import (
    InvalidTurnIdError,
    TurnForbiddenError,
    TurnNotFoundError,
    TurnSessionManager,
)

# Синтетические окна store: не имеют отношения к прод-настройкам.
_SYNTH_TTL_S = 30.0
_SYNTH_RETENTION_S = 60.0
# Ключи owner-метаданных, которые обязаны отсутствовать в любом публичном снапшоте.
_OWNER_KEYS = ("owner_token_hash", "owner_hash", "owner_salt_fingerprint")


@pytest.fixture(autouse=True)
def _clean_salt_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Изоляция process-salt и env между тестами (прямой и обратный порядок)."""
    monkeypatch.delenv(OWNER_SALT_ENV, raising=False)
    monkeypatch.delenv(OWNER_SALT_FILE_ENV, raising=False)
    reset_process_owner_salt_state()
    try:
        yield
    finally:
        reset_process_owner_salt_state()


def _token() -> str:
    return secrets.token_hex(8)


def _client_id() -> str:
    return "client-" + secrets.token_hex(4)


def _use_salt(monkeypatch: pytest.MonkeyPatch, salt: str) -> None:
    """Эмуляция (пере)старта процесса с заданной env-солью."""
    monkeypatch.setenv(OWNER_SALT_ENV, salt)
    reset_process_owner_salt_state()


def _store(manager: TurnSessionManager) -> PassthroughTurnStore:
    return PassthroughTurnStore(manager, ttl_s=_SYNTH_TTL_S, retention_s=_SYNTH_RETENTION_S)


def _code(manager: TurnSessionManager, turn_id: str, owner: str | None) -> int:
    """Проекция ошибок менеджера в HTTP-статусы (Forbidden->403, NotFound->404, Invalid->400)."""
    try:
        manager.get_turn_snapshot(turn_id, owner_token_hash=owner)
    except TurnForbiddenError:
        return 403
    except TurnNotFoundError:
        return 404
    except InvalidTurnIdError:
        return 400
    return 200


def _done_turn(manager: TurnSessionManager, token: str, client_id: str, answer: str = "ok") -> str:
    """Зарегистрировать и завершить ход; вернуть квалифицированный turn_id."""
    owner = hash_owner_token(token)
    store = _store(manager)
    turn_id = store.register(client_id, owner, "live-" + secrets.token_hex(4))
    store.finalize(client_id, outcome="completed", content=answer)
    return turn_id


def _assert_no_leak(haystack: str, material: tuple[str, ...]) -> None:
    """Секреты не должны встречаться в тексте; при провале сообщение НЕ содержит значений."""
    if any(s and s in haystack for s in material):
        raise AssertionError("secret material leaked into observable output")


def _salt_material(salt: str) -> tuple[str, ...]:
    return (salt, salt.encode("utf-8").hex())


# --------------------------------------------------------------------------- THREAT-001: чужой owner
def test_foreign_owner_same_client_turn_id_is_forbidden(tmp_path: Path) -> None:
    manager, client_id = TurnSessionManager(state_root=tmp_path), _client_id()
    owner_token, stranger_token = _token(), _token()
    turn_id = _done_turn(manager, owner_token, client_id, "answer-" + secrets.token_hex(4))
    assert _code(manager, turn_id, hash_owner_token(stranger_token)) == 403
    assert _code(manager, client_id, hash_owner_token(stranger_token)) in (403, 404)
    assert _code(manager, turn_id, hash_owner_token(owner_token)) == 200


def test_same_raw_client_id_for_two_owners_never_collides(tmp_path: Path) -> None:
    manager, client_id = TurnSessionManager(state_root=tmp_path), _client_id()
    first, second = _token(), _token()
    owner_turn = _done_turn(manager, first, client_id, "owner-answer")
    stranger_turn = _done_turn(manager, second, client_id, "stranger-answer")
    assert owner_turn != stranger_turn
    snap = manager.get_turn_snapshot(owner_turn, owner_token_hash=hash_owner_token(first))
    assert snap["content"] == "owner-answer"
    assert _code(manager, owner_turn, hash_owner_token(second)) == 403
    assert _code(manager, stranger_turn, hash_owner_token(first)) == 403


def test_forged_foreign_namespace_prefix_is_rejected(tmp_path: Path) -> None:
    manager, client_id = TurnSessionManager(state_root=tmp_path), _client_id()
    owner_token, stranger_token = _token(), _token()
    owner_turn = _done_turn(manager, owner_token, client_id)
    stranger = hash_owner_token(stranger_token)
    with pytest.raises(TurnForbiddenError):
        _store(manager).register(owner_turn, stranger, "live-forged")
    with pytest.raises(InvalidTurnIdError):
        _store(manager).register("srv:" + secrets.token_hex(4), stranger, "live-srv")
    assert _code(manager, owner_turn, hash_owner_token(owner_token)) == 200


@pytest.mark.parametrize("caller", ["", "   ", None])
def test_empty_or_missing_caller_owner_is_fail_closed(tmp_path: Path, caller: str | None) -> None:
    manager = TurnSessionManager(state_root=tmp_path)
    turn_id = _done_turn(manager, _token(), _client_id())
    assert _code(manager, turn_id, caller) == 403
    with pytest.raises(PermissionError):
        qualify_turn_id(_client_id(), caller)


@pytest.mark.parametrize("bad_id", ["../escape", "client:/../x", "a b", "x" * 80])
def test_malformed_turn_id_is_rejected_before_disk_access(tmp_path: Path, bad_id: str) -> None:
    manager = TurnSessionManager(state_root=tmp_path)
    assert _code(manager, bad_id, hash_owner_token(_token())) == 400


# --------------------------------------------------------------------------- THREAT-002: ротация соли
def test_salt_rotation_turns_persisted_snapshot_into_403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    old_salt, new_salt, token = secrets.token_hex(16), secrets.token_hex(16), _token()
    _use_salt(monkeypatch, old_salt)
    old_fp = load_owner_salt().salt_fingerprint
    turn_id = _done_turn(TurnSessionManager(state_root=tmp_path), token, _client_id(), "kept")
    _use_salt(monkeypatch, new_salt)  # ротация: тот же токен -> другой owner hash
    caplog.set_level(logging.WARNING)
    restarted = TurnSessionManager(state_root=tmp_path)
    assert _code(restarted, turn_id, hash_owner_token(token)) == 403
    mismatch = [r for r in caplog.records if "turn_owner_salt_mismatch" in r.getMessage()]
    assert len(mismatch) == 1 and old_fp in mismatch[0].getMessage()
    _assert_no_leak(caplog.text, (*_salt_material(old_salt), *_salt_material(new_salt), token))


def test_salt_rotation_back_restores_access(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old_salt, token = secrets.token_hex(16), _token()
    _use_salt(monkeypatch, old_salt)
    turn_id = _done_turn(TurnSessionManager(state_root=tmp_path), token, _client_id())
    _use_salt(monkeypatch, secrets.token_hex(16))
    assert _code(TurnSessionManager(state_root=tmp_path), turn_id, hash_owner_token(token)) == 403
    _use_salt(monkeypatch, old_salt)
    assert _code(TurnSessionManager(state_root=tmp_path), turn_id, hash_owner_token(token)) == 200


def test_owner_hash_is_salt_bound_and_never_equals_plain_token(monkeypatch: pytest.MonkeyPatch) -> None:
    token = _token()
    _use_salt(monkeypatch, secrets.token_hex(16))
    first = hash_owner_token(token)
    _use_salt(monkeypatch, secrets.token_hex(16))
    second = hash_owner_token(token)
    assert first and second and first != second and token not in (first, second)


# --------------------------------------------------------------------------- THREAT-003: 404 без snapshot
def test_absent_snapshot_is_404(tmp_path: Path) -> None:
    manager = TurnSessionManager(state_root=tmp_path)
    owner = hash_owner_token(_token())
    assert _code(manager, _client_id(), owner) == 404
    assert _code(manager, "srv:" + secrets.token_hex(8), owner) == 404


def test_deleted_or_corrupt_snapshot_file_is_404(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_salt(monkeypatch, secrets.token_hex(16))
    token = _token()
    turn_id = _done_turn(TurnSessionManager(state_root=tmp_path), token, _client_id())
    restarted = TurnSessionManager(state_root=tmp_path)
    path = restarted.turns_dir / f"{turn_id}.json"
    path.write_text("{not-json", encoding="utf-8")
    assert _code(restarted, turn_id, hash_owner_token(token)) == 404
    path.unlink()
    assert _code(restarted, turn_id, hash_owner_token(token)) == 404


def test_snapshot_non_dict_payload_is_not_served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_salt(monkeypatch, secrets.token_hex(16))
    token = _token()
    turn_id = _done_turn(TurnSessionManager(state_root=tmp_path), token, _client_id())
    restarted = TurnSessionManager(state_root=tmp_path)
    (restarted.turns_dir / f"{turn_id}.json").write_text("[]", encoding="utf-8")
    assert _code(restarted, turn_id, hash_owner_token(token)) == 403


# --------------------------------------------------------------------------- redaction
def _walk_keys(value: Any) -> Iterator[str]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key)
            yield from _walk_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_keys(item)


def test_redact_strips_owner_keys_at_any_depth() -> None:
    payload = {
        "status": "completed",
        **{key: secrets.token_hex(8) for key in _OWNER_KEYS},
        "nested": {"owner_token_hash": secrets.token_hex(8), "keep": 1},
        "items": [{"owner_hash": secrets.token_hex(8), "ok": True}, [{"owner_salt_fingerprint": "x"}]],
    }
    cleaned = redact_turn_snapshot(payload)
    assert not set(_OWNER_KEYS) & set(_walk_keys(cleaned))
    assert cleaned["status"] == "completed" and cleaned["nested"] == {"keep": 1}
    assert "owner_token_hash" in payload  # исходный payload не мутируется


def test_public_snapshot_has_no_owner_or_salt_material(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    salt, token = secrets.token_hex(16), _token()
    _use_salt(monkeypatch, salt)
    owner = hash_owner_token(token)
    fingerprint = load_owner_salt().salt_fingerprint
    manager = TurnSessionManager(state_root=tmp_path)
    turn_id = _done_turn(manager, token, _client_id())
    for source in (manager, TurnSessionManager(state_root=tmp_path)):  # память и диск после рестарта
        public = source.get_turn_snapshot(turn_id, owner_token_hash=owner)
        assert not set(_OWNER_KEYS) & set(_walk_keys(public))
        _assert_no_leak(json.dumps(public), (owner, fingerprint, token, *_salt_material(salt)))


def test_on_disk_snapshot_never_stores_raw_token_or_salt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    salt, token = secrets.token_hex(16), _token()
    _use_salt(monkeypatch, salt)
    manager = TurnSessionManager(state_root=tmp_path)
    turn_id = _done_turn(manager, token, _client_id())
    raw = (manager.turns_dir / f"{turn_id}.json").read_text(encoding="utf-8")
    _assert_no_leak(raw, (token, *_salt_material(salt)))


# --------------------------------------------------------------------------- рестарт без salt-file
def test_restart_without_salt_file_warns_ephemeral_and_fails_closed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    token = _token()
    caplog.set_level(logging.WARNING)
    first_info = load_owner_salt()  # ни env, ни salt-file: ephemeral-режим
    assert first_info.is_ephemeral and first_info.source == "process_csprng"
    turn_id = _done_turn(TurnSessionManager(state_root=tmp_path), token, _client_id())
    reset_process_owner_salt_state()  # рестарт без персистентной соли
    second_info = load_owner_salt()
    assert second_info.is_ephemeral and second_info.salt_fingerprint != first_info.salt_fingerprint
    assert _code(TurnSessionManager(state_root=tmp_path), turn_id, hash_owner_token(token)) == 403
    ephemeral = [r for r in caplog.records if "turn_owner_salt_ephemeral" in r.getMessage()]
    assert len(ephemeral) == 2 and all(r.levelno == logging.WARNING for r in ephemeral)
    _assert_no_leak(caplog.text, (first_info.salt.hex(), second_info.salt.hex(), token))


def test_restart_with_same_salt_file_stays_readable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(mode=0o700)
    monkeypatch.setenv(OWNER_SALT_FILE_ENV, str(secrets_dir / "owner.salt"))
    token = _token()
    turn_id = _done_turn(TurnSessionManager(state_root=tmp_path), token, _client_id())
    reset_process_owner_salt_state()
    assert not load_owner_salt().is_ephemeral
    assert _code(TurnSessionManager(state_root=tmp_path), turn_id, hash_owner_token(token)) == 200
