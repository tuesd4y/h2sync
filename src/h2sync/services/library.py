"""The server's library as the Music page lists it: playlists, artists, genres
and albums, each with its size, how much of it is on the card, how much will
be after the next sync, and why."""

from __future__ import annotations

import collections
from collections.abc import Iterable
from typing import Any

from h2sync.services.convert import planned_size, target_format
from h2sync.services.selection import selected
from h2sync.services.songs import album_artist, album_artist_ids, label_key, song_genres, song_label
from h2sync.services.spoken import BOOK, DEFAULT_EPISODES, PODCAST, kept_episodes, music_only, newest_first, show_key

KINDS = ("playlists", "artists", "genres", "albums", "books", "shows")


class Context:
    """What the lists need from the last plan; empty when there is none yet."""

    def __init__(self, selection: dict, plan_data: dict | None):
        self.selection = selection
        data = plan_data or {}
        self.repicked: dict[str, str] = data.get("repicked", {})
        self.on_card: set[str] = set(data.get("layout", {}))
        self.wanted: set[str] = set(data.get("wanted", {}))
        self.why: dict[str, list[str]] = data.get("pick_why", {})
        self.in_playlists: set[str] = {sid for ids in data.get("listed_tracks", {}).values() for sid in ids}
        self.convert: dict = data.get("convert") or {}
        self.episodes: int = data.get("episodes", DEFAULT_EPISODES)
        self.staying_sizes: dict[str, int] = data.get("staying_sizes", {})

    def chosen(self, key: str, ids: Iterable[str]) -> bool:
        return key in {self.repicked.get(i, i) for i in ids}

    def counts(self, songs: list[dict]) -> dict[str, Any]:
        ids = [s["id"] for s in songs]
        reasons: set[str] = set()
        for sid in ids:
            reasons.update(self.why.get(sid, ()))
            if sid in self.in_playlists:
                reasons.add("playlists")
        return {
            "tracks": len(ids),
            "bytes": sum(
                self.staying_sizes.get(s["id"]) or planned_size(s, target_format(s, self.convert)) for s in songs
            ),
            "on_card": sum(1 for i in ids if i in self.on_card),
            "after_sync": sum(1 for i in ids if i in self.wanted),
            "reasons": sorted(reasons),
        }


def artists(songs: list[dict], ctx: Context) -> list[dict]:
    by_artist: dict[str, list[dict]] = collections.defaultdict(list)
    names: dict[str, str] = {}
    for s in music_only(songs):
        for aid, name in album_artist_ids(s):
            by_artist[aid].append(s)
            names.setdefault(aid, name)
    return sorted(
        (
            {
                "id": aid,
                "name": names[aid],
                "albums": len({s.get("albumId") for s in group}),
                "chosen": ctx.chosen(aid, ctx.selection["artists"]),
                **ctx.counts(group),
            }
            for aid, group in by_artist.items()
        ),
        key=lambda a: a["name"].casefold(),
    )


def genres(songs: list[dict], ctx: Context) -> list[dict]:
    by_genre: dict[str, list[dict]] = collections.defaultdict(list)
    spellings: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for s in music_only(songs):
        raw = [g.get("name") or "" for g in s.get("genres") or []] or (s.get("genre") or "").split(";")
        for name in raw:
            if name.strip():
                spellings[label_key(name)][name.strip()] += 1
        for key in song_genres(s):
            by_genre[key].append(s)
    chosen_as: dict[str, list[str]] = collections.defaultdict(list)
    for g in ctx.selection["genres"]:
        chosen_as[label_key(g)].append(g)
    return sorted(
        (
            {
                "id": key,
                "name": spellings[key].most_common(1)[0][0] if spellings[key] else key,
                "albums": len({s.get("albumId") for s in group}),
                "chosen": key in chosen_as,
                "chosen_as": chosen_as.get(key, []),
                **ctx.counts(group),
            }
            for key, group in by_genre.items()
        ),
        key=lambda g: g["name"].casefold(),
    )


def books(songs: list[dict], ctx: Context) -> list[dict]:
    by_book: dict[str, list[dict]] = collections.defaultdict(list)
    for s in songs:
        if s.get("section") == BOOK:
            by_book[s.get("albumId") or s["id"]].append(s)
    return sorted(
        (
            {
                "id": book_id,
                # A file without an album tag still has a title.
                "name": group[0].get("title") if (group[0].get("album") or "[")[0] == "[" else group[0]["album"],
                "artist": album_artist(group[0]) or "Unknown",
                "duration": sum(int(s.get("duration") or 0) for s in group),
                "chosen": ctx.chosen(book_id, ctx.selection["books"]),
                **ctx.counts(group),
            }
            for book_id, group in by_book.items()
        ),
        key=lambda b: (b["artist"].casefold(), str(b["name"]).casefold()),
    )


