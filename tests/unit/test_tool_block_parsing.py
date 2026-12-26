"""L1: разбор `<tool_call>`, курсор `</tool_call>`, O(1)-редактура, `read_number` и settle."""

from __future__ import annotations

import importlib.util
import json
import sys
import time
import types
from dataclasses import replace
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core import recovery_flags as rf  # noqa: E402
from core import tool_block_parsing as parsing  # noqa: E402
from core import tool_emulation as te  # noqa: E402
from core.log_redaction import redact_log_text  # noqa: E402
from core.tool_block_parsing import (  # noqa: E402
    ToolCloseCursor,
    advance_tool_close_scan,
    find_tool_close_outside_string,
    format_malformed_tool_block_log,
    loads_tolerant_json,
    recover_trailing_braces,
    repair_invalid_single_quote_escape,
)
from core.tool_block_telemetry import format_malformed_telemetry_suffix  # noqa: E402
from core.tool_tail_contract import (  # noqa: E402
    has_allowed_trailing_suffix,
    is_allowed_tail_suffix,
    parse_object_with_allowed_tail,
    strip_allowed_trailing_noise,
)
from core.tool_turn_settle_policy import (  # noqa: E402
    ToolTurnSettleConfig,
    ToolTurnSettleState,
    evaluate_tool_turn_settle,
)


