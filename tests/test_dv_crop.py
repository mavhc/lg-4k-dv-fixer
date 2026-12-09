from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeStream:
    def close(self) -> None:
        pass


class _FakeProcess:
    returncode = 0

    def __init__(self, *args, **kwargs) -> None:
        self.stdout = _FakeStream()

    def wait(self) -> int:
        return 0


class TestDvCrop(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_module("remove_hdr10plus", "remove-hdr10plus.py")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work_dir = self.temp.name
        self.offsets = dict.fromkeys(self.module.LEVEL5_COLUMNS, 276)

        # Keep the test hermetic: no ffmpeg, dovi_tool or real media.
        self._patches = {
            "subprocess": types.SimpleNamespace(
                Popen=_FakeProcess,
                run=self._fake_run,
                PIPE=-1,
                DEVNULL=open(os.devnull, "wb"),
            ),
            "count_rpu_frames": lambda path: 20,
            "detect_shot_starts": lambda source, info, work_dir: [0, 10],
            "extract_dv_levels": lambda path, work_dir: (
                {frame: (0, 100, 50) for frame in range(20)},
                {},
                self.offsets,
                {},
            ),
            "presentation_order": lambda packet_pts: list(range(20)),
        }
        self._originals = {}
        for name, value in self._patches.items():
            self._originals[name] = getattr(self.module, name)
            setattr(self.module, name, value)
            self.addCleanup(setattr, self.module, name, self._originals[name])
        self.addCleanup(self._patches["subprocess"].DEVNULL.close)

    def _fake_run(self, cmd, **kwargs):
        output = cmd[cmd.index("-o") + 1]
        with open(output, "wb"):
            pass
        return types.SimpleNamespace(returncode=0)

    def _config(self, crop: bool) -> dict:
        self.module.prepare_dv_at_cuts(
            "source.mkv", {"video_index": 0}, self.work_dir, crop=crop
        )
        with open(os.path.join(self.work_dir, "dv_cuts.json")) as handle:
            return json.load(handle)

    def test_crop_zeroes_level5(self) -> None:
        config = self._config(crop=True)
        self.assertEqual(
            config["level5"], dict.fromkeys(self.module.LEVEL5_COLUMNS, 0)
        )
        self.assertEqual(len(config["shots"]), 2)

    def test_without_crop_keeps_level5(self) -> None:
        config = self._config(crop=False)
        self.assertEqual(config["level5"], self.offsets)


if __name__ == "__main__":
    unittest.main()
