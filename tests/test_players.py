import json
import shutil
from pathlib import Path

import pytest
from pytest_httpserver import HTTPServer

from h2sync.services import run as h2run
from h2sync.services.notify import HIGH, LOW, Gotify, NoNotifier, Notifiers, Ntfy, build_notifier
from h2sync.services.players import EJECT_DIR, Players, PlayerStore, Watcher, review_reasons
from h2sync.services.selection import load_device_settings, save_device_settings, save_selection
from h2sync.services.servers import Settings
from tests.fakes import SERVER, FakeSubsonic, library, song


class Recorder:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, int]] = []

    def send(self, title: str, message: str, priority: int = 5) -> None:
        self.sent.append((title, message, priority))

    @property
    def titles(self) -> list[str]:
        return [t for t, _, _ in self.sent]


@pytest.fixture(autouse=True)
def no_hardware(monkeypatch) -> None:
    monkeypatch.setattr(h2run, "link_info", lambda path: {})
    monkeypatch.setattr(h2run, "measure_device_write", lambda path: None)


@pytest.fixture
def devices(tmp_path: Path) -> Path:
    d = tmp_path / "devices"
    (d / "1234-ABCD" / ".rockbox").mkdir(parents=True)
    return d


@pytest.fixture
def card(devices: Path) -> Path:
    return devices / "1234-ABCD"


@pytest.fixture
def fake() -> FakeSubsonic:
    return FakeSubsonic(library())


@pytest.fixture
def notifier() -> Recorder:
    return Recorder()


@pytest.fixture
def players(tmp_path: Path, devices: Path, fake: FakeSubsonic, notifier: Recorder) -> Players:
    servers = Settings(tmp_path / "home")
    servers.remember(server=servers.put_server(dict(SERVER)))
    return Players(
        servers,
        PlayerStore(tmp_path / "home" / "players.json"),
        devices_dir=devices,
        scan_volumes=False,
        notifier=notifier,
        api_factory=lambda server: fake,
    )


def connect(players: Players) -> str:
    listed = players.refresh()
    assert len(listed) == 1 and listed[0].connected
    return listed[0].id


def music(card: Path) -> list[str]:
    return sorted(p.name for p in (card / "Music").rglob("*.mp3")) if (card / "Music").exists() else []


def test_without_auto_sync_it_only_plans(players: Players, card: Path, notifier: Recorder) -> None:
    pid = connect(players)
    save_selection(card, SERVER, genres=["Jazz"])
    players.on_connect(pid)
    run = players.plan(pid, wait=True)
    assert run.state["phase"] == "ready"
    assert music(card) == []
    assert notifier.titles == ["New player: 1234-ABCD"]


def test_changing_choices_reuses_what_was_read(players: Players, card: Path, fake: FakeSubsonic, monkeypatch) -> None:
    reads = {"library": 0, "speed": 0}
    all_songs = fake.all_songs

    def counting_library():
        reads["library"] += 1
        return all_songs()

    def counting_speed(path):
        reads["speed"] += 1

    monkeypatch.setattr(fake, "all_songs", counting_library)
    monkeypatch.setattr(h2run, "measure_device_write", counting_speed)
    pid = connect(players)
    players.plan(pid, wait=True)
    save_selection(card, SERVER, artists=["ar-ph"])
    run = players.plan(pid, wait=True, reuse=True)
    assert reads == {"library": 1, "speed": 1}
    assert run.state["plan"]["downloads"] == 2

    players.sync(pid, wait=True)
    players.plan(pid, wait=True, reuse=True)
    assert reads == {"library": 2, "speed": 2}
    players.plan(pid, wait=True)
    assert reads == {"library": 3, "speed": 3}


def test_auto_sync_syncs_ejects_and_notifies(players: Players, card: Path, devices: Path, notifier: Recorder) -> None:
    pid = connect(players)
    players.store.update(pid, auto_sync=True)
    save_selection(card, SERVER, artists=["ar-ph"])
    players.autosync(pid)
    assert music(card) == ["01 - Roads.mp3", "02 - Sour Times.mp3"]
    assert (devices / EJECT_DIR / "1234-ABCD").exists()
    assert notifier.sent[-1][0] == "1234-ABCD synced"
    assert notifier.sent[-1][1] == "2 songs copied. It's safe to unplug."
    assert players.store.get(pid)["last_sync"]["downloaded"] == 2
    assert players.get(pid).connected is False


def test_nothing_to_do_ejects_quietly(players: Players, card: Path, devices: Path, notifier: Recorder) -> None:
    pid = connect(players)
    players.autosync(pid)
    assert (devices / EJECT_DIR / "1234-ABCD").exists()
    assert notifier.sent[-1][:2] == ("1234-ABCD is up to date", "Nothing to copy. It's safe to unplug.")


