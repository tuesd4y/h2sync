"""Notifications about unattended syncs (ntfy, Gotify)."""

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


class Ntfy:
    """Publishes to an ntfy topic. The free ntfy.sh server and its iPhone and
    Android apps work without an account; the topic name is the secret."""

    def __init__(
        self,
        server: str,
        topic: str,
        token: str | None = None,
        click_url: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        self.server = server.rstrip("/")
        self.topic = topic
        self.click_url = click_url
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.client = httpx.Client(transport=transport, timeout=10.0, headers=headers)

    @staticmethod
    def priority(priority: int) -> int:
        return 2 if priority <= LOW else 3 if priority <= NORMAL else 4

    def send(self, title: str, message: str, priority: int = NORMAL) -> None:
        body: dict = {"topic": self.topic, "title": title, "message": message, "priority": self.priority(priority)}
        if self.click_url:
            body["click"] = self.click_url
        try:
            r = self.client.post(self.server, json=body)
            r.raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("Couldn't send the notification “%s”: %s", title, exc)


class Notifiers:
    def __init__(self, notifiers: list[Notifier]):
        self.notifiers = notifiers

    def send(self, title: str, message: str, priority: int = NORMAL) -> None:
        for notifier in self.notifiers:
            notifier.send(title, message, priority)


def build_notifier(
    *,
    ntfy_server: str,
    ntfy_topic: str | None,
    ntfy_token: str | None,
    gotify_url: str | None,
    gotify_token: str | None,
    click_url: str | None,
) -> Notifier:
    notifiers: list[Notifier] = []
    if ntfy_topic:
        notifiers.append(Ntfy(ntfy_server, ntfy_topic, ntfy_token, click_url=click_url))
    if gotify_url and gotify_token:
        notifiers.append(Gotify(gotify_url, gotify_token, click_url=click_url))
    if not notifiers:
        return NoNotifier()
    return notifiers[0] if len(notifiers) == 1 else Notifiers(notifiers)
