"""L1/L2 HTTP lifecycle tests for capacity 413, precondition 412, anti-HoL, and strict config."""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast

import pytest

from adapters.agy_config import AGY_DYNAMIC_CONFIG_ENV, AgyConfigResolver
from core.http_error_boundary import (
    RESIDENT_HTTP_BOUNDARY_ENV,
    handle_post_exception,
    handle_resident_json_request_error,
)
from core.lossless_admission_policy import AdmissionVerdict
from core.lossless_config_policy import (
    ConfigSource,
    LosslessConfigError,
    resolve_strict_lossless_config,
)
from core.lossless_contracts import DEFAULT_MAX_CHUNKS
from core.lossless_frame_plan import FramePlan
from core.lossless_health import build_lossless_health_section
from core.lossless_transfer_runtime import (
    LosslessTransferCoordinator,
    TransferCounters,
    build_rejection_payload,
    extract_expected_capacity_revision,
    get_default_transfer_coordinator,
    reset_default_transfer_coordinator,
)
from core.resident_capacity_envelope import (
    BUSY_HTTP_STATUS,
    CAPACITY_REVISION_HEADER,
    PRECONDITION_HTTP_STATUS,
)
from core.resident_identity import ResidentRequestError
from core.sq_http_boundary import SQRequestBoundaryState, sq_request_boundary

_CAPACITY_WIRE_BODY: dict[str, object] = {
    "error": {
        "type": "invalid_request_error",
        "code": "wire_frames_exceeded",
        "message": "Prompt exceeds maximum wire frames",
        "capacity": {
            "schema": "capacity/v1",
            "kind": "wire_frames",
            "required": 17,
            "max_limit": 16,
            "safe_frame_bytes": 90112,
            "config_revision": "rev-1",
            "delivered_bytes": 0,
        },
        "x_bridge_loss": {
            "schema": "x_bridge_loss/v2",
            "reason": "wire_frames_exceeded",
            "http_status": 413,
            "prompt_bytes": 2048,
            "delivered_bytes": 0,
            "chunk_count": 17,
            "chunk_index": 0,
            "digest_mode": "omitted",
            "prompt_digest": "",
            "truncated": False,
        },
    }
}


@pytest.fixture(autouse=True)
def _isolate_default_coordinator() -> Iterator[None]:
    """Ensure order-independent zero-leak coordinator state per test."""
    reset_default_transfer_coordinator()
    try:
        yield
    finally:
        reset_default_transfer_coordinator()


@dataclass
class _LeaseSpy:
    """Test double recording lease terminal events."""

    discards: list[str] = field(default_factory=list)
    failures: list[Exception] = field(default_factory=list)

    def record_discard(self, code: str) -> None:
        self.discards.append(code)

    def record_failure(self, exc: Exception) -> None:
        self.failures.append(exc)

    @property
    def total_terminals(self) -> int:
        return len(self.discards) + len(self.failures)


def _make_capacity_error(wire_body: dict[str, object]) -> ResidentRequestError:
    """Instantiate a real ResidentCapacityRequestError subclass carrying wire_body."""
    from core.context_overflow_wire import ResidentCapacityRequestError

    assert issubclass(ResidentCapacityRequestError, ResidentRequestError), (
        "ResidentCapacityRequestError must exist and subclass ResidentRequestError"
    )

    class _CapacityWireError(ResidentCapacityRequestError):
        def __init__(self) -> None:
            ResidentRequestError.__init__(
                self,
                http_status=413,
                code="wire_frames_exceeded",
                message="Prompt exceeds maximum wire frames",
            )
            object.__setattr__(self, "wire_body", wire_body)

    return _CapacityWireError()


def _assert_capacity_413_payload(payload: dict[str, object]) -> None:
    """Assert unified capacity/v1 + x_bridge_loss/v2 with explicit integer 0 delivered_bytes."""
    error = cast("dict[str, object]", payload["error"])
    capacity = cast("dict[str, object]", error["capacity"])
    loss = cast("dict[str, object]", error["x_bridge_loss"])
    assert capacity["schema"] == "capacity/v1"
    assert loss["schema"] == "x_bridge_loss/v2"
    cap_delivered = capacity["delivered_bytes"]
    loss_delivered = loss["delivered_bytes"]
    assert type(cap_delivered) is int and cap_delivered == 0
    assert type(loss_delivered) is int and loss_delivered == 0
    assert cap_delivered is not None and cap_delivered != "unknown"
    assert loss_delivered is not None and loss_delivered != "unknown"


