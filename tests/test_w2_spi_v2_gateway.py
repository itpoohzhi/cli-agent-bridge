from __future__ import annotations

import contextlib
import io
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.backend_adapter import (
    SESSIONS_NONE,
    STREAMING_EMULATED,
    AdapterRegistry,
    Capabilities,
    Qualification,
    TurnContext,
    TurnResult,
)
from core.spi_v2_gateway import SpiV2Breaker, dispatch
from core.spi_v2_models import SpiV2ContractViolation, TurnResultV1Ext
from core.spi_v2_views import backend_selected, validate_backends
from core.wave2_flags import FLAG_SPI_V2_MODE, resolved_mode


def result(state: object = "done", rc: object = 0, text: object = "ok") -> SimpleNamespace:
    return SimpleNamespace(state=state, rc=rc, text=text)


class FakeAdapter:
    def __init__(self, backend_id: str, value: object, *, kind: str = "cli") -> None:
        self.id = backend_id
        self.kind = kind
        self.adapter_api = 2
        self.value = value
        self.calls = 0

    def execute_turn(self, turn: object, sse_writer: object) -> object:
        self.calls += 1
        return self.value


class GatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.breaker = SpiV2Breaker()
        self.registry = SimpleNamespace(spi_v2_breaker=self.breaker)
        self.turn = SimpleNamespace(model="m", rid="r")

    def call(self, adapter: object, mode: str) -> object:
        return dispatch(adapter, self.turn, None, registry=self.registry, mode=mode)

    def test_shadow_and_canary_mapping_defect_never_retries(self) -> None:
        for mode in ("shadow", "canary"):
            with self.subTest(mode=mode), patch.dict(
                os.environ, {"BRIDGE_SPI_V2_CANARY_PCT": "100"}
            ):
                self.setUp()
                raw = result(state=None)
                adapter = FakeAdapter("bad", raw)
                self.assertIs(self.call(adapter, mode), raw)
                self.assertEqual(adapter.calls, 1)
                metrics = self.breaker.metrics_snapshot()
                self.assertEqual(metrics["spi_v2_mapping_failure_total"], 1)
                self.assertEqual(metrics["spi_v2_contract_failure_total"], 0)

    def test_enforce_opens_only_failed_backend_and_uses_legacy_after_open(self) -> None:
        raw = result(rc="bad")
        bad = FakeAdapter("bad", raw)
        healthy = FakeAdapter("healthy", result())
        for _ in range(5):
            with self.assertRaises(SpiV2ContractViolation):
                self.call(bad, "enforce")
        self.assertEqual(bad.calls, 5)
        self.assertTrue(self.breaker.is_open("bad"))
        self.assertFalse(self.breaker.is_open("healthy"))
        mapped = self.call(healthy, "enforce")
        self.assertIsInstance(mapped, TurnResultV1Ext)
        self.assertEqual(healthy.calls, 1)
        self.assertIs(self.call(bad, "enforce"), raw)
        self.assertEqual(bad.calls, 6)
        metrics = self.breaker.metrics_snapshot()
        self.assertEqual(metrics["spi_v2_contract_failure_total"], 5)
        self.assertEqual(metrics["spi_v2_mapping_failure_total"], 0)
        self.assertEqual(metrics["open_backends"], ["bad"])

    def test_missing_api2_legacy_entrypoint_is_contract_violation(self) -> None:
        adapter = SimpleNamespace(id="bad", kind="cli", adapter_api=2)
        with self.assertRaises(SpiV2ContractViolation):
            self.call(adapter, "off")
        with patch.dict(os.environ, {"BRIDGE_SPI_V2_CANARY_PCT": "0"}):
            with self.assertRaises(SpiV2ContractViolation):
                self.call(adapter, "canary")
        for _ in range(5):
            self.breaker.record_failure("bad", OSError("boom"))
        with self.assertRaises(SpiV2ContractViolation):
            self.call(adapter, "shadow")

    def test_passthrough_validation_uses_resolved_mode(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as caught:
            validate_backends("passthrough", "enforce")
        self.assertEqual(caught.exception.code, 78)
        self.assertIn("passthrough backend forbidden", stderr.getvalue())
        with self.assertLogs("core.spi_v2_views", level="WARNING"):
            self.assertEqual(validate_backends("passthrough,api", "shadow"), ("api",))
        env = {"BRIDGE_SPI_V2_MODE": "enforce", "BRIDGE_ERROR_CODE_V2": "off"}
        with patch.dict(os.environ, env):
            effective = resolved_mode(FLAG_SPI_V2_MODE)
            self.assertEqual(effective, "shadow")
            with self.assertLogs("core.spi_v2_views", level="WARNING"):
                self.assertEqual(validate_backends("passthrough", effective), ())
        self.assertIs(backend_selected("api", "passthrough", ("*",)), False)
        self.assertIs(backend_selected("api", "cli", ("*",)), True)

    def test_canary_forwards_turn_rid_seed(self) -> None:
        adapter = FakeAdapter("api", result())
        with patch.dict(os.environ, {"BRIDGE_SPI_V2_CANARY_PCT": "50"}):
            with patch("core.spi_v2_gateway.in_canary", return_value=True) as spy:
                self.call(adapter, "canary")
        spy.assert_called_once_with("api", "m", "r", 50)

    def test_breaker_edge_cases_and_passthrough_and_views(self) -> None:
        err400 = RuntimeError("bad req")
        err400.status_code = 400  # type: ignore[attr-defined]
        self.assertIs(self.breaker.record_failure("b", err400), False)
        for _ in range(4):
            self.assertIs(self.breaker.record_failure("b", OSError("io")), False)
        self.assertIs(self.breaker.record_failure("b", OSError("io")), True)
        self.assertIs(self.breaker.record_failure("b", OSError("io")), True)
        self.assertEqual(validate_backends("api,cli", "enforce"), ("api", "cli"))
        raw = result()
        pt = FakeAdapter("pt", raw, kind="passthrough")
        self.assertIs(self.call(pt, "enforce"), raw)
        with self.assertRaises(AttributeError):
            self.call(SimpleNamespace(id="v1", kind="cli", adapter_api=1), "off")
        no_reg = FakeAdapter("n", result(state=None))
        self.assertIs(dispatch(no_reg, self.turn, None, registry=None, mode="shadow"), no_reg.value)
        class _BoomAdapter(FakeAdapter):
            def execute_turn(self, turn: object, sse_writer: object) -> object:
                raise SpiV2ContractViolation("v2")
        boom = _BoomAdapter("boom", raw)
        with self.assertRaises(SpiV2ContractViolation):
            self.call(boom, "shadow")
        self.assertFalse(self.breaker.is_open("boom"))
        for _ in range(5):
            with self.assertRaises(SpiV2ContractViolation):
                self.call(boom, "enforce")
        self.assertTrue(self.breaker.is_open("boom"))

    def test_backends_allowlist_routes_unlisted_to_legacy(self) -> None:
        bad_unlisted = FakeAdapter("other", result(rc="bad"))
        allowed = FakeAdapter("allowed", result())
        with patch.dict(os.environ, {"BRIDGE_SPI_V2_BACKENDS": "allowed"}):
            self.assertIs(self.call(bad_unlisted, "enforce"), bad_unlisted.value)
            self.assertFalse(self.breaker.is_open("other"))
            self.assertIsInstance(self.call(allowed, "enforce"), TurnResultV1Ext)
        with patch.dict(os.environ, {"BRIDGE_SPI_V2_BACKENDS": "passthrough"}):
            self.assertIs(self.call(bad_unlisted, "shadow"), bad_unlisted.value)
            self.assertEqual(self.breaker.metrics_snapshot()["spi_v2_mapping_failure_total"], 0)

    def test_registry_accepts_api2_and_owns_breaker(self) -> None:
        registry = AdapterRegistry()
        caps = Capabilities(
            sessions=SESSIONS_NONE,
            streaming=STREAMING_EMULATED,
            autonomy=False,
            usage="estimated",
        )
        class _Api2Adapter:
            id = "v2"
            adapter_api = 2
            capabilities = caps
            config = {"models": []}
            models = ()

            def execute_turn(self, ctx: TurnContext, sse_writer: object = None) -> TurnResult:
                raise NotImplementedError

            def qualify(self) -> Qualification:
                raise NotImplementedError

        registry.register(_Api2Adapter())  # type: ignore[arg-type]
        self.assertIsInstance(registry.spi_v2_breaker, SpiV2Breaker)
        self.assertIs(registry.spi_v2_breaker, registry.spi_v2_breaker)


if __name__ == "__main__":
    unittest.main()
