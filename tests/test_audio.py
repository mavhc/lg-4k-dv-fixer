from __future__ import annotations

import contextlib
import importlib.util
import io
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AudioTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("mp4ify_audio", "mp4ify.py")

    @staticmethod
    def track(stream_index, language, **overrides):
        audio = {
            "stream_index": stream_index,
            "audio_index": stream_index - 1,
            "codec": "aac",
            "profile": "",
            "channels": 2,
            "channel_layout": "stereo",
            "bit_rate_str": "128 kb/s",
            "language": language,
            "title": "",
            "default": False,
            "comment": False,
            "forced": False,
            "hearing_impaired": False,
            "disposition": {"default": 0},
        }
        audio.update(overrides)
        return audio


class TestLanguageNormalisation(AudioTestCase):
    def test_names_and_codes_normalise(self) -> None:
        cases = {
            "eng": "eng",
            "en": "eng",
            "English": "eng",
            "ENGLISH": "eng",
            "en-US": "eng",
            "en_GB": "eng",
            "fre": "fre",
            "fra": "fre",
            "fr": "fre",
            "french": "fre",
            "jpn": "jpn",
            "ja": "jpn",
            "japanese": "jpn",
            "und": "und",
            "": "",
            None: "",
        }
        for value, expected in cases.items():
            self.assertEqual(
                self.module.normalise_language_code(value), expected, value
            )


class TestAudioOrdering(AudioTestCase):
    def test_english_moves_first_preserving_other_order(self) -> None:
        jpn = self.track(1, "jpn")
        eng = self.track(2, "eng")
        fre = self.track(3, "fre")
        ordered = self.module.order_audio_tracks([jpn, eng, fre])
        self.assertEqual([t["stream_index"] for t in ordered], [2, 1, 3])

    def test_no_english_keeps_order(self) -> None:
        jpn = self.track(1, "jpn")
        fre = self.track(2, "fre")
        ordered = self.module.order_audio_tracks([jpn, fre])
        self.assertEqual([t["stream_index"] for t in ordered], [1, 2])

    def test_primary_english_prefers_default_non_commentary(self) -> None:
        jpn = self.track(1, "jpn")
        eng_comment = self.track(2, "eng", comment=True)
        eng_default = self.track(3, "eng", default=True)
        ordered = self.module.order_audio_tracks(
            [jpn, eng_comment, eng_default]
        )
        self.assertEqual([t["stream_index"] for t in ordered], [3, 2, 1])

    def test_english_only_filters_and_orders(self) -> None:
        jpn = self.track(1, "jpn")
        eng_stereo = self.track(2, "eng")
        eng_main = self.track(3, "eng", default=True)
        fre = self.track(4, "fre")
        selected = self.module.english_audio_tracks(
            [jpn, eng_stereo, eng_main, fre]
        )
        self.assertEqual(
            [t["stream_index"] for t in selected], [3, 2]
        )


class TestAudioLanguageMatching(AudioTestCase):
    def test_matches_code_and_full_name(self) -> None:
        tracks = [
            self.track(1, "jpn"),
            self.track(2, "eng"),
            self.track(3, "fre"),
        ]
        for requested in ("eng", "en", "english", "English"):
            matches = self.module.audio_tracks_for_language(tracks, requested)
            self.assertEqual([t["stream_index"] for t in matches], [2])

    def test_title_fallback_when_language_unknown(self) -> None:
        tracks = [
            self.track(1, "und", title="English 5.1"),
            self.track(2, "und", title="Commentary"),
        ]
        matches = self.module.audio_tracks_for_language(tracks, "eng")
        self.assertEqual([t["stream_index"] for t in matches], [1])

    def test_parse_audio_track_spec(self) -> None:
        self.assertEqual(
            self.module.parse_audio_track_spec("2"), ("index", 2)
        )
        self.assertEqual(
            self.module.parse_audio_track_spec(0), ("index", 0)
        )
        self.assertEqual(
            self.module.parse_audio_track_spec("english"),
            ("language", "english"),
        )


