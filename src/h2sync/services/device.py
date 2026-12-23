from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any

from h2sync.services.common import (
    AUDIO_EXTS,
    COMPANION_EXTS,
    LAST_SYNC_REL,
    LEDGER_REL,
    MANIFEST_BACKUP_REL,
    MANIFEST_REL,
    NO_WINDOW,
    ROCKBOX_DIR,
    SKIP_DIRS,
    SPEEDTEST_BYTES,
    SPEEDTEST_REL,
    USB2_HIGH_SPEED_MBPS,
    SyncError,
    read_json,
    write_json,
)
from h2sync.services.songs import album_artist
from h2sync.services.spoken import BOOK, PODCAST

# FAT32/exFAT reject these; Rockbox playlists treat a leading '#' as a comment.
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# Windows refuses these as file or folder names, with any extension.
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_part(value, fallback: str, limit: int = 80) -> str:
    part = _BAD_CHARS.sub("_", str(value or "")).strip().rstrip(". ").lstrip("#").strip()
    if not part:
        part = fallback
    if len(part) > limit:
        part = part[:limit].rstrip(". ")
    if part.split(".")[0].upper() in _RESERVED:
        part = "_" + part
    return part


def album_dir(cfg: dict, song: dict) -> str:
    artist = safe_part(album_artist(song), "Unknown Artist")
    album = safe_part(song.get("album"), "Unknown Album", 70)
    if song.get("section") == PODCAST:
        return f"{cfg['podcasts_dir']}/{album}"
    if song.get("section") == BOOK:
        return f"{cfg['books_dir']}/{artist}/{album}"
    if song.get("year"):
        album = f"{album} ({song['year']})"
    return f"{cfg['music_dir']}/{artist}/{album}"


def standard_path(cfg: dict, song: dict, suffix: str | None = None) -> str:
    """/Music/<Album Artist>/<Album> (<Year>)/<NN> - <Title>.<ext>, with the
    song's own type unless suffix says otherwise (a converted file)."""
    track, disc = song.get("track"), song.get("discNumber")
    prefix = ""
    if track:
        prefix = f"{int(disc)}-{int(track):02d} - " if disc and int(disc) > 1 else f"{int(track):02d} - "
    ext = (suffix or song.get("suffix") or Path(song.get("path", "")).suffix.lstrip(".") or "bin").lower()
    title = safe_part(song.get("title"), song["id"], 90 - len(prefix))
    return f"{album_dir(cfg, song)}/{prefix}{title}.{safe_part(ext, 'bin', 8)}"


def fold(path: str) -> str:
    """FAT is case-insensitive and macOS hands back decomposed Unicode, so
    device paths are compared by this key."""
    return unicodedata.normalize("NFC", path.replace("\\", "/")).casefold()


def disambiguate(path: str, song_id: str) -> str:
    stem, dot, ext = path.rpartition(".")
    return f"{stem} [{song_id[:8]}]{dot}{ext}"


def device_rel(log_path: str) -> str:
    """Normalise a path from playback.log to a device-relative path."""
    p = log_path.strip().lstrip("/")
    return re.sub(r"^<[^>]+>/", "", p)  # multi-volume targets prefix /<MICROSD1>/


def rel_of(path: Path | str, device: Path) -> str:
    rel = os.path.relpath(path, device)
    return "" if rel == "." else rel.replace(os.sep, "/")


def readable_name(rel: str) -> bool:
    """False for a name that isn't valid UTF-8, which a card mounted with
    another character set gives for every accented letter."""
    try:
        rel.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def scan_device_audio(device: Path) -> dict[str, int]:
    """Every audio file on the device: device-relative path -> size."""
    found = {}
    for root, dirs, files in os.walk(device):
        rel_root = rel_of(root, device)
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for name in files:
            if name.startswith("."):
                continue
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext not in AUDIO_EXTS:
                continue
            try:
                size = os.path.getsize(os.path.join(root, name))
            except OSError:
                continue
            rel = f"{rel_root}/{name}" if rel_root else name
            found[unicodedata.normalize("NFC", rel)] = size
    return found


