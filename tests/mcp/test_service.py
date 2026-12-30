import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

from unittest.mock import patch

import pytest

from mcp import service
from mcp.service import MCPConnectionRequest, MCPSaveError


def test_validation_raises_mcp_save_error_without_calling_manager():
    with patch("mcp.service.add_or_update") as mock_add:
        with pytest.raises(MCPSaveError, match="URL is required"):
            service.save_connection(MCPConnectionRequest(transport="http"))
        with pytest.raises(MCPSaveError, match="command is required"):
            service.save_connection(MCPConnectionRequest(transport="stdio"))
    mock_add.assert_not_called()


def test_failed_connect_raises_with_manager_error():
    with patch("mcp.service.add_or_update", return_value={"ok": False, "error": "boom"}):
        with pytest.raises(MCPSaveError) as exc:
            service.save_connection(MCPConnectionRequest(url="https://mcp.example.com/mcp"))
    assert exc.value.detail == "boom"
    assert exc.value.status_code == 400


def test_oauth_required_is_returned_not_raised():
    payload = {"ok": False, "oauth_required": True}
    with patch("mcp.service.add_or_update", return_value=payload):
        assert service.save_connection(MCPConnectionRequest(url="https://mcp.example.com/mcp")) == payload


def test_deadline_returns_result_when_fast_enough():
    with patch("mcp.service.add_or_update", return_value={"ok": True, "name": "CRM"}):
        out = service.save_connection_within_deadline(MCPConnectionRequest(url="https://mcp.example.com/mcp"), 5)
    assert out["name"] == "CRM"


def test_deadline_propagates_save_errors():
    with pytest.raises(MCPSaveError, match="URL is required"):
        service.save_connection_within_deadline(MCPConnectionRequest(transport="http"), 5)


def test_deadline_expiry_raises_504_while_save_keeps_running():
    release = threading.Event()
    with patch("mcp.service.add_or_update", side_effect=lambda _c: release.wait(10)):
        try:
            with pytest.raises(MCPSaveError) as exc:
                service.save_connection_within_deadline(MCPConnectionRequest(url="https://mcp.example.com/mcp"), 0.2)
        finally:
            release.set()
    assert exc.value.status_code == 504
    assert "timed out" in exc.value.detail
