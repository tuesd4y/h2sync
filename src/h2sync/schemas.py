from typing import Literal

from pydantic import BaseModel


class ServerIn(BaseModel):
    name: str = "Navidrome"
    url: str
    user: str
    # Empty when editing a server keeps its saved login.
    password: str | None = None


class SelectionIn(BaseModel):
    """Only the parts given change; the rest of the player's choices stay."""

    names: list[str] | None = None
    patterns: list[str] | None = None
    albums: list[str] | None = None
    tracks: list[str] | None = None
    artists: list[str] | None = None
    genres: list[str] | None = None
    books: list[str] | None = None
    shows: list[str] | None = None
    starred: bool | None = None
    labels: dict[str, str] | None = None


class OptionsIn(BaseModel):
    player_name: str | None = None
    scrobble: bool | None = None
    remove_gone: bool | None = None
    organize: bool | None = None
    covers: bool | None = None
    convert: bool | None = None
    convert_bitrate: Literal[128, 192, 256, 320] | None = None
    convert_existing: bool | None = None
    episodes: Literal[0, 1, 3, 5, 10, 20] | None = None
    auto_sync: bool | None = None


class SyncIn(BaseModel):
    remove_gone: bool | None = None
    # The plan being confirmed; the sync is refused if the plan changed since.
    run_id: str | None = None


class SessionIn(BaseModel):
    password: str
