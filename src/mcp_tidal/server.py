"""MCP server for the TIDAL music API (FastMCP)."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from functools import partial
from typing import Annotated, Any, Literal

import anyio
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .client import TidalAPIError, TidalAuthenticationError, TidalClient, TidalNotFoundError

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("mcp-tidal")

# Maximum size of a tool response, in characters.
CHARACTER_LIMIT = int(os.getenv("MCP_CHARACTER_LIMIT", "25000"))

mcp = FastMCP("TIDAL Music")

_client: TidalClient | None = None


def get_client() -> TidalClient:
    global _client
    if _client is None:
        _client = TidalClient()
    return _client


# -- annotations --------------------------------------------------------------

READ = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=True)
WRITE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
)
DESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True
)

# -- input types --------------------------------------------------------------

TidalId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9-]+$")]
TrackIds = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=32, pattern=r"^\d+$")]],
    Field(min_length=1, max_length=500, description="Numeric TIDAL track IDs"),
]


# -- helpers ------------------------------------------------------------------


async def _call(fn: Callable[..., Any], *args: Any) -> Any:
    """Run a blocking tidalapi call in a worker thread and map errors to ToolError."""
    try:
        return await anyio.to_thread.run_sync(partial(fn, *args))
    except TidalAuthenticationError as exc:
        raise ToolError(str(exc)) from exc
    except TidalNotFoundError as exc:
        raise ToolError(f"{exc}. Check the ID (use search_music to find valid IDs).") from exc
    except TidalAPIError as exc:
        raise ToolError(str(exc)) from exc
    except Exception as exc:
        logger.exception("TIDAL call %s failed", getattr(fn, "__name__", fn))
        raise ToolError(f"TIDAL request failed: {type(exc).__name__}: {exc}") from exc


def _duration(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}"


def _truncate(blocks: list[str], header: str) -> str:
    """Join blocks under CHARACTER_LIMIT, appending a truncation notice if needed."""
    out = [header]
    size = len(header)
    for i, block in enumerate(blocks):
        if size + len(block) + 1 > CHARACTER_LIMIT:
            out.append(
                f"\n[Truncated: showing {i} of {len(blocks)} items. "
                "Use a smaller 'limit' or a more specific query.]"
            )
            break
        out.append(block)
        size += len(block) + 1
    return "\n".join(out)


def _track_line(i: int, t: dict[str, Any]) -> str:
    return (
        f"{i}. {t['title']} - {t['artist']} ({_duration(t['duration'])})\n"
        f"   Album: {t['album']}\n   URL: {t['url']}\n   ID: {t['id']}"
    )


def _track_list(tracks: list[dict[str, Any]], header: str, empty: str) -> str:
    if not tracks:
        return empty
    return _truncate([_track_line(i, t) for i, t in enumerate(tracks, 1)], header)


# -- authentication -----------------------------------------------------------


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True
    )
)
async def tidal_login() -> str:
    """Start TIDAL login (OAuth device flow). Returns immediately with a URL.

    The user must open the returned URL and approve access. The server polls TIDAL
    in the background; call check_auth afterwards to confirm. Calling this again
    while a login is pending returns the same URL.
    """
    result = await _call(get_client().start_login)
    if result["status"] == "authenticated":
        return f"Already authenticated with TIDAL (user ID {result['user_id']})."
    return (
        "TIDAL login started. Ask the user to open this URL and approve access:\n"
        f"{result['verification_uri_complete']}\n"
        f"Code: {result['user_code']} (expires in {result['expires_in']}s)\n"
        "Then call check_auth to confirm."
    )


@mcp.tool(annotations=READ)
async def check_auth() -> str:
    """Check TIDAL authentication status, including a pending tidal_login."""
    result = await _call(get_client().check_auth)
    if result["authenticated"]:
        return (
            f"Authenticated with TIDAL.\nUser ID: {result['user_id']}\n"
            f"Username: {result.get('username') or 'N/A'}"
        )
    if result.get("status") == "pending":
        return (
            "Login pending: waiting for the user to approve at "
            f"{result['verification_uri_complete']} (code {result['user_code']}, "
            f"expires in {result['expires_in']}s)."
        )
    return f"Not authenticated: {result['message']} Call tidal_login to start a login."


# -- catalog ------------------------------------------------------------------


@mcp.tool(annotations=READ)
async def search_music(
    query: Annotated[str, Field(min_length=1, max_length=200, description="Search text")],
    limit: Annotated[int, Field(ge=1, le=50, description="Max results per type")] = 10,
    search_type: Annotated[
        Literal["all", "tracks", "albums", "artists", "playlists"],
        Field(description="Restrict results to one type"),
    ] = "all",
) -> str:
    """Search the TIDAL catalog for tracks, albums, artists and playlists."""
    r = await _call(get_client().search, query, limit, search_type)
    blocks: list[str] = []
    for t in r["tracks"]:
        blocks.append(
            f"[track] {t['title']} - {t['artist']} ({_duration(t['duration'])})\n"
            f"   Album: {t['album']}\n   URL: {t['url']}\n   ID: {t['id']}"
        )
    for a in r["albums"]:
        blocks.append(
            f"[album] {a['title']} - {a['artist']} ({a['num_tracks']} tracks)\n"
            f"   URL: {a['url']}\n   ID: {a['id']}"
        )
    for a in r["artists"]:
        blocks.append(f"[artist] {a['name']}\n   URL: {a['url']}\n   ID: {a['id']}")
    for p in r["playlists"]:
        blocks.append(
            f"[playlist] {p['title']} ({p['num_tracks']} tracks)\n"
            f"   URL: {p['url']}\n   ID: {p['id']}"
        )
    if not blocks:
        return f"No results for '{query}'."
    return _truncate(blocks, f"Search results for '{query}' ({len(blocks)}):")


@mcp.tool(annotations=READ)
async def get_track(track_id: TidalId) -> str:
    """Get details of a TIDAL track by ID."""
    t = await _call(get_client().get_track, track_id)
    return (
        f"{t['title']}\n   Artist: {t['artist']}\n   Album: {t['album']}\n"
        f"   Duration: {_duration(t['duration'])}\n"
        f"   Track #: {t.get('track_number') or 'N/A'}\n"
        f"   Explicit: {'Yes' if t['explicit'] else 'No'}\n"
        f"   URL: {t['url']}\n   ID: {t['id']}"
    )


@mcp.tool(annotations=READ)
async def get_album(album_id: TidalId) -> str:
    """Get details of a TIDAL album by ID."""
    a = await _call(get_client().get_album, album_id)
    return (
        f"{a['title']}\n   Artist: {a['artist']}\n   Tracks: {a['num_tracks']}\n"
        f"   Release: {a.get('release_date') or 'N/A'}\n   URL: {a['url']}\n   ID: {a['id']}"
    )


@mcp.tool(annotations=READ)
async def get_artist(artist_id: TidalId) -> str:
    """Get details of a TIDAL artist by ID."""
    a = await _call(get_client().get_artist, artist_id)
    return f"{a['name']}\n   URL: {a['url']}\n   ID: {a['id']}"


@mcp.tool(annotations=READ)
async def get_favorite_tracks(
    limit: Annotated[int, Field(ge=1, le=200, description="Max tracks")] = 20,
) -> str:
    """List the user's favorite tracks."""
    tracks = await _call(get_client().get_favorite_tracks, limit)
    return _track_list(tracks, f"Favorite tracks ({len(tracks)}):", "No favorite tracks.")


