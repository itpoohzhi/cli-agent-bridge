from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any, Final

import yaml

from core.config_validator import (
    FORBIDDEN_KEYWORDS,
    MAX_DOC_BYTES,
    SUPPORTED_KEYWORDS,
    SchemaUnsupportedKeywordError,
    assert_supported_schema,
    check_regex_redos,
    check_schema_keywords,
    validate,
)

ROOT: Final[Path] = Path(__file__).resolve().parents[1]


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _patterns(value: Any) -> list[str]:
    if isinstance(value, dict):
        found = [child for key, child in value.items() if key == "pattern"]
        for child in value.values():
            found.extend(_patterns(child))
        return [item for item in found if isinstance(item, str)]
    if isinstance(value, list):
        found: list[str] = []
        for child in value:
            found.extend(_patterns(child))
        return found
    return []


class ConfigValidatorTests(unittest.TestCase):
    def test_keyword_sets_and_document_limit(self) -> None:
        self.assertEqual(len(SUPPORTED_KEYWORDS), 18)
        self.assertEqual(MAX_DOC_BYTES, 65536)
        self.assertFalse(FORBIDDEN_KEYWORDS & SUPPORTED_KEYWORDS)

    def test_real_schemas_are_supported_and_patterns_are_safe(self) -> None:
        schema_dir = ROOT / "providers.d" / "_schema"
        names = (
            "provider-manifest.schema.json",
            "fleet-config.schema.json",
            "fleet.schema.json",
            "catalog-lock.schema.json",
        )
        for name in names:
            with self.subTest(schema=name):
                schema = _load_json(schema_dir / name)
                assert_supported_schema(schema)
                self.assertEqual(check_schema_keywords(schema), [])
                for pattern in _patterns(schema):
                    self.assertIsNone(check_regex_redos(pattern), pattern)

    def test_real_documents_validate(self) -> None:
        schema_dir = ROOT / "providers.d" / "_schema"
        fleet_schema = _load_json(schema_dir / "fleet.schema.json")
        config_schema = _load_json(schema_dir / "fleet-config.schema.json")
        manifest_schema = _load_json(schema_dir / "provider-manifest.schema.json")
        fleet = _load_json(ROOT / "fleet.json")
        self.assertEqual(validate(fleet, fleet_schema), [])
        source = yaml.safe_load((ROOT / "providers.d" / "_fleet.yaml").read_text(encoding="utf-8"))
        self.assertEqual(validate(source, config_schema), [])
        for path in sorted((ROOT / "providers.d").glob("*.yaml")):
            if path.name.startswith("_"):
                continue
            with self.subTest(manifest=path.name):
                document = yaml.safe_load(path.read_text(encoding="utf-8"))
                self.assertEqual(validate(document, manifest_schema), [])

    def test_type_keyword_and_bool_is_not_numeric(self) -> None:
        accepted = (
            ("object", {}),
            ("array", []),
            ("string", "x"),
            ("integer", 3),
            ("number", 3.5),
            ("boolean", True),
            ("null", None),
        )
        for kind, value in accepted:
            with self.subTest(kind=kind):
                self.assertEqual(validate(value, {"type": kind}), [])
        for kind in ("integer", "number"):
            self.assertEqual(validate(True, {"type": kind})[0].keyword, "type")
        self.assertEqual(validate(None, {"type": ["string", "null"]}), [])

    def test_const_enum_and_string_constraints(self) -> None:
        self.assertEqual(validate(3, {"const": 3}), [])
        self.assertEqual(validate(4, {"const": 3})[0].keyword, "const")
        self.assertEqual(validate("b", {"enum": ["a", "b"]}), [])
        self.assertEqual(validate("c", {"enum": ["a", "b"]})[0].keyword, "enum")
        self.assertEqual(validate("ab", {"minLength": 2, "pattern": "b"}), [])
        keywords = {item.keyword for item in validate("a", {"minLength": 2, "pattern": "z"})}
        self.assertEqual(keywords, {"minLength", "pattern"})

    def test_numeric_constraints(self) -> None:
        schema = {"minimum": 2, "maximum": 4, "exclusiveMinimum": 1}
        self.assertEqual(validate(2, schema), [])
        self.assertEqual(validate(1, schema)[0].keyword, "minimum")
        self.assertEqual(validate(5, schema)[0].keyword, "maximum")
        self.assertEqual(validate(1, {"exclusiveMinimum": 1})[0].keyword, "exclusiveMinimum")
        self.assertEqual(validate(True, {"minimum": 2}), [])

    def test_array_items_and_min_items(self) -> None:
        schema = {"type": "array", "minItems": 2, "items": {"type": "integer"}}
        self.assertEqual(validate([1, 2], schema), [])
        self.assertEqual(validate([1], schema)[0].keyword, "minItems")
        issues = validate([1, True], schema)
        self.assertEqual((issues[0].path, issues[0].keyword), ("$[1]", "type"))

    def test_required_properties_and_additional_properties(self) -> None:
        schema = {
            "type": "object",
            "required": ["name"],
            "properties": {"name": {"type": "string"}},
            "additionalProperties": False,
        }
        self.assertEqual(validate({"name": "ok"}, schema), [])
        self.assertEqual(validate({}, schema)[0].keyword, "required")
        self.assertEqual(validate({"name": 1}, schema)[0].path, "$.name")
        self.assertEqual(validate({"name": "x", "extra": 1}, schema)[0].keyword, "additionalProperties")
        typed = {"properties": {"name": {}}, "additionalProperties": {"type": "integer"}}
        self.assertEqual(validate({"name": "x", "extra": 2}, typed), [])
        self.assertEqual(validate({"extra": True}, typed)[0].keyword, "type")

    def test_type_mismatch_skips_incompatible_constraints(self) -> None:
        issues = validate("x", {"type": "integer", "minimum": 100, "minLength": 100})
        self.assertEqual([item.keyword for item in issues], ["type"])

    def test_forbidden_and_unknown_keywords_are_rejected_recursively(self) -> None:
        for keyword in sorted(FORBIDDEN_KEYWORDS | {"unknownKeyword"}):
            with self.subTest(keyword=keyword):
                schema = {"properties": {"nested": {keyword: {}}}}
                self.assertTrue(check_schema_keywords(schema))
                with self.assertRaises(SchemaUnsupportedKeywordError):
                    assert_supported_schema(schema)
                with self.assertRaises(SchemaUnsupportedKeywordError):
                    validate({}, schema)

    def test_redos_lint(self) -> None:
        unsafe = (r"(a+)+", r"(a*)+", r"([a-z]+)*", r"(a{1,3})+", r"(a|aa)+")
        for pattern in unsafe:
            with self.subTest(pattern=pattern):
                self.assertIsNotNone(check_regex_redos(pattern))
        for pattern in (r"^[0-9a-f]{64}$", r"a+", r"(ab)+", r"(?:a|b)+", r"(a\{not_quant\})+", r"(a]b)+", r"(a{foo})+", r"([a+])+"):
            self.assertIsNone(check_regex_redos(pattern))


if __name__ == "__main__":
    unittest.main()
