"""CLI пробы кэша: дефолты и env-переопределения по AD-003 / IF-06."""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import NoReturn, cast
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

_root = str(Path(__file__).resolve().parents[1])
if _root not in sys.path:
    sys.path.insert(0, _root)

from core.cache_probe_eval import (  # noqa: E402
    classify_client_cancelled, evaluate_hub_turns, extract_usage_cache_stats,
    mask_secret_headers, parse_opencode_events, required_probe_repeats,
)


@dataclass
class Options(argparse.Namespace):
    """Типизированный набор параметров обоих режимов CLI."""

    command: str = ""
    model: str = ""
    hub_url: str = ""
    subagent_id: str = ""
    turns: int = 0
    delays: str = ""
    prefix_tokens: int = 0
    prefix_bytes: int = 0
    timeout_s: float = 0.0
    repeats: str = "auto"
    confidence: float = 0.95
    max_miss_rate: float = 0.10
    georouter_log: str | None = None
    config_dir: str | None = None
    xdg_data_home: str | None = None
    workdir: str | None = None
    path_filter: str | None = None
    json: bool = False


def _env(name: str, default: str | None = None) -> str | None:
    """Читает параметры IF-06 из единого пространства имён."""
    return os.environ.get("BRIDGE_CACHE_PROBE_" + name, default)


class _Parser(argparse.ArgumentParser):
    """Не печатает пользовательский ввод при ошибке аргументов (AST-01)."""

    def error(self, message: str) -> NoReturn:
        """Скрывает исходное сообщение, которое может содержать секрет."""
        raise ValueError("Некорректные параметры")


