"""W15 / CLM-10: safe diagnostic fragments and stable malformed-block classes."""

import hashlib
import json

import pytest

from core.tool_block_telemetry import classify_malformed_block
from core.tool_fragment_redaction import RedactedFragment, redact_tool_fragment

_BEARER = "w15BearerCanaryZkq7P"
_SK = "sk-W15OpenAiCanaryJm84Qs"
_GHP = "ghp_W15GithubCanaryBn73Kv"
_CURL = "w15CurlCanaryRt6N"
_QUERY = "w15QueryCanaryQn9Z"
_CUSTOM = "violet meadow W15"
_UNCLOSED = "w15UnclosedCanaryXp5M"
_ORPHAN = "w15OrphanCanaryWj3S"


def _tool_block(key: str, value: str) -> str:
    body = json.dumps({"name": "run_command", "arguments": {key: value}})
    return f"<tool_call>{body}</tool_call>"


def _assert_safe(raw: str, result: RedactedFragment, canary: str, limit: int) -> None:
    assert canary in raw
    assert canary not in result.fragment
    assert 0 < len(result.fragment) <= limit
    assert result.snippet_sha8 == hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]


@pytest.mark.parametrize(
    ("raw", "canary"),
    [
        pytest.param(_tool_block("content", f"Bearer {_BEARER}"), _BEARER, id="bearer"),
        pytest.param(_tool_block("name", _SK), _SK, id="sk-argument"),
        pytest.param(f'{{"name":"{_GHP}","arguments":{{}}}}', _GHP, id="ghp-name"),
        pytest.param(
            _tool_block("command", f"curl -H 'Authorization: Bearer {_CURL}' https://example.invalid"),
            _CURL,
            id="curl-header",
        ),
        pytest.param(_tool_block("url", f"https://example.invalid/?token={_QUERY}"), _QUERY, id="url-query"),
        pytest.param(_tool_block("x_custom_field", _CUSTOM), _CUSTOM, id="custom-key"),
        pytest.param(
            f'<tool_call>{{"name":"run_command","arguments":{{"x_custom_field":"{_UNCLOSED}',
            _UNCLOSED,
            id="unclosed-string",
        ),
        pytest.param(f"orphan text [{_ORPHAN}]", _ORPHAN, id="non-json"),
    ],
)
def test_fragment_masks_canaries(raw: str, canary: str) -> None:
    default = redact_tool_fragment(raw)
    limited = redact_tool_fragment(raw, max_chars=64)
    _assert_safe(raw, default, canary, 256)
    _assert_safe(raw, limited, canary, 64)
    assert default.snippet_sha8 == redact_tool_fragment(raw).snippet_sha8 == limited.snippet_sha8


def test_fragment_preserves_diagnostic_structure() -> None:
    result = redact_tool_fragment(_tool_block("x_custom_field", _CUSTOM))
    assert result.fragment.startswith('<tool_call>{"name":"run_command","arguments":{')
    assert '"x_custom_field":' in result.fragment
    assert result.fragment.endswith("</tool_call>")
    assert _CUSTOM not in result.fragment


@pytest.mark.parametrize("well_formed", [True, False], ids=["json", "truncated-json"])
def test_long_fragment_respects_limits_and_hashes_full_input(well_formed: bool) -> None:
    canary = "w15LongCanaryDs8R"
    fields = {"content": canary, "payload": "\u00e9" * 1000}
    fields.update({f"field_{index}": "x" for index in range(32)})
    # UTF-8 byte length differs from the character length used for the rendered limit.
    body = json.dumps({"name": "run_command", "arguments": fields}, ensure_ascii=False)
    raw = body if well_formed else body.removesuffix("}}") + ',"tail":"unfinished'
    raw += " " * (3085 - len(raw.encode("utf-8")))
    assert len(raw.encode("utf-8")) == 3085

    for limit, result in ((256, redact_tool_fragment(raw)), (37, redact_tool_fragment(raw, max_chars=37))):
        _assert_safe(raw, result, canary, limit)
        assert len(result.fragment) == limit
        assert result.truncated
        assert result.original_len == len(raw)


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        ("[]", "non_object_json"),
        ("null", "non_object_json"),
        ('{"arguments":{"name":"run_command","command":"pwd"}}', "wrong_envelope_args_only"),
        ('{"arguments":{"name":"/tmp/note.txt"}}', "wrong_envelope_path_as_name"),
        ('{"path":"/tmp/note.txt","arguments":{}}', "wrong_envelope_path_as_name"),
        ('{"name":"run_command","arguments":[]}', "wrong_envelope_other"),
    ],
)
def test_classify_wrong_envelope(block: str, expected: str) -> None:
    json.loads(block)
    assert classify_malformed_block(block) == expected


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        ('{"name":"read","arguments":{"path":"first","path":"second"}}', "duplicate_key"),
        ('{"name":"read","arguments":{}}</tool>', "wrong_close_tag"),
        ('{"name":"read","arguments":{}} []', "trailing_after_json"),
        ('{"name":"read","arguments":{}', "missing_outer_brace"),
        (r'{"name":"read","arguments":{"path":"a\q"}}', "invalid_escape"),
        ('{"name":"read","arguments":{"path":"abc', "unterminated_string"),
        ('"arguments":{"path":"notes"}}', "lost_prefix"),
        ('{"name" "read"}', "other_syntax"),
    ],
)
def test_classify_legacy_syntax_error(block: str, expected: str) -> None:
    assert classify_malformed_block(block, err_pos=0) == expected