class TestAudioSelection(AudioTestCase):
    def test_single_language_match_returns_track(self) -> None:
        tracks = [self.track(1, "jpn"), self.track(2, "eng")]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            chosen = self.module.select_audio_by_language(
                tracks, "english", "Show.S01E01.mkv", interactive=False
            )
        self.assertEqual(chosen["stream_index"], 2)
        self.assertIn("Specified audio language 'english'", output.getvalue())

    def test_multiple_matches_prompt_lets_user_choose(self) -> None:
        tracks = [
            self.track(1, "eng", default=True),
            self.track(2, "eng", comment=True),
        ]
        output = io.StringIO()
        with contextlib.redirect_stdout(output), mock.patch(
            "builtins.input", side_effect=["1"]
        ):
            chosen = self.module.select_audio_by_language(
                tracks,
                "eng",
                "Show.S01E01.mkv",
                interactive=True,
            )
        self.assertEqual(chosen["stream_index"], 2)
        self.assertIn("matching language 'eng'", output.getvalue())
        self.assertIn("Selected track [1]", output.getvalue())

    def test_multiple_matches_without_terminal_uses_default(self) -> None:
        tracks = [
            self.track(1, "eng"),
            self.track(2, "eng", default=True),
        ]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            chosen = self.module.select_audio_by_language(
                tracks,
                "eng",
                "Show.S01E01.mkv",
                interactive=False,
            )
        self.assertEqual(chosen["stream_index"], 2)
        self.assertIn("no terminal", output.getvalue())

    def test_multiple_matches_dry_run_does_not_prompt(self) -> None:
        tracks = [self.track(1, "eng"), self.track(2, "eng")]
        output = io.StringIO()
        with contextlib.redirect_stdout(output), mock.patch(
            "builtins.input", side_effect=AssertionError("prompted")
        ):
            chosen = self.module.select_audio_by_language(
                tracks, "eng", "Show.S01E01.mkv", dry_run=True
            )
        self.assertEqual(chosen["stream_index"], 1)
        self.assertIn("Would prompt", output.getvalue())

    def test_no_language_match_returns_none(self) -> None:
        tracks = [self.track(1, "jpn")]
        chosen = self.module.select_audio_by_language(
            tracks, "eng", "Show.S01E01.mkv", interactive=False
        )
        self.assertIsNone(chosen)

    def test_language_prompt_does_not_accept_all(self) -> None:
        tracks = [self.track(1, "eng"), self.track(2, "eng")]
        output = io.StringIO()
        with contextlib.redirect_stdout(output), mock.patch(
            "builtins.input", side_effect=["a", "0"]
        ):
            chosen = self.module.prompt_user_select_audio(
                tracks, "Show.S01E01.mkv", allow_all=False
            )
        self.assertEqual(chosen["stream_index"], 1)
        self.assertIn("Invalid choice 'a'", output.getvalue())


class TestAudioArguments(AudioTestCase):
    def test_disposition_preserves_flags_and_toggles_default(self) -> None:
        track = self.track(
            1,
            "eng",
            disposition={"default": 1, "comment": 1, "hearing_impaired": 1},
        )
        self.assertEqual(
            self.module.format_audio_disposition(track, clear_default=True),
            "comment+hearing_impaired",
        )
        track["disposition"] = {"default": 0, "comment": 1}
        self.assertEqual(
            self.module.format_audio_disposition(track, make_default=True),
            "comment+default",
        )
        plain = self.track(2, "fre")
        self.assertEqual(
            self.module.format_audio_disposition(plain, clear_default=True),
            "0",
        )

    def test_map_and_disposition_args_follow_audio_order(self) -> None:
        jpn = self.track(1, "jpn", default=True)
        eng = self.track(2, "eng")
        ordered = self.module.order_audio_tracks([jpn, eng])
        self.assertEqual(
            self.module.audio_map_args(ordered, "0"),
            ["-map", "0:2", "-map", "0:1"],
        )
        args = self.module.audio_disposition_args(
            ordered, selected_audio=None, force_default_first=True
        )
        self.assertEqual(
            args,
            [
                "-disposition:a:0", "default",
                "-disposition:a:1", "0",
            ],
        )

    def test_single_selected_track_is_default(self) -> None:
        eng = self.track(2, "eng")
        self.assertEqual(
            self.module.audio_disposition_args(
                [eng], selected_audio=eng, force_default_first=False
            ),
            ["-disposition:a:0", "default"],
        )

    def test_no_english_leaves_dispositions_alone(self) -> None:
        jpn = self.track(1, "jpn", default=True)
        self.assertEqual(
            self.module.audio_disposition_args(
                [jpn], selected_audio=None, force_default_first=False
            ),
            [],
        )
        self.assertEqual(
            self.module.audio_map_args(None, "1"),
            ["-map", "1:a?"],
        )


if __name__ == "__main__":
    unittest.main()
