from pathlib import Path

import pytest
from pytest_httpserver import HTTPServer

from h2sync.services import library as lists
from h2sync.services import run as h2run
from h2sync.services.device import load_manifest
from h2sync.services.selection import (
    load_device_settings,
    make_cfg,
    playlist_selection,
    save_device_settings,
    save_selection,
)
from h2sync.services.spoken import newest_first, section_of_library
from h2sync.services.subsonic import Subsonic
from tests.fakes import RH, SERVER, FakeSubsonic, NavidromeHandler, library, song

KUANG = ("ar-ku", "R. F. Kuang")
SHOW = ("ar-show", "Climbing Talk")


def episode(n: int, album="al-show", created="2026-12-23T10:00:00Z") -> dict:
    s = song(f"e{n}", f"E{n}: Talk", album, "Climbing Talk", [SHOW], ["Podcast"], track=None, section="podcast")
    return {**s, "created": created}


def everything() -> list[dict]:
    return [
        *library(),
        song("b1", "Taipei Story", "al-b1", "Taipei Story", [KUANG], ["Rock"], suffix="m4b", section="book"),
        song("b2", "A Radiohead Book", "al-b2", "A Radiohead Book", [RH], ["Rock"], section="book"),
        *(episode(n) for n in range(95, 103)),
    ]


@pytest.fixture(autouse=True)
def no_hardware(monkeypatch) -> None:
    monkeypatch.setattr(h2run, "link_info", lambda path: {})
    monkeypatch.setattr(h2run, "measure_device_write", lambda path: None)


@pytest.fixture
def device(tmp_path: Path) -> Path:
    (tmp_path / ".rockbox").mkdir()
    return tmp_path


def sync(device: Path, songs: list[dict]) -> tuple[h2run.Run, FakeSubsonic]:
    fake = FakeSubsonic(songs)
    run = h2run.Run(make_cfg(device, SERVER), fake)
    run.build_plan()
    run.execute()
    assert run.state["phase"] == "done", run.state["log"]
    return run, fake


def files(device: Path, root: str) -> list[str]:
    return sorted(str(p.relative_to(device)) for p in (device / root).rglob("*") if p.is_file())


def test_library_names() -> None:
    assert [
        section_of_library(n) for n in ("Audiobooks", "Audio books", "Hörbücher", "Podcasts", "Music", "Books")
    ] == [
        "book",
        "book",
        "book",
        "podcast",
        None,
        None,
    ]


def test_sections_come_from_the_servers_libraries(httpserver: HTTPServer) -> None:
    handler = NavidromeHandler(FakeSubsonic(everything()))
    httpserver.expect_request(NavidromeHandler.PATH).respond_with_handler(handler)
    api = Subsonic({**SERVER, "url": httpserver.url_for("").rstrip("/")})
    handler.folders = {"1": ("Music", None), "2": ("Audiobooks", "book"), "3": ("Podcasts", "podcast")}
    sections = {s["id"]: s.get("section") for s in api.all_songs()}
    assert (sections["s1"], sections["b1"], sections["e95"]) == (None, "book", "podcast")


def test_a_server_that_ignores_libraries_has_only_music(httpserver: HTTPServer, monkeypatch) -> None:
    handler = NavidromeHandler(FakeSubsonic(library()))
    httpserver.expect_request(NavidromeHandler.PATH).respond_with_handler(handler)
    api = Subsonic({**SERVER, "url": httpserver.url_for("").rstrip("/")})
    handler.folders = {"1": ("Music", None), "2": ("Audiobooks", None)}
    assert not any(s.get("section") for s in api.all_songs())


def test_a_book_is_copied_once_and_removed_when_unticked(device: Path) -> None:
    save_selection(device, SERVER, books=["al-b1"])
    sync(device, everything())
    assert files(device, "Audiobooks") == ["Audiobooks/R. F. Kuang/Taipei Story/01 - Taipei Story.m4b"]
    assert not (device / "Music").exists()
    run, _ = sync(device, everything())
    assert run.state["plan"]["downloads"] == 0
    save_selection(device, SERVER, books=[], genres=["Jazz"])
    sync(device, everything())
    assert files(device, "Audiobooks") == []


def test_music_choices_leave_books_and_podcasts_out(device: Path) -> None:
    save_selection(device, SERVER, artists=["ar-rh"], genres=["Rock", "Podcast"])
    sync(device, everything())
    assert not (device / "Audiobooks").exists() and not (device / "Podcasts").exists()


