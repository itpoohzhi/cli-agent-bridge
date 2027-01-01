"""Манифесты провайдеров `providers.d/*.yaml`: загрузка, валидация, смарт-дефолты (слой A).

Манифест пишет человек один раз на бинарник/мост; модели внутри него — забота машины.
Модуль чистый: `validate_manifest` принимает уже распарсенный `dict`, ничего не читает
и не бросает исключений — результат содержит slug'и ошибок класса I (без пользовательских
данных) и нормализованный неизменяемый `ProviderManifest`.

Набор допустимых ключей берётся из JSON Schema
(`providers.d/_schema/provider-manifest.schema.json`): схема закрыта, неизвестный ключ на
любом уровне — `provider_key_unknown`. Вид `kind` разрешается только через реестр,
переданный вызывающим (`adapters.ADAPTER_KINDS`); манифест может лишь *сужать* жёсткие
ограничения вида (`KindConstraints`), но не расширять их.

Защита от инъекций CLI-аргументов (F-001): шаблоны `argv` — списки без shell
(`shell=True` недопустим), разрешены только плейсхолдеры `{model}`, `{slot}`, `{effort}`,
`{prompt}`, `{uuid4}`; `{prompt}` — отдельный элемент; значения подстановок проходят
regex при рендере (`render_argv`); executable — абсолютный путь внутри allowlist
каталогов (`BRIDGE_DIRECT_EXEC_DIRS`) и не shell-интерпретатор.

Эксплуатационные параметры (все — env с безопасными дефолтами):
`BRIDGE_PROVIDERS_DIR`, `BRIDGE_PROVIDER_REMOTE_BASE_URL_ENABLED`,
`BRIDGE_DIRECT_EXEC_DIRS`, `BRIDGE_DIRECT_FORBIDDEN_SHELLS`, `BRIDGE_DIRECT_ARG_PATTERN`,
`BRIDGE_DIRECT_PROMPT_DASH_GUARD`, `BRIDGE_DEFAULT_*` смарт-дефолтов (см. `Defaults`).
"""

from __future__ import annotations

import fnmatch
import json
import os
import posixpath
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, cast

from core import url_origin_policy as _origin_policy
from core.backend_adapter import (
    EFFORT_LEVELS,
    PASSTHROUGH_KIND,
    AllowEntry,
    KindConstraints,
)
from core.manifest_validation import (
    ManifestContext,
    ManifestErrors as _Errors,
    ManifestHeader,
    ManifestInput,
    ManifestValidationPorts,
    manifest_limits,
    manifest_routing,
    manifest_section,
    validate_manifest_stages,
)
from core.param_adapter import GLOBAL_WHITELIST
from core.route_attempts import ALLOWED_FAILOVER_STATUSES
from core.routing_schema import RoutingConfig

MANIFEST_VERSION = 1
PROVIDER_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
QUOTA_GROUP_RE = re.compile(r"[a-z0-9-]{1,48}")
LOOPBACK_HOSTS = _origin_policy.LOOPBACK_HOSTS
PLACEHOLDERS = ("model", "slot", "effort", "prompt", "uuid4")
_PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")
FAMILY_RULE_TYPES = ("exact_map", "owned_by", "prefix")
DISCOVERY_METHODS = ("http", "cli", "static")
EFFORT_FIELDS = ("reasoning_effort", "effort", "none")
DEFAULT_EXEC_DIRS = (
    "~/.local/bin",
    "~/.config/*-launch",
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/usr/bin",
)
DEFAULT_FORBIDDEN_SHELLS = ("sh", "bash", "zsh", "dash", "fish", "csh", "tcsh", "ksh")
DEFAULT_ARG_PATTERN = r"[A-Za-z0-9._:/-]{1,128}"
SCHEMA_RELATIVE = ("providers.d", "_schema", "provider-manifest.schema.json")
_TRUE = ("1", "true", "yes", "on")


class ManifestError(ValueError):
    """Ошибка манифеста; `slug` — короткая причина класса I."""

    def __init__(self, slug: str) -> None:
        super().__init__(slug)
        self.slug = slug


@dataclass(frozen=True)
class Defaults:
    """Смарт-дефолты манифеста; значения по умолчанию переопределяются через env."""

    max_concurrent: int = 1
    timeout_s: float = 180.0
    tool_emulation: bool = True
    priority: int = 100
    refresh_interval_s: float = 900.0
    ondemand_timeout_s: float = 10.0
    discovery_timeout_s: float = 5.0
    efforts: Tuple[str, ...] = ("high",)
    default_effort: str = "high"
    context_window: int = 200000
    max_tokens: int = 32000
    probe_effort_ladder: Tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
    probe_max_parallel: int = 1
    probe_retry_backoff_s: Tuple[float, ...] = (300.0, 1800.0, 7200.0)
    probe_rate_limited_backoff_s: float = 900.0

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Defaults":
        """Смарт-дефолты с переопределением `BRIDGE_DEFAULT_<ПОЛЕ>` (скаляры)."""
        source = os.environ if env is None else env
        base = cls()
        values: Dict[str, Any] = {}
        for name, current in (
            ("max_concurrent", base.max_concurrent),
            ("timeout_s", base.timeout_s),
            ("priority", base.priority),
            ("context_window", base.context_window),
            ("max_tokens", base.max_tokens),
        ):
            raw = source.get("BRIDGE_DEFAULT_" + name.upper())
            if raw:
                try:
                    values[name] = type(current)(raw)
                except ValueError:
                    pass
        raw_tools = source.get("BRIDGE_DEFAULT_TOOL_EMULATION")
        if raw_tools:
            values["tool_emulation"] = raw_tools.strip().lower() in _TRUE
        return cls(**values)


