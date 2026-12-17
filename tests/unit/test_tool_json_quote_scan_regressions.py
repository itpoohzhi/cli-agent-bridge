"""L1/L2 регрессии RW-001 (Case 6 long sibling), RW-002 (restartless EOF policy), RW-003 (arguments scope)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from core.tool_block_parsing import split_merged_odd_block
from core.tool_emulation import LiveParserError, StreamNormalizer, ToolCallParser
from core.tool_json_repair import (
    ActiveBlockScanner,
    repair_unescaped_json_quotes,
    resolve_odd_quote_tool_close,
)
from core.tool_json_repair_policy import MAX_ODD_CLOSE_CANDIDATES_KEY, ToolJsonRepairPolicy
from core.tool_post_call_policy import PostCallPolicy
from core.tool_stream_buffer import recover_odd_tool_close_block

RunnerFn = Callable[[str], list[dict[str, object]]]


def _write_cfg(path: Path, payload: dict[str, object]) -> None:
    _ = path.write_text(json.dumps(payload), encoding="utf-8")


def _cmd_arg(call: dict[str, object]) -> str:
    args = call["arguments"]
    assert isinstance(args, dict)
    return str(cast("dict[str, object]", args)["command"])


def _run_parser(raw: str) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []
    parser = ToolCallParser(lambda _t: None, calls.append, strict_live=True)
    parser.configure_json_repair(True)
    parser.feed(raw)
    parser.finish()
    return calls


def _run_normalizer(raw: str) -> list[dict[str, object]]:
    norm = StreamNormalizer(strict_live=True)
    norm.configure_post_call_policy(PostCallPolicy(json_repair_enabled=True))
    norm.feed_text(raw)
    norm.finish()
    return cast("list[dict[str, object]]", norm.tool_calls)


# --- RW-001: Case 6 guard на длинных sibling-полях > max_tail_probe_chars ---


@pytest.mark.parametrize("allowed", [None, frozenset({"a", "b"})], ids=["no_schema", "with_schema"])
def test_rw001_exact_repro_5000_char_broken_sibling_fails_closed(allowed: frozenset[str] | None) -> None:
    raw = '{"a":"echo "A"", "b":"' + ("x" * 5000) + ' "B""}'
    assert repair_unescaped_json_quotes(raw, allowed_arg_keys=allowed) is None
    assert repair_unescaped_json_quotes('{"name":"bash","arguments":' + raw + "}", allowed_arg_keys=allowed) is None


@pytest.mark.parametrize(
    "sibling_len",
    [4095, 4096, 4097, 5000, 20480],
    ids=["probe_minus_1", "probe_eq", "probe_plus_1", "5000", "20kb"],
)
@pytest.mark.parametrize("allowed", [None, frozenset({"a", "b"})], ids=["no_schema", "with_schema"])
def test_rw001_parametrized_broken_sibling_lengths_around_probe_boundary(
    sibling_len: int, allowed: frozenset[str] | None
) -> None:
    policy = ToolJsonRepairPolicy(max_tail_probe_chars=4096)
    raw = '{"a":"echo "A"", "b":"' + ("x" * sibling_len) + ' "B""}'
    assert repair_unescaped_json_quotes(raw, allowed_arg_keys=allowed, policy=policy) is None


def test_rw001_cut_exactly_on_slice_boundary_and_custom_probe_cap() -> None:
    policy = ToolJsonRepairPolicy(max_tail_probe_chars=512)
    for sib_len in (511, 512, 513, 4096, 5000, 20480):
        raw = '{"a":"echo "A"", "b":"' + ("x" * sib_len) + ' "B""}'
        assert repair_unescaped_json_quotes(raw, policy=policy) is None
    # Срез приходится ровно между `"` и `B` (exc.pos == len(probe))
    exact_cut = '{"a":"echo "A"", "b":"' + ("x" * (512 - 11)) + ' "B""}'
    assert repair_unescaped_json_quotes(exact_cut, policy=policy) is None


def test_rw001_case6_budget_exhausted_fails_closed() -> None:
    tight = ToolJsonRepairPolicy(max_tail_probe_chars=256, max_verify_chars=4096, verify_budget_multiplier=1)
    seg = '", "b":"' + ("x" * 3000) + '"\n## Next\n'
    raw = '{"a":"echo "A"' + seg + seg + 'end"}'
    assert repair_unescaped_json_quotes(raw, policy=tight) is None


@pytest.mark.parametrize(
    "allowed", [None, frozenset({"command", "description"})], ids=["no_schema", "with_schema"]
)
def test_rw001_20kb_legitimate_markdown_and_long_fake_sibling_still_repair(
    allowed: frozenset[str] | None,
) -> None:
    pad = ("# markdown section line " + ("m" * 50) + "\n") * 160
    long_md_val = "v" * 5000
    cmd = (
        'echo "start"\n' + pad + '", "description": "foo"\n## Next\n'
        + '", "description": "' + long_md_val + '"\n## After\n' + pad + "echo end"
    )
    assert len(cmd) >= 20_000
    raw = '{"name":"bash","arguments":{"command":"' + cmd + '"}}'
    repaired = repair_unescaped_json_quotes(raw, allowed_arg_keys=allowed)
    assert repaired is not None
    parsed = cast("dict[str, dict[str, str]]", json.loads(repaired, strict=False))
    assert parsed["arguments"]["command"].endswith("echo end")
    assert long_md_val in parsed["arguments"]["command"]


# --- RW-002: Сквозное restartless подключение read_tool_json_repair_policy() ---


def _odd_stream_with_extra_closes(extra_blocks: int) -> str:
    head = '<tool_call>{"name":"bash","arguments":{"command":"echo "odd_val"}}</tool_call>'
    tail = "".join(
        f'\n<tool_call>{{"name":"bash","arguments":{{"command":"echo ok_{i}"}}}}</tool_call>'
        for i in range(extra_blocks)
    )
    return head + tail


@pytest.mark.parametrize("runner", [_run_parser, _run_normalizer], ids=["parser", "normalizer"])
def test_rw002_restartless_env_and_dynamic_config_toggle_odd_close_cap(
    runner: RunnerFn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.delenv(MAX_ODD_CLOSE_CANDIDATES_KEY, raising=False)
    stream_two = _odd_stream_with_extra_closes(1)  # 2 кандидата `</tool_call>`

    monkeypatch.setenv(MAX_ODD_CLOSE_CANDIDATES_KEY, "1")
    with pytest.raises(LiveParserError, match="unclosed tool_call block"):
        _ = runner(stream_two)

    monkeypatch.setenv(MAX_ODD_CLOSE_CANDIDATES_KEY, "2")
    assert [_cmd_arg(c) for c in runner(stream_two)] == ['echo "odd_val', "echo ok_0"]

    _write_cfg(cfg, {MAX_ODD_CLOSE_CANDIDATES_KEY: 1})
    with pytest.raises(LiveParserError, match="unclosed tool_call block"):
        _ = runner(stream_two)

    monkeypatch.setenv(MAX_ODD_CLOSE_CANDIDATES_KEY, "1")
    _write_cfg(cfg, {MAX_ODD_CLOSE_CANDIDATES_KEY: 2})
    assert [_cmd_arg(c) for c in runner(stream_two)] == ['echo "odd_val', "echo ok_0"]


@pytest.mark.parametrize("runner", [_run_parser, _run_normalizer], ids=["parser", "normalizer"])
def test_rw002_more_than_16_odd_close_candidates_dynamic_config_override(
    runner: RunnerFn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.delenv(MAX_ODD_CLOSE_CANDIDATES_KEY, raising=False)
    stream_18 = _odd_stream_with_extra_closes(17)  # 18 кандидатов > default 16

    with pytest.raises(LiveParserError, match="unclosed tool_call block"):
        _ = runner(stream_18)

    _write_cfg(cfg, {MAX_ODD_CLOSE_CANDIDATES_KEY: 20})
    calls = runner(stream_18)
    assert len(calls) == 18 and _cmd_arg(calls[0]) == 'echo "odd_val'


def test_rw002_split_merged_odd_block_and_zero_io_and_explicit_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.delenv(MAX_ODD_CLOSE_CANDIDATES_KEY, raising=False)

    two_odd = (
        '<tool_call>{"name":"bash","arguments":{"command":"echo "odd1"}}</tool_call>'
        '<tool_call>{"name":"bash","arguments":{"command":"echo "odd2"}}</tool_call>'
    )
    _write_cfg(cfg, {MAX_ODD_CLOSE_CANDIDATES_KEY: 1})
    with pytest.raises(LiveParserError):
        _ = _run_parser(two_odd)
    _write_cfg(cfg, {MAX_ODD_CLOSE_CANDIDATES_KEY: 2})
    assert [_cmd_arg(c) for c in _run_parser(two_odd)] == ['echo "odd1', 'echo "odd2']

    # Zero-I/O контракт resolve_odd_quote_tool_close(..., policy=None): игнорирует dynamic_config=1
    _write_cfg(cfg, {MAX_ODD_CLOSE_CANDIDATES_KEY: 1})
    raw_two = '{"a":1}</tool_call>{"b":2}</tool_call>'

    def _only_first(s: str) -> str | None:
        return s if '"a"' in s and "</tool_call>" not in s else None

    assert resolve_odd_quote_tool_close(raw_two, 0, "</tool_call>", _only_first) > 0

    allow2 = ToolJsonRepairPolicy(max_odd_close_candidates=2)
    scanner = ActiveBlockScanner(policy=allow2)
    _ = scanner.feed('{"a":"x"y"}</tool_call>}</tool_call>')
    assert scanner.recover_odd_close(_only_first) is not None
    inner_merged = '{"a":"x"y"}</tool_call><tool_call>{"b":"z"}'
    assert split_merged_odd_block(inner_merged, "<tool_call>", "</tool_call>", _only_first, policy=allow2) is not None
    assert recover_odd_tool_close_block("<tool_call>" + raw_two, "<tool_call>", "</tool_call>", _only_first, policy=allow2) is not None


# --- RW-003: Область действия allowed_arg_keys — строго уровень объекта arguments ---


def test_rw003_nested_object_does_not_absorb_sibling_under_outer_allowed_keys() -> None:
    raw = '{"payload":{"a":"x"y","b":"z"}}'
    assert repair_unescaped_json_quotes(raw, allowed_arg_keys=frozenset({"payload"})) is None
    wrapped = '{"name":"send","arguments":' + raw + "}"
    assert repair_unescaped_json_quotes(wrapped, allowed_arg_keys=frozenset({"payload"})) is None


def test_rw003_array_of_objects_inside_arguments_respects_scope() -> None:
    ambiguous = '{"name":"edit","arguments":{"path":"f.py","edits":[{"target":"x = "1"","replacement":"x = 2"}]}}'
    allowed = frozenset({"path", "edits"})
    assert repair_unescaped_json_quotes(ambiguous, allowed_arg_keys=allowed) is None

    unambiguous = '{"name":"edit","arguments":{"path":"f.py","edits":[{"target":"x = "1"","line":2}]}}'
    repaired = repair_unescaped_json_quotes(unambiguous, allowed_arg_keys=allowed)
    assert repaired is not None
    assert json.loads(repaired)["arguments"]["edits"] == [{"target": 'x = "1"', "line": 2}]


def test_rw003_numeric_nested_sibling_repairs_cleanly_without_refusal() -> None:
    raw = '{"payload":{"a":"x"y","n":42}}'
    repaired = repair_unescaped_json_quotes(raw, allowed_arg_keys=frozenset({"payload"}))
    assert repaired is not None and json.loads(repaired) == {"payload": {"a": 'x"y', "n": 42}}

    wrapped = '{"name":"send","arguments":' + raw + "}"
    repaired_w = repair_unescaped_json_quotes(wrapped, allowed_arg_keys=frozenset({"payload"}))
    assert repaired_w is not None
    assert json.loads(repaired_w)["arguments"] == {"payload": {"a": 'x"y', "n": 42}}


def test_rw003_nested_case6_fails_closed_even_with_outer_allowed_keys() -> None:
    raw = '{"payload":{"a":"x"y","b":"p"q"}}'
    assert repair_unescaped_json_quotes(raw, allowed_arg_keys=frozenset({"payload"})) is None
    assert repair_unescaped_json_quotes('{"name":"send","arguments":' + raw + "}", allowed_arg_keys=frozenset({"payload"})) is None
    arr_case6 = '{"name":"edit","arguments":{"path":"f.py","edits":[{"target":"x = "1"","replacement":"y = "2""}]}}'
    assert repair_unescaped_json_quotes(arr_case6, allowed_arg_keys=frozenset({"path", "edits"})) is None


def test_rw003_root_envelope_vs_bare_arguments_scope() -> None:
    root_broken = '{"name":"ba"sh","arguments":{"command":"ls"}}'
    assert repair_unescaped_json_quotes(root_broken, allowed_arg_keys=frozenset({"command"})) is None

    bare_args = '{"command":"echo "hi", "k": "v"","description":"run"}'
    repaired = repair_unescaped_json_quotes(bare_args, allowed_arg_keys=frozenset({"command", "description"}))
    assert repaired is not None and json.loads(repaired) == {"command": 'echo "hi", "k": "v"', "description": "run"}

    bare_with_name = '{"name":"alice "A", "k": "v"","role":"dev"}'
    repaired_name = repair_unescaped_json_quotes(bare_with_name, allowed_arg_keys=frozenset({"name", "role"}))
    assert repaired_name is not None and json.loads(repaired_name) == {"name": 'alice "A", "k": "v"', "role": "dev"}
