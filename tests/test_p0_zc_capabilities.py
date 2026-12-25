from io import BytesIO
from types import SimpleNamespace

import pytest

from adapters.stdio_resident_adapter import StdioResidentAdapter
from core.session_plane.capabilities import (
    DEFAULT_CAPABILITIES,
    DriverCapabilities,
    clean_home_stdio_flag_mode,
    clean_home_stdio_zc_backends,
    clean_home_stdio_zc_kinds,
    effective_capabilities,
)
from core.zc_http_barrier import emit_nonstream_headers


class HTTPRecorder:
    _review_profile = "zero-canon"
    _response_status = None
    _active_managed_turn = None

    def __init__(self):
        self.statuses = []
        self.headers = []
        self.wfile = BytesIO()

    def _telemetry_note(self, *args, **kwargs):
        return None

    def send_response(self, status):
        self.statuses.append(status)

    def send_header(self, name, value):
        self.headers.append((name, value))

    def end_headers(self):
        pass


def _emit(backend, kind, clean_home=None, tool_calls=False):
    handler = HTTPRecorder()
    out = {
        "backend_id": backend,
        "backend_kind": kind,
        "text": "Hello",
        "output": "Hello",
        "finish_reason": "stop",
    }
    if clean_home is not None:
        out["zero_canon_clean_home"] = clean_home
    if tool_calls:
        out["tool_calls"] = [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }
        ]
    result = emit_nonstream_headers(
        handler,
        16,
        (),
        ("X-Context-Pruned", None),
        out,
        backend=backend,
    )
    return result, handler


def test_effective_capabilities_lookup_and_binary_drift() -> None:
    assert effective_capabilities("agy").protocol == "agy-stream-json"
    agy = effective_capabilities("agy-stream-json")
    assert agy.nonstream_zc_kinds == ("stdio_resident", "agy")
    assert agy.clean_home_flag_mode == "require_true"
    assert effective_capabilities("unknown-driver").transport_class == "http_passthrough"
    drv = DriverCapabilities(
        "v", "drv", "stdio_resident", True, True, certified_binary_hash="sha1"
    )
    for digest, expected in (("sha2", False), ("sha1", True)):
        caps = effective_capabilities("drv", registry={"drv": drv}, runtime_binary_hash=digest)
        assert caps.supports_logical_context_reset is expected
    assert effective_capabilities("alias", registry={"alias": drv}).protocol == "drv"
    agy_reg = {"k": DEFAULT_CAPABILITIES["agy-stream-json"]}
    assert effective_capabilities("agy-stream-json", registry=agy_reg).vendor_id == "agy"


def test_clean_home_stdio_zc_backends():
    backends = clean_home_stdio_zc_backends()

    assert isinstance(backends, frozenset)
    assert backends == frozenset({"muse", "claude-p", "qoder-acp", "agy"})
    assert "opencode-resident" not in backends
    assert clean_home_stdio_zc_kinds("agy") == frozenset({"stdio_resident", "agy"})
    assert clean_home_stdio_zc_kinds("passthrough") == frozenset()
    assert clean_home_stdio_flag_mode("agy") == "require_true"
    assert clean_home_stdio_flag_mode("qoder-acp") == "reject_false"
    assert clean_home_stdio_flag_mode("muse") == "ignore"
    assert clean_home_stdio_flag_mode("claude-p") == "ignore"


@pytest.mark.parametrize(
    ("backend", "kind", "clean_home", "tool_calls", "accepted"),
    [
        ("qoder-acp", "stdio_resident", True, False, True),
        ("qoder-acp", "stdio_resident", None, False, True),
        ("qoder-acp", "stdio_resident", False, False, False),
        ("qoder-acp", "stdio_resident", True, True, False),
        ("opencode-resident", "stdio_resident", True, False, False),
        ("muse", "stdio_resident", None, False, True),
        ("claude-p", "stdio_resident", None, False, True),
        ("muse", "stdio_resident", False, False, True),
        ("muse", "stdio_resident", True, False, True),
        ("claude-p", "stdio_resident", False, False, True),
        ("claude-p", "stdio_resident", True, False, True),
        ("qoder-acp", "passthrough", True, False, False),
        ("agy", "agy", True, False, True),
        ("agy", "stdio_resident", True, False, True),
        ("agy", "agy", None, False, False),
        ("agy", "agy", False, False, False),
        ("agy", "agy", True, True, False),
        ("agy", "passthrough", True, False, False),
        ("agy", "droid", True, False, False),
    ],
)
def test_nonstream_zero_canon_http_barrier(
    backend, kind, clean_home, tool_calls, accepted
):
    result, handler = _emit(backend, kind, clean_home, tool_calls)

    assert result is accepted
    assert handler.statuses == [200 if accepted else 502]


def _env_builder(*args, **kwargs):
    raise AssertionError("Annotation must not launch or prepare a backend")


def _argv_builder(*args, **kwargs):
    raise AssertionError("Annotation must not launch or prepare a backend")


def _adapter(protocol, has_env=True, has_argv=True):
    driver = SimpleNamespace()
    if has_env:
        driver.build_zero_canon_env = _env_builder
    if has_argv:
        driver.build_zero_canon_argv = _argv_builder
    adapter = object.__new__(StdioResidentAdapter)
    adapter._protocol = protocol
    adapter._driver = driver
    return adapter


@pytest.mark.parametrize(
    ("protocol", "zero_canon", "has_env", "has_argv", "expected"),
    [
        ("qoder-acp", True, True, True, True),
        ("qoder-acp", False, True, True, False),
        ("opencode-acp", True, True, True, False),
        ("opencode-acp", False, True, True, False),
        ("qoder-acp", True, False, True, False),
        ("qoder-acp", True, True, False, False),
        ("qoder-acp", True, False, False, False),
    ],
)
@pytest.mark.parametrize("forged", [False, True])
def test_adapter_annotates_only_verified_zero_canon_turns(
    protocol, zero_canon, has_env, has_argv, expected, forged
):
    adapter = _adapter(protocol, has_env, has_argv)
    out = {"text": "Hello"}
    if forged:
        out["zero_canon_clean_home"] = True

    adapter.annotate_zero_canon_out(out, {"zero_canon": zero_canon})

    assert out["text"] == "Hello"
    if expected:
        assert out["zero_canon_clean_home"] is True
    else:
        assert "zero_canon_clean_home" not in out