def _parser() -> argparse.ArgumentParser:
    """Создаёт интерфейс; эксплуатационные значения имеют env-fallback."""
    parser = _Parser(description=__doc__, exit_on_error=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for mode in ("hub", "opencode"):
        p = commands.add_parser(mode, exit_on_error=False)
        model = "kimi-k3.1-pro" if mode == "hub" else "neuralwatt-bridge/kimi-k3.1-pro"
        _ = p.add_argument("--model", default=_env("MODEL", model))
        _ = p.add_argument("--turns", type=int, default=_env("TURNS", "4" if mode == "hub" else "3"))
        _ = p.add_argument("--timeout-s", type=float, default=_env("TIMEOUT_S", "60.0" if mode == "hub" else "120.0"))
        _ = p.add_argument("--json", action="store_true", default=_env("JSON", "0") == "1")
        if mode == "hub":
            for name, default in (("hub-url", "http://127.0.0.1:9882/v1"),
                                  ("subagent-id", "probe-hub"), ("delays", "0,2,2,12")):
                _ = p.add_argument("--" + name, default=_env(name.upper().replace("-", "_"), default))
            for name in ("prefix-tokens", "prefix-bytes"):
                _ = p.add_argument("--" + name, type=int, default=_env(name.upper().replace("-", "_"), "0"))
        else:
            _ = p.add_argument("--repeats", default=_env("REPEATS", "auto"))
            _ = p.add_argument("--confidence", type=float, default=_env("CONFIDENCE", "0.95"))
            _ = p.add_argument("--max-miss-rate", type=float, default=_env("MAX_MISS_RATE", "0.10"))
            for name in ("georouter-log", "config-dir", "xdg-data-home", "workdir"):
                _ = p.add_argument("--" + name, default=_env(name.upper().replace("-", "_")))
            _ = p.add_argument("--path-filter", default=_env("PATH_FILTER", "/neuralwatt"))
    return parser


def _object(value: object) -> Mapping[str, object]:
    """Проверяет форму JSON перед доступом к полям."""
    if not isinstance(value, Mapping):
        raise ValueError("Ожидался объект JSON")
    return cast(Mapping[str, object], value)


def _prefix(args: Options) -> str:
    """Строит стабильный префикс; prefix-tokens задаёт оценку, не токенизатор."""
    if args.prefix_bytes < 0 or args.prefix_tokens < 0:
        raise ValueError("Размер префикса должен быть неотрицательным")
    parts: list[str] = [" ".join(f"cache{i}" for i in range(args.prefix_tokens))] if args.prefix_tokens else []
    cur_len = sum(len(p) for p in parts)
    idx = 0
    while cur_len < args.prefix_bytes:
        chunk = f"prefix{idx}" if idx == 0 else f" prefix{idx}"
        take = args.prefix_bytes - cur_len
        parts.append(chunk[:take])
        cur_len += min(len(chunk), take)
        idx += 1
    return "".join(parts)


def _hub_request(args: Options, messages: list[dict[str, str]]) -> tuple[dict[str, object], str]:
    """Выполняет один HTTP-ход, не возвращая сырое тело в отчёт."""
    headers = {"Content-Type": "application/json", "X-Subagent-Id": args.subagent_id}
    key = _env("API_KEY")
    if key:
        headers["Authorization"] = "Bearer " + key
    payload = json.dumps({"model": args.model, "stream": False, "messages": messages}).encode()
    request = Request(args.hub_url.rstrip("/") + "/chat/completions", payload, headers)
    try:
        with urlopen(request, timeout=args.timeout_s) as response:
            body = _object(cast(object, json.loads(response.read())))
            usage = body.get("usage")
            row: dict[str, object] = {"status": response.status,
                "usage": extract_usage_cache_stats(_object(usage) if usage is not None else None),
                "request_headers": mask_secret_headers(headers),
                "response_headers": mask_secret_headers(dict(response.headers.items()))}
    except HTTPError as error:
        with error:
            return {"status": error.code, "request_headers": mask_secret_headers(headers),
                    "response_headers": mask_secret_headers(dict(error.headers.items()))}, ""
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("Отсутствует ответ модели")
    message = _object(_object(cast(list[object], choices)[0]).get("message"))
    content = message.get("content")
    if not isinstance(content, str):
        raise ValueError("Отсутствует текст ответа")
    return row, content


def _hub(args: Options) -> dict[str, object]:
    """Ведёт историю диалога и передаёт оценку чистому модулю."""
    delays = [float(value) for value in args.delays.split(",")]
    if any(not math.isfinite(d) or d < 0 for d in delays):
        raise ValueError("Некорректные паузы")
    messages = [{"role": "system", "content": "Отвечай кратко. " + _prefix(args)}]
    rows: list[dict[str, object]] = []
    for index in range(args.turns):
        time.sleep(delays[min(index, len(delays) - 1)])
        messages.append({"role": "user", "content": "Ответь OK. Маркер: " + uuid4().hex})
        row, answer = _hub_request(args, messages)
        rows.append(row)
        if row.get("status") != 200:
            break
        messages.append({"role": "assistant", "content": answer})
    report = evaluate_hub_turns(rows)
    report["requests"] = [{k: row[k] for k in ("status", "request_headers", "response_headers")}
                          for row in rows]
    return report


def _opencode_turn(args: Options, session: str | None) -> dict[str, object]:
    """Запускает один ход CLI без shell и без вывода stdout/stderr процесса."""
    env = os.environ.copy()
    for key, value in (("OPENCODE_CONFIG_DIR", args.config_dir), ("XDG_DATA_HOME", args.xdg_data_home)):
        if value is not None:
            env[key] = str(Path(value).resolve())
    command = ["opencode", "run", "-m", args.model, "--format", "json"]
    if session is not None:
        command.extend(["--session", session])
    command.append("Ответь OK. Маркер: " + uuid4().hex)
    result = subprocess.run(command, env=env, cwd=args.workdir, capture_output=True,
                            text=True, timeout=args.timeout_s, check=False)
    report = parse_opencode_events(result.stdout.splitlines())
    report["returncode"] = result.returncode
    return report


def _valid_turn_session(turn: Mapping[str, object], session: str | None) -> bool:
    """Проверяет код возврата, отсутствие ошибок и совпадение session_id."""
    sid = turn.get("session_id")
    return (turn.get("returncode") == 0 and turn.get("errors_count") == 0
            and isinstance(sid, str) and bool(sid)
            and (session is None or sid == session))


def _valid_turn_cache(turn: Mapping[str, object], warm: bool) -> bool:
    """Проверяет завершённость временного окна и чтение из кэша на повторном ходе."""
    start, end = turn.get("start_ms"), turn.get("end_ms")
    read = turn.get("tokens_cache_read")
    valid_window = isinstance(start, int) and isinstance(end, int) and start <= end
    if not warm:
        return valid_window
    return valid_window and isinstance(read, int) and read > 0


def _valid_turn(turn: Mapping[str, object], session: str | None, warm: bool) -> bool:
    """Проверяет завершённость окна, сессию и кэш повторного хода."""
    return _valid_turn_session(turn, session) and _valid_turn_cache(turn, warm)


def _opencode_run(args: Options) -> tuple[dict[str, object], list[tuple[int, int]]]:
    """Выполняет независимую серию с одной сессией, останавливаясь при отказе."""
    session: str | None = None
    rows: list[dict[str, object]] = []
    windows: list[tuple[int, int]] = []
    passed = True
    for index in range(args.turns):
        turn = _opencode_turn(args, session)
        rows.append(turn)
        start, end = turn.get("start_ms"), turn.get("end_ms")
        if isinstance(start, int) and isinstance(end, int) and start <= end:
            windows.append((start, end))
        if not _valid_turn(turn, session, index > 0):
            passed = False
            break
        session = cast(str, turn["session_id"])
    return {"verdict": "PASS" if passed else "FAIL", "turns": rows}, windows


def _opencode(args: Options) -> dict[str, object]:
    """Повторяет статистическую пробу и классифицирует отмены по всем окнам."""
    required = required_probe_repeats(args.confidence, args.max_miss_rate)
    repeats = required if args.repeats == "auto" else int(args.repeats)
    if repeats < 1:
        raise ValueError("Нужно положительное число повторов")
    runs: list[dict[str, object]] = []
    windows: list[tuple[int, int]] = []
    for _ in range(repeats):
        run, run_windows = _opencode_run(args)
        runs.append(run)
        windows.extend(run_windows)
    passed = all(run["verdict"] == "PASS" for run in runs)
    report: dict[str, object] = {"verdict": "PASS" if passed else "FAIL", "runs": runs,
                               "repeats": repeats, "required_repeats": required}
    if args.georouter_log:
        with Path(args.georouter_log).open(encoding="utf-8") as source:
            cancellations = classify_client_cancelled(source, windows, path_filter=args.path_filter)
        report["client_cancelled"] = cancellations
        if cancellations["suspect_in_window"] or cancellations["unparsed_count"]:
            report["verdict"] = "FAIL"
    return report


def main(argv: list[str] | None = None) -> int:
    """Выдаёт безопасный JSON и код результата; подробности ошибок скрыты."""
    try:
        args = _parser().parse_args(argv, namespace=Options())
        if args.turns < 2 or not math.isfinite(args.timeout_s) or args.timeout_s <= 0:
            raise ValueError("Нужны два хода и положительный таймаут")
        report = _hub(args) if args.command == "hub" else _opencode(args)
    except Exception:
        report = {"verdict": "FAIL", "reason": "Ошибка параметров, транспорта или формата", "error": "***"}
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