def prune_empty_dirs(device: Path, roots: set[str], keep: set[str]) -> None:
    """Remove directories under the given device-relative roots that hold
    nothing but macOS litter; the paths in `keep` are never removed."""
    for rel_root in roots:
        top = device / rel_root
        if not top.is_dir():
            continue
        for dirpath, _dirs, _files in sorted(os.walk(top), key=lambda t: -len(t[0])):
            d = Path(dirpath)
            if rel_of(d, device) in keep:
                continue
            try:
                left = [p for p in d.iterdir() if p.name != ".DS_Store" and not p.name.startswith("._")]
            except OSError:
                continue
            if not left:
                shutil.rmtree(d, ignore_errors=True)


def move_companions(src: Path, dst: Path) -> None:
    """Move album art, cue sheets etc. from src to dst once src holds no audio."""
    if not src.is_dir() or not dst.is_dir() or fold(str(src)) == fold(str(dst)):
        return
    files = [f for f in src.iterdir() if f.is_file() and not f.name.startswith(".")]
    if any(f.suffix.lstrip(".").lower() in AUDIO_EXTS for f in files):
        return
    for f in files:
        if f.suffix.lstrip(".").lower() in COMPANION_EXTS and not (dst / f.name).exists():
            move_file(f, dst / f.name)


