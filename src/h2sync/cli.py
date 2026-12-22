"""H2Sync: keep a Rockbox player (or any music folder) in sync with Navidrome.

A sync run, in order:

1. Scrobbles. Plays from Rockbox's playback log (/.rockbox/playback.log,
   written when Settings > Playback > Logging is on) are mapped from device path
   to Navidrome song and submitted with their original timestamps. Navidrome
   records them and forwards them to Last.fm / ListenBrainz if linked.
2. Organize. Every audio file on the device that matches a server song (same
   byte size and type) is moved into the standard layout:
       /Music/<Album Artist>/<Album> (<Year>)/<NN> - <Title>.<ext>
   Files you copied yourself become "keep" files: never deleted by H2Sync.
   Files that match nothing on the server are left where they are.
3. Transfer. Songs in the chosen playlists, the chosen albums (every track,
   including ones added to the album later), the chosen artists (every album
   they're an album artist of, whole), the chosen genres (every track tagged
   with one) and the single chosen tracks that are not on the device are
   downloaded (original files) into the standard layout.
4. Covers, playlists (/Playlists/<name>.m3u8) and cleanup: synced files that
   nothing chosen uses any more are deleted, as are byte-identical
   duplicates of songs already in the layout.

When the server changes (a new address, another server, or a rescan that
gives songs new ids), the device is reconciled instead of re-synced: synced
files are matched to the new songs by size and type, choices saved for the
last server carry over, chosen albums, tracks and artists are found again by
name, and a chosen playlist the server doesn't have keeps its songs and file on the
device until it's unticked (with its likely new name suggested). Synced songs
the server doesn't have at all are kept unless removal is asked for
(--remove-gone, or the box in the window), and a sync that would remove much
of the device asks first.

Nothing is changed until a run is confirmed (the prompt, or --yes).

Everything H2Sync keeps lives in two places:
  <home>/settings/settings.json   servers (URL, user, login token), last choices
  <device>/.h2sync/               device settings, manifest, scrobble ledger
<home> is $H2SYNC_HOME, else ~/.config/h2sync (--home overrides it).

Usage:
  h2sync serve [--open] [--host H] [--port P] [--devices DIR]   the web interface (default http://localhost:8080)
  h2sync login [--server NAME] [--url URL] [--user USER]   add a server, or sign in again
  h2sync plan                     print the plan and exit
  h2sync sync [--yes] [--remove-gone]
  h2sync list                     server playlists, artists, genres and albums, and which ones sync
  h2sync pick|unpick [--artist NAME] [--genre NAME] [--album "ARTIST - ALBUM"] [--playlist NAME] [--starred]
                                  choose what the device keeps (each option can repeat)
Options: --home DIR, --device PATH, --server NAME
"""

from __future__ import annotations

import argparse
import collections
import getpass
import os
import shutil
import sys
import tempfile
import threading
import webbrowser
from pathlib import Path

from h2sync.services.common import SyncError
from h2sync.services.device import list_volumes
from h2sync.services.formatting import fmt_bytes, fmt_duration, plural
from h2sync.services.report import plan_notes
from h2sync.services.run import Run, plan_worker, start_execution
from h2sync.services.selection import (
    PICK_KINDS,
    SELECTION_KEYS,
    change_picks,
    load_device_settings,
    make_cfg,
    playlist_selection,
    selected,
)
from h2sync.services.servers import Settings, login_token, normalize_url
from h2sync.services.songs import album_label, label_key
from h2sync.services.subsonic import Subsonic


class Terminal:
    """Log lines scroll; on a TTY a status block is redrawn under them."""

    def __init__(self):
        self.tty = sys.stdout.isatty()
        self.live = 0

    def _clear(self):
        if self.live:
            sys.stdout.write("\x1b[1A\x1b[2K" * (self.live - 1) + "\r\x1b[2K")
            self.live = 0

    def line(self, text: str) -> None:
        if self.tty:
            self._clear()
        print(text, flush=True)

    def status(self, state: dict | None) -> None:
        if not self.tty:
            return
        self._clear()
        if state is None:
            sys.stdout.flush()
            return
        width = shutil.get_terminal_size((100, 20)).columns - 1
        t = state.get("transfer")
        if state["phase"] == "transfer" and t:
            frac = t["bytes_done"] / t["bytes_total"]
            filled = int(frac * 24)
            lines = [
                f"  {'█' * filled}{'░' * (24 - filled)} {frac * 100:3.0f}%  "
                f"{t['files_done'] + t['failed']}/{t['files_total']} tracks  "
                f"{fmt_bytes(t['bytes_done'])} / {fmt_bytes(t['bytes_total'])}  "
                f"{fmt_bytes(t['rate'])}/s  ETA {fmt_duration(t['eta_s'])}  "
                f"elapsed {fmt_duration(t['elapsed_s'])}"
            ]
            if t.get("bottleneck"):
                lines.append(
                    f"  network {fmt_bytes(t['net_bps'])}/s · device writes "
                    f"{fmt_bytes(t['write_bps'])}/s · limited by the {t['bottleneck']}"
                )
            c = t.get("current")
            if c:
                cf = c["done"] / c["size"] if c["size"] else 0
                lines.append(f"  {'▮' * int(cf * 10)}{'▯' * (10 - int(cf * 10))}  {fmt_bytes(c['size'])}  {c['label']}")
        else:
            lines = [f"  {state['step']}..."]
        sys.stdout.write("\n".join(line[:width] for line in lines))
        sys.stdout.flush()
        self.live = len(lines)