class _LoopbackHandler(BaseHTTPRequestHandler):
    """Minimal HTTP handler exposing boundary helpers with _send/_reject contract."""

    _headers_already_sent: bool = False
    _response_status: int = 0
    _resident_lease_terminal_recorded: bool = False
    route_fn: Callable[[_LoopbackHandler], None]

    def _send(
        self,
        status: int,
        payload: dict[str, object],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self._headers_already_sent = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()

    def _reject(self, status: int, code: str, message: str) -> None:
        self._response_status = status
        self._send(status, {"error": {"type": "invalid_request_error", "code": code, "message": message}})

    def _begin_sse(self) -> None:
        self._response_status = 200
        self._headers_already_sent = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b'data: {"delta":"ok"}\n\n')
        self.wfile.flush()

    def do_POST(self) -> None:
        self._headers_already_sent = False
        self._response_status = 0
        self._resident_lease_terminal_recorded = False
        content_len = int(self.headers.get("Content-Length", "0"))
        if content_len > 0:
            self.rfile.read(content_len)
        self.route_fn(self)

    def log_message(self, _format: str, *_args: object) -> None:
        return


def _start_server(
    route_fn: Callable[[_LoopbackHandler], None],
) -> tuple[ThreadingHTTPServer, int, threading.Thread]:
    """Start a real loopback HTTP server on ephemeral port 127.0.0.1:0."""

    class _BoundHandler(_LoopbackHandler):
        pass

    _BoundHandler.route_fn = staticmethod(route_fn)  # type: ignore[assignment]
    server = ThreadingHTTPServer(("127.0.0.1", 0), _BoundHandler)
    server.daemon_threads = True
    server.allow_reuse_address = True
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, thread


def _stop_server(server: ThreadingHTTPServer, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5.0)


def _post_raw(port: int, path: str) -> tuple[int, int, bytes]:
    """Send raw HTTP/1.1 POST and return (status_code, status_line_count, body_bytes)."""
    req = f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    chunks: list[bytes] = []
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
        sock.sendall(req.encode("ascii"))
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
    raw = b"".join(chunks)
    header_part, _, body = raw.partition(b"\r\n\r\n")
    first_line = header_part.split(b"\r\n", 1)[0]
    status_code = int(first_line.split(b" ", 2)[1])
    return status_code, raw.count(b"HTTP/1."), body


def test_precommit_json_413_via_handle_resident_json_request_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(RESIDENT_HTTP_BOUNDARY_ENV, "1")
    lease = _LeaseSpy()
    logs: list[str] = []
    observed: dict[str, object] = {}

    def route(handler: _LoopbackHandler) -> None:
        exc = _make_capacity_error(_CAPACITY_WIRE_BODY)
        handled = handle_resident_json_request_error(handler, lease, exc, log_fn=logs.append)
        observed["handled"] = handled
        observed["status"] = handler._response_status
        observed["phase"] = sq_request_boundary(handler).phase

    server, port, thread = _start_server(route)
    try:
        status, status_lines, body = _post_raw(port, "/precommit-json")
    finally:
        _stop_server(server, thread)
    assert status == 413 and status_lines == 1
    assert observed["handled"] is True
    assert observed["status"] == 413 and observed["status"] != 0
    assert observed["phase"] is SQRequestBoundaryState.FINISHED
    _assert_capacity_413_payload(cast("dict[str, object]", json.loads(body.decode("utf-8"))))
    assert lease.discards == ["wire_frames_exceeded"]
    assert lease.failures == [] and lease.total_terminals == 1
    assert len(logs) == 1 and "status=413" in logs[0]


def test_precommit_json_413_via_handle_post_exception() -> None:
    observed: dict[str, object] = {}

    def route(handler: _LoopbackHandler) -> None:
        exc = _make_capacity_error(_CAPACITY_WIRE_BODY)
        handle_post_exception(handler, object(), exc)
        observed["status"] = handler._response_status
        observed["phase"] = sq_request_boundary(handler).phase

    server, port, thread = _start_server(route)
    try:
        status, status_lines, body = _post_raw(port, "/precommit-post-exception")
    finally:
        _stop_server(server, thread)
    assert status == 413 and status_lines == 1
    assert observed["status"] == 413 and observed["status"] != 0
    assert observed["phase"] is SQRequestBoundaryState.FINISHED
    _assert_capacity_413_payload(cast("dict[str, object]", json.loads(body.decode("utf-8"))))


