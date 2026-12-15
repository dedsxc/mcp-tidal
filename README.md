# MCP TIDAL Server 🎵

Model Context Protocol (MCP) server for TIDAL Music: search, playlists, favorites and recommendations.

> **Note**: uses [tidalapi](https://github.com/tamland/python-tidal), which talks to TIDAL's internal (reverse-engineered) APIs.

## Installation

```bash
git clone https://github.com/dedsxc/mcp-tidal.git
cd mcp-tidal
pip install .
```

## Authentication

Login uses the TIDAL device flow. The server never opens a browser.

From an MCP client:

1. Call `tidal_login`: it returns a URL and a code immediately.
2. Open the URL and approve access.
3. Call `check_auth` to confirm.

From a terminal:

```bash
mcp-tidal-login
```

## Session file

| Variable | Default |
| --- | --- |
| `TIDAL_SESSION_FILE` | `$TIDAL_DATA_DIR/tidal-session-oauth.json` |
| `TIDAL_DATA_DIR` | `~/.local/share/mcp-tidal` (`/data` in the container) |

The file is written with mode `0600`.

A legacy `/tmp/tidal-session-oauth.json` is still read once and copied to the new path.

## Docker / Kubernetes

The image runs as UID `10001` and stores the session in `/data`.

Mount a persistent volume on `/data` to keep the session across restarts:

```bash
docker run -p 8000:8000 -v tidal-data:/data ghcr.io/dedsxc/mcp-tidal
```

To seed a session from a Secret, copy it to `/data/tidal-session-oauth.json` (init container) or set `TIDAL_SESSION_FILE`.

The session is rewritten on load and after login, so the path must be writable.

## Transports

| Command | Transport | Endpoint |
| --- | --- | --- |
| `mcp-tidal` | stdio | - |
| `mcp-tidal-http` | streamable HTTP (stateless) | `http://$MCP_HOST:$MCP_PORT/mcp` |
| `mcp-tidal-sse` | SSE (legacy) | `http://$MCP_HOST:$MCP_PORT/sse` |

`MCP_HOST` defaults to `0.0.0.0`, `MCP_PORT` to `8000`.

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "tidal": { "command": "mcp-tidal" }
  }
}
```

## Tools

Names have no `tidal_` prefix because gateways such as LiteLLM already add the server name (`tidal-search_music`).

| Tool | Type |
| --- | --- |
| `tidal_login()` | starts device login, non-blocking |
| `check_auth()` | read |
| `search_music(query, limit, search_type)` | read |
| `get_track(track_id)` / `get_album(album_id)` / `get_artist(artist_id)` | read |
| `get_favorite_tracks(limit)` | read |
| `get_track_recommendations(track_id, limit)` | read |
| `get_user_playlists()` / `get_playlist_tracks(playlist_id, limit)` | read |
| `create_playlist(title, description, track_ids)` | write |
| `add_tracks_to_playlist(playlist_id, track_ids)` | write |
| `remove_tracks_from_playlist(playlist_id, track_indices)` | destructive |
| `delete_playlist(playlist_id)` | destructive |

All tools carry MCP annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`).

Responses are capped at `MCP_CHARACTER_LIMIT` characters (default `25000`).

## Development

```bash
pip install -e ".[dev]"
ruff check . && ruff format --check .
pytest
```
