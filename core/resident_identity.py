from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast

from core.canonical_hash import CANON_VERSION, canonical_str, domain_hmac
from core.chat_key import SOURCES_SESSION_ID, resolve_chat_key
from core.continuity_anchor_policy import PostTurnAnchorIndex
from core.hash_dual_run import (
    DualDigestResult,
    is_canon_hash_dual_run_enabled,
    is_canon_hash_enforce_enabled,
    safe_compare_digest,
)
from core.resident_canonical import _fail_if
from core.session_continuity import canonical_digest
from core.session_plane.zc_env_guard import is_zero_canon_keyed_resident_enabled
from core.subbridge_zero_canon import is_zero_canon_profile
from core.zero_canon_fs import read_gigarc_bool, resolve_hub_dynamic_config

_FALLBACK_SECRET = b"resident-fallback-secret-v1"
CODEX_PCK_V1_FLAG = "BRIDGE_CODEX_PCK_V1_ENABLED"
_PCK_MAX_LEN = 512

# Opt-in (default ON) fallback continuity for DSH openai-completions requests that carry
# neither `X-Dsh-Chat-Id` nor `prompt_cache_key`. Recovers a stable retained chat key across
# turns from `messages[]` alone, via an exact cryptographic prefix-hash match against a
# previously registered anchor -- scoped strictly to (principal_hash, model, cwd) so distinct
# conversations of the same principal can never collide or leak context into each other.
DSH_CONTINUITY_FALLBACK_FLAG = "BRIDGE_RESIDENT_CONTINUITY_FALLBACK_ENABLED"
_DSH_FALLBACK_SCOPE_DOMAIN = "muse-dsh-fallback/v1"
_DSH_FALLBACK_ANCHOR_TTL_S = 1800.0
_DSH_FALLBACK_ANCHOR_MAX_LINKS = 4096
# Process-wide one-shot anchor store: digest(scope, prior-turn messages) -> minted chain id.
# Independent from agy's tool-call-anchored `core.session_continuity.ContinuityIndex` (D2):
# this flow has no tool-call ids to anchor on, so it keys purely on exact message-history
# prefix equality within the (principal_hash, model, cwd) scope baked into every digest.
_DSH_FALLBACK_ANCHORS = PostTurnAnchorIndex(
    max_links=_DSH_FALLBACK_ANCHOR_MAX_LINKS, ttl_s=_DSH_FALLBACK_ANCHOR_TTL_S
)


class ResidentAuthError(Exception):
    def __init__(self, http_status: int = 401, code: str = "auth_required", message: str = "") -> None:
        super().__init__(message)
        self.http_status = http_status
        self.code = code


class ResidentRequestError(Exception):
    def __init__(self, http_status: int = 400, code: str = "invalid_request", message: str = "") -> None:
        super().__init__(message)
        self.http_status = http_status
        self.code = code


def validate_hmac_secret(secret: bytes) -> bytes:
    _fail_if(any((not isinstance(secret, bytes), len(secret) < 16)), ValueError("invalid_hmac_secret"))
    return secret


@dataclass(frozen=True, slots=True, kw_only=True)
class IdentityInputs:
    request: Mapping[str, object] = field(repr=False)
    headers: Mapping[str, str] | None = field(repr=False)
    extra: Mapping[str, object] | None = field(repr=False)
    secret: bytes = field(repr=False, compare=False)
    trusted_principal_hash: Any = ""
    scope: Any = ""
    subagent_id: Any = ""
    review_profile: str = "standard"
    protocol: str = ""
    require_auth: bool = False
    force_ephemeral: bool = False
    turn_id: str = ""

    def __post_init__(self) -> None:
        validate_hmac_secret(self.secret)

    def __repr__(self) -> str:
        return (
            f"IdentityInputs(trusted_principal_hash={self.trusted_principal_hash!r}, "
            f"scope={self.scope!r}, subagent_id={self.subagent_id!r}, "
            f"review_profile={self.review_profile!r}, protocol={self.protocol!r}, "
            f"require_auth={self.require_auth!r}, force_ephemeral={self.force_ephemeral!r}, turn_id={self.turn_id!r})"
        )


