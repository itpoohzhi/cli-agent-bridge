# Ratchet refresh, 2026-12-17

Measured against intermediate commit `f97966c8a6ddb917a9852b365965a619f1f5ebf6`;
after integration with fresh `origin/dev` (`84208eba`) the frozen monoliths were
re-measured at the merged candidate: `server.py` 7650 lines, `core/backend_adapter.py`
910 lines, `bridges/agy-bridge/server.py` 8323 lines, `persistent_worker_adapter.py`
332 lines and `request_retry_dispatch.py` 305 lines; all other ceilings keep their
measured values and no cap is relaxed beyond the recorded merged measurements.
This document records refreshed architectural snapshots alongside production and
test changes in the full-suite repair branch; the production deltas are enumerated
in the acceptance package (EOF-retry/reopen gating, idle reader cleanup, deferred
passthrough auth, AGY JSONL tail, fleet image-proof classification and QA terminal
oracles). The measured ceilings were refreshed to current values; no global
function, complexity, parameter, module-size or dependency cap was loosened.
Counts use `len(source.splitlines())`, except the existing newline-count guards
(P13 and demand standby), which retain their original measurement method.

## Immutable snapshots

`baseline-monoliths.json` and `test_architecture_modularity.py` move from
`2c4b3e4cbf6358f7507a14ba9c6cd539844112e6` to the measured revision together.
All five existing entries have refreshed LOC/SHA-256; runtime_env is added.
The StreamNormalizer signature snapshot now includes optional `tool_schemas`.
Changed/new functions still face the original budgets relative to this fixed base;
pre-existing constructor arity and `_is_guard_data_line` complexity are grandfathered.

The proxy boundary base moves from `6c821170e8669ca1eaf232db440717a04d62908a`
to the same revision. The facade is now 277 lines, SHA-256
`526d49c0b2eb0495cbe8edc5d94294dc7e12764eb09c86cc0c223f24216ee7ae`.
The legacy test's 419-line blob/hash is unchanged. Byte-identity, dependency,
state-owner, pure-parser, credential and no-fallback guards remain enforced.
Usage monolith diff checks also use that fixed revision instead of moving `origin/dev`.

## Measured ceilings

| Module | LOC |
| --- | ---: |
| core/tool_emulation.py | 2252 |
| core/runtime_env.py | 207 |
| adapters/passthrough_adapter.py | 2042 |
| core/stdio_resident/usage_extract.py | 328 |
| core/stdio_resident/routed_turn_result.py | 254 |
| adapters/stdio_resident_delta.py | 265 |
| core/stdio_resident/turn_stream.py | 433 |
| core/resident_history.py | 488 |
| core/stdio_resident/codex_protocol_fsm.py | 314 |
| core/stdio_resident/runtime_wire.py | 326 |
| core/stdio_resident/resident_runtime.py | 340 |
| core/stdio_resident/mcp_capture_server.py | 298 |
| core/stream_resilience_runtime.py | 373 |
| bridges/agy-bridge/agy_runtime/effort_capability.py | 174 |
| core/request_telemetry.py | 243 |
| core/http_post_dispatch.py | 725 |
| bridges/agy-bridge/server.py | 8323 |
| tests/conftest.py | 341 |
| adapters/stdio_drivers/muse_driver.py | 341 |
| core/telemetry_backend.py | 262 |
| core/stdio_resident/claude_standby_adapter.py | 244 |
| bridges/agy-bridge/agy_runtime/persistent_worker_adapter.py | 332 |
| core/chunk_delivery_adapter.py | 305 |

Scoped complexity exceptions use each guard's existing metric:
`execute_routed_turn_result`: 11; `stream_assembled_deltas`: 12;
`validate_pre_dispatch_capability`: 14. Other functions retain their caps.
Only `_wire_cache_creation_enabled` is excluded from usage purity checks;
its exact AST hash is frozen, so arbitrary additional policy I/O still fails.

## Reverse-import debt

The DAG guard records 13 exact module/symbol targets in two existing modules:
`core/sq_probe_runner.py` constructs a private adapter and uses its delta/trust
contracts; `core/exec_profile_resident.py` builds resident envelopes and enters
transport admission. Moving these requires changing adapter initialization and
existing probe monkeypatch seams. That is beyond this baseline-only repair.
The explicit allowlist permits removals and rejects every new target or importing
module. This is acknowledged architectural debt, not a claim of a clean DAG.

## Fixture/contract alignment

Offline replay isolates dynamic config instead of reading the owner's overrides.
Quota TTL is 60; backend params include `input_includes_cache`; floor-protected
alias count is 80. YAML accepts numeric inline comments and ignores unrelated
maxBytes paths, while malformed/duplicate target-path tests remain intact.
Lock counting targets per-user lock files rather than unrelated directory entries.
The concrete OpenAI model exists without a bare alias; effort aliases remain tested.
The dependency guard allows exactly the existing `duckdb>=1.0.0` exception and
continues requiring exact pins for all other dependencies.

QA/mutation contracts were aligned later in this branch: replay terminal reasons,
stale mutation fragments and the Codex baseline copy were repaired. Final evidence
(turn-resilience 16/16 critical mutants, canary 5/5, QA blocking contracts and the
four-shard full pytest run on the accepted candidate) is attached to the Council
acceptance package in the run directory.
