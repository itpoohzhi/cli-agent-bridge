"""Golden vectors and defect regressions for `core/canonical_hash.py` (`canon-bridge/v1`)."""

from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
from typing import Any

import pytest

from core.backend_routing_models import TranscriptItem
from core.canonical_hash import (
    CANON_VERSION,
    canonical_bytes,
    canonical_str,
    canonical_text,
    canonicalize_prompt_payload,
    domain_hash,
    domain_hmac,
    normalize_cwd,
)
from core.compile_routes_pipeline import canonical_json as pipeline_canonical_json
from core.continuity_anchor_policy import (
    build_post_turn_anchor_key,
    mint_bridge_call_id,
)
from core.hash_dual_run import FLAG_CANON_HASH_DUAL_RUN, FLAG_CANON_HASH_ENFORCE
from core.resident_history import _canon_v1_item_digest  # pyright: ignore[reportPrivateUsage]
from core.resumed_tools_policy import (
    compute_tools_fingerprint,
    compute_tools_fingerprint_canon,
)
from core.routing_contract import FrozenMap, canonical_json as routing_canonical_json
from core.runtime_env import _SNAPSHOTS  # pyright: ignore[reportPrivateUsage]
from core.session_continuity import canonical_digest


@pytest.fixture(autouse=True)
def _iso_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _SNAPSHOTS.clear()
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    monkeypatch.delenv(FLAG_CANON_HASH_DUAL_RUN, raising=False)
    monkeypatch.delenv(FLAG_CANON_HASH_ENFORCE, raising=False)


def test_canon_version_is_not_jcs_and_golden_vector_pinned() -> None:
    assert CANON_VERSION == "canon-bridge/v1"
    assert "jcs" not in CANON_VERSION.lower()
    assert "8785" not in CANON_VERSION
    payload = {"z": [True, False, None, 1.0, -0.0, 1.5], "a": "привет"}
    raw = canonical_bytes(payload)
    assert (
        raw
        == b'{"a":"\xd0\xbf\xd1\x80\xd0\xb8\xd0\xb2\xd0\xb5\xd1\x82","z":[true,false,null,1,0,1.5]}'
    )
    expected = hashlib.sha256(b"canon-bridge/v1\x00golden\x00" + raw).hexdigest()
    assert domain_hash("golden", payload) == expected
    assert len(expected) == 64


def test_defect1_nfc_normalization_on_keys_and_values() -> None:
    nfd_val = "cafe\u0301"
    nfc_val = "caf\u00e9"
    nfd_ru = "и\u0306"
    nfc_ru = "й"
    assert nfd_val != nfc_val and nfd_ru != nfc_ru
    assert canonical_bytes({nfd_val: nfd_ru}) == canonical_bytes({nfc_val: nfc_ru})
    assert domain_hash("nfc", {nfd_val: [nfd_ru]}) == domain_hash(
        "nfc", {nfc_val: [nfc_ru]}
    )
    assert canonical_str(nfd_val) == nfc_val


