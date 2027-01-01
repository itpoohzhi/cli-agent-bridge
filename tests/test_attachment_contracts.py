"""W15. Контракты вложений без запуска CLI и обращения к внешним источникам."""
from __future__ import annotations

import base64
import hashlib
import json
import zlib
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
import yaml

import server
from core import backend_adapter, delivery_methods as dm, fleet_compiler, fleet_model_validation, image_proof
from core.attachment_admission import AttachmentAdmission
from core.attachment_container import inspect_ooxml_container
from core.attachment_contract import AttachmentBlock, AttachmentError, AttachmentSet, AttachmentSettings, settings_from_mapping
from core.attachment_history import canonicalize_history
from core.attachment_image import validate_image_bytes
from core.attachment_ingress_parser import parse_attachment_source_blocks
from core.attachment_pdf import inspect_pdf_bytes
from core.attachment_validation import validate_attachment_set
from core.multimodal_input_policy import AttachmentCapabilityFields, attachment_capability_fields, estimate_attachment_set_tokens
from core.stdio_resident.claude_attachment_wire import encode_attachment_block
from core.stdio_resident.claude_turn_wire import encode_user_turn
from scripts.attachment_capability_probe import _part, _pptx, _sample

_ROOT = Path(__file__).resolve().parents[1]
_ON = AttachmentSettings(enabled=True, inline_enabled=True, documents_enabled=True, office_enabled=True)
_PNG = frozenset({"image/png"})
_FOUR_FORMATS = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_INVALID = "attachment_invalid_structure"
_LARGE = "attachment_payload_too_large"

def test_admission_heavy_request_disjunction() -> None:
    gate = AttachmentAdmission(_ON)
    assert gate.is_heavy_request(0, has_attachments=True) is True
    assert gate.is_heavy_request(0, has_attachments=False) is False

def test_safe_defaults_and_layered_settings() -> None:
    defaults = AttachmentSettings()
    assert settings_from_mapping() == defaults
    assert settings_from_mapping({"enabled": True}, {"BRIDGE_ATTACHMENTS_ENABLED": "0"}).enabled is False
    assert defaults.stdin_full_write_enabled is True
    assert (defaults.enabled, defaults.inline_enabled, defaults.documents_enabled, defaults.office_enabled,
            defaults.history_window_enabled, defaults.heavy_admission_enabled) == (False,) * 6
    base = {"enabled": False, "office_enabled": True, "heavy_max_inflight": 7, "max_images": True,
            "office_timeout_s": "nan", "allowed_image_types": ["image/png", 1]}
    env = {"BRIDGE_ATTACHMENTS_ENABLED": " YES ", "BRIDGE_CLAUDE_P_OFFICE_ENABLED": "maybe",
           "BRIDGE_CLAUDE_P_HEAVY_MAX_INFLIGHT": "3.5"}
    assert settings_from_mapping(base, env) == replace(defaults, enabled=True, office_enabled=True, heavy_max_inflight=7)
    with pytest.raises(ValueError, match="unknown_code"):
        AttachmentError("unknown_code", "bad")


def test_registry_and_route_intersection() -> None:
    for module in (server, backend_adapter, fleet_model_validation, image_proof):
        assert module.IMPLEMENTED_METHODS is dm.IMPLEMENTED_METHODS
    fleet = {"image_limits": {"types": ["image/png", "image/jpeg"]}}
    images = {"status": "confirmed", "method": "claude-inline-image", "proof": {"formats": ["image/png", "image/gif"]}}
    assert dm.effective_formats({"images": images}, fleet) == _PNG
    assert not dm.effective_formats({"images": {**images, "status": "unverified"}}, fleet)


@pytest.mark.parametrize("kind", ["image_url", "image", "input_image", "document", "file", "input_file"])
def test_strip_preserves_text_order_and_input(kind: str) -> None:
    text = {"type": "text", "text": "before"}
    part = {"type": kind, "source": {"data": "YWJj"}}
    original = [{"role": "user", "content": [text, part]}]
    before = json.dumps(original)
    assert dm.strip_attachment_payloads(original) == [
        {"role": "user", "content": [text, {"type": "text", "text": "[attachment]"}]}]
    assert json.dumps(original) == before


@pytest.mark.parametrize("fmt", ["png", "jpeg", "gif", "webp"])
def test_image_metadata_and_pixel_ceiling(fmt: str) -> None:
    data = _sample(fmt)[1]
    mime = f"image/{fmt}"
    image = validate_image_bytes(data, mime, _ON)
    assert (image.mime, image.width, image.height, image.byte_length) == (mime, 1, 1, len(data))
    with pytest.raises(AttachmentError) as error:
        validate_image_bytes(data, mime, replace(_ON, max_image_pixels=0))
    assert error.value.code == _LARGE


