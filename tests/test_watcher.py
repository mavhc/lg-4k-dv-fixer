from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class TestNames(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("watch_jellyfin", "watch_jellyfin.py")

    def test_parse_episode(self) -> None:
        self.assertEqual(
            self.module.parse_episode("Silo.S03E07.2160p.mkv"), (3, 7)
        )
        self.assertEqual(
            self.module.parse_episode("The.Handmaids.Tale.S04E09.mkv"), (4, 9)
        )
        self.assertIsNone(self.module.parse_episode("Silo.S03.2160p"))

    def test_parse_season(self) -> None:
        self.assertEqual(self.module.parse_season("Silo S03 2160p"), 3)
        self.assertEqual(self.module.parse_season("Show Season 4"), 4)
        self.assertIsNone(self.module.parse_season("Silo"))

    def test_normalise_removes_apostrophes(self) -> None:
        self.assertEqual(
            self.module.normalize_show_name("The Handmaid's Tale"),
            self.module.normalize_show_name("The.Handmaids.Tale"),
        )

    def test_show_key_from_filename_and_folder(self) -> None:
        self.assertEqual(
            self.module.show_key_from_path(
                "/media/tv29/Silo S03 2160p/Silo.S03E07.mkv"
            ),
            "silo",
        )
        self.assertEqual(
            self.module.show_key_from_path(
                "/media/tv29/Silo S03 2160p ATVP WEB-DL"
            ),
            "silo",
        )
        self.assertEqual(
            self.module.show_key_from_path(
                "/media/d/Show.Name.S01E02.1080p.mkv"
            ),
            "show name",
        )

    def test_parses_jellyfin_timestamp(self) -> None:
        parsed = self.module.parse_jellyfin_timestamp(
            "2026-12-13T10:00:00.1234567Z"
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.year, 2026)
        self.assertIsNotNone(parsed.tzinfo)

    def test_last_played_reads_user_data(self) -> None:
        self.assertEqual(
            self.module.item_last_played(
                {"UserData": {"LastPlayedDate": "2026-12-13T10:00:00Z"}}
            ),
            "2026-12-13T10:00:00Z",
        )
        self.assertEqual(self.module.item_last_played({}), "")

    def test_credits_start_from_chapters(self) -> None:
        item = {
            "Chapters": [
                {"Name": "Intro", "StartPositionTicks": 100},
                {"Name": "End Credits", "StartPositionTicks": 9000},
            ]
        }
        self.assertEqual(self.module.item_credits_start(item), 9000)
        self.assertIsNone(
            self.module.item_credits_start(
                {"Chapters": [{"Name": "Intro", "StartPositionTicks": 100}]}
            )
        )
        self.assertIsNone(self.module.item_credits_start({}))

    def test_session_episode_and_position(self) -> None:
        session = {
            "NowPlayingItem": {
                "Type": "Episode",
                "SeriesName": "Silo",
                "ParentIndexNumber": 3,
                "IndexNumber": 7,
                "Path": "/media/Silo.S03E07.mkv",
            },
            "PlayState": {"PositionTicks": 1234},
        }
        item = self.module.session_episode_item(session)
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(self.module.item_stable_key(item), "silo|3|7")
        self.assertEqual(self.module.session_position_ticks(session), 1234)
        self.assertIsNone(
            self.module.session_episode_item(
                {"NowPlayingItem": {"Type": "Movie", "Name": "Film"}}
            )
        )


class TestHdrDetection(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("watch_jellyfin", "watch_jellyfin.py")

    @staticmethod
    def video(**overrides) -> dict:
        stream = {
            "Type": "Video",
            "Codec": "hevc",
            "ColorTransfer": "bt709",
            "ColorPrimaries": "bt709",
            "BitDepth": 8,
            "VideoRange": "SDR",
            "VideoRangeType": "SDR",
        }
        stream.update(overrides)
        return stream

    def test_sdr_is_not_hdr(self) -> None:
        item = {"MediaStreams": [self.video()]}
        self.assertFalse(self.module.item_is_hdr(item))

    def test_hdr10_transfer_is_hdr(self) -> None:
        item = {
            "MediaStreams": [
                self.video(
                    ColorTransfer="smpte2084",
                    ColorPrimaries="bt2020",
                    BitDepth=10,
                    VideoRange="HDR",
                    VideoRangeType="HDR10",
                )
            ]
        }
        self.assertTrue(self.module.item_is_hdr(item))

    def test_dolby_vision_range_is_hdr(self) -> None:
        item = {
            "MediaStreams": [
                self.video(
                    VideoRange="HDR",
                    VideoRangeType="DOVIWithHDR10Plus",
                )
            ]
        }
        self.assertTrue(self.module.item_is_hdr(item))

    def test_hlg_transfer_is_hdr(self) -> None:
        item = {
            "MediaStreams": [
                self.video(
                    ColorTransfer="arib-std-b67",
                    ColorPrimaries="bt2020",
                    BitDepth=10,
                )
            ]
        }
        self.assertTrue(self.module.item_is_hdr(item))

    def test_missing_streams_is_unknown(self) -> None:
        self.assertIsNone(self.module.item_is_hdr({}))
        self.assertIsNone(
            self.module.item_is_hdr({"MediaStreams": [{"Type": "Audio"}]})
        )

    def test_cover_art_does_not_hide_the_real_video(self) -> None:
        item = {
            "MediaStreams": [
                self.video(Codec="mjpeg"),
                self.video(
                    ColorTransfer="smpte2084",
                    ColorPrimaries="bt2020",
                    BitDepth=10,
                    VideoRange="HDR",
                    VideoRangeType="HDR10",
                ),
            ]
        }
        self.assertTrue(self.module.item_is_hdr(item))


class TestCandidateSkip(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("watch_jellyfin", "watch_jellyfin.py")

    def candidate(self, is_hdr=None, show_key="scrubs", series="Scrubs"):
        return self.module.Candidate(
            show_key=show_key,
            series_name=series,
            season=2,
            episode=3,
            item_ids=["id-1"],
            stable_keys=[f"{show_key}|2|3"],
            played_path="/downloads/Scrubs.S02E03.mkv",
            date_played="",
            is_hdr=is_hdr,
        )

    def test_ignore_shows_matches_normalised_name(self) -> None:
        config = {"ignore_shows": ["The Handmaid's Tale"]}
        candidate = self.candidate(
            show_key="the handmaids tale",
            series="The Handmaid's Tale",
        )
        self.assertEqual(
            self.module.candidate_skip_reason(config, candidate),
            "ignore_shows",
        )

    def test_ignore_shows_is_a_single_string_too(self) -> None:
        config = {"ignore_shows": "Scrubs"}
        self.assertEqual(
            self.module.candidate_skip_reason(config, self.candidate()),
            "ignore_shows",
        )

    def test_skip_non_hdr_only_when_known_sdr(self) -> None:
        config = {"skip_non_hdr": True}
        self.assertEqual(
            self.module.candidate_skip_reason(
                config, self.candidate(is_hdr=False)
            ),
            "skip_non_hdr",
        )
        self.assertIsNone(
            self.module.candidate_skip_reason(
                config, self.candidate(is_hdr=True)
            )
        )
        self.assertIsNone(
            self.module.candidate_skip_reason(
                config, self.candidate(is_hdr=None)
            )
        )

    def test_skip_non_hdr_can_be_disabled(self) -> None:
        config = {"skip_non_hdr": False}
        self.assertIsNone(
            self.module.candidate_skip_reason(
                config, self.candidate(is_hdr=False)
            )
        )

    def test_ignore_shows_wins_over_hdr_setting(self) -> None:
        config = {"ignore_shows": ["Scrubs"], "skip_non_hdr": False}
        self.assertEqual(
            self.module.candidate_skip_reason(config, self.candidate(is_hdr=True)),
            "ignore_shows",
        )


class TestHistoryParsing(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("watch_jellyfin", "watch_jellyfin.py")

    def test_extracts_flags_and_escaped_paths(self) -> None:
        line = (
            "python3 ~/lg-4k-dv-fixer/mp4ify.py -a --no-subs "
            "--remove-hdr10plus -b ~/Downloads/AE-DV/ -r -i "
            "/media/tv29/Silo\\ S03\\ 2160p/Silo.S03E03.mkv"
        )
        tokens = self.module.command_tokens(line)
        parsed = self.module.parse_command_tokens(tokens)
        self.assertEqual(parsed["base"], "~/Downloads/AE-DV/")
        self.assertEqual(
            parsed["inputs"], ["/media/tv29/Silo S03 2160p/Silo.S03E03.mkv"]
        )
        self.assertIn("--no-subs", parsed["args"])
        self.assertIn("--remove-hdr10plus", parsed["args"])
        self.assertIn("-r", parsed["args"])
        self.assertTrue(parsed["interactive_audio"])
        self.assertNotIn("-a", parsed["args"])

    def test_never_learns_destructive_or_preview_flags(self) -> None:
        line = (
            "python3 mp4ify.py -d -n --skip-space-check --no-subs "
            "-b /library -i /src/Show.S01E01.mkv"
        )
        parsed = self.module.parse_command_tokens(
            self.module.command_tokens(line)
        )
        self.assertEqual(parsed["args"], ["--no-subs"])

    def test_equals_form_and_value_flags(self) -> None:
        line = (
            "mp4ify.py --subs-langs=eng,en --audio-track 2 "
            "--input=/src/Show.S01E01.mkv --base-path=/library"
        )
        parsed = self.module.parse_command_tokens(
            self.module.command_tokens(line)
        )
        self.assertEqual(parsed["base"], "/library")
        self.assertEqual(parsed["inputs"], ["/src/Show.S01E01.mkv"])
        self.assertEqual(
            parsed["args"], ["--subs-langs", "eng,en", "--audio-track", "2"]
        )

    def test_learns_audio_language_and_english_only(self) -> None:
        line = (
            "mp4ify.py --audio-track english --english-audio-only "
            "-b /library -i /src/Show.S01E01.mkv"
        )
        parsed = self.module.parse_command_tokens(
            self.module.command_tokens(line)
        )
        self.assertEqual(
            parsed["args"],
            ["--audio-track", "english", "--english-audio-only"],
        )

    def test_learns_remove_chapters(self) -> None:
        line = (
            "mp4ify.py --remove-chapters -b /library "
            "-i /src/Show.S01E01.mkv"
        )
        parsed = self.module.parse_command_tokens(
            self.module.command_tokens(line)
        )
        self.assertEqual(parsed["args"], ["--remove-chapters"])

    def test_stops_at_shell_metacharacters(self) -> None:
        line = "mp4ify.py --no-subs -b /library -i /src/a.mkv && echo done"
        parsed = self.module.parse_command_tokens(
            self.module.command_tokens(line)
        )
        self.assertEqual(parsed["inputs"], ["/src/a.mkv"])
        self.assertNotIn("echo", parsed["args"])

    def test_learns_last_command_per_show(self) -> None:
        lines = [
            "mp4ify.py --no-subs -b /old -i /src/Silo.S03E01.mkv",
            "mp4ify.py -b /library -r -i /src/Silo.S03E02.mkv",
            "mp4ify.py --detect-chapters -b /library "
            "-i /src/Other.Show.S01E01.mkv",
        ]
        profiles, aliases = self.module.learn_profiles(lines)
        self.assertEqual(profiles["silo"].args, ["-r"])
        self.assertEqual(profiles["silo"].base_path, "/library")
        self.assertEqual(
            profiles["silo"].source_dirs, {3: "/src"}
        )
        self.assertEqual(profiles["other show"].args, ["--detect-chapters"])
        self.assertEqual(aliases["silo"], "silo")

    def test_skips_list_only_commands(self) -> None:
        lines = ["mp4ify.py -b /library -l files.txt"]
        profiles, _ = self.module.learn_profiles(lines)
        self.assertEqual(profiles, {})

    def test_skips_text_file_passed_to_input(self) -> None:
        lines = ["mp4ify.py -b /library -i /tmp/files.txt"]
        profiles, _ = self.module.learn_profiles(lines)
        self.assertEqual(profiles, {})

    def test_learns_every_input_in_a_batch_command(self) -> None:
        lines = [
            "mp4ify.py --no-subs -b /library "
            "-i /src/ShowA.S01E01.mkv /src/ShowB.S01E01.mkv"
        ]
        profiles, _ = self.module.learn_profiles(lines)
        self.assertEqual(set(profiles), {"showa", "showb"})
        self.assertEqual(profiles["showa"].args, ["--no-subs"])
        self.assertEqual(profiles["showb"].args, ["--no-subs"])


class TestNextEpisode(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("watch_jellyfin", "watch_jellyfin.py")

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def touch(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")

    def test_finds_next_numeric_episode(self) -> None:
        self.touch(self.root / "Show.S01E01.mkv")
        self.touch(self.root / "Show.S01E03.mkv")
        self.touch(self.root / "Show.S01E04.mkv")
        self.touch(self.root / "Show.S01E04.srt")
        self.touch(self.root / "Show.S02E01.mkv")
        found = self.module.find_next_episode(self.root, 1, 1)
        self.assertEqual(found.name, "Show.S01E03.mkv")

    def test_ignores_other_seasons_and_lower_numbers(self) -> None:
        self.touch(self.root / "Show.S01E01.mkv")
        self.touch(self.root / "Show.S01E02.mkv")
        self.assertIsNone(self.module.find_next_episode(self.root, 1, 2))

    def test_moves_to_next_season_folder(self) -> None:
        season_one = self.root / "Show S01 2160p"
        season_two = self.root / "Show S02 2160p"
        self.touch(season_one / "Show.S01E01.mkv")
        self.touch(season_two / "Show.S02E01.mkv")
        found = self.module.find_next_episode_in_show(
            season_one, "show", 1, 1
        )
        self.assertIsNotNone(found)
        assert found is not None
        path, season, episode = found
        self.assertEqual(path.name, "Show.S02E01.mkv")
        self.assertEqual((season, episode), (2, 1))

    def test_prefers_same_season(self) -> None:
        season_one = self.root / "Show S01"
        season_two = self.root / "Show S02"
        self.touch(season_one / "Show.S01E01.mkv")
        self.touch(season_one / "Show.S01E02.mkv")
        self.touch(season_two / "Show.S02E01.mkv")
        found = self.module.find_next_episode_in_show(
            season_one, "show", 1, 1
        )
        assert found is not None
        self.assertEqual(found[0].name, "Show.S01E02.mkv")
        self.assertEqual(found[1:], (1, 2))

    def test_output_exists(self) -> None:
        show_dir = self.root / "Show"
        self.touch(show_dir / "Show.S01E02.mp4")
        self.assertTrue(
            self.module.output_exists(self.root, "show", 1, 2)
        )
        self.assertFalse(
            self.module.output_exists(self.root, "show", 1, 3)
        )
        self.assertFalse(
            self.module.output_exists(self.root, "other", 1, 2)
        )


class FakeClient:
    def __init__(
        self,
        items: list[dict],
        sessions: list[dict] | None = None,
    ) -> None:
        self.items = items
        self.active_sessions = sessions or []

    def users(self) -> list[dict]:
        return [{"Id": "user-1", "Name": "Test"}]

    def played_episodes(self, user_id: str, limit: int = 100) -> list[dict]:
        return list(self.items)

    def sessions(self) -> list[dict]:
        return list(self.active_sessions)


class RecordingWatcher:
    """Watcher subclass that records commands instead of running mp4ify."""

    def __new__(cls, *args, **kwargs):
        base = load_module("watch_jellyfin", "watch_jellyfin.py").Watcher(*args, **kwargs)
        base.commands = []

        def run(command):
            base.commands.append(command)
            return True, "ok"

        base.run_mp4ify = run
        return base


class TestWatcherFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("watch_jellyfin", "watch_jellyfin.py")

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.base = self.root / "library"
        self.source = self.root / "source" / "Show S01"
        self.base.mkdir(parents=True)
        self.source.mkdir(parents=True)
        (self.source / "Show.S01E02.mkv").write_bytes(b"")
        (self.source / "Show.S01E03.mkv").write_bytes(b"")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def item(self, item_id: str, episode: int, date: str) -> dict:
        return {
            "Id": item_id,
            "SeriesName": "Show",
            "ParentIndexNumber": 1,
            "IndexNumber": episode,
            "Path": str(self.source / f"Show.S01E{episode:02d}.mkv"),
            "UserData": {"LastPlayedDate": date},
        }

    def item_with_credits(
        self,
        item_id: str,
        episode: int,
        date: str,
        runtime: int = 10000,
        credits: int = 9500,
    ) -> dict:
        item = self.item(item_id, episode, date)
        item["RunTimeTicks"] = runtime
        item["Chapters"] = [
            {"Name": "Chapter 01", "StartPositionTicks": 0},
            {"Name": "End Credits", "StartPositionTicks": credits},
        ]
        return item

    def playing_session(
        self,
        episode: int,
        position: int,
        runtime: int = 10000,
        show: str = "Show",
    ) -> dict:
        return {
            "Id": "session-1",
            "NowPlayingItem": {
                "Type": "Episode",
                "SeriesName": show,
                "ParentIndexNumber": 1,
                "IndexNumber": episode,
                "RunTimeTicks": runtime,
                "Path": str(self.source / f"Show.S01E{episode:02d}.mkv"),
            },
            "PlayState": {"PositionTicks": position},
        }

    def make_watcher(self, items, profiles=None, aliases=None, sessions=None):
        state = self.module.State(self.root / "state.json")
        state.data["initialized"] = True
        config = {
            "base_path": str(self.base),
            "min_free_gb": 0,
            "retry_seconds": 3600,
            "max_played_age_hours": 0,
            "allow_remove_previous": True,
            "mp4ify": str(ROOT / "mp4ify.py"),
        }
        profiles = profiles or {}
        return RecordingWatcher(
            config,
            state,
            FakeClient(items, sessions),
            profiles,
            aliases or {},
        )

    def test_first_run_seeds_without_converting(self) -> None:
        watcher = self.make_watcher([self.item("ep1", 1, "2026-01-01")])
        watcher.state.data["initialized"] = False
        converted = watcher.poll()
        self.assertEqual(converted, [])
        self.assertEqual(watcher.commands, [])
        self.assertTrue(watcher.state.is_seen("ep1"))

    def test_converts_next_episode_with_learned_flags(self) -> None:
        profile = self.module.ShowProfile(
            show_key="show",
            args=["--no-subs", "--remove-hdr10plus", "-r"],
            base_path=str(self.base),
            source_dirs={1: str(self.source)},
        )
        watcher = self.make_watcher(
            [self.item("ep1", 1, "2026-01-01")],
            profiles={"show": profile},
            aliases={"show": "show"},
        )
        converted = watcher.poll()
        self.assertEqual(len(converted), 1)
        self.assertTrue(converted[0].endswith("Show.S01E02.mkv"))
        command = watcher.commands[0]
        self.assertIn("--no-subs", command)
        self.assertIn("--remove-hdr10plus", command)
        self.assertIn("-r", command)
        self.assertIn("-b", command)
        self.assertIn("-i", command)
        self.assertTrue(watcher.state.is_seen("ep1"))
        self.assertIn(converted[0], watcher.state.data["converted"])

    def test_skips_sdr_show_before_source_lookup(self) -> None:
        item = self.item("ep1", 1, "2026-01-01")
        item["Path"] = "/downloads/Show.S01E01.mkv"  # not visible on the host
        item["MediaStreams"] = [
            {
                "Type": "Video",
                "Codec": "h264",
                "ColorTransfer": "bt709",
                "ColorPrimaries": "bt709",
                "BitDepth": 8,
                "VideoRange": "SDR",
                "VideoRangeType": "SDR",
            }
        ]
        watcher = self.make_watcher([item])
        converted = watcher.poll()
        self.assertEqual(converted, [])
        self.assertEqual(watcher.commands, [])

    def test_converts_hdr_show_even_with_skip_non_hdr(self) -> None:
        item = self.item("ep1", 1, "2026-01-01")
        item["MediaStreams"] = [
            {
                "Type": "Video",
                "Codec": "hevc",
                "ColorTransfer": "smpte2084",
                "ColorPrimaries": "bt2020",
                "BitDepth": 10,
                "VideoRange": "HDR",
                "VideoRangeType": "HDR10",
            }
        ]
        watcher = self.make_watcher([item])
        converted = watcher.poll()
        self.assertEqual(len(converted), 1)
        self.assertTrue(converted[0].endswith("Show.S01E02.mkv"))

    def test_ignore_shows_skips_conversion(self) -> None:
        watcher = self.make_watcher([self.item("ep1", 1, "2026-01-01")])
        watcher.config["ignore_shows"] = ["Show"]
        converted = watcher.poll()
        self.assertEqual(converted, [])
        self.assertEqual(watcher.commands, [])

    def test_waits_while_the_played_episode_is_still_playing(self) -> None:
        profile = self.module.ShowProfile(
            show_key="show",
            source_dirs={1: str(self.source)},
        )
        watcher = self.make_watcher(
            [self.item_with_credits("ep1", 1, "2026-01-01")],
            profiles={"show": profile},
            aliases={"show": "show"},
            sessions=[self.playing_session(1, 9600)],
        )
        converted = watcher.poll()
        self.assertEqual(converted, [])
        self.assertEqual(watcher.commands, [])
        self.assertFalse(watcher.state.is_seen("ep1"))
        self.assertIsNotNone(watcher.state.last_playing("show"))
        self.assertTrue(watcher.has_active_playback())

    def test_other_show_playing_does_not_block(self) -> None:
        profile = self.module.ShowProfile(
            show_key="show",
            source_dirs={1: str(self.source)},
        )
        watcher = self.make_watcher(
            [self.item("ep1", 1, "2026-01-01")],
            profiles={"show": profile},
            aliases={"show": "show"},
            sessions=[self.playing_session(1, 100, show="Other Show")],
        )
        watcher.config["require_credits"] = False
        converted = watcher.poll()
        self.assertEqual(len(converted), 1)
        self.assertTrue(converted[0].endswith("Show.S01E02.mkv"))

    def test_waits_two_minutes_after_playback_stops(self) -> None:
        profile = self.module.ShowProfile(
            show_key="show",
            source_dirs={1: str(self.source)},
        )
        watcher = self.make_watcher(
            [self.item_with_credits("ep1", 1, "2026-01-01")],
            profiles={"show": profile},
            aliases={"show": "show"},
            sessions=[self.playing_session(1, 9600)],
        )
        self.assertEqual(watcher.poll(), [])

        watcher.client.active_sessions = []
        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.commands, [])
        self.assertFalse(watcher.has_active_playback())
        stopped = watcher.state.last_stopped("show")
        self.assertIsNotNone(stopped)

        # Pretend the grace period has elapsed.
        watcher.state.data["last_stopped"]["show"] = self.module.utc_now() - 121
        converted = watcher.poll()
        self.assertEqual(len(converted), 1)
        self.assertTrue(converted[0].endswith("Show.S01E02.mkv"))

    def test_waits_until_playback_reaches_the_credits(self) -> None:
        profile = self.module.ShowProfile(
            show_key="show",
            source_dirs={1: str(self.source)},
        )
        watcher = self.make_watcher(
            [self.item_with_credits("ep1", 1, "2026-01-01")],
            profiles={"show": profile},
            aliases={"show": "show"},
            sessions=[self.playing_session(1, 9000)],
        )
        self.assertEqual(watcher.poll(), [])

        # Playback stopped before the credits chapter; bypass the settling
        # window to exercise the credits check itself.
        watcher.client.active_sessions = []
        watcher.poll()
        watcher.state.data["last_stopped"]["show"] = self.module.utc_now() - 121
        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.commands, [])

        watcher.state.record_playback("show|1|1", 9600, 10000)
        converted = watcher.poll()
        self.assertEqual(len(converted), 1)
        self.assertTrue(converted[0].endswith("Show.S01E02.mkv"))

    def test_no_observed_position_falls_back_to_played(self) -> None:
        profile = self.module.ShowProfile(
            show_key="show",
            source_dirs={1: str(self.source)},
        )
        watcher = self.make_watcher(
            [self.item_with_credits("ep1", 1, "2026-01-01")],
            profiles={"show": profile},
            aliases={"show": "show"},
        )
        converted = watcher.poll()
        self.assertEqual(len(converted), 1)
        self.assertTrue(converted[0].endswith("Show.S01E02.mkv"))

    def test_credits_fallback_uses_runtime_percent(self) -> None:
        profile = self.module.ShowProfile(
            show_key="show",
            source_dirs={1: str(self.source)},
        )
        item = self.item("ep1", 1, "2026-01-01")
        item["RunTimeTicks"] = 10000
        watcher = self.make_watcher(
            [item],
            profiles={"show": profile},
            aliases={"show": "show"},
        )
        watcher.state.record_playback("show|1|1", 9400, 10000)
        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.commands, [])

        watcher.state.record_playback("show|1|1", 9600, 10000)
        converted = watcher.poll()
        self.assertEqual(len(converted), 1)

    def test_missing_runtime_does_not_block_conversion(self) -> None:
        watcher = self.make_watcher([self.item("ep1", 1, "2026-01-01")])
        converted = watcher.poll()
        self.assertEqual(len(converted), 1)

    def test_uses_highest_played_episode_when_catching_up(self) -> None:
        profile = self.module.ShowProfile(
            show_key="show",
            base_path=str(self.base),
            source_dirs={1: str(self.source)},
        )
        watcher = self.make_watcher(
            [
                self.item("ep1", 1, "2026-01-01"),
                self.item("ep2", 2, "2026-01-02"),
            ],
            profiles={"show": profile},
            aliases={"show": "show"},
        )
        converted = watcher.poll()
        self.assertEqual(len(converted), 1)
        self.assertTrue(converted[0].endswith("Show.S01E03.mkv"))
        self.assertTrue(watcher.state.is_seen("ep1"))
        self.assertTrue(watcher.state.is_seen("ep2"))

    def test_skips_when_output_already_exists(self) -> None:
        show_dir = self.base / "Show"
        show_dir.mkdir()
        (show_dir / "Show.S01E02.mp4").write_bytes(b"")
        profile = self.module.ShowProfile(
            show_key="show",
            source_dirs={1: str(self.source)},
        )
        watcher = self.make_watcher(
            [self.item("ep1", 1, "2026-01-01")],
            profiles={"show": profile},
            aliases={"show": "show"},
        )
        converted = watcher.poll()
        self.assertEqual(converted, [])
        self.assertEqual(watcher.commands, [])
        self.assertTrue(watcher.state.is_seen("ep1"))

    def test_disk_guard_leaves_episode_pending(self) -> None:
        profile = self.module.ShowProfile(
            show_key="show",
            source_dirs={1: str(self.source)},
        )
        watcher = self.make_watcher(
            [self.item("ep1", 1, "2026-01-01")],
            profiles={"show": profile},
            aliases={"show": "show"},
        )
        watcher.config["min_free_gb"] = 10**9
        converted = watcher.poll()
        self.assertEqual(converted, [])
        self.assertEqual(watcher.commands, [])
        self.assertFalse(watcher.state.is_seen("ep1"))

    def test_remove_previous_can_be_disabled(self) -> None:
        profile = self.module.ShowProfile(
            show_key="show",
            args=["-r", "--no-subs"],
            source_dirs={1: str(self.source)},
        )
        watcher = self.make_watcher(
            [self.item("ep1", 1, "2026-01-01")],
            profiles={"show": profile},
            aliases={"show": "show"},
        )
        watcher.config["allow_remove_previous"] = False
        watcher.poll()
        self.assertNotIn("-r", watcher.commands[0])
        self.assertIn("--no-subs", watcher.commands[0])

    def test_no_profile_uses_safe_defaults(self) -> None:
        watcher = self.make_watcher([self.item("ep1", 1, "2026-01-01")])
        converted = watcher.poll()
        self.assertEqual(len(converted), 1)
        command = watcher.commands[0]
        self.assertEqual(
            command[2:], ["-b", str(self.base), "-i", converted[0]]
        )

    def test_resolves_relative_source_folder_from_media_roots(self) -> None:
        media = self.root / "media"
        absolute_source = media / "tv01" / "Other S01"
        absolute_source.mkdir(parents=True)
        relative_source = media / "tv99" / "Show S01"
        relative_source.mkdir(parents=True)
        profiles = {
            "show": self.module.ShowProfile(
                show_key="show", source_dirs={1: "Show S01"}
            ),
            "other": self.module.ShowProfile(
                show_key="other", source_dirs={1: str(absolute_source)}
            ),
        }
        watcher = self.make_watcher([], profiles=profiles, aliases={})
        self.assertEqual(
            watcher.resolve_source_dir("Show S01", self.base),
            relative_source,
        )

    def test_old_plays_are_skipped_by_age_guard(self) -> None:
        profile = self.module.ShowProfile(
            show_key="show",
            source_dirs={1: str(self.source)},
        )
        item = self.item("ep1", 1, "2020-01-01T00:00:00.0000000Z")
        watcher = self.make_watcher(
            [item],
            profiles={"show": profile},
            aliases={"show": "show"},
        )
        watcher.config["max_played_age_hours"] = 72
        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.commands, [])
        self.assertTrue(watcher.state.is_seen("ep1"))

    def test_rescan_with_new_item_ids_does_not_reconvert(self) -> None:
        profile = self.module.ShowProfile(
            show_key="show",
            source_dirs={1: str(self.source)},
        )
        first = self.make_watcher(
            [self.item("old-id", 1, "2026-01-01")],
            profiles={"show": profile},
            aliases={"show": "show"},
        )
        self.assertEqual(len(first.poll()), 1)

        # Jellyfin assigns a new item Id after a library rescan; the stable
        # series/season/episode key must prevent a second conversion.
        second = self.make_watcher(
            [self.item("new-id", 1, "2026-01-01")],
            profiles={"show": profile},
            aliases={"show": "show"},
        )
        self.assertEqual(second.poll(), [])
        self.assertEqual(second.commands, [])

    def test_no_next_episode_stays_pending_until_it_appears(self) -> None:
        source = self.root / "later" / "Show S01"
        source.mkdir(parents=True)
        (source / "Show.S01E01.mkv").write_bytes(b"")
        profile = self.module.ShowProfile(
            show_key="show",
            source_dirs={1: str(source)},
        )
        item = self.item("ep1", 1, "2026-01-01")
        item["Path"] = str(source / "Show.S01E01.mkv")
        watcher = self.make_watcher(
            [item],
            profiles={"show": profile},
            aliases={"show": "show"},
        )
        self.assertEqual(watcher.poll(), [])
        self.assertEqual(watcher.commands, [])
        self.assertFalse(watcher.state.is_seen("ep1"))
        self.assertTrue(watcher.state.data["deferred"])

        # The deferred window has passed and the episode has arrived.
        (source / "Show.S01E02.mkv").write_bytes(b"")
        for key in watcher.state.data["deferred"]:
            watcher.state.data["deferred"][key] = 0.0
        converted = watcher.poll()
        self.assertEqual(len(converted), 1)
        self.assertTrue(converted[0].endswith("Show.S01E02.mkv"))


class TestConfig(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("watch_jellyfin", "watch_jellyfin.py")

    def test_env_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "config.json"
            path.write_text("{}", encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {"JELLYFIN_API_KEY": "secret", "JELLYFIN_URL": "http://x"},
            ):
                config = self.module.load_config(str(path))
        self.assertEqual(config["api_key"], "secret")
        self.assertEqual(config["jellyfin_url"], "http://x")

    def test_inferred_base_uses_most_common(self) -> None:
        profiles = {
            "a": self.module.ShowProfile(show_key="a", base_path="/one"),
            "b": self.module.ShowProfile(show_key="b", base_path="/two"),
            "c": self.module.ShowProfile(show_key="c", base_path="/two"),
        }
        self.assertEqual(self.module.inferred_base(profiles), "/two")

    def test_playback_defaults(self) -> None:
        config = self.module.default_config()
        self.assertEqual(config["playback_stop_grace_seconds"], 120)
        self.assertTrue(config["require_credits"])
        self.assertEqual(config["credits_fallback_percent"], 95)
        self.assertEqual(config["playing_poll_seconds"], 10)

    def test_playing_poll_seconds_floor(self) -> None:
        self.assertEqual(
            self.module.playing_poll_seconds_from_config(
                {"playing_poll_seconds": 1}
            ),
            5,
        )
        self.assertEqual(
            self.module.playing_poll_seconds_from_config(
                {"playing_poll_seconds": "15"}
            ),
            15,
        )
        self.assertEqual(
            self.module.playing_poll_seconds_from_config(
                {"playing_poll_seconds": "invalid"}
            ),
            10,
        )

    def test_playback_position_only_moves_forward(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            state = self.module.State(Path(raw) / "state.json")
            state.record_playback("show|1|1", 9000, 10000)
            state.record_playback("show|1|1", 8000, 10000)
            self.assertEqual(state.playback_position("show|1|1"), 9000)
            state.record_playback("show|1|1", 9600, 10000)
            self.assertEqual(state.playback_position("show|1|1"), 9600)
            self.assertIsNone(state.playback_position("missing"))


class TestConfigReload(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("watch_jellyfin", "watch_jellyfin.py")

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config_path = self.root / "config.json"
        self.state_path = self.root / "state.json"
        self.log_path = self.root / "watcher.log"
        self.watcher = self.make_watcher()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def make_watcher(self, **overrides) -> object:
        config = {
            "api_key": "old-key",
            "jellyfin_url": "http://old:8096",
            "poll_seconds": 60,
            "state_file": str(self.state_path),
            "log_file": str(self.log_path),
            "history_files": ["/tmp/history"],
        }
        config.update(overrides)
        state = self.module.State(self.state_path)
        return self.module.Watcher(
            config,
            state,
            self.module.JellyfinClient("http://old:8096", "old-key"),
            {},
            {},
        )

    def apply(self, **overrides) -> None:
        config = dict(self.watcher.config)
        config.update(overrides)
        self.watcher.apply_config(config)

    def test_live_settings_are_applied(self) -> None:
        self.apply(
            api_key="new-key",
            jellyfin_url="http://new:8096/",
            poll_seconds=15,
            history_files=["/tmp/other-history"],
        )
        self.assertEqual(self.watcher.client.api_key, "new-key")
        self.assertEqual(self.watcher.client.url, "http://new:8096")
        self.assertEqual(self.watcher.config["poll_seconds"], 15)
        # The next poll should re-learn from the new history file.
        self.assertEqual(self.watcher._last_profile_reload, 0.0)

    def test_restart_only_keys_warn(self) -> None:
        with self.assertLogs(self.module.LOGGER, level="WARNING") as logs:
            self.apply(state_file=str(self.root / "elsewhere.json"))
        output = "\n".join(logs.output)
        self.assertIn("state_file", output)
        self.assertIn("restart", output)

    def test_reload_if_changed_applies_a_new_file(self) -> None:
        self.config_path.write_text(
            json.dumps({"api_key": "first", "poll_seconds": 60}),
            encoding="utf-8",
        )
        signature = self.module.file_signature(self.config_path)
        self.config_path.write_text(
            json.dumps(
                {
                    "api_key": "second",
                    "poll_seconds": 30,
                    "base_path": "/media",
                    "state_file": str(self.state_path),
                    "log_file": str(self.log_path),
                }
            ),
            encoding="utf-8",
        )
        result = self.module.reload_config_if_changed(
            self.watcher, self.config_path, signature
        )
        self.assertEqual(self.watcher.config["api_key"], "second")
        self.assertEqual(self.watcher.config["base_path"], "/media")
        self.assertEqual(self.watcher.client.api_key, "second")
        self.assertNotEqual(result, signature)
        self.assertEqual(result, self.module.file_signature(self.config_path))

    def test_reload_if_changed_ignores_unchanged_file(self) -> None:
        self.config_path.write_text("{}", encoding="utf-8")
        signature = self.module.file_signature(self.config_path)
        original = self.watcher.config
        result = self.module.reload_config_if_changed(
            self.watcher, self.config_path, signature
        )
        self.assertEqual(result, signature)
        self.assertIs(self.watcher.config, original)

    def test_broken_config_keeps_running_settings(self) -> None:
        self.config_path.write_text("{not json", encoding="utf-8")
        original = self.watcher.config
        with self.assertLogs(self.module.LOGGER, level="WARNING") as logs:
            result = self.module.reload_config_if_changed(
                self.watcher, self.config_path, None
            )
        self.assertIs(self.watcher.config, original)
        self.assertIsNotNone(result)
        self.assertIn("Could not reload config", "\n".join(logs.output))

    def test_missing_config_keeps_running_settings(self) -> None:
        original = self.watcher.config
        with self.assertLogs(self.module.LOGGER, level="WARNING") as logs:
            result = self.module.reload_config_if_changed(
                self.watcher, self.config_path, ("signature", 1)
            )
        self.assertIs(self.watcher.config, original)
        self.assertIsNone(result)
        self.assertIn("disappeared", "\n".join(logs.output))

    def test_poll_seconds_floor_and_fallback(self) -> None:
        self.assertEqual(
            self.module.poll_seconds_from_config({"poll_seconds": 1}), 10
        )
        self.assertEqual(
            self.module.poll_seconds_from_config({"poll_seconds": "30"}), 30
        )
        self.assertEqual(
            self.module.poll_seconds_from_config({"poll_seconds": "nope"}), 60
        )
        self.assertEqual(
            self.module.poll_seconds_from_config({"poll_seconds": None}), 60
        )


if __name__ == "__main__":
    unittest.main()
