from __future__ import annotations

import json
import os
import re
from pathlib import Path

APP_NAME = "H2Sync"
SETTINGS_REL = "settings/settings.json"
DEVICE_SETTINGS_REL = ".h2sync/device.json"
MANIFEST_REL = ".h2sync/manifest.json"
MANIFEST_BACKUP_REL = ".h2sync/manifest.bak.json"
LEDGER_REL = ".h2sync/scrobbled.tsv"
ARCHIVE_REL = ".h2sync/archive"
LAST_SYNC_REL = ".h2sync/last_sync.json"
SPEEDTEST_REL = ".h2sync/speedtest.tmp"
ROCKBOX_DIR = ".rockbox"
# playback.log is written by Rockbox core; playback_NNNN.log are splits made by
# the lastfm_scrobbler plugin. playback_old.log is the plugin's archive of plays
# it already exported, so it is not read.
LOG_PATTERN = re.compile(r"^playback(_\d{4})?\.log$")
AUDIO_EXTS = {"flac", "mp3", "m4a", "m4b", "ogg", "opus", "wav", "aac", "ape", "wv", "aiff", "aif", "wma", "mpc"}
COMPANION_EXTS = {"jpg", "jpeg", "png", "bmp", "cue", "log", "txt", "nfo"}
SKIP_DIRS = {
    ".rockbox",
    ".h2sync",
    ".Trashes",
    ".Spotlight-V100",
    ".fseventsd",
    "System Volume Information",
    "$RECYCLE.BIN",
    APP_NAME,
}
PART_SUFFIXES = (".h2part", ".part")
LEGACY_DIRS = ("Synced",)
SCROBBLE_BATCH = 50
LIBRARY_PAGE = 500
CHUNK_SIZE = 256 * 1024
RATE_WINDOW_S = 10.0
SPEEDTEST_BYTES = 32 * 1024 * 1024
PER_FILE_OVERHEAD_S = 0.4  # FAT directory updates + fsync per file, measured on the H2
API_VERSION = "1.16.1"
CLIENT_NAME = "h2sync"
USB2_HIGH_SPEED_MBPS = 480
NO_WINDOW = 0x08000000  # Windows CREATE_NO_WINDOW: no console flash from pythonw

DEVICE_DEFAULTS = {
    "music_dir": "Music",
    "playlist_dir": "Playlists",
    "books_dir": "Audiobooks",
    "podcasts_dir": "Podcasts",
    "episodes": 5,  # newest episodes kept per chosen podcast, 0 for all
    "organize": True,
    "covers": True,
    "device_clock": "local",
    "min_play_fraction": 0.5,
    "min_play_seconds": 240,
    "scrobble": True,  # send plays from the playback log to the server
    "remove_gone": False,  # also remove synced songs the server no longer has
    "convert": False,  # convert lossless files to MP3 while copying
    "convert_bitrate": 256,  # kbps
    "convert_existing": False,  # also bring synced songs already on the card to the format above
    "player_id": None,  # stable id, set the first time H2Sync sees the card
    "player_name": None,  # shown name, default: the volume label
    # server key -> {"names": [...], "patterns": [...], "albums": [album ids], "tracks": [song ids],
    #                "artists": [artist ids], "genres": [genre names], "starred": bool,
    #                "books": [album ids], "shows": [album ids of podcasts],
    #                "labels": {album, song or artist id: "Artist - Album" / "Artist - Title" / "Artist"}}
    "playlists": {},
    "last_server": None,  # server key whose choices were saved last
}


class SyncError(Exception):
    pass


class Cancelled(Exception):
    pass


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        raise SyncError(f"could not read {path}: {exc}") from exc


def sync_dir(path: Path) -> None:
    """Best effort: Windows and some filesystems can't flush a folder."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_json(path: Path, data, durable: bool = False, backup: Path | None = None) -> None:
    """Replaces the file in one step. With durable, the data is on the disk
    before the old file goes, so unplugging can't leave an empty one. With
    backup, the old file is kept there."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(data, indent=1, ensure_ascii=False))
        if durable:
            fh.flush()
            os.fsync(fh.fileno())
    if backup and path.exists() and path.stat().st_size:
        path.replace(backup)
    tmp.replace(path)
    if durable:
        sync_dir(path.parent)
