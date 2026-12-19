from fastapi.testclient import TestClient
from server import app

client = TestClient(app)

def test_command_endpoint():
    response = client.post("/api/command", json={"action": "vol_up"})
    assert response.status_code == 200
    assert response.json() == {"status": "success", "key": "VOLUMEUP"}

def test_command_flashback_yttv():
    response = client.post("/api/command", json={"action": "flashback"})
    assert response.status_code == 200
    assert response.json()["status"] == "success"
    assert response.json()["mode"] == "yttv_macro"

def test_command_flashback_native(monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr("server.wrapper.get_current_app", AsyncMock(return_value="com.webos.app.livetv"))
    response = client.post("/api/command", json={"action": "flashback"})
    assert response.status_code == 200
    assert response.json()["status"] == "success"
    assert response.json()["mode"] == "native"

def test_command_unknown_action_rejected():
    response = client.post("/api/command", json={"action": "self_destruct"})
    assert response.status_code == 400
    assert "Unknown action" in response.json()["detail"]

def test_command_empty_action_rejected():
    response = client.post("/api/command", json={"action": ""})
    assert response.status_code == 400

def test_launch_endpoint():
    response = client.post("/api/launch", json={"app_id": "youtube.leanback.v4"})
    assert response.status_code == 200
    assert response.json() == {"status": "success", "app_id": "youtube.leanback.v4"}

def test_launch_allowlisted_app():
    response = client.post("/api/launch", json={"app_id": "netflix"})
    assert response.status_code == 200

def test_launch_valid_format_not_in_allowlist():
    """App IDs with safe format are still accepted even if not in the allowlist."""
    response = client.post("/api/launch", json={"app_id": "com.example.newapp"})
    assert response.status_code == 200

def test_launch_invalid_format_rejected():
    """App IDs with dangerous characters are rejected."""
    response = client.post("/api/launch", json={"app_id": "../../etc/passwd"})
    assert response.status_code == 400
    assert "Invalid app ID" in response.json()["detail"]

def test_launch_empty_app_id_rejected():
    response = client.post("/api/launch", json={"app_id": ""})
    assert response.status_code == 400

def test_launch_special_chars_rejected():
    response = client.post("/api/launch", json={"app_id": "app; rm -rf /"})
    assert response.status_code == 400

def test_command_error_does_not_leak_details(monkeypatch):
    """Ensure internal exception messages are not returned to the client."""
    from unittest.mock import AsyncMock
    monkeypatch.setattr(
        "server.wrapper.send_key",
        AsyncMock(side_effect=RuntimeError("secret internal error at /opt/lg-remote/webos.py:42"))
    )
    monkeypatch.setattr(
        "server.wrapper.pair",
        AsyncMock(side_effect=RuntimeError("pair also fails"))
    )
    response = client.post("/api/command", json={"action": "up"})
    assert response.status_code == 500
    assert "secret" not in response.json()["detail"]
    assert response.json()["detail"] == "Command failed"


def test_power_command_when_tv_unreachable_sends_wol_burst(monkeypatch):
    """When TV is in deep standby (unreachable), power sends WOL burst without send_key."""
    from unittest.mock import AsyncMock, MagicMock
    mock_send_key = AsyncMock()
    mock_wol = MagicMock()
    mock_reconnect = MagicMock()
    monkeypatch.setattr("server.is_tv_reachable", AsyncMock(return_value=False))
    monkeypatch.setattr("server.wrapper.send_key", mock_send_key)
    monkeypatch.setattr("server.wakeonlan.wake", mock_wol)
    monkeypatch.setattr("server._schedule_reconnect_after_wol", mock_reconnect)

    response = client.post("/api/command", json={"action": "power"})
    assert response.status_code == 200
    assert response.json() == {"status": "success", "key": "POWER", "note": "WOL sent"}
    # 3 bursts * 5 targets (subnet:9, subnet:7, 255.255.255.255:9, :7, unicast:9)
    assert mock_wol.call_count == 15
    assert mock_send_key.call_count == 0
    assert mock_reconnect.call_count == 1


def test_power_command_when_tv_reachable_sends_power_key(monkeypatch):
    """When TV is reachable (on or light standby), power sends POWER key and skips WOL."""
    from unittest.mock import AsyncMock, MagicMock
    mock_send_key = AsyncMock()
    mock_wol = MagicMock()
    monkeypatch.setattr("server.is_tv_reachable", AsyncMock(return_value=True))
    monkeypatch.setattr("server.wrapper.send_key", mock_send_key)
    monkeypatch.setattr("server.wakeonlan.wake", mock_wol)

    response = client.post("/api/command", json={"action": "power"})
    assert response.status_code == 200
    assert response.json() == {"status": "success", "key": "POWER"}
    mock_send_key.assert_awaited_once_with("POWER")
    assert mock_wol.call_count == 0


def test_power_command_falls_back_to_wol_if_send_and_pair_fail(monkeypatch):
    """If TCP probe succeeds but send_key and pair fail, fall back to WOL burst."""
    from unittest.mock import AsyncMock, MagicMock
    monkeypatch.setattr("server.is_tv_reachable", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "server.wrapper.send_key",
        AsyncMock(side_effect=ConnectionError("TV is off"))
    )
    monkeypatch.setattr(
        "server.wrapper.pair",
        AsyncMock(side_effect=ConnectionError("TV is off"))
    )
    mock_wol = MagicMock()
    monkeypatch.setattr("server.wakeonlan.wake", mock_wol)

    response = client.post("/api/command", json={"action": "power"})
    assert response.status_code == 200
    assert response.json()["note"] == "WOL sent"
    assert mock_wol.call_count >= 5


def test_power_command_supports_multiple_macs(monkeypatch):
    """Comma-separated TV_MAC sends WOL bursts to every configured MAC address."""
    from unittest.mock import AsyncMock, MagicMock
    monkeypatch.setattr("server.is_tv_reachable", AsyncMock(return_value=False))
    monkeypatch.setattr("server.TV_MAC", "aa:bb:cc:dd:ee:01, aa:bb:cc:dd:ee:02")
    monkeypatch.setattr("server.WOL_BURST_COUNT", 2)
    mock_wol = MagicMock()
    monkeypatch.setattr("server.wakeonlan.wake", mock_wol)

    response = client.post("/api/command", json={"action": "power"})
    assert response.status_code == 200
    sent_macs = {call.args[0] for call in mock_wol.call_args_list}
    assert sent_macs == {"aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"}
    # 2 bursts * 2 MACs * 5 targets
    assert mock_wol.call_count == 20


def test_non_power_command_does_not_send_wol(monkeypatch):
    """Non-power commands should not send WOL packets."""
    from unittest.mock import MagicMock
    mock_wol = MagicMock()
    monkeypatch.setattr("server.wakeonlan.wake", mock_wol)
    response = client.post("/api/command", json={"action": "vol_up"})
    assert response.status_code == 200
    assert mock_wol.call_count == 0

