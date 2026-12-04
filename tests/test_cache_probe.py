"""Детерминированные проверки AD-003, IF-06, AST-01 и THREAT-007."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
import runpy
import subprocess
import sys
from unittest.mock import patch

import pytest

from core.cache_probe_eval import (
    _hub_turn_error, classify_client_cancelled, evaluate_hub_turns, extract_usage_cache_stats,
    mask_secret_headers, parse_opencode_events, required_probe_repeats,
)
from scripts import cache_probe


def _events(session: str = "ses_test", read: int = 20) -> list[str]:
    """Минимальный завершённый ход в формате OpenCode."""
    return [json.dumps({"type": "step_start", "timestamp": 1000, "sessionID": session}),
            json.dumps({"type": "step_finish", "timestamp": 2000, "sessionID": session,
                        "part": {"tokens": {"input": 40, "cache": {"read": read, "write": 0}}}})]


def _turn(cached: int = 30) -> dict[str, object]:
    """HTTP-ответ с каноническими счётчиками."""
    return {"status": 200, "usage": {"prompt_tokens": 40, "completion_tokens": 2,
            "prompt_tokens_details": {"cached_tokens": cached}}}


def test_required_repeats() -> None:
    """Статистический размер серии совпадает с AD-003."""
    assert required_probe_repeats(0.95, 0.10) == 29


@pytest.mark.parametrize("value", [-1.0, 0.0, 1.0, 2.0, float("nan"), float("inf")])
def test_invalid_probabilities(value: float) -> None:
    """Обе вероятности должны принадлежать открытому единичному интервалу."""
    with pytest.raises(ValueError):
        _ = required_probe_repeats(value, 0.1)
    with pytest.raises(ValueError):
        _ = required_probe_repeats(0.95, value)


def test_secret_headers() -> None:
    """Имена заголовков сохраняются, значения секретов маскируются."""
    keys = ["Authorization", "x-api-key", "api-key", "Proxy-Authorization", "Cookie",
            "Set-Cookie", "X-Token", "secret-header", "Custom-Key"]
    headers = dict.fromkeys(keys, "hidden-value") | {"Content-Type": "application/json"}
    masked = mask_secret_headers(headers)
    assert all(masked[key] == "***" for key in keys)
    assert masked["Content-Type"] == "application/json"
    assert headers["Authorization"] == "hidden-value"


def test_usage_stats() -> None:
    """Поддерживаются канонические поля и альтернативные имена."""
    assert extract_usage_cache_stats({"prompt_tokens": 40, "completion_tokens": 2,
        "prompt_tokens_details": {"cached_tokens": 30}, "cached_tokens": 1}) == {
        "prompt_tokens": 40, "completion_tokens": 2, "cached_tokens": 30}
    assert extract_usage_cache_stats({"input_tokens": 8, "output_tokens": 0,
                                      "cache_read_tokens": 4}) == {
        "prompt_tokens": 8, "completion_tokens": 0, "cached_tokens": 4}
    assert extract_usage_cache_stats(None) == {
        "prompt_tokens": None, "completion_tokens": None, "cached_tokens": None}
    assert extract_usage_cache_stats({"prompt_tokens": True})["prompt_tokens"] is None


def test_hub_turns_pass() -> None:
    """Первый ход может быть холодным, следующие обязаны иметь попадание."""
    assert evaluate_hub_turns([_turn(0), _turn(), _turn(), _turn()])["verdict"] == "PASS"


@pytest.mark.parametrize("turns", [[], [_turn()], [_turn(), _turn(0)],
    [_turn(), _turn(41)], [_turn(), {"status": 500}],
    [_turn(), {"status": 200, "usage": {"cached_tokens": 5}}]])
def test_hub_turns_fail(turns: list[dict[str, object]]) -> None:
    """Недостаток ходов, HTTP-ошибки и неверный кэш дают отказ."""
    assert evaluate_hub_turns(turns)["verdict"] == "FAIL"


def test_report_omits_raw_secrets() -> None:
    """Оценщик не копирует в отчёт произвольные поля входа."""
    turn = _turn()
    turn["Authorization"] = "hidden-value"
    turn["error"] = "api-key=hidden-value"
    assert "hidden-value" not in json.dumps(evaluate_hub_turns([turn, turn]))


def test_parse_events() -> None:
    """Окно и счётчики извлекаются из реального формата JSONL."""
    report = parse_opencode_events(["not json", "[]", *_events()])
    assert report["session_id"] == "ses_test"
    assert report["window"] == (1000, 2000)
    assert report["tokens_input"] == 40
    assert report["tokens_cache_read"] == 20
    assert report["tokens_cache_write"] == 0
    assert report["events_count"] == 2
    multiple = parse_opencode_events([*_events(), *_events()])
    assert multiple["tokens_cache_read"] == 40
    assert parse_opencode_events([*_events(), *_events("other")])["session_id"] is None
    assert parse_opencode_events([])["tokens_cache_read"] is None


def test_classify_cancellations() -> None:
    """Границы включаются, более поздняя отмена считается benign."""
    stamp = "2026-12-04 00:06:04,068"
    epoch = int(datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S,%f").timestamp() * 1000)
    line = stamp + " INFO request path=/v1/chat outcome=client_cancelled Authorization=hidden-value"
    for window in ((epoch, epoch), (epoch - 1, epoch + 1)):
        report = classify_client_cancelled([line], [window], path_filter="/v1/chat")
        assert report["suspect_in_window"] == 1
        assert "hidden-value" not in json.dumps(report)
    report = classify_client_cancelled([line], [(epoch - 2, epoch - 1)])
    assert report["benign_post_turn"] == 1
    assert classify_client_cancelled([line], [], path_filter="/other")["records"] == []
    nw_line = stamp + " INFO request path=/neuralwatt/v1/chat/completions outcome=client_cancelled"
    other_line = stamp + " INFO request path=/cloudcode/v1internal:retrieveUserQuotaSummary outcome=client_cancelled"
    nw_report = classify_client_cancelled([nw_line, other_line], [(epoch, epoch)], path_filter="/neuralwatt")
    assert nw_report["suspect_in_window"] == 1
    assert classify_client_cancelled([nw_line], [(epoch, epoch)], path_filter="/neuralwatt-v2")["suspect_in_window"] == 0
    assert classify_client_cancelled(["invalid outcome=client_cancelled"], [])["unparsed_count"] == 1
    assert classify_client_cancelled([line.replace("client_cancelled", "ok")], [])["records"] == []


def test_isolated_help() -> None:
    """Изолированный Python находит пакет core независимо от текущей папки."""
    script = Path(__file__).resolve().parents[1] / "scripts" / "cache_probe.py"
    result = subprocess.run([sys.executable, "-I", str(script), "--help"],
                            capture_output=True, text=True, cwd=script.parent, check=False)
    assert result.returncode == 0, result.stderr
    assert "ImportError" not in result.stderr


def test_hub_cli_history_and_redaction(capsys: pytest.CaptureFixture[str]) -> None:
    """HTTP-транспорт получает историю, а секретные заголовки не печатаются."""
    with patch.object(cache_probe, "urlopen") as transport:
        response = transport.return_value.__enter__.return_value
        response.status = 200
        response.headers.items.return_value = [("x-api-key", "hidden-value")]
        response.read.return_value = json.dumps({"usage": _turn()["usage"],
            "choices": [{"message": {"content": "OK"}}]}).encode()
        assert cache_probe.main(["hub", "--turns", "4", "--delays", "0", "--json"]) == 0
        calls = transport.call_args_list
        payload = json.loads(calls[-1].args[0].data)
        assert len(payload["messages"]) == 8
        markers = [m["content"] for m in payload["messages"] if m["role"] == "user"]
        assert len(set(markers)) == 4
    output = capsys.readouterr().out
    assert "hidden-value" not in output
    assert json.loads(output)["verdict"] == "PASS"


def test_opencode_cli_session(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторные ходы используют сессию первого и изолирующие переменные."""
    monkeypatch.setenv("BRIDGE_CACHE_PROBE_TURNS", "3")
    with patch.object(cache_probe.subprocess, "run") as transport:
        transport.return_value = subprocess.CompletedProcess(
            ["opencode"], 0, "\n".join(_events()), "Authorization=hidden-value")
        assert cache_probe.main(["opencode", "--repeats", "1", "--config-dir", "/tmp/config",
                                  "--xdg-data-home", "/tmp/data", "--json"]) == 0
        calls = transport.call_args_list
        assert "--session" not in calls[0].args[0]
        assert calls[1].args[0][-3:-1] == ["--session", "ses_test"]
        assert calls[2].kwargs["env"]["XDG_DATA_HOME"] == str(Path("/tmp/data").resolve())
        assert calls[2].kwargs["env"]["OPENCODE_CONFIG_DIR"] == str(Path("/tmp/config").resolve())
    output = capsys.readouterr().out
    assert "hidden-value" not in output
    assert json.loads(output)["verdict"] == "PASS"