def test_precommit_sse_413_single_lease_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(RESIDENT_HTTP_BOUNDARY_ENV, "1")
    lease = _LeaseSpy()
    observed: dict[str, object] = {}

    def route(handler: _LoopbackHandler) -> None:
        exc = _make_capacity_error(_CAPACITY_WIRE_BODY)
        first = handle_resident_json_request_error(handler, lease, exc)
        second = handle_resident_json_request_error(handler, lease, exc)
        observed["calls"] = (first, second)
        observed["status"] = handler._response_status

    server, port, thread = _start_server(route)
    try:
        status, status_lines, body = _post_raw(port, "/precommit-sse")
    finally:
        _stop_server(server, thread)
    assert status == 413 and status_lines == 1
    assert observed["calls"] == (True, False)
    assert observed["status"] == 413
    _assert_capacity_413_payload(cast("dict[str, object]", json.loads(body.decode("utf-8"))))
    assert lease.total_terminals == 1 and lease.discards == ["wire_frames_exceeded"]


@pytest.mark.parametrize("headers_sent", [True, False])
def test_postcommit_sse_does_not_overwrite_headers_or_double_terminal(
    monkeypatch: pytest.MonkeyPatch, headers_sent: bool
) -> None:
    monkeypatch.setenv(RESIDENT_HTTP_BOUNDARY_ENV, "1")
    lease = _LeaseSpy()
    observed: dict[str, object] = {}

    def route(handler: _LoopbackHandler) -> None:
        handler._begin_sse()
        sq_request_boundary(handler).commit(sse_started=True)
        lease.record_discard("initial_sse_terminal")
        handler._resident_lease_terminal_recorded = True
        handler._headers_already_sent = headers_sent
        exc = _make_capacity_error(_CAPACITY_WIRE_BODY)
        first = handle_resident_json_request_error(handler, lease, exc)
        second = handle_resident_json_request_error(handler, lease, exc)
        handle_post_exception(handler, object(), exc)
        observed["calls"] = (first, second)
        observed["status"] = handler._response_status

    server, port, thread = _start_server(route)
    try:
        status, status_lines, body = _post_raw(port, "/postcommit-sse")
    finally:
        _stop_server(server, thread)
    assert status == 200 and status_lines == 1
    assert body == b'data: {"delta":"ok"}\n\n'
    assert observed["calls"] == (False, False)
    assert observed["status"] == 200
    assert lease.total_terminals == 1 and lease.discards == ["initial_sse_terminal"]


def test_revision_mismatch_returns_412_precondition() -> None:
    coordinator = LosslessTransferCoordinator()
    plan = FramePlan(total_frames=2, raw_utf8_bytes=200, safe_frame_bytes=128, max_chunks=16)
    extracted = extract_expected_capacity_revision({CAPACITY_REVISION_HEADER.lower(): "  rev-stale  "})
    assert extracted == "rev-stale"
    assert extract_expected_capacity_revision({}) is None
    assert extract_expected_capacity_revision(None) is None

    mismatch = coordinator.evaluate_admission(
        plan, config_revision="rev-current", expected_revision=extracted
    )
    assert mismatch.verdict == AdmissionVerdict.REJECT_PRECONDITION
    rejection = build_rejection_payload(mismatch, expected_revision=extracted)
    assert rejection is not None
    status, payload = rejection
    assert status == PRECONDITION_HTTP_STATUS == 412
    error = cast("dict[str, object]", payload["error"])
    assert error["code"] == "capacity_revision_changed"
    assert coordinator.counters_snapshot().precondition_rejected_total == 1

    matched = coordinator.evaluate_admission(
        plan, config_revision="rev-current", expected_revision="rev-current"
    )
    assert matched.verdict != AdmissionVerdict.REJECT_PRECONDITION
    assert build_rejection_payload(matched) is None