@dataclass(frozen=True, slots=True)
class ResidentIdentity:
    """Идентичность резидентной сессии и метаданные dual-run/rollback миграции.

    Контракт отката `ENFORCE=1 -> 0` (F-001 + F-102):
    - С персистентным `canon_version` (откат `ENFORCE=1 -> DUAL_RUN=1, ENFORCE=0`) или
      персистентным `legacy_scoped_session_id(_full)` (полный откат `ENFORCE=1 -> DUAL_RUN=0, ENFORCE=0`):
      0 rebase для сессий, рождённых в окне `ENFORCE=1` (передаются в `matches_scoped_session_id`).
    - Без обоих provenance-полей на одноколоночном legacy-хранилище: намеренный fail-safe
      одноразовый rebase для enforce-эпохальных сессий (0 потерь, 0 утечек, 0 коррупции;
      legacy-эпохальные сессии продолжают матчиться без rebase).
    """

    principal_hash: str
    conversation_id: str
    ephemeral: bool
    cache_key: str = field(repr=False)
    turn_id: str
    scope: str
    subagent_id: str
    scoped_session_id: str
    degradation_reason: str = ""
    scoped_session_id_full: str = field(default="", compare=False)
    canon_version: str = field(default="", compare=False)
    legacy_scoped_session_id: str = field(default="", compare=False)
    legacy_scoped_session_id_full: str = field(default="", compare=False)
    canon_scoped_session_id: str = field(default="", compare=False)


def _valid_token(val: object) -> bool:
    return all((isinstance(val, str), bool(val), len(cast(str, val)) <= 4096, all(32 <= ord(c) != 127 and not 0xD800 <= ord(c) <= 0xDFFF for c in cast(str, val)))) if isinstance(val, str) else False


def _valid_optional_str(val: object) -> bool:
    return all((isinstance(val, str), any((not val, _valid_token(val)))))


_SHADOW_CANON_ERRORS = (ValueError, TypeError, RecursionError)
_identity_mismatch_lock = threading.Lock()
_identity_mismatch_hook_errors = 0


def identity_mismatch_hook_error_count() -> int:
    """Return cumulative count of swallowed identity `on_mismatch` hook errors."""
    with _identity_mismatch_lock:
        return _identity_mismatch_hook_errors


