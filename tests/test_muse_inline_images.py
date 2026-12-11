"""Нативные инлайн-изображения MSP v1 для muse-ember: wire, проброс и proof."""
# pyright: reportPrivateUsage=false
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from adapters.stdio_drivers.muse_codec import build_turn_start_msg
from core import exec_profile_resident, http_post_dispatch
from core.image_proof import image_proof_reason
from core.stdio_resident.inline_image_wire import msp_image_parts, normalize_inline_images

PNG = bytes.fromhex("89504e470d0a1a0a") + bytes(8)
PNG2 = bytes.fromhex("89504e470d0a1a0a") + bytes([1]) * 8
TEXT = {"type": "text", "text": "hi"}
EFFORTS = ["minimal", "low", "medium", "high", "xhigh", "max"]
World = tuple[dict[str, object], dict[str, object]]


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _turn_input(**kwargs: Any) -> list[dict[str, Any]]:
    line = build_turn_start_msg("sid", "high", "hi", command_id="cmd-1", **kwargs)
    message = cast(dict[str, Any], json.loads(line))
    return cast(list[dict[str, Any]], message["params"]["input"])


def test_no_images_is_byte_identical() -> None:
    base = build_turn_start_msg("sid", "high", "hi", command_id="cmd-1")
    assert build_turn_start_msg("sid", "high", "hi", "cmd-1", images=None) == base
    assert build_turn_start_msg("sid", "high", "hi", "cmd-1", images=[]) == base
    assert _turn_input() == [TEXT]


def test_images_follow_text_in_list_order() -> None:
    parts = _turn_input(images=[{"mime": "image/png", "data": PNG}, {"mime": "image/png", "data": PNG2}])
    assert parts[0] == TEXT
    assert parts[1:] == [
        {"type": "image", "base64Data": _b64(raw), "mediaType": "image/png"} for raw in (PNG, PNG2)
    ]


def test_normalize_drops_malformed_items() -> None:
    raw = [
        {"mime": "image/png", "data": PNG},
        {"mime": "text/html", "data": PNG},
        {"mime": "image/png", "data": b""},
        {"mime": "image/png"},
        "junk",
    ]
    assert normalize_inline_images(raw) == [{"mime": "image/png", "data": PNG}]
    assert normalize_inline_images(None) == []
    assert msp_image_parts("not-a-list") == []


def test_normalize_accepts_base64_text() -> None:
    assert normalize_inline_images([{"mime": "image/png", "data": _b64(PNG)}]) == [
        {"mime": "image/png", "data": PNG}
    ]
    assert normalize_inline_images([{"mime": "image/png", "data": "***"}]) == []


def _identity(_protocol: object, _data: object, _envelope: object, context: dict[str, Any]) -> dict[str, Any]:
    return context


def _resident(monkeypatch: pytest.MonkeyPatch, data: dict[str, Any]) -> dict[str, Any]:
    monkeypatch.setattr(exec_profile_resident, "attach_claude_content_blocks", _identity)
    identity = SimpleNamespace(ephemeral=False, zero_canon=False, principal_hash="ph", scoped_session_id="s1")
    envelope = SimpleNamespace(identity=identity, review_profile="")
    adapter = SimpleNamespace(_protocol="muse")
    return exec_profile_resident._resident_context(adapter, data, cast(Any, envelope), "prompt")


def test_client_images_dropped_when_server_has_none(monkeypatch: pytest.MonkeyPatch) -> None:
    planted = [{"mime": "image/png", "data": PNG2}]
    context = _resident(monkeypatch, {"turn_context": {"images": planted, "effort": "high"}, "images": []})
    assert not context.get("images")
    assert context["effort"] == "high"


def test_only_server_images_reach_context(monkeypatch: pytest.MonkeyPatch) -> None:
    planted = [{"mime": "image/png", "data": PNG2}]
    server = [{"mime": "image/png", "data": PNG}]
    context = _resident(monkeypatch, {"turn_context": {"images": planted}, "images": server, "tools": [{}]})
    assert context["images"] == server


def _proof(sha: str) -> dict[str, object]:
    return {
        "method": "msp-inline-image",
        "impl_version": 1,
        "binary_sha256": sha,
        "formats": ["image/png"],
        "efforts_proven": list(EFFORTS),
        "verified_at": "2026-12-11",
    }


