"""Notifications about unattended syncs (Gotify)."""

from __future__ import annotations

import logging
from typing import Protocol

import httpx

log = logging.getLogger("h2sync.notify")

LOW, NORMAL, HIGH = 2, 5, 8


class Notifier(Protocol):
    def send(self, title: str, message: str, priority: int = NORMAL) -> None: ...


class NoNotifier:
    def send(self, title: str, message: str, priority: int = NORMAL) -> None:
        log.info("%s: %s", title, message)


class Gotify:
    """Posts to a Gotify server's /message with an application token. A
    failure is logged; it never stops a sync."""

    def __init__(
        self, url: str, token: str, click_url: str | None = None, transport: httpx.BaseTransport | None = None
    ):
        self.url = url.rstrip("/")
        self.token = token
        self.click_url = click_url
        self.client = httpx.Client(transport=transport, timeout=10.0)

    def send(self, title: str, message: str, priority: int = NORMAL) -> None:
        body: dict = {"title": title, "message": message, "priority": priority}
        if self.click_url:
            body["extras"] = {"client::notification": {"click": {"url": self.click_url}}}
        try:
            r = self.client.post(f"{self.url}/message", params={"token": self.token}, json=body)
            r.raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("Couldn't send the notification “%s”: %s", title, exc)
