"""Audiobooks and podcasts: Navidrome libraries of their own, told apart from
music by the library's name. Their songs carry "section"; music has none."""

from __future__ import annotations

import re

from h2sync.services.songs import album_label, label_key

BOOK = "book"
PODCAST = "podcast"
DEFAULT_EPISODES = 5
_NAMES = {
    BOOK: re.compile(r"audio\W?books?|h(ö|oe)rb(ü|ue)ch", re.IGNORECASE),
    PODCAST: re.compile(r"podcast", re.IGNORECASE),
}
# "S02E03", "E227", "Ep. 12", "Episode 12", "#12", or a title starting with "12: "
_EPISODE = re.compile(
    r"\bs(?P<season>\d{1,3})\s*e(?P<in_season>\d{1,4})\b"
    r"|(?:\b(?:e|ep|episode|folge)\.?\s*|\#)(?P<number>\d{1,5})\b"
    r"|^(?P<leading>\d{1,5})\s*[:.–-]",
    re.IGNORECASE,
)


def section_of_library(name: str) -> str | None:
    return next((section for section, pattern in _NAMES.items() if pattern.search(name)), None)


def music_only(songs: list[dict]) -> list[dict]:
    return [s for s in songs if not s.get("section")]


def show_key(song: dict) -> str:
    """One show can be several albums on the server, for example one per year."""
    return label_key(album_label(song))


def episode_number(song: dict) -> tuple[int, int] | None:
    m = _EPISODE.search(song.get("title") or "")
    if m:
        return int(m["season"] or 0), int(m["in_season"] or m["number"] or m["leading"])
    if song.get("track"):
        return int(song.get("discNumber") or 0), int(song["track"])
    return None


def newest_first(episodes: list[dict]) -> list[dict]:
    """The server doesn't tell when an episode came out. The day it was added
    decides, then the episode number, as a new show arrives all at once."""

    def order(song: dict) -> tuple:
        created = song.get("created") or ""
        return created[:10], episode_number(song) or (-1, -1), created

    numbers = [episode_number(s) for s in episodes]
    if all(numbers):
        return sorted(episodes, key=lambda s: (episode_number(s) or (-1, -1), s.get("created") or ""), reverse=True)
    return sorted(episodes, key=order, reverse=True)


def kept_episodes(episodes: list[dict], limit: int) -> list[dict]:
    """The newest episodes that go on the player; limit 0 means all."""
    ordered = newest_first(episodes)
    return ordered[:limit] if limit else ordered