@mcp.tool(annotations=READ)
async def get_track_recommendations(
    track_id: TidalId,
    limit: Annotated[int, Field(ge=1, le=100, description="Max recommendations")] = 20,
) -> str:
    """Get tracks similar to a given track (TIDAL track radio)."""
    tracks = await _call(get_client().get_track_recommendations, track_id, limit)
    return _track_list(
        tracks,
        f"Recommendations for track {track_id} ({len(tracks)}):",
        f"No recommendations for track {track_id}.",
    )


# -- playlists ----------------------------------------------------------------


@mcp.tool(annotations=READ)
async def get_user_playlists() -> str:
    """List the user's playlists, most recently updated first."""
    playlists = await _call(get_client().get_user_playlists)
    if not playlists:
        return "No playlists."
    blocks = [
        f"{p['title']} ({p['num_tracks']} tracks)\n"
        f"   Description: {p['description'] or '-'}\n"
        f"   Last updated: {p['last_updated'] or 'N/A'}\n   URL: {p['url']}\n   ID: {p['id']}"
        for p in playlists
    ]
    return _truncate(blocks, f"Playlists ({len(playlists)}):")


@mcp.tool(annotations=READ)
async def get_playlist_tracks(
    playlist_id: TidalId,
    limit: Annotated[int, Field(ge=1, le=1000, description="Max tracks")] = 100,
) -> str:
    """List tracks of a playlist. Positions (1-based) are used by remove_tracks_from_playlist."""
    tracks = await _call(get_client().get_playlist_tracks, playlist_id, limit)
    return _track_list(
        tracks, f"Playlist tracks ({len(tracks)}):", f"Playlist {playlist_id} is empty."
    )


