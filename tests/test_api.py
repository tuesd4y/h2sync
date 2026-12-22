import json
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pytest_httpserver import HTTPServer

from h2sync.app import create_app
from h2sync.config import Config
from h2sync.services import run as h2run
from tests.fakes import STARS, FakeSubsonic, NavidromeHandler, library


@pytest.fixture
def fake() -> FakeSubsonic:
    return FakeSubsonic(library(), starred=STARS, playlists={"Morning run": ["s1", "s6"]})


@pytest.fixture
def navidrome(httpserver: HTTPServer, fake: FakeSubsonic) -> str:
    httpserver.expect_request(NavidromeHandler.PATH).respond_with_handler(NavidromeHandler(fake, token=None, salt=None))
    return httpserver.url_for("").rstrip("/")


@pytest.fixture
def card(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(h2run, "link_info", lambda path: {})
    monkeypatch.setattr(h2run, "measure_device_write", lambda path: None)
    card = tmp_path / "F20"
    (card / ".rockbox").mkdir(parents=True)
    return card


def make_client(tmp_path: Path, card: Path, **config) -> TestClient:
    cfg = Config(home=tmp_path / "home", extra_devices=[card], scan_volumes=False, **config)
    return TestClient(create_app(cfg))


@pytest.fixture
def client(tmp_path: Path, card: Path) -> TestClient:
    return make_client(tmp_path, card)


@pytest.fixture
def signed_in(client: TestClient, navidrome: str) -> TestClient:
    r = client.post("/api/servers", json={"name": "Home", "url": navidrome, "user": "me", "password": "pw"})
    assert r.status_code == 201, r.text
    return client


def player_id(client: TestClient) -> str:
    players = client.get("/api/players").json()
    assert len(players) == 1
    return players[0]["id"]


def wait(client: TestClient, pid: str, *phases: str, timeout: float = 10) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        detail = client.get(f"/api/players/{pid}").json()
        if detail["phase"] in phases:
            return detail
        time.sleep(0.05)
    raise AssertionError(f"still {detail['phase']}: {detail['state'] and detail['state']['error']}")


def test_health_and_page(client: TestClient) -> None:
    assert client.get("/api/health").json() == {"status": "ok"}
    assert "H2Sync" in client.get("/").text
    page = client.get("/")
    assert page.headers["cache-control"] == "no-cache"
    assets = re.findall(r'"(app\.(?:css|js)\?v=\w{12})"', page.text)
    assert len(assets) == 2
    for asset in assets:
        assert client.get(f"/{asset}").headers["cache-control"] == "no-cache"
    manifest = client.get("/manifest.webmanifest")
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    assert manifest.json()["display"] == "standalone"
    assert client.get("/icon-192.png").content[:4] == b"\x89PNG"


def test_server_login_is_checked(client: TestClient, navidrome: str, monkeypatch) -> None:
    # The fake accepts any salted token for "me" only.
    r = client.post("/api/servers", json={"url": navidrome, "user": "someone", "password": "pw"})
    assert r.status_code == 409
    assert "rejected the login for someone" in r.json()["detail"]
    assert client.get("/api/servers").json() == []


def test_servers(signed_in: TestClient, navidrome: str) -> None:
    servers = signed_in.get("/api/servers").json()
    assert [(s["name"], s["user"], s["active"], s["signed_in"]) for s in servers] == [("Home", "me", True, True)]
    assert "token" not in servers[0]
    sid = servers[0]["id"]
    r = signed_in.put(f"/api/servers/{sid}", json={"name": "NAS", "url": navidrome, "user": "me"})
    assert r.status_code == 200 and r.json()["name"] == "NAS"


def test_player_is_found_and_identified(signed_in: TestClient, card: Path) -> None:
    players = signed_in.get("/api/players").json()
    assert [(p["name"], p["connected"], p["auto_sync"]) for p in players] == [("F20", True, False)]
    assert (card / ".h2sync" / "device.json").exists()
    detail = signed_in.get(f"/api/players/{players[0]['id']}").json()
    assert detail["options"]["scrobble"] is True
    assert detail["selection"]["artists"] == []


def test_choose_plan_sync(signed_in: TestClient, card: Path) -> None:
    pid = player_id(signed_in)
    r = signed_in.put(f"/api/players/{pid}/selection", json={"artists": ["ar-ph"], "names": ["Morning run"]})
    assert r.status_code == 200, r.text
    assert r.json()["artists"] == ["ar-ph"]
    detail = wait(signed_in, pid, "ready")
    plan = detail["state"]["plan"]
    assert plan["downloads"] == 3  # Dummy (2) + Airbag from the playlist
    assert plan["capacity"]["after"]["music"] == plan["download_bytes"]

    artists = {a["name"]: a for a in signed_in.get(f"/api/players/{pid}/library/artists").json()}
    assert artists["Portishead"]["chosen"] is True
    assert (artists["Portishead"]["after_sync"], artists["Portishead"]["on_card"]) == (2, 0)
    assert artists["Radiohead"]["reasons"] == ["playlists"]
    playlists = signed_in.get(f"/api/players/{pid}/library/playlists").json()
    assert [(p["name"], p["chosen"], p["tracks"]) for p in playlists] == [("Morning run", True, 2)]

    r = signed_in.post(f"/api/players/{pid}/sync", json={})
    assert r.status_code == 202, r.text
    detail = wait(signed_in, pid, "done")
    assert detail["last_sync"]["downloaded"] == 3
    assert (card / "Playlists" / "Morning run.m3u8").exists()

    signed_in.post(f"/api/players/{pid}/plan", json={})
    wait(signed_in, pid, "ready")
    albums = {a["name"]: a for a in signed_in.get(f"/api/players/{pid}/library/albums").json()}
    assert (albums["Dummy"]["on_card"], albums["Dummy"]["tracks"]) == (2, 2)
    tracks = signed_in.get(f"/api/players/{pid}/library/albums/al-ok").json()
    assert [(t["title"], t["on_card"]) for t in tracks] == [("Airbag", 1), ("Paranoid Android", 0)]


def test_genres_and_starred_lists(signed_in: TestClient) -> None:
    pid = player_id(signed_in)
    signed_in.put(f"/api/players/{pid}/selection", json={"genres": ["trip-hop"], "starred": True})
    wait(signed_in, pid, "ready")
    genres = {g["name"]: g for g in signed_in.get(f"/api/players/{pid}/library/genres").json()}
    assert genres["Trip‐Hop"]["chosen"] is True
    assert genres["Jazz"]["reasons"] == ["starred"]  # Sour Times is on starred album Dummy


def test_sync_needs_a_ready_plan(signed_in: TestClient) -> None:
    pid = player_id(signed_in)
    r = signed_in.post(f"/api/players/{pid}/sync", json={})
    assert r.status_code == 409
    assert "no plan ready" in r.json()["detail"]


def test_options(signed_in: TestClient, card: Path) -> None:
    pid = player_id(signed_in)
    r = signed_in.put(f"/api/players/{pid}/options", json={"auto_sync": True, "scrobble": False, "player_name": "Run"})
    assert r.status_code == 200, r.text
    detail = r.json()
    assert (detail["auto_sync"], detail["options"]["scrobble"], detail["name"]) == (True, False, "Run")
    assert json.loads((card / ".h2sync" / "device.json").read_text())["scrobble"] is False
    assert "auto_sync" not in json.loads((card / ".h2sync" / "device.json").read_text())


def test_unknown_player_and_list(signed_in: TestClient) -> None:
    assert signed_in.get("/api/players/nope").status_code == 404
    pid = player_id(signed_in)
    assert signed_in.get(f"/api/players/{pid}/library/moods").status_code == 404


def test_events_stream_the_state(signed_in: TestClient) -> None:
    pid = player_id(signed_in)
    signed_in.post(f"/api/players/{pid}/plan", json={})
    with signed_in.stream("GET", f"/api/players/{pid}/events") as stream:
        line = next(line for line in stream.iter_lines() if line.startswith("data: "))
    event = json.loads(line[len("data: ") :])
    assert event["id"] == pid and event["run_id"]
    assert "plan" not in event["state"]


def test_changes_must_come_from_the_page(signed_in: TestClient) -> None:
    pid = player_id(signed_in)
    r = signed_in.post(f"/api/players/{pid}/plan", json={}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = signed_in.post(f"/api/players/{pid}/plan", data={"x": "1"})
    assert r.status_code == 403
    r = signed_in.post(f"/api/players/{pid}/plan", json={}, headers={"Origin": "http://testserver"})
    assert r.status_code == 202


def test_password(tmp_path: Path, card: Path) -> None:
    secret = tmp_path / "password"
    secret.write_text("hunter2\n")
    client = make_client(tmp_path, card, password_file=secret)
    assert client.get("/api/session").json() == {"required": True, "signed_in": False}
    assert client.get("/api/players").status_code == 401
    assert client.post("/api/session", json={"password": "nope"}).status_code == 401
    assert client.post("/api/session", json={"password": "hunter2"}).status_code == 200
    assert client.get("/api/players").status_code == 200
    # Still signed in with a fresh app on the same home (container restart).
    again = make_client(tmp_path, card, password_file=secret)
    again.cookies = client.cookies
    assert again.get("/api/players").status_code == 200


def test_sync_only_the_plan_that_was_shown(signed_in: TestClient) -> None:
    pid = player_id(signed_in)
    signed_in.put(f"/api/players/{pid}/selection", json={"genres": ["Jazz"]})
    shown = wait(signed_in, pid, "ready")["run_id"]
    signed_in.put(f"/api/players/{pid}/selection", json={"genres": ["Rock"]})
    current = wait(signed_in, pid, "ready")
    assert current["run_id"] != shown
    r = signed_in.post(f"/api/players/{pid}/sync", json={"run_id": shown})
    assert r.status_code == 409
    assert "plan changed" in r.json()["detail"]
    r = signed_in.post(f"/api/players/{pid}/sync", json={"run_id": current["run_id"]})
    assert r.status_code == 202
    assert wait(signed_in, pid, "done")["last_sync"]["downloaded"] == 4
