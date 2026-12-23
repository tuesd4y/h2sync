"""Players: the cards H2Sync knows, whether they're plugged in, and the run
(plan, then sync) for each one. On the NAS, a watcher notices players being
plugged in and syncs the ones set to sync automatically."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from h2sync.services.common import ROCKBOX_DIR, SyncError, read_json, write_json
from h2sync.services.device import eject_device, list_volumes, load_last_sync, rockbox_info, volume_label
from h2sync.services.formatting import plural
from h2sync.services.notify import HIGH, LOW, NoNotifier, Notifier
from h2sync.services.report import plan_notes
from h2sync.services.run import PlanCache, Run
from h2sync.services.selection import load_device_settings, make_cfg, player_identity, playlist_selection
from h2sync.services.servers import Settings, server_key
from h2sync.services.subsonic import Subsonic

log = logging.getLogger("h2sync.players")

PLAYERS_REL = "players.json"
EJECT_DIR = ".eject"
IDLE_PHASES = ("planning", "ready", "done", "cancelled", "error")
CARD_OPTIONS = (
    "player_name",
    "scrobble",
    "remove_gone",
    "organize",
    "covers",
    "convert",
    "convert_bitrate",
    "convert_existing",
    "episodes",
)


class Busy(SyncError):
    """The player is in the middle of a sync."""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def looks_like_player(path: Path) -> bool:
    return (path / ROCKBOX_DIR).is_dir() or (path / ".h2sync").is_dir()


def is_mounted_player(path: Path) -> bool:
    """For the folder the NAS mounts players in. A .h2sync folder alone isn't
    enough: it can be left on the NAS's own disk when a player is pulled out."""
    return os.path.ismount(path) or (path / ROCKBOX_DIR).is_dir()


def review_reasons(plan: dict) -> list[str]:
    """Why a plan shouldn't run without someone looking at it first."""
    reasons = []
    if not plan["fits"]:
        reasons.append("it doesn't fit on the card")
    if plan["big_removal"]:
        reasons.append(f"it would remove {plural(plan['deletions'], 'song')}")
    if plan.get("unreadable_names"):
        reasons.append(f"{plural(plan['unreadable_names'], 'file name')} on the card can't be read")
    if plan.get("inherited"):
        reasons.append(f"the choices were made for another server ({plan['inherited']})")
    if plan.get("missing_picks"):
        reasons.append(f"{plural(plan['missing_picks'], "choice isn't", "choices aren't")} on the server any more")
    return reasons


def result_line(result: dict) -> str:
    parts = [
        f"{plural(result.get('downloaded', 0), 'song')} copied",
        f"{result['deleted']} removed" if result.get("deleted") else "",
        f"{plural(result['scrobbled'], 'play')} sent" if result.get("scrobbled") else "",
        f"{result['failed']} failed" if result.get("failed") else "",
    ]
    return ", ".join(p for p in parts if p)


