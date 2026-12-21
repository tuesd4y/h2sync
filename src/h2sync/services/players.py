"""Players: the cards H2Sync knows, whether they're plugged in, and the run
(plan, then sync) for each one."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from h2sync.services.common import ROCKBOX_DIR, SyncError, read_json, write_json
from h2sync.services.device import eject_device, list_volumes, load_last_sync, rockbox_info, volume_label
from h2sync.services.report import plan_notes
from h2sync.services.run import Run, plan_worker, start_execution
from h2sync.services.selection import load_device_settings, make_cfg, player_identity, playlist_selection
from h2sync.services.servers import Settings
from h2sync.services.subsonic import Subsonic

PLAYERS_REL = "players.json"
IDLE_PHASES = ("planning", "ready", "done", "cancelled", "error")


class Busy(SyncError):
    """The player is in the middle of a sync."""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def looks_like_player(path: Path) -> bool:
    return (path / ROCKBOX_DIR).is_dir() or (path / ".h2sync").is_dir()


class PlayerStore:
    """Settings H2Sync keeps per player on this computer (not on the card):
    name, whether to sync automatically, when it was last seen."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.data: dict[str, dict[str, Any]] = read_json(path, {})

    def get(self, pid: str) -> dict[str, Any]:
        with self.lock:
            return dict(self.data.get(pid, {}))

    def update(self, pid: str, **values: Any) -> dict[str, Any]:
        with self.lock:
            entry = self.data.setdefault(pid, {"auto_sync": False})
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
    ):
        self.servers = servers
        self.store = store
        self.devices_dir = devices_dir
        self.extra_devices = list(extra_devices or [])
        self.scan_volumes = scan_volumes
        self.lock = threading.RLock()
        self.by_id: dict[str, Player] = {}
        for pid in store.ids():
            self.by_id[pid] = Player(pid, store.get(pid).get("name") or "Player", None)

    # ------------------------------------------------ discovery

    def candidates(self) -> list[Path]:
        paths = [p.expanduser() for p in self.extra_devices if p.expanduser().is_dir()]
        if self.devices_dir and self.devices_dir.is_dir():
            for p in sorted(self.devices_dir.iterdir()):
                if p.is_dir() and not p.name.startswith(".") and (os.path.ismount(p) or looks_like_player(p)):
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
                player.name, player.path, player.connected = ident["name"], path, True
                self.by_id[player.id] = player
                seen.add(player.id)
                self.store.update(player.id, name=player.name, last_seen=now())
            for player in self.by_id.values():
                if player.id not in seen and not player.busy:
                    player.connected = False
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

    def api(self) -> Subsonic:
        return Subsonic(self.server())

    # ------------------------------------------------ runs

    def plan(self, pid: str) -> Run:
        """Starts a fresh plan for the player, replacing any plan not yet synced."""
        with self.lock:
            player = self.connected(pid)
            if player.busy:
                raise Busy(f"{player.name} is syncing")
            if player.run:
                player.run.cancel_event.set()
            server = self.server()
            assert player.path is not None
            run = Run(make_cfg(player.path, server), Subsonic(server))
            player.run = run
            player.library = None
        threading.Thread(target=self._plan, args=(player, run), daemon=True).start()
        return run

    def _plan(self, player: Player, run: Run) -> None:
        plan_worker(run)
        with self.lock:
            if player.run is run and run.library is not None:
                player.library = run.library

    def sync(self, pid: str, remove_gone: bool | None = None, run_id: str | None = None) -> Run:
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
        start_execution(run)
        return run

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
            ok, message = eject_device(player.path)
            if not ok:
                raise SyncError(message)
            player.connected = False
            if player.run:
                player.run.update(device={"ejected": True})
            return message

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


CARD_OPTIONS = ("player_name", "scrobble", "remove_gone", "organize", "covers")
