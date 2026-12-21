from __future__ import annotations

import unicodedata


def song_label(song: dict) -> str:
    return f"{song.get('artist') or 'Unknown'} - {song.get('title') or song.get('id')}"


def album_label(song: dict) -> str:
    return f"{album_artist(song) or 'Unknown'} - {song.get('album') or 'Unknown Album'}"


# Servers spell the same name with different dashes and quotes
# ("Spider‐Man" against "Spider-Man", "She’s" against "She's").
LABEL_CHARS = str.maketrans(
    {c: "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"}
    | {c: "'" for c in "\u2018\u2019\u201a\u201b\u2032"}
    | {c: '"' for c in "\u201c\u201d\u201e\u201f\u2033"}
)


def label_key(label: str) -> str:
    """A saved album or track name folded for finding it again on a server."""
    folded = unicodedata.normalize("NFKC", label).translate(LABEL_CHARS).casefold()
    return " ".join(folded.split())


def album_order(song: dict) -> tuple:
    return (int(song.get("discNumber") or 1), int(song.get("track") or 0), (song.get("title") or "").lower())


def album_artist(song: dict) -> str:
    # OpenSubsonic albumArtists splits "2Pac feat. Big Syke" into its parts; the
    # first is the main artist, which keeps one album in one folder.
    names = song.get("albumArtists") or []
    main = names[0].get("name") if names else None
    return main or song.get("displayAlbumArtist") or song.get("albumArtist") or song.get("artist") or ""


def album_artist_ids(song: dict) -> list[tuple[str, str]]:
    """(id, name) of every album artist of the song's album, from OpenSubsonic
    albumArtists. Empty when the server doesn't send them."""
    return [(a["id"], a.get("name") or "") for a in song.get("albumArtists") or [] if a.get("id")]


def song_genres(song: dict) -> set[str]:
    """The song's genres, folded for matching: OpenSubsonic genres when the
    server sends them, else the single genre tag split on ';'."""
    names = [g.get("name") or "" for g in song.get("genres") or []]
    if not names:
        names = (song.get("genre") or "").split(";")
    return {label_key(n) for n in names if n.strip()}
