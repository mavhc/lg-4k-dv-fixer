from __future__ import annotations

import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent

import sys

sys.path.insert(0, str(ROOT / "tests"))
from test_hvcc import load_module, make_box, build_mp4  # noqa: E402


hdr10plus = load_module("remove_hdr10plus_dovi", "remove-hdr10plus.py")
mp4ify = load_module("mp4ify_dovi", "mp4ify.py")


class DoviBoxTests(unittest.TestCase):
    def _build_faststart_mp4(self) -> tuple[bytes, int]:
        """Build a minimal faststart MP4 (ftyp + moov + mdat) without dvcC."""
        # Reuse test_hvcc's build_mp4 layout (ftyp + mdat + moov) and flip moov before mdat
        ftyp = make_box(b"ftyp", b"isom\x00\x00\x02\x00isommp41")
        raw_mp4, _, _ = build_mp4()
        boxes = {}
        pos = 0
        while pos < len(raw_mp4):
            size = struct.unpack(">I", raw_mp4[pos:pos + 4])[0]
            btype = raw_mp4[pos + 4:pos + 8]
            boxes[btype] = raw_mp4[pos:pos + size]
            pos += size
        moov = bytearray(boxes[b"moov"])
        mdat = boxes[b"mdat"]
        # Recompute stco offset for faststart: sample sits right after ftyp + moov + 8-byte mdat header
        sample_offset = len(ftyp) + len(moov) + 8
        stco_idx = moov.find(b"stco")
        self.assertNotEqual(stco_idx, -1)
        struct.pack_into(">I", moov, stco_idx + 12, sample_offset)
        return ftyp + bytes(moov) + mdat, sample_offset

    def test_repair_dovi_box_faststart_profile5(self) -> None:
        mp4_bytes, orig_sample_offset = self._build_faststart_mp4()
        dovi = {
            "dv_version_major": 1,
            "dv_version_minor": 0,
            "dv_profile": 5,
            "dv_level": 6,
            "rpu_present_flag": 1,
            "el_present_flag": 0,
            "bl_present_flag": 1,
            "dv_bl_signal_compatibility_id": 0,
        }
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tf:
            tf.write(mp4_bytes)
            path = Path(tf.name)
        try:
            ok, msg = hdr10plus.repair_dovi_box(str(path), dovi)
            self.assertTrue(ok)
            self.assertIn("dvcC", msg)
            self.assertIn("Profile 5", msg)

            updated = path.read_bytes()
            self.assertEqual(len(updated), len(mp4_bytes) + 32)
            self.assertIn(b"dvcC", updated)

            # stco offset should have shifted by +32 bytes
            stco_idx = updated.find(b"stco")
            new_sample_offset = struct.unpack(">I", updated[stco_idx + 12:stco_idx + 16])[0]
            self.assertEqual(new_sample_offset, orig_sample_offset + 32)

            # Second call should be a no-op
            ok2, msg2 = hdr10plus.repair_dovi_box(str(path), dovi)
            self.assertTrue(ok2)
            self.assertIsNone(msg2)
        finally:
            path.unlink(missing_ok=True)

    def test_repair_dovi_box_post_mdat_profile8(self) -> None:
        raw_mp4, _, _ = build_mp4()
        dovi = {
            "dv_version_major": 1,
            "dv_version_minor": 0,
            "dv_profile": 8,
            "dv_level": 6,
            "rpu_present_flag": 1,
            "el_present_flag": 0,
            "bl_present_flag": 1,
            "dv_bl_signal_compatibility_id": 1,
        }
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tf:
            tf.write(raw_mp4)
            path = Path(tf.name)
        try:
            ok, msg = hdr10plus.repair_dovi_box(str(path), dovi)
            self.assertTrue(ok)
            self.assertIn("dvvC", msg)
            self.assertIn("Profile 8", msg)
            self.assertIn(b"dvvC", path.read_bytes())
        finally:
            path.unlink(missing_ok=True)

    def test_infer_dovi_from_frame_profile5_and_profile8(self) -> None:
        p5_payload = json.dumps({
            "streams": [{
                "width": 3840,
                "height": 2160,
                "r_frame_rate": "24000/1001",
                "color_range": "pc",
            }],
            "frames": [{
                "width": 3840,
                "height": 2160,
                "color_range": "pc",
                "side_data_list": [
                    {"side_data_type": "Dolby Vision RPU Data"},
                    {
                        "side_data_type": "Dolby Vision Metadata",
                        "disable_residual_flag": 1,
                        "signal_color_space": 2,
                        "signal_eotf": 65535,
                        "bl_video_full_range_flag": 1,
                    },
                ],
            }],
        })
        with mock.patch.object(
            hdr10plus.subprocess,
            "run",
            return_value=mock.Mock(returncode=0, stdout=p5_payload),
        ):
            res = hdr10plus.infer_dovi_from_frame("dummy.mkv")
        self.assertEqual(res["dv_profile"], 5)
        self.assertEqual(res["dv_level"], 6)
        self.assertEqual(res["dv_bl_signal_compatibility_id"], 0)

        p8_payload = json.dumps({
            "streams": [{
                "width": 3840,
                "height": 2160,
                "r_frame_rate": "24/1",
                "color_transfer": "smpte2084",
                "color_range": "tv",
            }],
            "frames": [{
                "side_data_list": [
                    {
                        "side_data_type": "Dolby Vision Metadata",
                        "disable_residual_flag": 1,
                        "signal_color_space": 0,
                        "signal_eotf": 0,
                    },
                ],
            }],
        })
        with mock.patch.object(
            hdr10plus.subprocess,
            "run",
            return_value=mock.Mock(returncode=0, stdout=p8_payload),
        ):
            res8 = hdr10plus.infer_dovi_from_frame("dummy.mkv")
        self.assertEqual(res8["dv_profile"], 8)
        self.assertEqual(res8["dv_level"], 6)
        self.assertEqual(res8["dv_bl_signal_compatibility_id"], 1)


if __name__ == "__main__":
    unittest.main()
