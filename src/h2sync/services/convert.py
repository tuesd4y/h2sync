"""Lossless files converted to MP3 while they're copied. Navidrome does the
converting (its ffmpeg "mp3" transcoding), and keeps the tags."""

from __future__ import annotations

LOSSLESS = frozenset({"flac", "wav", "aif", "aiff", "ape", "wv", "alac", "dsf", "dff", "tta"})
# Above this, a file is lossless whatever its type says (ALAC comes as .m4a).
LOSSLESS_KBPS = 400
BITRATES = (128, 192, 256, 320)
DEFAULT_BITRATE = 256
MP3_OVERHEAD = 4096  # tags and the Xing header


def target_format(song: dict, cfg: dict) -> str | None:
    """ "mp3-<kbps>" when the song should be converted, None to copy it as it is.
    Files that are already lossy stay as they are: converting them again only
    loses quality."""
    if not cfg.get("convert"):
        return None
    suffix = (song.get("suffix") or "").lower()
    if suffix not in LOSSLESS and int(song.get("bitRate") or 0) <= LOSSLESS_KBPS:
        return None
    kbps = cfg.get("convert_bitrate")
    return f"mp3-{kbps if kbps in BITRATES else DEFAULT_BITRATE}"


def kbps(fmt: str) -> int:
    return int(fmt.split("-", 1)[1])


def planned_size(song: dict, fmt: str | None) -> int:
    """The file's size on the card; for a converted file an estimate from its length."""
    size = int(song.get("size") or 0)
    if not fmt:
        return size
    duration = int(song.get("duration") or 0)
    if not duration:
        return size // 4
    return duration * kbps(fmt) * 1000 // 8 + MP3_OVERHEAD


def request(song_id: str, fmt: str | None) -> tuple[str, list[tuple[str, str]]]:
    """The Subsonic call that fetches the file: the original, or converted."""
    if not fmt:
        return "download", [("id", song_id)]
    return "stream", [("id", song_id), ("format", "mp3"), ("maxBitRate", str(kbps(fmt)))]
