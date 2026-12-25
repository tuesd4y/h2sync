import asyncio
import json
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from h2sync.deps import AppState, StateDep, require_session
from h2sync.schemas import OptionsIn, SelectionIn, SyncIn
from h2sync.services import library
from h2sync.services.common import SyncError
from h2sync.services.players import CARD_OPTIONS, Player
from h2sync.services.selection import load_device_settings, playlist_selection, save_device_settings, save_selection

router = APIRouter(prefix="/api/players", tags=["players"], dependencies=[Depends(require_session)])

EVENT_INTERVAL_S = 0.3
KEEPALIVE_S = 15.0


def find(state: AppState, pid: str) -> Player:
    try:
        return state.players.get(pid)
    except KeyError:
        raise HTTPException(status_code=404, detail="No such player") from None


@router.get("")
def list_players(state: StateDep) -> list[dict]:
    return [state.players.summary(p) for p in state.players.refresh()]


@router.get("/{pid}")
def player_detail(pid: str, state: StateDep) -> dict:
    return state.players.detail(find(state, pid))


def live(player: Player) -> dict:
    """What changes while a run goes on; the plan itself comes from GET /players/{id}."""
    run = player.run
    return {
        "id": player.id,
        "connected": player.connected,
        "phase": player.phase,
        "run_id": run.id if run else None,
        "has_plan": bool(run and run.state.get("plan")),
        "state": run.snapshot(include_plan=False) if run else None,
    }


@router.get("/{pid}/events")
async def player_events(pid: str, request: Request, state: StateDep) -> StreamingResponse:
    """Server-sent events: the player's live state whenever it changes."""
    player = find(state, pid)

    async def stream() -> AsyncIterator[str]:
        last_key = None
        quiet = 0.0
        while not await request.is_disconnected():
            run = player.run
            key = (run.id if run else None, run.state["version"] if run else None, player.connected)
            if key != last_key:
                last_key, quiet = key, 0.0
                yield f"data: {json.dumps(live(player))}\n\n"
            elif quiet >= KEEPALIVE_S:
                quiet = 0.0
                yield ": keepalive\n\n"
            await asyncio.sleep(EVENT_INTERVAL_S)
            quiet += EVENT_INTERVAL_S

    return StreamingResponse(
        stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    )


@router.post("/{pid}/plan", status_code=202)
def plan(pid: str, state: StateDep) -> dict:
    find(state, pid)
    state.players.plan(pid)
    return live(state.players.get(pid))


@router.post("/{pid}/sync", status_code=202)
def sync(pid: str, body: SyncIn, state: StateDep) -> dict:
    find(state, pid)
    state.players.sync(pid, remove_gone=body.remove_gone, run_id=body.run_id)
    return live(state.players.get(pid))


@router.post("/{pid}/cancel")
def cancel(pid: str, state: StateDep) -> dict:
    find(state, pid)
    state.players.cancel(pid)
    return live(state.players.get(pid))


@router.post("/{pid}/eject")
def eject(pid: str, state: StateDep) -> dict:
    find(state, pid)
    return {"message": state.players.eject(pid)}


def replan_if_idle(state: AppState, player: Player) -> None:
    if not player.busy:
        state.players.plan(player.id, reuse=True)


@router.get("/{pid}/selection")
def get_selection(pid: str, state: StateDep) -> dict:
    player = state.players.connected(find(state, pid).id)
    assert player.path is not None
    return playlist_selection(load_device_settings(player.path), state.players.server())


@router.put("/{pid}/selection")
def put_selection(pid: str, body: SelectionIn, state: StateDep) -> dict:
    player = state.players.connected(find(state, pid).id)
    if player.busy:
        raise SyncError(f"{player.name} is syncing; change the choices when it's done")
    assert player.path is not None
    server = state.players.server()
    changes = body.model_dump(exclude_none=True, exclude={"labels"})
    save_selection(player.path, server, labels=body.labels, **changes)
    replan_if_idle(state, player)
    return playlist_selection(load_device_settings(player.path), server)


@router.put("/{pid}/options")
def put_options(pid: str, body: OptionsIn, state: StateDep) -> dict:
    player = find(state, pid)
    values = body.model_dump(exclude_none=True)
    if "auto_sync" in values:
        state.players.store.update(player.id, auto_sync=values.pop("auto_sync"))
    if values:
        player = state.players.connected(player.id)
        if player.busy:
            raise SyncError(f"{player.name} is syncing; change the options when it's done")
        assert player.path is not None
        ds = load_device_settings(player.path)
        ds.update({k: v for k, v in values.items() if k in CARD_OPTIONS})
        save_device_settings(player.path, ds)
        if "player_name" in values:
            player.name = values["player_name"]
            state.players.store.update(player.id, name=player.name)
        replan_if_idle(state, player)
    return state.players.detail(player)


# ---------------------------------------------------------------- library


def songs_for(state: AppState, player: Player) -> list[dict]:
    if player.library is None:
        player.library = state.players.api().all_songs()
    return player.library


def context(state: AppState, player: Player) -> library.Context:
    player = state.players.connected(player.id)
    assert player.path is not None
    selection = playlist_selection(load_device_settings(player.path), state.players.server())
    return library.Context(selection, player.run.plan_data if player.run else None)


@router.get("/{pid}/library/{kind}")
def library_list(pid: str, kind: str, state: StateDep) -> list[dict]:
    player = find(state, pid)
    if kind not in library.KINDS:
        raise HTTPException(status_code=404, detail=f"Unknown list {kind}: use one of {', '.join(library.KINDS)}")
    ctx = context(state, player)
    if kind == "playlists":
        plan = player.run.state.get("plan") if player.run else None
        return library.playlists(state.players.api().playlists(), plan, ctx)
    songs = songs_for(state, player)
    lists = {
        "artists": library.artists,
        "genres": library.genres,
        "albums": library.albums,
        "books": library.books,
        "shows": library.shows,
    }
    return lists[kind](songs, ctx)


@router.get("/{pid}/library/shows/{show_id}")
def show_episodes(pid: str, show_id: str, state: StateDep) -> list[dict]:
    player = find(state, pid)
    ctx = context(state, player)
    episodes = library.show_episodes(songs_for(state, player), show_id, ctx)
    if not episodes:
        raise HTTPException(status_code=404, detail="No such podcast")
    return episodes


@router.get("/{pid}/library/albums/{album_id}")
def album_tracks(pid: str, album_id: str, state: StateDep) -> list[dict]:
    player = find(state, pid)
    ctx = context(state, player)
    tracks = library.album_tracks(songs_for(state, player), album_id, ctx)
    if not tracks:
        raise HTTPException(status_code=404, detail="No such album")
    return tracks
