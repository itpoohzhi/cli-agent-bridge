"""Live-Isolated E2E: положительное pre-turn доказательство для стартового `EOF`/`403`.

Реальный процесс `server.py` (копия кода во временном каталоге) + стаб `agy`: спавн 0
падает с `rc=1` ДО `precommit_flush_s` (никакого keepalive на проводе), спавн 1 — успех.
`BRIDGE_STREAM_PRECOMMIT_FLUSH_S=5.0` гарантирует этот порядок детерминированно на любой ОС
(без гонки со спавном стаба на границе `0.2s`): падение стаба всегда раньше `precommit_flush_s`,
поэтому `:9882` получает честный pre-send HTTP `502` с JSON-телом `{"error": {...}}`, а не
SSE-коммит `200` с keepalive.
Дополняет (не трогает) `tests/test_agy_bridge_live_isolated_eof_retry.py`: там стаб стоит
дольше `precommit_flush_s`, здесь — положительное доказательство `pre_turn_startup_failed`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

from live_isolated_harness import ALL_ON, API_KEY, ChatResult, running

_NO_RETRY = {"X-Bridge-No-Retry": "1", "X-Bridge-Retry-Budget": "2"}
_PRECOMMIT_FLUSH_ENV = {"BRIDGE_STREAM_PRECOMMIT_FLUSH_S": "5.0"}


def _error_body(result: ChatResult) -> dict[str, object]:
    """Pre-send `502` не проходит через SSE (`result.chunks == []`) -> парсим тело напрямую."""
    error = cast("dict[str, object]", json.loads(result.raw)["error"])
    assert isinstance(error, dict), result.raw
    return error


def _lossless(error: dict[str, object]) -> dict[str, object]:
    failure = error.get("x_lossless_failure")
    assert isinstance(failure, dict), error
    return failure


def test_eligibility_eof_with_client_budget_is_retried_once_and_succeeds(
    tmp_path: Path,
) -> None:
    """Доказанный pre-commit (0 байт на проводе) + явный клиентский бюджет -> локальный повтор."""
    with running(tmp_path, "eligibility_eof_then_ok", ALL_ON, extra_env=_PRECOMMIT_FLUSH_ENV) as bridge:
        result = bridge.chat(extra_headers={"X-Bridge-Retry-Budget": "1"})
        spawns, log = bridge.spawn_count(), bridge.log_text()
    assert result.status == 200 and spawns == 2
    assert "Готово" in result.raw and not result.errors
    assert API_KEY not in result.raw and API_KEY not in log
    assert bridge.is_clean, bridge.leaks


def test_eligibility_eof_without_client_budget_gives_proven_precommit_502(
    tmp_path: Path,
) -> None:
    """Без явного бюджета доказательство есть, но локального повтора всё равно нет (честный `502`)."""
    with running(tmp_path, "eligibility_eof_then_ok", ALL_ON, extra_env=_PRECOMMIT_FLUSH_ENV) as bridge:
        result = bridge.chat()
        spawns = bridge.spawn_count()
    assert result.status == 502 and spawns == 1
    error = _error_body(result)
    assert error["retryable"] is False
    assert _lossless(error)["pre_commit"] is True
    assert _lossless(error)["out_bytes"] == 0
    assert bridge.is_clean, bridge.leaks


def test_eligibility_eof_with_hub_no_retry_header_stays_single_spawn(
    tmp_path: Path,
) -> None:
    """`X-Bridge-No-Retry` (как шлёт `:9882`) запрещает мосту повторить даже с бюджетом."""
    with running(tmp_path, "eligibility_eof_then_ok", ALL_ON, extra_env=_PRECOMMIT_FLUSH_ENV) as bridge:
        result = bridge.chat(extra_headers=_NO_RETRY)
        spawns = bridge.spawn_count()
    assert result.status == 502 and spawns == 1
    error = _error_body(result)
    assert error["retryable"] is False
    assert _lossless(error)["pre_commit"] is True
    assert _lossless(error)["out_bytes"] == 0
    assert bridge.is_clean, bridge.leaks


def test_eligibility_403_is_fatal_and_never_retried_even_with_budget(
    tmp_path: Path,
) -> None:
    """`403 Forbidden` - FATAL veto в классификаторе: ни доказательства, ни повтора."""
    with running(tmp_path, "eligibility_403", ALL_ON, extra_env=_PRECOMMIT_FLUSH_ENV) as bridge:
        result = bridge.chat(extra_headers={"X-Bridge-Retry-Budget": "2"})
        spawns = bridge.spawn_count()
    assert result.status == 502 and spawns == 1
    error = _error_body(result)
    assert error.get("retryable") is not True
    failure = error.get("x_lossless_failure")
    assert not isinstance(failure, dict) or failure.get("pre_commit") is not True
    assert bridge.is_clean, bridge.leaks