@dataclass(frozen=True)
class BridgeTransport:
    """Как мост :9882 исполняет ход (компилируется в `backends.<id>`)."""

    base_url: Optional[str] = None
    api_key_env: Optional[str] = None
    wrapper: Optional[str] = None
    proxy_port: Optional[int] = None
    options: Mapping[str, Any] = field(default_factory=dict)
    idle_timeout_s: Optional[float] = None
    safety_cap_s: Optional[float] = None


@dataclass(frozen=True)
class DirectCli:
    executables: Tuple[str, ...] = ()
    argv_by_executable: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)
    prompt_via: str = "argv"
    output: Mapping[str, Any] = field(default_factory=lambda: {"format": "text"})


@dataclass(frozen=True)
class TransportDirect:
    """Как потребители вне моста вызывают модель напрямую."""

    type: str = "cli"
    cli: Optional[DirectCli] = None
    http: Optional[Mapping[str, Any]] = None


@dataclass(frozen=True)
class TransportConfig:
    bridge: Optional[BridgeTransport] = None
    direct: Optional[TransportDirect] = None


@dataclass(frozen=True)
class LimitsConfig:
    max_concurrent: int = 1
    quota_group: str = ""
    pin_required: bool = False
    timeout_s: float = 180.0


@dataclass(frozen=True)
class FingerprintConfig:
    binary_path: Optional[str] = None
    binary_sha256: Optional[str] = None
    version: Optional[str] = None
    version_cmd: Optional[Tuple[str, ...]] = None
    http_version_path: Optional[str] = None
    native_binary_path: Optional[str] = None
    native_binary_sha256: Optional[str] = None


@dataclass(frozen=True)
class DiscoveryConfig:
    method: str = "static"
    http: Optional[Mapping[str, Any]] = None
    cli: Optional[Mapping[str, Any]] = None
    static: Tuple[str, ...] = ()
    include: Tuple[str, ...] = ()
    exclude: Tuple[str, ...] = ()
    strip_suffixes: Tuple[str, ...] = ()
    canonical_map: Mapping[str, str] = field(default_factory=dict)
    refresh_interval_s: float = 900.0
    ondemand_timeout_s: float = 10.0
    timeout_s: float = 5.0


@dataclass(frozen=True)
class FamilyRule:
    type: str = "exact_map"
    exact_map: Mapping[str, str] = field(default_factory=dict)
    owned_by: Optional[str] = None
    prefix_verified: bool = False
    prefix_map: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ModelsDefaults:
    efforts: Tuple[str, ...] = ("high",)
    default_effort: str = "high"
    context_window: int = 200000
    max_tokens: int = 32000
    probe_effort_ladder: Tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class ModelRule:
    """Зафиксированные человеком поля модели (`models_overrides.<id>`)."""

    model_id: str
    fields: Mapping[str, Any] = field(default_factory=dict)

    @property
    def efforts_pin(self) -> Optional[Tuple[str, ...]]:
        pin = self.fields.get("efforts_pin")
        return tuple(pin) if pin else None


@dataclass(frozen=True)
class ParamsConfig:
    effort_field: str = "reasoning_effort"
    effort_map: Mapping[str, Any] = field(default_factory=dict)
    adaptive_whitelist: Tuple[str, ...] = tuple(GLOBAL_WHITELIST)
    strip_always: Tuple[str, ...] = ()
    tool_emulation: bool = True
    cache_control_strategy: Optional[str] = None
    input_includes_cache: Optional[bool] = None
    nonstream_via_stream: Optional[bool] = None


@dataclass(frozen=True)
class ProbeConfig:
    enabled: bool = True
    max_parallel: int = 1
    retry_backoff_s: Tuple[float, ...] = (300.0, 1800.0, 7200.0)
    rate_limited_backoff_s: float = 900.0


@dataclass(frozen=True)
class FailoverConfig:
    """Per-provider opt-in отказов слота сверх глобальных {401, 429, 503}.

    `message_markers` — декларативные маркеры исчерпания в сообщении ошибки
    конкретного провайдера (ядро своих маркеров не держит). `pool`/`pool_label`
    группируют независимые слоты для сводной ошибки 429, не смешиваясь с
    `limits.quota_group` учёта квот (у независимых аккаунтов он разный).
    """

    statuses: Tuple[int, ...] = ()
    error_types: Tuple[str, ...] = ()
    message_markers: Tuple[str, ...] = ()
    pool: str = ""
    pool_label: str = ""
    quota_failover_opt_in: bool = False


def failover_backend_entry(failover: Any) -> Dict[str, Any]:
    """Единая генерация `failover_*` записи бэкенда для обоих компиляторов fleet."""
    statuses = getattr(failover, "statuses", ()) if failover is not None else ()
    if not statuses:
        return {}
    entry: Dict[str, Any] = {"failover_statuses": list(statuses)}
    for key, values in (
        ("failover_error_types", getattr(failover, "error_types", ())),
        ("failover_message_markers", getattr(failover, "message_markers", ())),
    ):
        if values:
            entry[key] = list(values)
    for key, value in (
        ("failover_pool", getattr(failover, "pool", "")),
        ("failover_pool_label", getattr(failover, "pool_label", "")),
    ):
        if value:
            entry[key] = value
    if getattr(failover, "quota_failover_opt_in", False) is True:
        entry["quota_failover_opt_in"] = True
    return entry


