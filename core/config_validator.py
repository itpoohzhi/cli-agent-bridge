from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

IGNORED_ANNOTATION_KEYWORDS: Final[frozenset[str]] = frozenset({"$id", "$schema", "default", "description", "title"})
VALIDATED_KEYWORDS: Final[frozenset[str]] = frozenset({"additionalProperties", "const", "enum", "exclusiveMinimum", "items", "maximum", "minItems", "minLength", "minimum", "pattern", "properties", "required", "type"})
SUPPORTED_KEYWORDS: Final[frozenset[str]] = IGNORED_ANNOTATION_KEYWORDS | VALIDATED_KEYWORDS
FORBIDDEN_KEYWORDS: Final[frozenset[str]] = frozenset({"$ref", "$defs", "allOf", "anyOf", "oneOf", "not", "format", "$comment", "patternProperties"})
MAX_DOC_BYTES: Final[int] = 65536


class SchemaUnsupportedKeywordError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Violation:
    path: str
    keyword: str
    message: str


def check_schema_keywords(schema: Mapping[str, Any], path: str = "$") -> list[Violation]:
    violations = [
        Violation(path, key, f"unsupported schema keyword: {key}")
        for key in schema
        if key not in SUPPORTED_KEYWORDS
    ]
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        for name, child in properties.items():
            if isinstance(child, Mapping):
                child_path = f"{path}.properties.{name}"
                violations.extend(check_schema_keywords(child, child_path))
    for keyword in ("items", "additionalProperties"):
        child = schema.get(keyword)
        if isinstance(child, Mapping):
            violations.extend(check_schema_keywords(child, f"{path}.{keyword}"))
    return violations


def assert_supported_schema(schema: Mapping[str, Any]) -> None:
    violations = check_schema_keywords(schema)
    if violations:
        issue = violations[0]
        raise SchemaUnsupportedKeywordError(
            f"{issue.path}: unsupported schema keyword {issue.keyword!r}"
        )


def _group_spans(pattern: str) -> list[tuple[int, str]]:
    stack: list[int] = []
    spans: list[tuple[int, str]] = []
    escaped = False
    in_class = False
    for index, char in enumerate(pattern):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == "[" and not in_class:
            in_class = True
            continue
        if char == "]" and in_class:
            in_class = False
            continue
        if in_class:
            continue
        if char == "(":
            stack.append(index)
        elif char == ")" and stack:
            start = stack.pop()
            spans.append((index, pattern[start + 1:index]))
    return spans


def _has_quantifier(text: str) -> bool:
    escaped = False
    in_class = False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == "[" and not in_class:
            in_class = True
            continue
        if char == "]" and in_class:
            in_class = False
            continue
        if in_class:
            continue
        if char in "+*":
            return True
        if char == "{" and re.match(r"\{\d+(?:,\d*)?\}", text[index:]):
            return True
    return False


def _ambiguous_alternation(body: str) -> bool:
    alternatives = body.split("|")
    for left in alternatives:
        for right in alternatives:
            if left and right and left != right:
                if left.startswith(right) or right.startswith(left):
                    return True
    return False


def check_regex_redos(pattern: str) -> str | None:
    for close, body in _group_spans(pattern):
        outer = pattern[close + 1:]
        if not re.match(r"(?:[+*]|\{\d+(?:,\d*)?\})", outer):
            continue
        if _has_quantifier(body):
            return "nested quantifiers can cause catastrophic backtracking"
        if _ambiguous_alternation(body):
            return "ambiguous prefix alternation under a quantifier"
    return None


def _matches_type(doc: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(doc, Mapping)
    if expected == "array":
        return isinstance(doc, list)
    if expected == "string":
        return isinstance(doc, str)
    if expected == "integer":
        return isinstance(doc, int) and not isinstance(doc, bool)
    if expected == "number":
        return isinstance(doc, (int, float)) and not isinstance(doc, bool)
    if expected == "boolean":
        return isinstance(doc, bool)
    if expected == "null":
        return doc is None
    return False


def _validate_string(doc: str, schema: Mapping[str, Any], path: str) -> list[Violation]:
    violations: list[Violation] = []
    if "minLength" in schema and len(doc) < schema["minLength"]:
        violations.append(Violation(path, "minLength", "string is too short"))
    if "pattern" in schema:
        try:
            matched = re.search(schema["pattern"], doc) is not None
        except re.error as exc:
            violations.append(Violation(path, "pattern", f"invalid regex: {exc}"))
        else:
            if not matched:
                violations.append(Violation(path, "pattern", "string does not match pattern"))
    return violations


def _validate_number(doc: int | float, schema: Mapping[str, Any], path: str) -> list[Violation]:
    violations: list[Violation] = []
    checks = (
        ("minimum", lambda limit: doc < limit, "number is below minimum"),
        ("maximum", lambda limit: doc > limit, "number is above maximum"),
        ("exclusiveMinimum", lambda limit: doc <= limit, "number is not above exclusiveMinimum"),
    )
    for keyword, failed, message in checks:
        if keyword in schema and failed(schema[keyword]):
            violations.append(Violation(path, keyword, message))
    return violations


def _validate_array(doc: list[Any], schema: Mapping[str, Any], path: str) -> list[Violation]:
    violations: list[Violation] = []
    if "minItems" in schema and len(doc) < schema["minItems"]:
        violations.append(Violation(path, "minItems", "array has too few items"))
    item_schema = schema.get("items")
    if isinstance(item_schema, Mapping):
        for index, item in enumerate(doc):
            violations.extend(validate(item, item_schema, f"{path}[{index}]"))
    return violations


def _validate_object(doc: Mapping[str, Any], schema: Mapping[str, Any], path: str) -> list[Violation]:
    violations: list[Violation] = []
    for name in schema.get("required", ()):
        if name not in doc:
            violations.append(Violation(path, "required", f"missing required property: {name}"))
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        for name, child in properties.items():
            if name in doc and isinstance(child, Mapping):
                violations.extend(validate(doc[name], child, f"{path}.{name}"))
    names = set(properties) if isinstance(properties, Mapping) else set()
    extras = [name for name in doc if name not in names]
    additional = schema.get("additionalProperties", True)
    if additional is False:
        for name in extras:
            violations.append(Violation(f"{path}.{name}", "additionalProperties", "additional property is not allowed"))
    elif isinstance(additional, Mapping):
        for name in extras:
            violations.extend(validate(doc[name], additional, f"{path}.{name}"))
    return violations


def validate(doc: Any, schema: Mapping[str, Any], path: str = "$") -> list[Violation]:
    assert_supported_schema(schema)
    violations: list[Violation] = []
    if "const" in schema and doc != schema["const"]:
        violations.append(Violation(path, "const", "value does not equal const"))
    if "enum" in schema and doc not in schema["enum"]:
        violations.append(Violation(path, "enum", "value is not in enum"))
    expected = schema.get("type")
    if expected is not None:
        kinds = [expected] if isinstance(expected, str) else expected
        if not any(_matches_type(doc, kind) for kind in kinds):
            violations.append(Violation(path, "type", f"expected type {expected!r}"))
            return violations
    if isinstance(doc, str):
        violations.extend(_validate_string(doc, schema, path))
    if isinstance(doc, (int, float)) and not isinstance(doc, bool):
        violations.extend(_validate_number(doc, schema, path))
    if isinstance(doc, list):
        violations.extend(_validate_array(doc, schema, path))
    if isinstance(doc, Mapping):
        violations.extend(_validate_object(doc, schema, path))
    return violations
