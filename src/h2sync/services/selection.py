from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import re
import unicodedata
import uuid
from pathlib import Path
from typing import Any

from h2sync.services.common import DEVICE_DEFAULTS, DEVICE_SETTINGS_REL, SyncError, read_json, write_json
from h2sync.services.servers import server_key
from h2sync.services.songs import album_label, label_key
from h2sync.services.subsonic import Subsonic


def load_device_settings(device: Path) -> dict:
    return {**json.loads(json.dumps(DEVICE_DEFAULTS)), **read_json(device / DEVICE_SETTINGS_REL, {})}


def player_identity(device: Path, default_name: str) -> dict[str, str]:
    """The card's stable id and name, created the first time H2Sync sees it.
    A card that can't be written to gets an id from its path instead."""
    ds = load_device_settings(device)
    if not ds.get("player_id"):
        ds["player_id"] = uuid.uuid4().hex
        ds["player_name"] = ds.get("player_name") or default_name
        try:
            save_device_settings(device, ds)
        except OSError:
            return {"id": hashlib.sha1(str(device).encode()).hexdigest()[:32], "name": default_name}
    return {"id": ds["player_id"], "name": ds.get("player_name") or default_name}


def save_device_settings(device: Path, data: dict) -> None:
    write_json(device / DEVICE_SETTINGS_REL, data, durable=True)


SELECTION_KEYS = ("names", "patterns", "albums", "tracks", "artists", "genres", "books", "shows")
LABELLED_KEYS = ("albums", "tracks", "artists", "books", "shows")
STARRED_PLAYLIST = "Starred"


def playlist_selection(device_settings: dict, server: dict) -> dict:
    """What this device keeps from this server: playlists by name or name
    pattern, whole albums by id, single tracks by song id, every album of an
    artist by artist id, every track of a genre by genre name, and, with
    "starred", everything starred on the server.

    A server the device has no choices for yet (a new address, or a new
    server) starts from the choices saved last, marked with "inherited", so
    the device keeps what it has until they're reviewed."""
    stored = device_settings["playlists"]
    sel, inherited = stored.get(server_key(server)), None
    if sel is None and stored:
        inherited = device_settings.get("last_server")
        if inherited not in stored:
            inherited = next(reversed(stored))
        sel = stored[inherited]
    sel = sel or {}
    out: dict[str, Any] = {k: list(sel.get(k, [])) for k in SELECTION_KEYS}
    out["starred"] = bool(sel.get("starred"))
    out["labels"] = dict(sel.get("labels", {}))
    out["inherited"] = inherited
    return out


def save_selection(device: Path, server: dict, labels: dict | None = None, **changes) -> None:
    """Updates part of the selection; the parts not given are kept. labels
    names chosen albums and tracks, so they can be found again by name when
    the server gives them new ids."""
    ds = load_device_settings(device)
    sel = playlist_selection(ds, server)
    for k, v in changes.items():
        if k == "starred":
            sel[k] = bool(v)
        else:
            sel[k] = list(v) if k == "patterns" else unique_genres(v) if k == "genres" else sorted(set(v))
    keep = {i for k in LABELLED_KEYS for i in sel[k]}
    sel["labels"] = {k: v for k, v in {**sel["labels"], **(labels or {})}.items() if k in keep}
    sel.pop("inherited", None)
    ds["playlists"][server_key(server)] = sel
    ds["last_server"] = server_key(server)
    save_device_settings(device, ds)


def unique_genres(names) -> list[str]:
    """Genre names in the order given, without repeats in another spelling."""
    seen, out = set(), []
    for name in names:
        name = " ".join(str(name).split())
        if name and label_key(name) not in seen:
            seen.add(label_key(name))
            out.append(name)
    return out


def nothing_selected(selection: dict) -> bool:
    return not (selection.get("starred") or any(selection.get(k) for k in SELECTION_KEYS))


def selected(name: str, selection: dict) -> bool:
    return name in selection["names"] or any(fnmatch.fnmatchcase(name, p) for p in selection["patterns"])


