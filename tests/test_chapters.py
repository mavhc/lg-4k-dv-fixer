from __future__ import annotations

import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent


def load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestSharedRuns(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("chapters", "chapters.py")

    def test_finds_shifted_segment(self) -> None:
        rng = np.random.default_rng(1234)
        rate = 8.0
        a = rng.integers(1, 2**32, size=800, dtype=np.uint64).astype(np.uint32)
        b = rng.integers(1, 2**32, size=800, dtype=np.uint64).astype(np.uint32)
        # Copy a 20 second block of a into b, 30 seconds later.
        b[240:400] = a[0:160]

        runs = self.module.shared_runs(a, b, rate, min_seconds=4.0)
        self.assertTrue(runs)
        start, end = runs[0]
        self.assertLessEqual(abs(start - 0.0), 1.0)
        self.assertGreaterEqual(end, 18.0)

    def test_ignores_constant_silence(self) -> None:
        # Digital silence is one repeating fingerprint; it must not become
        # a shared "intro" just because both files are quiet.
        silence = np.zeros(40, dtype=np.uint32)
        self.assertEqual(
            self.module.shared_runs(silence, silence, 8.0, min_seconds=2.0),
            [],
        )

    def test_ignores_long_silence_but_finds_music(self) -> None:
        rng = np.random.default_rng(99)
        block = rng.integers(1, 2**32, size=160, dtype=np.uint64)
        block = block.astype(np.uint32)
        # Most of both files is silence; a shared music block sits elsewhere.
        a = np.zeros(800, dtype=np.uint32)
        b = np.zeros(800, dtype=np.uint32)
        a[400:560] = block
        b[200:360] = block
        runs = self.module.shared_runs(a, b, 8.0, min_seconds=4.0)
        self.assertEqual(len(runs), 1)
        start, end = runs[0]
        self.assertAlmostEqual(start, 50.0, delta=1.5)
        self.assertAlmostEqual(end, 70.0, delta=1.5)


class TestConsensusIntro(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("chapters", "chapters.py")

    def test_picks_interval_with_most_support(self) -> None:
        runs = [
            [(100.0, 130.0)],
            [(100.5, 130.5)],
            [(99.5, 129.5)],
            [(60.0, 64.0)],
        ]
        result = self.module.consensus_intro(runs, duration=1500.0)
        self.assertIsNotNone(result)
        start, end = result
        self.assertLess(start, 100.0)
        self.assertGreater(end, 130.0)
        self.assertEqual(result, self.module.consensus_intro(runs, 1500.0))

    def test_rejects_single_support_when_many_siblings(self) -> None:
        runs = [[(100.0, 130.0)], [], []]
        result = self.module.consensus_intro(runs, duration=1500.0)
        self.assertIsNone(result)

    def test_ignores_matches_near_the_end(self) -> None:
        # A shared production logo at the end must not become the intro.
        runs = [[(1299.0, 1302.0)] for _ in range(4)]
        result = self.module.consensus_intro(runs, duration=1305.0)
        self.assertIsNone(result)


class TestCredits(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("chapters", "chapters.py")

    def make_stats(self, credits_at=None, mid=None, dark_tail=None, logo=False):
        times = np.arange(2400.0, 3600.0, 2.0)
        black = np.full(len(times), 0.10)
        mean = np.full(len(times), 0.25)
        colour = np.full(len(times), 0.12)
        if dark_tail is not None:
            tail = times >= dark_tail
            black[tail] = 0.60
            mean[tail] = 0.07
            colour[tail] = 0.02
        if credits_at is not None:
            tail = times >= credits_at
            black[tail] = 0.97
            mean[tail] = 0.02
            colour[tail] = 0.0
        if mid is not None:
            scene = (times >= mid) & (times < mid + 14.0)
            black[scene] = 0.10
            mean[scene] = 0.40
            colour[scene] = 0.20
        if logo:
            card = times >= times[-1] - 18.0
            black[card] = 0.0
            mean[card] = 0.80
            colour[card] = 0.25
        return times, black, mean, colour

    def test_detects_black_credits(self) -> None:
        times, black, mean, colour = self.make_stats(credits_at=3300.0)
        result = self.module.credits_from_stats(times, black, mean, colour, 3600.0)
        self.assertIsNotNone(result["credits_start"])
        self.assertLessEqual(abs(result["credits_start"] - 3300.0), 2.0)
        self.assertIsNone(result["mid_credits"])

    def test_rejects_dark_scene(self) -> None:
        times, black, mean, colour = self.make_stats(dark_tail=3200.0)
        result = self.module.credits_from_stats(times, black, mean, colour, 3600.0)
        self.assertIsNone(result["credits_start"])

    def test_detects_mid_credits_scene(self) -> None:
        times, black, mean, colour = self.make_stats(
            credits_at=3300.0, mid=3400.0
        )
        result = self.module.credits_from_stats(times, black, mean, colour, 3600.0)
        self.assertIsNotNone(result["mid_credits"])
        self.assertLessEqual(abs(result["mid_credits"] - 3400.0), 2.0)

    def test_ignores_trailing_logo_card(self) -> None:
        times, black, mean, colour = self.make_stats(
            credits_at=3300.0, logo=True
        )
        result = self.module.credits_from_stats(times, black, mean, colour, 3600.0)
        self.assertIsNotNone(result["credits_start"])
        self.assertLessEqual(abs(result["credits_start"] - 3300.0), 2.0)


class TestRecap(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("chapters", "chapters.py")

    def test_detects_previously_on(self) -> None:
        cues = [
            (2.0, 6.0, "Previously on The Night Agent..."),
            (7.0, 12.0, "Our office received reports."),
            (13.0, 40.0, "And then this happened."),
            (120.0, 125.0, "Later dialogue."),
        ]
        result = self.module.detect_recap(cues, duration=3000.0)
        self.assertIsNotNone(result)
        start, end = result
        self.assertLessEqual(start, 2.0)
        self.assertGreaterEqual(end, 40.0)
        self.assertLess(end, 100.0)

    def test_no_phrase_returns_none(self) -> None:
        cues = [(2.0, 6.0, "Just normal dialogue.")]
        self.assertIsNone(self.module.detect_recap(cues, duration=3000.0))

    def test_capped_by_intro(self) -> None:
        cues = [
            (2.0, 6.0, "Previously on..."),
            (7.0, 30.0, "Recap continues."),
        ]
        result = self.module.detect_recap(cues, duration=3000.0, intro_start=20.0)
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result[1], 20.0)

    def test_does_not_run_past_recap_window(self) -> None:
        cues = [(2.0, 6.0, "Previously on...")]
        cues += [(10.0 + i * 5.0, 14.0 + i * 5.0, "Recap scene.") for i in range(50)]
        result = self.module.detect_recap(cues, duration=3000.0)
        self.assertIsNotNone(result)
        self.assertLessEqual(result[1], 180.0)


class TestBuildChapters(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("chapters", "chapters.py")

    def test_contiguous_and_ordered(self) -> None:
        chapters = self.module.build_chapters(
            3000.0,
            intro=(600.0, 630.0),
            recap=(2.0, 60.0),
            credits_start=2700.0,
        )
        self.assertTrue(chapters)
        self.assertEqual(chapters[0]["start"], 0.0)
        self.assertEqual(chapters[-1]["end"], 3000.0)
        for previous, current in zip(chapters, chapters[1:]):
            self.assertAlmostEqual(previous["end"], current["start"])
        titles = [chapter["title"] for chapter in chapters]
        self.assertIn("Recap", titles)
        self.assertIn("Intro", titles)
        self.assertIn("End Credits", titles)

    def test_empty_when_nothing_detected(self) -> None:
        self.assertEqual(self.module.build_chapters(3000.0), [])

    def test_drops_overlapping_recap(self) -> None:
        chapters = self.module.build_chapters(
            3000.0,
            intro=(100.0, 130.0),
            recap=(2.0, 110.0),
        )
        titles = [chapter["title"] for chapter in chapters]
        self.assertIn("Recap", titles)
        self.assertIn("Intro", titles)
        for chapter in chapters:
            self.assertLess(chapter["end"], 3000.1)


class TestMetadataAndParsing(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("chapters", "chapters.py")

    def test_write_ffmetadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "chapters.ffmeta"
            self.module.write_ffmetadata(
                [
                    {"start": 0, "end": 4, "title": "Opening"},
                    {"start": 4, "end": 8, "title": "A=B; C#D"},
                ],
                target,
            )
            text = target.read_text()
        self.assertTrue(text.startswith(";FFMETADATA1"))
        self.assertIn("START=0", text)
        self.assertIn("END=4000", text)
        self.assertIn("title=A\\=B\\; C\\#D", text)

    def test_parse_srt_with_markup(self) -> None:
        cues = self.module._parse_srt(
            "1\n00:00:05,000 --> 00:00:07,500\n<i>Hello</i> there\n\n"
            "2\n00:00:08,000 --> 00:00:09,000\nSecond line\n"
        )
        self.assertEqual(len(cues), 2)
        self.assertAlmostEqual(cues[0][0], 5.0)
        self.assertAlmostEqual(cues[0][1], 7.5)
        self.assertEqual(cues[0][2], "Hello there")


class TestFindSiblings(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("chapters", "chapters.py")

    def test_matches_show_and_season(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = root / "My.Show.S01E01.mkv"
            for name in (
                "My.Show.S01E02.mkv",
                "My.Show.S01E03.mp4",
                "My.Show.S02E01.mkv",
                "Other.Show.S01E01.mkv",
                "notes.txt",
            ):
                (root / name).write_text("")
            siblings = self.module.find_siblings(
                current, [root], season=1, show_name="My Show"
            )
        names = sorted(path.name for path in siblings)
        self.assertEqual(
            names, ["My.Show.S01E02.mkv", "My.Show.S01E03.mp4"]
        )


class TestChapterPlan(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module("mp4ify", "mp4ify.py")

    def test_no_source_chapters_always_detects(self) -> None:
        for keep in (False, True):
            for replace in (False, True):
                for interactive in (False, True):
                    self.assertEqual(
                        self.module.plan_chapter_mode(
                            [], keep, replace, interactive
                        ),
                        "detect",
                    )

    def test_keep_flag_keeps_existing(self) -> None:
        self.assertEqual(
            self.module.plan_chapter_mode([(0, 10, "Intro")], True, False, True),
            "keep",
        )
        # Keeping wins even if both flags are somehow supplied.
        self.assertEqual(
            self.module.plan_chapter_mode([(0, 10, "Intro")], True, True, True),
            "keep",
        )

    def test_replace_flag_replaces_existing(self) -> None:
        self.assertEqual(
            self.module.plan_chapter_mode([(0, 10, "Intro")], False, True, False),
            "replace",
        )

    def test_asks_when_interactive(self) -> None:
        self.assertEqual(
            self.module.plan_chapter_mode([(0, 10, "Intro")], False, False, True),
            "ask",
        )

    def test_keeps_by_default_when_not_interactive(self) -> None:
        self.assertEqual(
            self.module.plan_chapter_mode([(0, 10, "Intro")], False, False, False),
            "keep",
        )

    def test_prompt_defaults_to_keep(self) -> None:
        from unittest import mock

        chapters = [
            (0.0, 1080.0, "Chapter 1"),
            (1080.0, 1620.0, "Chapter 2"),
            (1620.0, 3301.0, "Chapter 3"),
        ]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with mock.patch("builtins.input", return_value=""):
                self.assertEqual(
                    self.module.prompt_user_chapter_action(chapters, "x.mkv"),
                    "keep",
                )
            with mock.patch("builtins.input", return_value="k"):
                self.assertEqual(
                    self.module.prompt_user_chapter_action(chapters, "x.mkv"),
                    "keep",
                )
        text = out.getvalue()
        self.assertIn("0:00 - 18:00  Chapter 1", text)
        self.assertIn("27:00 - 55:01  Chapter 3", text)

    def test_prompt_can_replace(self) -> None:
        from unittest import mock

        with contextlib.redirect_stdout(io.StringIO()):
            with mock.patch("builtins.input", return_value="r"):
                self.assertEqual(
                    self.module.prompt_user_chapter_action(
                        [(0.0, 10.0, "Intro")], "x.mkv"
                    ),
                    "replace",
                )


if __name__ == "__main__":
    unittest.main()
