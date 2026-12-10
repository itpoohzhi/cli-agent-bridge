"""Unit tests for core.stdio_resident.provider_capacity."""

from __future__ import annotations

import importlib
import json
import threading
import types
from pathlib import Path

import pytest

from core.stdio_resident import provider_capacity
from core.stdio_resident.provider_capacity import (
    ProviderCapacityPool,
    ProviderCapacitySpec,
    claim_slot,
    open_pool,
    read_provider_capacity,
    read_provider_capacity_specs,
    release_slot,
)


def test_no_custom_yaml_fallback_functions_remain() -> None:
    for removed_name in (
        "_find_yaml_sep",
        "_unquote_token",
        "_parse_yaml_scalar",
        "_parse_yaml_line",
        "_parse_simple_yaml",
    ):
        assert not hasattr(provider_capacity, removed_name)


def test_pool_claim_release_exhaustion_and_snapshot() -> None:
    pool = ProviderCapacityPool({"qoder-acp": 2, "claude-p": 1})

    snap = pool.snapshot_free_slots()
    assert snap == {"qoder-acp": 2, "claude-p": 1}
    snap["qoder-acp"] = 999
    assert pool.snapshot_free_slots() == {"qoder-acp": 2, "claude-p": 1}

    assert claim_slot(pool, "qoder-acp") is True
    assert pool.claim("qoder-acp") is True
    assert pool.claim("qoder-acp") is False
    assert pool.free_slots("qoder-acp") == 0

    release_slot(pool, "qoder-acp")
    assert pool.free_slots("qoder-acp") == 1
    assert pool.claim("qoder-acp") is True

    pool.release("qoder-acp")
    pool.release("qoder-acp")
    with pytest.raises(ValueError, match="already at full capacity"):
        pool.release("qoder-acp")


