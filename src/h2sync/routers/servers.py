from fastapi import APIRouter, Depends, HTTPException

from h2sync.deps import AppState, StateDep, require_session
from h2sync.schemas import ServerIn
from h2sync.services.servers import login_token, normalize_url
from h2sync.services.subsonic import Subsonic

router = APIRouter(prefix="/api/servers", tags=["servers"], dependencies=[Depends(require_session)])


def public(server: dict, active: str | None) -> dict:
    return {
        "id": server["id"],
        "name": server["name"],
        "url": server["url"],
        "user": server["user"],
        "signed_in": bool(server.get("token")),
        "active": server["id"] == active,
    }


def active_id(state: AppState) -> str | None:
    s = state.servers
    server = s.server(s.data.get("last_server")) or (s.servers[0] if s.servers else None)
    return server["id"] if server else None


@router.get("")
def list_servers(state: StateDep) -> list[dict]:
    active = active_id(state)
    return [public(s, active) for s in state.servers.servers]


def save(state: AppState, body: ServerIn, existing: dict | None) -> dict:
    url = normalize_url(body.url)
    server = {**(existing or {}), "name": body.name.strip() or "Navidrome", "url": url, "user": body.user.strip()}
    if body.password:
        server["salt"], server["token"] = login_token(body.password)
    elif not (existing and existing.get("token") and existing["url"] == url and existing["user"] == server["user"]):
        raise HTTPException(status_code=422, detail="Enter the password")
    Subsonic(server).ping()
    saved = state.servers.put_server(server)
    state.servers.remember(server=saved)
    return public(saved, saved["id"])


@router.post("", status_code=201)
def add_server(body: ServerIn, state: StateDep) -> dict:
    return save(state, body, None)


@router.put("/{sid}")
def edit_server(sid: str, body: ServerIn, state: StateDep) -> dict:
    existing = state.servers.server(sid)
    if not existing:
        raise HTTPException(status_code=404, detail="No such server")
    return save(state, body, existing)


@router.post("/{sid}/activate")
def activate_server(sid: str, state: StateDep) -> dict:
    server = state.servers.server(sid)
    if not server:
        raise HTTPException(status_code=404, detail="No such server")
    state.servers.remember(server=server)
    return public(server, sid)


@router.delete("/{sid}", status_code=204)
def remove_server(sid: str, state: StateDep) -> None:
    if not state.servers.server(sid):
        raise HTTPException(status_code=404, detail="No such server")
    state.servers.remove_server(sid)
