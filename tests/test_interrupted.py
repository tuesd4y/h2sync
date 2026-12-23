import os
from pathlib import Path

import pytest

from h2sync.services import run as h2run
from h2sync.services.common import MANIFEST_BACKUP_REL, MANIFEST_REL, SyncError
from h2sync.services.device import load_manifest, save_manifest
from h2sync.services.players import Players, PlayerStore, review_reasons
from h2sync.services.report import plan_notes
from h2sync.services.selection import make_cfg, save_selection
from h2sync.services.servers import Settings
from tests.fakes import SERVER, FakeSubsonic, library


@pytest.fixture(autouse=True)
def no_hardware(monkeypatch) -> None:
    monkeypatch.setattr(h2run, "link_info", lambda path: {})
    monkeypatch.setattr(h2run, "measure_device_write", lambda path: None)


@pytest.fixture
def device(tmp_path: Path) -> Path:
    d = tmp_path / "card"
    (d / ".rockbox").mkdir(parents=True)
    save_selection(d, SERVER, genres=["Jazz"])
    return d


def planned(device: Path, fake: FakeSubsonic | None = None) -> h2run.Run:
    run = h2run.Run(make_cfg(device, SERVER), fake or FakeSubsonic(library()))
    run.build_plan()
    return run


def test_an_emptied_manifest_is_read_from_the_backup(device: Path) -> None:
    save_manifest(device, {"songs": {"a": {"path": "a.mp3", "size": 1}}})
    save_manifest(device, {"songs": {"b": {"path": "b.mp3", "size": 1}}})
    (device / MANIFEST_REL).write_text("")
    assert list(load_manifest(device)["songs"]) == ["a"]
    save_manifest(device, load_manifest(device))
    assert (device / MANIFEST_BACKUP_REL).stat().st_size
    (device / MANIFEST_REL).unlink()
    assert list(load_manifest(device)["songs"]) == ["a"]


def test_an_emptied_manifest_without_a_backup_stops(device: Path) -> None:
    (device / MANIFEST_REL).write_text("")
    with pytest.raises(SyncError, match="manifest"):
        load_manifest(device)


def test_an_emptied_song_is_copied_again(device: Path) -> None:
    planned(device).execute()
    [song] = (device / "Music").rglob("*.mp3")
    size = song.stat().st_size
    song.write_bytes(b"")
    run = planned(device)
    assert run.state["plan"]["downloads"] == 1
    run.execute()
    assert [p.stat().st_size for p in (device / "Music").rglob("*.mp3")] == [size]


def test_names_that_are_not_text_are_reported(device: Path, monkeypatch) -> None:
    bad = os.fsdecode(b"Music/Ros\xe9/01.mp3")
    monkeypatch.setattr(h2run, "scan_device_audio", lambda d: {bad: 5})
    run = planned(device)
    plan = run.snapshot()["plan"]
    assert plan["unmatched_items"] == ["Music/Ros?/01.mp3"]
    assert any("can't be read" in n for n in plan_notes(plan))
    assert any("can't be read" in r for r in review_reasons(plan))


def test_a_sync_stops_when_the_card_is_gone(device: Path) -> None:
    run = planned(device)
    run.device_fs = -1
    with pytest.raises(SyncError, match="unplugged"):
        run.execute()
    assert not (device / "Music").exists()
    assert not (device / MANIFEST_REL).exists()


def test_a_folder_left_by_an_unplugged_player_is_not_a_player(tmp_path: Path) -> None:
    (tmp_path / "devices" / "1234-ABCD" / ".h2sync").mkdir(parents=True)
    players = Players(
        Settings(tmp_path / "home"),
        PlayerStore(tmp_path / "home" / "players.json"),
        devices_dir=tmp_path / "devices",
        scan_volumes=False,
    )
    assert players.refresh() == []