def print_plan(state: dict) -> None:
    plan, dev = state["plan"], state["device"]
    link = dev.get("link", {})
    w = dev.get("write_bps")
    s = plan["scrobbles"]
    rows = [
        ("Device", f"{dev['path']} · {fmt_bytes(dev.get('free', 0))} free of {fmt_bytes(dev.get('total', 0))}"),
        (
            "Link",
            (f"{link['mbps']:.0f} Mb/s · " if link.get("mbps") else "")
            + link.get("label", "unknown")
            + ("  << plug straight into the computer, try another cable" if link.get("slow") else ""),
        ),
        ("Card", f"writes at {fmt_bytes(w)}/s" if w else "write speed unknown"),
        (
            "Plays",
            f"{s['pending']} to submit · {s['already']} already sent · {s['unknown']} unidentified"
            f" · {s['short']} too short"
            if s["logging"]
            else "no playback log (turn on Settings > Playback > Logging)",
        ),
        (
            "On device",
            f"{plan['kept_files']} library files kept · {plan['synced_files']} synced files"
            + (f" · {plan['unmatched_files']} not on the server (left as is)" if plan["unmatched_files"] else ""),
        ),
    ]
    if plan["moves"]:
        rows.append(("Organize", f"{plan['moves']} files move into /Music/<Album Artist>/<Album> (<Year>)/"))
    whole = sum(1 for a in plan["albums"] if a["whole"])
    rows.append(
        (
            "Chosen",
            f"{len(plan['playlists'])} playlists · {plural(len(plan['artists']), 'artist')} · "
            f"{plural(len(plan['genres']), 'genre')} · {whole} albums · "
            + ("starred · " if plan["starred"] else "")
            + f"{sum(a['tracks'] for a in plan['albums'] if not a['whole'])} single tracks · "
            f"{plan['tracks_total']} tracks in all · {plan['on_device']} already on the device",
        )
    )
    for note in plan_notes(plan):
        rows.append(("Note", note))
    rows.append(
        (
            "Copy",
            f"{plan['downloads']} tracks · {fmt_bytes(plan['download_bytes'])}"
            + (f" · about {fmt_duration(plan['estimate_s'])}" if plan["estimate_s"] else ""),
        )
    )
    if plan["deletions"] or plan["duplicates"] or plan["stale_playlists"]:
        rows.append(
            (
                "Remove",
                f"{plan['deletions']} unused synced files · {plan['duplicates']} duplicate copies"
                f" · {len(plan['stale_playlists'])} old playlists",
            )
        )
    if plan["orphans"]:
        rows.append(
            (
                "Gone",
                f"{plural(plan['orphans'], 'synced song')} ({fmt_bytes(plan['orphan_bytes'])}) "
                "no longer on the server: kept (sync --remove-gone removes them)",
            )
        )
    if plan["covers"]:
        rows.append(("Covers", f"{plan['covers']} albums get cover.jpg"))
    if not plan["fits"]:
        rows.append(("WARNING", "not enough free space on the device"))
    print()
    for k, v in rows:
        print(f"  {k:<10} {v}")
    print()