class PlayerStore:
    """Settings H2Sync keeps per player on this computer (not on the card):
    name, whether to sync automatically, when it was last seen and synced."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.data: dict[str, dict[str, Any]] = read_json(path, {})

    def get(self, pid: str) -> dict[str, Any]:
        with self.lock:
            return dict(self.data.get(pid, {}))

    def update(self, pid: str, **values: Any) -> dict[str, Any]:
        with self.lock:
            entry = self.data.setdefault(pid, {"auto_sync": False, "first_seen": now()})
            entry.update(values)
            write_json(self.path, self.data)
            return dict(entry)

    def ids(self) -> list[str]:
        with self.lock:
            return list(self.data)


@dataclass
class Player:
    id: str
    name: str
    path: Path | None
    connected: bool = False
    run: Run | None = None
    library: list[dict] | None = field(default=None, repr=False)
    cache: PlanCache | None = field(default=None, repr=False)
    # Set when an automatic sync stopped for someone to look at the plan.
    review: list[str] | None = None
    new: bool = False

    @property
    def phase(self) -> str:
        return self.run.state["phase"] if self.run else "idle"

    @property
    def busy(self) -> bool:
        return self.run is not None and self.phase not in IDLE_PHASES


class Players:
    def __init__(
        self,
        servers: Settings,
        store: PlayerStore,
        devices_dir: Path | None = None,
        extra_devices: list[Path] | None = None,
        scan_volumes: bool = True,
        notifier: Notifier | None = None,
        api_factory: Callable[[dict], Any] = Subsonic,
    ):
        self.servers = servers
        self.store = store
        self.devices_dir = devices_dir
        self.extra_devices = list(extra_devices or [])
        self.scan_volumes = scan_volumes
        self.notifier = notifier or NoNotifier()
        self.api_factory = api_factory
        self.lock = threading.RLock()
        self.by_id: dict[str, Player] = {}
        for pid in store.ids():
            self.by_id[pid] = Player(pid, store.get(pid).get("name") or "Player", None)

    # ------------------------------------------------ discovery

    def candidates(self) -> list[Path]:
        paths = [p.expanduser() for p in self.extra_devices if p.expanduser().is_dir()]
        if self.devices_dir and self.devices_dir.is_dir():
            for p in sorted(self.devices_dir.iterdir()):
                if p.is_dir() and not p.name.startswith(".") and is_mounted_player(p):
                    paths.append(p)
        if self.scan_volumes:
            # Only cards that are players already: H2Sync never writes to other disks.
            paths += [v["path"] for v in list_volumes() if looks_like_player(v["path"])]
        return list(dict.fromkeys(paths))

    def refresh(self) -> list[Player]:
        """Looks for plugged-in players. Players seen before stay listed as unplugged."""
        found = self.candidates()
        with self.lock:
            seen: set[str] = set()
            for path in found:
                ident = player_identity(path, volume_label(path))
                player = self.by_id.get(ident["id"]) or Player(ident["id"], ident["name"], path)
                player.new = not self.store.get(player.id)
                player.name, player.path, player.connected = ident["name"], path, True
                self.by_id[player.id] = player
                seen.add(player.id)
                self.store.update(player.id, name=player.name, last_seen=now())
            for player in self.by_id.values():
                if player.id not in seen and not player.busy:
                    player.connected = False
                    player.cache = None
            return sorted(self.by_id.values(), key=lambda p: (not p.connected, p.name.casefold()))

    def get(self, pid: str) -> Player:
        with self.lock:
            if pid not in self.by_id:
                raise KeyError(pid)
            return self.by_id[pid]

    def connected(self, pid: str) -> Player:
        player = self.get(pid)
        if not player.connected or player.path is None:
            raise SyncError(f"{player.name} isn't plugged in")
        return player

    # ------------------------------------------------ server

    def server(self) -> dict:
        s = self.servers
        server = s.server(s.data.get("last_server")) or (s.servers[0] if s.servers else None)
        if not server:
            raise SyncError("No server yet: add your Navidrome server first.")
        if not server.get("token"):
            raise SyncError(f"Sign in to {server['name']} again: the saved login is missing.")
        return server

    def api(self) -> Any:
        return self.api_factory(self.server())

    # ------------------------------------------------ runs

    def plan(self, pid: str, wait: bool = False, reuse: bool = False) -> Run:
        """Starts a fresh plan for the player, replacing any plan not yet synced.
        With reuse, what the last plan read from the device and the server is
        used again (for a change of choices). With wait, returns once the plan
        is ready (or failed)."""
        with self.lock:
            player = self.connected(pid)
            if player.busy:
                raise Busy(f"{player.name} is syncing")
            if player.run:
                player.run.cancel_event.set()
            server = self.server()
            assert player.path is not None
            key = server_key(server)
            if not (reuse and player.cache and player.cache.usable_for(key)):
                player.cache = PlanCache(key)
            run = Run(make_cfg(player.path, server), self.api_factory(server), player.cache)
            player.run = run
            player.library = None
            player.review = None
        if wait:
            self._plan(player, run)
        else:
            threading.Thread(target=self._plan, args=(player, run), daemon=True).start()
        return run

    def _plan(self, player: Player, run: Run) -> None:
        try:
            run.build_plan()
        except Exception as exc:
            run.update(error=str(exc), phase="error", step="Failed")
        with self.lock:
            if player.run is run and run.library is not None:
                player.library = run.library

    def sync(self, pid: str, remove_gone: bool | None = None, run_id: str | None = None, wait: bool = False) -> Run:
        """Syncs the plan that's ready. With run_id, only if that is still the plan
        (so what was shown is what syncs)."""
        with self.lock:
            player = self.connected(pid)
            run = player.run
            if run is None or run.state["phase"] != "ready":
                raise SyncError(f"{player.name} has no plan ready: check it again first")
            if run_id is not None and run.id != run_id:
                raise SyncError("The plan changed since you looked at it. Check the changes and sync again.")
            plan = run.state["plan"] or {}
            if not plan.get("fits", True):
                raise SyncError(f"Not enough space on {player.name}")
            if remove_gone is not None:
                run.remove_orphans = remove_gone
            run.update(phase="scrobbles", step="Starting")
            player.review = None
        if wait:
            self._execute(player, run)
        else:
            threading.Thread(target=self._execute, args=(player, run), daemon=True).start()
        return run

    def _execute(self, player: Player, run: Run) -> None:
        player.cache = None
        try:
            run.execute()
        except Exception as exc:
            run.update(error=str(exc), phase="error", step="Failed")
            run.log(f"Error: {exc}", "error")
        if player.path:
            record = load_last_sync(player.path)
            if record:
                self.store.update(player.id, last_sync=record)

    def cancel(self, pid: str) -> None:
        player = self.get(pid)
        if player.run:
            player.run.cancel_event.set()

    def eject(self, pid: str) -> str:
        with self.lock:
            player = self.connected(pid)
            if player.busy:
                raise Busy(f"{player.name} is syncing")
            assert player.path is not None
            if self.devices_dir and player.path.parent == self.devices_dir:
                message = self._request_unmount(player.path)
            else:
                ok, message = eject_device(player.path)
                if not ok:
                    raise SyncError(message)
            player.connected = False
            player.cache = None
            if player.run:
                player.run.update(device={"ejected": True})
            return message

    def _request_unmount(self, path: Path) -> str:
        """The container can't unmount the host's mount: it leaves a request
        that a systemd path unit on the host picks up (see deploy/)."""
        if hasattr(os, "sync"):
            os.sync()
        request = path.parent / EJECT_DIR / path.name
        request.parent.mkdir(exist_ok=True)
        request.write_text(now(), encoding="utf-8")
        return "Unmounting. Unplug the player once it's gone from the list."

    # ------------------------------------------------ plugged in

    def on_connect(self, pid: str) -> None:
        """A player was just plugged in: sync it if it's set to, else plan so
        the page is ready."""
        player = self.get(pid)
        stored = self.store.get(pid)
        if player.new:
            self.notifier.send(
                f"New player: {player.name}", "Open H2Sync to choose its music and turn on automatic sync.", LOW
            )
        try:
            if stored.get("auto_sync"):
                self.autosync(pid)
            else:
                self.plan(pid)
        except SyncError as exc:
            log.warning("%s: %s", player.name, exc)

    def autosync(self, pid: str) -> None:
        """Plan, then sync and eject when the plan is safe to run unattended;
        otherwise leave it for review. Notifies either way."""
        player = self.get(pid)
        name = player.name
        run = self.plan(pid, wait=True)
        if run.state["phase"] != "ready":
            self.notifier.send(f"{name} couldn't sync", run.state.get("error") or "The check failed.", HIGH)
            return
        plan = run.state["plan"]
        reasons = review_reasons(plan)
        if reasons:
            player.review = reasons
            self.notifier.send(
                f"{name} needs a look",
                f"Not synced automatically: {'; '.join(reasons)}. Open H2Sync to check the changes and sync.",
                HIGH,
            )
            return
        if plan["nothing_to_do"]:
            self.eject(pid)
            self.notifier.send(f"{name} is up to date", "Nothing to copy. It's safe to unplug.", LOW)
            return
        run = self.sync(pid, run_id=run.id, wait=True)
        result = run.state.get("result") or {}
        if run.state["phase"] != "done":
            error = run.state.get("error") or "The sync was cancelled."
            self.notifier.send(f"{name} didn't finish syncing", error, HIGH)
            return
        self.eject(pid)
        self.notifier.send(f"{name} synced", f"{result_line(result)}. It's safe to unplug.")

    # ------------------------------------------------ views

    def summary(self, player: Player) -> dict[str, Any]:
        stored = self.store.get(player.id)
        out: dict[str, Any] = {
            "id": player.id,
            "name": player.name,
            "connected": player.connected,
            "path": str(player.path) if player.path else None,
            "phase": player.phase,
            "run_id": player.run.id if player.run else None,
            "auto_sync": bool(stored.get("auto_sync")),
            "review": player.review,
            "last_seen": stored.get("last_seen"),
            "last_sync": stored.get("last_sync"),
            "rockbox": {},
        }
        if player.connected and player.path:
            out["rockbox"] = rockbox_info(player.path)
            out["last_sync"] = load_last_sync(player.path) or out["last_sync"]
        return out

    def detail(self, player: Player) -> dict[str, Any]:
        out = self.summary(player)
        out["state"] = player.run.snapshot() if player.run else None
        plan = (out["state"] or {}).get("plan")
        out["notes"] = plan_notes(plan) if plan else []
        out["selection"] = None
        out["options"] = None
        if player.connected and player.path:
            ds = load_device_settings(player.path)
            try:
                out["selection"] = playlist_selection(ds, self.server())
            except SyncError:
                out["selection"] = None
            out["options"] = {k: ds.get(k) for k in CARD_OPTIONS}
        return out


class Watcher:
    """Checks for players being plugged in or out every few seconds."""

    def __init__(self, players: Players, interval: float = 2.0):
        self.players = players
        self.interval = interval
        self.stop_event = threading.Event()
        self.known: set[str] = set()
        self.thread = threading.Thread(target=self._loop, name="h2sync-watcher", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def check(self) -> list[str]:
        """One look: returns the players that were just plugged in, and handles them."""
        listed = self.players.refresh()
        connected = {p.id for p in listed if p.connected}
        arrived = sorted(connected - self.known)
        self.known = connected
        for pid in arrived:
            threading.Thread(target=self.players.on_connect, args=(pid,), daemon=True).start()
        return arrived

    def _loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.check()
            except Exception:
                log.exception("Looking for players failed")
            self.stop_event.wait(self.interval)
