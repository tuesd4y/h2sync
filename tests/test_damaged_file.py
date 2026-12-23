import errno
from pathlib import Path

import pytest

from h2sync.services import run as h2run
from h2sync.services.device import load_manifest
from h2sync.services.selection import make_cfg, save_selection
from tests.fakes import SERVER, FakeSubsonic, library


def test_a_damaged_file_is_skipped(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(h2run, "link_info", lambda path: {})
    monkeypatch.setattr(h2run, "measure_device_write", lambda path: None)
    save_selection(tmp_path, SERVER, names=["Mix"])
    run = h2run.Run(make_cfg(tmp_path, SERVER), FakeSubsonic(library(), playlists={"Mix": ["s6", "s7"]}))
    assert not run.state["sync_started"]
    run.build_plan()

    def refusing(real):
        def call(path, *args, **kwargs):
            if "Roads" in path.name:
                raise OSError(errno.ESTALE, "Stale NFS file handle", str(path))
            return real(path, *args, **kwargs)

        return call

    for name in ("open", "unlink", "stat"):
        monkeypatch.setattr(Path, name, refusing(getattr(Path, name)))
    with pytest.raises(OSError):
        (tmp_path / "Roads.mp3").unlink(missing_ok=True)
    run.execute()

    assert run.state["phase"] == "done" and run.state["sync_started"]
    assert run.state["result"]["failed"] == 1 and run.state["result"]["downloaded"] == 1
    assert any(e["level"] == "error" and "Roads" in e["text"] for e in run.state["log"])
    assert list(load_manifest(tmp_path)["songs"]) == ["s7"]
    [playlist] = tmp_path.rglob("*.m3u8")
    assert "Sour Times" in playlist.read_text() and "Roads" not in playlist.read_text()