def shows(songs: list[dict], ctx: Context) -> list[dict]:
    by_show: dict[str, list[dict]] = collections.defaultdict(list)
    for s in songs:
        if s.get("section") == PODCAST:
            by_show[show_key(s)].append(s)
    tracks = {ctx.repicked.get(t, t) for t in ctx.selection["tracks"]}
    out = []
    for group in by_show.values():
        ids = sorted({s.get("albumId") or s["id"] for s in group})
        chosen_as = [i for i in ctx.selection["shows"] if ctx.repicked.get(i, i) in ids]
        out.append(
            {
                "id": ids[0],
                "name": group[0].get("album") or "Unknown podcast",
                "chosen": bool(chosen_as),
                "chosen_as": chosen_as,
                "chosen_tracks": sum(1 for s in group if s["id"] in tracks),
                **ctx.counts(group),
                "bytes": ctx.counts(kept_episodes(group, ctx.episodes))["bytes"],
            }
        )
    return sorted(out, key=lambda s: s["name"].casefold())


def albums(songs: list[dict], ctx: Context) -> list[dict]:
    by_album: dict[str, list[dict]] = collections.defaultdict(list)
    for s in music_only(songs):
        by_album[s.get("albumId") or s["id"]].append(s)
    tracks = {ctx.repicked.get(t, t) for t in ctx.selection["tracks"]}
    return sorted(
        (
            {
                "id": album_id,
                "name": group[0].get("album") or "Unknown Album",
                "artist": album_artist(group[0]) or "Unknown",
                "year": group[0].get("year"),
                "chosen": ctx.chosen(album_id, ctx.selection["albums"]),
                "chosen_tracks": sum(1 for s in group if s["id"] in tracks),
                **ctx.counts(group),
            }
            for album_id, group in by_album.items()
        ),
        key=lambda a: (a["artist"].casefold(), a["year"] or 0, a["name"].casefold()),
    )


def album_tracks(songs: list[dict], album_id: str, ctx: Context) -> list[dict]:
    group = [s for s in songs if (s.get("albumId") or s["id"]) == album_id]
    group.sort(key=lambda s: (int(s.get("discNumber") or 1), int(s.get("track") or 0)))
    return track_rows(group, ctx)


def show_episodes(songs: list[dict], show_id: str, ctx: Context) -> list[dict]:
    """Every episode of a podcast, newest first."""
    podcasts = [s for s in songs if s.get("section") == PODCAST]
    keys = {show_key(s) for s in podcasts if (s.get("albumId") or s["id"]) == show_id}
    return track_rows(newest_first([s for s in podcasts if show_key(s) in keys]), ctx)


def track_rows(group: list[dict], ctx: Context) -> list[dict]:
    tracks = {ctx.repicked.get(t, t) for t in ctx.selection["tracks"]}
    return [
        {
            "id": s["id"],
            "title": s.get("title") or s["id"],
            "label": song_label(s),
            "track": s.get("track"),
            "disc": s.get("discNumber"),
            "duration": s.get("duration"),
            "chosen": s["id"] in tracks,
            **ctx.counts([s]),
        }
        for s in group
    ]


def playlists(server_playlists: list[dict], plan: dict | None, ctx: Context) -> list[dict]:
    planned = {p["name"]: p for p in (plan or {}).get("playlists", [])}
    by_name = {"names": ctx.selection["names"], "patterns": []}
    out = []
    for p in server_playlists:
        name = p["name"]
        # An empty one is only listed while it's chosen, so it can be unticked.
        if not p.get("songCount") and name not in ctx.selection["names"]:
            continue
        info = planned.get(name, {})
        out.append(
            {
                "id": p["id"],
                "name": name,
                "tracks": p.get("songCount", 0),
                "duration": p.get("duration"),
                "chosen": selected(name, by_name),
                "by_pattern": not selected(name, by_name) and selected(name, ctx.selection),
                "on_card": info.get("tracks", 0) - info.get("new", 0) if info else 0,
            }
        )
    return sorted(out, key=lambda p: p["name"].casefold())
