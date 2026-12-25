"""Pure domain SSOT блокировок model-notes (BND-001): §1/§2, линтер, чистый планировщик мутаций. Без I/O и часов.
Время — только параметром `now_utc` (эпоха UTC | datetime | None = без фильтра). Грузится через exec без sys.modules."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta, timezone
from difflib import unified_diff
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple, cast

DEFAULT_STATUSES = frozenset({"LIMIT-BLOCKED", "QUOTA_EXHAUSTED"})
def derive_protected_base_models(limits_models: Mapping[str, object]) -> frozenset[str]:  # Базовые ключи limits, чьё имя само оканчивается на `-max` (иначе `max` съедался бы как effort).
    return frozenset(k.strip().lower() for k in limits_models if k.strip().lower().endswith("-max"))
def _limits_models() -> Mapping[str, object]:  # limits.json, затем fleet.json; недоступный/битый источник пропускается, нет данных -> {}.
    src = globals().get("__file__")
    root = Path(src).resolve().parent.parent if isinstance(src, str) else Path.cwd() / "panel-backends"
    for path in (root / "references" / "limits.json", root / "fleet.json", root.parent / "cli-agent-bridge" / "fleet.json"):
        try:
            models = json.loads(path.read_text(encoding="utf-8")).get("models")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(models, Mapping):
            return cast(Mapping[str, object], models)
        if isinstance(models, list):
            return {str(m["id"]): m for m in models if isinstance(m, Mapping) and m.get("id")}
    return {}
@lru_cache(maxsize=1)
def _protected_base_models() -> frozenset[str]:
    return derive_protected_base_models(_limits_models())
PROTECTED_BASE_MODELS, _EFFORT_SUFFIX = _protected_base_models(), re.compile(r"-(?:off|low|medium|high|xhigh|max)$")
_MSK_UTC, _ISO = re.compile(r"до\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+(MSK|UTC)", re.IGNORECASE), re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2}))")
_STATUS_RES = (("LIMIT-BLOCKED", re.compile(r"\bLIMIT[ _-]+BLOCKED\b")), ("QUOTA_EXHAUSTED", re.compile(r"\bQUOTA[ _-]+EXHAUSTED\b")))
_TOKEN = re.compile(r"`([^`]+)`|(:[0-9]+(?:/[\w.-]+)*)|([A-Za-z][\w.-]*)")
_TICKS = re.compile(r"`([^`]+)`")
_OUTSIDE_SLASH = re.compile(r"^((?:[^`/]|`[^`]*`)*?)/")  # первый `/` вне backticks: путь с провайдером не делится
_BAN_STATUS = re.compile(r"\b(BANNED|RETIRED)\b")
_CONDITIONAL = re.compile(r"кроме|Opus\s+уровн", re.IGNORECASE)
_MSK = timezone(timedelta(hours=3))
_TRANSPORTS = MappingProxyType({"agy": "agy", "agy-cli.sh": "agy", "agy.real": "agy", "muse": "muse", "muse-cli.sh": "muse", "opencode-go": "opencode-go", ":10830/go/v1": "opencode-go", ":10830/go": "opencode-go", ":10830": "opencode-go", "opencode": "opencode", "neuralwatt-speed": "neuralwatt-speed", "neuralwatt-flex": "neuralwatt-flex", "neuralwatt": "neuralwatt", ":10830/neuralwatt/v1": "neuralwatt", ":10830/neuralwatt": "neuralwatt", "dashscope-intl": "dashscope-intl", ":10830/sg-qwen": "dashscope-intl", "cloudru": "cloudru", ":10830/cloudru/v1": "cloudru", ":10830/cloudru": "cloudru", "stepfun-plan": "stepfun-plan", ":10830/step-plan/v1": "stepfun-plan", ":10830/step-plan": "stepfun-plan", "minimax-plan": "minimax-plan", ":10830/minimax-plan/v1": "minimax-plan", ":10830/minimax-plan": "minimax-plan", "qoder": "qoder-acp", "qoder-acp": "qoder-acp", "qodercli": "qoder-acp", "opencode-go-step": "opencode-go", ":9882": "bridge", "bridge": "bridge", "droid": "droid", "claude-p": "claude-p", "claude": "claude-p", "codex": "codex", "codex-lb": "codex", ":2455": "codex"})
_COLON_PREFIXES = tuple(sorted((p for p in _TRANSPORTS if p.startswith(":")), key=lambda p: (-len(p), p)))
_KNOWN_TRANSPORTS = frozenset(_TRANSPORTS.values())
_SUFFIX_CLI_TRANSPORTS = (("deepseek-", "-speed", ("neuralwatt-speed", "neuralwatt", "opencode-go")), ("deepseek-", "-flex", ("neuralwatt-flex",)), ("glm-", "-flash", ("neuralwatt", "opencode")), ("kimi-", "-flex", ("opencode", "neuralwatt-flex")), ("glm-", "-flex", ("opencode", "neuralwatt-flex")), ("mimo-", "-flex", ("opencode", "neuralwatt-flex")), ("", "-flex", ("opencode", "neuralwatt-flex")))
MODEL_CLI_TRANSPORTS = (("minimax-", ("minimax-plan",)), ("step-", ("stepfun-plan", "opencode-go")), ("gemini-", ("agy",)), ("qwen", ("opencode", "dashscope-intl")), ("kimi-", ("opencode", "neuralwatt", "dashscope-intl")), ("gigachat-", ("opencode", "cloudru")), ("deepseek-", ("neuralwatt", "opencode-go")), ("claude-haiku-", ("opencode-go", "claude-p")), ("claude-", ("claude-p",)), ("muse-", ("muse",)), ("gpt-", ("codex",)), ("codex-", ("codex",)), ("openai/", ("codex",)), ("o1-", ("codex",)), ("o3-", ("codex",)), ("o4-", ("codex",)))
class BlockEntry(NamedTuple):
    models: tuple[str, ...]
    transports: frozenset[str]
    status: str
    expires_utc: float | None
class Section2Ban(NamedTuple):
    group: str
    models: frozenset[str]
    prefixes: tuple[str, ...]
    transports: frozenset[str]
    status: str
    raw_line: str
class LintIssue(NamedTuple):
    code: str
    severity: str
    line_no: int
    message: str
class BlockMutationSpec(NamedTuple):
    action: str
    models: tuple[str, ...] = ()
    section: int = 1
    transports: tuple[str, ...] = ()
    all_transports: bool = False
    status: str = "LIMIT-BLOCKED"
    expires: str = ""
    reason: str = ""
class MutationPlan(NamedTuple):
    baseline_sha256: str
    after_sha256: str
    after_text: str
    diff_lines: tuple[str, ...]
    lint_issues: tuple[LintIssue, ...]
    changed: bool
def strip_effort(model_id: str, protected_base_models: frozenset[str] | None = None) -> str:  # суффикс effort снимается; защищённый базовый ID и ID без effort не меняются.
    low = str(model_id).strip().lower()
    protected = _protected_base_models() if protected_base_models is None else protected_base_models
    return low if low in protected else _EFFORT_SUFFIX.sub("", low)
def cli_transports(model_id: str) -> tuple[str, ...]:  # CLI-транспорты по суффиксу варианта, затем по семейству; неизвестное семейство -> () (fail-closed, не `codex`).
    name = strip_effort(model_id)
    hit = next((tr for pre, suf, tr in _SUFFIX_CLI_TRANSPORTS if name.startswith(pre) and name.endswith(suf)), None)
    return hit if hit is not None else next((tr for prefix, tr in MODEL_CLI_TRANSPORTS if name.startswith(prefix)), ())
def all_candidate_transports(model_id: str) -> tuple[str, ...]:
    return ("bridge", *cli_transports(model_id))
def resolve_notes_path_pure(explicit: str | None, env: Mapping[str, str], real_home: str, *, models_md: str | None = None, strict_isolated: bool = False) -> tuple[str, bool]:
    """explicit > MODEL_NOTES_PATH > BRIDGE_ > LIGHT_LOOP_ > сосед models_md > HOME; (путь, задан override-источником)."""
    if chosen := (explicit or "").strip() or next((v for k in ("MODEL_NOTES_PATH", "BRIDGE_MODEL_NOTES_PATH", "LIGHT_LOOP_MODEL_NOTES_PATH") if (v := str(env.get(k) or "").strip())), ""):
        return chosen, True
    if models_md:
        head, sep, _ = models_md.rpartition("/")
        return f"{head}{sep}model-notes.md", True
    home = (str(env.get("HOME") or "") if strict_isolated else real_home).rstrip("/")
    if not home:
        raise ValueError("HOME is required for strict_isolated notes path")
    return f"{home}/work/ai_harness/agent-canon/model-notes.md", False
def normalize_transport(token: str) -> str:  # Канонический токен транспорта (`agy-cli.sh` -> `agy`, `:9882` -> `bridge`); неизвестный — как есть.
    key = " ".join(str(token).strip().strip("`").lower().split())
    prefix = next((p for p in _COLON_PREFIXES if key == p or key.startswith(p + "/")), "") if key.startswith(":") else ""
    head = key.split("/", 1)[0] if key.startswith(":") else key.split(" ", 1)[0]
    return _TRANSPORTS.get(key, _TRANSPORTS.get(prefix, _TRANSPORTS.get(head, key)))
def _to_epoch(now_utc: float | datetime | None) -> float | None:
    return (now_utc if now_utc.tzinfo else now_utc.replace(tzinfo=UTC)).timestamp() if isinstance(now_utc, datetime) else now_utc
def parse_expiry_utc(condition: str) -> float | None:  # момент снятия в эпохе UTC; нет даты -> None; невалидная дата -> 0.0 (истекла)
    match = _MSK_UTC.search(text := str(condition or "")) or _ISO.search(text)
    if match is None:
        return None
    zone = _MSK if match.re is _MSK_UTC and match[2].upper() == "MSK" else UTC
    try:
        moment = datetime.fromisoformat(match[1].replace(" ", "T"))
    except ValueError:
        return 0.0
    return (moment if moment.tzinfo else moment.replace(tzinfo=zone)).timestamp()
def format_msk_until(expires_utc: float) -> str:  # Эпоха UTC -> `до YYYY-MM-DD HH:MM MSK`.
    return "до " + datetime.fromtimestamp(expires_utc, _MSK).strftime("%Y-%m-%d %H:%M") + " MSK"
def _status(cell: str) -> str:
    cleaned = cell.replace("**", "").replace("`", "").strip().strip("*_").strip().upper()
    return next((name for name, rx in _STATUS_RES if rx.search(cleaned)), cleaned.replace(" ", "-"))
def parse_transports(part: str) -> frozenset[str]:  # Транспорты правой части ячейки; пусто / «все транспорты» / нераспознанное -> frozenset() (не блокирует).
    if not part.strip() or "все транспорты" in part.lower():
        return frozenset()
    cands = (normalize_transport(tick or port or word) for tick, port, word in _TOKEN.findall(part))
    return frozenset(c for c in cands if c in _KNOWN_TRANSPORTS)
def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")] if line.lstrip().startswith("|") else []
def _section_lines(text: str, number: int) -> tuple[tuple[int, str], ...]:  # строки первой секции `## N.` (нумерация с 1, без заголовка)
    lines = (text or "").splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith(f"## {number}.")), len(lines))
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return tuple((i + 1, lines[i]) for i in range(start + 1, end))
def _split_cell(cell: str) -> tuple[str, str]:  # ячейка «модели / транспорты» -> (модели, транспорты); `/` внутри backticks не разделитель
    m = _OUTSIDE_SLASH.match(cell)
    return (m[1], cell[m.end():]) if m else (cell, "")
def _row_entry(line: str, wanted: frozenset[str] | None, now: float | None) -> BlockEntry | None:
    cells = _cells(line)
    status, exp = (_status(cells[1]), parse_expiry_utc(cells[4]) if len(cells) >= 5 else None) if len(cells) >= 2 else ("", None)
    if len(cells) < 2 or (wanted is not None and status not in wanted) or (now is not None and exp is not None and exp <= now):
        return None
    head, tail = _split_cell(cells[0])
    models = tuple(t.strip().lower() for t in _TICKS.findall(head)) or tuple(re.findall(r"[A-Za-z0-9][A-Za-z0-9._*-]*", head.lower()))
    return BlockEntry(models, parse_transports(tail), status, exp)
def _scan_section1(text: str, wanted: frozenset[str] | None, now: float | None) -> tuple[tuple[int, str, BlockEntry], ...]:
    return tuple((no, ln, e) for no, ln in _section_lines(text, 1) if (e := _row_entry(ln, wanted, now)) is not None)
def parse_section1_blocks(text: str, *, now_utc: float | datetime | None = None, statuses: frozenset[str] | None = None) -> tuple[BlockEntry, ...]:  # Строки §1 с нужными статусами; истёкшие (`expires_utc <= now_utc`) отбрасываются, now_utc=None — без фильтра.
    return tuple(e for _, _, e in _scan_section1(text, DEFAULT_STATUSES if statuses is None else statuses, _to_epoch(now_utc)))
def model_matches_pattern(model: str, pattern: str) -> bool:  # `*` — glob; шаблон с effort-суффиксом — только точное совпадение; базовый ID — ещё и любой effort.
    name, pat = model.strip().lower(), pattern.strip().lower()
    if "*" in pat:
        return fnmatch.fnmatchcase(name, pat)
    return name == pat if pat != strip_effort(pat) else (name == pat or strip_effort(name) == pat)
def _matching(entries: Sequence[BlockEntry], model: str) -> tuple[BlockEntry, ...]:
    return tuple(e for e in entries if any(model_matches_pattern(model, p) for p in e.models))
def is_pair_blocked(entries: Sequence[BlockEntry], model: str, transport: str | None = None) -> bool:  # Пара (модель, транспорт) заблокирована; пустой entry.transports не блокирует; transport=None — где-либо.
    wanted = None if transport is None else normalize_transport(transport)
    return any(bool(e.transports) and (wanted is None or wanted in e.transports) for e in _matching(entries, model))
def is_model_blocked_for_transports(entries: Sequence[BlockEntry], model: str, candidate_transports: Sequence[str]) -> bool:  # Модель недоступна, только если заблокирован КАЖДЫЙ кандидатный транспорт (живой остаётся — модель жива).
    return all(is_pair_blocked(entries, model, t) for t in candidate_transports) if candidate_transports else is_pair_blocked(entries, model)
def active_patterns_for_transport(entries: Sequence[BlockEntry], transport: str | None = None) -> tuple[str, ...]:  # Шаблоны моделей, заблокированных на транспорте (None — на любом с явным транспортом).
    wanted = None if transport is None else normalize_transport(transport)
    return tuple(dict.fromkeys(p for e in entries if e.transports and (wanted is None or wanted in e.transports) for p in e.models))
def blocked_transports_for_model(entries: Sequence[BlockEntry], model: str) -> frozenset[str]:  # Транспорты, на которых модель заблокирована хотя бы одной строкой.
    return frozenset(t for e in _matching(entries, model) for t in e.transports)
def _classify_s2_ticks(ticks: tuple[str, ...]) -> tuple[frozenset[str], tuple[str, ...], frozenset[str]]:
    trs = frozenset(n for t in ticks if (n := normalize_transport(t)) in _KNOWN_TRANSPORTS)
    prefixes = tuple(t[:-1] for t in ticks if t.endswith("*"))
    models = frozenset(t for t in ticks if not t.endswith("*") and normalize_transport(t) not in _KNOWN_TRANSPORTS)
    return models, prefixes, trs
def _ban_from_line(line: str) -> Section2Ban | None:
    cells = _cells(line)
    found = _BAN_STATUS.search(cells[2].replace("**", "").upper()) if len(cells) >= 3 else None
    models, prefixes, trs = _classify_s2_ticks(tuple(t.strip().lower() for t in _TICKS.findall(cells[1] if len(cells) > 1 else "")))
    return None if found is None or _CONDITIONAL.search(line) else (Section2Ban(cells[0], models, prefixes, trs, found[1], line.strip()) if (models or prefixes or trs) else None)
def parse_section2_bans(text: str) -> tuple[Section2Ban, ...]:  # Строки `## 2.` со статусом BANNED/RETIRED; условные допуски («кроме», «Opus уровни») пропускаются.
    return tuple(b for _, line in _section_lines(text, 2) if (b := _ban_from_line(line)) is not None)
def section2_denied_sets(text: str) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:  # (модели, префиксы, транспорты) безусловных запретов §2.
    bans = parse_section2_bans(text)
    return (frozenset(m for b in bans for m in b.models), frozenset(p for b in bans for p in b.prefixes), frozenset(t for b in bans for t in b.transports))
def _err(code: str, message: str, line_no: int = 0) -> LintIssue:
    return LintIssue(code, "ERROR", line_no, message)
def _unknown_prefix(model: str, no: int = 0, explicit_trs: bool = False) -> LintIssue:
    return LintIssue("UNKNOWN_MODEL_PREFIX", "WARN" if explicit_trs else "ERROR", no, f"неизвестный префикс {model!r}")
def _lint_row(no: int, line: str, entry: BlockEntry) -> tuple[LintIssue, ...]:
    if entry.status.replace("_", "-") == "TEMP-OFF":
        return (LintIssue("TEMP_OFF_INERT", "WARN", no, "TEMP OFF не действует: парсеры игнорируют строку"),)
    if entry.status not in DEFAULT_STATUSES:
        return ()
    toks = (tick or port or word for tick, port, word in _TOKEN.findall(_split_cell((_cells(line) or [""])[0])[1]))
    out = [_err("UNRECOGNIZED_TRANSPORT", f"нераспознанный транспорт {t!r}", no) for t in toks if normalize_transport(t) not in _KNOWN_TRANSPORTS]
    out += [] if entry.transports else [_err("WILDCARD_FORBIDDEN", "нужна явная пара модель/транспорт", no)]
    return tuple(out) + tuple(_unknown_prefix(m, no, bool(entry.transports)) for m in entry.models if not cli_transports(m))
def _coverage_issue(rows: tuple[tuple[int, str, BlockEntry], ...], model: str) -> LintIssue | None:
    hits = [(no, e) for no, _, e in rows if e.status in DEFAULT_STATUSES and _matching((e,), model)]
    if not cli_transports(strip_effort(model)):
        return _unknown_prefix(model, hits[0][0] if hits else 0, False)
    missing = set(all_candidate_transports(model)).difference(*(e.transports for _, e in hits)) if hits else set()
    return _err("INCOMPLETE_TRANSPORT_COVERAGE", f"{model}: нет транспортов {sorted(missing)}", hits[0][0]) if missing else None
def lint_model_notes(text: str, *, now_utc: float | datetime | None = None, require_full_coverage: Sequence[str] = ()) -> tuple[LintIssue, ...]:  # Линт §1: UNRECOGNIZED_TRANSPORT, WILDCARD_FORBIDDEN, INCOMPLETE_TRANSPORT_COVERAGE, UNKNOWN_MODEL_PREFIX, TEMP_OFF_INERT.
    rows = _scan_section1(text, None, _to_epoch(now_utc))
    out = [i for no, line, entry in rows for i in _lint_row(no, line, entry)]
    return tuple(out) + tuple(i for m in require_full_coverage if (i := _coverage_issue(rows, m)) is not None)
def _models(spec: BlockMutationSpec) -> tuple[str, ...]:
    return tuple(dict.fromkeys(m.strip().lower() for m in spec.models if m.strip()))
def _transports_for(spec: BlockMutationSpec, model: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys((*(all_candidate_transports(model) if spec.all_transports else ()), *map(normalize_transport, spec.transports))))
def _until_cell(value: str) -> str | None:
    raw = str(value or "").strip()
    probe = raw if raw.lower().startswith("до") else f"до {raw}"
    stamp = parse_expiry_utc(probe + ("" if _MSK_UTC.search(probe) or _ISO.search(probe) else " MSK"))
    return "до ручной чистки владельцем" if not raw else (format_msk_until(stamp) if stamp else None)
def _model_spec_issues(spec: BlockMutationSpec, model: str) -> tuple[LintIssue, ...]:
    trs = _transports_for(spec, model)
    out = [] if trs else [_err("WILDCARD_FORBIDDEN", f"{model}: транспорты не заданы")]
    if trs and not spec.transports and not cli_transports(strip_effort(model)):
        out.append(_unknown_prefix(model))
    return tuple(out) + tuple(_err("UNRECOGNIZED_TRANSPORT", f"нераспознанный транспорт {t!r}") for t in trs if t not in _KNOWN_TRANSPORTS)
def _affected(spec: BlockMutationSpec, model: str) -> frozenset[str] | None:  # транспорты модели под мутацией; None = unblock целиком
    if spec.action == "block":
        return frozenset(_transports_for(spec, model))
    return frozenset(map(normalize_transport, spec.transports)) if spec.transports and not spec.all_transports else None
def _expiry_issues(spec: BlockMutationSpec, now: float | None) -> tuple[LintIssue, ...]:
    cell = _until_cell(spec.expires)
    stamp = parse_expiry_utc(cell or "")
    if cell is None:
        return (_err("INVALID_EXPIRY", spec.expires),)
    return (_err("EXPIRED_UNTIL", f"{spec.expires}: срок уже прошёл"),) if stamp is not None and now is not None and stamp <= now else ()
def _spec_issues(spec: BlockMutationSpec, now: float | None = None) -> tuple[LintIssue, ...]:
    if spec.action not in ("block", "unblock") or not _models(spec) or spec.section != 1:
        return (_err("INVALID_SPEC", "action = block|unblock, непустой список моделей, только §1"),)
    if spec.action == "unblock":
        return tuple(_err("UNRECOGNIZED_TRANSPORT", f"нераспознанный транспорт {t!r}") for t in _affected(spec, "") or () if t not in _KNOWN_TRANSPORTS)
    out = ([_err("INVALID_STATUS", spec.status)] if _status(spec.status) not in DEFAULT_STATUSES else []) + list(_expiry_issues(spec, now))
    return tuple(out) + tuple(i for m in _models(spec) for i in _model_spec_issues(spec, m))
def _block_row(spec: BlockMutationSpec, model: str, now: float | None) -> str:
    trs = ", ".join(f"`{t}`" for t in _transports_for(spec, model))
    updated = datetime.fromtimestamp(now, _MSK).strftime("%Y-%m-%d %H:%M MSK") if now is not None else "n/a"
    return f"| `{model}` / {trs} | {_status(spec.status)} | {' '.join(spec.reason.replace('|', '/').split()) or 'n/a'} | {updated} | {_until_cell(spec.expires)} |"
def _render(line: str, models: Sequence[str], trs: frozenset[str] | None = None) -> str:  # строка с другим набором моделей/транспортов; хвост дословно, если trs не задан
    cells = line.strip().strip("|").split("|")
    tail = cells[0][len(_split_cell(cells[0])[0]):] if trs is None else "/ " + ", ".join(f"`{t}`" for t in sorted(trs)) + " "
    cells[0] = " " + ", ".join(f"`{m}`" for m in models) + " " + tail
    return "|" + "|".join(cells) + "|"
def _row_residual(entry: BlockEntry, spec: BlockMutationSpec) -> tuple[list[str], list[tuple[str, frozenset[str]]]]:
    hit = {m: _affected(spec, m) for m in entry.models if m in _models(spec)}
    gone = [m for m, t in hit.items() if t is None or not entry.transports or entry.transports & t]
    left = [(m, rem) for m in gone if hit[m] is not None and (rem := (entry.transports or frozenset(all_candidate_transports(m))) - hit[m])]
    return gone, left
def _edit_row(line: str, entry: BlockEntry, spec: BlockMutationSpec) -> str | None:  # из строки уходят только пересекающиеся (модель, транспорт); остальные транспорты модели остаются отдельной строкой
    gone, left = _row_residual(entry, spec)
    keep = [m for m in entry.models if m not in gone]
    parts = ([_render(line, keep)] if keep else []) + [_render(line, (m,), t) for m, t in left]
    return line if not gone else ("\n".join(parts) or None)
def _apply_mutation(text: str, spec: BlockMutationSpec, now: float | None) -> str | None:
    table = [no for no, line in _section_lines(text, 1) if line.lstrip().startswith("|")]
    if not table:
        return None
    targets = frozenset(_models(spec))
    edits = {no: _edit_row(line, e, spec) for no, line, e in _scan_section1(text, None, None) if targets.intersection(e.models)}
    added = [_block_row(spec, m, now) for m in _models(spec)] if spec.action == "block" else []
    lines = [edits.get(no, line) for no, line in enumerate(text.split("\n"), 1)]
    lines[table[-1]:table[-1]] = added  # вставка сразу после последней строки таблицы §1
    return "\n".join(ln for ln in lines if ln is not None)
def _plan(text: str, after: str, issues: tuple[LintIssue, ...]) -> MutationPlan:
    diff = tuple(unified_diff(text.splitlines(), after.splitlines(), "before", "after", lineterm="", n=1)) if after != text else ()
    sha = [hashlib.sha256(t.encode("utf-8")).hexdigest() for t in (text, after)]
    return MutationPlan(sha[0], sha[1], after, diff, issues, after != text)
def plan_block_mutation(text: str, spec: BlockMutationSpec, *, now_utc: float | datetime | None = None) -> MutationPlan:  # Чистый план мутации §1; битая спека или новая ERROR-проблема линта -> текст не меняется (fail-closed).
    now = _to_epoch(now_utc)
    issues = _spec_issues(spec, now)
    after = text if issues else _apply_mutation(text, spec, now)
    if issues or after is None:
        return _plan(text, text, issues or (_err("SECTION_1_MISSING", "в §1 нет таблицы"),))
    seen = {(i.code, i.message) for i in lint_model_notes(text, now_utc=now)}
    issues = lint_model_notes(after, now_utc=now)
    fresh = tuple(i for i in issues if i.severity == "ERROR" and (i.code, i.message) not in seen)
    return _plan(text, text, fresh) if fresh else _plan(text, after, issues)
def _unblock_gone(after_text: str, spec: BlockMutationSpec, now: float | None) -> bool:  # точечный unblock: пары (модель, транспорт) свободны; полный: модели ушли из §1
    blocks = parse_section1_blocks(after_text, now_utc=now)
    left = {m for _, _, e in _scan_section1(after_text, None, None) for m in e.models}
    return all(m not in left if (t := _affected(spec, m)) is None else not any(is_pair_blocked(blocks, m, x) for x in t) for m in _models(spec))
def verify_mutation_readback(after_text: str, spec: BlockMutationSpec, *, now_utc: float | datetime | None = None) -> bool:  # Read-back после записи: block — строка с транспортами/статусом/сроком на месте; unblock — целевые пары/модели ушли.
    now = _to_epoch(now_utc)
    if _spec_issues(spec, now):
        return False
    if spec.action == "unblock":
        return _unblock_gone(after_text, spec, now)
    entries = parse_section1_blocks(after_text, now_utc=now, statuses=frozenset({_status(spec.status)}))
    expiry = parse_expiry_utc(_until_cell(spec.expires) or "")
    return all(any(m in e.models and set(_transports_for(spec, m)) <= e.transports and e.expires_utc == expiry for e in entries) for m in _models(spec))
