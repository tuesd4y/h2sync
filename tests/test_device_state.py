from pathlib import Path

import pytest

from h2sync.services import run as h2run
from h2sync.services.device import load_last_sync, rockbox_info, standard_path
from h2sync.services.run import Run
from h2sync.services.selection import (
    load_device_settings,
    make_cfg,
    player_identity,
    save_device_settings,
    save_selection,
)
from tests.fakes import SERVER, FakeSubsonic, library


@pytest.fixture
def device(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(h2run, "link_info", lambda path: {})
    monkeypatch.setattr(h2run, "measure_device_write", lambda path: None)
    return tmp_path


def run_for(device: Path, api: FakeSubsonic) -> tuple[Run, dict]:
    run = Run(make_cfg(device, SERVER), api)
    return run, run.build_plan()


def set_option(device: Path, **values) -> None:
    ds = load_device_settings(device)
    ds.update(values)
    save_device_settings(device, ds)


def play_log(device: Path, rel: str) -> Path:
    log = device / ".rockbox" / "playback.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"1700000000:250000:250000:/{rel}\n", encoding="utf-8")
    return log


def test_capacity_now_and_after(device: Path) -> None:
    api = FakeSubsonic(library())
    own = device / "Music" / "mine" / "demo.mp3"
    own.parent.mkdir(parents=True)
    own.write_bytes(b"\0" * 500)  # not on the server: your own file
    save_selection(device, SERVER, artists=["ar-ph"])
    _, plan = run_for(device, api)
    cap = plan["capacity"]
    copy = plan["download_bytes"]
    assert (cap["music"], cap["own"]) == (0, 500)
    assert cap["after"]["music"] == copy
    assert cap["after"]["own"] == 500
    assert cap["after"]["free"] == cap["free"] - copy
    assert cap["total"] >= cap["free"] + cap["music"] + cap["own"]


def test_capacity_counts_removals(device: Path) -> None:
    api = FakeSubsonic(library())
    save_selection(device, SERVER, artists=["ar-ph"])
    run, _ = run_for(device, api)
    run.execute()
    save_selection(device, SERVER, artists=[])
    _, plan = run_for(device, api)
    cap = plan["capacity"]
    synced = sum(s["size"] for s in library() if s["albumId"] == "al-du")
    assert cap["music"] == synced
    assert cap["after"]["music"] == 0
    assert cap["after"]["free"] == cap["free"] + synced


def test_last_sync_is_saved(device: Path) -> None:
    save_selection(device, SERVER, genres=["Jazz"])
    run, _ = run_for(device, FakeSubsonic(library()))
    assert load_last_sync(device) is None
    run.execute()
    record = load_last_sync(device)
    assert record is not None
    assert (record["downloaded"], record["cancelled"], record["server"]) == (1, False, SERVER["url"])
    assert record["at"].endswith("+00:00")


def test_plays_are_sent_unless_turned_off(device: Path) -> None:
    songs = library()
    api = FakeSubsonic(songs)
    save_selection(device, SERVER, genres=["Jazz"])
    run, _ = run_for(device, api)
    run.execute()
    rel = standard_path(make_cfg(device, SERVER), next(s for s in songs if s["id"] == "s7"))

    log = play_log(device, rel)
    set_option(device, scrobble=False)
    run, plan = run_for(device, api)
    assert (plan["scrobbles"]["enabled"], plan["scrobbles"]["pending"]) == (False, 0)
    run.execute()
    assert api.scrobbled == []
    assert log.exists(), "the log stays on the card while sending plays is off"

    set_option(device, scrobble=True)
    run, plan = run_for(device, api)
    assert plan["scrobbles"]["pending"] == 1
    run.execute()
    assert [sid for sid, _ in api.scrobbled] == ["s7"]


def test_remove_gone_comes_from_the_card(device: Path) -> None:
    run, _ = run_for(device, FakeSubsonic(library()))
    assert run.remove_orphans is False
    set_option(device, remove_gone=True)
    run, _ = run_for(device, FakeSubsonic(library()))
    assert run.remove_orphans is True


def test_player_identity_is_created_once(device: Path) -> None:
    first = player_identity(device, "F20")
    assert first["name"] == "F20" and len(first["id"]) == 32
    assert player_identity(device, "OTHER") == first
    set_option(device, player_name="Running F20")
    assert player_identity(device, "F20") == {"id": first["id"], "name": "Running F20"}


def test_player_identity_on_a_read_only_card(device: Path, monkeypatch) -> None:
    from h2sync.services import selection

    def refuse(*args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(selection, "save_device_settings", refuse)
    a = player_identity(device, "F20")
    assert a == player_identity(device, "F20")
    assert a["name"] == "F20"


def test_rockbox_info(device: Path) -> None:
    assert rockbox_info(device) == {}
    rb = device / ".rockbox"
    rb.mkdir()
    (rb / "rockbox-info.txt").write_text("Target: hifiwalkerh2\nTarget id: 87\nVersion: 2f1a7c3-250101\nMemory: 64\n")
    assert rockbox_info(device) == {
        "target": "hifiwalkerh2",
        "target id": "87",
        "version": "2f1a7c3-250101",
        "memory": "64",
    }
