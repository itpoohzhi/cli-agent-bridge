#!/usr/bin/python3
"""Охранник B (AD-006): офлайн-прогноз размера блока agent-instructions в промпте DSH.

Зачем нужен. Плагин agent-instructions клиента DSH кладёт в запрос user-global канон
(`~/.dsh/AGENTS.md`) и проектные AGENTS.md/CLAUDE.md. В cwd=KB проектный AGENTS.md -
симлинк на тот же канон, поэтому при `maxBytes: 262144` канон попадает в запрос дважды
(блок 111 177 Б, строка session.v4.jsonl 113 105 Б, REQ-003). Правка `maxBytes` в
`preset-standard` до значения внутри окна [L .. U] выкидывает user-global-копию ровно там,
где она дублируется, и не трогает cwd без дубля. Окно зависит от размеров четырёх файлов
(канон и проектные файлы AB/WA), поэтому размеры надо проверять машинно - этот инструмент.

Что читает. Файлы проектных AGENTS.md/CLAUDE.md и канон читаются целиком в память ровно для
двух целей: sha256 содержимого (ключ дедупа внутри каталога, F-314) и точный расчёт длины
строки журнала (RW-003). Содержимое нигде не печатается и не логируется: наружу выходят только
размеры, числа и пути. Профили DSH читает только режим `--profiles` и только для чтения
(`<profiles-dir>/<профиль>/cordis.patch.yml`, из него берётся одно число - maxBytes
плагина agent-instructions внутри `preset-standard`); ничего не пишется и не меняется.

Модель рендера (zone-F, F-706, откалибрована по F-703/F-707/F-709, точна до байта):
    block = 272 + Σ_секций (23 + len(display_path) + размер_файла) [+ метка]
Для типичного набора (user-global `~/.dsh/AGENTS.md` = 16 Б, остальные имена по 9 Б) это
ровно формула из AD-006: `279 + 32·N_секций + Σ байт файлов`; функция
`estimate_block_bytes` реализует её отдельно и тесты сверяют обе. Путь-зависимая форма
нужна, потому что display path входит в заголовок секции `Instructions from: <path>`.
Метка бюджета `Workspace instruction budget <N> bytes: omitted <пути>; truncated <путь>
from X to Y bytes` + пустая строка сама входит в бюджет, и в ней число N: поэтому текст
блока зависит от maxBytes (и меняет SHA, F-721).

Алгоритм рендера (F-706): порядок user-global -> корень проекта -> ... -> cwd, внутри
каталога AGENTS.md, CLAUDE.md, затем .local; (1) всё влезает - всё (класс ALL);
(2) иначе целиком отбрасываются файлы с широкого начала (user-global первым), пока остаток
вместе с меткой влезает (UG_OMITTED, а если отброшен и проектный файл - PROJECT_OMITTED,
F-708: короткий CLAUDE.md после отброшенного AGENTS.md сохраняется); (3) только если не
влезает даже последний файл - он усекается (TRUNCATED; модель даёт верхнюю оценку Y, реальная
граница UTF-8 может быть меньше на 1-3 Б, F-707); дедупликация только внутри одного каталога
по содержимому (F-314) - user-global и проектный файл НЕ схлопываются.

Метрики REQ-003 не смешиваются: block_bytes - длина текста блока (модель по размерам),
journal_line_bytes - длина JSON-строки события в session.v4.jsonl вместе с переводом строки.
Строка считается по реальной сериализации: `render_block_text` строит блок (рамка + секции
`Instructions from: <display>` + тело + метка), `render_journal_line` оборачивает его в событие
`user/message` (поля type/seq/time/data{content,source{baselineIdentity,changes},role,id}/surfaceOp)
и делает json.dumps - поэтому экранирование (кавычки, переводы строк, слеши), длина display paths и
маркер бюджета учитываются точно (`exact_journal_line_bytes`). Режим точного расчёта включается,
когда содержимое прочитано (`--check` и `--profiles` читают его для хеша); при отсутствии текстов
остаётся запасная оценка по размерам (`journal_line_bytes_fallback`: обёртка из реального рендера
плюс доля на экранирование ESCAPE_RATIO). Оба числа - прогноз, не оракул приёмки.

Окно и запасы (`evaluate`):
    L (нижняя граница) = макс. по cwd размер блока, который обязан влезть целиком вместе с
        user-global (для cwd с дублем канона - блок без user-global и с меткой);
    U (верхняя граница) = мин. по cwd с дублем канона (full_block - 1): при maxBytes >= full
        блок снова вернёт обе копии;
    запас снизу = maxBytes - L, запас сверху = U - maxBytes.
Рекомендуемый maxBytes - наибольшее кратное 4 КиБ, оставляющее запас сверху >= 4096 Б
(и снизу >= 4096): рост проектных файлов (сужает окно снизу) вероятнее уменьшения канона,
поэтому значение прижимается к верху окна, а не к середине (середина дала бы 102 400 с
запасом сверху всего ~4,4 КБ против 12,7 КБ у 106 496 снизу; при текущих файлах правило даёт
106 496 = 104 КиБ - значение, измеренное клиентом DSH в F-709). Если подходящего кратного
нет - берётся середина окна, округлённая вниз.

Коды выхода `--check` и `--profiles`: 0 - оба запаса >= 4096 Б и запас строки журнала до
предела блока в KB >= 2048 Б; 1 - запас меньше порога; 2 - канон теряется в каком-либо cwd
(CANON_LOST), дубль возвращается (DUPLICATE_RETURNED) или блок/строка KB > предела блока
(REQ003_SIZE_EXCEEDED: в рабочем CLI `run_check` всегда вызывает evaluate со
`strict_req003=True`, AD-006 дельта-4; чистая функция `evaluate` по умолчанию остаётся
нестрогой и даёт 1). Граница предела строгая: ровно предел проходит, предел + 1 нет.

Предел блока (ADR 0015) не зашит: `resolve_block_limit` читает `BRIDGE_INSTR_LIMIT`, затем
`DROID_DSH_BRIDGE_INSTR_LIMIT`; по умолчанию `BLOCK_LIMIT` = 500 000 Б. Значение - целое;
пустое, нечисловое и неположительное игнорируется (берётся следующее имя, затем умолчание),
положительное вне [INSTR_LIMIT_MIN..INSTR_LIMIT_MAX] зажимается в границы. Чистая `evaluate`
берёт предел параметром `limit` (None - `BLOCK_LIMIT`) и от окружения не зависит; окружение
читают `run_check`/`check_installed` (параметр `limit=None` - из окружения).

Режим `--profiles [--profiles-dir PATH]` (по умолчанию `~/.dsh/profiles`): для каждого профиля
с `cordis.patch.yml` (каталоги `*.bak*` пропускаются) читает maxBytes и прогоняет ту же проверку,
что `--check`, на реальных cwd; итог - худший код по профилям. Нет каталога/профилей/maxBytes -
сообщение и exit 2.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import posixpath
import re
import sys
from typing import Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

CANON_PATH = os.path.expanduser("~/work/ai_harness/agent-canon/AGENTS.md")
KB_CWD = os.path.expanduser("~/work/ai_harness/knowledge-base")
WA_CWD = os.path.expanduser("~/work/webaccess")
AB_CWD = os.path.expanduser("~/Мой диск/Workshop/aibunker-workshop")
DW_CWD = os.path.expanduser("~/Documents/deepseek-harness/default-workspace")
try:
    from tools import canon_delivery
except ImportError:
    import canon_delivery

UG_PATH = os.path.expanduser("~/.dsh/AGENTS.md")
PROFILES_DIR = os.path.expanduser("~/.dsh/profiles")
PROFILE_FILE = "cordis.patch.yml"
PROFILE_MANIFEST_FILE = "package.json"
PROJECT_INSTRUCTIONS_BUNDLE = "dsh-project-instructions"
PROJECT_INSTRUCTIONS_PLUGIN_ID = "project-instructions"
AGENT_INSTRUCTIONS_PLUGIN_ID = "agent-instructions"
AGENT_INSTRUCTIONS_BUNDLE = "@deepseek-ai/dsh-agent-instructions"
CANON_SECTION_BUNDLE = "dsh-canon-section"
_PLUGIN_NAMES_BY_ID: Mapping[str, Tuple[str, ...]] = {
    AGENT_INSTRUCTIONS_PLUGIN_ID: (AGENT_INSTRUCTIONS_BUNDLE, "dsh-agent-instructions"),
    PROJECT_INSTRUCTIONS_PLUGIN_ID: (PROJECT_INSTRUCTIONS_BUNDLE,),
}
# Явный allowlist бандлов, не загружающих agent-instructions/project-instructions (например, acp).
NON_INSTRUCTION_BASE_BUNDLES = frozenset({"@deepseek-ai/dsh-base"})
NON_INSTRUCTION_APP_BUNDLES = frozenset({"@deepseek-ai/dsh-acp-app"})
DEFAULT_CWDS: Tuple[Tuple[str, str], ...] = (
    ("KB", KB_CWD),
    ("WA", WA_CWD),
    ("AB", AB_CWD),
    ("DW", DW_CWD),
)

UG_DISPLAY = "~/.dsh/AGENTS.md"
CANON_ANCHOR_PATH = os.path.expanduser("~/.dsh/canon/AGENTS.md")
CANON_ANCHOR_DISPLAY = "~/.dsh/canon/AGENTS.md"
FRAME_BASE = 272  # обёртка system-reminder, intro и т.п. (калибровка F-703/F-709)
SECTION_FIXED = 23  # заголовок `Instructions from: ` и разделители без самого пути
MARKER_PREFIX = "Workspace instruction budget "
MARKER_TAIL_BYTES = 2  # пустая строка после метки
FORMULA_BASE = (
    279  # AD-006: 279 + 32·N + Σ байт (путь-зависимая модель при 16/9 Б путях)
)
FORMULA_PER_SECTION = 32

BLOCK_LIMIT = 500000  # REQ-003, умолчание предела блока; граница строгая: <= предела проходит
INSTR_LIMIT_ENV_NAMES: Tuple[str, ...] = (
    "BRIDGE_INSTR_LIMIT",
    "DROID_DSH_BRIDGE_INSTR_LIMIT",
)  # порядок приоритета: новое имя, затем прежнее
INSTR_LIMIT_MIN = 10000
INSTR_LIMIT_MAX = 1000000
DEFAULT_MAXBYTES = 500000  # умолчание maxBytes, согласовано с BLOCK_LIMIT
SNAPSHOT_MAXBYTES = 106496  # maxBytes снимка zone-F (F-709): калибровка модели и self-test
MARGIN_MIN = 4096
LINE_MARGIN_MIN = 2048

# Реальный рендер блока и события журнала (снято с живого session.v4.jsonl, RW-003):
# block = HEAD + [метка + "\n\n"] + "\n\n".join(секции) + "\n" + TAIL, где секция =
# "Instructions from: <display>\n\n<тело>"; длина совпадает с моделью FRAME_BASE/SECTION_FIXED.
BLOCK_HEAD = (
    "<system-reminder>\nThe following workspace instructions may be relevant to your work. "
    "Use them as guidance when applicable. More specific instructions take precedence over "
    "broader ones. They do not override system, developer, or direct user instructions.\n\n"
)
BLOCK_TAIL = "</system-reminder>"
SECTION_HEADER = "Instructions from: "
JOURNAL_SEQ = 10  # номер события (поле seq) - в обёртке занимает 2-3 символа
JOURNAL_TIME = 1791393991696  # мс с эпохи, 13 цифр
JOURNAL_ID = "c3321a3c-6a0a-4d8e-8137-1dfd672f33fe"  # uuid события, 36 символов
MAX_SOURCE_BYTES = 1048576  # maxSourceBytes в baselineIdentity (7 цифр в живой строке)
ESCAPE_RATIO = 0.0125  # запасной вариант: доля JSON-экранирования текста блока (переводы строк, кавычки)
ALIGN = 4096

# Имена кандидатов. `.local`-варианты - предположение (F-313: «затем .local»), точные
# имена в рендере DSH не проверялись; отсутствие файла безвредно.
CANDIDATE_NAMES: Tuple[str, ...] = (
    "AGENTS.md",
    "CLAUDE.md",
    "AGENTS.local.md",
    "CLAUDE.local.md",
)
PROJECT_ROOT_MARKER = ".git"  # нет маркера - корнем считается сам cwd (F-313, F-704)

CLASS_ALL = "ALL"
CLASS_UG_OMITTED = "UG_OMITTED"
CLASS_PROJECT_OMITTED = "PROJECT_OMITTED"
CLASS_TRUNCATED = "TRUNCATED"


class FileEntry(NamedTuple):
    """Файл-кандидат: размер и метаданные идентичности (content_key - sha256 содержимого), без самого текста."""

    display: str
    size: int
    is_canon: bool = False
    directory: str = ""
    content_key: Optional[str] = None
    user_global: bool = False


class RenderResult(NamedTuple):
    """Итог рендера набора файлов под maxBytes."""

    cls: str
    kept: List[str]
    omitted: List[str]
    truncated: Optional[Tuple[str, int, int]]
    block_bytes: int
    canon_copies: int
    marker: str


class Result(NamedTuple):
    """Итог `evaluate`: код выхода, причины, запасы окна и рекомендуемый maxBytes."""

    exit_code: int
    reasons: List[str]
    lower_margin: int
    upper_margin: Optional[int]
    recommended: Optional[int]
    window_low: int = 0
    window_high: Optional[int] = None
    renders: Optional[Dict[str, RenderResult]] = None
    line_margin: Optional[int] = None
    line_estimates: Optional[Dict[str, Tuple[int, bool]]] = (
        None  # cwd -> (байт строки журнала, точный ли расчёт)
    )


def make_user_global(canon_size: int) -> FileEntry:
    """Секция user-global: всегда первая, всегда копия канона (CLAUDE.md/.local для неё не читаются, F-312)."""
    return FileEntry(UG_DISPLAY, canon_size, True, "~/.dsh", None, True)


def section_bytes(display: str, size: int) -> int:
    """Размер секции: заголовок с display path плюс тело файла."""
    return SECTION_FIXED + len(display.encode("utf-8")) + size


def estimate_block_bytes(n_sections: int, files_total: int) -> int:
    """Формула AD-006 `279 + 32·N + Σбайт` - быстрая оценка без меток; точная - `render_plan`."""
    return FORMULA_BASE + FORMULA_PER_SECTION * n_sections + files_total


def marker_text(
    maxbytes: int, omitted: Sequence[str], truncated: Optional[Tuple[str, int, int]]
) -> str:
    """Строка-метка бюджета без завершающей пустой строки; пустая, если ничего не отброшено."""
    parts: List[str] = []
    if omitted:
        parts.append("omitted " + ", ".join(omitted))
    if truncated is not None:
        path, src, dst = truncated
        parts.append("truncated %s from %d to %d bytes" % (path, src, dst))
    if not parts:
        return ""
    return MARKER_PREFIX + "%d bytes: " % maxbytes + "; ".join(parts)


def _marker_bytes(marker: str) -> int:
    """Байты метки вместе с пустой строкой после неё (метка входит в бюджет)."""
    if not marker:
        return 0
    return len(marker.encode("utf-8")) + MARKER_TAIL_BYTES


def _block(entries: Sequence[FileEntry], marker: str) -> int:
    """Длина блока: рамка + секции + метка; пустой набор без метки не даёт блока вовсе."""
    if not entries and not marker:
        return 0
    return (
        FRAME_BASE
        + sum(section_bytes(e.display, e.size) for e in entries)
        + _marker_bytes(marker)
    )


def dedupe_entries(entries: Sequence[FileEntry]) -> List[FileEntry]:
    """Дедуп только внутри одного каталога по ключу содержимого (F-314).

    Разные каталоги не схлопываются даже при побайтово равных файлах - поэтому
    user-global и проектная копия канона остаются двумя секциями. Ключ None
    (содержимое неизвестно) никогда не считается совпадением.
    """
    seen = set()  # type: set
    out: List[FileEntry] = []
    for entry in entries:
        if entry.content_key is not None:
            ident = (entry.directory, entry.content_key)
            if ident in seen:
                continue
            seen.add(ident)
        out.append(entry)
    return out


def _canon_copies(kept: Sequence[FileEntry]) -> int:
    """Число полных (неусечённых) копий канона среди оставленных секций."""
    return sum(1 for e in kept if e.is_canon)


def render_plan(entries: Sequence[FileEntry], maxbytes: int) -> RenderResult:
    """Рендер по алгоритму F-706 на чистых размерах: что останется под maxBytes."""
    items = dedupe_entries(entries)
    n = len(items)
    if _block(items, "") <= maxbytes:
        return RenderResult(
            CLASS_ALL,
            [e.display for e in items],
            [],
            None,
            _block(items, ""),
            _canon_copies(items),
            "",
        )
    # Шаг 2: отбрасываем файлы целиком с широкого начала, пока остаток с меткой влезает.
    for k in range(1, n):
        omitted = [e.display for e in items[:k]]
        marker = marker_text(maxbytes, omitted, None)
        rest = items[k:]
        size = _block(rest, marker)
        if size <= maxbytes:
            cls = (
                CLASS_UG_OMITTED
                if (k == 1 and items[0].user_global)
                else CLASS_PROJECT_OMITTED
            )
            return RenderResult(
                cls,
                [e.display for e in rest],
                omitted,
                None,
                size,
                _canon_copies(rest),
                marker,
            )
    # Шаг 3: не влезает даже последний - усекаем его (двоичный поиск по длине Y).
    last = items[-1]
    omitted = [e.display for e in items[:-1]]
    lo, hi = 0, max(last.size - 1, 0)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        marker = marker_text(maxbytes, omitted, (last.display, last.size, mid))
        if _block([last._replace(size=mid)], marker) <= maxbytes:
            lo = mid
        else:
            hi = mid - 1
    marker = marker_text(maxbytes, omitted, (last.display, last.size, lo))
    return RenderResult(
        CLASS_TRUNCATED,
        [last.display],
        omitted,
        (last.display, last.size, lo),
        _block([last._replace(size=lo)], marker),
        0,
        marker,
    )


def parse_block_limit(raw: Optional[str]) -> Optional[int]:
    """Целое значение предела из строки; None - пусто, не число или неположительное.

    Положительное вне [INSTR_LIMIT_MIN..INSTR_LIMIT_MAX] зажимается в границы диапазона.
    """
    text = (raw or "").strip()
    if not (text.isascii() and text.isdigit()):
        return None
    value = int(text)
    if value <= 0:
        return None
    return max(INSTR_LIMIT_MIN, min(INSTR_LIMIT_MAX, value))


def resolve_block_limit(environ: Optional[Mapping[str, str]] = None) -> int:
    """Предел блока agent-instructions: BRIDGE_INSTR_LIMIT -> DROID_DSH_BRIDGE_INSTR_LIMIT -> BLOCK_LIMIT."""
    env = os.environ if environ is None else environ
    for name in INSTR_LIMIT_ENV_NAMES:
        value = parse_block_limit(env.get(name))
        if value is not None:
            return value
    return BLOCK_LIMIT


def block_within_limit(block_bytes: int, limit: Optional[int] = None) -> bool:
    """Граница REQ-003 строгая: ровно предел проходит, предел + 1 - нет (None - умолчание BLOCK_LIMIT)."""
    return block_bytes <= (BLOCK_LIMIT if limit is None else limit)


def journal_line_bytes_est(text: str) -> int:
    """Оценка длины строки события в журнале без внешней оболочки события.

    Определение: UTF-8 длина `json.dumps(text, ensure_ascii=False)` - то есть JSON-строка
    блока вместе с обрамляющими кавычками: кавычки, обратные слеши, переводы строк и
    управляющие символы удлиняются экранированием, кириллица остаётся 2 Б/символ. Поэтому
    два текста одной длины дают разные оценки. Обёртка события (поля source, changes,
    id) сюда не входит - её добавляет `JOURNAL_WRAPPER_EST` при прогнозе запаса.
    """
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8"))


def render_block_text(sections: Sequence[Tuple[str, str]], marker: str = "") -> str:
    """Реальный текст блока: рамка + (метка) + секции `Instructions from: <display>` + тело.

    `sections` - (display path, текст файла) в порядке рендера. Длина в байтах равна модели
    `_block` (272 + Σ(23 + len(display) + размер) + метка + 2). Пустой набор без метки - пустой блок.
    """
    if not sections and not marker:
        return ""
    body = "\n\n".join(
        "%s%s\n\n%s" % (SECTION_HEADER, display, text) for display, text in sections
    )
    return BLOCK_HEAD + (marker + "\n\n" if marker else "") + body + "\n" + BLOCK_TAIL


def _change_entry(display: str, text: str) -> Dict[str, str]:
    """Запись changes события: scope = каталог NUL имя, path = display, digest = sha1 содержимого."""
    if display == UG_DISPLAY:
        directory, name = "user-global", posixpath.basename(display)
    else:
        directory, name = posixpath.dirname(display) or ".", posixpath.basename(display)
    return {
        "action": "set",
        "scope": directory + "\u0000" + name,
        "path": display,
        "digest": hashlib.sha1(text.encode("utf-8")).hexdigest(),
    }


def _baseline_identity(maxbytes: int) -> str:
    """Строка baselineIdentity события (внутри JSON экранируется ещё раз, это и считается)."""
    return json.dumps(
        {
            "projectRoot": "",
            "projectRootMarkers": [PROJECT_ROOT_MARKER],
            "maxBytes": maxbytes,
            "maxSourceBytes": MAX_SOURCE_BYTES,
            "instructionFileCandidates": list(CANDIDATE_NAMES[:2]),
            "localInstructionFileCandidates": list(CANDIDATE_NAMES[2:]),
        },
        separators=(",", ":"),
    )


def render_journal_line(
    block_text: str, sections: Sequence[Tuple[str, str]], maxbytes: int
) -> str:
    """Строка session.v4.jsonl с событием agent-instructions: компактный json.dumps + перевод строки."""
    event = {
        "type": "user/message",
        "seq": JOURNAL_SEQ,
        "time": JOURNAL_TIME,
        "data": {
            "content": [{"type": "text", "text": block_text}],
            "source": {
                "kind": "agent-instructions",
                "form": "instructions",
                "baseline": True,
                "baselineIdentity": _baseline_identity(maxbytes),
                "changes": [_change_entry(d, t) for d, t in sections],
            },
            "role": "user",
            "id": JOURNAL_ID,
        },
        "surfaceOp": "append",
    }
    return json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"


def exact_journal_line_bytes(
    sections: Sequence[Tuple[str, str]], maxbytes: int, marker: str = ""
) -> int:
    """Точная длина строки журнала (UTF-8) по реальным текстам файлов: блок -> событие -> json.dumps."""
    block = render_block_text(sections, marker)
    return len(render_journal_line(block, sections, maxbytes).encode("utf-8"))


def journal_line_bytes_fallback(
    block_bytes: int, displays: Sequence[str], maxbytes: int
) -> int:
    """Запасная оценка строки без текстов (только размеры): обёртка события из реального рендера
    с пустым телом (display paths входят в text, path и scope) плюс доля ESCAPE_RATIO на экранирование."""
    wrapper = len(
        render_journal_line("", [(d, "") for d in displays], maxbytes).encode("utf-8")
    )
    return wrapper + block_bytes + int(math.ceil(block_bytes * ESCAPE_RATIO))


def _line_estimate(
    rend: RenderResult,
    cwd_texts: Optional[Dict[str, str]],
    canon_text: Optional[str],
    maxbytes: int,
) -> Tuple[int, bool]:
    """Длина строки журнала для рендера: точная (по текстам) или запасная оценка по размерам."""
    sections: List[Tuple[str, str]] = []
    for display in rend.kept:
        if display == UG_DISPLAY:
            text = canon_text
        else:
            text = (cwd_texts or {}).get(display)
        if text is None:
            return journal_line_bytes_fallback(
                rend.block_bytes, rend.kept, maxbytes
            ), False
        if rend.truncated is not None and display == rend.truncated[0]:
            text = text.encode("utf-8")[: rend.truncated[2]].decode("utf-8", "ignore")
        sections.append((display, text))
    return exact_journal_line_bytes(sections, maxbytes, rend.marker), True


def evaluate(
    canon_size: int,
    cwd_files: Dict[str, Sequence[FileEntry]],
    maxbytes: int,
    req003_cwds: Sequence[str] = (),
    strict_req003: bool = False,
    texts: Optional[Dict[str, Dict[str, str]]] = None,
    canon_text: Optional[str] = None,
    limit: Optional[int] = None,
) -> Result:
    """Чистая оценка окна maxBytes без файловой системы.

    `cwd_files` - метка cwd -> проектные файлы в порядке рендера (user-global добавляется
    здесь). `req003_cwds` - метки cwd, для которых действует предел блока `limit` (None -
    `BLOCK_LIMIT`; по решению владельца REQ-003 принимается только в KB: для WA/AB условие
    недостижимо, F-724).
    `texts` (метка cwd -> display -> текст файла) и `canon_text` включают точный расчёт строки
    журнала; нет текста хотя бы одной оставленной секции - запасная оценка по размерам.
    `strict_req003` поднимает REQ003_SIZE_EXCEEDED до exit 2 (рабочий CLI всегда включает его).
    """
    limit = BLOCK_LIMIT if limit is None else limit
    reasons: List[str] = []
    renders: Dict[str, RenderResult] = {}
    line_estimates: Dict[str, Tuple[int, bool]] = {}
    lowers: List[int] = []
    uppers: List[int] = []
    severe = False
    warn = False
    ug = make_user_global(canon_size)
    for label, files in cwd_files.items():
        entries = dedupe_entries([ug] + list(files))
        rend = render_plan(entries, maxbytes)
        renders[label] = rend
        line_estimates[label] = _line_estimate(
            rend, texts.get(label) if texts else None, canon_text, maxbytes
        )
        full = _block(entries, "")
        if rend.canon_copies == 0:
            reasons.append(
                "CANON_LOST cwd=%s: канон не попал в запрос (класс %s, omitted=%s)"
                % (label, rend.cls, ",".join(rend.omitted) or "-")
            )
            severe = True
        elif rend.canon_copies >= 2:
            reasons.append(
                "DUPLICATE_RETURNED cwd=%s: копий канона в запросе %d"
                % (label, rend.canon_copies)
            )
            severe = True
        if sum(1 for e in entries if e.is_canon) >= 2:
            uppers.append(full - 1)
            rest = entries[1:]
            lowers.append(_block(rest, marker_text(maxbytes, [ug.display], None)))
        else:
            lowers.append(full)
    window_low = max(lowers) if lowers else 0
    window_high = min(uppers) if uppers else None
    lower_margin = maxbytes - window_low
    upper_margin = None if window_high is None else window_high - maxbytes

    line_margin: Optional[int] = None
    for label in req003_cwds:
        rend = renders.get(label)
        if rend is None:
            continue
        line_est = line_estimates[label][0]
        margin = limit - line_est
        line_margin = margin if line_margin is None else min(line_margin, margin)
        if not block_within_limit(rend.block_bytes, limit):
            reasons.append(
                "REQ003_SIZE_EXCEEDED cwd=%s basis=block block=%d limit=%d"
                % (label, rend.block_bytes, limit)
            )
            warn = True
            severe = severe or strict_req003
        elif not block_within_limit(line_est, limit):
            reasons.append(
                "REQ003_SIZE_EXCEEDED cwd=%s basis=line_estimate line_est=%d limit=%d"
                % (label, line_est, limit)
            )
            warn = True
            severe = severe or strict_req003
        elif margin < LINE_MARGIN_MIN:
            reasons.append(
                "LINE_ORACLE_RISK cwd=%s: запас строки журнала %d Б < %d"
                % (label, margin, LINE_MARGIN_MIN)
            )
            warn = True

    if lower_margin < MARGIN_MIN:
        reasons.append(
            "LOW_MARGIN_LOWER: запас снизу %d Б < %d (рост проектных файлов/канона съест окно)"
            % (lower_margin, MARGIN_MIN)
        )
        warn = True
    if upper_margin is not None and upper_margin < MARGIN_MIN:
        reasons.append(
            "LOW_MARGIN_UPPER: запас сверху %d Б < %d (уменьшение канона вернёт дубль)"
            % (upper_margin, MARGIN_MIN)
        )
        warn = True

    exit_code = 2 if severe else (1 if warn else 0)
    return Result(
        exit_code,
        reasons,
        lower_margin,
        upper_margin,
        recommend_maxbytes(window_low, window_high),
        window_low,
        window_high,
        renders,
        line_margin,
        line_estimates,
    )


def recommend_maxbytes(window_low: int, window_high: Optional[int]) -> Optional[int]:
    """Рекомендуемый maxBytes: наибольшее кратное 4 КиБ с запасом >= 4096 Б с обеих сторон.

    Нет верхней границы (в наборе cwd нет дубля) - наименьшее кратное 4 КиБ с запасом снизу.
    Нет подходящего кратного - середина окна, округлённая вниз; окно пусто - None.
    """
    if window_high is None:
        need = window_low + MARGIN_MIN
        return -(-need // ALIGN) * ALIGN
    if window_high < window_low:
        return None
    top = window_high - MARGIN_MIN
    cand = (top // ALIGN) * ALIGN
    if cand >= window_low + MARGIN_MIN:
        return cand
    return (window_low + window_high) // 2


# ---------------------------------------------------------------- файловая система (только stat)


def _find_project_root(cwd: str) -> str:
    """Ближайший предок с маркером корня проекта; нет маркера - сам cwd (F-313)."""
    cur = os.path.realpath(cwd)
    while True:
        if os.path.lexists(os.path.join(cur, PROJECT_ROOT_MARKER)):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return os.path.realpath(cwd)
        cur = parent


def collect_cwd_entries(
    cwd: str, canon_real: str, texts_out: Optional[Dict[str, str]] = None
) -> Tuple[List[FileEntry], bool]:
    """Проектные файлы цепочки root -> cwd; (список, cwd существует).

    Файл читается один раз: размер - длина содержимого (симлинк следуется, как у клиента),
    `content_key` - sha256 содержимого (RW-003): два разных файла с одинаковым текстом и один файл
    под двумя именами в одном каталоге схлопываются `dedupe_entries`. Симлинк на канон помечается
    is_canon по realpath. Содержимое наружу не отдаётся и не печатается; `texts_out`
    (display -> текст) заполняется только по просьбе вызывающего для точного расчёта строки журнала.
    Нечитаемый файл получает ключ None (не схлопывается) и размер из os.stat.
    """
    if not os.path.isdir(cwd):
        return [], False
    real_cwd = os.path.realpath(cwd)
    root = _find_project_root(real_cwd)
    chain: List[str] = []
    cur = real_cwd
    while True:
        chain.append(cur)
        if cur == root:
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    chain.reverse()
    out: List[FileEntry] = []
    for directory in chain:
        for name in CANDIDATE_NAMES:
            path = os.path.join(directory, name)
            try:
                st = os.stat(path)
            except FileNotFoundError:
                continue
            except NotADirectoryError:
                continue
            if not os.path.isfile(path):
                continue
            real = os.path.realpath(path)
            display = os.path.relpath(path, real_cwd).replace(os.sep, "/")
            size, key = st.st_size, None
            try:
                with open(path, "rb") as handle:
                    data = handle.read()
                size, key = len(data), hashlib.sha256(data).hexdigest()
                if texts_out is not None:
                    texts_out[display] = data.decode("utf-8", "replace")
            except OSError:
                pass
            out.append(
                FileEntry(display, size, real == canon_real, directory, key, False)
            )
    return out, True


# ---------------------------------------------------------------- self-test


def _entries(canon: int, *project: Tuple[str, int, bool]) -> List[FileEntry]:
    """Набор модели zone-F: user-global плюс проектные файлы одного каталога `.`."""
    out = [make_user_global(canon)]
    for name, size, is_canon in project:
        out.append(FileEntry(name, size, is_canon, ".", None, False))
    return out


def self_test() -> List[str]:
    """Сверка модели с измерениями zone-F; возвращает список расхождений (пусто - успех)."""
    fails: List[str] = []
    canon = 55417  # снимок zone-F (F-704), не боевой файл
    kb = _entries(canon, ("AGENTS.md", canon, True))
    ab = _entries(canon, ("AGENTS.md", 37520, False), ("CLAUDE.md", 448, False))
    wa = _entries(canon, ("AGENTS.md", 23245, False), ("CLAUDE.md", 478, False))
    dw = _entries(canon)
    exact = [
        ("KB M=111177", kb, 111177, CLASS_ALL, 111177),
        ("KB M=111176", kb, 111176, CLASS_UG_OMITTED, 55790),
        ("KB M=98304", kb, 98304, CLASS_UG_OMITTED, 55789),
        ("AB M=93760", ab, 93760, CLASS_ALL, 93760),
        ("AB M=93759", ab, 93759, CLASS_UG_OMITTED, 38372),
        ("WA M=79515", wa, 79515, CLASS_ALL, 79515),
        ("WA M=79514", wa, 79514, CLASS_UG_OMITTED, 24127),
        ("DW M=55728", dw, 55728, CLASS_ALL, 55728),
        ("DW M=55731", dw, 55731, CLASS_ALL, 55728),
        ("DW M=55500", dw, 55500, CLASS_TRUNCATED, 55500),
        ("KB M=55500", kb, 55500, CLASS_TRUNCATED, 55500),
        ("AB M=30000", ab, 30000, CLASS_PROJECT_OMITTED, 831),
    ]
    for name, entries, maxbytes, cls, block in exact:
        got = render_plan(entries, maxbytes)
        if got.cls != cls or got.block_bytes != block:
            fails.append(
                "%s: ожидалось %s/%d, получено %s/%d"
                % (name, cls, block, got.cls, got.block_bytes)
            )
    # Усечение: реальная граница UTF-8 может быть на 1-3 Б ниже модельной (F-707).
    for name, entries, maxbytes, y_meas in (
        ("KB M=40000", kb, 40000, 39580),
        ("KB M=55500", kb, 55500, 55081),
        ("DW M=55500", dw, 55500, 55093),
    ):
        got = render_plan(entries, maxbytes)
        y_model = got.truncated[2] if got.truncated else -1
        if not (y_meas <= y_model <= y_meas + 3):
            fails.append(
                "%s: усечение Y=%d вне [%d..%d]" % (name, y_model, y_meas, y_meas + 3)
            )
    # Формула AD-006 совпадает с путь-зависимой моделью на типичных наборах.
    for name, entries in (("KB", kb), ("AB", ab), ("WA", wa), ("DW", dw)):
        formula = estimate_block_bytes(len(entries), sum(e.size for e in entries))
        model = _block(entries, "")
        if formula != model:
            fails.append("формула %s: %d != %d" % (name, formula, model))
    # Граница REQ-003 строгая: умолчание BLOCK_LIMIT и явный предел.
    for limit, value, ok in (
        (None, BLOCK_LIMIT - 1, True),
        (None, BLOCK_LIMIT, True),
        (None, BLOCK_LIMIT + 1, False),
        (60000, 60000, True),
        (60000, 60001, False),
    ):
        if block_within_limit(value, limit) != ok:
            fails.append(
                "граница предела %d: %d -> %s"
                % (BLOCK_LIMIT if limit is None else limit, value, not ok)
            )
    # Разбор предела: пустое/нечисловое/отрицательное -> умолчание, вне диапазона -> зажим.
    for environ, expected in (
        ({}, BLOCK_LIMIT),
        ({"BRIDGE_INSTR_LIMIT": ""}, BLOCK_LIMIT),
        ({"BRIDGE_INSTR_LIMIT": "abc"}, BLOCK_LIMIT),
        ({"BRIDGE_INSTR_LIMIT": "-5"}, BLOCK_LIMIT),
        ({"BRIDGE_INSTR_LIMIT": "120000"}, 120000),
        ({"DROID_DSH_BRIDGE_INSTR_LIMIT": "70000"}, 70000),
        ({"BRIDGE_INSTR_LIMIT": "80000", "DROID_DSH_BRIDGE_INSTR_LIMIT": "70000"}, 80000),
        ({"BRIDGE_INSTR_LIMIT": "1"}, INSTR_LIMIT_MIN),
        ({"BRIDGE_INSTR_LIMIT": "9999999"}, INSTR_LIMIT_MAX),
    ):
        got = resolve_block_limit(environ)
        if got != expected:
            fails.append("предел %r: %d != %d" % (environ, got, expected))
    # Golden: равная длина, разное экранирование -> разные оценки, равные json.dumps.
    plain = "a" * 100
    quotes = '"' * 100
    newlines = "\n" * 100
    cyr = "я" * 100
    golden = ((plain, 102), (quotes, 202), (newlines, 202), (cyr, 202))
    for text, expected in golden:
        if journal_line_bytes_est(text) != expected:
            fails.append(
                "golden journal_line_bytes_est(%r...) != %d" % (text[:3], expected)
            )
    # Окно на снимке: запасы при 106 496 = 12 736 / 4 680.
    res = evaluate(
        canon,
        {"KB": kb[1:], "WA": wa[1:], "AB": ab[1:], "DW": []},
        SNAPSHOT_MAXBYTES,
        ("KB",),
    )
    if (res.lower_margin, res.upper_margin, res.exit_code) != (12736, 4680, 0):
        fails.append(
            "окно снимка: %r/%r/exit %d"
            % (res.lower_margin, res.upper_margin, res.exit_code)
        )
    if res.recommended != SNAPSHOT_MAXBYTES:
        fails.append(
            "рекомендуемый maxBytes на снимке %r != %d"
            % (res.recommended, SNAPSHOT_MAXBYTES)
        )
    return fails


# ---------------------------------------------------------------- CLI


def _say(message: str, stream=None) -> None:
    """Вывод CLI в stdout/stderr (встроенная печать в проекте не используется)."""
    (stream or sys.stdout).write(message + "\n")


def _safe_stdout() -> None:
    """Не падать на не-UTF-8 локали: пути кириллические, печатаем с заменой."""
    reconf = getattr(sys.stdout, "reconfigure", None)
    if reconf is not None:
        reconf(errors="backslashreplace")


def _fmt_margin(value: Optional[int]) -> str:
    return "n/a" if value is None else "%d" % value


def run_check(
    maxbytes: int,
    cwds: Sequence[Tuple[str, str]],
    canon_path: str,
    limit: Optional[int] = None,
) -> int:
    """Читает файлы, печатает прогноз по каждому cwd, запасы и причины; возвращает код выхода.

    REQ-003 строгий (strict_req003=True): превышение предела блока/строки KB даёт exit 2.
    Предел `limit` - параметр, иначе из окружения (`resolve_block_limit`).
    """
    limit = resolve_block_limit() if limit is None else limit
    try:
        canon_size = os.stat(canon_path).st_size
    except FileNotFoundError:
        _say("CANON_LOST: канон не найден: %s" % canon_path)
        return 2
    canon_real = os.path.realpath(canon_path)
    canon_text: Optional[str] = None
    try:
        with open(canon_path, "rb") as handle:
            canon_bytes = handle.read()
        canon_size = len(canon_bytes)
        canon_text = canon_bytes.decode("utf-8", "replace")
    except OSError:
        pass
    _say(
        "mode=PLANNED maxbytes=%d canon=%s size=%d block_limit=%d"
        % (maxbytes, canon_path, canon_size, limit)
    )
    cwd_files: Dict[str, Sequence[FileEntry]] = {}
    texts: Dict[str, Dict[str, str]] = {}
    exists: Dict[str, bool] = {}
    paths: Dict[str, str] = {}
    for label, path in cwds:
        texts[label] = {}
        files, ok = collect_cwd_entries(path, canon_real, texts[label])
        cwd_files[label] = files
        exists[label] = ok
        paths[label] = path
    req_labels = [label for label, path in cwds if path == KB_CWD]
    res = evaluate(
        canon_size,
        cwd_files,
        maxbytes,
        req_labels,
        strict_req003=True,
        texts=texts,
        canon_text=canon_text,
        limit=limit,
    )
    for label, _path in cwds:
        rend = (res.renders or {})[label]
        files = cwd_files[label]
        listing = (
            ", ".join(
                "%s=%d%s" % (f.display, f.size, "(canon)" if f.is_canon else "")
                for f in files
            )
            or "-"
        )
        note = "" if exists[label] else " [cwd отсутствует]"
        canon_state = "present" if rend.canon_copies >= 1 else "LOST"
        dup_state = "RETURNED" if rend.canon_copies >= 2 else "absent"
        line_est, exact = (res.line_estimates or {})[label]
        _say("cwd[%s] %s%s" % (label, paths[label], note))
        _say("  files: %s" % listing)
        _say(
            "  forecast block=%d class=%s sections=%d omitted=%s line_est=%d line_mode=%s canon=%s dup=%s"
            % (
                rend.block_bytes,
                rend.cls,
                len(rend.kept),
                ",".join(rend.omitted) or "-",
                line_est,
                "exact" if exact else "size-estimate",
                canon_state,
                dup_state,
            )
        )
    _say(
        "window=[%d..%s] maxbytes=%d"
        % (res.window_low, _fmt_margin(res.window_high), maxbytes)
    )
    _say(
        "lower_margin=%d upper_margin=%s line_margin=%s"
        % (
            res.lower_margin,
            _fmt_margin(res.upper_margin),
            _fmt_margin(res.line_margin),
        )
    )
    _say("recommended_maxbytes=%s" % _fmt_margin(res.recommended))
    if res.reasons:
        for reason in res.reasons:
            _say("reason: %s" % reason)
    else:
        _say("OK: канон сохраняется везде, дубль в KB отсутствует; mode=PLANNED")
    _say("exit=%d" % res.exit_code)
    return res.exit_code


def _user_global_problem(canon_real: str, canon_bytes: bytes) -> Optional[str]:
    """Тонкий фасад домена `canon_delivery` (None - доставка канона в порядке)."""
    return canon_delivery.diagnose_delivery_error(
        canon_bytes, canon_real, CANON_ANCHOR_PATH, UG_PATH
    )


def check_installed(
    maxbytes: int,
    cwds: Sequence[Tuple[str, str]],
    canon_path: str,
    limit: Optional[int] = None,
) -> Optional[Result]:
    """Тот же прогноз, что `run_check`, но без печати (для автоматического контура моста).

    None - канон не найден; exit_code 2 c CANON_LOST / DUPLICATE_RETURNED - сломана доставка канона
    (якорь или user-global, см. `canon_delivery`); предел блока `limit` - параметр или окружение.
    """
    try:
        with open(canon_path, "rb") as handle:
            canon_bytes = handle.read()
    except OSError:
        return None
    canon_text = canon_bytes.decode("utf-8", "replace")
    canon_real = os.path.realpath(canon_path)
    problem = _user_global_problem(canon_real, canon_bytes)
    if problem is not None:
        return Result(2, [problem], 0, None, None)
    cwd_files: Dict[str, Sequence[FileEntry]] = {}
    texts: Dict[str, Dict[str, str]] = {}
    for label, path in cwds:
        texts[label] = {}
        cwd_files[label], _ = collect_cwd_entries(path, canon_real, texts[label])
    req_labels = [label for label, path in cwds if path == KB_CWD]
    return evaluate(
        len(canon_bytes),
        cwd_files,
        maxbytes,
        req_labels,
        strict_req003=True,
        texts=texts,
        canon_text=canon_text,
        limit=resolve_block_limit() if limit is None else limit,
    )


def _scan_agent_instructions_maxbytes(
    lines: Sequence[str], *, require_preset_standard: bool
) -> Tuple[int, Optional[int]]:
    """Сканирует YAML-патч на `agent-instructions -> config -> maxBytes`.

    При `require_preset_standard=True` ищет блок `- id: preset-standard` и внутри него плагин
    `- id: agent-instructions`; при `False` — верхнеуровневый элемент `- id: agent-instructions`
    без пресета. Возвращает `(число_совпавших_корневых_элементов, maxBytes_или_None)`.
    """
    in_scope = False
    in_plugin = False
    disabled = False
    scope_count = plugins = configs = 0
    flow_config = False
    plugin_indent = config_indent = child_indent = -1
    hits: List[Tuple[str, bool]] = []
    for line in lines:
        if re.match(r"^-(?:\s|$)", line):
            if require_preset_standard:
                in_scope = re.match(r"^- id:\s*preset-standard\s*$", line) is not None
                in_plugin = False
            else:
                in_scope = (
                    re.match(r"^- id:\s*[\"']?agent-instructions[\"']?\s*$", line)
                    is not None
                )
                in_plugin = in_scope
                plugins += in_plugin
                plugin_indent = 0
            scope_count += in_scope
            config_indent = child_indent = -1
            continue
        if not in_scope:
            continue
        if require_preset_standard and re.match(r"^\s+- id:", line):
            in_plugin = (
                re.match(r"^\s+- id:\s*[\"']?agent-instructions[\"']?\s*$", line)
                is not None
            )
            plugins += in_plugin
            plugin_indent = len(line) - len(line.lstrip())
            config_indent = child_indent = -1
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if in_plugin and indent <= plugin_indent:
            in_plugin = False
            config_indent = child_indent = -1
        if config_indent >= 0 and indent <= config_indent:
            config_indent = child_indent = -1  # блок config закрыт
        if (
            in_plugin
            and indent > plugin_indent
            and re.match(r"^[\"']?disabled[\"']?\s*:", stripped)
        ):
            if (
                re.match(
                    r"^[\"']?disabled[\"']?\s*:\s*[\"']?false[\"']?\s*$",
                    stripped,
                    re.IGNORECASE,
                )
                is None
            ):
                disabled = True
            continue
        if (
            in_plugin
            and indent > plugin_indent
            and re.match(r"^[\"']?config[\"']?\s*:", stripped)
        ):
            configs += 1  # ключ config считается в любой форме значения (block, flow `{...}`, inline)
            config_indent, child_indent = indent, -1
            flow_config |= (
                re.match(r"^[\"']?config[\"']?\s*:\s*$", stripped) is None
            )  # не блочная форма: неоднозначно
            continue
        if config_indent >= 0 and child_indent < 0:
            child_indent = indent
        found = re.match(r"^[\"']?maxBytes[\"']?\s*:\s*(.*?)\s*$", stripped)
        # Только совпадения внутри единственного блока config плагина agent-instructions;
        # maxBytes-подобный текст за пределами этого блока не создаёт ложной неоднозначности.
        if found and in_plugin and configs == 1:
            # Отбрасывает хвостовой `# ...` комментарий вне кавычек (и пробел перед ним), чтобы
            # `"4096  # bytes"` считался валидным числом, а не PROFILE_MAXBYTES_UNREADABLE.
            value = _strip_yaml_comment(found.group(1))
            hits.append((value, indent == child_indent))
    if (
        scope_count != 1
        or plugins != 1
        or disabled
        or configs != 1
        or flow_config
        or len(hits) != 1
        or not hits[0][1]
        or not (hits[0][0].isascii() and hits[0][0].isdigit())
    ):
        return scope_count, None
    return scope_count, int(hits[0][0])


def parse_profile_maxbytes(text: str) -> Optional[int]:
    """maxBytes плагина agent-instructions в YAML-патче профиля DSH (`preset-standard` или без пресета).

    Построчный разбор без YAML-библиотеки: сначала ищется пресет `- id: preset-standard` и в нём плагин
    `- id: agent-instructions`; если есть хотя бы один `preset-standard`, возвращается только его результат
    (без отката на верхний уровень), а при наличии любого другого `^- id: preset-*` возвращается None.
    Только в профилях без пресетов (например `headless`) допускается верхнеуровневый `- id: agent-instructions`
    без `disabled: true`. Принимается только единственный путь `agent-instructions -> config -> maxBytes`
    (прямой потомок блочного `config`), без других `maxBytes` внутри выбранного корневого элемента; при
    любой неоднозначности возвращается None.
    """
    lines = text.splitlines()
    preset_count, preset_value = _scan_agent_instructions_maxbytes(
        lines, require_preset_standard=True
    )
    if preset_count > 0:
        return preset_value
    if _has_declared_preset(lines):
        return None
    _, top_value = _scan_agent_instructions_maxbytes(
        lines, require_preset_standard=False
    )
    return top_value


_YAML_KV_RE = re.compile(
    r"""^(?:(?:"([^"\\]*(?:\\.[^"\\]*)*)"|'([^']*(?:''[^']*)*)')\s*:\s*(.*)|(<<|[A-Za-z0-9_.-]+)\s*:(?:\s+(.*)|$))$"""
)
_YAML_DQ_KEY_RE = re.compile(r"""^"([^"\\]*(?:\\.[^"\\]*)*)"\s*:""")


def _strip_yaml_comment(value: str) -> str:
    """Убирает хвостовой `# ...` комментарий вне кавычек (только в начале строки или после пробела)."""
    in_quote: Optional[str] = None
    i = 0
    length = len(value)
    while i < length:
        ch = value[i]
        if in_quote == "'":
            if ch == "'":
                if i + 1 < length and value[i + 1] == "'":
                    i += 2
                    continue
                in_quote = None
        elif in_quote == '"':
            if ch == "\\" and i + 1 < length:
                i += 2
                continue
            if ch == '"':
                in_quote = None
        else:
            if ch in ("'", '"'):
                in_quote = ch
            elif ch == "#" and (i == 0 or value[i - 1].isspace()):
                return value[:i].strip()
        i += 1
    return value.strip()


def _has_yaml_dq_escaped_key(text: str) -> bool:
    """True для double-quoted ключа с `\\`-экранированием (например `\\u0069d`, `\\x69d`)."""
    match = _YAML_DQ_KEY_RE.match(text)
    return bool(match and "\\" in match.group(1))


def _has_yaml_double_escape(value: str) -> bool:
    """True для double-quoted скаляра с `\\`-экранированием (fail-closed вместо полного YAML unescape)."""
    cleaned = _strip_yaml_comment(value)
    return len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"' and "\\" in cleaned[1:-1]


def _unquote_yaml_scalar(value: str) -> str:
    cleaned = _strip_yaml_comment(value)
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        inner = cleaned[1:-1]
        if cleaned[0] == "'":
            return inner.replace("''", "'")
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    return cleaned


def _parse_yaml_kv(text: str) -> Optional[Tuple[str, str]]:
    """Разбирает `key: value` (ключ без кавычек включая `<<`, в `'...'` или в `"..."`).

    Для кавыченных ключей пробел после `:` опционален (YAML 1.2: `"id":"foo"`).
    """
    match = _YAML_KV_RE.match(text)
    if not match:
        return None
    if match.group(1) is not None:
        key = match.group(1).replace('\\"', '"').replace("\\\\", "\\")
        return key, (match.group(3) or "")
    if match.group(2) is not None:
        key = match.group(2).replace("''", "'")
        return key, (match.group(3) or "")
    return match.group(4), (match.group(5) or "")


_SAFE_CORDIS_JS_SCALAR_RE = re.compile(
    r"""^!!js\s+(?:"[^"\\]*(?:\\.[^"\\]*)*"|'[^']*(?:''[^']*)*')\s*$"""
)
_SUSPICIOUS_SCALAR_TOKENS = (
    AGENT_INSTRUCTIONS_PLUGIN_ID,
    PROJECT_INSTRUCTIONS_PLUGIN_ID,
    "preset-",
    AGENT_INSTRUCTIONS_BUNDLE,
    PROJECT_INSTRUCTIONS_BUNDLE,
    "dsh-agent-instructions",
    "maxBytes",
    "{",
    "[",
)


def _is_safe_cordis_js_scalar(value: str) -> bool:
    """True только для простого скалярного элемента `- !!js "..."` без плагин/flow токенов."""
    cleaned = _strip_yaml_comment(value)
    if not _SAFE_CORDIS_JS_SCALAR_RE.match(cleaned):
        return False
    return not any(token in cleaned for token in _SUSPICIOUS_SCALAR_TOKENS)


def _is_yaml_anchor_or_alias(value: str) -> bool:
    cleaned = _strip_yaml_comment(value)
    return bool(cleaned) and cleaned[0] in ("&", "*")


def _is_yaml_anchor_or_flow(value: str) -> bool:
    cleaned = _strip_yaml_comment(value)
    return bool(cleaned) and cleaned[0] in ("{", "[", "&", "*", "!")


def _is_unreadable_yaml_scalar(value: str) -> bool:
    cleaned = _strip_yaml_comment(value)
    return (
        not cleaned
        or cleaned[0] in ("{", "[", "&", "*", "!", "|", ">")
        or _has_yaml_double_escape(cleaned)
    )


def _extract_list_entry_kv(stripped: str) -> Tuple[bool, Optional[Tuple[str, str]]]:
    """Возвращает `(unreadable, kv)` для незакомментированной YAML-строки.

    `unreadable=True` для корневых flow-объектов/списков, компактных `- -`, якорей,
    алиасов, `<<:`, экранированных double-quoted ключей, неизвестных тегов и explicit keys,
    которые строчный разбор без PyYAML обязан трактовать fail-closed.
    """
    if (
        stripped == "?"
        or stripped.startswith("? ")
        or stripped[0] in ("{", "[", "&", "*", "!")
    ):
        return True, None
    list_match = re.match(r"^-(?:\s+(.*)|$)$", stripped)
    if list_match:
        rest = _strip_yaml_comment(list_match.group(1) or "")
        if not rest:
            return False, None
        if rest == "-" or rest.startswith("- ") or rest[0] in ("{", "[", "&", "*"):
            return True, None
        if rest[0] == "!":
            if _is_safe_cordis_js_scalar(rest):
                return False, None
            return True, None
        if _has_yaml_dq_escaped_key(rest):
            return True, None
        kv = _parse_yaml_kv(rest)
    else:
        if _has_yaml_dq_escaped_key(stripped):
            return True, None
        kv = _parse_yaml_kv(stripped)
    if kv is not None and (kv[0] == "<<" or _is_yaml_anchor_or_alias(kv[1])):
        return True, None
    return False, kv


def _has_declared_plugin(lines: Sequence[str], plugin_id: str) -> bool:
    """Fail-closed проверка: есть ли в YAML объявление плагина `plugin_id` (или нечитаемый flow/anchor).

    Распознаёт `id`/`"id"`/`'id'` и `name` в любой позиции записи списка (включая flow-объекты
    и записи, где `id:` идёт после `disabled:`/`name:`). При корневых flow-объектах/списках,
    flow-списках `plugins`/`insert`, компактных `- -`, `<<:`, якорях/алиасах `&`/`*`,
    `\\`-экранах и пустых/нечитаемых `id`/`name` возвращает True.
    """
    target_names = _PLUGIN_NAMES_BY_ID.get(plugin_id, ())
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        unreadable, kv = _extract_list_entry_kv(stripped)
        if unreadable:
            return True
        if kv is None:
            continue
        key, raw_val = kv
        if key == "<<":
            return True
        if key in ("plugins", "insert") and _is_yaml_anchor_or_flow(raw_val):
            return True
        if key == "config" and _is_yaml_anchor_or_flow(raw_val):
            cleaned_cfg = _strip_yaml_comment(raw_val)
            if (
                plugin_id in cleaned_cfg
                or any(name in cleaned_cfg for name in target_names)
                or re.search(r"[\"']?(?:plugins|insert)[\"']?\s*:", cleaned_cfg)
            ):
                return True
        if key in ("id", "name"):
            if _is_unreadable_yaml_scalar(raw_val):
                return True
            val = _unquote_yaml_scalar(raw_val)
            if key == "id" and val == plugin_id:
                return True
            if key == "name" and val in target_names:
                return True
    return False


def _has_declared_preset(lines: Sequence[str]) -> bool:
    """Fail-closed проверка: есть ли в YAML объявление любого `preset-*` (или нечитаемый flow/anchor)."""
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        unreadable, kv = _extract_list_entry_kv(stripped)
        if unreadable:
            return True
        if kv is None:
            continue
        key, raw_val = kv
        if key == "<<":
            return True
        if key == "id":
            if _is_unreadable_yaml_scalar(raw_val):
                return True
            if _unquote_yaml_scalar(raw_val).startswith("preset-"):
                return True
    return False


def _collect_yaml_list_entry(
    lines: Sequence[str], start_idx: int
) -> Tuple[bool, int, List[Tuple[int, str]]]:
    """Собирает строки одной YAML-записи списка с точным отступом прямых ключей.

    Возвращает `(unreadable, key_indent, [(indent, content), ...])`.
    """
    line = lines[start_idx]
    match = re.match(r"^(\s*)-(?:\s+(.*)|$)$", line)
    if not match:
        return True, -1, []
    dash_indent = len(match.group(1))
    raw_rest = match.group(2)
    rest = _strip_yaml_comment(raw_rest or "")
    entries: List[Tuple[int, str]] = []
    key_indent = -1
    if rest:
        if rest == "-" or rest.startswith("- ") or rest[0] in ("{", "[", "&", "*"):
            return True, -1, []
        if rest[0] == "!":
            if _is_safe_cordis_js_scalar(rest):
                return False, -1, []
            return True, -1, []
        key_indent = line.index(rest, dash_indent + 1)
        entries.append((key_indent, rest))
    for next_line in lines[start_idx + 1 :]:
        stripped = next_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(next_line) - len(next_line.lstrip())
        if indent <= dash_indent:
            break
        if key_indent < 0:
            key_indent = indent
        elif indent < key_indent:
            break
        entries.append((indent, stripped))
    return False, key_indent, entries


def _eval_project_instructions_entry(
    key_indent: int, entries: Sequence[Tuple[int, str]]
) -> Tuple[bool, Optional[int]]:
    """Проверяет одну запись списка на `project-instructions -> config -> maxBytes`.

    Возвращает `(is_target_plugin, maxBytes_или_None)`.
    """
    ids: List[str] = []
    names: List[str] = []
    disabled = False
    disabled_count = 0
    config_count = 0
    bad_config = False
    stray_maxbytes = False
    unreadable_field = False
    config_lines: List[Tuple[int, str]] = []
    in_direct_config = False
    for indent, content in entries:
        if _has_yaml_dq_escaped_key(content):
            unreadable_field = True
            continue
        kv = _parse_yaml_kv(content)
        if indent == key_indent:
            in_direct_config = False
            if kv is None:
                unreadable_field = True
                continue
            key, raw_val = kv
            if key == "<<" or _is_yaml_anchor_or_alias(raw_val):
                unreadable_field = True
                continue
            if key == "id":
                if _is_unreadable_yaml_scalar(raw_val):
                    unreadable_field = True
                ids.append(_unquote_yaml_scalar(raw_val))
            elif key == "name":
                if _is_unreadable_yaml_scalar(raw_val):
                    unreadable_field = True
                names.append(_unquote_yaml_scalar(raw_val))
            elif key == "disabled":
                disabled_count += 1
                if _is_unreadable_yaml_scalar(raw_val):
                    disabled = True
                elif _unquote_yaml_scalar(raw_val).lower() != "false":
                    disabled = True
            elif key == "config":
                config_count += 1
                in_direct_config = True
                if _strip_yaml_comment(raw_val) != "":
                    bad_config = True
            elif key == "maxBytes":
                stray_maxbytes = True
            continue
        if in_direct_config and indent > key_indent:
            config_lines.append((indent, content))
        elif kv is not None and kv[0] == "maxBytes":
            stray_maxbytes = True
    is_target = (
        PROJECT_INSTRUCTIONS_PLUGIN_ID in ids
        or PROJECT_INSTRUCTIONS_BUNDLE in names
    )
    if not is_target:
        return False, None
    if (
        unreadable_field
        or disabled
        or disabled_count > 1
        or ids != [PROJECT_INSTRUCTIONS_PLUGIN_ID]
        or (names and names != [PROJECT_INSTRUCTIONS_BUNDLE])
        or config_count != 1
        or bad_config
        or stray_maxbytes
    ):
        return True, None
    child_indent = -1
    hits: List[Tuple[str, bool]] = []
    for indent, content in config_lines:
        if child_indent < 0:
            child_indent = indent
        if (
            (indent == child_indent and re.match(r"^-(?:\s|$)", content))
            or content == "?"
            or content.startswith("? ")
            or content[0] in ("{", "[", "&", "*", "!")
            or _has_yaml_dq_escaped_key(content)
        ):
            return True, None
        kv = _parse_yaml_kv(content)
        if kv is None:
            continue
        if kv[0] == "<<" or _is_yaml_anchor_or_alias(kv[1]):
            return True, None
        if kv[0] == "maxBytes":
            if _has_yaml_double_escape(kv[1]):
                return True, None
            hits.append((_strip_yaml_comment(kv[1]), indent == child_indent))
    if (
        len(hits) != 1
        or not hits[0][1]
        or not (hits[0][0].isascii() and hits[0][0].isdigit())
        or int(hits[0][0]) <= 0
    ):
        return True, None
    return True, int(hits[0][0])


def parse_project_instructions_maxbytes(text: str) -> Optional[int]:
    """maxBytes плагина `dsh-project-instructions` (id `project-instructions`) из cordis.patch.yml.

    Принимает как запись внутри `- insert:`, так и override верхнего уровня.
    Fail-closed: требуется ровно одно объявление без `disabled: true`, при наличии `name`
    оно должно совпадать с `dsh-project-instructions`, один блочный прямой `config:` (на точном
    отступе ключей плагина) и ровно один прямой потомок `maxBytes` — положительное ASCII-целое.
    Любой flow/anchor/merge, вложенный `other -> config -> maxBytes` или посторонний `maxBytes`
    внутри записи плагина возвращают None.
    """
    lines = text.splitlines()
    plugins = 0
    value: Optional[int] = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if (
            stripped == "?"
            or stripped.startswith("? ")
            or stripped[0] in ("{", "[", "&", "*", "!")
        ):
            return None
        if re.match(r"^-\s*$", stripped) or re.match(r"^-\s+", stripped):
            unreadable, key_indent, entries = _collect_yaml_list_entry(lines, idx)
            if unreadable:
                return None
            if key_indent < 0:
                continue
            is_target, entry_value = _eval_project_instructions_entry(
                key_indent, entries
            )
            if is_target:
                plugins += 1
                value = entry_value
            continue
        if _has_yaml_dq_escaped_key(stripped):
            return None
        kv = _parse_yaml_kv(stripped)
        if kv is not None and (
            kv[0] == "<<"
            or _is_yaml_anchor_or_alias(kv[1])
            or (
                kv[0] in ("plugins", "insert")
                and _is_yaml_anchor_or_flow(kv[1])
            )
        ):
            return None
    if plugins != 1:
        return None
    return value


def read_profile_bundles(profile_dir: str) -> Optional[List[str]]:
    """Список `dsh.profile.bundles` из `<profile_dir>/package.json` или None при ошибке/отсутствии."""
    manifest_path = os.path.join(profile_dir, PROFILE_MANIFEST_FILE)
    try:
        with open(manifest_path, "r", encoding="utf-8", errors="replace") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    dsh = data.get("dsh")
    if not isinstance(dsh, dict):
        return None
    profile = dsh.get("profile")
    if not isinstance(profile, dict):
        return None
    bundles = profile.get("bundles")
    if not isinstance(bundles, list) or not all(
        isinstance(item, str) and item for item in bundles
    ):
        return None
    return list(bundles)


def is_non_instruction_profile(profile_dir: str, patch_text: str) -> bool:
    """True только для явно разрешённых профилей без инструкций (например, `acp`).

    Если профиль явно объявляет `agent-instructions`, `project-instructions` или любой
    `preset-*`, либо содержит любой бандл вне allowlist — возвращается False (fail-closed).
    """
    lines = patch_text.splitlines()
    if (
        _has_declared_plugin(lines, AGENT_INSTRUCTIONS_PLUGIN_ID)
        or _has_declared_plugin(lines, PROJECT_INSTRUCTIONS_PLUGIN_ID)
        or _has_declared_preset(lines)
    ):
        return False
    bundles = read_profile_bundles(profile_dir)
    if not bundles:
        return False
    bundle_set = set(bundles)
    allowed = NON_INSTRUCTION_BASE_BUNDLES | NON_INSTRUCTION_APP_BUNDLES
    return bool(bundle_set & NON_INSTRUCTION_APP_BUNDLES) and bundle_set <= allowed


def read_profile_maxbytes(
    profile_dir: str, patch_text: Optional[str] = None
) -> Optional[int]:
    """Читает эффективный `maxBytes` профиля DSH (legacy или мигрированный `dsh-project-instructions`).

    1. Если в `cordis.patch.yml` явно объявлен `agent-instructions` — используется только строгий
       legacy-разбор `parse_profile_maxbytes` без отката на бандлы.
    2. Иначе, если `dsh-project-instructions` подключён в `dsh.profile.bundles` (вместе с
       `dsh-canon-section`), берётся override `project-instructions` из `cordis.patch.yml` либо
       `node_modules/dsh-project-instructions/cordis.patch.yml`.
    3. Любая неоднозначность, отсутствие или повреждение возвращают None (fail-closed).
    """
    if patch_text is None:
        patch_path = os.path.join(profile_dir, PROFILE_FILE)
        try:
            with open(patch_path, "r", encoding="utf-8", errors="replace") as handle:
                patch_text = handle.read()
        except OSError:
            return None
    lines = patch_text.splitlines()
    if _has_declared_plugin(lines, "agent-instructions"):
        return parse_profile_maxbytes(patch_text)
    bundles = read_profile_bundles(profile_dir)
    if bundles is not None and PROJECT_INSTRUCTIONS_BUNDLE in bundles:
        if CANON_SECTION_BUNDLE not in bundles:
            return None
        if _has_declared_plugin(lines, PROJECT_INSTRUCTIONS_PLUGIN_ID):
            return parse_project_instructions_maxbytes(patch_text)
        bundle_patch_path = os.path.join(
            profile_dir, "node_modules", PROJECT_INSTRUCTIONS_BUNDLE, PROFILE_FILE
        )
        try:
            with open(bundle_patch_path, "r", encoding="utf-8", errors="replace") as handle:
                bundle_text = handle.read()
        except OSError:
            return None
        return parse_project_instructions_maxbytes(bundle_text)
    return None


def find_profiles(profiles_dir: str) -> List[Tuple[str, str, Optional[int]]]:
    """Установленные профили: (имя, путь к cordis.patch.yml, maxBytes или None). Только чтение.

    Каталоги резервных копий (`*.bak*`), каталоги без `cordis.patch.yml` и явно разрешённые
    профили без инструкций (`acp`) пропускаются. Печатаются только имя, путь и число;
    остальное содержимое профиля не выводится.
    """
    if not os.path.isdir(profiles_dir):
        return []
    found: List[Tuple[str, str, Optional[int]]] = []
    for name in sorted(os.listdir(profiles_dir)):
        profile_dir = os.path.join(profiles_dir, name)
        path = os.path.join(profile_dir, PROFILE_FILE)
        if ".bak" in name or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                patch_text = handle.read()
        except OSError:
            found.append((name, path, None))
            continue
        if is_non_instruction_profile(profile_dir, patch_text):
            continue
        found.append((name, path, read_profile_maxbytes(profile_dir, patch_text)))
    return found


def run_profiles(
    profiles_dir: str, cwds: Sequence[Tuple[str, str]], canon_path: str
) -> int:
    """Проверка установленных профилей: на каждом maxBytes - тот же прогноз, что и `--check`; итог - худший код."""
    profiles = find_profiles(profiles_dir)
    if not profiles:
        _say(
            "профили не найдены: %s (ожидается <профиль>/%s)"
            % (profiles_dir, PROFILE_FILE)
        )
        return 2
    worst = 0
    for name, path, maxbytes in profiles:
        if maxbytes is None:
            _say(
                "profile=%s path=%s: maxBytes не найден (preset-standard / agent-instructions)"
                % (name, path)
            )
            worst = 2
            continue
        _say("profile=%s path=%s maxBytes=%d" % (name, path, maxbytes))
        res = check_installed(maxbytes, cwds, canon_path)
        if res is None:
            _say("CANON_LOST: канон нечитаем %s" % canon_path)
            worst = 2
            continue
        for reason in res.reasons:
            _say("reason: %s" % reason)
        worst = max(worst, res.exit_code)
    _say("profiles exit=%d" % worst)
    return worst


def build_parser() -> argparse.ArgumentParser:
    """Парсер CLI: режимы self-test/check/profiles взаимоисключающие."""
    parser = argparse.ArgumentParser(
        prog="b_guard", description="Охранник B: прогноз блока agent-instructions DSH"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--self-test", action="store_true", help="сверить модель с границами zone-F"
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="прогноз по реальным размерам файлов (stat)",
    )
    mode.add_argument(
        "--profiles",
        action="store_true",
        help="прочитать maxBytes установленных профилей DSH (только чтение) и проверить каждый",
    )
    parser.add_argument(
        "--maxbytes", type=int, default=DEFAULT_MAXBYTES, help="планируемый maxBytes"
    )
    parser.add_argument(
        "--cwd",
        action="append",
        default=None,
        metavar="PATH",
        help="cwd для проверки (повторяемый)",
    )
    parser.add_argument("--canon", default=CANON_PATH, help="путь канона (для тестов)")
    parser.add_argument(
        "--profiles-dir",
        default=PROFILES_DIR,
        metavar="PATH",
        help="каталог профилей DSH для --profiles (по умолчанию ~/.dsh/profiles)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Точка входа: 0 - успех, 1 - мало запаса, 2 - потеря канона/дубль/превышение REQ-003/профили не найдены."""
    _safe_stdout()
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    if args.self_test:
        fails = self_test()
        for item in fails:
            _say("SELF-TEST FAIL: %s" % item)
        _say("self-test: %s" % ("FAIL (%d)" % len(fails) if fails else "OK"))
        return 1 if fails else 0
    if args.cwd:
        # Известные пути получают свои метки (KB включает ограничение REQ-003), прочие - basename.
        known = {path: label for label, path in DEFAULT_CWDS}
        cwds: List[Tuple[str, str]] = [
            (known.get(p, os.path.basename(p.rstrip("/")) or p), p)
            for p in map(str, args.cwd)
        ]
    else:
        cwds = list(DEFAULT_CWDS)
    if args.profiles:
        return run_profiles(args.profiles_dir, cwds, args.canon)
    return run_check(args.maxbytes, cwds, args.canon)


if __name__ == "__main__":
    sys.exit(main())