@pytest.mark.parametrize("read,session,returncode", [(0, "ses_test", 0), (20, "other", 0), (20, "ses_test", 1)])
def test_opencode_cli_fails(read: int, session: str, returncode: int,
                             capsys: pytest.CaptureFixture[str]) -> None:
    """Промах, смена сессии и ошибка процесса не могут дать PASS."""
    with patch.object(cache_probe.subprocess, "run") as transport:
        transport.side_effect = [subprocess.CompletedProcess([], 0, "\n".join(_events()), ""),
            subprocess.CompletedProcess([], returncode, "\n".join(_events(session, read)), "")]
        assert cache_probe.main(["opencode", "--repeats", "1"]) == 1
    assert json.loads(capsys.readouterr().out)["verdict"] == "FAIL"


def test_transport_exception_is_masked(capsys: pytest.CaptureFixture[str]) -> None:
    """Текст исключений и stderr не раскрываются в stdout."""
    with patch.object(cache_probe, "urlopen", side_effect=ValueError("Authorization=hidden-value")):
        assert cache_probe.main(["hub", "--delays", "0"]) == 1
    output = capsys.readouterr().out
    assert "hidden-value" not in output
    assert json.loads(output)["error"] == "***"


def test_invalid_arguments_are_masked(capsys: pytest.CaptureFixture[str]) -> None:
    """Ошибки разбора CLI не печатают значения неизвестных параметров."""
    assert cache_probe.main(["hub", "--Authorization=hidden-value"]) == 1
    output = capsys.readouterr()
    assert "hidden-value" not in output.out + output.err
    assert json.loads(output.out)["verdict"] == "FAIL"


