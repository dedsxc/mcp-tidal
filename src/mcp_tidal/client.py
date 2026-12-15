"""TIDAL client built on tidalapi.

Authentication uses the OAuth device flow and never blocks or opens a browser:
``start_login`` returns the verification URL immediately and the token is
polled in a background thread until it is granted or the link expires.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tidalapi

logger = logging.getLogger(__name__)

SESSION_FILE_NAME = "tidal-session-oauth.json"
LEGACY_SESSION_FILE = Path(tempfile.gettempdir()) / SESSION_FILE_NAME
# Extra grace period after the TIDAL link expiry before a stuck poll is ignored.
LOGIN_GRACE_SECONDS = 30


class TidalAPIError(Exception):
    """Base exception for TIDAL API errors."""


class TidalAuthenticationError(TidalAPIError):
    """Raised when no valid TIDAL session is available."""


class TidalNotFoundError(TidalAPIError):
    """Raised when a TIDAL object does not exist."""


def default_session_file() -> Path:
    """Return the session file path.

    Order: ``TIDAL_SESSION_FILE``, then ``$TIDAL_DATA_DIR/tidal-session-oauth.json``,
    then ``$XDG_DATA_HOME/mcp-tidal/`` (default ``~/.local/share/mcp-tidal/``).
    """
    explicit = os.getenv("TIDAL_SESSION_FILE")
    if explicit:
        return Path(explicit).expanduser()
    data_dir = os.getenv("TIDAL_DATA_DIR")
    if not data_dir:
        xdg = os.getenv("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        data_dir = str(Path(xdg) / "mcp-tidal")
    return Path(data_dir).expanduser() / SESSION_FILE_NAME


def write_session_file(session: tidalapi.Session, path: Path) -> None:
    """Atomically write the session tokens to ``path`` with mode 0600."""
    data = {
        "token_type": {"data": session.token_type},
        "session_id": {"data": session.session_id},
        "access_token": {"data": session.access_token},
        "refresh_token": {"data": session.refresh_token},
        "is_pkce": {"data": session.is_pkce},
    }
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=".tidal-session-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(data, file)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    os.chmod(path, 0o600)


@dataclass
class PendingLogin:
    """State of an OAuth device login in progress."""

    url: str
    user_code: str
    expires_in: float
    started_at: float = field(default_factory=time.monotonic)
    future: concurrent.futures.Future | None = None
    error: str | None = None

    @property
    def remaining(self) -> int:
        return max(0, int(self.expires_in - (time.monotonic() - self.started_at)))

    @property
    def active(self) -> bool:
        if self.future is None or self.future.done():
            return False
        return time.monotonic() - self.started_at < self.expires_in + LOGIN_GRACE_SECONDS


class TidalClient:
    """Thread-safe wrapper around a tidalapi session."""

    def __init__(self, session_file: Path | None = None) -> None:
        self.session_file = session_file or default_session_file()
        self._session: tidalapi.Session | None = None
        self._pending: PendingLogin | None = None
        self._lock = threading.RLock()

    # -- authentication -------------------------------------------------

    def _load_session(self) -> tidalapi.Session | None:
        """Return a logged-in session from memory or disk, without any user interaction."""
        if self._session is not None and self._session.check_login():
            return self._session
        for path in (self.session_file, LEGACY_SESSION_FILE):
            if not path.is_file():
                continue
            session = tidalapi.Session()
            if session.load_session_from_file(path) and session.check_login():
                if path != self.session_file:
                    logger.warning("Loaded legacy session %s; set TIDAL_SESSION_FILE", path)
                self._session = session
                self._save(session)
                return session
        return None

    def _save(self, session: tidalapi.Session) -> None:
        try:
            write_session_file(session, self.session_file)
            logger.info("TIDAL session saved to %s", self.session_file)
        except OSError as exc:
            logger.warning("Could not save TIDAL session to %s: %s", self.session_file, exc)

    def _get_session(self) -> tidalapi.Session:
        with self._lock:
            session = self._load_session()
        if session is None:
            raise TidalAuthenticationError(
                "Not authenticated with TIDAL. Call tidal_login, open the returned URL, "
                "then call check_auth."
            )
        return session

    def _on_login_done(self, session: tidalapi.Session, pending: PendingLogin, fut) -> None:
        try:
            ok = fut.result()
        except TimeoutError:
            pending.error = "Login link expired before it was approved."
            return
        except Exception as exc:  # noqa: BLE001 - reported through check_auth
            pending.error = f"Login failed: {exc}"
            return
        if ok and session.check_login():
            with self._lock:
                self._session = session
                self._save(session)
        else:
            pending.error = "Login failed: TIDAL did not return a valid token."

    def start_login(self) -> dict[str, Any]:
        """Start (or reuse) a device login and return immediately."""
        with self._lock:
            session = self._load_session()
            if session is not None:
                return {"status": "authenticated", "user_id": session.user.id}
            if self._pending is not None and self._pending.active:
                pending = self._pending
            else:
                session = tidalapi.Session()
                link, future = session.login_oauth()
                url = link.verification_uri_complete
                if not url.startswith("http"):
                    url = "https://" + url
                pending = PendingLogin(
                    url=url, user_code=link.user_code, expires_in=link.expires_in
                )
                pending.future = future
                self._pending = pending
                future.add_done_callback(
                    lambda fut, s=session, p=pending: self._on_login_done(s, p, fut)
                )
        return {
            "status": "pending",
            "verification_uri_complete": pending.url,
            "user_code": pending.user_code,
            "expires_in": pending.remaining,
        }

    def check_auth(self) -> dict[str, Any]:
        """Report the authentication status without triggering a login."""
        with self._lock:
            session = self._load_session()
            pending = self._pending
        if session is not None:
            user = session.user
            return {
                "authenticated": True,
                "user_id": user.id,
                "username": getattr(user, "username", None),
                "session_file": str(self.session_file),
            }
        if pending is not None and pending.active:
            return {
                "authenticated": False,
                "status": "pending",
                "verification_uri_complete": pending.url,
                "user_code": pending.user_code,
                "expires_in": pending.remaining,
            }
        message = pending.error if pending and pending.error else "No valid session."
        return {"authenticated": False, "status": "none", "message": message}

    # -- catalog ----------------------------------------------------------

    @staticmethod
    def _require(obj: Any, kind: str, obj_id: str) -> Any:
        if not obj:
            raise TidalNotFoundError(f"{kind} {obj_id} not found")
        return obj

    def search(self, query: str, limit: int = 10, search_type: str = "all") -> dict[str, Any]:
        session = self._get_session()
        models = {
            "tracks": tidalapi.media.Track,
            "albums": tidalapi.album.Album,
            "artists": tidalapi.artist.Artist,
            "playlists": tidalapi.playlist.Playlist,
        }
        selected = list(models) if search_type == "all" else [search_type]
        raw = session.search(query, models=[models[k] for k in selected], limit=limit)
        formatters = {
            "tracks": self._format_track,
            "albums": self._format_album,
            "artists": self._format_artist,
            "playlists": self._format_playlist,
        }
        results: dict[str, Any] = {"query": query}
        for key in models:
            items = (raw.get(key) or []) if key in selected else []
            results[key] = [formatters[key](item) for item in items]
        return results

    def get_track(self, track_id: str) -> dict[str, Any]:
        session = self._get_session()
        return self._format_track(self._require(session.track(track_id), "Track", track_id))

    def get_album(self, album_id: str) -> dict[str, Any]:
        session = self._get_session()
        return self._format_album(self._require(session.album(album_id), "Album", album_id))

    def get_artist(self, artist_id: str) -> dict[str, Any]:
        session = self._get_session()
        return self._format_artist(self._require(session.artist(artist_id), "Artist", artist_id))

    def get_favorite_tracks(self, limit: int = 20) -> list[dict[str, Any]]:
        session = self._get_session()
        return [self._format_track(t) for t in session.user.favorites.tracks(limit=limit)]

    def get_track_recommendations(self, track_id: str, limit: int = 20) -> list[dict[str, Any]]:
        session = self._get_session()
        track = self._require(session.track(track_id), "Track", track_id)
        return [self._format_track(t) for t in track.get_track_radio(limit=limit)]

    # -- playlists --------------------------------------------------------

    def get_user_playlists(self) -> list[dict[str, Any]]:
        session = self._get_session()
        playlists = [self._format_playlist(p) for p in session.user.playlists()]
        return sorted(playlists, key=lambda p: p.get("last_updated") or "", reverse=True)

    def get_playlist_tracks(self, playlist_id: str, limit: int = 100) -> list[dict[str, Any]]:
        session = self._get_session()
        playlist = self._require(session.playlist(playlist_id), "Playlist", playlist_id)
        return [self._format_track(t) for t in playlist.items(limit=limit)]

    def create_playlist(
        self, title: str, description: str = "", track_ids: list[str] | None = None
    ) -> dict[str, Any]:
        session = self._get_session()
        playlist = session.user.create_playlist(title, description)
        if track_ids:
            playlist.add(track_ids)
        info = self._format_playlist(playlist)
        info["num_tracks"] = len(track_ids or [])
        return info

    def add_tracks_to_playlist(self, playlist_id: str, track_ids: list[str]) -> dict[str, Any]:
        session = self._get_session()
        playlist = self._require(session.playlist(playlist_id), "Playlist", playlist_id)
        playlist.add(track_ids)
        return {"playlist_id": playlist_id, "tracks_added": len(track_ids)}

    def remove_tracks_from_playlist(
        self, playlist_id: str, track_indices: list[int]
    ) -> dict[str, Any]:
        """Remove tracks by 1-based position (as shown by get_playlist_tracks)."""
        session = self._get_session()
        playlist = self._require(session.playlist(playlist_id), "Playlist", playlist_id)
        playlist.remove_by_indices([idx - 1 for idx in track_indices])
        return {"playlist_id": playlist_id, "tracks_removed": len(track_indices)}

    def delete_playlist(self, playlist_id: str) -> dict[str, Any]:
        session = self._get_session()
        playlist = self._require(session.playlist(playlist_id), "Playlist", playlist_id)
        playlist.delete()
        return {"playlist_id": playlist_id, "deleted": True}

    # -- formatting -------------------------------------------------------

    @staticmethod
    def _format_track(track: Any) -> dict[str, Any]:
        artist = getattr(track, "artist", None)
        album = getattr(track, "album", None)
        return {
            "id": str(track.id),
            "title": track.name,
            "artist": artist.name if artist else "Unknown",
            "artist_id": str(artist.id) if artist else None,
            "album": album.name if album else "Unknown",
            "album_id": str(album.id) if album else None,
            "duration": int(getattr(track, "duration", 0) or 0),
            "explicit": bool(getattr(track, "explicit", False)),
            "track_number": getattr(track, "track_num", None),
            "url": f"https://tidal.com/track/{track.id}",
        }

    @staticmethod
    def _format_album(album: Any) -> dict[str, Any]:
        artist = getattr(album, "artist", None)
        release = getattr(album, "release_date", None)
        return {
            "id": str(album.id),
            "title": album.name,
            "artist": artist.name if artist else "Unknown",
            "artist_id": str(artist.id) if artist else None,
            "num_tracks": getattr(album, "num_tracks", 0),
            "release_date": str(release) if release else None,
            "url": f"https://tidal.com/album/{album.id}",
        }

    @staticmethod
    def _format_artist(artist: Any) -> dict[str, Any]:
        return {
            "id": str(artist.id),
            "name": artist.name,
            "url": f"https://tidal.com/artist/{artist.id}",
        }

    @staticmethod
    def _format_playlist(playlist: Any) -> dict[str, Any]:
        updated = getattr(playlist, "last_updated", None)
        return {
            "id": str(playlist.id),
            "title": playlist.name,
            "description": getattr(playlist, "description", "") or "",
            "num_tracks": getattr(playlist, "num_tracks", 0),
            "last_updated": str(updated) if updated else None,
            "url": f"https://tidal.com/playlist/{playlist.id}",
        }


def login_cli() -> None:
    """``mcp-tidal-login``: interactive device login from a terminal."""
    logging.basicConfig(level=logging.INFO)
    client = TidalClient()
    result = client.start_login()
    if result["status"] == "authenticated":
        print(f"Already authenticated. Session file: {client.session_file}")
        return
    print(f"Open {result['verification_uri_complete']} (code {result['user_code']}).")
    print(f"Waiting up to {result['expires_in']}s...")
    pending = client._pending
    if pending and pending.future:
        try:
            pending.future.result()
        except TimeoutError:
            pass
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not client.check_auth()["authenticated"]:
        time.sleep(0.2)
    status = client.check_auth()
    if status["authenticated"]:
        print(f"Logged in. Session saved to {client.session_file}")
    else:
        raise SystemExit(status.get("message", "Login failed"))
