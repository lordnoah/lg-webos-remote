import pytest
from unittest.mock import AsyncMock, MagicMock

@pytest.fixture(autouse=True)
def mock_webos_wrapper(monkeypatch):
    """Mocks the WebOSWrapper and network methods so tests don't touch a real TV."""
    monkeypatch.setattr("server.wrapper.pair", AsyncMock(return_value="mock-key"))
    monkeypatch.setattr("server.wrapper.send_key", AsyncMock())
    monkeypatch.setattr("server.wrapper.get_current_app", AsyncMock(return_value="youtube.leanback.ytv.v1"))
    monkeypatch.setattr("server.wrapper._ensure_client", AsyncMock())

    # Mock the internal client for launch app
    class MockClient:
        async def launch_app(self, app_id):
            pass

    monkeypatch.setattr("server.wrapper._client", MockClient())

    # Mock network probes & WOL so no real TCP/UDP packets are sent
    monkeypatch.setattr("server.is_tv_reachable", AsyncMock(return_value=True))
    monkeypatch.setattr("server._get_wol_interface", MagicMock(return_value="192.168.1.10"))
    monkeypatch.setattr("server._schedule_reconnect_after_wol", MagicMock())
    monkeypatch.setattr("server.WOL_BURST_DELAY", 0.0)
    monkeypatch.setattr("server.wakeonlan.wake", MagicMock())
    monkeypatch.setattr("server.wakeonlan.send_magic_packet", MagicMock())

