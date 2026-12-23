from __future__ import annotations

import collections
import functools
import json
import os
import shutil
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable, Container
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from h2sync.services.common import (
    ARCHIVE_REL,
    CHUNK_SIZE,
    LEGACY_DIRS,
    PART_SUFFIXES,
    PER_FILE_OVERHEAD_S,
    RATE_WINDOW_S,
    ROCKBOX_DIR,
    SCROBBLE_BATCH,
    Cancelled,
    SyncError,
)
from h2sync.services.convert import kbps, planned_size, target_format
from h2sync.services.convert import request as convert_request
from h2sync.services.device import (
    album_dir,
    append_ledger,
    device_rel,
    disambiguate,
    discard,
    fold,
    link_info,
    load_manifest,
    measure_device_write,
    move_companions,
    move_file,
    prune_empty_dirs,
    read_ledger,
    readable_name,
    safe_part,
    save_last_sync,
    save_manifest,
    scan_device_audio,
    standard_path,
    volume_label,
)
from h2sync.services.formatting import fmt_bytes
from h2sync.services.scrobble import parse_playback_logs, to_utc_epoch
from h2sync.services.selection import STARRED_PLAYLIST, read_device_playlist, renamed_playlist, save_selection, selected
from h2sync.services.songs import album_artist_ids, album_label, label_key, song_genres, song_label
from h2sync.services.spoken import PODCAST, kept_episodes, music_only, show_key
from h2sync.services.subsonic import Subsonic

T = TypeVar("T")


class PlanCache:
    """What a plan reads that changing the choices doesn't change: the
    device's link, write speed and audio files, and the server's library.
    Reused while choosing music; anything that changes the card or the
    server starts a new one."""

    MAX_AGE = 15 * 60

    def __init__(self, server: str = ""):
        self.server = server
        self.created = time.monotonic()
        self.values: dict[Any, Any] = {}
        self.lock = threading.Lock()

    def usable_for(self, server: str) -> bool:
        return self.server == server and time.monotonic() - self.created < self.MAX_AGE

    def get(self, key: Any, compute: Callable[[], T], on_miss: Callable[[], None] | None = None) -> T:
        with self.lock:
            if key not in self.values:
                if on_miss:
                    on_miss()
                self.values[key] = compute()
            return self.values[key]


