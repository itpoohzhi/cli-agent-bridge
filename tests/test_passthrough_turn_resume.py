"""RED-контракт W0-04: durable resume passthrough-хода и персистентная owner-salt (REQ-008/009, CD-001).

Три независимые группы (импорт реализации — лениво, чтобы каждый тест падал сам по себе):
- ``test_salt_*``  — напрямую на ``core.turn_salt_loader`` (W1-06) и его re-export из ``turn_owner_policy`` (W2-05);
- ``test_store_*`` — напрямую на ``PassthroughTurnStore`` (W1-07) поверх реального ``TurnSessionManager``;
- ``test_http_*``  — сквозной путь ``serve_passthrough`` -> ``GET /v1/turns/<client-id>`` (W2-03/W2-05).

Инварианты: значение salt/токена нигде не фигурирует в ассертах и логах — только source и fingerprint;
все секреты синтетические (CSPRNG на каждый тест); лимиты/окна — явные тестовые фикстуры, не прод-константы.
"""

from __future__ import annotations

import importlib
import json
import logging
import secrets
import stat
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from core.turn_owner_policy import (
    OWNER_SALT_ENV,
    hash_owner_token,
    reset_process_owner_salt_state,
)
from core.turn_session_manager import TurnSessionManager

# Имя env — часть публичного контракта (AD-006), а не эксплуатационный параметр.
SALT_FILE_ENV = "BRIDGE_TURN_OWNER_SALT_FILE"
# Синтетические окна для store: значения не имеют отношения к прод-настройкам.
_SYNTH_TTL_S = 30.0
_SYNTH_RETENTION_S = 60.0


# --------------------------------------------------------------------------- общие фикстуры
@pytest.fixture(autouse=True)
def _clean_salt_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Изоляция process-salt и env между тестами (прямой и обратный порядок)."""
    monkeypatch.delenv(OWNER_SALT_ENV, raising=False)
    monkeypatch.delenv(SALT_FILE_ENV, raising=False)
    reset_process_owner_salt_state()
    try:
        yield
    finally:
        reset_process_owner_salt_state()


@pytest.fixture
def salt_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Абсолютный путь secret-file вне репозитория; файл создаёт загрузчик, не тест."""
    directory = tmp_path / "secrets"
    directory.mkdir(mode=0o700)
    path = directory / "owner.salt"
    monkeypatch.setenv(SALT_FILE_ENV, str(path))
    return path


@pytest.fixture
def owner_token() -> str:
    return secrets.token_hex(8)


def _loader() -> ModuleType:
    return importlib.import_module("core.turn_salt_loader")


def _store_cls() -> Any:
    return importlib.import_module("core.passthrough_turn_store").PassthroughTurnStore


def _manager(root: Path) -> TurnSessionManager:
    return TurnSessionManager(state_root=root)


def _store(manager: TurnSessionManager) -> Any:
    return _store_cls()(manager, ttl_s=_SYNTH_TTL_S, retention_s=_SYNTH_RETENTION_S)


def _status(manager: TurnSessionManager, turn_id: str, owner: str) -> tuple[int, dict[str, Any]]:
    """Проекция ошибок менеджера в HTTP-статусы GET-роута (KeyError->404, PermissionError->403)."""
    try:
        return 200, manager.get_turn_snapshot(turn_id, owner_token_hash=owner)
    except PermissionError:
        return 403, {}
    except KeyError:
        return 404, {}


# --------------------------------------------------------------------------- test_salt_*
def test_salt_env_source_and_fingerprint_without_raw_value(caplog: pytest.LogCaptureFixture) -> None:
    loader = _loader()
    secret = secrets.token_hex(16)
    caplog.set_level(logging.DEBUG)
    info = loader.load_owner_salt({OWNER_SALT_ENV: secret})
    assert info.source == "env" and info.is_ephemeral is False
    assert info.salt_fingerprint == loader.salt_fingerprint(info.salt)
    assert secret not in repr(info) and secret not in caplog.text


