from pathlib import Path

import pytest

from h2sync.services import run as h2run
from h2sync.services.convert import planned_size, target_format
from h2sync.services.device import load_manifest
from h2sync.services.run import Run
from h2sync.services.selection import load_device_settings, make_cfg, save_device_settings, save_selection
from tests.fakes import PH, SERVER, FakeDownload, FakeSubsonic, song


@pytest.fixture
def device(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(h2run, "link_info", lambda path: {})
    monkeypatch.setattr(h2run, "measure_device_write", lambda path: None)
    return tmp_path


def songs(ids=("s6", "s7")) -> list[dict]:
    return [
        song(ids[0], "Roads", "al-du", "Dummy", [PH], suffix="flac", track=1, duration=2),
        song(ids[1], "Sour Times", "al-du", "Dummy", [PH], suffix="flac", track=2, duration=3),
        song("s9", "Glory Box", "al-du", "Dummy", [PH], track=3),
    ]


def options(device: Path, **values) -> None:
    ds = load_device_settings(device)
    ds.update(values)
    save_device_settings(device, ds)


def sync(device: Path, api: FakeSubsonic) -> tuple[dict, dict]:
    run = Run(make_cfg(device, SERVER), api)
    plan = run.build_plan()
    run.execute()
    return plan, run.state["result"]


def files(device: Path) -> dict[str, int]:
    root = device / "Music"
    return {str(f.relative_to(root)): f.stat().st_size for f in root.rglob("*") if f.is_file()}


DUMMY = "Portishead/Dummy (2000)"


def test_which_files_are_converted() -> None:
    on = {"convert": True, "convert_bitrate": 192}
    assert target_format({"suffix": "flac"}, on) == "mp3-192"
    assert target_format({"suffix": "m4a", "bitRate": 900}, on) == "mp3-192"
    assert target_format({"suffix": "mp3", "bitRate": 320}, on) is None
    assert target_format({"suffix": "flac"}, {"convert": False}) is None
    assert target_format({"suffix": "flac"}, {"convert": True, "convert_bitrate": 99}) == "mp3-256"
    assert planned_size({"size": 30_000_000, "duration": 240}, "mp3-256") == 240 * 32_000 + 4096
    assert planned_size({"size": 30_000_000}, None) == 30_000_000


def test_lossless_files_arrive_as_mp3(device: Path) -> None:
    api = FakeSubsonic(songs())
    options(device, convert=True, convert_bitrate=256)
    save_selection(device, SERVER, artists=["ar-ph"])
    plan, result = sync(device, api)

    assert plan["convert"] == {"enabled": True, "kbps": 256, "songs": 2, "replacing": 0, "other_format": 0}
    assert plan["download_bytes"] == (2 + 3) * 32_000 + 2 * 4096 + songs()[2]["size"]
    assert result["downloaded"] == 3
    assert files(device) == {
        f"{DUMMY}/01 - Roads.mp3": 2 * 32_000,
        f"{DUMMY}/02 - Sour Times.mp3": 3 * 32_000,
        f"{DUMMY}/03 - Glory Box.mp3": songs()[2]["size"],
    }
    assert ("stream", {"id": "s6", "format": "mp3", "maxBitRate": "256"}) in api.streams
    assert ("download", {"id": "s9"}) in api.streams
    entry = load_manifest(device)["songs"]["s6"]
    assert entry["format"] == "mp3-256"
    assert entry["source"] == {"size": songs()[0]["size"], "suffix": "flac"}

    again = Run(make_cfg(device, SERVER), api).build_plan()
    assert again["downloads"] == 0 and again["moves"] == 0 and again["deletions"] == 0


def test_changing_the_setting_converts_what_is_on_the_player(device: Path) -> None:
    api = FakeSubsonic(songs())
    save_selection(device, SERVER, artists=["ar-ph"])
    sync(device, api)
    assert f"{DUMMY}/01 - Roads.flac" in files(device)

    options(device, convert=True, convert_bitrate=256, convert_existing=True)
    plan, result = sync(device, api)
    assert plan["convert"]["replacing"] == 2 and plan["downloads"] == 2
    on_card = songs()[0]["size"] + songs()[1]["size"] + songs()[2]["size"]
    assert plan["capacity"]["music"] == on_card
    assert plan["capacity"]["after"]["music"] == plan["download_bytes"] + songs()[2]["size"]
    assert result["downloaded"] == 2 and result["failed"] == 0
    assert sorted(files(device)) == [
        f"{DUMMY}/01 - Roads.mp3",
        f"{DUMMY}/02 - Sour Times.mp3",
        f"{DUMMY}/03 - Glory Box.mp3",
    ]

    options(device, convert_bitrate=128)
    plan, _ = sync(device, api)
    assert plan["convert"]["replacing"] == 2
    assert files(device)[f"{DUMMY}/01 - Roads.mp3"] == 2 * 16_000

    options(device, convert=False)
    plan, _ = sync(device, api)
    assert plan["convert"] == {"enabled": False, "kbps": None, "songs": 0, "replacing": 2, "other_format": 2}
    assert sorted(files(device)) == [
        f"{DUMMY}/01 - Roads.flac",
        f"{DUMMY}/02 - Sour Times.flac",
        f"{DUMMY}/03 - Glory Box.mp3",
    ]


def test_songs_on_the_player_stay_unless_asked(device: Path) -> None:
    before, new = songs()[:1], songs()
    save_selection(device, SERVER, artists=["ar-ph"])
    sync(device, FakeSubsonic(before))

    options(device, convert=True)
    plan, _ = sync(device, FakeSubsonic(new))
    assert plan["convert"] == {"enabled": True, "kbps": 256, "songs": 1, "replacing": 0, "other_format": 1}
    assert plan["artists"][0]["bytes"] == new[0]["size"] + 3 * 32_000 + 4096 + new[2]["size"]
    assert sorted(files(device)) == [
        f"{DUMMY}/01 - Roads.flac",
        f"{DUMMY}/02 - Sour Times.mp3",
        f"{DUMMY}/03 - Glory Box.mp3",
    ]

    options(device, convert=False)
    plan, _ = sync(device, FakeSubsonic(new))
    assert plan["downloads"] == 0 and plan["convert"]["other_format"] == 1


def test_converted_files_are_found_again_after_a_rescan(device: Path) -> None:
    options(device, convert=True)
    save_selection(device, SERVER, artists=["ar-ph"])
    sync(device, FakeSubsonic(songs()))
    plan = Run(make_cfg(device, SERVER), FakeSubsonic(songs(ids=("n6", "n7")))).build_plan()
    assert plan["reidentified"] == 2
    assert plan["downloads"] == 0 and plan["deletions"] == 0


def test_a_server_that_sends_the_original_fails_the_song(device: Path, monkeypatch) -> None:
    api = FakeSubsonic(songs())
    monkeypatch.setattr(api, "open_stream", lambda endpoint, params: FakeDownload(b"fLaC....", "audio/flac"))
    options(device, convert=True)
    save_selection(device, SERVER, artists=["ar-ph"])
    _, result = sync(device, api)
    assert result["failed"] == 3 - 1
    assert sorted(files(device)) == [f"{DUMMY}/03 - Glory Box.mp3"]
