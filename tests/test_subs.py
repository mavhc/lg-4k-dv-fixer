from __future__ import annotations

import contextlib
import importlib.util
import io
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestTruncatedSubtitles(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("mp4ify", "mp4ify.py")

    def run_helper(self, indices, info, duration):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            kept = self.module.drop_truncated_subtitles(
                indices, info, duration
            )
        return kept, output.getvalue()

    def test_drops_truncated_track(self) -> None:
        kept, output = self.run_helper(
            [1, 3],
            {
                1: {"language": "eng", "duration": 100.0},
                3: {"language": "eng", "duration": 2800.0},
            },
            3000.0,
        )
        self.assertEqual(kept, [3])
        self.assertIn("ends at 1:40", output)
        self.assertIn("Removing it from the output", output)
        self.assertIn("removed 1 truncated track(s)", output)

    def test_keeps_forced_track(self) -> None:
        kept, output = self.run_helper(
            [1],
            {1: {"language": "eng", "duration": 100.0, "forced": True}},
            3000.0,
        )
        self.assertEqual(kept, [1])
        self.assertEqual(output, "")

    def test_keeps_track_within_threshold(self) -> None:
        kept, output = self.run_helper(
            [1],
            {1: {"language": "eng", "duration": 2500.0}},
            3000.0,
        )
        self.assertEqual(kept, [1])
        self.assertEqual(output, "")

    def test_keeps_track_without_duration(self) -> None:
        kept, output = self.run_helper(
            [1],
            {1: {"language": "eng", "duration": None}},
            3000.0,
        )
        self.assertEqual(kept, [1])
        self.assertEqual(output, "")

    def test_short_video_is_never_dropped(self) -> None:
        kept, output = self.run_helper(
            [1],
            {1: {"language": "eng", "duration": 5.0}},
            30.0,
        )
        self.assertEqual(kept, [1])
        self.assertEqual(output, "")

    def test_keeps_foreign_parts_track_that_ends_early(self) -> None:
        # A foreign-parts-only track legitimately has few lines and ends long
        # before the video; it must not be treated as truncated.
        kept, output = self.run_helper(
            [1],
            {1: {"language": "eng", "duration": 120.0, "title": "Foreign Parts Only"}},
            3000.0,
        )
        self.assertEqual(kept, [1])
        self.assertEqual(output, "")


class TestForcedSubtitleTitles(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("mp4ify", "mp4ify.py")

    def test_recognises_forced_style_titles(self) -> None:
        for title in (
            "Foreign Parts Only",
            "English [Forced]",
            "Forced Narrative",
            "Signs & Songs",
            "Signs and Songs",
            "Signs/Songs",
        ):
            self.assertTrue(
                self.module.subtitle_title_is_forced(title), title
            )

    def test_ignores_normal_track_titles(self) -> None:
        for title in ("English", "English SDH", "Full subtitles", "Commentary"):
            self.assertFalse(
                self.module.subtitle_title_is_forced(title), title
            )

    def test_forced_output_indices(self) -> None:
        subs = [5, 7, 9]
        info = {
            5: {"title": "Foreign Parts Only"},
            7: {"title": "English"},
            9: {"forced": True},
        }
        self.assertEqual(
            self.module.forced_subtitle_output_indices(subs, info), [0, 2]
        )


if __name__ == "__main__":
    unittest.main()