@pytest.mark.parametrize("fmt,mime,cut", [("png", "image/jpeg", 0), ("png", "image/png", 1), ("jpeg", "image/jpeg", 2)])
def test_bad_signature_or_truncated_image(fmt: str, mime: str, cut: int) -> None:
    data = _sample(fmt)[1]
    with pytest.raises(AttachmentError) as error:
        validate_image_bytes(data[:len(data) - cut], mime, _ON)
    assert error.value.code == _INVALID


def _deck(relationship: str = "hyperlink", extra: str = "", dtd: str = "") -> bytes:
    with ZipFile(BytesIO(_pptx())) as source:
        parts = {key: source.read(key) for key in source.namelist()}
    slide = "ppt/slides/slide1.xml"
    parts[slide] = parts[slide].replace(b'<a:rPr sz="3200"/>', b'<a:rPr><a:hlinkClick r:id="link"/></a:rPr>')
    parts["ppt/slides/_rels/slide1.xml.rels"] = (
        f'{dtd}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="link" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/{relationship}" '
        'TargetMode="External" Target="https://example.org/"/></Relationships>').encode()
    if extra:
        parts[extra] = bytes(256_000 if extra == "padding" else 1)
    buf = BytesIO()
    with ZipFile(buf, "w", ZIP_DEFLATED) as archive:
        for name, body in parts.items():
            archive.writestr(name, body)
    return buf.getvalue()


def test_clickable_hyperlink_and_uncompressed_limit() -> None:
    data = _deck()
    info = inspect_ooxml_container(data, dm.PPTX_MIME, _ON)
    assert info.slide_count == 1 and info.has_user_hyperlinks
    with pytest.raises(AttachmentError) as error:
        inspect_ooxml_container(data, dm.PPTX_MIME, replace(_ON, max_zip_uncompressed_bytes=128))
    assert error.value.code == "attachment_zip_bomb"


@pytest.mark.parametrize("options,code", [
    ({"extra": "../escape"}, "attachment_zip_slip"),
    ({"extra": "padding"}, "attachment_zip_bomb"),
    ({"extra": "ppt/vbaProject.bin"}, "attachment_macro_forbidden"),
    ({"extra": "ppt/embeddings/oleObject1.bin"}, "attachment_macro_forbidden"),
    ({"extra": "nested.pptm"}, "attachment_macro_forbidden"),
    ({"relationship": "image"}, "attachment_external_link"),
    ({"dtd": "<!DOCTYPE Relationships>"}, _INVALID),
    ({"dtd": '<!DOCTYPE Relationships [<!ENTITY x SYSTEM "https://example.invalid/x">]>'}, _INVALID),
])
def test_unsafe_ooxml(options: dict[str, str], code: str) -> None:
    with pytest.raises(AttachmentError) as error:
        inspect_ooxml_container(_deck(**options), dm.PPTX_MIME, _ON)
    assert error.value.code == code