def _load_muse_tool_parser() -> types.ModuleType:
    path = _ROOT / "bridges" / "muse-bridge" / "muse_runtime" / "tool_parser.py"
    spec = importlib.util.spec_from_file_location("muse_runtime_tool_parser_l1", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["muse_runtime_tool_parser_l1"] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_agy_server() -> types.ModuleType:
    name = "agy_bridge_server_l1"
    if name in sys.modules:
        return sys.modules[name]
    path = _ROOT / "bridges" / "agy-bridge" / "server.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_repair_invalid_single_quote_escape_handles_slashes_and_outside_strings() -> None:
    raw = r"""{"a":"it\'s \"ok\"","b":"keep \\'here\\'","c":"odd \\\'fix\\\'"}"""
    repaired = repair_invalid_single_quote_escape(raw)
    assert repaired == r"""{"a":"it's \"ok\"","b":"keep \\'here\\'","c":"odd \\'fix\\'"}"""
    assert json.loads(repaired) == {"a": 'it\'s "ok"', "b": r"keep \'here\'", "c": r"odd \'fix\'"}
    outside = r"""prefix \'outside\' {"k":"in\'"}"""
    assert repair_invalid_single_quote_escape(outside) == r"""prefix \'outside\' {"k":"in'"}"""
    raw_eof = r'{"a":"x\'","b":"' + "\\"
    assert repair_invalid_single_quote_escape(raw_eof) == '{"a":"x\'","b":"' + "\\"


def test_trailing_comma_removal_is_string_aware() -> None:
    payload = r'{"cmd": "echo \"[1,]\" {a,}", "arr": [1, 2, ], "nested": {"x": 1, }, }'
    parsed = loads_tolerant_json(payload)
    assert isinstance(parsed, dict)
    assert parsed["cmd"] == 'echo "[1,]" {a,}'
    assert parsed == {
        "cmd": 'echo "[1,]" {a,}',
        "arr": [1, 2],
        "nested": {"x": 1},
    }


def test_recover_trailing_braces_boundaries() -> None:
    assert recover_trailing_braces('  {"name": "bash"} }} \n') == {"name": "bash"}
    assert recover_trailing_braces('{"name": "bash"}') is None
    assert recover_trailing_braces('{"a": 1}}}}', max_extra_braces=2) is None
    assert recover_trailing_braces("[1, 2]}}") is None
    assert recover_trailing_braces('{"a": 1}} trailing') is None


def test_loads_tolerant_json_order_and_errors() -> None:
    strict_src = '{"literal": "a,}"}'
    assert loads_tolerant_json(strict_src) == {"literal": "a,}"}

    repaired_only = r'''{"cmd":"echo \'ok\'"}'''
    assert loads_tolerant_json(repaired_only) == {"cmd": "echo 'ok'"}

    combined = r'''{"name":"bash","args":{"cmd":"echo \'hi\'",},}}}'''
    assert loads_tolerant_json(combined) == {"name": "bash", "args": {"cmd": "echo 'hi'"}}

    with pytest.raises(ValueError):
        _ = loads_tolerant_json('{"broken":')

    with pytest.raises(ValueError):
        _ = loads_tolerant_json('{"a": 1}}}}}}}}}}}}}}}}}}')

    with pytest.raises(ValueError, match="nested too deeply"):
        _ = loads_tolerant_json("[" * 60000 + "]" * 60000)


_CALL = '{"name":"read","arguments":{"path":"x"}}'


@pytest.mark.parametrize("tail,kind,default_suffix_allowed", [
    ("]", "trailing_bracket", False),
    ("]}", "trailing_bracket_brace", True),
])
def test_exact_bracket_tail_requires_repair_and_resilience(
    tail: str, kind: str, default_suffix_allowed: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = " \t" + tail + "\r\n"
    raw = _CALL + suffix
    assert is_allowed_tail_suffix(suffix) == (False, "disallowed_tail")
    assert is_allowed_tail_suffix(suffix, allow_bracket_tail=False) == (False, "disallowed_tail")
    assert is_allowed_tail_suffix(suffix, allow_bracket_tail=True) == (True, kind)
    assert has_allowed_trailing_suffix(raw) is default_suffix_allowed
    assert has_allowed_trailing_suffix(raw, allow_bracket_tail=False) is default_suffix_allowed
    assert has_allowed_trailing_suffix(raw, allow_bracket_tail=True)
    assert strip_allowed_trailing_noise(raw) is None
    assert strip_allowed_trailing_noise(raw, allow_bracket_tail=False) is None
    assert strip_allowed_trailing_noise(raw, allow_bracket_tail=True) == _CALL
    monkeypatch.delenv("BRIDGE_TOOL_RESILIENCE_MODE", raising=False)
    assert loads_tolerant_json(raw, json_repair_enabled=True) == json.loads(_CALL)
    assert recover_trailing_braces(raw) is None
    with pytest.raises(ValueError):
        loads_tolerant_json(raw, json_repair_enabled=False)
    monkeypatch.setenv("BRIDGE_TOOL_RESILIENCE_MODE", "off")
    with pytest.raises(ValueError):
        loads_tolerant_json(raw, json_repair_enabled=True)


@pytest.mark.parametrize("raw", [
    '{"name":"read","arguments":{"paths":["a"]}',
    'text {"a":[1]}',
    _CALL + "]}",
    '{"items":[{}]}',
])
def test_bracket_brace_ending_matches_base_suffix_precheck(raw: str) -> None:
    assert has_allowed_trailing_suffix(raw)
    assert has_allowed_trailing_suffix(raw, allow_bracket_tail=False)


def test_bracket_brace_tail_is_rejected_by_default() -> None:
    raw = _CALL + "]}"
    assert strip_allowed_trailing_noise(raw) is None
    assert strip_allowed_trailing_noise(raw, allow_bracket_tail=False) is None
    assert not parse_object_with_allowed_tail(raw).ok
    assert not parse_object_with_allowed_tail(raw, allow_bracket_tail=False).ok


@pytest.mark.parametrize("tail", ["]", "]}"])
@pytest.mark.parametrize("repair", [False, True])
@pytest.mark.parametrize("body", [
    '{"arguments":{}}', '{"name":" ","arguments":{}}', '{"name":"read"}',
    '{"name":"read","arguments":{"x":1,"x":2}}', _CALL[:-1] + ",}",
    r'{"name":"read","arguments":{"path":"bad\q"}}',
    '{"name":"read","arguments":{"path":"a\nb"}}',
])
def test_bracket_tail_requires_intact_named_envelope(body: str, tail: str, repair: bool) -> None:
    with pytest.raises(ValueError):
        loads_tolerant_json(body + tail, json_repair_enabled=repair)


@pytest.mark.parametrize("tail", ["]]", "] }", "]}}", "]>", "] prose", "],", ",]"])
def test_bracket_tail_cannot_be_combined(tail: str) -> None:
    assert is_allowed_tail_suffix(tail) == (False, "disallowed_tail")
    assert is_allowed_tail_suffix(tail, allow_bracket_tail=True) == (False, "disallowed_tail")
    assert strip_allowed_trailing_noise(_CALL + tail) is None
    assert strip_allowed_trailing_noise(_CALL + tail, allow_bracket_tail=True) is None
    with pytest.raises(ValueError):
        loads_tolerant_json(_CALL + tail, json_repair_enabled=True)


def test_bracket_ending_inside_json_object_is_not_trailing_noise() -> None:
    raw = '{"items":[{}]}'
    assert has_allowed_trailing_suffix(raw)
    assert has_allowed_trailing_suffix(raw, allow_bracket_tail=True)
    assert strip_allowed_trailing_noise(raw, allow_bracket_tail=True) is None


@pytest.mark.parametrize("path", ["x", r"bad\q"])
def test_outer_brace_repair_checks_candidate(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = '{"name":"read","arguments":{"path":"' + path + '"}'
    expected = {"name": "read", "arguments": {"path": path}}
    with pytest.raises(ValueError):
        loads_tolerant_json(raw, json_repair_enabled=False)
    candidates: list[str] = []
    original = parsing._try_candidate

    def observe(candidate: str, **kwargs: bool) -> tuple[bool, object]:
        candidates.append(candidate)
        return original(candidate, **kwargs)

    monkeypatch.setattr(parsing, "_try_candidate", observe)
    assert loads_tolerant_json(raw, json_repair_enabled=True) == expected
    assert candidates[-1] == json.dumps(expected, separators=(",", ":"))


@pytest.mark.parametrize("raw", [
    '{"arguments":{}} noise',
    '{"name":"  ","arguments":{}',
    _CALL + " trailing prose",
    _CALL + " Note: done.",
    _CALL + " trailing prose }",
])
@pytest.mark.parametrize("repair", [False, True])
def test_fallback_refuses_missing_name_and_inline_prose(raw: str, repair: bool) -> None:
    with pytest.raises(ValueError):
        loads_tolerant_json(raw, json_repair_enabled=repair)


@pytest.mark.parametrize("repair", [False, True])
@pytest.mark.parametrize("raw", [
    pytest.param('{"arguments":{"path":"x"}}', id="args-only"),
    pytest.param('{"name":"read","arguments":{"path":"x}}', id="truncated-string"),
    pytest.param('{"name":"read","arguments":{"opts":{}', id="two-missing-braces"),
    pytest.param('{"name":"read","name":"write","arguments":{}', id="duplicate-key"),
    pytest.param(_CALL + "," + _CALL, id="two-calls"),
    pytest.param("Please read the file.", id="prose"),
    pytest.param(_CALL + "\n\nNote: see {here}.", id="object-prose-brace"),
])
def test_repair_never_emits_ambiguous_call(raw: str, repair: bool) -> None:
    calls: list[object] = []
    parser = te.ToolCallParser(lambda _: None, calls.append, strict_live=True)
    parser.configure_json_repair(repair)
    with pytest.raises(te.LiveParserError):
        parser.feed("<tool_call>" + raw + "</tool_call>")
        parser.finish()
    assert not calls


@pytest.mark.parametrize("raw,code,pos", [
    ('{"SECRET_CANARY_TOKEN_987654":1,"SECRET_CANARY_TOKEN_987654":2}', "duplicate_key", -1),
    (r'"\q"', "invalid_escape", 1),
    ('"unfinished', "unterminated_string", 0),
    ('{}]}', "extra_data", 2),
    ('{"x":1', "expecting_delimiter", 6),
    ('{"x":', "expecting_value", 5),
    ('{oops', "other_json_error", 1),
    ("[" * 60000 + "]" * 60000, "recursion_error", -1),
    ('{"arguments":{}}', "none", -1),
])
def test_safe_json_diagnostic_codes(raw: str, code: str, pos: int) -> None:
    suffix = format_malformed_telemetry_suffix(raw)
    assert "SECRET_CANARY_TOKEN_987654" not in suffix
    fields = dict(part.split("=", 1) for part in suffix.split())
    assert fields["json_err"] == code
    assert fields["err_pos"] == str(pos)


@pytest.mark.parametrize("control,expected", [
    ("", "false"), (r"\n", "false"), ("\n", "true"), ("\t", "true"), ("\x01", "true"),
])
def test_safe_diagnostics_ignore_escaped_string_brackets(control: str, expected: str) -> None:
    raw = r'{"arguments":[{"x":"SECRET_CANARY_TOKEN_987654\"}]]' + control + r'\\"}' + "\r\n\t"
    suffix = format_malformed_telemetry_suffix(raw)
    assert "SECRET_CANARY_TOKEN_987654" not in suffix and "arguments" not in suffix
    fields = dict(part.split("=", 1) for part in suffix.split())
    assert (fields["brace_bal"], fields["bracket_bal"], fields["has_ctrl"]) == ("1", "1", expected)


@pytest.mark.parametrize("raw", ["\f{}", "{}\x1c", '{"x":"abc\n'])
def test_diagnostics_detect_controls_at_block_edges(raw: str) -> None:
    assert "has_ctrl=true" in format_malformed_telemetry_suffix(raw)


def test_redacted_log_carries_final_error_fields() -> None:
    raw = _CALL + "]}"
    log = format_malformed_tool_block_log(raw, redact_fn=lambda _: "***")
    assert f"json_err=extra_data err_pos={len(_CALL)}" in log
    assert "brace_bal=-1 bracket_bal=-1 has_ctrl=false" in log
    assert "arguments" not in log


def test_tool_close_cursor_chunk_invariance_reset_and_linear_time() -> None:
    payload = '{"q":"a \\"x\\" </tool_call> \\\\\\" </tool_call> ok"}</tool_call>rest'
    expected = find_tool_close_outside_string(payload)
    assert expected == payload.rindex("</tool_call>")
    assert find_tool_close_outside_string('{"q":"\\\\"}</tool_call>') == 10

    for step in (1, 3, 7):
        cur = ToolCloseCursor()
        buf = ""
        found = -1
        for i in range(0, len(payload), step):
            buf += payload[i : i + step]
            found = cur.find_close(buf, start=0)
            if found != -1:
                break
        assert found == expected

    cur = ToolCloseCursor(close_tag="</custom>")
    assert advance_tool_close_scan(cur, '{"x":"</custom>"}</cust', start=0) == -1
    assert advance_tool_close_scan(cur, '{"x":"</custom>"}</custom>', start=0) == 17
    assert advance_tool_close_scan(cur, "ok</custom>", start=0) == 2  # shrink resets cursor

    big = '{"cmd":"' + ("a" * (2 * 1024 * 1024)) + '"}</tool_call>'
    big_cur = ToolCloseCursor()
    t0 = time.perf_counter()
    hit = -1
    for end in range(4096, len(big) + 4096, 4096):
        hit = big_cur.find_close(big[:end], start=0)
        if hit != -1:
            break
    assert hit == len(big) - len("</tool_call>")
    assert time.perf_counter() - t0 < 2.0


def test_format_malformed_tool_block_log_10mib_and_edge_straddle_redaction() -> None:
    pad = "x" * (5 * 1024 * 1024)
    straddle_tok = "tok_edge_secret_998877"
    secret_mid = "sk-proj-edge_secret_alpha_123456"
    raw = (
        f'{pad}{{"api_key":"{secret_mid}","hdr":"Authorization: Bearer {straddle_tok}",'
        + '"x":"1234567890","bad":\'oops}'
        + pad
    )
    err_pos = raw.index(":'oops")
    seen: list[str] = []

    def spy_redact(chunk: str) -> str:
        seen.append(chunk)
        return redact_log_text(chunk)

    t0 = time.perf_counter()
    out = format_malformed_tool_block_log(
        raw, err_pos=err_pos, window_chars=40, redact_margin_chars=256, redact_fn=spy_redact
    )
    assert time.perf_counter() - t0 < 0.5
    assert out.startswith("malformed tool_call block raw=")
    assert ":'oops" in out
    assert straddle_tok not in out
    assert secret_mid not in out
    assert seen and all(chunk in raw and len(chunk) <= 2 * (40 + 256) for chunk in seen)


def test_format_malformed_tool_block_log_err_pos_inside_jwt_zero_leakage() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyMTIzIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6y"
    raw = f'{{"auth":"Bearer {jwt}","k":"sk-proj-inside_token_999999"}}'
    err_pos = raw.index("eyJzdWI")
    out = format_malformed_tool_block_log(
        raw, err_pos=err_pos, window_chars=32, redact_margin_chars=256, redact_fn=redact_log_text
    )
    assert out.startswith("malformed tool_call block raw=")
    assert "***" in out
    assert "eyJ" not in out
    assert "SflKxw" not in out
    assert "sk-proj" not in out


def test_diagnostic_window_config_and_read_number_bool_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "dynamic_config.json"
    monkeypatch.setenv(rf.CONFIG_PATH_ENV, str(cfg))
    monkeypatch.delenv(rf.DIAGNOSTIC_WINDOW_ENV, raising=False)
    monkeypatch.delenv(rf.DIAGNOSTIC_MARGIN_ENV, raising=False)

    assert rf.read_diagnostic_window_chars() == 120
    assert rf.read_diagnostic_redact_margin_chars() == 2048

    _ = cfg.write_text(json.dumps({"N": True, rf.DIAGNOSTIC_WINDOW_ENV: 64}), encoding="utf-8")
    assert rf.read_number("N", 7.0, (0.0, 10.0), {}, {"N": True}) == 7.0
    assert rf.read_number("N", 7.0, (0.0, 10.0), {}, {"N": False}) == 7.0
    assert rf.read_number("N", 7.0, (0.0, 10.0), {}, {"N": None}) == 7.0
    assert rf.read_number("N", 7.0, (0.0, 10.0), {}, {"N": "4.5"}) == 4.5
    assert rf.read_diagnostic_window_chars() == 64

    monkeypatch.setenv(rf.DIAGNOSTIC_WINDOW_ENV, "256")
    monkeypatch.setenv(rf.DIAGNOSTIC_MARGIN_ENV, "512")
    assert rf.read_diagnostic_window_chars() == 256
    assert rf.read_diagnostic_redact_margin_chars() == 512

    monkeypatch.setenv(rf.DIAGNOSTIC_WINDOW_ENV, "16")
    assert rf.read_diagnostic_window_chars() == 64


def test_muse_bridge_reexports_match_core_domain() -> None:
    muse_tp = _load_muse_tool_parser()
    assert te.__dict__["_loads_tolerant"] is loads_tolerant_json
    assert te.__dict__["_recover_trailing_braces"] is recover_trailing_braces
    assert te.__dict__["_find_tool_close_outside_string"] is find_tool_close_outside_string
    assert muse_tp.__dict__["_loads_tolerant"] is loads_tolerant_json
    assert muse_tp.__dict__["_recover_trailing_braces"] is recover_trailing_braces


def test_tool_turn_settle_post_call_suppressed_clean_complete() -> None:
    cfg = ToolTurnSettleConfig(settle_timeout_s=5.0, stall_timeout_s=30.0, eof_grace_s=1.5)
    base = ToolTurnSettleState(
        now=107.0,
        has_error=False,
        has_open_tool_call=False,
        has_calls=True,
        last_open_chunk_ts=100.0,
        last_chunk_ts=100.0,
        calls_closed_ts=100.0,
        proc_exited=False,
        result_received=False,
        post_call_suppressed=True,
    )
    clean = evaluate_tool_turn_settle(base, cfg)
    assert clean.action == "clean_complete"
    assert clean.should_stop is True
    assert clean.tool_turn_stop is False
    assert clean.tool_turn_clean_eof is True

    forced = evaluate_tool_turn_settle(replace(base, post_call_suppressed=False), cfg)
    assert forced.action == "forced_stop"
    assert forced.should_stop is True
    assert forced.tool_turn_stop is True
    assert forced.tool_turn_clean_eof is False


def test_agy_tool_turn_cutoff_and_error_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    srv = _load_agy_server()
    # _ToolTurn берёт готовый снимок, созданный при импорте сервера.
    flags = srv.AgyFlagSnapshotStore(env={rf.POST_CALL_CUTOFF_FLAG_ENV: "1"})
    monkeypatch.setattr(srv, "_GUARD_FLAGS_STORE", flags)
    monkeypatch.setattr(srv, "_log", lambda *_a, **_kw: None)
    tools = [{"type": "function", "function": {"name": "bash", "parameters": {"type": "object"}}}]
    seen_calls: list[dict[str, object]] = []
    turn = srv._ToolTurn(tools, lambda _s: True, lambda _s: True, lambda cs: seen_calls.extend(cs) is None)
    assert turn.feed('<tool_call>{"name":"bash","arguments":{"cmd":"ok"}}</tool_call></tool_call>') is True
    assert turn.ok is True and turn.error == "" and len(seen_calls) == 1
    assert turn._normalizer.post_call_suppressed is True
    assert turn.feed("x" * (turn._max_bytes + 16)) is True
    assert turn.error == ""
    stale_ts = time.monotonic() - (turn._settle_cfg.settle_timeout_s + turn._settle_cfg.eof_grace_s + 2.0)
    turn._calls_closed_ts = turn._last_chunk_ts = stale_ts
    dec = turn.settle_decision()
    assert dec.action == "clean_complete" and dec.tool_turn_clean_eof is True

    turn2 = srv._ToolTurn(tools, lambda _s: True, lambda _s: True, lambda _cs: True)

    def _boom() -> None:
        raise te.LiveParserError("")

    turn2._run_normalizer(_boom, "feed")
    assert turn2.error == "LiveParserError"
    assert turn2.feed("x" * (turn2._max_bytes + 16)) is True
    assert turn2.error == "LiveParserError"