@pytest.mark.parametrize("bad", ["\ud800", "a\udfffb", "\udc80", "ok\ud83d"])
def test_defect1_lone_surrogates_rejected_fail_closed(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    with pytest.raises(ValueError, match="lone surrogate"):
        canonical_str(bad)
    with pytest.raises(ValueError, match="lone surrogate"):
        canonical_text(bad)
    with pytest.raises(ValueError, match="surrogate"):
        canonical_bytes(bad)
    with pytest.raises(ValueError, match="surrogate"):
        canonical_bytes({bad: "v"})
    with pytest.raises(ValueError, match="surrogate"):
        domain_hash("d", {"k": bad})
    with pytest.raises(ValueError, match="surrogate"):
        domain_hash(bad, {"k": "v"})
    # Legacy OFF path tolerates surrogates via surrogatepass (F-001).
    assert len(canonical_digest([{"role": "user", "content": bad}])) == 64
    monkeypatch.setenv(FLAG_CANON_HASH_ENFORCE, "1")
    with pytest.raises(ValueError, match="surrogate"):
        canonical_digest([{"role": "user", "content": bad}])


@pytest.mark.parametrize("bad_non_str", [123, b"bytes", None, ["a"], {"a": 1}])
def test_f013_canonical_str_rejects_non_str_fail_closed(bad_non_str: Any) -> None:
    with pytest.raises(ValueError, match="expected str"):
        canonical_str(bad_non_str)


@pytest.mark.parametrize(
    "bad_map", [{1: "a"}, {True: "a"}, {None: "a"}, {1.5: "a"}, {1: "a", "2": "b"}]
)
def test_defect2_non_string_dict_keys_rejected(bad_map: dict[Any, Any]) -> None:
    with pytest.raises(ValueError, match="non-string dict key"):
        canonical_bytes(bad_map)


def test_defect2_nfc_key_collision_rejected_fail_closed() -> None:
    colliding = {"e\u0301": 1, "\u00e9": 2}
    with pytest.raises(ValueError, match="NFC key collision"):
        canonical_bytes(colliding)


def test_defect2_supports_readonly_mapping_and_tuples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frozen = FrozenMap((("b", (1, 2)), ("a", "ok")))
    assert canonical_bytes(frozen) == b'{"a":"ok","b":[1,2]}'
    monkeypatch.setenv(FLAG_CANON_HASH_ENFORCE, "1")
    assert routing_canonical_json(frozen) == b'{"a":"ok","b":[1,2]}'


def test_defect3_bool_vs_numbers_and_float_canonicalization() -> None:
    assert canonical_bytes(True) == b"true"
    assert canonical_bytes(False) == b"false"
    assert domain_hash("num", {"v": True}) != domain_hash("num", {"v": 1})
    assert domain_hash("num", {"v": False}) != domain_hash("num", {"v": 0})
    assert canonical_bytes(-0.0) == b"0"
    assert canonical_bytes(0.0) == b"0"
    assert canonical_bytes(0) == b"0"
    assert domain_hash("num", {"z": -0.0}) == domain_hash("num", {"z": 0})
    assert canonical_bytes(1.0) == b"1"
    assert canonical_bytes(-5.0) == b"-5"
    assert domain_hash("num", {"n": 1.0}) == domain_hash("num", {"n": 1})
    assert canonical_bytes(1.5) == b"1.5"


@pytest.mark.parametrize("bad_num", [math.nan, math.inf, -math.inf])
def test_defect3_nan_and_inf_rejected_fail_closed(bad_num: float) -> None:
    with pytest.raises(ValueError, match="non-finite"):
        canonical_bytes({"x": bad_num})


def test_defect4_multimodal_prompt_payloads_preserved_losslessly() -> None:
    text_str = "describe this"
    text_block = [{"type": "text", "text": "describe this"}]
    assert domain_hash("prompt", canonicalize_prompt_payload(text_str)) != domain_hash(
        "prompt", canonicalize_prompt_payload(text_block)
    )
    img_a = [
        {"type": "text", "text": "look"},
        {
            "type": "image_url",
            "image_url": {"detail": "high", "url": "data:image/png;base64,AAA"},
        },
        {"type": "image_digest", "sha256": "a" * 64, "media_type": "image/png"},
    ]
    img_a_reordered_keys = [
        {"text": "look", "type": "text"},
        {
            "image_url": {"url": "data:image/png;base64,AAA", "detail": "high"},
            "type": "image_url",
        },
        {"media_type": "image/png", "sha256": "a" * 64, "type": "image_digest"},
    ]
    img_b_diff_detail = [
        {"type": "text", "text": "look"},
        {
            "type": "image_url",
            "image_url": {"detail": "low", "url": "data:image/png;base64,AAA"},
        },
        {"type": "image_digest", "sha256": "a" * 64, "media_type": "image/png"},
    ]
    img_swapped_order = [img_a[1], img_a[0], img_a[2]]
    h_a = domain_hash("prompt", canonicalize_prompt_payload(img_a))
    assert h_a == domain_hash(
        "prompt", canonicalize_prompt_payload(img_a_reordered_keys)
    )
    assert h_a != domain_hash("prompt", canonicalize_prompt_payload(img_b_diff_detail))
    assert h_a != domain_hash("prompt", canonicalize_prompt_payload(img_swapped_order))


def test_defect5_compact_utf8_and_tool_call_arg_key_order() -> None:
    call_a = {"name": "search", "arguments": {"z": 2, "a": {"y": "тест", "x": 1}}}
    call_b = {"arguments": {"a": {"x": 1.0, "y": "тест"}, "z": 2}, "name": "search"}
    text_a = canonical_text(call_a)
    assert " " not in text_a and "\\u" not in text_a
    assert text_a == canonical_text(call_b)
    item_a = TranscriptItem(
        "assistant",
        '<tool_call>{"name":"f","arguments":{"b":2,"a":1}}</tool_call>',
        "d1",
    )
    item_b = TranscriptItem(
        "assistant",
        '<tool_call>{"name":"f","arguments":{"a":1.0,"b":2}}</tool_call>',
        "d2",
    )
    assert _canon_v1_item_digest(item_a) == _canon_v1_item_digest(item_b)


def test_normalize_cwd_tmp_vs_private_tmp_and_fail_closed(tmp_path: Path) -> None:
    assert normalize_cwd("") == ""
    assert normalize_cwd("   ") == ""
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)
    assert normalize_cwd(str(link_dir)) == normalize_cwd(str(real_dir))
    assert normalize_cwd(f"{link_dir}/") == normalize_cwd(str(real_dir))
    assert normalize_cwd(f"  {link_dir}/./sub/../sub/ ") == normalize_cwd(
        f"{real_dir}/sub"
    )
    if os.path.realpath("/tmp") == os.path.realpath("/private/tmp"):
        assert normalize_cwd("/tmp") == normalize_cwd("/private/tmp")
        assert normalize_cwd("  /tmp/./sub/../sub/ ") == normalize_cwd(
            "/private/tmp/sub"
        )
    assert normalize_cwd("/tmp") == os.path.realpath("/tmp")
    for bad in ("/tmp/\x00bad", "/tmp/bad\n", "/tmp/\ud800"):
        with pytest.raises(ValueError):
            normalize_cwd(bad)
    with pytest.raises(ValueError):
        normalize_cwd(123)  # type: ignore[arg-type]