def _linked_pdf(padding: int = 0, action: bytes = b"/URI") -> bytes:
    objects = (b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources <<>> /Annots [4 0 R] >>",
               b"<< /Type /Annot /Subtype /Link /Rect [10 10 60 60] /A << /S " + action +
               b" /URI (https://example.org/) >> >>")
    doc = bytearray(b"%PDF-1.5\n" + b" " * padding)
    table = ["xref\n0 5\n0000000000 65535 f \n"]
    for i, body in enumerate(objects, 1):
        table.append(f"{len(doc):010} 00000 n \n")
        doc.extend(f"{i} 0 obj\n".encode() + body + b"\nendobj\n")
    table.append(f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{len(doc)}\n%%EOF\n")
    return bytes(doc) + "".join(table).encode()

@pytest.mark.parametrize("name", ["Encrypt", "JavaScript", "JS", "Launch", "GoToR", "OpenAction", "AA", "J#53"])
def test_pdf_forbidden_names(name: str) -> None:
    with pytest.raises(AttachmentError) as error:
        inspect_pdf_bytes(_linked_pdf(action=b"/" + name.encode()), _ON)
    assert error.value.code == _INVALID

def test_pdf_compressed_pages_and_expansion_limit() -> None:
    page = b"<< /Type /Page >> "
    index = f"2 0 3 {len(page)} ".encode()
    payload = index + page * 2
    compressed = zlib.compress(payload)
    header = (f"%PDF-1.5\n1 0 obj << /Type /ObjStm /N 2 /First {len(index)} "
              f"/Filter /FlateDecode /Length {len(compressed)} >>\nstream\n")
    pdf = header.encode() + compressed + b"\nendstream\nendobj\n%%EOF"
    assert inspect_pdf_bytes(pdf, replace(_ON, max_pdf_objstm_bytes=len(payload))).page_count == 2
    with pytest.raises(AttachmentError) as error:
        inspect_pdf_bytes(pdf, replace(_ON, max_pdf_objstm_bytes=len(payload) - 1))
    assert error.value.code == "attachment_zip_bomb"

def _val(raw: Sequence[Mapping[str, object]], settings: AttachmentSettings,
         formats: frozenset[str] = _PNG, role: str = "user") -> AttachmentSet:
    return validate_attachment_set(parse_attachment_source_blocks(raw, role), settings, formats)

def test_pdf_page_cost_independent_of_payload() -> None:
    settings = replace(_ON, pdf_base_tokens=100, pdf_tokens_per_page=27, image_tokens_max=444)
    pdf = _linked_pdf(6 * 1024**2)
    assert inspect_pdf_bytes(pdf, settings).has_user_hyperlinks
    files = _val([_part("application/pdf", pdf)], settings)
    assert estimate_attachment_set_tokens(files, settings) == 127
    assert attachment_capability_fields(settings) == AttachmentCapabilityFields(
        image_tokens=444, document_tokens=100 + 27 * settings.max_pdf_pages)

@pytest.mark.parametrize("bad,code", [
    ({"type": "image_url", "image_url": {"url": "https://example.org/x"}}, "attachment_external_url"),
    ({"type": "unknown"}, "attachment_unsupported_block_type"),
    ({"type": "image_url", "image_url": "data:image/png;base64,!!!!"}, _INVALID),
    (_part(*_sample("jpeg")), "attachment_route_format_not_proved"),
])
def test_mixed_set_rejected_atomically(bad: dict[str, object], code: str) -> None:
    valid = _part(*_sample("png"))
    with pytest.raises(AttachmentError) as error:
        _val([valid, bad, valid], _ON)
    assert error.value.code == code

def test_only_user_and_size_before_base64_decode() -> None:
    with pytest.raises(AttachmentError) as error:
        _val([_part(*_sample("png"))], _ON, role="assistant")
    assert error.value.code == "attachment_role_not_supported"
    # При обратном порядке некорректный base64 дал бы 422.
    bad = {"type": "image_url", "image_url": "data:image/png;base64,!!!!!!!!"}
    with pytest.raises(AttachmentError) as error:
        _val([bad], replace(_ON, max_image_bytes=3))
    assert (error.value.code, error.value.http_status) == (_LARGE, 413)

def test_current_duplicates_and_cached_text_on_wire() -> None:
    mime, data = _sample("png")
    parsed = parse_attachment_source_blocks([_part(mime, data)] * 4)
    assert [b.source_index for b in parsed] == [0, 1, 2, 3]
    files = validate_attachment_set(parsed, _ON, _PNG)
    assert [b.source_index for b in files.blocks] == [0, 1, 2, 3]
    assert files.total_bytes == 4 * len(data)
    text = {"type": "text", "text": "cached", "cache_control": {"type": "ephemeral", "ttl": "1h"}}
    context = {"claude_content_blocks": [text], "attachment_set": files, "suppress_builtin_tools": True,
               "cli_argv": ("claude", "--setting-sources", "user", "--strict-mcp-config", "--no-session-persistence", "--tools", "")}
    content = json.loads(encode_user_turn("fallback", context))["message"]["content"]
    source = {"type": "base64", "data": base64.b64encode(data).decode(), "media_type": mime}
    assert content == [text] + [{"type": "image", "source": source}] * 4

def test_text_baseline_zero_canon_and_raw_pptx() -> None:
    assert encode_user_turn("hello") == b'{"type": "user", "message": {"role": "user", "content": "hello"}}\n'
    files = _val([_part(*_sample("png"))], _ON)
    with pytest.raises(AttachmentError) as error:
        encode_user_turn("hello", {"attachment_set": files, "suppress_builtin_tools": False})
    assert (error.value.code, error.value.http_status) == ("zero_canon_required", 403)
    deck = _val([_part(dm.PPTX_MIME, _pptx())], _ON)
    with pytest.raises(AttachmentError) as error:
        encode_attachment_block(deck.blocks[0])
    assert error.value.code == "office_conversion_failed"

def _turn(i: int) -> AttachmentBlock:
    data = str(i).encode() * (5 * 1024**2)
    return AttachmentBlock("document", "text/plain", data, hashlib.sha256(data).hexdigest(), len(data), source_turn=i)

def test_history_fourth_turn_rebase_and_closed_budget() -> None:
    old, current = [_turn(i) for i in range(1, 4)], [_turn(4)]
    plan = canonicalize_history(old, current, replace(_ON, history_window_enabled=True))
    assert plan.rebase and plan.ephemeral and plan.evicted_count == 3
    assert plan.active_set.blocks == tuple(current)
    assert {m.source_turn for m in plan.markers} == {1, 2, 3}
    with pytest.raises(AttachmentError) as error:
        canonicalize_history(old, current, replace(_ON, history_max_bytes=19 * 1024**2))
    assert (error.value.code, error.value.http_status) == ("attachment_history_budget", 413)

def test_history_dedup_keeps_first_current_block() -> None:
    old = _turn(1)
    current = (replace(old, source_turn=2), replace(old, source_turn=2, source_index=1))
    plan = canonicalize_history([old], current, replace(_ON, history_window_enabled=True, history_window_turns=2))
    assert plan.active_set.blocks == (current[0],) and (plan.deduped_count, plan.evicted_count) == (2, 0)
    assert [(m.source_turn, m.source_index) for m in plan.markers] == [(2, 1), (1, 0)]
    assert all(m.sha256 == old.sha256 and "deduplicated" in m.text for m in plan.markers)

def test_haiku_claude_route_remains_text_only() -> None:
    key = "claude-haiku-5-5"
    provider = yaml.safe_load((_ROOT / "providers.d/claude-p.yaml").read_text())
    assert provider["models_overrides"][key]["images"]["status"] == "unverified"
    model = next(m for m in json.loads((_ROOT / "fleet.json").read_bytes())["models"] if m["id"] == key)
    assert [r["input"] for r in model["routing"]["routes"] if r["backend"] == "claude-p"] == [["text"]]

def _locked_confirmed_count() -> int:
    compiled = fleet_compiler.compile_from_disk(_ROOT / "providers.d")
    assert compiled.sidecar["fleet_sha256"] == json.loads((_ROOT / "catalog.lock.json").read_bytes())["fleet_sha256"]
    return sum(m.get("images", {}).get("status") == "confirmed" for m in compiled.fleet["models"])

def test_fleet_proofs_and_png_only_collectors(monkeypatch: pytest.MonkeyPatch) -> None:
    fleet = json.loads((_ROOT / "fleet.json").read_bytes())
    confirmed = [m for m in fleet["models"] if m.get("images", {}).get("status") == "confirmed"]
    assert len(confirmed) == _locked_confirmed_count() > 0
    assert set(fleet["image_limits"]["types"]) == _FOUR_FORMATS
    agy = {m["id"]: m for m in confirmed if m["backend"] == "agy"}
    assert dm.effective_formats(agy["gemini-4-hydrogen"], fleet) == _FOUR_FORMATS
    assert dm.effective_formats(agy["gemini-4-carbon"], fleet) == _PNG
    expected = {"codex": 4, "muse": 5, "claude-p": 4}
    refs = [fleet["backends"][name]["technical_ref"] for name in expected]
    pins = {str(Path(ref["binary_path"]).expanduser()): str(ref["binary_sha256"]) for ref in refs}
    pins.update(
        {
            str(Path(ref["native_binary_path"]).expanduser()): str(ref["native_binary_sha256"])
            for ref in refs
            if "native_binary_path" in ref and "native_binary_sha256" in ref
        }
    )
    monkeypatch.setattr(server, "FLEET", fleet)
    monkeypatch.setattr(server, "_file_sha256", pins.__getitem__)
    routes = [m for m in confirmed if m["backend"] in expected]
    assert Counter(m["backend"] for m in routes) == expected
    for model in routes:
        effort = model["images"]["proof"]["efforts_proven"][0]
        assert image_proof.image_proof_reason(model, effort, fleet=fleet, file_sha256=pins.__getitem__,
                                             method_impl_version=server.METHOD_IMPL_VERSION) == ""
        assert image_proof.image_proof_reason(model, effort, fleet=fleet, file_sha256=lambda _: "0" * 64,
                                             method_impl_version=server.METHOD_IMPL_VERSION) == "binary_sha"
        if model["backend"] == "claude-p":
            assert dm.effective_formats(model, fleet) == set(fleet["image_limits"]["types"])
            continue
        _assert_image_collector(model, fleet, effort)

def _assert_image_collector(model: dict[str, object], fleet: dict[str, object], effort: str) -> None:
    formats = (
        _FOUR_FORMATS
        if model["id"] in {"gpt-6.1-sol", "gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.3-astra"}
        else _PNG
    )
    assert dm.effective_formats(model, fleet) == formats
    with dm.attachment_set_scope():
        for fmt in ("png", "jpeg", "gif", "webp"):
            request = {"messages": [{"role": "user", "content": [_part(*_sample(fmt))]}]}
            if f"image/{fmt}" in formats:
                assert server._collect_images(request, model, effort)[0]["data"] == _sample(fmt)[1]
            else:
                with pytest.raises(server.ImageReject) as error:
                    server._collect_images(request, model, effort)
                assert error.value.reason == "unsupported_image_type"
