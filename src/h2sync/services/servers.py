from __future__ import annotations

import hashlib
import secrets
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from h2sync.services.common import SETTINGS_REL, read_json, write_json


class Settings:
    """Servers and last choices, kept in the H2Sync home folder.

    A server's password is never stored: Subsonic token login takes
    md5(password + salt) with the salt, so that pair is saved instead. It works
    as a login until the Navidrome password is changed."""

    def __init__(self, home: Path):
        self.home = home
        self.path = home / SETTINGS_REL
        self.data: dict[str, Any] = {"servers": [], "last_server": None, "last_device": None}
        self.data.update(read_json(self.path, {}))

    def save(self) -> None:
        write_json(self.path, self.data)

    @property
    def servers(self) -> list[dict]:
        return self.data["servers"]

    def server(self, ref: str | None) -> dict | None:
        for s in self.servers:
            if ref in (s["id"], s["name"]):
                return s
        return None

    def put_server(self, server: dict) -> dict:
        server.setdefault("id", uuid.uuid4().hex[:12])
        self.data["servers"] = [s for s in self.servers if s["id"] != server["id"]] + [server]
        self.save()
        return server

    def remove_server(self, sid: str) -> None:
        self.data["servers"] = [s for s in self.servers if s["id"] != sid]
        if self.data["last_server"] == sid:
            self.data["last_server"] = None
        self.save()

    def remember(self, device: Path | None = None, server: dict | None = None) -> None:
        if device is not None:
            self.data["last_device"] = str(device)
        if server is not None:
            self.data["last_server"] = server["id"]
        self.save()


def login_token(password: str) -> tuple[str, str]:
    salt = secrets.token_hex(8)
    return salt, hashlib.md5((password + salt).encode("utf-8")).hexdigest()


def normalize_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if url and "://" not in url:
        url = "http://" + url
    return url


def server_key(server: dict) -> str:
    """Names a server account independently of any settings file, so a
    device's playlist choices survive being synced from another H2Sync copy."""
    return f"{server['user']}@{urllib.parse.urlsplit(server['url']).netloc}"