def test_anti_hol_multi_chunk_busy_allows_short_frame() -> None:
    coordinator = LosslessTransferCoordinator(max_multi_chunk_concurrency=1)
    multi = FramePlan(total_frames=2, raw_utf8_bytes=200, safe_frame_bytes=128, max_chunks=16)
    short = FramePlan(total_frames=1, raw_utf8_bytes=16, safe_frame_bytes=128, max_chunks=16)
    assert multi.is_multi_chunk is True and short.is_multi_chunk is False

    with coordinator.multi_chunk_slot(multi) as first_slot:
        assert first_slot is True and coordinator.active_transfers == 1
        with coordinator.multi_chunk_slot(multi) as second_slot:
            assert second_slot is False
        busy = coordinator.evaluate_admission(multi, config_revision="rev-1")
        assert busy.verdict == AdmissionVerdict.REJECT_BUSY
        rejection = coordinator.build_rejection_payload(busy)
        assert rejection is not None
        status, payload = rejection
        assert status == BUSY_HTTP_STATUS == 503
        assert cast("dict[str, object]", payload["error"])["code"] == "bridge_busy"

        with coordinator.multi_chunk_slot(short) as short_slot:
            assert short_slot is True
        admitted = coordinator.evaluate_admission(short, config_revision="rev-1")
        assert not admitted.verdict.name.startswith("REJECT")
        assert coordinator.build_rejection_payload(admitted) is None

    counters = coordinator.counters_snapshot()
    assert coordinator.active_transfers == 0
    assert counters.busy_rejected_total == 1 and counters.admitted_total == 1


def test_strict_config_priority_and_fail_closed() -> None:
    from_dyn = resolve_strict_lossless_config(
        {"AGY_BRIDGE_LOSSLESS_MAX_CHUNKS": "32"},
        {"lossless_max_chunks": 24},
    )
    assert from_dyn.max_chunks == 24 and from_dyn.max_chunks_source is ConfigSource.DYNAMIC_CONFIG

    from_env = resolve_strict_lossless_config({"AGY_BRIDGE_LOSSLESS_MAX_CHUNKS": "32"}, {})
    assert from_env.max_chunks == 32 and from_env.max_chunks_source is ConfigSource.ENV

    from_default = resolve_strict_lossless_config({}, {})
    assert from_default.max_chunks == DEFAULT_MAX_CHUNKS
    assert from_default.max_chunks_source is ConfigSource.DEFAULT

    for bad in ("oops", True, 0, 65, ""):
        with pytest.raises(LosslessConfigError):
            resolve_strict_lossless_config({}, {"lossless_max_chunks": bad})
    for bad_env in ("oops", "0", "65"):
        with pytest.raises(LosslessConfigError):
            resolve_strict_lossless_config({"AGY_BRIDGE_LOSSLESS_MAX_CHUNKS": bad_env}, {})
    with pytest.raises(LosslessConfigError):
        resolve_strict_lossless_config(
            {"AGY_BRIDGE_LOSSLESS_MAX_CHUNKS": ""}, {}, strict_mode=True
        )


def test_strict_rollout_off_on_off_and_invalid_reload(tmp_path: Path) -> None:
    agy_path = tmp_path / "agy.json"
    env = {AGY_DYNAMIC_CONFIG_ENV: str(agy_path)}
    agy_path.write_text(json.dumps({"lossless_strict_rollout_enabled": False, "lossless_max_chunks": 16}), encoding="utf-8")
    resolver = AgyConfigResolver(tmp_path, env)
    off_1 = build_lossless_health_section(resolver.snapshot())
    assert off_1["strict_rollout_enabled"] is False and off_1["ready"] is True

    agy_path.write_text(json.dumps({"lossless_strict_rollout_enabled": True, "lossless_max_chunks": 24}), encoding="utf-8")
    assert resolver.reload().ok is True
    on_snap = resolver.snapshot()
    on_health = build_lossless_health_section(on_snap)
    assert on_health["strict_rollout_enabled"] is True and on_health["ready"] is True
    assert on_health["max_chunks"] == 24 and on_health["config_revision"] != off_1["config_revision"]
    assert json.loads(json.dumps(on_health)) == on_health

    agy_path.write_text(json.dumps({"lossless_strict_rollout_enabled": True, "lossless_max_chunks": 65}), encoding="utf-8")
    bad_reload = resolver.reload()
    assert bad_reload.ok is False and bad_reload.kept_previous is True and resolver.snapshot() is on_snap
    cold_bad = build_lossless_health_section(AgyConfigResolver(tmp_path, env).snapshot())
    assert cold_bad["ready"] is False and cold_bad["error"] != ""

    agy_path.write_text(json.dumps({"lossless_strict_rollout_enabled": False, "lossless_max_chunks": 16}), encoding="utf-8")
    assert resolver.reload().ok is True
    off_2 = build_lossless_health_section(resolver.snapshot())
    assert off_2["strict_rollout_enabled"] is False
    assert off_2["config_revision"] != on_health["config_revision"]
    assert off_2["config_revision"] == off_1["config_revision"]


