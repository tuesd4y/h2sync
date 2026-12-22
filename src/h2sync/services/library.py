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

KINDS = ("playlists", "artists", "genres", "albums")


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
    for s in songs:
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
    for s in songs:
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


def albums(songs: list[dict], ctx: Context) -> list[dict]:
    by_album: dict[str, list[dict]] = collections.defaultdict(list)
    for s in songs:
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
    tracks = {ctx.repicked.get(t, t) for t in ctx.selection["tracks"]}
    group = [s for s in songs if (s.get("albumId") or s["id"]) == album_id]
    group.sort(key=lambda s: (int(s.get("discNumber") or 1), int(s.get("track") or 0)))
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