PLAYLIST_PREFIX = re.compile(r"^[^-·:]{1,40}?\s+[-·:]\s+")


def playlist_core(name: str) -> str:
    """A playlist name without an owner prefix such as "alice - " or
    "Cassette · ", for spotting the same playlist under another server's name."""
    folded = unicodedata.normalize("NFKC", name).casefold().strip()
    return PLAYLIST_PREFIX.sub("", folded, count=1)


def renamed_playlist(name: str, server_names: list[str]) -> str | None:
    """The one server playlist that looks like `name` under another prefix."""
    core = playlist_core(name)
    hits = [n for n in server_names if n != name and playlist_core(n) == core]
    return hits[0] if len(hits) == 1 else None


def read_device_playlist(device: Path, rel: str) -> list[str]:
    """Paths (device-relative) listed in one of H2Sync's .m3u8 files."""
    try:
        text = (device / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [line.strip().lstrip("/") for line in text.splitlines() if line.strip() and not line.startswith("#")]


def make_cfg(device: Path, server: dict) -> dict:
    ds = load_device_settings(device)
    if ds["device_clock"] not in ("local", "utc"):
        raise SyncError(f"{DEVICE_SETTINGS_REL}: device_clock must be 'local' or 'utc'")
    return {
        **ds,
        "device": device,
        "server": server["url"],
        "server_name": server["name"],
        "user": server["user"],
        "selection": playlist_selection(ds, server),
    }


PICK_KINDS = ("artist", "genre", "album", "playlist")
PICK_KEYS = {"artist": "artists", "genre": "genres", "album": "albums", "playlist": "names"}


def find_named(query: str, candidates: dict[str, str], kind: str) -> str:
    """The one candidate key whose name matches query, ignoring case, spaces,
    dashes and quotes. Fails with the closest names when there's none or several."""
    key = label_key(query)
    hits = [k for k, name in candidates.items() if label_key(name) == key]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise SyncError(f"several {kind}s are called “{query}”: pick one by its exact name in the window")
    close = difflib.get_close_matches(query, sorted(set(candidates.values())), n=5, cutoff=0.6)
    hint = f" Did you mean: {', '.join(f'“{c}”' for c in close)}?" if close else ""
    raise SyncError(f"no {kind} called “{query}” on the server.{hint}")


def change_picks(
    device: Path, server: dict, api: Subsonic, wanted: dict[str, list[str]], add: bool, starred: bool = False
) -> int:
    """Adds (pick) or removes (unpick) choices given by name. Unpicking looks
    at what's chosen first, so a choice the server no longer has can go too."""
    sel = playlist_selection(load_device_settings(device), server)
    labels = sel["labels"]
    changes: dict[str, Any] = {PICK_KEYS[k]: list(sel[PICK_KEYS[k]]) for k in wanted}
    new_labels: dict[str, str] = {}
    for kind, names in wanted.items():
        key = PICK_KEYS[kind]
        if add:
            if kind == "artist":
                candidates = {a["id"]: a.get("name") or "" for a in api.artists()}
            elif kind == "genre":
                candidates = {g["value"]: g["value"] for g in api.genres()}
            elif kind == "album":
                candidates = {s["albumId"]: album_label(s) for s in api.all_songs() if s.get("albumId")}
            else:
                candidates = {p["name"]: p["name"] for p in api.playlists()}
        else:
            candidates = {i: labels.get(i, i) for i in sel[key]}
        for name in names:
            hit = find_named(name, candidates, kind)
            if add:
                changes[key].append(hit)
                if key in LABELLED_KEYS:
                    new_labels[hit] = candidates[hit]
            elif hit in changes[key]:
                changes[key].remove(hit)
            print(f"{'+' if add else '-'} {kind} {candidates[hit]}")
    if starred:
        changes["starred"] = add
        print(f"{'+' if add else '-'} starred (songs, albums and artists, with a {STARRED_PLAYLIST} playlist)")
    save_selection(device, server, labels=new_labels, **changes)
    print(f"Saved for {device}. Run 'plan' to see what changes on the device.")
    return 0