def run_terminal(cfg: dict, api: Subsonic, assume_yes: bool, plan_only: bool, remove_gone: bool = False) -> int:
    run, term = Run(cfg, api), Terminal()
    run.listeners.append(lambda e: term.line(f"  {e['text']}"))
    planner = threading.Thread(target=plan_worker, args=(run,), daemon=True)
    planner.start()
    while planner.is_alive():
        planner.join(0.3)
        term.status(run.snapshot())
    term.status(None)
    state = run.snapshot()
    if state["phase"] != "ready":
        print(f"error: {state['error']}")
        return 1
    print_plan(state)
    if plan_only:
        return 0
    if state["plan"]["nothing_to_do"]:
        print("Everything is already in sync.")
        return 0
    if not state["plan"]["fits"]:
        return 1
    run.remove_orphans = remove_gone
    plan = state["plan"]
    removing = plan["deletions"] + (plan["orphans"] if remove_gone else 0)
    if plan["big_removal"] or (remove_gone and plan["orphans"] >= 50):
        print(f"  This removes {removing} of the {plan['synced_files']} synced songs on the device.")
        if assume_yes:
            print("  Not starting with --yes: run it without --yes to confirm.")
            return 1
    if not assume_yes and input("Start sync? [y/N] ").strip().lower() not in ("y", "yes"):
        return 0
    worker = start_execution(run)
    try:
        while worker.is_alive():
            worker.join(0.3)
            term.status(run.snapshot())
    except KeyboardInterrupt:
        run.cancel_event.set()
        term.line("  Cancelling after the current file...")
        worker.join()
    term.status(None)
    state = run.snapshot()
    r = state.get("result") or {}
    if state["error"]:
        print(f"error: {state['error']}")
    else:
        print(
            f"\n{'Cancelled' if r.get('cancelled') else 'Done'} in {fmt_duration(r.get('elapsed_s'))}: "
            f"{r.get('scrobbled', 0)} plays submitted · {r.get('moved', 0)} moved · "
            f"{r.get('downloaded', 0)} copied ({fmt_bytes(r.get('downloaded_bytes', 0))}) · "
            f"{r.get('failed', 0)} failed · {r.get('deleted', 0)} deleted"
        )
    return 1 if state["error"] or r.get("failed") else 0


def default_device(settings: Settings, wanted: str | None) -> Path | None:
    """--device, else the last device used, else the first Rockbox player found."""
    if wanted:
        return Path(wanted).expanduser()
    last = settings.data.get("last_device")
    if last and Path(last).is_dir():
        return Path(last)
    vols = list_volumes()
    return vols[0]["path"] if vols and vols[0]["rockbox"] else None


def default_home() -> Path:
    """Where servers and logins are kept: $H2SYNC_HOME, else ~/.config/h2sync."""
    return Path(os.environ.get("H2SYNC_HOME") or Path.home() / ".config" / "h2sync").expanduser()


def login(settings: Settings, name: str | None, url: str | None, user: str | None) -> int:
    """Adds or updates a server: asks for the password, checks it, saves the token."""
    existing = settings.server(name) if name else None
    url = normalize_url(url or (existing or {}).get("url") or input("Server address: "))
    user = user or (existing or {}).get("user") or input("Username: ")
    server = {**(existing or {}), "name": name or (existing or {}).get("name") or "Navidrome", "url": url, "user": user}
    server["salt"], server["token"] = login_token(getpass.getpass(f"Password for {user} on {url}: "))
    Subsonic(server).ping()
    settings.remember(server=settings.put_server(server))
    print(f"Signed in to {url} as {user}. Saved as “{server['name']}” in {settings.path}.")
    return 0