def _sha(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture
def world(tmp_path: Path) -> World:
    binary = tmp_path / "muse"
    binary.write_bytes(b"muse-binary")
    fleet: dict[str, object] = {
        "backends": {"muse": {"fingerprint": {"binary_path": str(binary)}}},
        "image_limits": {"types": ["image/png"]},
        "technical_ref": {"droid_binary_path": str(binary)},
    }
    return fleet, _proof(hashlib.sha256(b"muse-binary").hexdigest())


def _reason(world: World, effort: str = "max", backend: str = "muse", **tamper: object) -> str:
    fleet, proof = world
    model: dict[str, object] = {"backend": backend, "images": {"proof": {**proof, **tamper}}}
    return image_proof_reason(model, effort, fleet=fleet, file_sha256=_sha, method_impl_version=7)


def test_valid_msp_proof_is_accepted(world: World) -> None:
    assert _reason(world) == ""
    assert _reason(world, effort="") == ""


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("binary_sha256", "0" * 64, "binary_sha"),
        ("binary_sha256", "zz", "binary_sha"),
        ("impl_version", 2, "impl_version"),
        ("impl_version", True, "impl_version"),
        ("formats", ["image/jpeg"], "formats"),
        ("formats", [], "formats"),
        ("efforts_proven", ["low"], "effort"),
        ("efforts_proven", None, "effort"),
    ],
)
def test_tampered_msp_proof_is_rejected(world: World, field: str, value: object, reason: str) -> None:
    assert _reason(world, **{field: value}) == reason


def test_unknown_backend_fails_closed(world: World) -> None:
    assert _reason(world, backend="ghost") == "binary_sha"


def test_legacy_and_passthrough_branches_unchanged(world: World) -> None:
    fleet, _ = world
    legacy: dict[str, object] = {
        "method": "workspace-read",
        "droid_binary_sha256": _sha(str(cast(dict[str, Any], fleet["technical_ref"])["droid_binary_path"])),
        "impl_version": 7,
        "formats": ["image/png"],
        "efforts_proven": ["high"],
    }
    model: dict[str, object] = {"images": {"proof": legacy}}
    args: dict[str, Any] = {"fleet": fleet, "file_sha256": _sha, "method_impl_version": 7}
    assert image_proof_reason(model, "high", **args) == ""
    assert image_proof_reason(model, "max", **args) == "effort"
    legacy["droid_binary_sha256"] = "bad"
    assert image_proof_reason(model, "high", **args) == "droid_binary_sha"
    passthrough = {"method": "passthrough-image-url", "impl_version": 1, "formats": ["image/png"], "efforts_proven": ["high"]}
    model = {"images": {"proof": passthrough}}
    assert image_proof_reason(model, "high", **args) == ""
    assert image_proof_reason(model, "max", **args) == "effort"