def test_reset_default_transfer_coordinator_no_state_leaks() -> None:
    plan = FramePlan(total_frames=2, raw_utf8_bytes=200, safe_frame_bytes=128, max_chunks=16)
    first = get_default_transfer_coordinator()
    first.evaluate_admission(plan, config_revision="rev-a", expected_revision="rev-b")
    with first.multi_chunk_slot(plan):
        first.evaluate_admission(plan, config_revision="rev-a")
    assert first.counters_snapshot().precondition_rejected_total == 1
    assert first.counters_snapshot().busy_rejected_total == 1

    reset_default_transfer_coordinator()
    fresh = get_default_transfer_coordinator()
    assert fresh is not first
    state_leaks = int(fresh.counters_snapshot() != TransferCounters())
    assert state_leaks == 0


def test_valid_strict_agy_with_corrupt_p12_fails_closed(tmp_path: Path) -> None:
    from adapters.agy_config import AGY_DYNAMIC_CONFIG_ENV, P12_DYNAMIC_FLAGS_ENV

    agy_path = tmp_path / "dynamic_config.json"
    p12_path = tmp_path / "p12_flags.json"
    agy_path.write_text(
        json.dumps({"lossless_strict_rollout_enabled": True, "lossless_max_chunks": 24}),
        encoding="utf-8",
    )
    p12_path.write_text("{bad", encoding="utf-8")
    env = {
        AGY_DYNAMIC_CONFIG_ENV: str(agy_path),
        P12_DYNAMIC_FLAGS_ENV: str(p12_path),
    }
    snap = AgyConfigResolver(tmp_path, env).snapshot()
    assert snap.lossless_strict_rollout_enabled is True
    assert snap.lossless_ready is False
    assert snap.lossless_error


def test_keepalive_new_lease_records_terminal_per_request(monkeypatch) -> None:
    from core.http_error_boundary import (
        RESIDENT_HTTP_BOUNDARY_ENV,
        handle_resident_json_request_error,
    )
    from core.resident_identity import ResidentRequestError

    monkeypatch.setenv(RESIDENT_HTTP_BOUNDARY_ENV, "1")

    class _KeepAliveHandler:
        def __init__(self) -> None:
            self.headers: object = {}
            self._headers_already_sent = False
            self._response_status: int | None = None
            self.sent: list[tuple[int, dict[str, object]]] = []

        def _send(self, status: int, body: dict[str, object]) -> None:
            self.sent.append((status, body))

    handler = _KeepAliveHandler()
    lease1 = _LeaseSpy()
    lease2 = _LeaseSpy()
    exc = ResidentRequestError(400, "bad_input", "nope")

    assert handle_resident_json_request_error(handler, lease1, exc) is True
    assert lease1.total_terminals == 1

    handler.headers = {}
    assert handle_resident_json_request_error(handler, lease2, exc) is True
    assert lease2.total_terminals == 1

    handler.headers = {}
    assert handle_resident_json_request_error(handler, lease2, exc) is True
    assert lease2.total_terminals == 1
    assert len(handler.sent) == 3


def test_handle_post_exception_respects_default_off_for_plain_resident_error(monkeypatch) -> None:
    import pytest

    from core.http_error_boundary import (
        RESIDENT_HTTP_BOUNDARY_ENV,
        handle_post_exception,
    )
    from core.resident_identity import ResidentRequestError

    monkeypatch.setenv(RESIDENT_HTTP_BOUNDARY_ENV, "0")

    class _DummyHandler:
        def __init__(self) -> None:
            self.headers: object = {}
            self._headers_already_sent = False
            self._response_status: int | None = None
            self.sent: list[tuple[int, dict[str, object]]] = []

        def _send(self, status: int, body: dict[str, object]) -> None:
            self.sent.append((status, body))

    class _DummyHost:
        def _log(self, msg: str) -> None:
            _ = msg

    handler = _DummyHandler()
    exc = ResidentRequestError(400, "bad_input", "nope")
    with pytest.raises(ResidentRequestError) as exc_info:
        handle_post_exception(handler, _DummyHost(), exc)
    assert exc_info.value is exc
    assert handler.sent == []
