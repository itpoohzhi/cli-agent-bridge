import importlib
import inspect
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "bridges" / "agy-bridge"))

catalog = importlib.import_module("core.agy_catalog_probe")
guard = importlib.import_module("agy_runtime.live_catalog_guard")
fallback = importlib.import_module("agy_runtime.effort_reject_fallback")

CatalogScope = catalog.CatalogScope
CatalogProbeConfig = catalog.CatalogProbeConfig
AgyCatalogProbe = catalog.AgyCatalogProbe
MODEL = "gemini-4-hydrogen"
STATIC_POLICY = {
    "efforts": ("low", "medium", "high"),
    "default_effort": "high",
}


@pytest.fixture
def scope():
    return CatalogScope("host", None, "binary-a", "generation-a")


@pytest.fixture
def clock():
    return Mock(return_value=100.0)


@pytest.fixture(autouse=True)
def parse_output(monkeypatch):
    monkeypatch.setattr(catalog, "parse_agy_models_output", str.splitlines)


def test_normalize_live_catalog():
    result = catalog.normalize_live_catalog([
        f"{MODEL}-xhigh",
        f"{MODEL}-high",
        f"{MODEL}-medium",
        f" {MODEL}-low ",
        f"{MODEL}-high",
        "gemini-pro-orchestrator",
        "gemini-pro-orchestrator",
        "",
        "   ",
    ])

    assert result == {
        MODEL: ("low", "medium", "high", "xhigh"),
        "gemini-pro-orchestrator": ("off",),
    }
    assert list(result) == sorted(result)


@pytest.mark.parametrize(
    "other",
    [
        CatalogScope("docker", None, "binary-a", "generation-a"),
        CatalogScope("host", "slot-b", "binary-a", "generation-a"),
        CatalogScope("host", None, "binary-b", "generation-a"),
        CatalogScope("host", None, "binary-a", "generation-b"),
    ],
)
def test_positive_cache_is_scoped_and_expires(scope, other, clock):
    runner = Mock(side_effect=[
        (0, f"{MODEL}-high"),
        (0, "gemini-pro-orchestrator"),
        (0, f"{MODEL}-low"),
    ])
    config = CatalogProbeConfig(positive_ttl_s=10)
    probe = AgyCatalogProbe(runner, clock, config)

    first = probe.get(scope)
    second = probe.get(other)
    assert first.efforts_by_model == {MODEL: ("high",)}
    assert second.efforts_by_model == {"gemini-pro-orchestrator": ("off",)}
    assert probe.get(scope) is first
    assert probe.get(other) is second
    assert runner.call_count == 2

    clock.return_value = 110.0
    assert probe.get(scope).efforts_by_model == {MODEL: ("low",)}
    assert runner.call_count == 3
    assert [call.args[0] for call in runner.call_args_list] == [
        scope, other, scope,
    ]


@pytest.mark.parametrize(
    ("response", "ttl", "reason"),
    [
        ((0, ""), 13, "empty_or_unparseable_catalog"),
        ((1, "failed"), 4, "catalog_runner_failed"),
        (RuntimeError("failed"), 4, "catalog_probe_exception"),
    ],
)
def test_negative_and_error_ttl(scope, clock, response, ttl, reason):
    runner = Mock(side_effect=[response, (0, f"{MODEL}-high")])
    config = CatalogProbeConfig(
        negative_ttl_s=13, error_ttl_s=4, circuit_threshold=10,
    )
    probe = AgyCatalogProbe(runner, clock, config)

    first = probe.get(scope)
    assert first.status == "error"
    assert first.reason_code == reason
    assert first.expires_at == 100 + ttl

    clock.return_value = 100 + ttl - 0.01
    assert probe.get(scope) is first
    assert runner.call_count == 1

    clock.return_value = 100 + ttl
    assert probe.get(scope).status == "ok"
    assert runner.call_count == 2


def test_concurrent_get_singleflight(scope):
    count = 8
    barrier = threading.Barrier(count + 1)
    entered = threading.Event()
    release = threading.Event()

    def run(*_args):
        entered.set()
        if not release.wait(5):
            raise TimeoutError("runner was not released")
        return 0, f"{MODEL}-high"

    runner = Mock(side_effect=run)
    probe = AgyCatalogProbe(runner=runner)

    def get():
        barrier.wait(timeout=5)
        return probe.get(scope)

    with ThreadPoolExecutor(max_workers=count) as executor:
        futures = [executor.submit(get) for _ in range(count)]
        try:
            barrier.wait(timeout=5)
            assert entered.wait(5)
        finally:
            release.set()
        observations = [future.result(timeout=5) for future in futures]

    assert runner.call_count == 1
    assert observations[0].status == "ok"
    assert all(item is observations[0] for item in observations)