def _legacy_hmac_full(secret: bytes, parts: list[str]) -> str:
    payload = json.dumps(parts, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def _canon_hmac_parts(
    secret: bytes, parts: list[str], *, use_enforce: bool
) -> tuple[str, bool]:
    if use_enforce:
        return domain_hmac(secret, "resident_identity", parts), False
    try:
        return domain_hmac(secret, "resident_identity", parts), False
    except _SHADOW_CANON_ERRORS:
        return "", True


def _identity_hmac_drift(
    secret: bytes, parts: list[str], legacy_full: str, canon_failed: bool
) -> bool:
    if canon_failed:
        return True
    try:
        canon_parts = [canonical_str(part) for part in parts]
    except _SHADOW_CANON_ERRORS:
        return True
    return not safe_compare_digest(legacy_full, _legacy_hmac_full(secret, canon_parts))


def _notify_identity_mismatch(
    callback: Callable[[DualDigestResult], None] | None,
    result: DualDigestResult,
) -> None:
    global _identity_mismatch_hook_errors
    if not result.mismatch or callback is None:
        return
    try:
        callback(result)
    except Exception:
        with _identity_mismatch_lock:
            _identity_mismatch_hook_errors += 1


def compute_scoped_hmac_dual(
    secret: bytes,
    parts: list[str],
    *,
    dual_run: bool | None = None,
    enforce: bool | None = None,
    on_mismatch: Callable[[DualDigestResult], None] | None = None,
) -> DualDigestResult:
    """Shadow-safe dual HMAC for `resident_identity` (parity with `compute_dual_digest`)."""
    use_enforce = is_canon_hash_enforce_enabled() if enforce is None else bool(enforce)
    use_dual = is_canon_hash_dual_run_enabled() if dual_run is None else bool(dual_run)
    legacy_full = _legacy_hmac_full(secret, parts)
    canon_full, mismatch = "", False
    if use_dual or use_enforce:
        canon_full, canon_failed = _canon_hmac_parts(
            secret, parts, use_enforce=use_enforce
        )
        mismatch = _identity_hmac_drift(secret, parts, legacy_full, canon_failed)
    result = DualDigestResult(
        domain="resident_identity",
        legacy_digest=legacy_full,
        canon_digest=canon_full,
        active_digest=canon_full if use_enforce else legacy_full,
        canon_version=CANON_VERSION if canon_full else "",
        dual_run=use_dual,
        enforce=use_enforce,
        mismatch=mismatch,
    )
    _notify_identity_mismatch(on_mismatch, result)
    return result


def _hmac_scoped(
    secret: bytes, parts: list[str]
) -> tuple[str, str, str, str, str, str]:
    """Возвращает `(active_id, active_full_64, canon_version, legacy_32, legacy_64, canon_64)`."""
    dual = compute_scoped_hmac_dual(secret, parts)
    legacy_full = dual.legacy_digest
    legacy_short = legacy_full[:32]
    canon_full = dual.canon_digest
    if dual.enforce:
        return (
            canon_full,
            canon_full,
            dual.canon_version,
            legacy_short,
            legacy_full,
            canon_full,
        )
    return (
        legacy_short,
        legacy_full,
        dual.canon_version,
        legacy_short,
        legacy_full,
        canon_full,
    )


def _legacy_identity_ids(identity: ResidentIdentity) -> tuple[str, str]:
    leg32 = identity.legacy_scoped_session_id
    leg64 = identity.legacy_scoped_session_id_full
    if not (leg32 or leg64 or identity.canon_version):
        leg32 = identity.scoped_session_id
        leg64 = identity.scoped_session_id_full if len(identity.scoped_session_id_full) == 64 else ""
    return leg32, leg64


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _canon_identity_id(identity: ResidentIdentity) -> str:
    if (
        identity.canon_version == CANON_VERSION
        and len(identity.canon_scoped_session_id) == 64
    ):
        return identity.canon_scoped_session_id
    return ""


def _real_identity_ids(
    identity: ResidentIdentity,
    *,
    use_enforce: bool,
    allow_canon_rollback: bool = False,
) -> tuple[str, ...]:
    canon_64 = (
        _canon_identity_id(identity) if (use_enforce or allow_canon_rollback) else ""
    )
    leg32, leg64 = _legacy_identity_ids(identity)
    raw = (canon_64, leg32, leg64) if canon_64 else (leg32, leg64)
    return tuple(v for v in raw if v)


def _matches_any(value: str, candidates: tuple[str, ...]) -> bool:
    return any(safe_compare_digest(value, candidate) for candidate in candidates)


def _matches_legacy_provenance(
    identity: ResidentIdentity, stored_legacy_id: str
) -> bool:
    if not _nonempty_str(stored_legacy_id):
        return False
    leg_candidates = tuple(v for v in _legacy_identity_ids(identity) if v)
    return _matches_any(stored_legacy_id, leg_candidates)


def matches_scoped_session_id(
    stored_id: str,
    identity: ResidentIdentity,
    *,
    enforce: bool | None = None,
    stored_canon_version: str = "",
    stored_legacy_id: str = "",
) -> bool:
    """Dual-read и rollback-сопоставление `scoped_session_id` (никогда `canon[:32]`).

    Контракт отката `ENFORCE=1 -> 0` (F-001 + F-102):
    - `enforce=True`: `(canon_64, legacy_32, legacy_64)` (dual-read для pre-migration записей).
    - `enforce=False` без provenance (`stored_canon_version=""`, `stored_legacy_id=""`):
      строго `(legacy_32, legacy_64)`; shadow `canon_scoped_session_id` не авторитетен (`F-001`).
    - `enforce=False` с provenance (0 rebase для enforce-эпохальных сессий):
      `stored_canon_version == CANON_VERSION` при откате в `DUAL_RUN=1, ENFORCE=0` сверяет `stored_id`
      с `canon_64`; непустой `stored_legacy_id` при полном откате `DUAL_RUN=0, ENFORCE=0` сверяется
      с `(legacy_32, legacy_64)` (только при непустом `stored_id`).
    - Одноколоночное legacy-хранилище без provenance при `ENFORCE=1 -> 0`: намеренный fail-safe
      одноразовый rebase для enforce-эпохальных сессий (0 потерь, 0 утечек, 0 коррупции;
      legacy-эпохальные сессии продолжают матчиться без rebase).
    """
    if not _nonempty_str(stored_id):
        return False
    use_enforce = is_canon_hash_enforce_enabled() if enforce is None else bool(enforce)
    allow_canon = not use_enforce and stored_canon_version == CANON_VERSION
    candidates = _real_identity_ids(
        identity, use_enforce=use_enforce, allow_canon_rollback=allow_canon
    )
    if _matches_any(stored_id, candidates):
        return True
    if not use_enforce:
        return _matches_legacy_provenance(identity, stored_legacy_id)
    return False


def _ephemeral_identity(inputs: IdentityInputs, principal: str, conversation_id: str, reason: str) -> ResidentIdentity:
    return ResidentIdentity(principal, conversation_id, True, "", inputs.turn_id, inputs.scope, inputs.subagent_id, uuid.uuid4().hex, reason)


def _validate_principal(inputs: IdentityInputs) -> str:
    _fail_if(not all(_valid_optional_str(v) for v in (inputs.scope, inputs.subagent_id)), ResidentRequestError(400, "invalid_request"))
    raw = inputs.trusted_principal_hash
    absent = raw in (None, "")
    principal_err: Exception = ResidentAuthError(401, "auth_required") if bool(inputs.require_auth) else ResidentRequestError(400, "invalid_principal_hash")
    _fail_if(all((not absent, not _valid_token(raw))), principal_err)
    principal = raw if isinstance(raw, str) else ""
    _fail_if(all((not principal, bool(inputs.require_auth))), ResidentAuthError(401, "auth_required"))
    return principal


def derive_pck_digest_full(secret: bytes, key: str) -> str:
    """Полный 64-hex HMAC-дайджест `prompt_cache_key`."""
    return hmac.new(secret, b"pck_v1_log\0" + key.encode("utf-8"), hashlib.sha256).hexdigest()


def derive_pck_digest(secret: bytes, key: str) -> str:
    """Короткий HMAC-дайджест `prompt_cache_key` для логов (сырой ключ не раскрывается)."""
    return derive_pck_digest_full(secret, key)[:16]


def is_pck_v1_enabled() -> bool:
    """Kill-switch opt-in аффинити по `prompt_cache_key` (`dynamic_config.json > env > False`)."""
    return read_gigarc_bool(CODEX_PCK_V1_FLAG, resolve_hub_dynamic_config(None), default=False)


def _zero_canon_identity(inputs: IdentityInputs, principal: str, conv: str, keyed: bool) -> ResidentIdentity:
    """Keyed Zero-Canon (kill-switch ON, валидный chat_id) либо 100% legacy эфемерная идентичность."""
    if keyed and is_zero_canon_keyed_resident_enabled():
        sid, full, ver, leg32, leg64, canon64 = _hmac_scoped(inputs.secret, ["zc_v1", inputs.scope, principal, inputs.subagent_id, inputs.review_profile, conv])
        return ResidentIdentity(principal, conv, False, "", inputs.turn_id, inputs.scope, inputs.subagent_id, sid, "zero_canon_keyed", full, ver, leg32, leg64, canon64)
    return _ephemeral_identity(inputs, principal, conv, "zero_canon_ephemeral")


def is_resident_continuity_fallback_enabled() -> bool:
    """Kill-switch for DSH keyless-continuity fallback (`dynamic_config.json > env > True`)."""
    return read_gigarc_bool(DSH_CONTINUITY_FALLBACK_FLAG, resolve_hub_dynamic_config(None), default=True)


def _dsh_fallback_scope(principal_hash: str, model: str, cwd: str) -> str:
    """Scope string binding the fallback anchor strictly to (principal_hash, model, cwd)."""
    return "\x1f".join((_DSH_FALLBACK_SCOPE_DOMAIN, principal_hash, model, cwd))


def _dsh_fallback_messages(inputs: IdentityInputs) -> list[object] | None:
    raw = inputs.request.get("messages")
    return cast(list[object], raw) if isinstance(raw, list) and raw else None


def _dsh_fallback_text(value: object) -> str:
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _dsh_fallback_identity(inputs: IdentityInputs, principal: str) -> ResidentIdentity | None:
    """Recover (or mint) a stable chat key from ``messages[]`` alone; ``None`` defers to ephemeral.

    HARD SAFETY INVARIANT: binding to a retained key requires ``len(messages) >= 2`` AND an
    exact cryptographic prefix-hash match of ``messages[:-1]`` against a previously registered
    anchor, scoped strictly to ``(principal_hash, model, cwd)``. Turn 1 (``len(messages) == 1``)
    and any unmatched or diverged history always mint a fresh, independent chat key, so
    unrelated conversations of the same principal can never collide or leak context.
    """
    messages = _dsh_fallback_messages(inputs)
    if messages is None or not principal:
        return None
    model = _dsh_fallback_text(inputs.request.get("model"))
    if not model:
        return None
    cwd = _dsh_fallback_text(inputs.request.get("cwd"))
    scope = _dsh_fallback_scope(principal, model, cwd)
    now = time.monotonic()
    chain: str | None = None
    if len(messages) >= 2:
        prefix_key = canonical_digest(messages[:-1], scope)
        claimed, _status = _DSH_FALLBACK_ANCHORS.claim(prefix_key, now)
        if isinstance(claimed, str):
            chain = claimed
    fresh = chain is None
    resolved_chain = uuid.uuid4().hex if fresh else cast(str, chain)
    # NOTE: the anchor for the NEXT turn's prefix match is deliberately NOT registered here.
    # The next request's `messages[:-1]` will be THIS turn's `messages` plus the assistant's
    # reply, which does not exist yet -- registering eagerly from `messages` alone can never
    # match a real subsequent request. See `register_dsh_fallback_post_turn_anchor`, called
    # only after the resident turn actually commits (core.stdio_resident.resident_runtime).
    reason = "dsh_fallback_minted" if fresh else "dsh_fallback_bound"
    sid, full, ver, leg32, leg64, canon64 = _hmac_scoped(
        inputs.secret, ["dsh_fallback_v1", inputs.scope, principal, inputs.subagent_id, resolved_chain]
    )
    return ResidentIdentity(principal, resolved_chain, False, "", inputs.turn_id, inputs.scope, inputs.subagent_id, sid, reason, full, ver, leg32, leg64, canon64)


def register_dsh_fallback_post_turn_anchor(
    principal_hash: str,
    model: str,
    cwd: str,
    request_messages: object,
    assistant_text: str,
    chain: str,
    *,
    tool_calls: object = None,
) -> None:
    """Register the DSH-fallback continuity anchor for the NEXT turn's prefix match.

    Call ONLY after the resident turn has actually committed (a real assistant reply exists):
    the anchor key is `digest(request_messages + [this turn's own assistant reply])`, which is
    exactly what the next request's `messages[:-1]` will equal if the client resends the full
    history. Registering before the reply is known would key on content that no real next
    request can ever reproduce, silently breaking continuity on every turn.
    """
    if not (is_resident_continuity_fallback_enabled() and principal_hash and chain):
        return
    if not (isinstance(request_messages, list) and request_messages):
        return
    model_s, cwd_s = _dsh_fallback_text(model), _dsh_fallback_text(cwd)
    if not model_s:
        return
    assistant_message: dict[str, object] = {"role": "assistant", "content": assistant_text}
    if tool_calls:
        assistant_message["tool_calls"] = tool_calls
    scope = _dsh_fallback_scope(principal_hash, model_s, cwd_s)
    key = canonical_digest([*cast(list[object], request_messages), assistant_message], scope)
    _ = _DSH_FALLBACK_ANCHORS.register(key, chain, time.monotonic())


def _no_chat_identity(inputs: IdentityInputs, principal: str) -> ResidentIdentity:
    """Идентичность без валидного chat_id: `pck_v1`, иначе DSH-fallback по `messages[]`, иначе эфемерная."""
    raw_pck = inputs.request.get("prompt_cache_key")
    pck_present = isinstance(raw_pck, str) and raw_pck.strip() != ""
    pck_ok = pck_present and _valid_token(raw_pck) and len(cast(str, raw_pck)) <= _PCK_MAX_LEN
    if pck_ok and is_pck_v1_enabled():
        pck = cast(str, raw_pck)
        sid, full, ver, leg32, leg64, canon64 = _hmac_scoped(inputs.secret, ["pck_v1", inputs.scope, principal, inputs.subagent_id, inputs.review_profile, pck])
        return ResidentIdentity(principal, "", False, derive_pck_digest(inputs.secret, pck), inputs.turn_id, inputs.scope, inputs.subagent_id, sid, "pck_v1_affinity", full, ver, leg32, leg64, canon64)
    if not pck_present and is_resident_continuity_fallback_enabled():
        fallback = _dsh_fallback_identity(inputs, principal)
        if fallback is not None:
            return fallback
    return _ephemeral_identity(inputs, principal, "", "missing_or_invalid_chat_id")


def resolve_resident_identity(inputs: IdentityInputs) -> ResidentIdentity:
    principal = _validate_principal(inputs)
    if not principal:
        return _ephemeral_identity(inputs, "", "", "unauthenticated_ephemeral")
    chat = resolve_chat_key(inputs.request, headers=inputs.headers, extra=inputs.extra, namespace="resident", sources=SOURCES_SESSION_ID, lenient=False)
    chat_valid = all((not chat.invalid, chat.keyed, _valid_token(chat.value)))
    conv = chat.value if chat_valid else ""
    if is_zero_canon_profile(inputs.review_profile):
        return _zero_canon_identity(inputs, principal, conv, chat_valid and not inputs.force_ephemeral)
    if inputs.force_ephemeral:
        return _ephemeral_identity(inputs, principal, conv, "forced_ephemeral")
    if not chat_valid:
        return _no_chat_identity(inputs, principal)
    raw_cache = inputs.request.get("prompt_cache_key")
    cache_key = derive_pck_digest(inputs.secret, raw_cache) if isinstance(raw_cache, str) and raw_cache else ""
    sid, full, ver, leg32, leg64, canon64 = _hmac_scoped(inputs.secret, [inputs.scope, principal, inputs.subagent_id, conv])
    return ResidentIdentity(principal, conv, False, cache_key, inputs.turn_id, inputs.scope, inputs.subagent_id, sid, "", full, ver, leg32, leg64, canon64)


def _identity_config(adapter: Any) -> tuple[bytes, str, bool, bool]:
    config_fn = getattr(adapter, "resident_identity_config", None)
    res = (_FALLBACK_SECRET, "", False, False)
    if callable(config_fn):
        try:
            secret, protocol, require_auth = cast(tuple[bytes, str, bool], config_fn())
            res = (secret, protocol, bool(require_auth), True)
        except Exception:
            pass
    return res


def _route_headers(route: Any) -> tuple[Any, Any]:
    handler = getattr(route, "handler", None)
    headers = getattr(handler, "headers", None) if handler is not None else getattr(route, "headers", None)
    return handler, headers


def _trusted_owner(route: Any, handler: Any, headers: Any) -> Any:
    host = getattr(route, "host", None)
    owner_fn = getattr(host, "owner_token_hash", None)
    legacy_owner_fn = getattr(host, "_owner_token_hash", None)
    out: Any = ""
    try:
        if callable(owner_fn):
            out = owner_fn(headers)
        elif callable(legacy_owner_fn):
            owner_handler = handler if handler is not None else SimpleNamespace(headers=headers)
            out = legacy_owner_fn(owner_handler)
    except Exception:
        out = ""
    return out


def _identity_extras(extra: Mapping[str, Any]) -> tuple[Any, Any, bool]:
    try:
        scope = extra.get("scope", "")
        subagent_id = extra.get("subagent_id", "")
    except Exception as exc:
        raise ResidentRequestError(400, "invalid_request") from exc
    try:
        force_ephemeral = bool(extra.get("force_ephemeral", False))
    except Exception:
        force_ephemeral = True
    return scope, subagent_id, force_ephemeral


def _nz(val: Any, default: Any) -> Any:
    res = val if val else default
    return res


_REVIEW_PROFILE_ALLOWLIST = frozenset({"standard", "zero-canon"})


def _resolve_review_profile(route: Any, handler: Any, extra: Mapping[str, Any]) -> str:
    """Precedence: extra > handler._review_profile > X-Review-Profile.

    The first candidate whose normalized value is allowlisted wins; unknown or
    non-string candidates fall through to the next one. 'standard' is returned
    only when no candidate is a valid allowlisted profile.
    """
    try:
        from_extra = extra.get("review_profile")
    except Exception:
        from_extra = None
    candidates = (from_extra, getattr(handler, "_review_profile", None), _header_val(route, "X-Review-Profile"))
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        normalized = candidate.strip().lower()
        if normalized in _REVIEW_PROFILE_ALLOWLIST:
            return normalized
    return "standard"


def populate_resident_ctx(route: Any, ctx: dict[str, Any], extra: Mapping[str, Any], *, adapter: Any = None) -> None:
    handler, headers = _route_headers(route)
    raw_owner = _trusted_owner(route, handler, headers)
    secret, protocol, require_auth, config_ok = _identity_config(adapter)
    scope, subagent_id, force_ephemeral = _identity_extras(extra)
    subagent_id = _nz(subagent_id, _header_val(route, "X-Subagent-Id").strip())
    identity = resolve_resident_identity(
        IdentityInputs(
            request=route.request,
            headers=headers,
            extra=extra,
            secret=secret,
            trusted_principal_hash=raw_owner,
            scope=scope,
            subagent_id=subagent_id,
            review_profile=_resolve_review_profile(route, handler, extra),
            protocol=protocol,
            require_auth=require_auth,
            force_ephemeral=any((force_ephemeral, not config_ok)),
            turn_id=str(_nz(ctx.get("requested_turn_id"), "")),
        )
    )
    ctx["resident_identity"] = identity
    ctx["owner_hash"] = raw_owner
    ctx["conversation_id"] = identity.conversation_id
    ctx["conversation_ephemeral"] = identity.ephemeral
    ctx["cache_key"] = "" if identity.ephemeral else identity.scoped_session_id


def _turn_ids_valid(route: Any, values: tuple[str, str]) -> bool:
    try:
        return all(route.host.validate_turn_id(value) for value in values if value)
    except Exception:
        return False


def _header_val(route: Any, name: str) -> str:
    _, headers = _route_headers(route)
    res = str(_nz(headers.get(name), "")) if callable(getattr(headers, "get", None)) else ""
    return res


def turn_ids_and_resident_ctx(route: Any, ctx: dict[str, Any], extra: dict[str, Any], *, adapter: Any = None) -> bool:
    requested_turn_id = str(_nz(_header_val(route, "X-Turn-Id"), _nz(extra.get("turn_id"), ""))).strip()
    resume_turn_id = str(_nz(_header_val(route, "X-Resume-Turn-Id"), _nz(extra.get("resume_turn_id"), ""))).strip()
    ctx["requested_turn_id"] = requested_turn_id
    ctx["resume_turn_id"] = resume_turn_id
    ok = True
    if not _turn_ids_valid(route, (requested_turn_id, resume_turn_id)):
        route.reject(400, "invalid_request", "invalid turn_id")
        ok = False
    elif getattr(adapter, "uses_resident_identity", False):
        try:
            populate_resident_ctx(route, ctx, extra, adapter=adapter)
        except (ResidentAuthError, ResidentRequestError) as err:
            route.reject(err.http_status, err.code, str(err))
            ok = False
    return ok
