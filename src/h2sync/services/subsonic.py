from __future__ import annotations

import sys
import urllib.parse
from collections.abc import Iterator
from types import TracebackType
from typing import Any

import httpx

from h2sync.services.common import API_VERSION, CHUNK_SIZE, CLIENT_NAME, LIBRARY_PAGE, SyncError
from h2sync.services.spoken import section_of_library

CALL_TIMEOUT = httpx.Timeout(60.0)
STREAM_TIMEOUT = httpx.Timeout(120.0, connect=30.0)


class Subsonic:
    def __init__(self, server: dict, transport: httpx.BaseTransport | None = None):
        self.server = server["url"]
        self.user = server["user"]
        self.salt = server["salt"]
        self.token = server["token"]
        self.host = urllib.parse.urlsplit(self.server).netloc or self.server
        self.client = httpx.Client(transport=transport, follow_redirects=True)

    def _params(self, params: list[tuple[str, str]]) -> list[tuple[str, str | int | float | bool | None]]:
        return [
            ("u", self.user),
            ("t", self.token),
            ("s", self.salt),
            ("v", API_VERSION),
            ("c", CLIENT_NAME),
            ("f", "json"),
            *params,
        ]

    def _unreachable(self, exc: Exception) -> SyncError:
        reason = exc.__cause__ or exc.__context__ or exc
        msg = f"Can't reach the server at {self.host} ({exc})."
        if sys.platform == "darwin" and getattr(reason, "errno", None) == 65:
            msg += (
                " If the server is on your network, macOS may be blocking local network access:"
                " System Settings > Privacy & Security > Local Network."
            )
        return SyncError(msg)

    def call(self, endpoint: str, params: list[tuple[str, str]] | None = None) -> dict:
        try:
            resp = self.client.get(
                f"{self.server}/rest/{endpoint}", params=self._params(params or []), timeout=CALL_TIMEOUT
            )
        except httpx.TransportError as exc:
            raise self._unreachable(exc) from exc
        if resp.is_error:
            raise SyncError(f"{self.host}: HTTP {resp.status_code} from {endpoint}")
        try:
            body = resp.json()
        except ValueError as exc:
            raise SyncError(f"{self.host} did not answer like a Navidrome/Subsonic server") from exc
        data = body.get("subsonic-response", {}) if isinstance(body, dict) else {}
        if data.get("status") != "ok":
            err = data.get("error", {})
            if err.get("code") in (40, 41, 44):
                raise SyncError(f"{self.host} rejected the login for {self.user}: wrong username or password")
            raise SyncError(f"{endpoint}: {err.get('message', 'unknown error')} (code {err.get('code')})")
        return data

    def ping(self) -> None:
        self.call("ping")

    def open_stream(self, endpoint: str, params: list[tuple[str, str]]) -> Download:
        return Download(self, endpoint, params)

    def playlists(self) -> list[dict]:
        return self.call("getPlaylists").get("playlists", {}).get("playlist", [])

    def playlist_songs(self, playlist_id: str) -> list[dict]:
        return self.call("getPlaylist", [("id", playlist_id)]).get("playlist", {}).get("entry", [])

    def artists(self) -> list[dict]:
        indexes = self.call("getArtists").get("artists", {}).get("index", [])
        return [a for idx in indexes for a in idx.get("artist", [])]

    def artist_album_ids(self, artist_id: str) -> list[str]:
        albums = self.call("getArtist", [("id", artist_id)]).get("artist", {}).get("album", [])
        return [a["id"] for a in albums]

    def starred(self) -> dict:
        return self.call("getStarred2").get("starred2", {})

    def genres(self) -> list[dict]:
        return self.call("getGenres").get("genres", {}).get("genre", [])

    def music_folders(self) -> list[dict]:
        return self.call("getMusicFolders").get("musicFolders", {}).get("musicFolder", [])

    def all_songs(self) -> list[dict]:
        """Every song, with "section" set on the ones in an audiobook or podcast library."""
        songs = self._songs()
        folders = self.music_folders()
        for folder in folders:
            section = section_of_library(folder.get("name") or "")
            if not section:
                continue
            ids = {s["id"] for s in self._songs(str(folder["id"]))}
            if len(folders) > 1 and len(ids) >= len(songs):
                continue  # a server that ignores musicFolderId answers with everything
            for s in songs:
                if s["id"] in ids:
                    s["section"] = section
        return songs

    def _songs(self, folder: str | None = None) -> list[dict]:
        songs: list[dict] = []
        offset = 0
        while True:
            page = (
                self.call(
                    "search3",
                    [
                        ("query", '""'),
                        ("songCount", str(LIBRARY_PAGE)),
                        ("songOffset", str(offset)),
                        ("artistCount", "0"),
                        ("albumCount", "0"),
                        *([("musicFolderId", folder)] if folder else []),
                    ],
                )
                .get("searchResult3", {})
                .get("song", [])
            )
            if not page:
                return songs
            songs += page
            offset += LIBRARY_PAGE

    def scrobble(self, plays: list[tuple[str, int]]) -> None:
        params = [("submission", "true")]
        params += [("id", song_id) for song_id, _ in plays]
        params += [("time", str(ms)) for _, ms in plays]
        self.call("scrobble", params)


class Download:
    """A file from the server, read in chunks: `with api.open_stream(...) as f: f.read(n)`.
    Network failures, HTTP errors and error answers in place of a file raise SyncError."""

    def __init__(self, api: Subsonic, endpoint: str, params: list[tuple[str, str]]):
        self.api = api
        self.endpoint = endpoint
        self._stream = api.client.stream(
            "GET", f"{api.server}/rest/{endpoint}", params=api._params(params), timeout=STREAM_TIMEOUT
        )
        self._chunks: Iterator[bytes] = iter(())
        self.content_type = ""

    def __enter__(self) -> Download:
        try:
            resp = self._stream.__enter__()
        except httpx.TransportError as exc:
            raise self.api._unreachable(exc) from exc
        if resp.is_error:
            self._stream.__exit__(None, None, None)
            raise SyncError(f"HTTP {resp.status_code}")
        self.content_type = resp.headers.get("content-type", "").split(";")[0].strip()
        if self.content_type in ("application/json", "text/xml"):
            self._stream.__exit__(None, None, None)
            raise SyncError(f"{self.endpoint}: server returned an error instead of a file")
        self._chunks = resp.iter_bytes(CHUNK_SIZE)
        return self

    def read(self, n: int = -1) -> bytes:
        try:
            if n < 0:
                return b"".join(self._chunks)
            return next(self._chunks, b"")
        except httpx.HTTPError as exc:
            raise SyncError(f"download interrupted: {exc}") from exc

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> Any:
        return self._stream.__exit__(exc_type, exc, tb)