def test_pool_concurrent_claim_release_and_snapshot() -> None:
    capacity = 5
    pool = ProviderCapacityPool({"qoder-acp": capacity})
    worker_count = 20
    barrier = threading.Barrier(worker_count)
    claims_lock = threading.Lock()
    claimed_count = 0

    def _contend() -> None:
        nonlocal claimed_count
        barrier.wait()
        if pool.claim("qoder-acp"):
            with claims_lock:
                claimed_count += 1
        snap = pool.snapshot_free_slots()
        assert 0 <= snap["qoder-acp"] <= capacity

    threads = [threading.Thread(target=_contend) for _ in range(worker_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert claimed_count == capacity
    assert pool.snapshot_free_slots() == {"qoder-acp": 0}

    for _ in range(capacity):
        pool.release("qoder-acp")
    assert pool.snapshot_free_slots() == {"qoder-acp": capacity}


@pytest.mark.parametrize(
    "bad_provider_id",
    [
        "",
        " ",
        " qoder-acp",
        "qoder-acp ",
        "\tqoder-acp",
        "qoder-acp\n",
    ],
)
def test_pool_and_spec_reject_whitespace_provider_id(bad_provider_id: str) -> None:
    with pytest.raises(ValueError, match="provider_id"):
        ProviderCapacitySpec(provider_id=bad_provider_id, free_slots=1)

    with pytest.raises(ValueError, match="provider_id"):
        ProviderCapacityPool({bad_provider_id: 1})

    pool = ProviderCapacityPool({"qoder-acp": 1})
    with pytest.raises(ValueError, match="provider_id"):
        pool.claim(bad_provider_id)
    with pytest.raises(ValueError, match="provider_id"):
        pool.release(bad_provider_id)


def test_pool_unknown_provider_id_raises_key_error() -> None:
    pool = ProviderCapacityPool({"qoder-acp": 1})

    with pytest.raises(KeyError, match="unknown-provider"):
        pool.claim("unknown-provider")
    with pytest.raises(KeyError, match="unknown-provider"):
        pool.release("unknown-provider")
    with pytest.raises(KeyError, match="unknown-provider"):
        pool.free_slots("unknown-provider")


def test_read_provider_capacity_json_and_open_pool(tmp_path: Path) -> None:
    decl_path = tmp_path / "capacity.json"
    decl_path.write_text(
        json.dumps(
            {
                "providers": {
                    "qoder-acp": {
                        "free_slots": 20,
                        "limits": {"max_concurrent": 20},
                        "max_concurrent": 20,
                    },
                    "claude-p": {
                        "limits": {"max_concurrent": 4},
                    },
                    "muse": {
                        "max_concurrent": 2,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    assert read_provider_capacity(decl_path) == {
        "qoder-acp": 20,
        "claude-p": 4,
        "muse": 2,
    }
    assert read_provider_capacity_specs(decl_path) == {
        "qoder-acp": ProviderCapacitySpec(provider_id="qoder-acp", free_slots=20),
        "claude-p": ProviderCapacitySpec(provider_id="claude-p", free_slots=4),
        "muse": ProviderCapacitySpec(provider_id="muse", free_slots=2),
    }

    pool = open_pool(decl_path)
    assert pool.snapshot_free_slots() == {
        "qoder-acp": 20,
        "claude-p": 4,
        "muse": 2,
    }


@pytest.mark.parametrize(
    "provider_entry",
    [
        {"free_slots": 4, "limits": {"max_concurrent": 6}},
        {"free_slots": 4, "max_concurrent": 6},
        {"limits": {"max_concurrent": 4}, "max_concurrent": 6},
        {"free_slots": 4, "limits": {"max_concurrent": "invalid"}},
        {"free_slots": 4, "limits": {"max_concurrent": True}},
        {"free_slots": -1},
    ],
)
def test_read_provider_capacity_rejects_conflicting_or_invalid_slot_fields(
    tmp_path: Path,
    provider_entry: dict[str, object],
) -> None:
    decl_path = tmp_path / "conflict.json"
    decl_path.write_text(
        json.dumps({"providers": {"qoder-acp": provider_entry}}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError):
        read_provider_capacity(decl_path)


def test_read_provider_capacity_raises_explicit_error_when_pyyaml_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    yaml_path = tmp_path / "capacity.yaml"
    yaml_path.write_text("providers:\n  qoder-acp:\n    free_slots: 10\n", encoding="utf-8")

    real_import = importlib.import_module

    def _missing_yaml(name: str, package: str | None = None) -> object:
        if name == "yaml":
            raise ModuleNotFoundError("No module named 'yaml'", name="yaml")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _missing_yaml)

    with pytest.raises(
        ValueError,
        match="PyYAML is required for non-JSON provider capacity declarations",
    ):
        read_provider_capacity(yaml_path)


def test_read_provider_capacity_raises_when_yaml_module_lacks_safe_load(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    yaml_path = tmp_path / "capacity.yaml"
    yaml_path.write_text("providers:\n  qoder-acp:\n    free_slots: 10\n", encoding="utf-8")

    fake_yaml = types.SimpleNamespace()
    real_import = importlib.import_module

    def _broken_yaml(name: str, package: str | None = None) -> object:
        if name == "yaml":
            return fake_yaml
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _broken_yaml)

    with pytest.raises(
        ValueError,
        match="PyYAML is required for non-JSON provider capacity declarations",
    ):
        read_provider_capacity(yaml_path)


def test_read_provider_capacity_with_mocked_yaml_safe_load(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    yaml_path = tmp_path / "capacity.yaml"
    yaml_text = "providers:\n  qoder-acp:\n    free_slots: 12\n"
    yaml_path.write_text(yaml_text, encoding="utf-8")

    class _FakeYAMLError(Exception):
        pass

    observed_inputs: list[str] = []

    def _fake_safe_load(raw: str) -> dict[str, object]:
        observed_inputs.append(raw)
        return {"providers": {"qoder-acp": {"free_slots": 12}}}

    fake_yaml = types.SimpleNamespace(
        safe_load=_fake_safe_load,
        YAMLError=_FakeYAMLError,
    )
    real_import = importlib.import_module

    def _mock_import(name: str, package: str | None = None) -> object:
        if name == "yaml":
            return fake_yaml
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _mock_import)

    assert read_provider_capacity(yaml_path) == {"qoder-acp": 12}
    assert observed_inputs == [yaml_text]
    assert read_provider_capacity_specs(yaml_path) == {
        "qoder-acp": ProviderCapacitySpec(provider_id="qoder-acp", free_slots=12)
    }

    def _failing_safe_load(_raw: str) -> object:
        raise _FakeYAMLError("bad yaml syntax")

    fake_yaml.safe_load = _failing_safe_load
    with pytest.raises(ValueError, match="Failed to parse YAML"):
        read_provider_capacity(yaml_path)