def test_salt_fingerprint_matches_policy_algorithm() -> None:
    from core import turn_owner_policy as policy

    sample = secrets.token_bytes(16)
    assert _loader().salt_fingerprint(sample) == policy._salt_fingerprint(sample)
    assert len(_loader().salt_fingerprint(sample)) == len(policy._salt_fingerprint(sample))


def test_salt_file_created_0600_and_persists_across_restart(salt_file: Path) -> None:
    loader = _loader()
    first = loader.load_owner_salt({SALT_FILE_ENV: str(salt_file)})
    assert salt_file.is_file() and stat.S_IMODE(salt_file.stat().st_mode) == 0o600
    assert "file" in first.source and first.is_ephemeral is False
    reset_process_owner_salt_state()  # имитация рестарта процесса
    second = loader.load_owner_salt({SALT_FILE_ENV: str(salt_file)})
    assert (second.salt, second.salt_fingerprint) == (first.salt, first.salt_fingerprint)
    assert first.salt_fingerprint not in salt_file.read_text(encoding="utf-8")


def test_salt_existing_file_is_reused_not_overwritten(salt_file: Path) -> None:
    loader = _loader()
    text = secrets.token_hex(32)
    salt_file.write_text(text, encoding="utf-8")
    salt_file.chmod(0o600)
    info = loader.load_owner_salt({SALT_FILE_ENV: str(salt_file)})
    assert salt_file.read_text(encoding="utf-8") == text
    assert info.salt_fingerprint in {
        loader.salt_fingerprint(text.encode("utf-8")),
        loader.salt_fingerprint(bytes.fromhex(text)),
    }


