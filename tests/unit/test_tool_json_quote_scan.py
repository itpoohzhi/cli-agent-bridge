"""L1: тесты RTL-сканера, 20 КБ heredoc, Case 6 guard, лимитов и нечётных кавычек."""

from __future__ import annotations

import json
import time

import pytest

from core.tool_block_parsing import loads_tolerant_json
from core.tool_emulation import LiveParserError, StreamNormalizer, ToolCallParser
from core.tool_json_repair import (
    DEFAULT_MAX_QUOTE_CANDIDATES,
    repair_unescaped_json_quotes,
    resolve_odd_quote_tool_close,
)
from core.tool_json_repair_policy import ToolJsonRepairPolicy
from core.tool_post_call_policy import PostCallPolicy


def _build_large_heredoc_command(
    *, fake_count: int, snippet: str, pad_bytes: int = 20_480
) -> str:
    rows = [
        f'  item_{i} = {{"idx": "{i}", "k": "v{i}"}}' for i in range(fake_count)
    ]
    core_lines = "\n".join(
        [
            "cat <<'EOF' > /tmp/run.py",
            *rows,
            snippet,
            "EOF",
        ]
    )
    filler = "# " + ("x" * 78) + "\n"
    repeats = max(1, (pad_bytes - len(core_lines)) // len(filler) + 1)
    return core_lines + "\n" + (filler * repeats) + "echo done"


@pytest.mark.parametrize("fake_count", [5, 50, 200])
@pytest.mark.parametrize(
    "snippet",
    [
        'architect_profile="B"',
        'default_store_rel = ".todo-reminders"',
    ],
)
@pytest.mark.parametrize(
    ("cmd_first", "allowed"),
    [
        (True, frozenset({"command", "description"})),
        (False, frozenset({"command", "description"})),
        (False, None),
    ],
    ids=["cmd_first_schema", "desc_first_schema", "desc_first_no_schema"],
)
def test_20kb_heredoc_with_many_fake_closes_repairs_fast(
    fake_count: int,
    snippet: str,
    cmd_first: bool,
    allowed: frozenset[str] | None,
) -> None:
    cmd = _build_large_heredoc_command(fake_count=fake_count, snippet=snippet)
    assert len(cmd) >= 20_000
    if cmd_first:
        raw = '{"name":"bash","arguments":{"command":"' + cmd + '","description":"run large heredoc"}}'
    else:
        raw = '{"name":"bash","arguments":{"description":"run large heredoc","command":"' + cmd + '"}}'
    t0 = time.perf_counter()
    repaired = repair_unescaped_json_quotes(
        raw,
        allowed_arg_keys=allowed,
        required_arg_keys=frozenset({"command"}) if allowed else None,
    )
    elapsed = time.perf_counter() - t0
    assert repaired is not None
    assert elapsed < 1.0
    parsed = json.loads(repaired, strict=False)
    assert parsed["name"] == "bash"
    assert parsed["arguments"]["description"] == "run large heredoc"
    assert snippet in parsed["arguments"]["command"]
    assert parsed["arguments"]["command"].endswith("echo done")


def test_candidate_cap_and_explicit_max_candidates_override() -> None:
    chunk = '", "k": "v'
    raw = '{"command":"echo "x' + (chunk * 30) + '"}'
    tight = ToolJsonRepairPolicy(max_quote_candidates=20)
    assert repair_unescaped_json_quotes(raw, policy=tight) is None

    # Явный max_candidates перекрывает policy.max_quote_candidates
    simple = '{"command":"echo "x' + ('"}' * 25) + ' end"}'
    assert repair_unescaped_json_quotes(simple, policy=tight) is None
    repaired = repair_unescaped_json_quotes(simple, max_candidates=64, policy=tight)
    assert repaired is not None
    assert json.loads(repaired)["command"].endswith(" end")
    assert DEFAULT_MAX_QUOTE_CANDIDATES == 512


def test_verify_budget_exceeded_fails_closed() -> None:
    # Несколько длинных хвостов > max_tail_probe_chars исчерпывают узкий verify_budget
    tight = ToolJsonRepairPolicy(
        max_quote_candidates=64,
        max_verify_chars=4096,
        verify_budget_multiplier=1,
        max_tail_probe_chars=256,
    )
    body = ('", "k": "' + ("a" * 300)) * 20
    raw = '{"command":"echo "x' + body + '"}'
    assert repair_unescaped_json_quotes(raw, policy=tight) is None


@pytest.mark.parametrize(
    "allowed",
    [frozenset({"command", "description"}), None],
    ids=["with_schema", "no_schema"],
)
def test_case6_silent_corruption_guard_rejects_broken_sibling(
    allowed: frozenset[str] | None,
) -> None:
    flat = '{"command": "echo "hi"", "description": "run "task""}'
    nested = '{"name":"bash","arguments":' + flat + "}"
    assert repair_unescaped_json_quotes(flat, allowed_arg_keys=allowed) is None
    assert repair_unescaped_json_quotes(nested, allowed_arg_keys=allowed) is None

    # Аварийный kill-switch case6_sibling_guard_enabled=False отключает guard
    no_guard = ToolJsonRepairPolicy(case6_sibling_guard_enabled=False)
    repaired = repair_unescaped_json_quotes(
        flat, allowed_arg_keys=allowed, policy=no_guard
    )
    assert repaired is not None


@pytest.mark.parametrize(
    "allowed",
    [frozenset({"command", "description"}), None],
    ids=["with_schema", "no_schema"],
)
@pytest.mark.parametrize(
    "marker",
    [
        '", "description": "foo"\n## Sec\n',
        '", "description": "foo"\\n## Sec\\n',
        '{"command": "ls", "description": "foo"}\n## Next\n',
    ],
    ids=["raw_newline_md", "escaped_newline_md", "closed_json_snippet"],
)
def test_20kb_markdown_with_description_mention_repairs_cleanly(
    allowed: frozenset[str] | None, marker: str
) -> None:
    pad = ("# markdown section line " + ("m" * 50) + "\n") * 160
    cmd = 'echo "start"\n' + pad + marker + pad + "echo end"
    assert len(cmd) >= 20_000
    raw = '{"name":"bash","arguments":{"command":"' + cmd + '"}}'
    repaired = repair_unescaped_json_quotes(raw, allowed_arg_keys=allowed)
    assert repaired is not None
    parsed = json.loads(repaired, strict=False)
    assert parsed["arguments"]["command"].endswith("echo end")
    assert '"description": "foo"' in parsed["arguments"]["command"]


def test_long_sibling_exceeding_tail_probe_repairs_via_full_fallback() -> None:
    long_desc = "d" * 6000
    raw = (
        '{"name":"bash","arguments":{"command":"echo "hello"","description":"'
        + long_desc
        + '"}}'
    )
    repaired = repair_unescaped_json_quotes(
        raw, allowed_arg_keys=frozenset({"command", "description"})
    )
    assert repaired is not None
    parsed = json.loads(repaired)
    assert parsed["arguments"] == {"command": 'echo "hello"', "description": long_desc}


def test_20kb_odd_quote_block_eof_recovery_and_truncated_fail_closed() -> None:
    cmd = _build_large_heredoc_command(
        fake_count=10, snippet='echo "odd_unclosed_quote_here'
    )
    assert cmd.count('"') % 2 == 1
    block = (
        '<tool_call>{"name":"bash","arguments":{"description":"odd20k","command":"'
        + cmd
        + '"}}</tool_call>'
    )
    norm = StreamNormalizer(strict_live=True)
    norm.configure_post_call_policy(PostCallPolicy(json_repair_enabled=True))
    norm.feed_text(block)
    norm.finish()
    assert len(norm.tool_calls) == 1
    assert norm.tool_calls[0]["arguments"]["description"] == "odd20k"
    assert 'echo "odd_unclosed_quote_here' in norm.tool_calls[0]["arguments"]["command"]

    calls: list[dict[str, object]] = []
    parser = ToolCallParser(lambda _t: None, calls.append, strict_live=True)
    parser.configure_json_repair(True)
    parser.feed(block)
    parser.finish()
    assert calls == norm.tool_calls

    # Обрезанный на середине 20 КБ блок -> fail-closed
    truncated = block[: len(block) // 2]
    norm_bad = StreamNormalizer(strict_live=True)
    norm_bad.configure_post_call_policy(PostCallPolicy(json_repair_enabled=True))
    norm_bad.feed_text(truncated)
    with pytest.raises(LiveParserError, match="unclosed tool_call block"):
        norm_bad.finish()


def test_resolve_odd_quote_tool_close_respects_policy_cap() -> None:
    many = "".join('{"a":1}</tool_call>' for _ in range(5))
    tight = ToolJsonRepairPolicy(max_odd_close_candidates=3)
    assert resolve_odd_quote_tool_close(many, 0, "</tool_call>", lambda _s: {"ok": 1}, policy=tight) == -1
    parsed = loads_tolerant_json(
        '{"name":"bash","arguments":{"command":"echo "hi""}}',
        json_repair_enabled=True,
    )
    assert isinstance(parsed, dict)
    args = parsed["arguments"]
    assert isinstance(args, dict)
    assert args["command"] == 'echo "hi"'
