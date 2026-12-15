import asyncio
import concurrent.futures
import os
import stat
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from mcp_tidal import client as client_mod
from mcp_tidal import server

READ_ONLY = {
    "check_auth",
    "search_music",
    "get_track",
    "get_album",
    "get_artist",
    "get_favorite_tracks",
    "get_track_recommendations",
    "get_user_playlists",
    "get_playlist_tracks",
}
WRITE = {"create_playlist", "add_tracks_to_playlist"}
DESTRUCTIVE = {"remove_tracks_from_playlist", "delete_playlist"}


def run(coro):
    return asyncio.run(coro)


async def _list_tools():
    async with Client(server.mcp) as c:
        return await c.list_tools()


async def _call(name, args=None):
    async with Client(server.mcp) as c:
        return await c.call_tool(name, args or {})


def test_tools_and_annotations():
    tools = {t.name: t for t in run(_list_tools())}
    assert set(tools) == READ_ONLY | WRITE | DESTRUCTIVE | {"tidal_login"}
    assert len(tools) == 14
    for name, tool in tools.items():
        a = tool.annotations
        assert a.openWorldHint is True, name
        if name in READ_ONLY:
            assert a.readOnlyHint is True and a.idempotentHint is True, name
        elif name in WRITE:
            assert a.readOnlyHint is False and a.destructiveHint is False, name
        elif name in DESTRUCTIVE:
            assert a.readOnlyHint is False and a.destructiveHint is True, name


def test_input_constraints():
    schema = {t.name: t.inputSchema for t in run(_list_tools())}
    s = schema["search_music"]["properties"]
    assert s["query"]["minLength"] == 1
    assert s["limit"]["minimum"] == 1 and s["limit"]["maximum"] == 50
    with pytest.raises(ToolError):
        run(_call("search_music", {"query": ""}))
    with pytest.raises(ToolError):
        run(_call("search_music", {"query": "x", "limit": 500}))


def test_unauthenticated_call_raises_actionable_error():
    with pytest.raises(ToolError, match="tidal_login"):
        run(_call("get_track", {"track_id": "123"}))


def _fake_session(release: threading.Event, logged_in: dict):
    """A tidalapi.Session double whose device-login poll blocks until `release` is set."""
    session = MagicMock()
    session.check_login.side_effect = lambda: logged_in["ok"]
    session.load_session_from_file.return_value = False
    session.user = SimpleNamespace(id=42, username="kien")
    for attr in ("token_type", "session_id", "access_token", "refresh_token"):
        setattr(session, attr, f"fake-{attr}")
    session.is_pkce = False
    link = SimpleNamespace(
        verification_uri_complete="link.tidal.com/ABCDE", user_code="ABCDE", expires_in=300.0
    )
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)

    def poll():
        release.wait(5)
        logged_in["ok"] = True
        return True

    session.login_oauth.side_effect = lambda: (link, executor.submit(poll))
    return session


def test_login_returns_url_without_blocking(monkeypatch, tmp_path):
    release = threading.Event()
    logged_in = {"ok": False}
    fake = _fake_session(release, logged_in)
    monkeypatch.setattr(client_mod.tidalapi, "Session", lambda: fake)
    opened = MagicMock()
    monkeypatch.setattr("webbrowser.open", opened)

    start = time.monotonic()
    text = run(_call("tidal_login")).content[0].text
    assert time.monotonic() - start < 2
    assert "https://link.tidal.com/ABCDE" in text and "ABCDE" in text
    opened.assert_not_called()

    pending = run(_call("check_auth")).content[0].text
    assert "pending" in pending.lower()

    release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        text = run(_call("check_auth")).content[0].text
        if text.startswith("Authenticated"):
            break
        time.sleep(0.05)
    assert "User ID: 42" in text

    session_file = tmp_path / "data" / "session.json"
    assert session_file.is_file()
    assert stat.S_IMODE(os.stat(session_file).st_mode) == 0o600


def test_session_file_env_and_perms(tmp_path, monkeypatch):
    target = tmp_path / "nested" / "dir" / "s.json"
    monkeypatch.setenv("TIDAL_SESSION_FILE", str(target))
    assert client_mod.default_session_file() == target
    monkeypatch.delenv("TIDAL_SESSION_FILE")
    monkeypatch.setenv("TIDAL_DATA_DIR", str(tmp_path / "d"))
    assert client_mod.default_session_file() == tmp_path / "d" / "tidal-session-oauth.json"

    old_umask = os.umask(0o022)
    try:
        sess = SimpleNamespace(
            token_type="Bearer", session_id="s", access_token="a", refresh_token="r", is_pkce=False
        )
        client_mod.write_session_file(sess, target)
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    assert '"access_token": {"data": "a"}' in target.read_text()


def test_truncation(monkeypatch):
    monkeypatch.setattr(server, "CHARACTER_LIMIT", 500)
    tracks = [
        {
            "id": str(i),
            "title": f"T{i}",
            "artist": "A",
            "album": "B",
            "duration": 61,
            "url": f"https://tidal.com/track/{i}",
        }
        for i in range(100)
    ]
    out = server._track_list(tracks, "Header", "empty")
    assert len(out) <= 650
    assert "Truncated" in out