def test_salt_file_create_race_yields_single_winner(salt_file: Path) -> None:
    loader = _loader()
    workers = 8
    barrier, results = threading.Barrier(workers), []

    def _load() -> None:
        barrier.wait()
        results.append(loader.load_owner_salt({SALT_FILE_ENV: str(salt_file)}).salt_fingerprint)

    threads = [threading.Thread(target=_load) for _ in range(workers)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(results) == workers and len(set(results)) == 1


def test_salt_env_has_priority_over_file(salt_file: Path) -> None:
    info = _loader().load_owner_salt({OWNER_SALT_ENV: secrets.token_hex(16), SALT_FILE_ENV: str(salt_file)})
    assert info.source == "env" and not salt_file.exists()


def test_salt_relative_path_inside_git_repo_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.chdir(repo)
    loader = _loader()
    try:
        info = loader.load_owner_salt({SALT_FILE_ENV: "owner.salt"})
    except (ValueError, OSError):
        info = None  # fail-closed отказ допустим
    assert not (repo / "owner.salt").exists()
    assert info is None or "file" not in info.source


def test_salt_ephemeral_fallback_warns_once_without_raw_salt(caplog: pytest.LogCaptureFixture) -> None:
    loader = _loader()
    caplog.set_level(logging.WARNING)
    one, two = loader.load_owner_salt({}), loader.load_owner_salt({})
    assert one.is_ephemeral and one.source == "process_csprng"
    assert one.salt_fingerprint == two.salt_fingerprint
    hits = [r for r in caplog.records if one.salt_fingerprint in r.getMessage()]
    assert len(hits) == 1 and one.salt.hex() not in caplog.text


def test_salt_policy_reexports_loader_symbols() -> None:
    from core import turn_owner_policy as policy

    loader = _loader()
    assert policy.OWNER_SALT_ENV == loader.OWNER_SALT_ENV == OWNER_SALT_ENV
    assert loader.OWNER_SALT_FILE_ENV == SALT_FILE_ENV
    assert policy.get_owner_salt_info is loader.load_owner_salt
    assert policy._salt_fingerprint is loader.salt_fingerprint


def test_salt_policy_owner_hash_is_stable_across_restart(salt_file: Path, owner_token: str) -> None:
    env = {SALT_FILE_ENV: str(salt_file)}
    before = hash_owner_token(owner_token, environ=env)
    reset_process_owner_salt_state()
    after = hash_owner_token(owner_token, environ=env)
    assert before and before == after


# --------------------------------------------------------------------------- test_store_*
def test_store_register_makes_running_snapshot_visible_to_owner(tmp_path: Path, owner_token: str) -> None:
    manager, client_id = _manager(tmp_path), "client-" + secrets.token_hex(4)
    owner = hash_owner_token(owner_token)
    turn_id = _store(manager).register(client_id, owner, "live-" + secrets.token_hex(4))
    code, snap = _status(manager, client_id, owner)
    assert code == 200 and snap["turn_id"] == turn_id and snap["status"] == "running_attached"


@pytest.mark.parametrize("bad_id", ["srv:" + "a" * 8, "../escape", "a b"])
def test_store_register_rejects_invalid_or_foreign_namespace_ids(tmp_path: Path, bad_id: str) -> None:
    store = _store(_manager(tmp_path))
    with pytest.raises(ValueError):
        store.register(bad_id, hash_owner_token(secrets.token_hex(8)), "live-1")


def test_store_finalize_completed_persists_terminal_snapshot(tmp_path: Path, owner_token: str) -> None:
    manager, client_id = _manager(tmp_path), "client-" + secrets.token_hex(4)
    owner, answer = hash_owner_token(owner_token), "answer-" + secrets.token_hex(4)
    store = _store(manager)
    turn_id = store.register(client_id, owner, "live-1")
    store.finalize(client_id, outcome="completed", content=answer)
    code, snap = _status(manager, client_id, owner)
    assert code == 200 and snap["status"] == "completed" and snap["content"] == answer
    assert (manager.turns_dir / f"{turn_id}.json").is_file()


def test_store_drain_interrupt_keeps_interrupted_snapshot(tmp_path: Path, owner_token: str) -> None:
    manager, client_id = _manager(tmp_path), "client-" + secrets.token_hex(4)
    owner, store = hash_owner_token(owner_token), _store(manager)
    turn_id = store.register(client_id, owner, "live-1")
    manager.interrupt_for_drain(manager.get_turn(turn_id, owner_token_hash=owner))
    store.finalize(client_id, outcome="completed", content="late")  # поздний итог не воскрешает ход
    code, snap = _status(manager, client_id, owner)
    assert code == 200 and snap["status"] == "interrupted_drain"
    assert (manager.turns_dir / f"{turn_id}.json").is_file()


def test_store_owner_checks_200_403_404(tmp_path: Path, owner_token: str) -> None:
    manager, client_id = _manager(tmp_path), "client-" + secrets.token_hex(4)
    owner, stranger = hash_owner_token(owner_token), hash_owner_token(secrets.token_hex(8))
    store = _store(manager)
    turn_id = store.register(client_id, owner, "live-1")
    store.finalize(client_id, outcome="completed", content="x")
    assert _status(manager, client_id, owner)[0] == 200
    assert _status(manager, turn_id, stranger)[0] == 403  # квалифицированный id чужого владельца
    assert _status(manager, client_id, stranger)[0] in (403, 404)  # сырой id никогда не 200
    assert _status(manager, "client-" + secrets.token_hex(4), owner)[0] == 404


def test_store_snapshot_is_readonly_projection(tmp_path: Path, owner_token: str) -> None:
    store = _store(_manager(tmp_path))
    turn_id = store.register("client-" + secrets.token_hex(4), hash_owner_token(owner_token), "live-1")
    view = store.snapshot()
    assert isinstance(view, Mapping) and not isinstance(view, dict) and turn_id in view.values()
    with pytest.raises(TypeError):
        view["k"] = "v"  # type: ignore[index]


def test_store_redaction_hides_owner_hash_and_salt_everywhere_public(
    tmp_path: Path, salt_file: Path, owner_token: str
) -> None:
    manager, client_id = _manager(tmp_path), "client-" + secrets.token_hex(4)
    owner = hash_owner_token(owner_token)
    store = _store(manager)
    turn_id = store.register(client_id, owner, "live-1")
    store.finalize(client_id, outcome="completed", content="x")
    public = json.dumps(_status(manager, client_id, owner)[1])
    assert owner not in public and "owner_token_hash" not in public and "owner_salt_fingerprint" not in public
    on_disk = (manager.turns_dir / f"{turn_id}.json").read_text(encoding="utf-8")
    assert owner_token not in on_disk and salt_file.read_text(encoding="utf-8").strip() not in on_disk


def test_store_snapshot_survives_restart_only_with_same_salt_file(
    tmp_path: Path, salt_file: Path, owner_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client_id = "client-" + secrets.token_hex(4)
    first = _manager(tmp_path)
    owner = hash_owner_token(owner_token)
    turn_id = _store(first).register(client_id, owner, "live-1")
    first.interrupt_for_drain(first.get_turn(turn_id, owner_token_hash=owner))
    reset_process_owner_salt_state()  # рестарт: тот же secret-file -> тот же owner hash
    restarted = _manager(tmp_path)
    assert _status(restarted, client_id, hash_owner_token(owner_token))[0] == 200
    other = tmp_path / "secrets" / "other.salt"
    monkeypatch.setenv(SALT_FILE_ENV, str(other))
    reset_process_owner_salt_state()  # чужая salt: тот же токен -> другой owner hash
    assert _status(_manager(tmp_path), turn_id, hash_owner_token(owner_token))[0] == 403


# --------------------------------------------------------------------------- test_http_*
class _FakeSink:
    """Минимальный ResponseSink; фиксирует extra_headers, переданные фасадом."""

    built: list[list[tuple[str, str]]] = []

    def __init__(self, handler: Any, extra_headers: list[tuple[str, str]] | None = None) -> None:
        type(self).built.append(list(extra_headers or ()))
        self.status, self._client_gone_flag, self.body = 0, False, b""
        self.accepts_presend_errors, self.presend_deadline = False, None

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.status = int(status)

    def write(self, data: bytes) -> None:
        self.body += data

    def client_gone(self) -> bool:
        return False

    def error_type(self) -> Any:
        return ""


def _sse(*parts: str) -> bytes:
    from tests.passthrough_stream_testlib import DONE, content

    return b"".join(content(p) for p in parts) + DONE


def _serve(manager: TurnSessionManager, token: str, client_id: str, parts: tuple[str, ...]) -> list[tuple[str, str]]:
    """Прогон ``serve_passthrough`` с фейковыми портами; возвращает extra_headers ответа."""

    def _handle(*, sink: Any, **_kw: Any) -> None:
        sink.start(200, [("Content-Type", "text/event-stream")])
        sink.write(_sse(*parts))

    return _run_facade(manager, token, client_id, _handle)


def _run_facade(
    manager: TurnSessionManager, token: str, client_id: str, handle: Any,
    rejects: list[tuple[int, str]] | None = None, error_type: Any = lambda: "",
) -> list[tuple[str, str]]:
    """Общий прогон фасада: ``handle`` — тело adapter.handle, ``rejects`` копит handler._reject."""
    from core import passthrough_facade as facade

    _FakeSink.built = []
    _FakeSink.error_type = lambda _self: error_type()  # type: ignore[method-assign]
    lease = SimpleNamespace(record_success=lambda: None, record_failure=lambda: None, record_discard=lambda _r: None)
    handler = SimpleNamespace(
        path="/v1/chat/completions", headers={"X-Turn-Owner-Token": token, "X-Turn-Id": client_id},
        _trace=None, _transport_attempt=SimpleNamespace(advance_to=lambda *_a: None, deadline_s=None), _headers_already_sent=False, _current_lease=lambda: lease,
        _reject=lambda status, code, _msg: (rejects if rejects is not None else []).append((status, code)),
        _telemetry_meta=lambda **_kw: None, _trace_log_fields=lambda: "", _telemetry_passthrough_done=lambda _s: None,
    )
    registry = SimpleNamespace(register=lambda *_a: None, finish=lambda _i: None)
    tracker = SimpleNamespace(record_start_success=lambda _m: None, record_start_failure=lambda *_a: None)
    host = SimpleNamespace(
        TURN_MANAGER=manager, REQUEST_ATTRIBUTION_ENABLED=False, FLAG_TELEMETRY="telemetry", FLEET={},
        flag_enabled=lambda _f: True, _is_detached_enabled=lambda: True, _HandlerSink=_FakeSink,
        new_passthrough_turn_id=lambda: "live-" + secrets.token_hex(4), passthrough_window=lambda *_a: None,
        _trace_headers=lambda _t: [], _log=lambda _m: None, _strip_passthrough_env=lambda raw, req: (raw, req),
        get_registry=lambda: registry, _owner_token_hash=lambda h: hash_owner_token(h.headers["X-Turn-Owner-Token"]),
        _resolve_model_alias=lambda m, _models: (m,), _passthrough_discard_reason=lambda _s, _e: "",
        _PENALTY_TRACKER=tracker,
    )

    adapter = SimpleNamespace(id="synthetic", limits=SimpleNamespace(), handle=handle)
    call = facade.PassthroughCall(adapter=adapter, raw=b"{}", request={"model": "m", "stream": True}, model_id="m")
    facade.serve_passthrough(handler, host, call)
    return _FakeSink.built[-1] if _FakeSink.built else []


def _server_get(manager: TurnSessionManager, monkeypatch: pytest.MonkeyPatch, token: str, turn_id: str) -> int:
    """Реальный ``Handler._turn_snapshot`` GET-роута (owner-hash считает сам server)."""
    import server

    monkeypatch.setattr(server, "TURN_MANAGER", manager)
    stub = SimpleNamespace(headers={"X-Turn-Owner-Token": token})
    try:
        server.Handler._turn_snapshot(stub, turn_id)  # type: ignore[arg-type]
    except PermissionError:
        return 403
    except KeyError:
        return 404
    return 200


def test_http_passthrough_echoes_client_turn_id_and_serves_completed_snapshot(
    tmp_path: Path, owner_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, client_id = _manager(tmp_path), "client-" + secrets.token_hex(4)
    headers = _serve(manager, owner_token, client_id, ("hello ", "world"))
    assert ("X-Turn-Id", client_id) in headers
    assert _server_get(manager, monkeypatch, owner_token, client_id) == 200
    snap = manager.get_turn_snapshot(client_id, owner_token_hash=hash_owner_token(owner_token))
    assert snap["status"] == "completed" and snap["content"] == "hello world"


def test_http_passthrough_wrong_owner_403_and_absent_404(
    tmp_path: Path, owner_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, client_id = _manager(tmp_path), "client-" + secrets.token_hex(4)
    _serve(manager, owner_token, client_id, ("x",))
    stranger = secrets.token_hex(8)
    registered = list(manager._turns_by_id)  # единственный ход: его квалифицированный id
    assert len(registered) == 1, "passthrough-ход с client X-Turn-Id должен быть зарегистрирован"
    qualified = registered[0]
    assert _server_get(manager, monkeypatch, stranger, qualified) == 403
    assert _server_get(manager, monkeypatch, stranger, client_id) in (403, 404)
    assert _server_get(manager, monkeypatch, owner_token, "client-" + secrets.token_hex(4)) == 404


def test_http_passthrough_resume_survives_restart_with_persistent_salt(
    tmp_path: Path, salt_file: Path, owner_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client_id = "client-" + secrets.token_hex(4)
    _serve(_manager(tmp_path), owner_token, client_id, ("kept",))
    reset_process_owner_salt_state()  # рестарт процесса; salt — из secret-file
    restarted = _manager(tmp_path)
    assert _server_get(restarted, monkeypatch, owner_token, client_id) == 200
    snap = restarted.get_turn_snapshot(client_id, owner_token_hash=hash_owner_token(owner_token))
    assert snap["content"] == "kept" and snap["status"] == "completed"


# --------------------------------------------------------------------------- F-010 / F-011 / F-006
def _ok_handle(calls: list[int]) -> Any:
    def _handle(*, sink: Any, **_kw: Any) -> None:
        calls.append(1)
        sink.start(200, [])
        sink.write(_sse("once"))

    return _handle


def test_http_duplicate_x_turn_id_rejected_409_without_second_upstream_call(
    tmp_path: Path, salt_file: Path, owner_token: str
) -> None:
    manager, client_id, calls, rejects = _manager(tmp_path), "dup-" + secrets.token_hex(4), [], []
    first = _ok_handle(calls)

    def _first_with_concurrent_duplicate(*, sink: Any, **kw: Any) -> None:
        # Первый ход ещё in-flight: дубликат приходит до его завершения.
        _run_facade(manager, owner_token, client_id, _ok_handle(calls), rejects)
        first(sink=sink, **kw)

    _run_facade(manager, owner_token, client_id, _first_with_concurrent_duplicate, rejects)
    assert calls == [1], "второй POST с тем же X-Turn-Id не должен вызывать adapter.handle"
    assert manager.active_count() == 0
    assert rejects == [(409, "conflict")]


class _Boom(Exception):
    pass


def _raising_handle(exc: Exception | None) -> Any:
    """exc=None -> исключение даёт сам ``sink.write`` (его патчит тест); иначе raise из handle."""

    def _handle(*, sink: Any, **_kw: Any) -> None:
        if exc is not None:
            raise exc
        sink.start(200, [])
        sink.write(b"data: x\n")

    return _handle


@pytest.mark.parametrize("kind", ["route_refusal", "runtime_error", "sink_write_failure"])
def test_http_exception_finalizes_turn_once_and_propagates(
    tmp_path: Path, salt_file: Path, owner_token: str, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from core import passthrough_turn_store as store
    from core.route_attempts import RouteRefusal

    manager, client_id = _manager(tmp_path), "exc-" + secrets.token_hex(4)
    completed: list[str] = []
    real = store.complete_turn
    monkeypatch.setattr(store, "complete_turn", lambda m, t, o, c: completed.append(o) or real(m, t, o, c))
    expected: type[Exception] = {"route_refusal": RouteRefusal, "runtime_error": RuntimeError}.get(kind, _Boom)
    raised: Exception | None = {"route_refusal": RouteRefusal(503), "runtime_error": RuntimeError("upstream")}.get(kind)
    if kind == "sink_write_failure":
        monkeypatch.setattr(_FakeSink, "write", lambda _self, _d: (_ for _ in ()).throw(_Boom("socket")))
    with pytest.raises(expected):
        _run_facade(manager, owner_token, client_id, _raising_handle(raised))
    assert completed == ["error"], "complete_turn ровно один раз на исключении"
    assert manager.active_count() == 0, "терминальный снапшот: ход больше не активен"


@pytest.mark.parametrize("err_value, expect_success", [(None, True), ("upstream_failure", False)])
def test_record_outcome_none_error_type_is_not_failure(err_value: Any, expect_success: bool) -> None:
    from core.passthrough_turn_store import record_outcome

    events: list[str] = []
    lease = SimpleNamespace(
        record_success=lambda: events.append("success"), record_failure=lambda: events.append("failure"),
        record_discard=lambda _r: events.append("discard"),
    )
    sink = SimpleNamespace(status=200, _client_gone_flag=False, error_type=lambda: err_value)
    tracker = SimpleNamespace(record_start_success=lambda _m: None, record_start_failure=lambda *_a: None)
    host = SimpleNamespace(
        FLEET={}, _resolve_model_alias=lambda m, _models: (m,), _passthrough_discard_reason=lambda _s, _e: "",
        _PENALTY_TRACKER=tracker,
    )
    record_outcome(SimpleNamespace(_current_lease=lambda: lease), host, sink, "m")
    assert events == (["success"] if expect_success else ["failure"])
