"""L1 golden corpus for the first-progress timeout header contract."""

from __future__ import annotations

import pytest

from core.first_progress_header import (
    FIRST_PROGRESS_HARD_CEILING_S,
    FIRST_PROGRESS_HEADER_NAME,
    MAX_HEADER_LEN_CHARS,
    HeaderInput,
    HeaderParseResult,
    InvalidFirstProgressHeaderError,
    parse_first_progress_header,
)

_ERROR_MESSAGE = "invalid X-Bridge-First-Progress-Timeout-S"

_INVALID_CORPUS: list[tuple[str, float | None]] = [
    ("0", None),
    ("-1", None),
    ("", None),
    ("NaN", None),
    ("Infinity", None),
    ("inf", None),
    ("1201", None),
    ("901", 900.0),
    ("240,240", None),
    ("2.4e2", None),
    (" 240 ", None),
    ("+240", None),
    ("1" * 17, None),
]


def _headers(raw: str, name: str = FIRST_PROGRESS_HEADER_NAME) -> list[tuple[str, str]]:
    return [(name, raw)]


def test_pinned_constants() -> None:
    assert FIRST_PROGRESS_HEADER_NAME == "X-Bridge-First-Progress-Timeout-S"
    assert FIRST_PROGRESS_HARD_CEILING_S == 1200.0
    assert MAX_HEADER_LEN_CHARS == 16


@pytest.mark.parametrize(
    "headers",
    [
        [],
        {},
        [("Content-Type", "application/json")],
        [("x-bridge-progress-timeout-s", "240")],
        {"X-Bridge-Progress-Timeout-S": "240"},
    ],
)
def test_absent_header_is_not_present(headers: HeaderInput) -> None:
    result = parse_first_progress_header(headers, resolved_safety_cap_s=900.0)
    assert result == HeaderParseResult(present=False, value_s=None)
    assert result.present is False
    assert result.value_s is None


def test_integer_seconds_are_accepted() -> None:
    result = parse_first_progress_header(_headers("240"), resolved_safety_cap_s=900.0)
    assert result == HeaderParseResult(present=True, value_s=240.0)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("56.5", 56.5), ("0.5", 0.5), ("240.25", 240.25)],
)
def test_fractional_seconds_are_preserved(raw: str, expected: float) -> None:
    result = parse_first_progress_header(_headers(raw))
    assert result.present is True
    assert result.value_s == expected


def test_value_is_not_rounded_to_int() -> None:
    result = parse_first_progress_header(_headers("56.5"))
    assert result.value_s == 56.5
    assert result.value_s != 56.0


@pytest.mark.parametrize(
    "name",
    [
        "X-Bridge-First-Progress-Timeout-S",
        "x-bridge-first-progress-timeout-s",
        "X-BRIDGE-FIRST-PROGRESS-TIMEOUT-S",
        "x-Bridge-First-Progress-Timeout-s",
    ],
)
def test_header_name_lookup_is_case_insensitive(name: str) -> None:
    result = parse_first_progress_header(_headers("240", name), resolved_safety_cap_s=900.0)
    assert result == HeaderParseResult(present=True, value_s=240.0)


@pytest.mark.parametrize(
    ("raw", "cap", "expected"),
    [
        ("1200", 1500.0, 1200.0),
        ("900", 900.0, 900.0),
        ("1200", None, 1200.0),
        ("1200.0", 1200.0, 1200.0),
    ],
)
def test_ceiling_boundaries_are_accepted(
    raw: str,
    cap: float | None,
    expected: float,
) -> None:
    result = parse_first_progress_header(_headers(raw), resolved_safety_cap_s=cap)
    assert result == HeaderParseResult(present=True, value_s=expected)


def test_max_length_value_is_accepted() -> None:
    raw = "1200." + "0" * (MAX_HEADER_LEN_CHARS - 5)
    assert len(raw) == MAX_HEADER_LEN_CHARS
    result = parse_first_progress_header(_headers(raw))
    assert result.value_s == 1200.0


def test_mapping_input_is_supported() -> None:
    headers = {FIRST_PROGRESS_HEADER_NAME.lower(): "120"}
    result = parse_first_progress_header(headers)
    assert result == HeaderParseResult(present=True, value_s=120.0)


def test_result_has_value_semantics() -> None:
    assert HeaderParseResult(present=True, value_s=1.0) == HeaderParseResult(
        present=True,
        value_s=1.0,
    )


@pytest.mark.parametrize(("raw", "cap"), _INVALID_CORPUS)
def test_invalid_values_are_rejected(raw: str, cap: float | None) -> None:
    with pytest.raises(InvalidFirstProgressHeaderError):
        parse_first_progress_header(_headers(raw), resolved_safety_cap_s=cap)


@pytest.mark.parametrize(("raw", "cap"), _INVALID_CORPUS)
def test_error_message_never_echoes_raw_value(raw: str, cap: float | None) -> None:
    with pytest.raises(InvalidFirstProgressHeaderError) as excinfo:
        parse_first_progress_header(_headers(raw), resolved_safety_cap_s=cap)
    message = str(excinfo.value)
    assert message == _ERROR_MESSAGE
    assert not any(char.isdigit() for char in message)
    if raw:
        assert raw not in message


@pytest.mark.parametrize(
    "headers",
    [
        [
            (FIRST_PROGRESS_HEADER_NAME, "240"),
            (FIRST_PROGRESS_HEADER_NAME.lower(), "240"),
        ],
        [
            (FIRST_PROGRESS_HEADER_NAME, "240"),
            (FIRST_PROGRESS_HEADER_NAME.lower(), "300"),
        ],
        [
            (FIRST_PROGRESS_HEADER_NAME.upper(), "240"),
            (FIRST_PROGRESS_HEADER_NAME.lower(), "240"),
        ],
        {
            FIRST_PROGRESS_HEADER_NAME: "240",
            FIRST_PROGRESS_HEADER_NAME.lower(): "240",
        },
    ],
)
def test_duplicate_headers_are_rejected(headers: HeaderInput) -> None:
    with pytest.raises(InvalidFirstProgressHeaderError):
        parse_first_progress_header(headers, resolved_safety_cap_s=900.0)


def test_error_is_value_error_subclass() -> None:
    assert issubclass(InvalidFirstProgressHeaderError, ValueError)
    with pytest.raises(ValueError):
        parse_first_progress_header(_headers("0"))


@pytest.mark.parametrize("cap", [0.0, -1.0, float("nan"), float("inf")])
def test_unusable_cap_falls_back_to_hard_ceiling(cap: float) -> None:
    accepted = parse_first_progress_header(
        _headers("1200"),
        resolved_safety_cap_s=cap,
    )
    assert accepted.value_s == FIRST_PROGRESS_HARD_CEILING_S
    with pytest.raises(InvalidFirstProgressHeaderError):
        parse_first_progress_header(_headers("1201"), resolved_safety_cap_s=cap)