def limits_backend_entry(limits: Any) -> Dict[str, Any]:
    """Единая генерация `quota_group` записи бэкенда для обоих компиляторов fleet.

    Пустая/нестроковая группа не пишется: рантайм (`failover_from_mapping`) трактует её
    как отсутствие группы и квотный failover не разрешает.
    """
    group = getattr(limits, "quota_group", "") if limits is not None else ""
    if isinstance(group, str) and group.strip():
        return {"quota_group": group.strip()}
    return {}


@dataclass(frozen=True)
class ProviderManifest:
    """Нормализованный неизменяемый манифест провайдера."""

    provider_id: str
    kind: str
    owned_by: str
    trust_profile: str = ""
    trusted_tool_sanitizer: bool = False
    enabled: bool = True
    required: bool = False
    priority: int = 100
    transport: TransportConfig = field(default_factory=TransportConfig)
    allow_base_url: Tuple[AllowEntry, ...] = ()
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    fingerprint: FingerprintConfig = field(default_factory=FingerprintConfig)
    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    family_rule: FamilyRule = field(default_factory=FamilyRule)
    models_defaults: ModelsDefaults = field(default_factory=ModelsDefaults)
    models_overrides: Tuple[ModelRule, ...] = ()
    params: ParamsConfig = field(default_factory=ParamsConfig)
    probe: ProbeConfig = field(default_factory=ProbeConfig)
    manifest_version: int = MANIFEST_VERSION
    routing: RoutingConfig = field(default_factory=RoutingConfig)
    failover: FailoverConfig = field(default_factory=FailoverConfig)
    supports_staged_documents: bool = False
    bridge_only: bool = False

    @property
    def max_concurrent(self) -> int:
        return self.limits.max_concurrent

    @property
    def quota_group(self) -> str:
        return self.limits.quota_group

    def rule_for(self, model_id: str) -> Optional[ModelRule]:
        for rule in self.models_overrides:
            if rule.model_id == model_id:
                return rule
        return None


@dataclass(frozen=True)
class ManifestValidationResult:
    """Итог валидации: манифест (None при ошибках) и slug'и ошибок."""

    manifest: Optional[ProviderManifest]
    errors: Tuple[str, ...]

    @property
    def ok(self) -> bool:
        return self.manifest is not None and not self.errors


# ---- схема: закрытый набор ключей --------------------------------------------------


def schema_path() -> Path:
    base = Path(__file__).resolve().parents[1]
    return base.joinpath(*SCHEMA_RELATIVE)


_SCHEMA_CACHE: Dict[str, Any] = {}


def load_schema(path: Optional[Path] = None) -> Mapping[str, Any]:
    """JSON Schema манифеста (кэшируется по пути)."""
    target = Path(path) if path else schema_path()
    key = str(target)
    if key not in _SCHEMA_CACHE:
        _SCHEMA_CACHE[key] = json.loads(target.read_text(encoding="utf-8"))
    return _SCHEMA_CACHE[key]


def unknown_keys(doc: Any, schema: Mapping[str, Any], path: str = "") -> List[str]:
    """Пути ключей `doc`, которых нет в закрытых узлах `schema` (обход по `properties`)."""
    found: List[str] = []
    if isinstance(doc, Mapping):
        props = cast(Any, schema.get("properties"))
        extra = cast(Any, schema.get("additionalProperties", True))
        for key, value in doc.items():
            where = f"{path}.{key}" if path else str(key)
            if isinstance(props, Mapping) and key in props:
                found.extend(unknown_keys(value, cast(Any, props[key]), where))
            elif extra is False:
                found.append(where)
            elif isinstance(extra, Mapping):
                found.extend(unknown_keys(value, extra, where))
    elif isinstance(doc, list):
        items = schema.get("items")
        if isinstance(items, Mapping):
            for index, value in enumerate(doc):
                found.extend(unknown_keys(value, items, f"{path}[{index}]"))
    return found


# ---- вспомогательные парсеры --------------------------------------------------------


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _str_list(value: Any) -> Optional[Tuple[str, ...]]:
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return tuple(value)
    return None


def _str_map(value: Any) -> Optional[Dict[str, str]]:
    if isinstance(value, Mapping) and all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        return cast(Dict[str, str], dict(value))
    return None


def _exec_dirs(env: Mapping[str, str]) -> Tuple[str, ...]:
    raw = env.get("BRIDGE_DIRECT_EXEC_DIRS")
    if raw:
        return tuple(p for p in raw.split(":") if p)
    return DEFAULT_EXEC_DIRS


def _forbidden_shells(env: Mapping[str, str]) -> Tuple[str, ...]:
    raw = env.get("BRIDGE_DIRECT_FORBIDDEN_SHELLS")
    if raw:
        return tuple(p.strip() for p in raw.split(",") if p.strip())
    return DEFAULT_FORBIDDEN_SHELLS


def executable_allowed(path: str, env: Optional[Mapping[str, str]] = None) -> bool:
    """Executable после `expanduser`: абсолютный, нормализованный, в allowlist каталогов."""
    source = os.environ if env is None else env
    expanded = os.path.expanduser(path)
    if not posixpath.isabs(expanded) or posixpath.normpath(expanded) != expanded:
        return False
    if posixpath.basename(expanded) in _forbidden_shells(source):
        return False
    directory = posixpath.dirname(expanded)
    for pattern in _exec_dirs(source):
        if fnmatch.fnmatchcase(directory, os.path.expanduser(pattern)):
            return True
    return False


