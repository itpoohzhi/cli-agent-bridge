"""Загрузка неизменяемых цепочек моделей и отбор допустимых кандидатов."""

from __future__ import annotations

import json
import logging
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from types import MappingProxyType
from typing import Protocol, cast

from core import simple_yaml
from core.fallback_chain_overrides import parse_effort_override
from core.multimodal_input_policy import estimate_multimodal_input

try:  # PyYAML отсутствует в рабочем интерпретаторе моста: тогда — парсер на stdlib.
    import yaml
except ImportError:  # pragma: no cover - зависит от окружения
    yaml = None

_LOG = logging.getLogger(__name__)


class QuotaBreakerPort(Protocol):
    """Единственный внешний владелец состояния квотного cooldown."""

    def record_429(self, model_id: str, ttl_s: float, reason: str) -> None: ...
    def is_blocked(self, model_id: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class FallbackCandidate:
    """Метаданные одной фактической модели."""

    model: str
    cost_class: str
    context_window: int
    quota_scope: str = ""  # общая квота аккаунта/провайдера; "" — нет общего scope
    effort_override: str | None = None


def scope_key(candidate: FallbackCandidate) -> str:
    """Ключ breaker для общей квоты аккаунта/провайдера; пустая строка — нет scope."""
    return f"scope:{candidate.quota_scope}" if candidate.quota_scope else ""


def quota_pair_key(candidate: FallbackCandidate) -> str:
    """Scope-qualified ключ breaker для модели (model@quota_scope); пустая строка — нет scope."""
    return f"{candidate.model}@{candidate.quota_scope}" if candidate.quota_scope else ""


def candidate_blocked(breaker: QuotaBreakerPort, candidate: FallbackCandidate) -> bool:
    """Заблокирована модель (голый ключ — legacy), пара model@quota_scope либо весь quota_scope."""
    keys = (candidate.model, quota_pair_key(candidate), scope_key(candidate))
    return any(breaker.is_blocked(key) for key in keys if key)


@dataclass(frozen=True, slots=True, kw_only=True)
class FallbackChain:
    """Порядок кандидатов и контракт ответа алиаса."""

    candidates: tuple[FallbackCandidate, ...]
    declared_context_window: int
    disabled_target: str
    preserve_alias_in_response: bool
    exhausted_status_code: int
    effort_override: str | None = None
    strip_images: bool = False
    max_images: int | None = None
    default_output_tokens: int | None = None


def _positive_int(value: object, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _mapping(value: object, label: str) -> dict[str, object]:
    keys = cast(dict[object, object], value) if isinstance(value, dict) else None
    if keys is not None and all(isinstance(k, str) for k in keys):
        return cast(dict[str, object], value)
    raise ValueError(f"{label} must be a mapping with string keys")


def _name(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    return value


def _opt_bool(data: Mapping[str, object], key: str, default: bool) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be boolean")
    return value


def _opt_int(data: Mapping[str, object], key: str) -> int | None:
    value = data.get(key)
    return None if value is None else _positive_int(value, key)


def _candidate(raw: object) -> FallbackCandidate:
    data = _mapping(raw, "candidate")
    cost = _name(data.get("cost_class"), "candidate cost_class")
    if cost not in ("subscription", "paid"):
        raise ValueError("candidate cost_class must be subscription or paid")
    scope = data.get("quota_scope", "")
    if not isinstance(scope, str):
        raise ValueError("candidate quota_scope must be a string")
    model = _name(data.get("model"), "candidate model")
    ctx = _positive_int(data.get("context_window"), "candidate context_window")
    effort = parse_effort_override(data.get("effort_override"), "candidate")
    return FallbackCandidate(model, cost, ctx, scope.strip(), effort)


def _chain_candidates(
    data: Mapping[str, object],
) -> tuple[tuple[FallbackCandidate, ...], int, set[str]]:
    entries = data.get("candidates")
    if not isinstance(entries, list) or len(cast(list[object], entries)) < 2:
        raise ValueError("chain must contain at least two candidates")
    candidates = tuple(_candidate(e) for e in cast(list[object], entries))
    declared = _positive_int(data.get("declared_context_window"), "chain context")
    if declared > min(c.context_window for c in candidates):
        raise ValueError("declared_context_window exceeds minimum candidate context_window")
    models = {c.model for c in candidates}
    if len(models) != len(candidates):
        raise ValueError("chain candidates must have distinct model IDs")
    return candidates, declared, models


def _chain(raw: object, env: Mapping[str, str]) -> FallbackChain:
    data = _mapping(raw, "chain")
    candidates, declared, models = _chain_candidates(data)
    disabled = data.get("disabled_target", candidates[0].model)
    if not isinstance(disabled, str) or disabled not in models:
        raise ValueError("chain disabled_target must name a candidate")
    status = data.get("exhausted_status_code")
    if status is None:
        status = int(env.get("BRIDGE_FALLBACK_EXHAUSTED_STATUS", "429"))
    if not isinstance(status, int) or status not in (429, 503):
        raise ValueError("chain exhausted_status_code must be 429 or 503")
    return FallbackChain(
        candidates=candidates, declared_context_window=declared, disabled_target=disabled,
        preserve_alias_in_response=_opt_bool(data, "preserve_alias_in_response", True),
        exhausted_status_code=status,
        effort_override=parse_effort_override(data.get("effort_override"), "chain"),
        strip_images=_opt_bool(data, "strip_images", False),
        max_images=_opt_int(data, "max_images"),
        default_output_tokens=_opt_int(data, "default_output_tokens"),
    )


def _positive(env: Mapping[str, str], key: str, default: float) -> float:
    value = float(env.get("BRIDGE_FALLBACK_" + key, str(default)))
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"BRIDGE_FALLBACK_{key} must be positive and finite")
    return value


def _input_chars(request: Mapping[str, object], cpt: float) -> int:
    """Точный len() для строкового content; для блоков/изображений — делегат в multimodal."""
    total = 0.0
    messages = request.get("messages", ())
    if not isinstance(messages, (list, tuple)):
        raise ValueError("messages must be a list")
    for raw in cast(Sequence[object], messages):
        message = _mapping(raw, "message")
        content = message.get("content")
        if isinstance(content, str):
            total += len(content)
        elif content is not None:
            estimate = estimate_multimodal_input(content, chars_per_token=cpt)
            total += estimate.estimated_input_tokens * cpt
        if message.get("tool_calls"):
            total += len(json.dumps(message["tool_calls"], ensure_ascii=False))
    if request.get("tools"):
        total += len(json.dumps(request["tools"], ensure_ascii=False))
    return math.ceil(total)


def _output_tokens(chain: FallbackChain, request: Mapping[str, object]) -> int:
    """Явный max_tokens клиента приоритетен; иначе — дефолт выходного бюджета алиаса."""
    raw = request.get("max_tokens")
    if raw is None:
        raw = request.get("max_completion_tokens")
    if raw is None:
        return chain.default_output_tokens or 0
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < 0:
        raise ValueError("max_tokens must be a nonnegative integer")
    return raw


@dataclass(frozen=True, slots=True, kw_only=True)
class FallbackCatalog:
    """Каталог и настройки отбора, не содержащие собственного состояния квот."""

    chains: Mapping[str, FallbackChain]
    quota_rules: Mapping[str, tuple[str, ...]]
    max_hops: int
    total_budget_s: float
    attempt_first_byte_timeout_s: float
    chars_per_token: float
    allow_paid: bool

    def select_candidates(
        self, alias: str, request: Mapping[str, object], breaker: QuotaBreakerPort
    ) -> tuple[FallbackCandidate, ...]:
        """Применяет стоимость, контекст и breaker до ограничения числа попыток."""
        chain = self.chains[alias]
        output = _output_tokens(chain, request)
        chars = _input_chars(request, self.chars_per_token)
        needed = math.ceil(chars / self.chars_per_token) + output
        budget_hops = int(self.total_budget_s / self.attempt_first_byte_timeout_s)
        hops = min(self.max_hops, budget_hops)
        selected = (
            c for c in chain.candidates
            if (c.cost_class != "paid" or self.allow_paid) and c.context_window >= needed and not candidate_blocked(breaker, c)
        )
        return tuple(islice(selected, hops))


def _merge_rules(target: dict[str, tuple[str, ...]], raw: object) -> None:
    for key, values in _mapping(raw, "quota_rules").items():
        if key not in ("body_patterns", "error_codes", "reset_body_patterns"):
            raise ValueError(f"unknown quota_rules field: {key}")
        if not isinstance(values, list) or any(not isinstance(v, str) for v in cast(list[object], values)):
            raise ValueError(f"quota_rules.{key} must be a list of strings")
        target[key] = tuple(dict.fromkeys((*target.get(key, ()), *cast(list[str], values))))


def _yaml_errors() -> tuple[type[Exception], ...]:
    return (ValueError,) if yaml is None else (ValueError, yaml.YAMLError)


def _parse_document(path: Path) -> object:
    text = path.read_text(encoding="utf-8")
    try:
        if yaml is None:
            return simple_yaml.loads(text)
        return cast(object, yaml.safe_load(text))
    except _yaml_errors() as exc:
        raise ValueError(f"invalid fallback YAML: {path.name}") from exc


def _load_documents(
    root: Path, env: Mapping[str, str]
) -> tuple[dict[str, FallbackChain], dict[str, tuple[str, ...]]]:
    chains: dict[str, FallbackChain] = {}
    rules: dict[str, tuple[str, ...]] = {}
    if root.exists() and not root.is_dir():
        raise ValueError("fallback chains path must be a directory")
    for path in sorted((*root.glob("*.yaml"), *root.glob("*.yml"))):
        data = _mapping(_parse_document(path), "document")
        _merge_rules(rules, data.get("quota_rules", {}))
        for alias, raw in _mapping(data.get("chains", {}), "chains").items():
            alias = _name(alias, "chain alias")
            if alias in chains:
                raise ValueError(f"duplicate chain alias: {alias}")
            chains[alias] = _chain(raw, env)
    return chains, rules


def load_chains(
    chains_dir: str | Path | None = None, *, env: Mapping[str, str] | None = None
) -> FallbackCatalog:
    """Загружает YAML безопасно; отсутствие каталога не создаёт новых алиасов."""
    environ = os.environ if env is None else env
    raw_dir = chains_dir if chains_dir is not None else environ.get("BRIDGE_FALLBACK_CHAINS_PATH", "./fallback_chains.d")
    chains, rules = _load_documents(Path(raw_dir), environ)
    return _build_catalog(chains, rules, environ)


def empty_catalog(env: Mapping[str, str] | None = None) -> FallbackCatalog:
    """Каталог без алиасов с дефолтными параметрами (безопасный откат при битом конфиге)."""
    return _build_catalog({}, {}, {} if env is None else env)


def _build_catalog(
    chains: dict[str, FallbackChain], rules: dict[str, tuple[str, ...]], environ: Mapping[str, str]
) -> FallbackCatalog:
    max_hops = _positive_int(int(environ.get("BRIDGE_FALLBACK_MAX_HOPS", "4")), "max_hops")
    timeout, budget = _positive(environ, "ATTEMPT_FIRST_BYTE_TIMEOUT_S", 30), _positive(environ, "TOTAL_BUDGET_S", 120)
    if max_hops * timeout > budget:
        _LOG.warning("Fallback max_hops exceeds total budget; selection capped")
    return FallbackCatalog(
        chains=MappingProxyType(chains), quota_rules=MappingProxyType(rules),
        max_hops=max_hops, total_budget_s=budget, attempt_first_byte_timeout_s=timeout,
        chars_per_token=_positive(environ, "CHARS_PER_TOKEN", 3.0),
        allow_paid=environ.get("BRIDGE_FALLBACK_ALLOW_PAID", "false").strip().lower() == "true",
    )