def test_circuit_opens_at_threshold_and_recovers(scope, clock):
    runner = Mock(side_effect=[
        (1, "failed"), (1, "failed"), (0, f"{MODEL}-high"),
    ])
    config = CatalogProbeConfig(
        error_ttl_s=1, circuit_threshold=2, circuit_cooldown_s=10,
    )
    probe = AgyCatalogProbe(runner, clock, config)

    assert probe.get(scope).reason_code == "catalog_runner_failed"
    clock.return_value = 101.0
    assert probe.get(scope).reason_code == "catalog_runner_failed"
    clock.return_value = 102.0
    opened = probe.get(scope)
    assert opened.status == "error"
    assert opened.reason_code == "circuit_open"
    assert probe.get(scope, force=True).reason_code == "circuit_open"
    assert runner.call_count == 2

    clock.return_value = 111.0
    assert probe.get(scope).status == "ok"
    assert runner.call_count == 3


@pytest.mark.parametrize(
    ("models", "model", "effort", "allowed", "status", "error", "effective"),
    [
        ({MODEL: ("high",)}, "missing", "high",
         False, 503, "model_unavailable", None),
        ({"gemini-pro-orchestrator": ("off",)}, "gemini-pro-orchestrator",
         "high", True, None, None, "off"),
        ({MODEL: ("low", "high")}, MODEL, "xhigh",
         False, 400, "unsupported_reasoning_effort", None),
    ],
)
def test_live_admission(
    scope, models, model, effort, allowed, status, error, effective,
):
    observation = catalog.CatalogObservation("ok", models, 100, 160)
    probe = Mock()
    probe.get.return_value = observation

    result = guard.admit_agy_request(
        model_id=model, requested_effort=effort, scope=scope,
        probe=probe, static_policy=STATIC_POLICY,
    )

    probe.get.assert_called_once_with(scope)
    assert result.allowed is allowed
    assert result.http_status == status
    assert result.error_type == error
    assert result.effective_effort == effective
    assert result.cli_effort_args == ()
    assert result.catalog_status == "ok"


@pytest.mark.parametrize("status", ["error", "stale"])
@pytest.mark.parametrize("effort", ["high", "xhigh"])
def test_probe_failure_uses_static_policy(scope, status, effort):
    probe = Mock()
    probe.get.return_value = catalog.CatalogObservation(
        status, {MODEL: ("off",)}, 100, 100, "probe_failed",
    )
    result = guard.admit_agy_request(
        model_id=MODEL, requested_effort=effort, scope=scope,
        probe=probe, static_policy=STATIC_POLICY,
    )
    assert result.catalog_status == status
    assert result.allowed is (effort == "high")
    if effort == "high":
        assert result.effective_effort == "high"
        assert result.cli_effort_args
    else:
        assert result.http_status == 400
        assert result.error_type == "unsupported_reasoning_effort"
        assert result.effort_source == "static_policy"


def test_preflight_requires_scope_and_matches_admission(scope):
    preflight = fallback.preflight_agy_request
    parameter = inspect.signature(preflight).parameters["scope"]
    assert parameter.default is inspect.Parameter.empty
    probe = Mock()
    probe.get.return_value = catalog.CatalogObservation("ok", {}, 100, 160)
    kwargs = {
        "model_id": MODEL,
        "requested_effort": "high",
        "probe": probe,
        "static_policy": STATIC_POLICY,
    }

    with pytest.raises(TypeError):
        preflight(**kwargs)

    expected = guard.admit_agy_request(scope=scope, **kwargs)
    assert preflight(scope=scope, **kwargs) == expected


def _gated(entered, release, skip=0):
    outputs, left = iter([f"{MODEL}-high", f"{MODEL}-low"]), [skip]

    def run(*_args):
        output = next(outputs)
        if left[0] > 0:
            left[0] -= 1
        else:
            entered.set()
            if not release.wait(5):
                raise TimeoutError("runner was not released")
        return 0, output

    return Mock(side_effect=run)


def _bg(**kwargs):
    return CatalogProbeConfig(background_refresh=True, **kwargs)


def test_background_stale_while_revalidate_singleflight(scope, clock):
    entered, release = threading.Event(), threading.Event()
    runner = _gated(entered, release, skip=1)
    probe = AgyCatalogProbe(runner, clock, _bg(positive_ttl_s=10))
    first = probe.get(scope, force=True)
    clock.return_value = 111.0
    try:
        with ThreadPoolExecutor(max_workers=4) as executor:
            started = time.perf_counter()
            seen = list(executor.map(lambda _: probe.get(scope), range(8)))
            assert time.perf_counter() - started < 0.1
        assert entered.wait(5)
        assert all(item is first for item in seen)
    finally:
        release.set()
        probe.close(5)
    assert runner.call_count == 2
    assert probe.get(scope).efforts_by_model == {MODEL: ("low",)}