def discard(path: Path) -> bool:
    """Delete a file if the card lets us; a damaged entry can refuse even that."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def move_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if fold(str(src)) == fold(str(dst)) and str(src) != str(dst):
        # Case-only rename on FAT goes through a temporary name.
        tmp = src.with_name(src.name + ".h2mv")
        os.rename(src, tmp)
        os.rename(tmp, dst)
    else:
        os.rename(src, dst)
    src.with_name("._" + src.name).unlink(missing_ok=True)


def load_last_sync(device: Path) -> dict | None:
    return read_json(device / LAST_SYNC_REL, None)


def save_last_sync(device: Path, record: dict) -> None:
    write_json(device / LAST_SYNC_REL, record)


def rockbox_info(device: Path) -> dict[str, str]:
    """Target and version from /.rockbox/rockbox-info.txt ("Target: ..." lines), if there is one."""
    try:
        text = (device / ROCKBOX_DIR / "rockbox-info.txt").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    info = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip().lower() in ("target", "version", "target id", "memory"):
            info[key.strip().lower()] = value.strip()
    return info


def load_manifest(device: Path) -> dict:
    manifest: dict[str, Any] = {"version": 2, "songs": {}, "history": {}, "playlists": {}}
    try:
        saved = read_json(device / MANIFEST_REL, None)
    except SyncError:
        saved = read_json(device / MANIFEST_BACKUP_REL, None)
        if saved is None:
            raise
    if saved is None:
        saved = read_json(device / MANIFEST_BACKUP_REL, {})
    manifest.update(saved)
    for entry in manifest["songs"].values():
        entry.setdefault("origin", "sync")  # v1 entries were all playlist downloads
    manifest["version"] = 2
    return manifest


def save_manifest(device: Path, manifest: dict) -> None:
    write_json(device / MANIFEST_REL, manifest, durable=True, backup=device / MANIFEST_BACKUP_REL)


def read_ledger(device: Path) -> set[str]:
    path = device / LEDGER_REL
    return set(path.read_text(encoding="utf-8").splitlines()) if path.exists() else set()


def append_ledger(device: Path, keys: list[str]) -> None:
    path = device / LEDGER_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        for key in keys:
            fh.write(key + "\n")
        fh.flush()
        os.fsync(fh.fileno())


#
# Best effort, standard library plus tools every install of the OS has. When
# something can't be found out, the window says "unknown" and the sync works
# the same.


def _run(cmd: list[str], timeout: float = 15) -> str:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW if os.name == "nt" else 0
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def volume_label(path: Path) -> str:
    if os.name == "nt":
        import ctypes

        buf = ctypes.create_unicode_buffer(261)
        root = str(path)[:3] if len(str(path)) >= 2 and str(path)[1] == ":" else str(path)
        if (
            ctypes.windll.kernel32.GetVolumeInformationW(  # type: ignore[attr-defined]
                ctypes.c_wchar_p(root), buf, 261, None, None, None, None, 0
            )
            and buf.value
        ):
            label = buf.value
            return label if path == Path(root) else f"{label} {path.name}"
        return str(path)
    return path.name or str(path)


def list_volumes() -> list[dict]:
    """Mounted removable-looking volumes, Rockbox players first."""
    candidates: list[Path] = []
    if sys.platform == "darwin":
        root_dev = os.stat("/").st_dev
        for p in Path("/Volumes").iterdir():
            try:
                if p.name.startswith(("com.apple", "Backups of")) or os.stat(p).st_dev == root_dev:
                    continue
            except OSError:
                continue
            if os.path.ismount(p):
                candidates.append(p)
    elif os.name == "nt":
        import ctypes

        system = os.environ.get("SystemDrive", "C:").upper()
        drives = os.listdrives() if hasattr(os, "listdrives") else [f"{c}:\\" for c in "DEFGHIJKLMNOPQRSTUVWXYZ"]
        for d in drives:
            # 2 = removable (card readers, players), 3 = fixed (USB disks often report this)
            drive_type = ctypes.windll.kernel32.GetDriveTypeW(d)  # type: ignore[attr-defined,unused-ignore]
            if d.upper().startswith(system) or drive_type not in (2, 3):
                continue
            if os.path.exists(d):
                candidates.append(Path(d))
    else:
        user = os.environ.get("USER", "")
        for base in (Path("/media") / user, Path("/run/media") / user, Path("/media"), Path("/mnt")):
            if base.is_dir():
                for p in base.iterdir():
                    if os.path.ismount(p) and p not in candidates:
                        candidates.append(p)
    vols = [{"path": p, "name": volume_label(p), "rockbox": (p / ROCKBOX_DIR).is_dir()} for p in candidates]
    return sorted(vols, key=lambda v: (not v["rockbox"], v["name"].lower()))


def volume_root(path: Path) -> Path:
    p = path.resolve()
    while not os.path.ismount(p) and p.parent != p:
        p = p.parent
    return p


def _usb_label(mbps: float | None) -> dict:
    if mbps is None:
        return {"mbps": None, "label": "USB, speed unknown", "slow": False}
    if mbps >= 5000:
        return {"mbps": mbps, "label": "USB 3 SuperSpeed", "slow": False}
    if mbps >= USB2_HIGH_SPEED_MBPS:
        return {"mbps": mbps, "label": "USB 2.0 High Speed", "slow": False}
    return {"mbps": mbps, "label": "USB Full Speed: slow", "slow": True}


def _mac_link(path: Path) -> dict:
    out = _run(["diskutil", "info", "-plist", str(path)])
    try:
        info = plistlib.loads(out.encode()) if out else {}
    except plistlib.InvalidFileException:
        info = {}
    bus, disk = info.get("BusProtocol", ""), info.get("ParentWholeDisk", "")
    if bus != "USB":
        reader = "Built-in SD card reader" if bus == "Secure Digital" else (bus or "unknown")
        return {"mbps": None, "label": reader, "slow": False, "kind": "card" if bus == "Secure Digital" else "other"}
    raw = _run(["ioreg", "-a", "-l", "-p", "IOService", "-r", "-c", "IOUSBHostDevice"])
    try:
        roots = plistlib.loads(raw.encode()) if raw else []
    except plistlib.InvalidFileException:
        roots = []

    def holds(node) -> bool:
        return node.get("BSD Name") == disk or any(holds(c) for c in node.get("IORegistryEntryChildren", []))

    best, stack = None, list(roots)
    while stack:  # the deepest USB device whose subtree holds the disk
        node = stack.pop()
        if holds(node):
            if "UsbLinkSpeed" in node:
                best = node
            stack.extend(node.get("IORegistryEntryChildren", []))
    speed = best.get("UsbLinkSpeed") if best else None
    return {**_usb_label(speed / 1e6 if speed else None), "kind": "usb"}


def _linux_link(path: Path) -> dict:
    try:
        st = os.stat(path)
        node = Path(os.path.realpath(f"/sys/dev/block/{os.major(st.st_dev)}:{os.minor(st.st_dev)}"))
    except OSError:
        return {"mbps": None, "label": "unknown", "slow": False}
    if "/mmc" in str(node):
        return {"mbps": None, "label": "SD card reader", "slow": False, "kind": "card"}
    for parent in node.parents:
        speed = parent / "speed"
        if (parent / "idVendor").exists() and speed.exists():
            try:
                return {**_usb_label(float(speed.read_text().strip())), "kind": "usb"}
            except (OSError, ValueError):
                break
    return {"mbps": None, "label": "not USB" if "/usb" not in str(node) else "USB, speed unknown", "slow": False}


def _windows_link(path: Path) -> dict:
    letter = str(path)[:1]
    ps = f"(Get-Partition -DriveLetter {letter} | Get-Disk).BusType" if letter.isalpha() else ""
    bus = _run(["powershell", "-NoProfile", "-Command", ps]).strip() if ps else ""
    if bus == "USB":
        return {"mbps": None, "label": "USB (Windows doesn't report the speed)", "slow": False, "kind": "usb"}
    if bus in ("SD", "MMC"):
        return {"mbps": None, "label": "SD card reader", "slow": False, "kind": "card"}
    return {"mbps": None, "label": bus or "unknown", "slow": False}


def link_info(path: Path) -> dict:
    if sys.platform == "darwin":
        return _mac_link(path)
    if os.name == "nt":
        return _windows_link(path)
    return _linux_link(path)


def eject_device(device: Path) -> tuple[bool, str]:
    root = volume_root(device)
    if sys.platform == "darwin":
        out = subprocess.run(["diskutil", "eject", str(root)], capture_output=True, text=True)
        return out.returncode == 0, (out.stderr or out.stdout).strip()
    if os.name == "nt":
        letter = str(root)[:2]
        _run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"(New-Object -ComObject Shell.Application).Namespace(17).ParseName('{letter}').InvokeVerb('Eject')",
            ]
        )
        for _ in range(20):
            if not os.path.exists(str(root)):
                return True, ""
            time.sleep(0.25)
        return False, "Windows did not eject the drive; use Safely Remove Hardware"
    src = _run(["findmnt", "-no", "SOURCE", "--target", str(root)]).strip()
    if src and shutil.which("udisksctl"):
        out = subprocess.run(["udisksctl", "unmount", "-b", src], capture_output=True, text=True)
        if out.returncode == 0:
            subprocess.run(["udisksctl", "power-off", "-b", src], capture_output=True)
            return True, ""
        return False, (out.stderr or out.stdout).strip()
    out = subprocess.run(["umount", str(root)], capture_output=True, text=True)
    return out.returncode == 0, (out.stderr or out.stdout).strip()


def measure_device_write(device: Path) -> float | None:
    """Sustained write speed in bytes/s: 32 MB written and fsync'd, then removed."""
    path = device / SPEEDTEST_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    block = os.urandom(1024 * 1024)
    try:
        start = time.monotonic()
        with path.open("wb") as fh:
            for _ in range(SPEEDTEST_BYTES // len(block)):
                fh.write(block)
            fh.flush()
            os.fsync(fh.fileno())
        elapsed = time.monotonic() - start
    except OSError:
        return None
    finally:
        path.unlink(missing_ok=True)
    return SPEEDTEST_BYTES / elapsed if elapsed > 0 else None