def test_domain_separation_and_delegated_consumers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample = {"k": "v"}
    assert domain_hash("chat_key", sample) != domain_hash("prompt", sample)
    assert domain_hmac(b"0123456789abcdef", "chat_key", sample) != domain_hmac(
        b"0123456789abcdef", "prompt", sample
    )
    assert domain_hash("chat_key", sample, version="canon-bridge/v1") != domain_hash(
        "chat_key", sample, version="canon-bridge/v2"
    )
    for bad in ("", "bad\x00domain"):
        with pytest.raises(ValueError):
            domain_hash(bad, sample)
    assert (
        pipeline_canonical_json(sample)
        == routing_canonical_json(sample)
        == b'{"k":"v"}'
    )
    cid = mint_bridge_call_id()
    anchor_off = build_post_turn_anchor_key("scope-a", "a" * 64, [cid])
    monkeypatch.setenv(FLAG_CANON_HASH_ENFORCE, "1")
    anchor_enf = build_post_turn_anchor_key("scope-a", "a" * 64, [cid])
    assert anchor_enf == domain_hash(
        "continuity_anchor", {"scope": "scope-a", "prefix": "a" * 64, "call_ids": [cid]}
    )
    assert anchor_off != anchor_enf
    tools = [
        {"type": "function", "function": {"name": "t", "parameters": {"b": 1, "a": 2}}}
    ]
    assert compute_tools_fingerprint(tools) == compute_tools_fingerprint_canon(tools)
    monkeypatch.setenv(FLAG_CANON_HASH_ENFORCE, "0")
    assert len(compute_tools_fingerprint(tools)) == 64
    assert compute_tools_fingerprint_canon(tools) != compute_tools_fingerprint(tools)
