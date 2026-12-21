from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request

from h2sync.services.common import API_VERSION, CLIENT_NAME, LIBRARY_PAGE, SyncError


class Subsonic:
    def __init__(self, server: dict):
        self.server = server["url"]
        self.user = server["user"]
        self.salt = server["salt"]
        self.token = server["token"]
        self.host = urllib.parse.urlsplit(self.server).netloc or self.server

    def _url(self, endpoint: str, params: list[tuple[str, str]]) -> str:
        auth = [
            ("u", self.user),
            ("t", self.token),
            ("s", self.salt),
            ("v", API_VERSION),
            ("c", CLIENT_NAME),
            ("f", "json"),
        ]
        return f"{self.server}/rest/{endpoint}?{urllib.parse.urlencode(auth + params)}"

    def _unreachable(self, exc: Exception) -> SyncError:
        reason = getattr(exc, "reason", exc)
        msg = f"Can't reach the server at {self.host} ({reason})."
        if sys.platform == "darwin" and getattr(reason, "errno", None) == 65:
            msg += (
                " If the server is on your network, macOS may be blocking local network access:"
                " System Settings > Privacy & Security > Local Network."
            )
        return SyncError(msg)

    def call(self, endpoint: str, params: list[tuple[str, str]] | None = None) -> dict:
        url = self._url(endpoint, params or [])
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                body = json.load(resp)
        except urllib.error.HTTPError as exc:
            raise SyncError(f"{self.host}: HTTP {exc.code} from {endpoint}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise self._unreachable(exc) from exc
        except json.JSONDecodeError as exc:
            raise SyncError(f"{self.host} did not answer like a Navidrome/Subsonic server") from exc
        data = body.get("subsonic-response", {})
        if data.get("status") != "ok":
            err = data.get("error", {})
            if err.get("code") in (40, 41, 44):
                raise SyncError(f"{self.host} rejected the login for {self.user}: wrong username or password")
            raise SyncError(f"{endpoint}: {err.get('message', 'unknown error')} (code {err.get('code')})")
        return data

    def ping(self) -> None:
        self.call("ping")

    def open_stream(self, endpoint: str, params: list[tuple[str, str]]):
        try:
            resp = urllib.request.urlopen(self._url(endpoint, params), timeout=120)
        except urllib.error.HTTPError as exc:
            raise SyncError(f"HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise self._unreachable(exc) from exc
        if resp.headers.get_content_type() in ("application/json", "text/xml"):
            resp.close()
            raise SyncError(f"{endpoint}: server returned an error instead of a file")
        return resp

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

    def all_songs(self) -> list[dict]:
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