def argv_placeholders_valid(argv: Sequence[str]) -> bool:
    """Только известные плейсхолдеры; `{prompt}` — отдельный элемент argv."""
    for element in argv:
        names = _PLACEHOLDER_RE.findall(element)
        if any(name not in PLACEHOLDERS for name in names):
            return False
        if "{" in _PLACEHOLDER_RE.sub("", element) or "}" in _PLACEHOLDER_RE.sub(
            "", element
        ):
            return False
        if "prompt" in names and element != "{prompt}":
            return False
    return True


def render_argv(
    template: Sequence[str],
    values: Mapping[str, str],
    *,
    env: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """Подставляет значения в шаблон argv; без shell, `{prompt}` — один элемент.

    `{model}`, `{slot}`, `{effort}` проходят regex `BRIDGE_DIRECT_ARG_PATTERN`.
    Промпт, начинающийся с `-`, получает ведущий пробел (защита от option-injection),
    отключается `BRIDGE_DIRECT_PROMPT_DASH_GUARD=false`.
    """
    source = os.environ if env is None else env
    pattern = re.compile(source.get("BRIDGE_DIRECT_ARG_PATTERN") or DEFAULT_ARG_PATTERN)
    if not argv_placeholders_valid(template):
        raise ManifestError("provider_argv_placeholder_invalid")
    guard = (
        source.get("BRIDGE_DIRECT_PROMPT_DASH_GUARD", "true").strip().lower() in _TRUE
    )
    out: List[str] = []
    for element in template:
        if element == "{prompt}":
            prompt = str(values.get("prompt", ""))
            out.append(" " + prompt if guard and prompt.startswith("-") else prompt)
            continue

        def _sub(match: "re.Match[str]") -> str:
            name = match.group(1)
            if name == "uuid4":
                return str(uuid.uuid4())
            value = values.get(name)
            if not isinstance(value, str) or not pattern.fullmatch(value):
                raise ManifestError("provider_argv_value_invalid")
            return value

        out.append(_PLACEHOLDER_RE.sub(_sub, element))
    return out


def resolve_family(
    manifest: ProviderManifest, model_id: str
) -> Tuple[Optional[str], str]:
    """Семья модели по правилу манифеста: `(family|None, source)`; неоднозначно — `None`."""
    rule = manifest.family_rule
    if rule.type == "exact_map":
        family = rule.exact_map.get(model_id)
        return (family, "exact_map") if family else (None, "unmapped")
    if rule.type == "owned_by":
        return (rule.owned_by, "owned_by") if rule.owned_by else (None, "unmapped")
    if rule.type == "prefix" and rule.prefix_verified:
        families = {
            fam for pre, fam in rule.prefix_map.items() if model_id.startswith(pre)
        }
        if len(families) == 1:
            return next(iter(families)), "prefix"
        return (None, "ambiguous" if families else "unmapped")
    return None, "unmapped"


# ---- валидация ---------------------------------------------------------------------


def _parse_allow(
    raw: Any, env: Mapping[str, str], err: _Errors, *, remote_https_allowed: bool = False,
) -> Tuple[AllowEntry, ...]:
    """Allowlist базовых URL через единую политику origin (AD-002); отказ — slug класса I."""
    remote_enabled = (
        env.get("BRIDGE_PROVIDER_REMOTE_BASE_URL_ENABLED", "").strip().lower() in _TRUE
    )
    try:
        parsed = _origin_policy.parse_allow_entries(
            raw, remote_https_allowed=remote_https_allowed, env_remote_enabled=remote_enabled,
        )
    except _origin_policy.AllowlistPolicyError as exc:
        for slug in exc.slugs:
            err.add(slug)
        return ()
    return tuple(
        AllowEntry(
            cast(str, item["scheme"]), cast(str, item["host"]),
            cast(int, item["port"]), cast(str, item["path_prefix"]),
        )
        for item in parsed
    )


def _parse_direct(
    raw: Any, env: Mapping[str, str], err: _Errors
) -> Optional[TransportDirect]:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        err.add("provider_manifest_invalid")
        return None
    dtype = raw.get("type", "cli")
    if dtype not in ("cli", "http"):
        err.add("provider_manifest_invalid")
        return None
    cli: Optional[DirectCli] = None
    raw_cli = raw.get("cli")
    if raw_cli is not None:
        execs = (
            _str_list(raw_cli.get("executables")) if isinstance(raw_cli, dict) else None
        )
        argv_map = (
            raw_cli.get("argv_by_executable", {}) if isinstance(raw_cli, dict) else None
        )
        prompt_via = (
            raw_cli.get("prompt_via", "argv") if isinstance(raw_cli, dict) else None
        )
        output = (
            raw_cli.get("output", {"format": "text"})
            if isinstance(raw_cli, dict)
            else None
        )
        if (
            not execs
            or not isinstance(argv_map, dict)
            or prompt_via not in ("argv", "stdin")
            or not isinstance(output, dict)
        ):
            err.add("provider_manifest_invalid")
        else:
            for path in execs:
                if not executable_allowed(path, env):
                    err.add("provider_executable_forbidden")
            parsed_argv: Dict[str, Tuple[str, ...]] = {}
            for key, template in argv_map.items():
                items = _str_list(template)
                if key not in execs or items is None:
                    err.add("provider_manifest_invalid")
                    continue
                if not argv_placeholders_valid(items):
                    err.add("provider_argv_placeholder_invalid")
                parsed_argv[key] = items
            cli = DirectCli(execs, parsed_argv, prompt_via, dict(output))
    http = raw.get("http")
    if http is not None and not isinstance(http, dict):
        err.add("provider_manifest_invalid")
        http = None
    return TransportDirect(dtype, cli, dict(http) if http else None)


def _parse_discovery(raw: Any, defaults: Defaults, err: _Errors) -> DiscoveryConfig:
    if raw is None:
        return DiscoveryConfig(
            refresh_interval_s=defaults.refresh_interval_s,
            ondemand_timeout_s=defaults.ondemand_timeout_s,
            timeout_s=defaults.discovery_timeout_s,
        )
    if not isinstance(raw, dict):
        err.add("provider_manifest_invalid")
        return DiscoveryConfig()
    method = raw.get("method", "static")
    if method not in DISCOVERY_METHODS:
        err.add("provider_discovery_invalid")
        method = "static"
    http, cli = raw.get("http"), raw.get("cli")
    for part in (http, cli):
        if part is not None and not isinstance(part, dict):
            err.add("provider_discovery_invalid")
    if method == "http" and not isinstance(http, dict):
        err.add("provider_discovery_invalid")
    if method == "cli":
        argv = _str_list(cli.get("argv")) if isinstance(cli, dict) else None
        if not argv or not argv_placeholders_valid(argv):
            err.add(
                "provider_argv_placeholder_invalid"
                if argv
                else "provider_discovery_invalid"
            )
    static = _str_list(raw.get("static")) if raw.get("static") is not None else ()
    include = _str_list(raw.get("include", []))
    exclude = _str_list(raw.get("exclude", []))
    canonical = raw.get("canonical_id", {})
    strip = (
        _str_list(canonical.get("strip_suffixes", []))
        if isinstance(canonical, dict)
        else None
    )
    cmap = _str_map(canonical.get("map", {})) if isinstance(canonical, dict) else None
    if None in (static, include, exclude, strip, cmap):
        err.add("provider_discovery_invalid")
        static, include, exclude, strip, cmap = (), (), (), (), {}
    numbers = []
    for key, fallback, floor in (
        ("refresh_interval_s", defaults.refresh_interval_s, 60.0),
        ("ondemand_timeout_s", defaults.ondemand_timeout_s, 0.0),
        ("timeout_s", defaults.discovery_timeout_s, 0.0),
    ):
        value = raw.get(key, fallback)
        if not _is_num(value) or value <= 0 or value < floor:
            err.add("provider_discovery_invalid")
            value = fallback
        numbers.append(float(value))
    return DiscoveryConfig(
        method=method,
        http=dict(http) if isinstance(http, dict) else None,
        cli=dict(cli) if isinstance(cli, dict) else None,
        static=tuple(static or ()),
        include=tuple(include or ()),
        exclude=tuple(exclude or ()),
        strip_suffixes=tuple(strip or ()),
        canonical_map=dict(cmap or {}),
        refresh_interval_s=numbers[0],
        ondemand_timeout_s=numbers[1],
        timeout_s=numbers[2],
    )


def _parse_family(raw: Any, err: _Errors) -> FamilyRule:
    if raw is None:
        return FamilyRule()
    if not isinstance(raw, dict):
        err.add("provider_manifest_invalid")
        return FamilyRule()
    rtype = raw.get("type", "exact_map")
    if rtype not in FAMILY_RULE_TYPES:
        err.add("provider_manifest_invalid")
        rtype = "exact_map"
    exact = _str_map(raw.get("exact_map", {}))
    owned_by = raw.get("owned_by")
    prefix = raw.get("prefix")
    if exact is None or (owned_by is not None and not isinstance(owned_by, str)):
        err.add("provider_manifest_invalid")
        exact = exact or {}
    verified, pmap = False, {}
    if prefix is not None:
        if not isinstance(prefix, dict):
            err.add("provider_manifest_invalid")
        else:
            verified = prefix.get("verified") is True
            parsed = _str_map(prefix.get("map", {}))
            if parsed is None:
                err.add("provider_manifest_invalid")
            else:
                pmap = parsed
    if rtype == "prefix" and not verified:
        err.add("provider_family_rule_unverified")
    if rtype == "owned_by" and not owned_by:
        err.add("provider_manifest_invalid")
    return FamilyRule(rtype, exact, owned_by, verified, pmap)


def _parse_trust_profile(raw: Any, err: _Errors) -> str:
    if not isinstance(raw, str) or raw not in ("", "local", "external"):
        err.add("provider_manifest_invalid")
        return ""
    return raw


def _parse_capability(raw: Any, err: _Errors) -> bool:
    if not isinstance(raw, bool):
        err.add("provider_manifest_invalid")
        return False
    return raw


def _parse_models_defaults(
    raw: Any, defaults: Defaults, err: _Errors
) -> ModelsDefaults:
    base = ModelsDefaults(
        defaults.efforts,
        defaults.default_effort,
        defaults.context_window,
        defaults.max_tokens,
        defaults.probe_effort_ladder,
    )
    if raw is None:
        return base
    if not isinstance(raw, dict):
        err.add("provider_manifest_invalid")
        return base
    efforts = _str_list(raw.get("efforts", list(base.efforts)))
    ladder = _str_list(raw.get("probe_effort_ladder", list(base.probe_effort_ladder)))
    default_effort = raw.get("default_effort", base.default_effort)
    window = raw.get("context_window", base.context_window)
    max_tokens = raw.get("max_tokens", base.max_tokens)
    if (
        not efforts
        or not ladder
        or any(e not in EFFORT_LEVELS for e in efforts + ladder)
        or default_effort not in efforts
        or not _is_int(window)
        or window < 1
        or not _is_int(max_tokens)
        or max_tokens < 1
    ):
        err.add("provider_models_defaults_invalid")
        return base
    return ModelsDefaults(efforts, default_effort, window, max_tokens, ladder)


def _parse_overrides(raw: Any, err: _Errors) -> Tuple[ModelRule, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        err.add("provider_manifest_invalid")
        return ()
    rules: List[ModelRule] = []
    for model_id, fields in raw.items():
        if (
            not isinstance(model_id, str)
            or not model_id
            or not isinstance(fields, dict)
        ):
            err.add("provider_manifest_invalid")
            continue
        rules.append(ModelRule(model_id, dict(fields)))
    return tuple(rules)


def _parse_params(raw: Any, defaults: Defaults, env: Mapping[str, str], err: _Errors) -> ParamsConfig:
    base = ParamsConfig(tool_emulation=defaults.tool_emulation)
    if raw is None:
        return base
    if not isinstance(raw, dict):
        err.add("provider_manifest_invalid")
        return base
    field_name = raw.get("effort_field", base.effort_field)
    effort_map = raw.get("effort_map", {})
    whitelist = _str_list(raw.get("adaptive_whitelist", list(base.adaptive_whitelist)))
    strip = _str_list(raw.get("strip_always", []))
    tools = raw.get("tool_emulation", defaults.tool_emulation)
    inc_cache = raw.get("input_includes_cache")
    via_stream = raw.get("nonstream_via_stream")
    if (
        field_name not in EFFORT_FIELDS
        or not isinstance(effort_map, dict)
        or strip is None
        or not isinstance(tools, bool)
        or (strategy := raw.get("cache_control_strategy")) not in (None, "anthropic_ephemeral", "strip_client")
        or (inc_cache is not None and not isinstance(inc_cache, bool))
        or (via_stream is not None and not isinstance(via_stream, bool))
    ):
        err.add("provider_manifest_invalid")
        return base
    if whitelist is None or any(item not in GLOBAL_WHITELIST for item in whitelist):
        err.add("provider_params_whitelist_invalid")
        return base
    return ParamsConfig(
        field_name, dict(effort_map), whitelist, strip, tools, strategy, inc_cache, via_stream
    )


def _parse_probe(raw: Any, defaults: Defaults, err: _Errors) -> ProbeConfig:
    base = ProbeConfig(
        True,
        defaults.probe_max_parallel,
        defaults.probe_retry_backoff_s,
        defaults.probe_rate_limited_backoff_s,
    )
    if raw is None:
        return base
    if not isinstance(raw, dict):
        err.add("provider_manifest_invalid")
        return base
    enabled = raw.get("enabled", True)
    parallel = raw.get("max_parallel", base.max_parallel)
    backoff = raw.get("retry_backoff_s", list(base.retry_backoff_s))
    limited = raw.get("rate_limited_backoff_s", base.rate_limited_backoff_s)
    if (
        not isinstance(enabled, bool)
        or not _is_int(parallel)
        or parallel < 1
        or not isinstance(backoff, list)
        or not backoff
        or not all(_is_num(v) and v > 0 for v in backoff)
        or not _is_num(limited)
        or limited <= 0
    ):
        err.add("provider_manifest_invalid")
        return base
    return ProbeConfig(
        enabled, parallel, tuple(float(v) for v in backoff), float(limited)
    )


def _parse_bridge(raw: Any, err: _Errors) -> Optional[BridgeTransport]:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        err.add("provider_manifest_invalid")
        return None
    options = raw.get("options", {})
    if not isinstance(options, dict):
        err.add("provider_options_invalid")
        options = {}
    typed = (
        ("base_url", str),
        ("api_key_env", str),
        ("wrapper", str),
    )
    for key, kind in typed:
        value = raw.get(key)
        if value is not None and (not isinstance(value, kind) or not value.strip()):
            err.add("provider_manifest_invalid")
    port = raw.get("proxy_port")
    if port is not None and (not _is_int(port) or not 1 <= port <= 65535):
        err.add("provider_manifest_invalid")
    for key in ("idle_timeout_s", "safety_cap_s"):
        value = raw.get(key)
        if value is not None and (not _is_num(value) or value <= 0):
            err.add("provider_manifest_invalid")
    return BridgeTransport(
        base_url=raw.get("base_url"),
        api_key_env=raw.get("api_key_env"),
        wrapper=raw.get("wrapper"),
        proxy_port=port,
        options=dict(options),
        idle_timeout_s=raw.get("idle_timeout_s"),
        safety_cap_s=raw.get("safety_cap_s"),
    )


def _parse_fingerprint(raw: Any, err: _Errors) -> FingerprintConfig:
    if raw is None:
        return FingerprintConfig()
    if not isinstance(raw, dict):
        err.add("provider_manifest_invalid")
        return FingerprintConfig()
    cmd = raw.get("version_cmd")
    parsed_cmd = _str_list(cmd) if cmd is not None else None
    sha = raw.get("binary_sha256")
    native_sha = raw.get("native_binary_sha256")
    if native_sha is not None and not (
        isinstance(native_sha, str) and re.fullmatch(r"[0-9a-f]{64}", native_sha)
    ):
        err.add("provider_manifest_invalid")
    if cmd is not None and parsed_cmd is None:
        err.add("provider_manifest_invalid")
    if sha is not None and not (
        isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha)
    ):
        err.add("provider_manifest_invalid")
    for key in ("binary_path", "version", "http_version_path", "native_binary_path"):
        value = raw.get(key)
        if value is not None and not isinstance(value, str):
            err.add("provider_manifest_invalid")
    return FingerprintConfig(
        raw.get("binary_path"),
        sha,
        raw.get("version"),
        parsed_cmd,
        raw.get("http_version_path"),
        raw.get("native_binary_path"),
        native_sha,
    )


def _validate_bridge_options(bridge: BridgeTransport, constraints: KindConstraints, err: _Errors) -> None:
    if not bridge.options:
        return
    schema_opts = constraints.options_schema
    if not schema_opts or set(bridge.options) - set(schema_opts):
        err.add("provider_options_invalid")
    elif any(value not in schema_opts[key] for key, value in bridge.options.items()):
        err.add("provider_options_invalid")


def _validate_bridge_transport(
    header: ManifestHeader, bridge: Optional[BridgeTransport],
    allow: Tuple[AllowEntry, ...], err: _Errors,
) -> None:
    if bridge is None or not header.kind_known:
        return
    constraints = header.constraints
    if bridge.base_url is not None:
        if not constraints.base_url_allowed:
            err.add("provider_base_url_unexpected")
        else:
            _validate_manifest_url(header, bridge.base_url, allow, err)
    elif constraints.base_url_allowed:
        err.add("provider_base_url_missing")
    if bridge.api_key_env is not None and not constraints.api_key_env_allowed:
        err.add("provider_manifest_invalid")
    _validate_bridge_options(bridge, constraints, err)


def _manifest_url_allowed(kind: str, url: str, *, remote_https_allowed: bool) -> bool:
    """Единая origin-политика (AD-002); вне passthrough-семейства — только loopback-шов."""
    family = kind if kind in _origin_policy.PASSTHROUGH_FAMILY_KINDS else PASSTHROUGH_KIND
    return _origin_policy.base_url_allowed(
        family, url, remote_https_allowed=remote_https_allowed
    )


def _validate_manifest_url(
    header: ManifestHeader, url: str, allow: Tuple[AllowEntry, ...], err: _Errors,
) -> None:
    allowed = (
        any(entry.matches(url) for entry in allow)
        if allow else _manifest_url_allowed(
            header.kind, url,
            remote_https_allowed=header.constraints.remote_https_allowed,
        )
    )
    if not allowed:
        err.add("provider_base_url_invalid")


def _validate_direct_transport(
    header: ManifestHeader, direct: Optional[TransportDirect],
    allow: Tuple[AllowEntry, ...], err: _Errors,
) -> None:
    if direct is None or not direct.http:
        return
    url = direct.http.get("base_url")
    if isinstance(url, str):
        _validate_manifest_url(header, url, allow, err)
    elif direct.type == "http":
        err.add("provider_base_url_missing")


_FAILOVER_KEYS = (
    "statuses", "error_types", "message_markers", "pool", "pool_label", "quota_failover_opt_in",
)


def _parse_failover(raw: Any, err: _Errors) -> FailoverConfig:
    if raw is None:
        return FailoverConfig()
    if not isinstance(raw, dict) or set(raw) - set(_FAILOVER_KEYS):
        err.add("provider_manifest_invalid")
        return FailoverConfig()
    raw_statuses = raw.get("statuses", [])
    raw_types = raw.get("error_types", [])
    raw_markers = raw.get("message_markers", [])
    pool, pool_label = raw.get("pool", ""), raw.get("pool_label", "")
    quota_opt_in = raw.get("quota_failover_opt_in", False)
    statuses_ok = isinstance(raw_statuses, list) and all(
        _is_int(value) and value in ALLOWED_FAILOVER_STATUSES for value in raw_statuses
    )
    types = _str_list(raw_types) if isinstance(raw_types, list) else None
    markers = _str_list(raw_markers) if isinstance(raw_markers, list) else None
    pool_ok = isinstance(pool, str) and (not pool or QUOTA_GROUP_RE.fullmatch(pool))
    label_ok = isinstance(pool_label, str)
    if (
        type(quota_opt_in) is not bool
        or not statuses_ok or types is None or markers is None or not pool_ok or not label_ok
        or any(not value for value in types) or any(not value for value in markers)
    ):
        err.add("provider_manifest_invalid")
        return FailoverConfig()
    statuses = tuple(sorted(set(raw_statuses)))
    if not statuses and (types or markers or pool or pool_label or quota_opt_in):
        # Типы/маркеры/пул без объявленных статусов мертвы: несогласованный opt-in.
        err.add("provider_manifest_invalid")
        return FailoverConfig()
    return FailoverConfig(
        statuses=statuses,
        error_types=tuple(types),
        message_markers=tuple(marker.lower() for marker in markers),
        pool=pool,
        pool_label=pool_label,
        quota_failover_opt_in=quota_opt_in,
    )


def _manifest_record(
    header: ManifestHeader, context: ManifestContext[Defaults],
    transport: Tuple[TransportConfig, Tuple[AllowEntry, ...]],
    limits: LimitsConfig, fingerprint: FingerprintConfig,
) -> ProviderManifest:
    doc, defaults, err = context.doc, context.defaults, context.errors
    return ProviderManifest(
        trust_profile=_parse_trust_profile(doc.get("trust_profile", ""), err),
        trusted_tool_sanitizer=_parse_capability(doc.get("trusted_tool_sanitizer", False), err),
        supports_staged_documents=_parse_capability(doc.get("supports_staged_documents", False), err),
        bridge_only=_parse_capability(doc.get("bridge_only", False), err),
        provider_id=header.provider_id,
        kind=header.kind,
        owned_by=header.owned_by,
        enabled=header.enabled,
        required=header.required,
        priority=header.priority,
        transport=transport[0],
        allow_base_url=transport[1],
        limits=limits,
        fingerprint=fingerprint,
        discovery=_parse_discovery(doc.get("discovery"), defaults, err),
        family_rule=_parse_family(doc.get("family_rule"), err),
        models_defaults=_parse_models_defaults(doc.get("models_defaults"), defaults, err),
        models_overrides=_parse_overrides(doc.get("models_overrides"), err),
        params=_parse_params(doc.get("params"), defaults, context.env, err),
        probe=_parse_probe(doc.get("probe"), defaults, err),
        routing=manifest_routing(doc, err),
        failover=_parse_failover(doc.get("failover"), err),
    )


def _validated_manifest(
    header: ManifestHeader, context: ManifestContext[Defaults],
) -> ManifestValidationResult:
    doc, err = context.doc, context.errors
    raw = manifest_section(doc.get("transport"), err)
    bridge = _parse_bridge(raw.get("bridge"), err)
    direct = _parse_direct(raw.get("direct"), context.env, err)
    allow = _parse_allow(
        doc.get("allow_base_url"), context.env, err,
        remote_https_allowed=header.constraints.remote_https_allowed,
    )
    parsed = manifest_limits(header, context, QUOTA_GROUP_RE)
    limits = LimitsConfig(
        parsed.max_concurrent, parsed.quota_group, parsed.pin_required, parsed.timeout_s,
    )
    fingerprint = _parse_fingerprint(doc.get("fingerprint"), err)
    if limits.pin_required and not fingerprint.binary_path:
        err.add("provider_technical_ref_missing")
    _validate_bridge_transport(header, bridge, allow, err)
    _validate_direct_transport(header, direct, allow, err)
    manifest = _manifest_record(
        header, context, (TransportConfig(bridge, direct), allow), limits, fingerprint,
    )
    if err.items:
        return ManifestValidationResult(None, tuple(err.items))
    return ManifestValidationResult(manifest, ())


def _manifest_ports() -> ManifestValidationPorts[Defaults, ManifestValidationResult]:
    return ManifestValidationPorts(
        defaults=Defaults.from_env,
        build=_validated_manifest,
        result=ManifestValidationResult,
        load_schema=load_schema,
        unknown_keys=unknown_keys,
        provider_id_pattern=PROVIDER_ID_RE,
        manifest_version=MANIFEST_VERSION,
    )


def _manifest_input(
    doc: Any, kinds: Optional[Mapping[str, Any]], filename: Optional[str],
    env: Optional[Mapping[str, str]], schema: Optional[Mapping[str, Any]],
) -> ManifestInput:
    return ManifestInput(
        doc, kinds, Path(filename).stem if filename is not None else None,
        os.environ if env is None else env, schema,
    )


def validate_manifest(
    doc: Any, kinds: Optional[Mapping[str, Any]] = None, *, filename: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None, schema: Optional[Mapping[str, Any]] = None,
) -> ManifestValidationResult:
    return validate_manifest_stages(_manifest_input(doc, kinds, filename, env, schema), _manifest_ports())

# ---- загрузка с диска --------------------------------------------------------------


@dataclass(frozen=True)
class LoadedProviders:
    """Результат загрузки каталога манифестов."""

    manifests: Tuple[ProviderManifest, ...]
    rejected_providers: Mapping[str, Tuple[str, ...]]
    sha256_by_file: Mapping[str, str]


def providers_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    source = os.environ if env is None else env
    raw = source.get("BRIDGE_PROVIDERS_DIR")
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parents[1] / "providers.d"


def read_yaml_file(path: Path) -> Any:
    """`yaml.safe_load` файла; PyYAML подключается лениво."""
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError as exc:  # pragma: no cover - зависит от окружения
        raise ManifestError("yaml_unavailable") from exc
    try:
        raw = path.read_bytes()
        return yaml.safe_load(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ManifestError("provider_yaml_invalid") from exc


def manifest_files(directory: Path) -> List[Path]:
    """`*.yaml|*.yml` каталога без служебных `_*` (шапка, схема), в лексикографическом порядке."""
    if not directory.is_dir():
        return []
    return sorted(
        p
        for p in directory.iterdir()
        if p.is_file() and p.suffix in (".yaml", ".yml") and not p.name.startswith("_")
    )


def load_manifests(
    directory: Optional[Path] = None,
    kinds: Optional[Mapping[str, Any]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> LoadedProviders:
    """Загружает и валидирует все манифесты каталога; невалидные — в `rejected_providers`."""
    import hashlib

    base = Path(directory) if directory else providers_dir(env)
    schema = (
        load_schema(base / "_schema" / SCHEMA_RELATIVE[-1])
        if (base / "_schema" / SCHEMA_RELATIVE[-1]).is_file()
        else None
    )
    manifests: List[ProviderManifest] = []
    rejected: Dict[str, Tuple[str, ...]] = {}
    digests: Dict[str, str] = {}
    for path in manifest_files(base):
        digests[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        try:
            doc = read_yaml_file(path)
        except ManifestError as exc:
            rejected[path.stem] = (exc.slug,)
            continue
        result = validate_manifest(
            doc, kinds, filename=path.name, env=env, schema=schema
        )
        if result.manifest is None or result.errors:
            rejected[path.stem] = result.errors or ("provider_manifest_invalid",)
        else:
            manifests.append(result.manifest)
    manifests.sort(key=lambda m: (m.priority, m.provider_id))
    return LoadedProviders(tuple(manifests), rejected, digests)
