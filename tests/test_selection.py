import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from h2sync.services import run as h2run
from h2sync.services.common import SyncError
from h2sync.services.report import plan_notes
from h2sync.services.run import Run
from h2sync.services.selection import (
    change_picks,
    load_device_settings,
    make_cfg,
    nothing_selected,
    playlist_selection,
    save_device_settings,
    save_selection,
)
from h2sync.services.servers import server_key
from tests.fakes import PH, RH, SERVER, STARS, FakeSubsonic, library, song


class DeviceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.device = Path(self.tmp.name)
        patches = [
            mock.patch.object(h2run, "link_info", return_value={}),
            mock.patch.object(h2run, "measure_device_write", return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def choose(self, **changes):
        labels = changes.pop("labels", None)
        save_selection(self.device, SERVER, labels=labels, **changes)

    def plan(self, api):
        run = Run(make_cfg(self.device, SERVER), api)
        return run, run.build_plan()

    def sync(self, api):
        run, plan = self.plan(api)
        run.execute()
        self.assertEqual(run.state["phase"], "done", run.state["log"])
        return plan

    def wanted(self, run):
        return set(run.plan_data["wanted"])


class SelectionTest(DeviceTest):
    def test_artist_brings_its_albums_whole_including_collaborations(self):
        self.choose(artists=["ar-rh"], labels={"ar-rh": "Radiohead"})
        run, plan = self.plan(FakeSubsonic(library()))
        self.assertEqual(self.wanted(run), {"s1", "s2", "s3", "s4", "s5"})
        self.assertEqual(
            plan["artists"],
            [{"name": "Radiohead", "albums": 3, "tracks": 5, "new": 5, "bytes": sum(s["size"] for s in library()[:5])}],
        )
        self.assertEqual(plan["albums"], [])

    def test_album_added_to_artist_later_comes_along(self):
        self.choose(artists=["ar-rh"])
        songs = library()
        self.sync(FakeSubsonic(songs))
        songs.append(song("s9", "15 Step", "al-ir", "In Rainbows", [RH], ["Rock"]))
        run, plan = self.plan(FakeSubsonic(songs))
        self.assertEqual([d["id"] for d in run.plan_data["downloads"]], ["s9"])

    def test_genre_brings_only_matching_tracks(self):
        self.choose(genres=["Jazz"])
        run, plan = self.plan(FakeSubsonic(library()))
        self.assertEqual(self.wanted(run), {"s7"})
        self.assertEqual(plan["genres"][0]["tracks"], 1)

    def test_genre_matching_folds_case_and_dashes_and_splits_the_genre_tag(self):
        songs = library()
        songs.append({**song("s10", "Glory Box", "al-du", "Dummy", [PH]), "genre": "Soul; trip-hop"})
        self.choose(genres=["TRIP-HOP"])
        run, _ = self.plan(FakeSubsonic(songs))
        self.assertEqual(self.wanted(run), {"s6", "s10"})

    def test_unticking_an_artist_keeps_songs_other_choices_want(self):
        self.choose(artists=["ar-rh"], genres=["Electronic"])
        self.sync(FakeSubsonic(library()))
        self.choose(artists=[])
        run, plan = self.plan(FakeSubsonic(library()))
        removed = {d["id"] for d in run.plan_data["deletions"]}
        self.assertEqual(removed, {"s1", "s2"})
        self.assertEqual(self.wanted(run), {"s3", "s4", "s5"})

    def test_artist_with_a_new_id_is_found_by_name_and_saved_under_it(self):
        self.choose(artists=["ar-rh"], labels={"ar-rh": "Radiohead"})
        self.sync(FakeSubsonic(library()))
        renamed = []
        for s in library():
            s["albumArtists"] = [{**a, "id": "new-rh" if a["id"] == "ar-rh" else a["id"]} for a in s["albumArtists"]]
            renamed.append(s)
        plan = self.sync(FakeSubsonic(renamed))
        self.assertEqual(plan["repicked"], 1)
        self.assertEqual(plan["downloads"], 0)
        sel = playlist_selection(load_device_settings(self.device), SERVER)
        self.assertEqual(sel["artists"], ["new-rh"])
        self.assertEqual(sel["labels"]["new-rh"], "Radiohead")

    def test_missing_artist_and_genre_are_reported(self):
        self.choose(artists=["ar-gone"], genres=["Polka"], labels={"ar-gone": "Gone Band"})
        _, plan = self.plan(FakeSubsonic(library()))
        self.assertEqual(sorted(plan["lost_picks"]), ["Gone Band", "Polka"])
        self.assertIn("2 choices are no longer on the server: Gone Band, Polka.", plan_notes(plan))

    def test_server_without_album_artists_falls_back_to_get_artist(self):
        songs = [{k: v for k, v in s.items() if k != "albumArtists"} for s in library()]
        api = FakeSubsonic(songs, artists=[{"id": "ar-ph", "name": "Portishead"}])
        self.choose(artists=["ar-ph"])
        run, _ = self.plan(api)
        self.assertEqual(self.wanted(run), {"s6", "s7"})
        self.assertEqual(api.artist_calls, 1)

    def test_reasons_follow_the_precedence_order(self):
        self.choose(albums=["al-ka"], artists=["ar-rh"], genres=["Electronic"], tracks=["s4"])
        _, plan = self.plan(FakeSubsonic(library()))
        why = {r["name"]: r["why"] for r in plan["device_albums"]}
        self.assertEqual(
            why["Radiohead - Kid A (2000)"], "whole album chosen, artist chosen, genre chosen, tracks chosen"
        )
        self.assertEqual(why["Thom Yorke - Together (2000)"], "artist chosen, genre chosen")

    def test_old_device_settings_without_the_new_keys_load(self):
        ds = load_device_settings(self.device)
        ds["playlists"][server_key(SERVER)] = {
            "names": ["Mix"],
            "albums": ["al-ok"],
            "tracks": [],
            "labels": {"al-ok": "Radiohead - OK Computer"},
        }
        save_device_settings(self.device, ds)
        sel = playlist_selection(load_device_settings(self.device), SERVER)
        self.assertEqual((sel["artists"], sel["genres"]), ([], []))
        self.choose(genres=["Jazz"])
        sel = playlist_selection(load_device_settings(self.device), SERVER)
        self.assertEqual((sel["names"], sel["albums"], sel["genres"]), (["Mix"], ["al-ok"], ["Jazz"]))
        self.assertEqual(sel["labels"], {"al-ok": "Radiohead - OK Computer"})

    def test_choices_for_one_new_device_dont_leak_to_another(self):
        self.choose(artists=["ar-rh"])
        with tempfile.TemporaryDirectory() as other:
            sel = playlist_selection(load_device_settings(Path(other)), SERVER)
        self.assertEqual(sel["artists"], [])

    def test_genres_are_saved_once_whatever_the_spelling(self):
        self.choose(genres=["Trip-Hop", "trip‐hop", " Jazz ", "Jazz"])
        sel = playlist_selection(load_device_settings(self.device), SERVER)
        self.assertEqual(sel["genres"], ["Trip-Hop", "Jazz"])


class StarredTest(DeviceTest):
    def test_starred_songs_albums_and_artists_are_wanted(self):
        self.choose(starred=True)
        run, plan = self.plan(FakeSubsonic(library(), starred=STARS))
        # s1, s8 starred songs; Dummy starred album; Thom Yorke's albums (Together, The Bends)
        self.assertEqual(self.wanted(run), {"s1", "s8", "s6", "s7", "s5"})
        self.assertEqual((plan["starred"]["songs"], plan["starred"]["albums"], plan["starred"]["artists"]), (2, 1, 1))
        self.assertEqual(plan["starred"]["playlist"], "Starred")

    def test_starred_playlist_is_written_newest_first_and_removed_when_turned_off(self):
        self.choose(starred=True)
        api = FakeSubsonic(library(), starred=STARS)
        self.sync(api)
        text = (self.device / "Playlists" / "Starred.m3u8").read_text(encoding="utf-8")
        paths = [line for line in text.splitlines() if line.startswith("/")]
        self.assertEqual(len(paths), 2)
        self.assertIn("Black Star", paths[0])
        self.assertIn("Airbag", paths[1])

        self.choose(starred=False)
        plan = self.sync(api)
        self.assertFalse((self.device / "Playlists" / "Starred.m3u8").exists())
        self.assertEqual(plan["deletions"], 5)

    def test_server_playlist_called_starred_keeps_its_name(self):
        self.choose(starred=True, names=["Starred"])
        api = FakeSubsonic(library(), starred=STARS, playlists={"Starred": ["s3"]})
        run, plan = self.plan(api)
        self.assertEqual(plan["starred"]["playlist"], "Starred songs")
        self.assertEqual(run.plan_data["playlist_tracks"], {"Starred": ["s3"], "Starred songs": ["s8", "s1"]})

    def test_starred_is_its_own_reason_not_a_playlist(self):
        self.choose(starred=True)
        _, plan = self.plan(FakeSubsonic(library(), starred=STARS))
        why = {r["name"]: r["why"] for r in plan["device_albums"]}
        self.assertEqual(why["Radiohead - OK Computer (2000)"], "starred")
        self.assertEqual(why["Portishead - Dummy (2000)"], "starred")

    def test_starred_off_by_default(self):
        sel = playlist_selection(load_device_settings(self.device), SERVER)
        self.assertFalse(sel["starred"])
        self.assertTrue(nothing_selected(sel))
        self.choose(starred=True)
        sel = playlist_selection(load_device_settings(self.device), SERVER)
        self.assertTrue(sel["starred"])
        self.assertFalse(nothing_selected(sel))


class PickCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.device = Path(self.tmp.name)
        self.api = FakeSubsonic(library())

    def pick(self, add=True, starred=False, **wanted):
        with contextlib.redirect_stdout(io.StringIO()):
            return change_picks(self.device, SERVER, self.api, wanted, add=add, starred=starred)

    def selection(self):
        return playlist_selection(load_device_settings(self.device), SERVER)

    def test_pick_and_unpick_by_name(self):
        self.pick(artist=["radiohead"], genre=["trip-hop"], album=["Portishead - Dummy"])
        sel = self.selection()
        self.assertEqual((sel["artists"], sel["genres"], sel["albums"]), (["ar-rh"], ["Trip‐Hop"], ["al-du"]))
        self.assertEqual(sel["labels"], {"ar-rh": "Radiohead", "al-du": "Portishead - Dummy"})
        self.pick(add=False, artist=["Radiohead"], genre=["Trip-Hop"])
        sel = self.selection()
        self.assertEqual((sel["artists"], sel["genres"], sel["albums"]), ([], [], ["al-du"]))

    def test_pick_and_unpick_starred(self):
        self.pick(starred=True)
        self.assertTrue(self.selection()["starred"])
        self.pick(add=False, starred=True)
        self.assertFalse(self.selection()["starred"])

    def test_unknown_name_suggests_close_ones(self):
        with self.assertRaisesRegex(SyncError, "Did you mean: “Radiohead”"):
            self.pick(artist=["Radiohed"])


if __name__ == "__main__":
    unittest.main()
