"""Reader-ветка загрузки AGY snapshot и тонкий фасад read_agy_flag_bool."""

from __future__ import annotations

from pathlib import Path

from core.agy_flag_config import load_agy_bool_flag, read_agy_flag_bool

FLAG = "BRIDGE_TOOL_CALL_CAP_CUTOFF_ENABLED"
CONFIG_ENV = "AGY_BRIDGE_DYNAMIC_CONFIG_PATH"


def test_reader_branch_skips_size_cap(tmp_path: Path) -> None:
    """Явный reader загружает snapshot без size-cap-отказа (штатный контракт)."""
    big = tmp_path / "big.json"
    big.write_text("[" + ",".join('""' for _ in range(20000)) + "]", encoding="utf-8")
    env = {CONFIG_ENV: str(big), "AGY_DYNAMIC_CONFIG_MAX_BYTES": "128", FLAG: "1"}

    def reader(_path: Path) -> dict[str, object]:
        return {FLAG: False}

    res = load_agy_bool_flag(FLAG, default=True, env=env, reader=reader)
    assert res.value is False and res.source == "agy_dynamic_config"


def test_reader_branch_returns_snapshot_tuple(tmp_path: Path) -> None:
    """Reader-ветка возвращает (snapshot, origin, error) без подмены."""
    cfg = tmp_path / "cfg.json"
    cfg.write_text("{}", encoding="utf-8")
    env = {CONFIG_ENV: str(cfg)}

    def reader(_path: Path) -> dict[str, object]:
        return {FLAG: True}

    res = load_agy_bool_flag(FLAG, default=False, env=env, reader=reader)
    assert res.value is True and res.source == "agy_dynamic_config"


def test_read_agy_flag_bool_string_key() -> None:
    """Тонкий фасад: ключ строкой, значение из env."""
    assert read_agy_flag_bool(FLAG, default=False, env={FLAG: "1"}) is True
    assert read_agy_flag_bool(FLAG, default=False, env={}) is False


def test_size_cap_non_reader(tmp_path: Path) -> None:
    """Без reader size-cap отказывает fail-closed до чтения."""
    big = tmp_path / "big2.json"
    big.write_text("[" + ",".join('""' for _ in range(20000)) + "]", encoding="utf-8")
    env = {CONFIG_ENV: str(big), "AGY_DYNAMIC_CONFIG_MAX_BYTES": "128", FLAG: "1"}
    res = load_agy_bool_flag(FLAG, default=True, env=env)
    assert res.value is False and res.source == "corrupt_fallback"
    assert res.diagnostic is not None and "SnapshotSizeCap" in res.diagnostic


def test_read_agy_flag_bool_mapping_first() -> None:
    """Тонкий фасад: env-словарь первым аргументом, ключ вторым."""
    assert read_agy_flag_bool({FLAG: "1"}, FLAG, default=False) is True
    assert read_agy_flag_bool({}, FLAG, default=False) is False
