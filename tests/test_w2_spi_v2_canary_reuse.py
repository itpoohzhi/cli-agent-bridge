from __future__ import annotations

import ast
import unittest
from pathlib import Path

from core.routing_contract import ROUTING_ALGORITHM
from core.spi_v2_canary import canary_pct_from_env, in_canary
from core.transport_routing import _ticket


class CanaryTests(unittest.TestCase):
    def test_determinism_and_shared_ticket_domain(self) -> None:
        args = ("api", "model", "request-seed", 37)
        expected_domain = b"spi_v2|api|model|request-seed"
        expected = _ticket(expected_domain, 0, 100) < 37
        self.assertEqual(in_canary(*args), expected)
        self.assertEqual([in_canary(*args) for _ in range(20)], [expected] * 20)
        self.assertEqual(ROUTING_ALGORITHM, "weighted-sha256-v1")

    def test_percentage_boundaries_and_env_clamp(self) -> None:
        self.assertIs(in_canary("api", "m", "s", 0), False)
        self.assertIs(in_canary("api", "m", "s", -1), False)
        self.assertIs(in_canary("api", "m", "s", 100), True)
        self.assertIs(in_canary("api", "m", "s", 101), True)
        samples = {in_canary("api", "m", f"seed-{i}", 50) for i in range(40)}
        self.assertEqual(samples, {False, True})
        self.assertEqual(canary_pct_from_env({}), 0)
        self.assertEqual(canary_pct_from_env({"BRIDGE_SPI_V2_CANARY_PCT": "-8"}), 0)
        self.assertEqual(canary_pct_from_env({"BRIDGE_SPI_V2_CANARY_PCT": "108"}), 100)
        self.assertEqual(canary_pct_from_env({"BRIDGE_SPI_V2_CANARY_PCT": "bad"}), 0)
        self.assertEqual(canary_pct_from_env({"BRIDGE_SPI_V2_CANARY_PCT": " 42 "}), 42)

    def test_ticket_buckets_are_reasonably_uniform(self) -> None:
        counts = [0] * 10
        for index in range(2000):
            domain = f"spi_v2|api|model|seed-{index}".encode("utf-8")
            ticket = _ticket(domain, 0, 100)
            self.assertGreaterEqual(ticket, 0)
            self.assertLess(ticket, 100)
            counts[ticket // 10] += 1
        self.assertEqual(sum(counts), 2000)
        self.assertGreater(min(counts), 120)
        self.assertLess(max(counts), 280)

    def test_canary_module_has_no_random_dependency(self) -> None:
        path = Path(__file__).resolve().parents[1] / "core" / "spi_v2_canary.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertFalse(any(alias.name.split(".")[0] == "random" for alias in node.names))
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual((node.module or "").split(".")[0], "random")


if __name__ == "__main__":
    unittest.main()