def _dispatch(method: str, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, object], dict[str, Any]]:
    seen: dict[str, object] = {}

    def resolve(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(value="k", keyed=True, route="keyed")

    def overhead(_tools: object, _choice: object, has_images: bool) -> int:
        seen["overhead_images"] = has_images
        return 0

    def guard(*_args: object) -> tuple[int, str, int]:
        return (1, "-", 1)

    def tools(*_args: object) -> list[object]:
        return []

    def transcribe(_route: object, _ctx: object, _tools: object, _choice: object, imgs: object) -> str:
        seen["transcribed_images"] = imgs
        return "T"

    monkeypatch.setattr(http_post_dispatch, "_native_tools", tools)
    monkeypatch.setattr(http_post_dispatch, "safe_transcribe", transcribe)
    host = SimpleNamespace(
        RPC_NAMESPACE="ns", SOURCES_CACHE_KEY_ONLY="src", resolve_chat_key=resolve, compute_tools_budget_overhead=overhead
    )
    handler = SimpleNamespace(_prompt_guard=guard, _instr_truncated=True)
    route = SimpleNamespace(
        request={"tool_choice": None}, host=host, handler=handler,
        model={"images": {"method": method}}, model_id="muse-ember-1.1", model_len=1,
    )
    ctx: dict[str, Any] = {"images": [{"mime": "image/png", "data": PNG}], "messages": [], "cwd": "/work"}
    assert http_post_dispatch._render_native(cast(Any, route), ctx, object())
    return seen, ctx


def test_inline_method_adds_no_attachments_section(monkeypatch: pytest.MonkeyPatch) -> None:
    seen, ctx = _dispatch("msp-inline-image", monkeypatch)
    assert seen["transcribed_images"] == []
    assert seen["overhead_images"] is False
    assert len(ctx["images"]) == 1


def test_workspace_read_keeps_attachments_section(monkeypatch: pytest.MonkeyPatch) -> None:
    seen, ctx = _dispatch("workspace-read", monkeypatch)
    assert seen["transcribed_images"] == ctx["images"]
    assert seen["overhead_images"] is True


def test_passthrough_image_url_keeps_attachments_section(monkeypatch: pytest.MonkeyPatch) -> None:
    seen, ctx = _dispatch("passthrough-image-url", monkeypatch)
    assert seen["transcribed_images"] == ctx["images"]
    assert seen["overhead_images"] is True


def _image_parts(node: object) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if node.get("type") == "image":
            found.append(cast(dict[str, Any], node))
        for value in node.values():
            found.extend(_image_parts(value))
    elif isinstance(node, (list, tuple)):
        for value in node:
            found.extend(_image_parts(value))
    return found


def test_image_attachment_dataclass_flows_to_msp_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    from adapters.stdio_drivers.muse_driver import MuseMspDriver
    from core.backend_routing_models import ImageAttachment
    from core.resident_canonical import thaw_frozen_value

    img = ImageAttachment(name="img-1.png", mime="image/png", data=PNG)
    ctx = _resident(monkeypatch, {"images": thaw_frozen_value((img,))})
    raw = MuseMspDriver().encode_turn("describe", ctx)
    frame = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    assert frame["method"] == "turn/start"
    assert _image_parts(frame) == [
        {"type": "image", "base64Data": _b64(PNG), "mediaType": "image/png"}
    ]


def test_image_attachment_invalid_is_dropped_fail_closed() -> None:
    from core.backend_routing_models import ImageAttachment
    from core.resident_canonical import thaw_frozen_value
    from core.stdio_resident.inline_image_wire import msp_image_parts

    empty = ImageAttachment(name="e.png", mime="image/png", data=b"")
    text = ImageAttachment(name="t.txt", mime="text/plain", data=PNG)
    assert msp_image_parts(thaw_frozen_value((empty, text))) == []


def test_compiled_fleet_json_muse_ember_image_proof_passes() -> None:
    import json
    from pathlib import Path
    from typing import Any, cast
    from core.adapter_kinds_registry import get_adapter_kinds
    from core.backend_adapter import build_catalog
    root = Path(__file__).resolve().parents[1]
    raw = json.loads((root / "fleet.json").read_text(encoding="utf-8"))
    kinds = get_adapter_kinds()
    cat = cast(
        dict[str, Any],
        build_catalog(raw, kinds, mode="strict", constraints_enabled=False),
    )
    expected_sha = str(cat["backends"]["muse"]["technical_ref"]["binary_sha256"])
    wonder = ("minimal", "low", "medium", "high", "max")
    proven = {
        "muse-ember-1.0": EFFORTS, "muse-ember-1.1": EFFORTS,
        "muse-wonder-1.0": wonder, "muse-wonder-full-1.0": wonder,
        "muse-spark-1.3-contributor": ("max",),
    }

    def reason(m: str, e: str, ok: bool = True) -> str:
        def sha(p: str) -> str:
            good = expected_sha if p.endswith("/.local/bin/muse") else ""
            return good if ok else "0" * 64
        return image_proof_reason(
            cat["models"][m], e, fleet=cat, file_sha256=sha, method_impl_version=1)
    for mid, efforts in proven.items():
        assert all(reason(mid, e) == "" for e in efforts)
        assert reason(mid, efforts[-1], ok=False) == "binary_sha"
    for mid in ("muse-wonder-1.0", "muse-wonder-full-1.0"):
        assert reason(mid, "xhigh") == "effort"
    assert "image" not in cat["models"]["muse-spark-1.3"]["input"]
