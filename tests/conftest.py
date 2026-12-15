import pytest


@pytest.fixture(autouse=True)
def _isolated_session(tmp_path, monkeypatch):
    """Point the session file to a temp dir and reset the global client."""
    monkeypatch.setenv("TIDAL_SESSION_FILE", str(tmp_path / "data" / "session.json"))
    monkeypatch.setattr("mcp_tidal.client.LEGACY_SESSION_FILE", tmp_path / "legacy.json")
    from mcp_tidal import server

    monkeypatch.setattr(server, "_client", None)
    yield
