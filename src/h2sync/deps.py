import hashlib
import hmac
import secrets
from pathlib import Path
from typing import Annotated

from fastapi import Depends, HTTPException, Request

from h2sync.config import Config
from h2sync.services.notify import Notifier, build_notifier
from h2sync.services.players import PLAYERS_REL, Players, PlayerStore
from h2sync.services.servers import Settings

SESSION_COOKIE = "h2sync_session"


def load_secret(home: Path) -> bytes:
    """Signs session cookies; kept so a restart doesn't sign everyone out."""
    path = home / "settings" / "secret"
    try:
        return bytes.fromhex(path.read_text().strip())
    except (OSError, ValueError):
        secret = secrets.token_bytes(32)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secret.hex())
        path.chmod(0o600)
        return secret


class AppState:
    def __init__(self, config: Config):
        home = config.home_dir
        self.config = config
        self.servers = Settings(home)
        self.notifier: Notifier = build_notifier(
            ntfy_server=config.ntfy_server_url,
            ntfy_topic=config.ntfy_topic(),
            ntfy_token=config.ntfy_token(),
            gotify_url=config.gotify_url,
            gotify_token=config.gotify_token(),
            click_url=config.public_url,
        )
        self.players = Players(
            self.servers,
            PlayerStore(home / PLAYERS_REL),
            devices_dir=config.devices_dir,
            extra_devices=config.extra_devices,
            scan_volumes=config.scan_volumes,
            notifier=self.notifier,
        )
        self.password = config.password()
        self.secret = load_secret(home)

    def session_value(self) -> str:
        assert self.password is not None
        return hmac.new(self.secret, b"session:" + self.password.encode(), hashlib.sha256).hexdigest()

    def signed_in(self, request: Request) -> bool:
        if self.password is None:
            return True
        return hmac.compare_digest(request.cookies.get(SESSION_COOKIE, ""), self.session_value())


def get_state(request: Request) -> AppState:
    return request.app.state.h2sync


def require_session(request: Request) -> None:
    if not get_state(request).signed_in(request):
        raise HTTPException(status_code=401, detail="Sign in first")


StateDep = Annotated[AppState, Depends(get_state)]