def test_a_podcast_keeps_its_newest_episodes(device: Path) -> None:
    save_selection(device, SERVER, shows=["al-show"])
    own = device / "Podcasts" / "Climbing Talk" / "mine.mp3"
    own.parent.mkdir(parents=True)
    own.write_bytes(b"x")
    sync(device, everything())
    folder = "Podcasts/Climbing Talk"
    assert files(device, folder) == [f"{folder}/E{n}_ Talk.mp3" for n in (100, 101, 102, 98, 99)] + [
        f"{folder}/mine.mp3"
    ]
    # The new episode is in another album of the same show.
    later = [*everything(), episode(103, album="al-show-2027", created="2027-01-05T10:00:00Z")]
    sync(device, later)
    assert files(device, folder) == [f"{folder}/E{n}_ Talk.mp3" for n in (100, 101, 102, 103, 99)] + [
        f"{folder}/mine.mp3"
    ]
    save_device_settings(device, {**load_device_settings(device), "episodes": 0})
    sync(device, later)
    assert len(files(device, folder)) == 10


def test_picked_episodes_stay(device: Path) -> None:
    save_selection(device, SERVER, shows=["al-show"], tracks=["e95"])
    sync(device, everything())
    folder = "Podcasts/Climbing Talk"
    assert files(device, folder) == [f"{folder}/E{n}_ Talk.mp3" for n in (100, 101, 102, 95, 98, 99)]
    save_selection(device, SERVER, shows=[])
    sync(device, everything())
    assert files(device, folder) == [f"{folder}/E95_ Talk.mp3"]


def test_episode_list(device: Path) -> None:
    save_selection(device, SERVER, tracks=["e95"])
    ctx = lists.Context(playlist_selection(load_device_settings(device), SERVER), None)
    songs = [*everything(), episode(103, album="al-show-2027")]
    rows = lists.show_episodes(songs, "al-show", ctx)
    assert [r["id"] for r in rows] == [f"e{n}" for n in range(103, 94, -1)]
    assert [r["id"] for r in rows if r["chosen"]] == ["e95"]
    [show] = lists.shows(songs, ctx)
    assert show["chosen_tracks"] == 1 and not show["chosen"]
    assert lists.show_episodes(songs, "al-ok", ctx) == []


def test_newest_episode_order() -> None:
    def ids(*eps: tuple[str, str]) -> list[str]:
        return [s["title"] for s in newest_first([{"title": t, "created": c} for t, c in eps])]

    assert ids(("E9: a", "2026-01-02"), ("E10: b", "2026-01-01")) == ["E10: b", "E9: a"]
    assert ids(("S01E09", "1"), ("S02E01", "1")) == ["S02E01", "S01E09"]
    assert ids(("Old", "2026-01-01"), ("New", "2026-02-01")) == ["New", "Old"]
    assert ids(("Bonus", "2026-02-01"), ("E12", "2026-01-01")) == ["Bonus", "E12"]


def test_listening_to_books_is_not_scrobbled(device: Path) -> None:
    save_selection(device, SERVER, books=["al-b1"], tracks=["s7"])
    sync(device, everything())
    paths = [e["path"] for e in load_manifest(device)["songs"].values()]
    (device / ".rockbox" / "playback.log").write_text(
        "".join(f"{1790000000 + i}:200000:200000:/{p}\n" for i, p in enumerate(paths))
    )
    run, fake = sync(device, everything())
    assert [sid for sid, _ in fake.scrobbled] == ["s7"]
    assert run.state["plan"]["scrobbles"]["spoken"] == 1


def test_empty_playlists_are_listed_only_while_chosen(device: Path) -> None:
    save_selection(device, SERVER, names=["Chosen"], patterns=["Match*"])
    ctx = lists.Context(playlist_selection(load_device_settings(device), SERVER), None)
    server = [
        {"id": n, "name": n, "songCount": c} for n, c in (("Chosen", 0), ("Matched", 0), ("Empty", 0), ("Full", 2))
    ]
    assert [p["name"] for p in lists.playlists(server, None, ctx)] == ["Chosen", "Full"]


def test_lists(device: Path) -> None:
    save_selection(device, SERVER, books=["al-b1"], shows=["al-show"])
    ctx = lists.Context(playlist_selection(load_device_settings(device), SERVER), None)
    songs = everything()
    assert [(b["name"], b["chosen"]) for b in lists.books(songs, ctx)] == [
        ("Taipei Story", True),
        ("A Radiohead Book", False),
    ]
    [show] = lists.shows(songs, ctx)
    assert show["chosen"] and show["tracks"] == 8
    assert show["bytes"] == sum(s["size"] for s in songs if s["id"] in {f"e{n}" for n in range(98, 103)})
    assert not {"Taipei Story", "Climbing Talk"} & {a["name"] for a in lists.albums(songs, ctx)}
    assert "Podcast" not in {g["name"] for g in lists.genres(songs, ctx)}
    assert "R. F. Kuang" not in {a["name"] for a in lists.artists(songs, ctx)}
