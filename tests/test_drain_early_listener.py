"""Early listener closure must not interrupt an admitted turn."""
from unittest.mock import Mock

import pytest

from core.lifecycle import HubLifecycleManager
from core.drain_listener import close_listener_early


@pytest.mark.parametrize("enabled", [None, False, True])
def test_listener_order_preserves_active_turn(tmp_path, monkeypatch, enabled):
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    if enabled is None:
        monkeypatch.delenv("BRIDGE_DRAIN_CLOSE_LISTENER_EARLY_ENABLED", raising=False)
    else:
        monkeypatch.setenv("BRIDGE_DRAIN_CLOSE_LISTENER_EARLY_ENABLED", str(int(enabled)))
    events = []
    server = Mock()
    server.graceful_close_listener.side_effect = lambda: events.append("close")
    server.shutdown.side_effect = lambda: events.append("shutdown")
    manager = Mock()
    manager.active_count.return_value = 1
    manager.active_turns.return_value = []

    def finish(*, timeout):
        assert ("close" in events) is (enabled is True)
        events.append("turn_completed")
        return []

    manager.wait_for_active_turns.side_effect = finish
    lifecycle = HubLifecycleManager(workspace=tmp_path, turn_manager=manager, drain_timeout_s=1)
    lifecycle.attach_server(server)
    lifecycle.run_drain_once()
    manager.interrupt_for_drain.assert_not_called()
    assert events.index("turn_completed") < events.index("shutdown")
    assert events[0] == ("close" if enabled else "turn_completed")


def test_dynamic_config_disables_env(tmp_path, monkeypatch):
    config = tmp_path / "dynamic_config.json"
    config.write_text('{"BRIDGE_DRAIN_CLOSE_LISTENER_EARLY_ENABLED":false}')
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(config))
    monkeypatch.setenv("BRIDGE_DRAIN_CLOSE_LISTENER_EARLY_ENABLED", "1")
    server = Mock()
    close_listener_early(server, Mock())
    server.graceful_close_listener.assert_not_called()


def test_failed_early_close_does_not_abandon_drain(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    monkeypatch.setenv("BRIDGE_DRAIN_CLOSE_LISTENER_EARLY_ENABLED", "true")
    server, logger = Mock(), Mock()
    server.graceful_close_listener.side_effect = OSError("already closed")
    close_listener_early(server, logger)
    logger.assert_called_once()