def test_a_big_removal_waits_for_review(tmp_path: Path, card: Path, devices: Path, notifier: Recorder) -> None:
    many = FakeSubsonic([song(f"m{i}", f"Song {i}", "al-big", "Big", [("ar-b", "Band")], ["Rock"]) for i in range(60)])
    servers = Settings(tmp_path / "home")
    servers.remember(server=servers.put_server(dict(SERVER)))
    players = Players(
        servers,
        PlayerStore(tmp_path / "home" / "players.json"),
        devices_dir=devices,
        scan_volumes=False,
        notifier=notifier,
        api_factory=lambda server: many,
    )
    pid = connect(players)
    save_selection(card, SERVER, artists=["ar-b"])
    players.autosync(pid)
    assert len(music(card)) == 60
    shutil.rmtree(devices / EJECT_DIR)
    players.refresh()

    save_selection(card, SERVER, artists=[])
    players.autosync(pid)
    assert len(music(card)) == 60, "nothing is removed without a look"
    assert players.get(pid).review == ["it would remove 60 songs"]
    assert notifier.sent[-1][0] == "1234-ABCD needs a look"
    assert not (devices / EJECT_DIR).exists()

    players.sync(pid, wait=True)
    assert music(card) == []
    assert players.get(pid).review is None


def test_choices_from_another_server_wait_for_review(players: Players, card: Path, notifier: Recorder) -> None:
    pid = connect(players)
    other = {**SERVER, "url": "http://old-server.test"}
    save_selection(card, other, genres=["Jazz"])
    players.autosync(pid)
    assert music(card) == []
    assert players.get(pid).review == ["the choices were made for another server (me@old-server.test)"]


def test_review_reasons() -> None:
    plan = {"fits": True, "big_removal": False, "deletions": 0, "inherited": None, "missing_picks": 0}
    assert review_reasons(plan) == []
    assert review_reasons({**plan, "fits": False, "missing_picks": 2}) == [
        "it doesn't fit on the card",
        "2 choices aren't on the server any more",
    ]


def test_watcher_notices_plugging_in_and_out(players: Players, devices: Path, monkeypatch) -> None:
    connected: list[str] = []
    monkeypatch.setattr(players, "on_connect", connected.append)
    watcher = Watcher(players)
    first = watcher.check()
    assert len(first) == 1
    assert watcher.check() == []
    moved = devices.parent / "away"
    (devices / "1234-ABCD").rename(moved)
    assert watcher.check() == []
    assert players.get(first[0]).connected is False
    moved.rename(devices / "1234-ABCD")
    assert watcher.check() == first


def test_eject_on_the_nas_asks_the_host(players: Players, devices: Path) -> None:
    pid = connect(players)
    message = players.eject(pid)
    assert "Unmounting" in message
    assert (devices / EJECT_DIR / "1234-ABCD").read_text().endswith("+00:00")


def test_card_options_survive_on_the_card(players: Players, card: Path) -> None:
    pid = connect(players)
    ds = load_device_settings(card)
    ds["scrobble"] = False
    save_device_settings(card, ds)
    assert players.detail(players.get(pid))["options"]["scrobble"] is False
    assert json.loads((card / ".h2sync" / "device.json").read_text())["player_id"] == pid


def test_gotify(httpserver: HTTPServer) -> None:
    httpserver.expect_request("/message", method="POST", query_string="token=app-token").respond_with_json({"id": 1})
    Gotify(httpserver.url_for(""), "app-token", click_url="https://h2sync.example.ts.net").send(
        "F20 synced", "2 songs", 5
    )
    body = json.loads(httpserver.log[0][0].data)
    assert body == {
        "title": "F20 synced",
        "message": "2 songs",
        "priority": 5,
        "extras": {"client::notification": {"click": {"url": "https://h2sync.example.ts.net"}}},
    }


def test_gotify_failure_doesnt_raise(httpserver: HTTPServer) -> None:
    httpserver.expect_request("/message").respond_with_data("no", status=401)
    Gotify(httpserver.url_for(""), "wrong").send("F20 synced", "2 songs")


def test_ntfy(httpserver: HTTPServer) -> None:
    httpserver.expect_request("/", method="POST").respond_with_json({"id": "x"})
    Ntfy(httpserver.url_for("/"), "h2sync-secret-topic", click_url="https://h2sync.example.ts.net").send(
        "F20 needs a look", "47 songs would be removed", HIGH
    )
    request = httpserver.log[0][0]
    assert "Authorization" not in request.headers
    assert json.loads(request.data) == {
        "topic": "h2sync-secret-topic",
        "title": "F20 needs a look",
        "message": "47 songs would be removed",
        "priority": 4,
        "click": "https://h2sync.example.ts.net",
    }


def test_ntfy_token_and_failure(httpserver: HTTPServer) -> None:
    httpserver.expect_request("/").respond_with_data("no", status=403)
    Ntfy(httpserver.url_for("/"), "topic", token="tk_abc").send("F20 synced", "2 songs", LOW)
    request = httpserver.log[0][0]
    assert request.headers["Authorization"] == "Bearer tk_abc"
    assert json.loads(request.data)["priority"] == 2


def test_build_notifier() -> None:
    common = {"ntfy_server": "https://ntfy.sh", "ntfy_token": None, "click_url": None}
    assert isinstance(build_notifier(ntfy_topic=None, gotify_url=None, gotify_token=None, **common), NoNotifier)
    assert isinstance(build_notifier(ntfy_topic="t", gotify_url=None, gotify_token=None, **common), Ntfy)
    assert isinstance(build_notifier(ntfy_topic=None, gotify_url="http://g", gotify_token="x", **common), Gotify)
    both = build_notifier(ntfy_topic="t", gotify_url="http://g", gotify_token="x", **common)
    assert isinstance(both, Notifiers) and len(both.notifiers) == 2
