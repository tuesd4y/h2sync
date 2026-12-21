from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from h2sync.services.common import LOG_PATTERN, ROCKBOX_DIR


def to_utc_epoch(ts: int, device_clock: str) -> int:
    """Rockbox stores mktime() of its RTC; with a local-time clock that is the
    local wall time read as if it were UTC."""
    if device_clock == "utc":
        return ts
    wall = datetime.fromtimestamp(ts, UTC).replace(tzinfo=None)
    return int(wall.astimezone().timestamp())


def parse_playback_logs(device: Path):
    rb = device / ROCKBOX_DIR
    if not rb.is_dir():
        return [], []
    files = sorted(p for p in rb.iterdir() if LOG_PATTERN.match(p.name))
    entries = []
    for path in files:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line or line.startswith("#"):
                continue
            parts = line.split(":", 3)  # timestamp:elapsed_ms:length_ms:path (path may hold ':')
            if len(parts) != 4:
                continue
            try:
                entries.append((int(parts[0]), int(parts[1]), int(parts[2]), parts[3]))
            except ValueError:
                continue
    return files, entries