@mcp.tool(annotations=WRITE)
async def create_playlist(
    title: Annotated[str, Field(min_length=1, max_length=200)],
    description: Annotated[str, Field(max_length=1000)] = "",
    track_ids: Annotated[
        list[Annotated[str, Field(pattern=r"^\d+$")]] | None,
        Field(max_length=500, description="Optional numeric track IDs to add"),
    ] = None,
) -> str:
    """Create a new playlist in the user's account (not idempotent)."""
    p = await _call(get_client().create_playlist, title, description, track_ids or [])
    return (
        f"Playlist created: {p['title']} ({p['num_tracks']} tracks)\n"
        f"   URL: {p['url']}\n   ID: {p['id']}"
    )


@mcp.tool(annotations=WRITE)
async def add_tracks_to_playlist(playlist_id: TidalId, track_ids: TrackIds) -> str:
    """Append tracks to an existing playlist."""
    r = await _call(get_client().add_tracks_to_playlist, playlist_id, track_ids)
    return f"Added {r['tracks_added']} track(s) to playlist {playlist_id}."


@mcp.tool(annotations=DESTRUCTIVE)
async def remove_tracks_from_playlist(
    playlist_id: TidalId,
    track_indices: Annotated[
        list[Annotated[int, Field(ge=1)]],
        Field(
            min_length=1,
            max_length=500,
            description="1-based positions as shown by get_playlist_tracks",
        ),
    ],
) -> str:
    """Remove tracks from a playlist by position."""
    r = await _call(get_client().remove_tracks_from_playlist, playlist_id, track_indices)
    return f"Removed {r['tracks_removed']} track(s) from playlist {playlist_id}."


@mcp.tool(annotations=DESTRUCTIVE)
async def delete_playlist(playlist_id: TidalId) -> str:
    """Permanently delete a playlist from the user's account."""
    await _call(get_client().delete_playlist, playlist_id)
    return f"Playlist {playlist_id} deleted."


# -- entry points -------------------------------------------------------------


def serve(transport: str = "stdio", host: str = "0.0.0.0", port: int = 8000) -> None:
    """Run the server with the given transport (stdio, sse or streamable-http)."""
    if transport == "streamable-http":
        logger.info("Starting MCP server (streamable HTTP, stateless) on %s:%s/mcp", host, port)
        mcp.run(transport="streamable-http", host=host, port=port, stateless_http=True)
    elif transport == "sse":
        logger.info("Starting MCP server (SSE) on %s:%s/sse", host, port)
        mcp.run(transport="sse", host=host, port=port)
    else:
        mcp.run()


def _host_port() -> tuple[str, int]:
    return os.getenv("MCP_HOST", "0.0.0.0"), int(os.getenv("MCP_PORT", "8000"))


def main() -> None:
    """mcp-tidal: stdio transport."""
    serve("stdio")


def main_sse() -> None:
    """mcp-tidal-sse: SSE transport on /sse."""
    serve("sse", *_host_port())


def main_http() -> None:
    """mcp-tidal-http: stateless streamable HTTP on /mcp."""
    serve("streamable-http", *_host_port())