def test_background_cold_miss_returns_warming_up(scope, clock):
    entered, release = threading.Event(), threading.Event()
    runner = _gated(entered, release)
    probe = AgyCatalogProbe(runner, clock, _bg())
    try:
        started = time.perf_counter()
        cold = probe.get(scope)
        assert time.perf_counter() - started < 0.1
        assert (cold.status, cold.reason_code) == ("error", "warming_up")
        assert entered.wait(5)
        assert probe.get(scope).reason_code == "warming_up"
        assert probe.warm_up(scope) is False
        assert runner.call_count == 1
    finally:
        release.set()
        probe.close(5)
    assert probe.get(scope).status == "ok"


def test_warm_up_and_close_stop_new_refreshes(scope, clock):
    runner = Mock(return_value=(0, f"{MODEL}-high"))
    probe = AgyCatalogProbe(runner, clock, _bg())
    assert probe.warm_up(scope) is True
    probe.close(5)
    assert probe.get(scope).status == "ok"
    assert probe.warm_up(scope) is False
    other = CatalogScope("host", "slot-b", "binary-a", "generation-a")
    assert probe.warm_up(other) is False
    assert probe.get(other).reason_code == "warming_up"
    assert runner.call_count == 1


def test_close_waits_for_active_refresh_using_config_timeout(scope: CatalogScope) -> None:
    import threading
    import time
    from unittest.mock import patch

    entered = threading.Event()
    release = threading.Event()
    joined: list[threading.Thread] = []
    config = CatalogProbeConfig(background_refresh=True, wait_timeout_s=6.0)

    def run(*_args: object, **_kwargs: object) -> tuple[int, str]:
        entered.set()
        release.wait()
        return 0, f"{MODEL}-high"

    runner = Mock(side_effect=run)
    probe = AgyCatalogProbe(runner, time.monotonic, config)
    original_join = threading.Thread.join

    def join(thread: threading.Thread, timeout: float | None = None) -> None:
        joined.append(thread)
        assert entered.is_set()
        assert thread.is_alive()
        assert not release.is_set()
        assert timeout == config.wait_timeout_s
        release.set()
        original_join(thread, timeout)
        assert not thread.is_alive()

    try:
        assert probe.warm_up(scope) is True
        assert entered.wait(config.wait_timeout_s)
        with (
            patch("core.agy_catalog_probe.time.monotonic", return_value=100.0),
            patch.object(threading.Thread, "join", new=join),
        ):
            probe.close()
        assert len(joined) == 1
        assert not joined[0].is_alive()
        assert release.is_set()
        assert probe.get(scope).status == "ok"
        assert runner.call_count == 1
    finally:
        release.set()
        probe.close(config.wait_timeout_s)


def test_config_from_env_reads_overrides(monkeypatch):
    assert CatalogProbeConfig.from_env({}) == CatalogProbeConfig()
    assert CatalogProbeConfig.from_env({}, default_bg=True).background_refresh
    config = CatalogProbeConfig.from_env({
        "AGY_LIVE_CATALOG_BG_REFRESH_ENABLED": "1",
        "AGY_LIVE_CATALOG_TTL_S": "30",
        "AGY_LIVE_CATALOG_NEGATIVE_TTL_S": "0",
        "AGY_LIVE_CATALOG_ERROR_TTL_S": "2.5",
        "AGY_LIVE_CATALOG_RUNNER_TIMEOUT_S": "7",
    })
    assert config == CatalogProbeConfig(
        30.0, 0.0, 2.5, runner_timeout_s=7.0, background_refresh=True,
    )
    monkeypatch.setenv("AGY_LIVE_CATALOG_TTL_S", "42")
    assert CatalogProbeConfig.from_env().positive_ttl_s == 42.0


def test_config_from_env_kill_switch_and_invalid_values():
    off = {"AGY_LIVE_CATALOG_BG_REFRESH_ENABLED": "0"}
    assert not CatalogProbeConfig.from_env(off, default_bg=True).background_refresh
    bad = {
        "AGY_LIVE_CATALOG_BG_REFRESH_ENABLED": "maybe",
        "AGY_LIVE_CATALOG_TTL_S": "0",
        "AGY_LIVE_CATALOG_NEGATIVE_TTL_S": "-1",
        "AGY_LIVE_CATALOG_ERROR_TTL_S": "nan",
        "AGY_LIVE_CATALOG_RUNNER_TIMEOUT_S": "abc",
    }
    assert CatalogProbeConfig.from_env(bad) == CatalogProbeConfig()
    assert CatalogProbeConfig.from_env(bad, default_bg=True) == CatalogProbeConfig(
        background_refresh=True,
    )
