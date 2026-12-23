"""A small Navidrome stand-in: library data, an in-process fake client, and the
same data served over HTTP (for pytest-httpserver) to test the real client."""

import io
import json
import re
from typing import Any

from werkzeug import Request, Response

SERVER = {"name": "Test", "url": "http://navidrome.test", "user": "me", "salt": "s", "token": "t"}

JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 60


def song(
    sid,
    title,
    album_id,
    album,
    artists,
    genres=(),
    genre_field=None,
    year=2000,
    track=1,
    suffix="mp3",
    duration=200,
    section=None,
):
    """artists: [(id, name)] album artists; the first is the main one."""
    s = {
        "id": sid,
        "title": title,
        "album": album,
        "albumId": album_id,
        "artist": artists[0][1],
        "albumArtists": [{"id": i, "name": n} for i, n in artists],
        "year": year,
        "track": track,
        "suffix": suffix,
        # FLAC at about 1000 kbps; MP3s small, of a size unique to the song.
        "size": duration * 125_000 if suffix == "flac" else 1000 + sum(map(ord, sid)) * 7 + len(sid),
        "duration": duration,
    }
    if section:
        s["section"] = section
    if genres:
        s["genres"] = [{"name": g} for g in genres]
    if genre_field is not None:
        s["genre"] = genre_field
    return s


RH = ("ar-rh", "Radiohead")
PH = ("ar-ph", "Portishead")
TY = ("ar-ty", "Thom Yorke")


def library():
    return [
        song("s1", "Airbag", "al-ok", "OK Computer", [RH], ["Rock"], track=1),
        song("s2", "Paranoid Android", "al-ok", "OK Computer", [RH], ["Rock"], track=2),
        song("s3", "Everything", "al-ka", "Kid A", [RH], ["Electronic"], track=1),
        song("s4", "Idioteque", "al-ka", "Kid A", [RH], ["Electronic", "Rock"], track=2),
        song("s5", "Collab", "al-co", "Together", [TY, RH], ["Electronic"], track=1),
        song("s6", "Roads", "al-du", "Dummy", [PH], ["Trip‐Hop"], track=1),
        song("s7", "Sour Times", "al-du", "Dummy", [PH], ["Jazz"], track=2),
        song("s8", "Black Star", "al-tb", "The Bends", [TY], ["Rock"], track=1),
    ]


STARS = {
    "song": [("s1", "2026-01-01T10:00:00Z"), ("s8", "2026-03-01T10:00:00Z")],
    "album": ["al-du"],
    "artist": ["ar-ty"],
}


class FakeSubsonic:
    host = "navidrome.test"

    def __init__(self, songs, artists=None, starred=None, playlists=None):
        self.songs = songs
        self._artists = artists
        self._starred = starred or {}
        self._playlists = playlists or {}
        self.artist_calls = 0
        self.scrobbled: list[tuple[str, int]] = []
        self.streams: list[tuple[str, dict]] = []

    def all_songs(self):
        return [dict(s) for s in self.songs]

    def playlists(self):
        return [{"id": name, "name": name, "songCount": len(ids)} for name, ids in self._playlists.items()]

    def playlist_songs(self, playlist_id):
        return [next(s for s in self.songs if s["id"] == i) for i in self._playlists[playlist_id]]

    def starred(self):
        by_id = {s["id"]: s for s in self.songs}
        return {
            "song": [{**by_id[i], "starred": when} for i, when in self._starred.get("song", [])],
            "album": [{"id": a} for a in self._starred.get("album", [])],
            "artist": [{"id": a} for a in self._starred.get("artist", [])],
        }

    def artists(self):
        if self._artists is not None:
            return self._artists
        seen = {}
        for s in self.songs:
            for a in s.get("albumArtists", []):
                seen.setdefault(a["id"], {"id": a["id"], "name": a["name"], "albumCount": 0})
        return list(seen.values())

    def artist_album_ids(self, artist_id):
        self.artist_calls += 1
        return sorted({s["albumId"] for s in self.songs if s["artist"] == self._artist_name(artist_id)})

    def _artist_name(self, artist_id):
        return next(a["name"] for a in self.artists() if a["id"] == artist_id)

    def genres(self):
        names: dict[str, int] = {}
        for s in self.songs:
            for g in s.get("genres", []):
                names[g["name"]] = names.get(g["name"], 0) + 1
        return [{"value": n, "songCount": c} for n, c in names.items()]

    def file(self, sid) -> bytes:
        size = next(s["size"] for s in self.songs if s["id"] == sid)
        return b"\0" * size

    def converted(self, sid, kbps) -> bytes:
        duration = next(s["duration"] for s in self.songs if s["id"] == sid)
        return b"\xff" * (duration * kbps * 125)

    def open_stream(self, endpoint, params):
        args = dict(params)
        self.streams.append((endpoint, args))
        if endpoint == "stream" and args.get("format") == "mp3":
            return FakeDownload(self.converted(args["id"], int(args["maxBitRate"])), "audio/mpeg")
        return FakeDownload(self.file(args["id"]))

    def scrobble(self, plays):
        self.scrobbled += plays