class Run:
    """One sync: build a plan, then (after confirmation) execute it.

    All progress lives in self.state, a JSON-able dict guarded by self.lock;
    the terminal and the window both render from it."""

    def __init__(self, cfg: dict, api: Subsonic, cache: PlanCache | None = None):
        self.cfg = cfg
        self.cache = cache or PlanCache()
        self.id = uuid.uuid4().hex  # unique per run, unlike id(), which is reused
        self.api = api
        self.device = cfg["device"]
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)
        self.cancel_event = threading.Event()
        self.listeners: list = []
        self.plan_data: dict | None = None
        self.manifest: dict | None = None
        self.device_fs: int | None = None  # the mounted card, to notice it going away
        self.library: list[dict] | None = None
        self.remove_orphans = bool(cfg.get("remove_gone"))  # also delete synced songs the server no longer has
        self.state: dict[str, Any] = {
            "version": 0,
            "phase": "planning",
            "step": "Starting",
            "error": None,
            "sync_started": False,
            "device": {"name": volume_label(self.device), "path": str(self.device)},
            "server": {"url": cfg["server"], "name": cfg.get("server_name")},
            "plan": None,
            "transfer": None,
            "result": None,
            "log": [],
        }

    # ------------------------------------------------ state plumbing

    def update(self, **values) -> None:
        with self.lock:
            for key, value in values.items():
                if isinstance(value, dict) and isinstance(self.state.get(key), dict):
                    self.state[key].update(value)
                else:
                    self.state[key] = value
            self.state["version"] += 1
            self.changed.notify_all()

    def log(self, text: str, level: str = "info") -> None:
        entry = {"t": datetime.now().strftime("%H:%M:%S"), "level": level, "text": text}
        with self.lock:
            self.state["log"].append(entry)
            del self.state["log"][:-400]
            self.state["version"] += 1
            self.changed.notify_all()
        for listener in self.listeners:
            listener(entry)

    def snapshot(self, include_plan: bool = True) -> dict:
        with self.lock:
            state = self.state if include_plan else {k: v for k, v in self.state.items() if k != "plan"}
            # File names from the card can hold bytes that aren't text.
            return json.loads(json.dumps(state, ensure_ascii=False).encode("utf-8", "replace"))

    def check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise Cancelled()
        self.check_device()

    def check_device(self) -> None:
        """Once a card is unmounted its folder is an empty one on this
        computer's own disk, where a sync must not go on writing."""
        try:
            same = os.stat(self.device).st_dev == self.device_fs
        except OSError:
            same = False
        if not same:
            raise SyncError("The player was unplugged during the sync. Plug it in again to continue.")

    # ------------------------------------------------ planning

    def cached(self, key: Any, compute: Callable[[], T], step: str | None = None) -> T:
        return self.cache.get(key, compute, (lambda: self.update(step=step)) if step else None)

    def build_plan(self) -> dict:
        cfg, device = self.cfg, self.device
        if not device.is_dir():
            raise SyncError(f"{device} is not available. Is the card or player plugged in?")
        self.device_fs = os.stat(device).st_dev
        rockbox = (device / ROCKBOX_DIR).is_dir()

        link = self.cached("link", lambda: link_info(device), "Checking the connection")
        usage = shutil.disk_usage(device)
        self.update(device={"free": usage.free, "total": usage.total, "link": link})

        write_bps = self.cached("write_bps", lambda: measure_device_write(device), "Measuring the device's write speed")
        self.update(device={"write_bps": write_bps})

        library = self.cached("library", self.api.all_songs, f"Reading the library on {self.api.host}")
        self.library = library
        by_id = {s["id"]: s for s in library}
        by_size: dict[tuple[int, str], list[dict]] = collections.defaultdict(list)
        for lib_song in library:
            if lib_song.get("size"):
                by_size[(int(lib_song["size"]), (lib_song.get("suffix") or "").lower())].append(lib_song)

        server_playlists = self.cached("playlists", self.api.playlists, "Reading playlists")
        server_names = [p["name"] for p in server_playlists]
        chosen = [p for p in server_playlists if selected(p["name"], cfg["selection"])]
        missing_names = sorted(set(cfg["selection"]["names"]) - set(server_names), key=str.casefold)
        playlist_tracks: dict[str, list[str]] = {}
        wanted: dict[str, dict] = {}
        for pl in chosen:
            entries = self.cached(("playlist", pl["id"]), functools.partial(self.api.playlist_songs, pl["id"]))
            playlist_tracks[pl["name"]] = [e["id"] for e in entries]
            for e in entries:
                wanted.setdefault(e["id"], by_id.get(e["id"], e))
        starred = None
        if cfg["selection"]["starred"]:
            starred = self.cached("starred", self.api.starred, "Reading what's starred")

        self.update(step="Scanning the device")
        manifest = load_manifest(device)
        self.manifest = manifest
        by_manifest_path = {fold(e["path"]): sid for sid, e in manifest["songs"].items()}

        # Identify every audio file on the device: manifest first, then an
        # exact size + type match against the server library.
        located: dict[str, list[tuple[str, int]]] = collections.defaultdict(list)
        unmatched_files = []
        # A synced file whose song id the server no longer has (another server,
        # or the same one after a rescan) is looked up again the same way, and
        # keeps being a synced file under its new id.
        rekey: dict[str, str] = {}  # old song id -> new song id
        on_card = self.cached("on_card", lambda: scan_device_audio(device))
        unreadable = 0
        for rel, size in on_card.items():
            if not readable_name(rel):
                unreadable += 1
                unmatched_files.append(rel)
                continue
            sid = by_manifest_path.get(fold(rel))
            if sid is not None and not size:
                continue  # emptied by an interrupted sync: copied again if it's still wanted
            if sid is None or sid not in by_id:
                # A converted file is looked up by the original it was made from.
                source = (manifest["songs"].get(sid) or {}).get("source") if sid else None
                match = (source["size"], source["suffix"]) if source else (size, rel.rsplit(".", 1)[-1].lower())
                candidates = by_size.get(match, [])
                if len(candidates) == 1 and (sid is None or candidates[0]["id"] not in manifest["songs"]):
                    if sid is not None:
                        rekey[sid] = candidates[0]["id"]
                    sid = candidates[0]["id"]
            if sid is None:
                unmatched_files.append(rel)
            else:
                located[sid].append((rel, size))

        moves: list[dict[str, Any]] = []
        duplicates: list[dict[str, Any]] = []
        adopt: dict[str, str] = {}
        layout: dict[str, dict] = {}  # song id -> where it will be after organizing
        taken: set[str] = set()
        old_id = {new: old for old, new in rekey.items()}
        for sid, copies in located.items():
            song = by_id.get(sid)
            entry = manifest["songs"].get(sid) or manifest["songs"].get(old_id.get(sid, ""))
            # A copy H2Sync did not write means you have it yourself: keep it,
            # even if a synced copy of the same song exists too.
            own_copy = any(fold(rel) not in by_manifest_path for rel, _ in copies)
            origin = "keep" if (own_copy or not entry) else entry["origin"]
            if not song:
                # Known to the manifest but gone from the server: leave it be.
                layout[sid] = {"path": copies[0][0], "size": copies[0][1], "origin": origin}
                taken.add(fold(copies[0][0]))
                continue
            suffix = copies[0][0].rsplit(".", 1)[-1] if "." in copies[0][0] else None
            target = standard_path(cfg, song, suffix) if cfg["organize"] else copies[0][0]
            if fold(target) in taken:
                target = disambiguate(target, sid)
            taken.add(fold(target))
            keep_copy = next((c for c in copies if fold(c[0]) == fold(target)), copies[0])
            if keep_copy[0] != target:
                moves.append({"id": sid, "from": keep_copy[0], "to": target, "label": song_label(song)})
            for other in copies:
                if other is not keep_copy:
                    duplicates.append({"id": sid, "path": other[0], "size": other[1], "label": song_label(song)})
            if not entry:
                adopt[sid] = keep_copy[0]
            layout[sid] = {"path": target, "size": keep_copy[1], "origin": origin}
            if entry and origin == "sync" and entry.get("format"):
                layout[sid]["format"] = entry["format"]
                layout[sid]["source"] = entry.get("source")

        # Albums are kept whole by id, so tracks added to one later come along;
        # single tracks by song id. An id the server no longer has is found
        # again through a re-identified file or by its saved name.
        sel = cfg["selection"]
        labels = {k: label_key(v) for k, v in sel.get("labels", {}).items()}
        music = music_only(library)
        album_names = {s_.get("albumId"): album_label(s_) for s_ in library}
        by_album_label = collections.defaultdict(set)
        by_song_label = collections.defaultdict(set)
        for s_ in library:
            by_album_label[label_key(album_label(s_))].add(s_.get("albumId"))
            by_song_label[label_key(song_label(s_))].add(s_["id"])
        repicked: dict[str, str] = {}

        def refind(pick: str, known: Container[Any], index: dict) -> str | None:
            if pick in known:
                return pick
            hit = rekey.get(pick)
            if not hit and pick in labels and len(index.get(labels[pick], ())) == 1:
                hit = next(iter(index[labels[pick]]))
            if hit:
                repicked[pick] = hit
            return hit

        album_hits = {a: refind(a, album_names.keys(), by_album_label) for a in sel["albums"]}
        track_hits = {t: refind(t, by_id.keys(), by_song_label) for t in sel["tracks"]}
        book_hits = {b: refind(b, album_names.keys(), by_album_label) for b in sel["books"]}
        show_hits = {s: refind(s, album_names.keys(), by_album_label) for s in sel["shows"]}
        whole = {a for a in album_hits.values() if a}
        books = {b for b in book_hits.values() if b}
        shows = {s for s in show_hits.values() if s}
        track_picks = {t for t in track_hits.values() if t}

        # An artist brings every album it is an album artist of, kept whole,
        # so albums added later come along too.
        artist_albums: dict[str, set[str]] = collections.defaultdict(set)
        artist_names: dict[str, str] = {}
        for s_ in music:
            for aid, name in album_artist_ids(s_):
                if s_.get("albumId"):
                    artist_albums[aid].add(s_["albumId"])
                artist_names.setdefault(aid, name)
        starred_artists = {a["id"] for a in (starred or {}).get("artist", [])}
        no_album_artists = bool(sel["artists"] or starred_artists) and not artist_names
        if no_album_artists:
            artist_names = {
                a["id"]: a.get("name") or "" for a in self.cached("artists", self.api.artists, "Reading artists")
            }
        by_artist_label = collections.defaultdict(set)
        for aid, name in artist_names.items():
            by_artist_label[label_key(name)].add(aid)
        artist_hits = {a: refind(a, artist_names.keys(), by_artist_label) for a in sel["artists"]}
        found_artists = sorted({a for a in artist_hits.values() if a}, key=lambda a: artist_names[a].casefold())
        if no_album_artists:
            for aid in {*found_artists, *starred_artists}:
                artist_albums[aid] = set(
                    self.cached(("artist", aid), functools.partial(self.api.artist_album_ids, aid))
                )
        artist_whole = {alb for aid in found_artists for alb in artist_albums[aid]}

        # Starred songs, albums (whole) and artists (all their albums), read
        # fresh each time, plus a playlist of the songs, newest star first.
        starred_whole: set[str] = set()
        starred_songs: list[str] = []
        starred_name = None
        if starred is not None:
            starred_whole = {a["id"] for a in starred.get("album", [])}
            starred_whole |= {alb for aid in starred_artists for alb in artist_albums.get(aid, ())}
            songs = sorted(starred.get("song", []), key=lambda e: e.get("starred") or "", reverse=True)
            starred_songs = list(dict.fromkeys(e["id"] for e in songs))
            for e in songs:
                wanted.setdefault(e["id"], by_id.get(e["id"], e))
            starred_name = STARRED_PLAYLIST if STARRED_PLAYLIST not in playlist_tracks else "Starred songs"

        # A genre brings every track tagged with it, not whole albums.
        chosen_genres = {label_key(g): g for g in sel["genres"]}
        genre_ids: dict[str, list[str]] = {g: [] for g in chosen_genres}
        for s_ in music:
            for g in song_genres(s_) & chosen_genres.keys():
                genre_ids[g].append(s_["id"])
        genre_songs = {sid for ids in genre_ids.values() for sid in ids}

        # A podcast brings its newest episodes; older ones leave as new ones come.
        show_keys = {label_key(album_names[s]) for s in shows}
        by_show: dict[str, list[dict]] = collections.defaultdict(list)
        for s_ in library:
            if s_.get("section") == PODCAST and show_key(s_) in show_keys:
                by_show[show_key(s_)].append(s_)
        episodes = {s["id"] for group in by_show.values() for s in kept_episodes(group, cfg["episodes"])}

        hits = album_hits | track_hits | artist_hits | book_hits | show_hits
        lost_picks = [sel.get("labels", {}).get(k, k) for k, v in hits.items() if not v]
        lost_picks += [chosen_genres[g] for g, ids in genre_ids.items() if not ids]
        missing_picks = len(lost_picks)
        # The names of the picks as this server has them, saved with the
        # selection so a later server change can find them again.
        pick_labels = (
            {a: album_names[a] for a in whole | books | shows}
            | {t: song_label(by_id[t]) for t in track_picks}
            | {a: artist_names[a] for a in found_artists}
        )

        # Why each chosen song is wanted; one song can have several reasons.
        pick_why: dict[str, set[str]] = collections.defaultdict(set)
        for s_ in library:
            album = s_.get("albumId")
            if album in whole:
                pick_why[s_["id"]].add("whole album chosen")
            if album in books:
                pick_why[s_["id"]].add("audiobook chosen")
            if s_["id"] in episodes:
                pick_why[s_["id"]].add("podcast chosen")
            if album in artist_whole and not s_.get("section"):
                pick_why[s_["id"]].add("artist chosen")
            if album in starred_whole:
                pick_why[s_["id"]].add("starred")
            if s_["id"] in genre_songs:
                pick_why[s_["id"]].add("genre chosen")
        for t in sorted(track_picks):
            pick_why[t].add("tracks chosen")
        for sid in starred_songs:
            pick_why[sid].add("starred")
        for sid in pick_why:
            wanted.setdefault(sid, by_id.get(sid) or wanted[sid])
        # The playlist is written like a server one, but its songs are there
        # because they're starred, not because of a playlist.
        listed_tracks = dict(playlist_tracks)
        if starred_name:
            playlist_tracks[starred_name] = starred_songs
        picked = [by_id[sid] for sid, why in pick_why.items() if why & {"whole album chosen", "tracks chosen"}]

        # A chosen playlist the server doesn't have (renamed, or another
        # server) keeps its songs and its file on the device until it's unticked.
        path_sid = {fold(rel): sid for sid, copies in located.items() for rel, _ in copies}
        kept_playlists, protected = [], set()
        for name in missing_names:
            rel = manifest["playlists"].get(name)
            ids = [path_sid[fold(r)] for r in read_device_playlist(device, rel) if fold(r) in path_sid] if rel else []
            protected.update(ids)
            kept_playlists.append(
                {"name": name, "file": rel, "ids": ids, "suggestion": renamed_playlist(name, server_names)}
            )

        # A synced song in another format than the settings ask for (converting
        # turned on or off, another bitrate) stays as it is, or with
        # convert_existing is copied again and the old file removed once the
        # new one is in place.
        downloads: list[dict[str, Any]] = []
        moving = {m["id"]: m for m in moves}
        replaced: dict[str, int] = {}
        other_format = 0
        for sid, song in wanted.items():
            fmt = target_format(song, cfg)
            replaces = None
            if sid in layout:
                have = layout[sid]
                if have["origin"] != "sync" or sid not in by_id or have.get("format") == fmt:
                    continue
                other_format += 1
                if not cfg["convert_existing"]:
                    continue
                move = moving.pop(sid, None)
                replaces = move["from"] if move else have["path"]
                replaced[sid] = have["size"]
            target = standard_path(cfg, song, "mp3" if fmt else None)
            if not (replaces and fold(target) == fold(replaces)):
                if fold(target) in taken:
                    target = disambiguate(target, sid)
                taken.add(fold(target))
            item: dict[str, Any] = {
                "id": sid,
                "path": target,
                "size": planned_size(song, fmt),
                "label": song_label(song),
            }
            if fmt:
                item["format"] = fmt
                item["source"] = {"size": int(song.get("size") or 0), "suffix": (song.get("suffix") or "").lower()}
            if replaces:
                item["replaces"] = replaces
            downloads.append(item)
        moves = [m for m in moves if m["id"] in moving]
        staying_sizes = {sid: e["size"] for sid, e in layout.items() if sid not in replaced}

        deletions: list[dict[str, Any]] = [
            {"id": sid, "path": e["path"], "size": e["size"], "label": song_label(by_id[sid])}
            for sid, e in layout.items()
            if e["origin"] == "sync" and sid not in wanted and sid in by_id and sid not in protected
        ]
        # Synced songs the server doesn't have at all stay unless you ask
        # for them to go: the server may only be missing them for now.
        orphans = [
            {"id": sid, "path": e["path"], "size": e["size"], "label": Path(e["path"]).stem}
            for sid, e in layout.items()
            if e["origin"] == "sync" and sid not in by_id and sid not in protected
        ]

        covers = []
        if cfg["covers"]:
            seen_dirs = set()
            for sid in list(wanted) + list(layout):
                cover_song = by_id.get(sid)
                if not cover_song or not cover_song.get("coverArt"):
                    continue
                d = album_dir(cfg, cover_song)
                if d in seen_dirs:
                    continue
                seen_dirs.add(d)
                if not any(
                    (device / d / name).exists() for name in ("cover.jpg", "folder.jpg", "cover.png", "folder.png")
                ):
                    covers.append({"dir": d, "cover": cover_song["coverArt"]})

        playlists = [
            {
                "name": name,
                "file": f"{cfg['playlist_dir']}/{safe_part(name, 'playlist')}.m3u8",
                "tracks": len(ids),
                "new": sum(1 for i in ids if i not in layout),
            }
            for name, ids in playlist_tracks.items()
        ]
        stale_playlists = [
            {"name": n, "file": f}
            for n, f in manifest["playlists"].items()
            if n not in playlist_tracks and n not in missing_names
        ]
        by_album: dict[str, list[dict]] = collections.defaultdict(list)
        for song in picked:
            by_album[song.get("albumId") or song["id"]].append(song)
        albums: list[dict[str, Any]] = sorted(
            (
                {
                    "name": album_label(songs[0]),
                    "whole": songs[0].get("albumId") in whole,
                    "tracks": len(songs),
                    "new": sum(1 for s in songs if s["id"] not in layout),
                }
                for songs in by_album.values()
            ),
            key=lambda a: a["name"].lower(),
        )

        def pick_summary(name: str, ids) -> dict:
            songs = [by_id[i] for i in ids]
            return {
                "name": name,
                "albums": len({s.get("albumId") for s in songs}),
                "tracks": len(songs),
                "new": sum(1 for s in songs if s["id"] not in layout),
                "bytes": sum(staying_sizes.get(s["id"]) or planned_size(s, target_format(s, cfg)) for s in songs),
            }

        artists = [
            pick_summary(artist_names[a], [s["id"] for s in music if s.get("albumId") in artist_albums[a]])
            for a in found_artists
        ]
        genres = [pick_summary(name, genre_ids[g]) for g, name in chosen_genres.items()]
        starred_plan = None
        if starred is not None:
            ids = [sid for sid, why in pick_why.items() if "starred" in why and sid in by_id]
            starred_plan = {
                **pick_summary("Starred", ids),
                "songs": len(starred_songs),
                "albums": len(starred.get("album", [])),
                "artists": len(starred_artists),
                "playlist": starred_name,
            }

        # Plays from the playback log. Paths may be from before this run's
        # moves, so every old and new path maps to its song.
        log_files, entries = parse_playback_logs(device) if cfg["scrobble"] else ([], [])
        path_to_id = {fold(k): rekey.get(v, v) for k, v in manifest["history"].items()}
        path_to_id.update({fold(e["path"]): rekey.get(sid, sid) for sid, e in manifest["songs"].items()})
        for sid, copies in located.items():
            for rel, _ in copies:
                path_to_id[fold(rel)] = sid
        ledger = read_ledger(device)
        scrobbles, skipped_short, skipped_spoken, already, unknown = [], 0, 0, 0, []
        for ts, elapsed_ms, length_ms, raw in entries:
            if length_ms <= 0 or (
                elapsed_ms < length_ms * cfg["min_play_fraction"] and elapsed_ms < cfg["min_play_seconds"] * 1000
            ):
                skipped_short += 1
                continue
            rel = device_rel(raw)
            key = f"{ts}\t{rel}"
            if key in ledger:
                already += 1
                continue
            sid = path_to_id.get(fold(rel))
            if not sid or sid not in by_id:
                unknown.append(rel)
                continue
            if by_id[sid].get("section"):
                skipped_spoken += 1
                continue
            utc = to_utc_epoch(ts, cfg["device_clock"])
            scrobbles.append(
                {
                    "id": sid,
                    "ms": utc * 1000,
                    "key": key,
                    "when": datetime.fromtimestamp(utc).strftime("%a %d %b %H:%M"),
                    "label": song_label(by_id.get(sid, {"id": sid})),
                }
            )

        device_albums = self._device_albums(
            library, by_id, wanted, layout, downloads, deletions, listed_tracks, pick_why, unmatched_files
        )

        download_bytes = sum(d["size"] for d in downloads)
        replaced_bytes = sum(replaced.values())
        freed = sum(d["size"] for d in deletions) + sum(d["size"] for d in duplicates) + replaced_bytes
        estimate = (download_bytes / write_bps + len(downloads) * PER_FILE_OVERHEAD_S) if write_bps else None
        capacity = self._capacity(
            usage, layout, on_card, unmatched_files, download_bytes, deletions, duplicates, replaced_bytes
        )

        self.plan_data = {
            "wanted": wanted,
            "playlist_tracks": playlist_tracks,
            "moves": moves,
            "duplicates": duplicates,
            "adopt": adopt,
            "layout": layout,
            "downloads": downloads,
            "deletions": deletions,
            "covers": covers,
            "playlists": playlists,
            "stale_playlists": stale_playlists,
            "scrobbles": scrobbles,
            "log_files": [str(p) for p in log_files],
            "rekey": rekey,
            "orphans": orphans,
            "kept_playlists": kept_playlists,
            "repicked": repicked,
            "pick_labels": pick_labels,
            "pick_why": {sid: sorted(why) for sid, why in pick_why.items()},
            "listed_tracks": listed_tracks,
            "convert": {"convert": cfg.get("convert"), "convert_bitrate": cfg.get("convert_bitrate")},
            "staying_sizes": staying_sizes,
            "episodes": cfg["episodes"],
        }
        synced = sum(1 for e in layout.values() if e["origin"] == "sync")
        plan = {
            "rockbox": rockbox,
            "library_songs": len(library),
            "selection": cfg["selection"],
            "playlists": playlists,
            "albums": albums,
            "artists": artists,
            "genres": genres,
            "starred": starred_plan,
            "device_albums": device_albums,
            "missing_picks": missing_picks,
            "lost_picks": lost_picks,
            "repicked": len(repicked),
            "stale_playlists": stale_playlists,
            "missing_playlists": [
                {
                    "name": k["name"],
                    "on_device": bool(k["file"]),
                    "tracks": len(k["ids"]),
                    "suggestion": k["suggestion"],
                }
                for k in kept_playlists
            ],
            "inherited": sel.get("inherited"),
            "reidentified": len(rekey),
            "orphans": len(orphans),
            "orphan_bytes": sum(o["size"] for o in orphans),
            "orphan_items": [{"label": o["label"], "path": o["path"], "size": o["size"]} for o in orphans[:500]],
            "tracks_total": len(wanted),
            "on_device": sum(1 for sid in wanted if sid in layout),
            "downloads": len(downloads),
            "download_bytes": download_bytes,
            "download_items": [
                {"label": d["label"], "size": d["size"], "convert": "format" in d, "replaces": "replaces" in d}
                for d in downloads[:500]
            ],
            "convert": {
                "enabled": bool(cfg.get("convert")),
                "kbps": kbps(fmt) if (fmt := target_format({"suffix": "flac"}, cfg)) else None,
                "songs": sum(1 for d in downloads if "format" in d),
                "replacing": len(replaced),
                "other_format": other_format,
            },
            "estimate_s": estimate,
            "moves": len(moves),
            "move_items": [{"from": m["from"], "to": m["to"]} for m in moves[:500]],
            "kept_files": sum(1 for e in layout.values() if e["origin"] == "keep"),
            "synced_files": synced,
            # A sync that would clear out much of the device asks first.
            "big_removal": len(deletions) >= 50 and len(deletions) >= 0.3 * max(synced, 1),
            "duplicates": len(duplicates),
            "duplicate_items": [{"path": d["path"], "size": d["size"]} for d in duplicates[:300]],
            "deletions": len(deletions),
            "deletion_items": [{"label": d["label"], "size": d["size"]} for d in deletions[:500]],
            "covers": len(covers),
            "unreadable_names": unreadable,
            "unmatched_files": len(unmatched_files),
            "unmatched_items": sorted(unmatched_files)[:500],
            "scrobbles": {
                "pending": len(scrobbles),
                "already": already,
                "short": skipped_short,
                "spoken": skipped_spoken,
                "unknown": len(unknown),
                "logging": bool(log_files),
                "enabled": bool(cfg["scrobble"]),
                "items": [{"when": s["when"], "label": s["label"]} for s in scrobbles[:300]],
                "unknown_items": sorted(set(unknown))[:100],
            },
            "fits": download_bytes < usage.free + freed - 50 * 1000 * 1000,
            "capacity": capacity,
            "nothing_to_do": not (
                scrobbles
                or moves
                or downloads
                or deletions
                or duplicates
                or covers
                or stale_playlists
                or rekey
                or repicked
            )
            and all((device / p["file"]).exists() for p in playlists),
        }
        self.update(plan=plan, phase="ready", step="Ready")
        return plan

    @staticmethod
    def _capacity(
        usage, layout, on_card, unmatched_files, download_bytes, deletions, duplicates, replaced_bytes=0
    ) -> dict[str, Any]:
        """The card's space: synced music, your own files (kept or not on the
        server), everything else, and free; now and after this sync."""
        music = sum(e["size"] for e in layout.values() if e["origin"] == "sync")
        own = sum(e["size"] for e in layout.values() if e["origin"] != "sync")
        own += sum(on_card.get(rel, 0) for rel in unmatched_files)
        used = usage.total - usage.free
        dup_music = sum(d["size"] for d in duplicates if layout.get(d["id"], {}).get("origin") == "sync")
        dup_own = sum(d["size"] for d in duplicates) - dup_music
        removed = sum(d["size"] for d in deletions) + replaced_bytes
        music_after = music + download_bytes - removed - dup_music
        own_after = own - dup_own
        return {
            "total": usage.total,
            "free": usage.free,
            "music": music,
            "own": own,
            "other": max(used - music - own, 0),
            "after": {
                "music": music_after,
                "own": own_after,
                "free": usage.free - download_bytes + removed + dup_music + dup_own,
            },
        }

    def _device_albums(
        self, library, by_id, wanted, layout, downloads, deletions, playlist_tracks, pick_why, unmatched_files
    ) -> list[dict]:
        """Every album on the device, now and after this sync, and why it is there.
        Files the server doesn't have are grouped by their folder.

        One album can have several ids on the server (a tool that builds
        playlists may keep its own copies in a library of their own), so
        albums are grouped by artist, title and year, and the fullest copy
        gives the track count."""

        def name_of(song) -> str:
            return album_label(song) + (f" ({song['year']})" if song.get("year") else "")

        def group_of(song) -> str:
            return unicodedata.normalize("NFKC", name_of(song)).casefold()

        titles: dict[str, set[str]] = collections.defaultdict(set)
        for s in library:
            titles[group_of(s)].add(unicodedata.normalize("NFKC", s.get("title") or s["id"]).casefold())
        album_size = {g: len(t) for g, t in titles.items()}
        coming = {d["id"] for d in downloads}
        going = {d["id"] for d in deletions}
        in_playlists = {sid for ids in playlist_tracks.values() for sid in ids}
        groups: dict[str, dict] = {}
        for sid in set(layout) | coming:
            song = by_id.get(sid) or wanted.get(sid)
            if not song:
                continue
            key = group_of(song)
            g = groups.setdefault(key, {"song": song, "on": 0, "after": 0, "why": set()})
            if sid in layout:
                g["on"] += 1
                if layout[sid]["origin"] == "keep":
                    g["why"].add("your own files")
            if sid in coming or (sid in layout and sid not in going):
                g["after"] += 1
            if sid in in_playlists:
                g["why"].add("playlists")
            g["why"] |= pick_why.get(sid, set())
        order = [
            "whole album chosen",
            "audiobook chosen",
            "podcast chosen",
            "artist chosen",
            "starred",
            "genre chosen",
            "tracks chosen",
            "playlists",
            "your own files",
        ]
        rows = []
        for key, g in groups.items():
            rows.append(
                {
                    "name": name_of(g["song"]),
                    "on": g["on"],
                    "after": g["after"],
                    "total": album_size.get(key) or g["after"] or g["on"],
                    "why": ", ".join(w for w in order if w in g["why"]),
                    "on_server": True,
                }
            )
        folders = collections.Counter(rel.rsplit("/", 1)[0] if "/" in rel else "/" for rel in unmatched_files)
        for folder, n in folders.items():
            rows.append(
                {
                    "name": folder,
                    "on": n,
                    "after": n,
                    "total": None,
                    "why": "not on the server (left as is)",
                    "on_server": False,
                }
            )
        return sorted(rows, key=lambda r: (not r["on_server"], r["name"].casefold()))

    # ------------------------------------------------ execution

    def execute(self) -> None:
        p, manifest = self.plan_data, self.manifest
        assert p is not None and manifest is not None
        result: dict[str, Any] = {
            "scrobbled": 0,
            "moved": 0,
            "downloaded": 0,
            "downloaded_bytes": 0,
            "failed": 0,
            "covers": 0,
            "playlists": 0,
            "deleted": 0,
            "cancelled": False,
        }
        started = time.monotonic()
        self.update(sync_started=True)
        self.check_device()
        try:
            self._scrobbles(p, result)
            self._organize(p, manifest, result)
            self._transfer(p, manifest, result)
            self._covers(p, result)
        except Cancelled:
            result["cancelled"] = True
            self.log("Cancelled. Finished files are kept; the next sync continues from here.", "warn")
        self.check_device()
        # Playlists are written even after a cancel, with the tracks that made it.
        self._playlists(p, manifest, result)
        if not result["cancelled"]:
            self._cleanup(p, manifest, result)
        save_manifest(self.device, manifest)
        result["elapsed_s"] = time.monotonic() - started
        try:
            save_last_sync(
                self.device,
                {
                    "at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "server": self.cfg["server"],
                    **{k: result[k] for k in ("scrobbled", "downloaded", "downloaded_bytes", "deleted", "failed")},
                    "cancelled": result["cancelled"],
                    "elapsed_s": round(result["elapsed_s"], 1),
                },
            )
        except OSError as exc:
            self.log(f"Couldn't save the sync record: {exc}", "warn")
        self.update(
            result=result,
            phase="cancelled" if result["cancelled"] else "done",
            step="Cancelled" if result["cancelled"] else "Finished",
        )

    def _scrobbles(self, p: dict, result: dict) -> None:
        self.update(phase="scrobbles", step=f"Submitting plays to {self.api.host}")
        pending = p["scrobbles"]
        for i in range(0, len(pending), SCROBBLE_BATCH):
            batch = pending[i : i + SCROBBLE_BATCH]
            self.api.scrobble([(s["id"], s["ms"]) for s in batch])
            append_ledger(self.device, [s["key"] for s in batch])
            result["scrobbled"] += len(batch)
        if pending:
            self.log(f"Submitted {len(pending)} plays to {self.api.host}", "ok")
        # Every log entry is now submitted, already sent, or not scrobblable, so
        # the logs can leave the device; Rockbox starts a new one.
        if p["log_files"]:
            archive = self.device / ARCHIVE_REL
            archive.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            for f in map(Path, p["log_files"]):
                if f.exists():
                    shutil.move(str(f), archive / f"{f.stem}-{stamp}.log")

    def _organize(self, p: dict, manifest: dict, result: dict) -> None:
        for old, new in p["rekey"].items():
            if old in manifest["songs"]:
                manifest["songs"][new] = manifest["songs"].pop(old)
        if p["rekey"]:
            manifest["history"] = {k: p["rekey"].get(v, v) for k, v in manifest["history"].items()}
            self.log(f"Matched {len(p['rekey'])} synced files to the server's new song ids", "ok")
        sel = self.cfg["selection"]
        labels = p["pick_labels"]
        if p["repicked"] or sel.get("inherited") or any(sel.get("labels", {}).get(k) != v for k, v in labels.items()):
            ids = p["repicked"]
            save_selection(
                self.device,
                {"user": self.cfg["user"], "url": self.cfg["server"]},
                labels={**{ids.get(k, k): v for k, v in sel.get("labels", {}).items()}, **labels},
                albums=[ids.get(a, a) for a in sel["albums"]],
                tracks=[ids.get(t, t) for t in sel["tracks"]],
                artists=[ids.get(a, a) for a in sel["artists"]],
                books=[ids.get(b, b) for b in sel["books"]],
                shows=[ids.get(s, s) for s in sel["shows"]],
            )
        for sid, rel in p["adopt"].items():
            manifest["songs"][sid] = {**p["layout"][sid], "path": rel}
            manifest["history"][rel] = sid
        for sid, e in p["layout"].items():
            if sid in manifest["songs"]:
                manifest["songs"][sid]["origin"] = e["origin"]
        moves = p["moves"]
        if not moves:
            save_manifest(self.device, manifest)
            return
        self.update(phase="organize", step=f"Moving {len(moves)} files into the standard layout")
        targets_by_source: dict[str, set[str]] = collections.defaultdict(set)
        for i, m in enumerate(moves, 1):
            self.check_cancel()
            try:
                move_file(self.device / m["from"], self.device / m["to"])
            except OSError as exc:
                self.log(f"Could not move {m['from']}: {exc}", "error")
                continue
            manifest["songs"][m["id"]]["path"] = m["to"]
            manifest["history"][m["from"]] = m["id"]
            manifest["history"][m["to"]] = m["id"]
            targets_by_source[str(Path(m["from"]).parent)].add(str(Path(m["to"]).parent))
            result["moved"] += 1
            if i % 25 == 0 or i == len(moves):
                self.update(
                    step=f"Moved {i} of {len(moves)} files into the standard layout",
                    organize={"done": i, "total": len(moves)},
                )
                save_manifest(self.device, manifest)
        # Album art and cue sheets follow their tracks when a folder moved as a whole.
        for src_dir, targets in targets_by_source.items():
            if len(targets) == 1:
                move_companions(self.device / src_dir, self.device / next(iter(targets)))
        self.log(f"Moved {result['moved']} files into /{self.cfg['music_dir']}", "ok")
        save_manifest(self.device, manifest)

    def _transfer(self, p: dict, manifest: dict, result: dict) -> None:
        downloads = p["downloads"]
        if not downloads:
            return
        self.update(phase="transfer", step=f"Copying {len(downloads)} tracks")
        self._sweep_parts()
        t: dict[str, Any] = {
            "files_total": len(downloads),
            "files_done": 0,
            "failed": 0,
            "bytes_total": sum(d["size"] for d in downloads) or 1,
            "bytes_done": 0,
            "rate": 0.0,
            "eta_s": None,
            "elapsed_s": 0.0,
            "net_bps": None,
            "write_bps": None,
            "bottleneck": None,
            "current": None,
        }
        start = time.monotonic()
        samples = collections.deque([(start, 0)])
        timing = {"read": 0.0, "write": 0.0, "bytes": 0}
        last_push = [0.0]

        def push(force=False):
            now = time.monotonic()
            if not force and now - last_push[0] < 0.25:
                return
            last_push[0] = now
            while len(samples) > 2 and samples[1][0] < now - RATE_WINDOW_S:
                samples.popleft()
            (t0, b0), (t1, b1) = samples[0], samples[-1]
            if t1 - t0 > 0.5:
                t["rate"] = (b1 - b0) / (t1 - t0)
            t["elapsed_s"] = now - start
            # The window spans file boundaries, so per-file overhead is in the rate.
            t["eta_s"] = (t["bytes_total"] - t["bytes_done"]) / t["rate"] if t["rate"] > 0 else None
            if timing["read"] > 0.2:
                t["net_bps"] = timing["bytes"] / timing["read"]
            if timing["write"] > 0.2:
                t["write_bps"] = timing["bytes"] / timing["write"]
            # Writes too fast to time meaningfully fall back to the planning speed test.
            write = t["write_bps"] or self.state["device"].get("write_bps")
            if t["net_bps"] and write:
                t["bottleneck"] = "device" if write < t["net_bps"] else "network"
            self.update(transfer=dict(t, current=dict(t["current"]) if t["current"] else None))

        for d in downloads:
            self.check_cancel()
            dest = self.device / d["path"]
            tmp = dest.with_name(dest.name + PART_SUFFIXES[0])
            t["current"] = {"label": d["label"], "path": d["path"], "size": d["size"], "done": 0}
            push(force=True)
            got = 0
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                endpoint, params = convert_request(d["id"], d.get("format"))
                with self.api.open_stream(endpoint, params) as resp, tmp.open("wb") as fh:
                    if d.get("format") and resp.content_type != "audio/mpeg":
                        sent = resp.content_type or "a file"
                        raise SyncError(f"Navidrome sent {sent} instead of an MP3; check its mp3 transcoding")
                    while True:
                        if self.cancel_event.is_set():
                            raise Cancelled()
                        r0 = time.monotonic()
                        chunk = resp.read(CHUNK_SIZE)
                        r1 = time.monotonic()
                        if not chunk:
                            break
                        fh.write(chunk)
                        w1 = time.monotonic()
                        timing["read"] += r1 - r0
                        timing["write"] += w1 - r1
                        timing["bytes"] += len(chunk)
                        got += len(chunk)
                        t["bytes_done"] += len(chunk)
                        t["current"]["done"] = got
                        samples.append((w1, t["bytes_done"]))
                        push()
                    # Count the flush to the card as write time: the page cache
                    # otherwise hides how slow the device really is.
                    f0 = time.monotonic()
                    fh.flush()
                    os.fsync(fh.fileno())
                    timing["write"] += time.monotonic() - f0
                tmp.replace(dest)
            except Cancelled:
                discard(tmp)
                t["bytes_done"] -= got
                t["current"] = None
                push(force=True)
                raise
            except (SyncError, OSError) as exc:
                discard(tmp)
                t["bytes_done"] -= got
                t["bytes_total"] = max(t["bytes_total"] - d["size"], t["bytes_done"], 1)
                t["failed"] += 1
                result["failed"] += 1
                self.log(f"Failed: {d['label']} ({exc})", "error")
                continue
            # Planned sizes come from Navidrome; correct the total to what arrived.
            t["bytes_total"] = max(t["bytes_total"] + got - d["size"], t["bytes_done"], 1)
            t["files_done"] += 1
            result["downloaded"] += 1
            result["downloaded_bytes"] += got
            entry = {"path": d["path"], "size": got, "origin": "sync"}
            if d.get("format"):
                entry |= {"format": d["format"], "source": d["source"]}
            manifest["songs"][d["id"]] = entry
            manifest["history"][d["path"]] = d["id"]
            if d.get("replaces") and fold(d["replaces"]) != fold(d["path"]):
                discard(self.device / d["replaces"])
            save_manifest(self.device, manifest)
            how = f"Converted to MP3 {kbps(d['format'])} kbps" if d.get("format") else "Copied"
            self.log(f"{how}: {d['label']} · {fmt_bytes(got)}", "ok")
            push(force=True)
        t["current"] = None
        push(force=True)

    def _roots(self) -> set[str]:
        return {self.cfg[k] for k in ("music_dir", "books_dir", "podcasts_dir")}

    def _sweep_parts(self) -> None:
        """Remove partial files a killed run left behind."""
        for rel in (*self._roots(), *LEGACY_DIRS):
            root = self.device / rel
            if root.is_dir():
                for f in root.rglob("*"):
                    if f.name.endswith(PART_SUFFIXES):
                        discard(f)

    def _covers(self, p: dict, result: dict) -> None:
        if not p["covers"]:
            return
        self.update(phase="covers", step="Adding album covers")
        for c in p["covers"]:
            self.check_cancel()
            target_dir = self.device / c["dir"]
            if not target_dir.is_dir():
                continue  # album not on the device, e.g. its download failed
            try:
                with self.api.open_stream("getCoverArt", [("id", c["cover"]), ("size", "500")]) as resp:
                    data = resp.read()
            except (SyncError, OSError):
                continue
            if data[:3] == b"\xff\xd8\xff":  # Rockbox shows JPEG album art
                (target_dir / "cover.jpg").write_bytes(data)
                result["covers"] += 1
        if result["covers"]:
            self.log(f"Added {result['covers']} album covers", "ok")

    def _playlists(self, p: dict, manifest: dict, result: dict) -> None:
        # A kept playlist (chosen, but not on the server) follows its files
        # if they moved.
        for kp in p["kept_playlists"]:
            if not kp["file"] or not (self.device / kp["file"]).exists():
                continue
            lines = ["#EXTM3U"] + [
                "/" + manifest["songs"][sid]["path"] for sid in kp["ids"] if sid in manifest["songs"]
            ]
            (self.device / kp["file"]).write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        if not p["playlists"]:
            return
        self.update(phase="playlists", step="Writing playlists")
        (self.device / self.cfg["playlist_dir"]).mkdir(parents=True, exist_ok=True)
        for pl in p["playlists"]:
            lines, present = ["#EXTM3U"], 0
            for sid in p["playlist_tracks"][pl["name"]]:
                entry = manifest["songs"].get(sid)
                if not entry or not os.path.exists(self.device / entry["path"]):
                    continue
                song = p["wanted"].get(sid, {})
                lines.append(f"#EXTINF:{int(song.get('duration') or -1)},{song_label(song)}")
                lines.append("/" + entry["path"])
                present += 1
            (self.device / pl["file"]).write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            manifest["playlists"][pl["name"]] = pl["file"]
            result["playlists"] += 1
            missing = pl["tracks"] - present
            self.log(
                f"Wrote {pl['file']} · {present} tracks" + (f" ({missing} missing)" if missing else ""),
                "warn" if missing else "ok",
            )

    def _cleanup(self, p: dict, manifest: dict, result: dict) -> None:
        self.update(phase="cleanup", step="Cleaning up")
        for s in p["stale_playlists"]:
            (self.device / s["file"]).unlink(missing_ok=True)
            manifest["playlists"].pop(s["name"], None)
            self.log(f"Removed playlist {s['file']}", "ok")
        for d in p["deletions"] + (p["orphans"] if self.remove_orphans else []):
            if not discard(self.device / d["path"]):
                self.log(f"Could not delete {d['path']}", "error")
                continue
            manifest["songs"].pop(d["id"], None)
            result["deleted"] += 1
        for d in p["duplicates"]:
            keep = manifest["songs"].get(d["id"])
            # Only remove a duplicate once the copy being kept is confirmed in place.
            if keep and fold(keep["path"]) != fold(d["path"]) and os.path.exists(self.device / keep["path"]):
                dup = self.device / d["path"]
                if not discard(dup):
                    self.log(f"Could not delete {d['path']}", "error")
                    continue
                result["deleted"] += 1
                move_companions(dup.parent, (self.device / keep["path"]).parent)
        if result["deleted"]:
            self.log(f"Deleted {result['deleted']} files no longer needed", "ok")
        roots = {*self._roots(), *LEGACY_DIRS}
        roots |= {Path(m["from"]).parts[0] for m in p["moves"] if len(Path(m["from"]).parts) > 1}
        prune_empty_dirs(self.device, roots, keep={self.cfg["music_dir"]})


def start_execution(run: Run) -> threading.Thread:
    def target():
        try:
            run.execute()
        except Exception as exc:
            run.update(error=str(exc), phase="error", step="Failed")
            run.log(f"Error: {exc}", "error")

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


def plan_worker(run: Run) -> None:
    try:
        run.build_plan()
    except Exception as exc:
        run.update(error=str(exc), phase="error", step="Failed")
