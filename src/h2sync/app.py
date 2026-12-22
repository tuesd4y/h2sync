import hashlib
import logging
import mimetypes
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from h2sync.config import Config, get_config
from h2sync.deps import AppState
from h2sync.routers import players, servers, session
from h2sync.services.common import SyncError
from h2sync.services.players import Busy, Watcher

WEB_DIR = Path(__file__).parent / "web"
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
mimetypes.add_type("application/manifest+json", ".webmanifest")

log = logging.getLogger("h2sync")


def index_page() -> str:
    """The page, with each script and stylesheet address carrying a hash of its
    content: a browser can't pair a new page with an old copy it saved."""
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    for name in ("app.css", "app.js"):
        digest = hashlib.sha256((WEB_DIR / name).read_bytes()).hexdigest()[:12]
        html = html.replace(f'"{name}"', f'"{name}?v={digest}"')
    return html


def same_site(request: Request, allowed: list[str]) -> bool:
    """Changes must come from this page: a same-host Origin (when the browser
    sends one) and a JSON body, which other sites can't send without asking."""
    origin = request.headers.get("origin")
    if origin:
        hosts = {request.headers.get("host"), request.headers.get("x-forwarded-host")}
        if urlsplit(origin).netloc not in hosts and origin.rstrip("/") not in allowed:
            return False
    content_type = request.headers.get("content-type", "").split(";")[0].strip()
    return content_type == "application/json"


def create_app(config: Config | None = None) -> FastAPI:
    config = config or get_config()
    state = AppState(config)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        watcher = Watcher(state.players, config.watch_interval) if config.watch else None
        if watcher:
            watcher.start()
        yield
        if watcher:
            watcher.stop()

    app = FastAPI(
        title="H2Sync", version="0.2.0", docs_url="/api/docs", openapi_url="/api/openapi.json", lifespan=lifespan
    )
    app.state.h2sync = state
    allowed = [o.rstrip("/") for o in config.allowed_origins]

    @app.middleware("http")
    async def guard_changes(request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.method not in SAFE_METHODS and request.url.path.startswith("/api/"):
            if not same_site(request, allowed):
                return JSONResponse({"detail": "Changes must come from the H2Sync page, as JSON"}, status_code=403)
        response = await call_next(request)
        if not request.url.path.startswith("/api/"):
            # Browsers check for a newer page, script and stylesheet each time,
            # so an update never mixes old and new ones.
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.exception_handler(Busy)
    async def busy(request: Request, exc: Busy) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(SyncError)
    async def sync_error(request: Request, exc: SyncError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.get("/api/health", tags=["health"])
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/api/info", tags=["health"])
    def info() -> dict:
        return {"version": app.version, "nas": config.devices_dir is not None}

    app.include_router(session.router)
    app.include_router(servers.router)
    app.include_router(players.router)
    if WEB_DIR.is_dir():

        @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
        @app.api_route("/index.html", methods=["GET", "HEAD"], include_in_schema=False)
        def index() -> HTMLResponse:
            return HTMLResponse(index_page())

        app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app
