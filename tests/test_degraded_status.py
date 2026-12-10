"""#5848: degraded flag, real status codes, no default env file for the API key."""

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src.core import database
from src.dj import llm_backend


def test_health_reports_degraded_parts(client):
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["degraded"] is True
    assert "broadcaster_unavailable" in data["degraded_reasons"]
    assert client.get("/status").json()["degraded"] is True


def test_health_is_503_when_database_is_down(client, monkeypatch):
    monkeypatch.setattr(database, "db_manager", None)
    response = client.get("/health")
    assert response.status_code == 503
    data = response.json()
    assert data["status"] == "unhealthy"
    assert "database_down" in data["degraded_reasons"]


def test_health_flags_missing_dj_key(client, monkeypatch):
    monkeypatch.setenv("DJ_LLM", "anthropic")
    monkeypatch.setattr(llm_backend, "anthropic_key_available", lambda: False)
    assert "dj_llm_no_key" in client.get("/health").json()["degraded_reasons"]


@pytest.mark.parametrize("method,url,kwargs,code", [
    ("post", "/api/streaming/start", {"json": {"theme": "jazz"}}, 503),
    ("post", "/api/streaming/stop", {}, 503),
    ("post", "/api/streaming/skip", {}, 503),
    ("get", "/api/streaming/status", {}, 503),
    ("post", "/api/sessions", {"json": {"theme": "jazz", "duration_minutes": 1}}, 422),
])
def test_errors_carry_status_and_error_body(client, method, url, kwargs, code):
    response = getattr(client, method)(url, **kwargs)
    assert response.status_code == code
    assert response.json()["error"]


def test_request_with_no_match_is_404(app, client):
    with patch.object(app.session_manager, "search_tracks", AsyncMock(return_value=[])):
        response = client.post("/api/requests", json={"query": "zzz"})
    assert response.status_code == 404
    assert response.json()["queued"] is False
    assert "zzz" in response.json()["error"]


def test_request_without_broadcast_is_409(app, client):
    match = [{"title": "A", "artist": "B", "duration": 1}]
    with patch.object(app.session_manager, "search_tracks", AsyncMock(return_value=match)):
        response = client.post("/api/requests", json={"query": "a"})
    assert response.status_code == 409
    assert response.json()["matches"] == match


def test_key_file_has_no_default(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("DJ_ANTHROPIC_ENV_FILE", raising=False)
    monkeypatch.setattr(llm_backend, "PROJECT_ROOT", tmp_path)
    assert llm_backend.anthropic_key_available() is False


def test_key_file_named_by_project_env(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("DJ_ANTHROPIC_ENV_FILE", raising=False)
    monkeypatch.setattr(llm_backend, "PROJECT_ROOT", tmp_path)
    keys = tmp_path / "keys.env"
    keys.write_text("ANTHROPIC_API_KEY=sk-pointed\n", encoding="utf-8")
    (tmp_path / ".env").write_text(f"DJ_ANTHROPIC_ENV_FILE={keys.as_posix()}\n", encoding="utf-8")
    assert llm_backend._anthropic_key() == "sk-pointed"


def _mcp_call(monkeypatch, tool, status, body):
    mcp_server = pytest.importorskip("rfl_mcp.server")  # needs the mcp package
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json=body))
    real = httpx.AsyncClient
    monkeypatch.setattr(mcp_server.httpx, "AsyncClient",
                        lambda **kw: real(transport=transport, **kw))
    return asyncio.run(getattr(mcp_server, tool)())


@pytest.mark.parametrize("tool", ["rfl_stop", "rfl_skip", "rfl_context", "rfl_commentary"])
def test_mcp_reads_error_body_before_raising(monkeypatch, tool):
    assert "Broadcaster gone" in _mcp_call(monkeypatch, tool, 503, {"error": "Broadcaster gone"})


def test_mcp_still_raises_on_an_error_without_a_body(monkeypatch):
    with pytest.raises(httpx.HTTPStatusError):
        _mcp_call(monkeypatch, "rfl_stop", 500, {})
