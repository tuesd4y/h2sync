import socket
from pathlib import Path

import pytest
from pytest_httpserver import HTTPServer

from h2sync.services import run as h2run
from h2sync.services import subsonic as h2subsonic
from h2sync.services.common import SyncError
from h2sync.services.run import Run
from h2sync.services.selection import make_cfg, save_selection
from h2sync.services.subsonic import Subsonic
from tests.fakes import SERVER, STARS, FakeSubsonic, NavidromeHandler, library


@pytest.fixture
def fake() -> FakeSubsonic:
    songs = library()
    for s in songs:
        s["coverArt"] = f"cover-{s['albumId']}"
    return FakeSubsonic(songs, starred=STARS)


@pytest.fixture
def navidrome(httpserver: HTTPServer, fake: FakeSubsonic) -> NavidromeHandler:
    handler = NavidromeHandler(fake)
    httpserver.expect_request(NavidromeHandler.PATH).respond_with_handler(handler)
    return handler


@pytest.fixture
def server(httpserver: HTTPServer) -> dict:
    return {**SERVER, "url": httpserver.url_for("").rstrip("/")}


@pytest.fixture
def api(server: dict, navidrome: NavidromeHandler) -> Subsonic:
    return Subsonic(server)


def test_ping_and_login_parameters(api: Subsonic, navidrome: NavidromeHandler) -> None:
    api.ping()
    endpoint, args = navidrome.requests[-1]
    assert endpoint == "ping"
    assert {k: v[0] for k, v in args.items()} == {
        "u": "me",
        "t": "t",
        "s": "s",
        "v": "1.16.1",
        "c": "h2sync",
        "f": "json",
    }


def test_wrong_login_is_reported(server: dict, navidrome: NavidromeHandler) -> None:
    with pytest.raises(SyncError, match="rejected the login for me"):
        Subsonic({**server, "token": "wrong"}).ping()


def test_http_error_is_reported(httpserver: HTTPServer, server: dict) -> None:
    httpserver.expect_request("/rest/ping").respond_with_data("boom", status=500)
    with pytest.raises(SyncError, match="HTTP 500 from ping"):
        Subsonic(server).ping()


def test_non_subsonic_answer_is_reported(httpserver: HTTPServer, server: dict) -> None:
    httpserver.expect_request("/rest/ping").respond_with_data("<html>hello</html>", content_type="text/html")
    with pytest.raises(SyncError, match="did not answer like a Navidrome/Subsonic server"):
        Subsonic(server).ping()


def test_unreachable_server_is_reported() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with pytest.raises(SyncError, match="Can't reach the server at 127.0.0.1"):
        Subsonic({**SERVER, "url": f"http://127.0.0.1:{port}"}).ping()


def test_library_is_read_in_pages(api: Subsonic, navidrome: NavidromeHandler, monkeypatch) -> None:
    monkeypatch.setattr(h2subsonic, "LIBRARY_PAGE", 3)
    songs = api.all_songs()
    assert [s["id"] for s in songs] == [f"s{i}" for i in range(1, 9)]
    offsets = [args["songOffset"][0] for endpoint, args in navidrome.requests if endpoint == "search3"]
    assert offsets == ["0", "3", "6", "9"]


def test_lists(api: Subsonic) -> None:
    assert {a["name"] for a in api.artists()} == {"Radiohead", "Thom Yorke", "Portishead"}
    assert {g["value"] for g in api.genres()} >= {"Rock", "Jazz"}
    assert [s["id"] for s in api.starred()["song"]] == ["s1", "s8"]


def test_download_streams_the_file(api: Subsonic, fake: FakeSubsonic) -> None:
    with api.open_stream("download", [("id", "s3")]) as f:
        data = b"".join(iter(lambda: f.read(100), b""))
    assert data == fake.file("s3")


def test_error_answer_instead_of_a_file(api: Subsonic) -> None:
    with pytest.raises(SyncError, match="server returned an error instead of a file"):
        with api.open_stream("download", [("id", "nope")]) as f:
            f.read()


def test_scrobbles_are_sent_with_their_times(api: Subsonic, fake: FakeSubsonic) -> None:
    api.scrobble([("s1", 1_700_000_000_000), ("s2", 1_700_000_100_000)])
    assert fake.scrobbled == [("s1", 1_700_000_000_000), ("s2", 1_700_000_100_000)]


def test_full_sync_over_http(tmp_path: Path, server: dict, navidrome: NavidromeHandler, monkeypatch) -> None:
    monkeypatch.setattr(h2run, "link_info", lambda path: {})
    monkeypatch.setattr(h2run, "measure_device_write", lambda path: None)
    save_selection(tmp_path, server, artists=["ar-ph"], starred=True)
    run = Run(make_cfg(tmp_path, server), Subsonic(server))
    plan = run.build_plan()
    run.execute()
    assert run.state["phase"] == "done", run.state["log"]
    assert plan["downloads"] == 5
    music = sorted(p.relative_to(tmp_path).as_posix() for p in (tmp_path / "Music").rglob("*.mp3"))
    assert music == [
        "Music/Portishead/Dummy (2000)/01 - Roads.mp3",
        "Music/Portishead/Dummy (2000)/02 - Sour Times.mp3",
        "Music/Radiohead/OK Computer (2000)/01 - Airbag.mp3",
        "Music/Thom Yorke/The Bends (2000)/01 - Black Star.mp3",
        "Music/Thom Yorke/Together (2000)/01 - Collab.mp3",
    ]
    assert (tmp_path / "Music/Portishead/Dummy (2000)/cover.jpg").read_bytes()[:3] == b"\xff\xd8\xff"
    assert (tmp_path / "Playlists/Starred.m3u8").exists()