def test_prefix_and_json_env_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверяет env `--json`, дефолтные таймауты и построение/валидацию префикса."""
    parser = cache_probe._parser()
    assert parser.parse_args(["hub"]).json is False
    assert parser.parse_args(["hub"]).timeout_s == 60.0
    assert parser.parse_args(["opencode"]).timeout_s == 120.0
    monkeypatch.setenv("BRIDGE_CACHE_PROBE_JSON", "1")
    assert cache_probe._parser().parse_args(["hub"]).json is True

    with pytest.raises(ValueError, match="Ожидался объект JSON"):
        _ = cache_probe._object([])
    small = cache_probe._prefix(cache_probe.Options(prefix_tokens=2, prefix_bytes=5))
    padded = cache_probe._prefix(cache_probe.Options(prefix_tokens=1, prefix_bytes=40))
    assert small == "cache0 cache1"
    assert len(padded) >= 40
    with pytest.raises(ValueError, match="неотрицательным"):
        _ = cache_probe._prefix(cache_probe.Options(prefix_bytes=-1))


def test_hub_validation_and_turn_window_edges() -> None:
    """Проверяет прямые отказы при пустых choices/content, плохих параметрах и окне."""
    with patch.object(cache_probe, "urlopen") as transport:
        resp = transport.return_value.__enter__.return_value
        resp.status = 200
        resp.headers.items.return_value = []
        resp.read.return_value = json.dumps({"usage": _turn()["usage"], "choices": []}).encode()
        with pytest.raises(ValueError, match="Отсутствует ответ модели"):
            _ = cache_probe._hub_request(cache_probe.Options(hub_url="http://127.0.0.1:9882/v1", timeout_s=1.0), [])
        resp.read.return_value = json.dumps({"usage": _turn()["usage"], "choices": [{"message": {"content": None}}]}).encode()
        with pytest.raises(ValueError, match="Отсутствует текст ответа"):
            _ = cache_probe._hub_request(cache_probe.Options(hub_url="http://127.0.0.1:9882/v1", timeout_s=1.0), [])
    with pytest.raises(ValueError, match="Некорректные паузы"):
        _ = cache_probe._hub(cache_probe.Options(delays="-1", turns=2))
    with pytest.raises(ValueError, match="положительное число"):
        _ = cache_probe._opencode(cache_probe.Options(repeats="0"))
    assert cache_probe._valid_turn_session({"returncode": 1, "errors_count": 0, "session_id": "s1"}, "s1") is False
    assert cache_probe._valid_turn_session({"returncode": 0, "errors_count": 1, "session_id": "s1"}, "s1") is False
    assert cache_probe._valid_turn_cache({"start_ms": 1, "end_ms": None, "tokens_cache_read": 5}, False) is False
    assert cache_probe._valid_turn_cache({"start_ms": 1, "end_ms": None, "tokens_cache_read": 5}, True) is False


def test_opencode_cold_first_turn_and_hub_reason() -> None:
    """Холодный первый ход в серии OpenCode допускается, а PASS в hub даёт точный reason."""
    assert evaluate_hub_turns([_turn(0), _turn(10)])["reason"] == "Кэш подтверждён"
    with patch.object(cache_probe.subprocess, "run") as transport:
        transport.side_effect = [
            subprocess.CompletedProcess([], 0, "\n".join(_events("ses_test", 0)), ""),
            subprocess.CompletedProcess([], 0, "\n".join(_events("ses_test", 20)), ""),
        ]
        run_report, windows = cache_probe._opencode_run(cache_probe.Options(turns=2, timeout_s=10.0))
    assert run_report["verdict"] == "PASS"
    assert len(windows) == 2


def test_opencode_window_and_georouter_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Незавершённый ход и единичные флаги georouter фиксируются как отказ."""
    half = json.dumps({"type": "step_start", "timestamp": 1000, "sessionID": "ses_half"})
    with patch.object(cache_probe.subprocess, "run") as transport:
        transport.side_effect = [
            subprocess.CompletedProcess([], 0, half, ""),
            subprocess.CompletedProcess([], 0, "\n".join(_events("ses_half", 20)), ""),
        ]
        half_report, half_windows = cache_probe._opencode_run(cache_probe.Options(turns=2, timeout_s=10.0))
    assert half_report["verdict"] == "FAIL"
    assert half_windows == []

    geo = tmp_path / "georouter.log"
    geo.write_text("", encoding="utf-8")
    for flags in (
        {"suspect_in_window": 0, "unparsed_count": 1, "benign_outside": 0},
        {"suspect_in_window": 1, "unparsed_count": 0, "benign_outside": 0},
    ):
        with (
            patch.object(cache_probe.subprocess, "run") as transport,
            patch.object(cache_probe, "classify_client_cancelled", return_value=flags),
        ):
            transport.side_effect = [
                subprocess.CompletedProcess([], 0, "\n".join(_events("ses_geo", 0)), ""),
                subprocess.CompletedProcess([], 0, "\n".join(_events("ses_geo", 20)), ""),
            ]
            assert cache_probe.main(["opencode", "--turns", "2", "--repeats", "1", "--georouter-log", str(geo)]) == 1
        assert json.loads(capsys.readouterr().out)["verdict"] == "FAIL"


def test_cache_probe_cli_entry_and_defaults(capsys: pytest.CaptureFixture[str]) -> None:
    """Невалидный --turns, дефолты парсера и точка входа __main__ дают ожидаемый отказ."""
    assert cache_probe.main(["opencode", "--turns", "1", "--repeats", "1"]) == 1
    assert "error" in json.loads(capsys.readouterr().out)
    hub_args, oc_args = cache_probe._parser().parse_args(["hub"]), cache_probe._parser().parse_args(["opencode"])
    assert (hub_args.model, hub_args.turns, hub_args.timeout_s) == ("kimi-k3.1-pro", 4, 60.0)
    assert (oc_args.model, oc_args.turns, oc_args.timeout_s) == ("neuralwatt-bridge/kimi-k3.1-pro", 3, 120.0)
    assert _hub_turn_error(1, 200, {"cached_tokens": 0, "prompt_tokens": 40}) == ""
    with patch.object(sys, "argv", ["cache_probe.py", "opencode", "--turns", "1", "--repeats", "1"]):
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(cache_probe.__file__), run_name="__main__")
    assert exc.value.code == 1
    _ = capsys.readouterr()