def acquire_lock():
    """One H2Sync per computer user: a second window on the same card would race."""
    path = Path(tempfile.gettempdir()) / f"h2sync-{getpass.getuser()}.lock"
    fh = path.open("a+")
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def serve(args: argparse.Namespace) -> int:
    import uvicorn

    from h2sync.app import create_app
    from h2sync.config import Config

    overrides: dict = {
        k: v
        for k, v in {"home": args.home, "host": args.host, "port": args.port, "devices_dir": args.devices}.items()
        if v is not None
    }
    if args.device:
        overrides["extra_devices"] = [Path(args.device)]
    config = Config(**overrides)
    host = "localhost" if config.host in ("127.0.0.1", "0.0.0.0") else config.host
    url = f"http://{host}:{config.port}"
    if args.open:
        threading.Timer(1.0, webbrowser.open, (url,)).start()
    print(f"H2Sync is at {url}")
    uvicorn.run(
        create_app(config),
        host=config.host,
        port=config.port,
        log_level=config.log_level.lower(),
        # Open pages keep a live-updates stream open; don't wait for them on Ctrl+C.
        timeout_graceful_shutdown=2,
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["serve", "login", "sync", "plan", "list", "pick", "unpick"])
    parser.add_argument("--home", help="folder for servers and logins (default: $H2SYNC_HOME or ~/.config/h2sync)")
    parser.add_argument("--device", help="device or folder to sync")
    parser.add_argument("--server", help="server name from settings (login: the name to save it as)")
    parser.add_argument("--url", help="login: server address")
    parser.add_argument("--user", help="login: username")
    parser.add_argument("--yes", action="store_true", help="sync: start without asking")
    parser.add_argument("--host", help="serve: address to listen on (default 127.0.0.1)")
    parser.add_argument("--port", type=int, help="serve: port (default 8080)")
    parser.add_argument("--devices", help="serve: folder whose sub-folders are players (NAS)")
    parser.add_argument("--open", action="store_true", help="serve: open the page in the browser")
    parser.add_argument(
        "--remove-gone", action="store_true", help="sync: also remove synced songs the server no longer has"
    )
    for kind in PICK_KINDS:
        parser.add_argument(
            f"--{kind}",
            action="append",
            default=[],
            metavar="NAME",
            help=f"pick/unpick: a{'n' * (kind[0] in 'aeiou')} {kind} by name",
        )
    parser.add_argument(
        "--starred", action="store_true", help="pick/unpick: everything starred on the server, with a Starred playlist"
    )
    args = parser.parse_args()

    if args.command == "serve":
        return serve(args)
    settings = Settings(Path(args.home).expanduser() if args.home else default_home())
    lock = acquire_lock()
    if lock is None:
        print("H2Sync is already running")
        return 1
    try:
        if args.command == "login":
            return login(settings, args.server, args.url, args.user)

        server = settings.server(args.server or settings.data.get("last_server")) or (
            settings.servers[0] if settings.servers else None
        )
        if not server:
            raise SyncError("no server configured: run 'h2sync login' first")
        if not server.get("token"):
            server["salt"], server["token"] = login_token(getpass.getpass(f"Password for {server['user']}: "))
            settings.put_server(server)
        api = Subsonic(server)
        device = default_device(settings, args.device)
        if args.command in ("pick", "unpick"):
            if not device:
                raise SyncError("no device: pass --device")
            wanted = {k: getattr(args, k) for k in PICK_KINDS if getattr(args, k)}
            if not (wanted or args.starred):
                raise SyncError(
                    f"{args.command}: name at least one --artist, --genre, --album or --playlist, or give --starred"
                )
            return change_picks(device, server, api, wanted, add=args.command == "pick", starred=args.starred)
        if args.command == "list":
            sel = (
                playlist_selection(load_device_settings(device), server) if device else {k: [] for k in SELECTION_KEYS}
            )
            for p in sorted(api.playlists(), key=lambda p: p["name"].lower()):
                print(f"{'*' if selected(p['name'], sel) else ' '} {p['name']}  ({p.get('songCount', 0)} songs)")
            if sel.get("starred"):
                st = api.starred()
                print(
                    f"\nStarred: on · {plural(len(st.get('song', [])), 'song')}, "
                    f"{plural(len(st.get('album', [])), 'album')}, {plural(len(st.get('artist', [])), 'artist')}"
                )
            chosen_artists = set(sel["artists"])
            if chosen_artists:
                server_artists = api.artists()
                print("\nArtists:")
                for a in sorted(server_artists, key=lambda a: (a.get("name") or "").casefold()):
                    if a["id"] in chosen_artists:
                        print(f"* {a.get('name')}  ({plural(a.get('albumCount', 0), 'album')})")
                for a in sorted(chosen_artists - {a["id"] for a in server_artists}):
                    print(f"* {sel.get('labels', {}).get(a, a)}  (not on the server)")
            if sel["genres"]:
                counts = {label_key(g["value"]): g for g in api.genres()}
                print("\nGenres:")
                for name in sel["genres"]:
                    g = counts.get(label_key(name))
                    print(
                        f"* {name}  ({plural(g.get('songCount', 0), 'song')})"
                        if g
                        else f"* {name}  (not on the server)"
                    )
            if sel["albums"] or sel["tracks"]:
                songs = api.all_songs()
                whole, tracks = set(sel["albums"]), set(sel["tracks"])
                groups: dict[str, list[dict]] = collections.defaultdict(list)
                for s in songs:
                    if s.get("albumId") in whole or s["id"] in tracks:
                        groups[s.get("albumId") or s["id"]].append(s)
                print("\nAlbums:")
                for grp in sorted(groups.values(), key=lambda grp: album_label(grp[0]).lower()):
                    what = "whole album" if grp[0].get("albumId") in whole else f"{len(grp)} tracks"
                    print(f"* {album_label(grp[0])}  ({what})")
            print(f"\n* = chosen for {device}")
            return 0
        if not device:
            raise SyncError("no device: pass --device")
        settings.remember(device, server)
        return run_terminal(make_cfg(device, server), api, args.yes, args.command == "plan", args.remove_gone)
    except SyncError as exc:
        print(f"error: {exc}")
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
