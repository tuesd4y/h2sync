from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Config(BaseSettings):
    """Settings for `h2sync serve`, from H2SYNC_* environment variables."""

    model_config = SettingsConfigDict(env_prefix="H2SYNC_", env_file=".env", extra="ignore")

    # Servers, logins and per-player NAS settings live here.
    home: Path = Path("~/.config/h2sync")
    host: str = "127.0.0.1"
    port: int = 8080
    log_level: str = "INFO"
    # NAS: every folder under this one that is a mount point (or holds a
    # Rockbox player) is a player. Laptop: leave empty, volumes are found.
    devices_dir: Path | None = None
    # Folders to treat as players in addition to the ones found.
    extra_devices: list[Path] = []
    # Look for players among the computer's mounted volumes (laptop).
    scan_volumes: bool = True
    # When set, the UI and API ask for this password (a file, so it can be a
    # Docker or Ansible secret). Leave unset on a laptop bound to 127.0.0.1.
    password_file: Path | None = None
    # Origins allowed to send changes besides the page's own host, e.g.
    # "https://h2sync.example.ts.net" when a proxy rewrites the Host header.
    allowed_origins: list[str] = []
    # Watch for players being plugged in (and sync the ones set to sync automatically).
    watch: bool = True
    watch_interval: float = 2.0
    # Gotify, for notifications about automatic syncs. The token is an
    # application token, read from a file so it can be a secret.
    gotify_url: str | None = None
    gotify_token_file: Path | None = None
    # Where the page is reached from a phone; notifications open it.
    public_url: str | None = None

    @field_validator("devices_dir", "password_file", "gotify_url", "gotify_token_file", "public_url", mode="before")
    @classmethod
    def empty_is_unset(cls, value: object) -> object:
        """An empty environment variable (as Ansible or compose may pass) means not set."""
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def home_dir(self) -> Path:
        return self.home.expanduser()

    def gotify_token(self) -> str | None:
        if self.gotify_token_file is None:
            return None
        return self.gotify_token_file.expanduser().read_text(encoding="utf-8").strip() or None

    def password(self) -> str | None:
        if self.password_file is None:
            return None
        return self.password_file.expanduser().read_text(encoding="utf-8").strip() or None


@lru_cache
def get_config() -> Config:
    return Config()