class FakeDownload(io.BytesIO):
    def __init__(self, data: bytes, content_type: str = "audio/mpeg"):
        super().__init__(data)
        self.content_type = content_type

    def __enter__(self):
        return self


class NavidromeHandler:
    """Serves a FakeSubsonic's data the way Navidrome answers the Subsonic API.
    Register with `httpserver.expect_request(PATH).respond_with_handler(handler)`."""

    PATH = re.compile(r"^/rest/\w+$")

    def __init__(self, fake: FakeSubsonic, user="me", token: str | None = "t", salt: str | None = "s"):
        """token None: any token for the user is accepted (a real login with a random salt)."""
        self.fake = fake
        self.login = (user, token, salt)
        self.folders: dict[str, tuple[str, str | None]] = {"1": ("Music Library", None)}
        self.requests: list[tuple[str, dict[str, list[str]]]] = []

    @staticmethod
    def ok(payload: dict[str, Any] | None = None) -> Response:
        body = {"subsonic-response": {"status": "ok", "version": "1.16.1", **(payload or {})}}
        return Response(json.dumps(body), content_type="application/json")

    @staticmethod
    def error(code: int, message: str) -> Response:
        body = {"subsonic-response": {"status": "failed", "error": {"code": code, "message": message}}}
        return Response(json.dumps(body), content_type="application/json")

    def __call__(self, request: Request) -> Response:
        endpoint = request.path.rsplit("/", 1)[1]
        args = request.args.to_dict(flat=False)
        self.requests.append((endpoint, args))
        one = {k: v[0] for k, v in args.items()}
        user, token, salt = self.login
        if one.get("u") != user or (token is not None and (one.get("t"), one.get("s")) != (token, salt)):
            return self.error(40, "Wrong username or password")
        f = self.fake
        if endpoint == "ping":
            return self.ok()
        if endpoint == "getPlaylists":
            return self.ok({"playlists": {"playlist": f.playlists()}})
        if endpoint == "getPlaylist":
            return self.ok({"playlist": {"entry": f.playlist_songs(one["id"])}})
        if endpoint == "getArtists":
            return self.ok({"artists": {"index": [{"name": "#", "artist": f.artists()}]}})
        if endpoint == "getArtist":
            return self.ok({"artist": {"album": [{"id": a} for a in f.artist_album_ids(one["id"])]}})
        if endpoint == "getGenres":
            return self.ok({"genres": {"genre": f.genres()}})
        if endpoint == "getStarred2":
            return self.ok({"starred2": f.starred()})
        if endpoint == "search3":
            offset, count = int(one.get("songOffset", 0)), int(one.get("songCount", 20))
            found = f.all_songs()
            if self.folders and one.get("musicFolderId"):
                found = [s for s in found if s.get("section") == self.folders[one["musicFolderId"]][1]]
            found = [{k: v for k, v in s.items() if k != "section"} for s in found]
            return self.ok({"searchResult3": {"song": found[offset : offset + count]}})
        if endpoint == "getMusicFolders":
            folders = [{"id": int(i), "name": name} for i, (name, _) in self.folders.items()]
            return self.ok({"musicFolders": {"musicFolder": folders}})
        if endpoint == "scrobble":
            f.scrobble(list(zip(args.get("id", []), map(int, args.get("time", [])), strict=True)))
            return self.ok()
        if endpoint == "download":
            if not any(s["id"] == one.get("id") for s in f.songs):
                return self.error(70, "Song not found")
            return Response(f.file(one["id"]), content_type="audio/mpeg")
        if endpoint == "stream":
            if one.get("format") == "mp3":
                return Response(f.converted(one["id"], int(one["maxBitRate"])), content_type="audio/mpeg")
            return Response(f.file(one["id"]), content_type="audio/flac")
        if endpoint == "getCoverArt":
            return Response(JPEG, content_type="image/jpeg")
        return self.error(0, f"unknown endpoint {endpoint}")
