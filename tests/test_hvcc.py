from __future__ import annotations

import importlib.util
import os
import struct
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BitWriter:
    def __init__(self) -> None:
        self.bits: list[int] = []

    def u(self, count: int, value: int) -> None:
        for shift in range(count - 1, -1, -1):
            self.bits.append((value >> shift) & 1)

    def ue(self, value: int) -> None:
        value += 1
        width = value.bit_length()
        self.u(width - 1, 0)
        self.u(width, value)

    def to_bytes(self) -> bytes:
        while len(self.bits) % 8:
            self.bits.append(0)
        out = bytearray()
        for start in range(0, len(self.bits), 8):
            byte = 0
            for bit in self.bits[start:start + 8]:
                byte = (byte << 1) | bit
            out.append(byte)
        return bytes(out)


def rbsp_to_ebsp(data: bytes) -> bytes:
    out = bytearray()
    zeros = 0
    for byte in data:
        if zeros >= 2 and byte <= 3:
            out.append(3)
            zeros = 0
        out.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(out)


CONSTRAINT = 0xA5C3F00F1234

# A synthetic Main 10 profile, level 5.0 SPS (only the fields the parser reads
# are meaningful).
def make_sps() -> bytes:
    writer = BitWriter()
    writer.u(4, 0)  # sps_video_parameter_set_id
    writer.u(3, 0)  # sps_max_sub_layers_minus1
    writer.u(1, 1)  # sps_temporal_id_nesting_flag
    writer.u(2, 0)  # general_profile_space
    writer.u(1, 0)  # general_tier_flag
    writer.u(5, 2)  # general_profile_idc (Main 10)
    writer.u(32, 0x20000000)  # compatibility flags
    writer.u(48, CONSTRAINT)  # constraint indicator flags
    writer.u(8, 150)  # general_level_idc (level 5.0)
    writer.ue(0)  # sps_seq_parameter_set_id
    writer.ue(1)  # chroma_format_idc (4:2:0)
    writer.ue(3840)  # pic_width_in_luma_samples
    writer.ue(2160)  # pic_height_in_luma_samples
    writer.u(1, 0)  # conformance_window_flag
    writer.ue(2)  # bit_depth_luma_minus8
    writer.ue(2)  # bit_depth_chroma_minus8
    writer.ue(0)  # log2_max_pic_order_cnt_lsb_minus4
    return b"\x42\x01" + rbsp_to_ebsp(writer.to_bytes())


VPS = b"\x40\x01\xaa\xbb"
SPS = make_sps()
PPS = b"\x44\x01\xcc"


def make_box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", len(payload) + 8, box_type) + payload


def make_sample() -> bytes:
    out = bytearray()
    for nal in (VPS, SPS, PPS, b"\x26\x01\xdd"):
        out += struct.pack(">I", len(nal)) + nal
    return bytes(out)


def build_mp4() -> tuple[bytes, bytes, int]:
    sample = make_sample()
    entry = make_box(b"hvc1", bytes(78) + make_box(b"hvcC", b""))
    stsd = make_box(
        b"stsd", b"\x00\x00\x00\x00" + struct.pack(">I", 1) + entry
    )
    stsz = make_box(
        b"stsz",
        b"\x00\x00\x00\x00"
        + struct.pack(">I", 0)
        + struct.pack(">I", 1)
        + struct.pack(">I", len(sample)),
    )

    def make_moov(sample_offset: int) -> bytes:
        stco = make_box(
            b"stco",
            b"\x00\x00\x00\x00"
            + struct.pack(">I", 1)
            + struct.pack(">I", sample_offset),
        )
        stbl = make_box(b"stbl", stsd + stsz + stco)
        minf = make_box(b"minf", stbl)
        mdia = make_box(b"mdia", minf)
        trak = make_box(b"trak", mdia)
        return make_box(b"moov", trak)

    ftyp = make_box(
        b"ftyp", b"isom" + struct.pack(">I", 0x200) + b"isomiso2"
    )
    placeholder = make_moov(0)
    sample_offset = len(ftyp) + len(placeholder) + 8
    moov = make_moov(sample_offset)
    assert len(moov) == len(placeholder)
    return ftyp + moov + make_box(b"mdat", sample), sample, sample_offset


def top_level(data: bytes) -> list[tuple[int, bytes, int]]:
    boxes = []
    pos = 0
    while pos + 8 <= len(data):
        size, box_type = struct.unpack(">I4s", data[pos:pos + 8])
        boxes.append((pos, box_type, size))
        pos += size
    return boxes


def find_box(data: bytes, wanted: bytes, start: int = 0, end: int | None = None):
    if end is None:
        end = len(data)
    pos = start
    while pos + 8 <= end:
        size, box_type = struct.unpack(">I4s", data[pos:pos + 8])
        if size < 8 or pos + size > end:
            break
        if box_type == wanted:
            return pos, size
        if box_type in (b"moov", b"trak", b"mdia", b"minf", b"stbl"):
            found = find_box(data, wanted, pos + 8, pos + size)
            if found:
                return found
        pos += size
    return None


class TestHevcSps(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.hdr = load_module("remove_hdr10plus_hvcc", "remove-hdr10plus.py")

    def test_parse_sps(self) -> None:
        fields = self.hdr.parse_hevc_sps(SPS)
        self.assertEqual(fields["profile_idc"], 2)
        self.assertEqual(fields["profile_space"], 0)
        self.assertEqual(fields["tier_flag"], 0)
        self.assertEqual(fields["level_idc"], 150)
        self.assertEqual(fields["compatibility"], 0x20000000)
        self.assertEqual(fields["constraint"], CONSTRAINT)
        self.assertEqual(fields["chroma_format_idc"], 1)
        self.assertEqual(fields["bit_depth_luma_minus8"], 2)
        self.assertEqual(fields["bit_depth_chroma_minus8"], 2)
        self.assertEqual(fields["num_temporal_layers"], 1)
        self.assertEqual(fields["temporal_id_nested"], 1)

    def test_build_hvcc(self) -> None:
        box = self.hdr.build_hvcc_record(VPS, SPS, PPS)
        size, box_type = struct.unpack(">I4s", box[:8])
        self.assertEqual(size, len(box))
        self.assertEqual(box_type, b"hvcC")

        payload = box[8:]
        self.assertEqual(payload[0], 1)
        self.assertEqual(payload[1], 0x02)  # profile_space 0, tier 0, Main 10
        self.assertEqual(payload[22], 3)  # three parameter-set arrays

        pos = 23
        for nal_type, expected in ((32, VPS), (33, SPS), (34, PPS)):
            self.assertEqual(payload[pos], 0x80 | nal_type)
            count = struct.unpack(">H", payload[pos + 1:pos + 3])[0]
            length = struct.unpack(">H", payload[pos + 3:pos + 5])[0]
            self.assertEqual(count, 1)
            self.assertEqual(length, len(expected))
            self.assertEqual(payload[pos + 5:pos + 5 + length], expected)
            pos += 5 + length
        self.assertEqual(pos, len(payload))


class TestHvccRepair(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.hdr = load_module("remove_hdr10plus_repair", "remove-hdr10plus.py")

    def test_repair_empty_hvcc_in_place(self) -> None:
        original, sample, sample_offset = build_mp4()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "broken.mp4")
            Path(path).write_bytes(original)

            ok, message = self.hdr.repair_hvcc(path)
            self.assertTrue(ok, message)
            self.assertIsNotNone(message)
            self.assertIn("rebuilt", message)

            repaired = Path(path).read_bytes()
            delta = len(repaired) - len(original)
            self.assertGreater(delta, 0)

            boxes = top_level(repaired)
            kinds = [box[1] for box in boxes]
            self.assertEqual(kinds[:3], [b"ftyp", b"moov", b"mdat"])
            moov_pos, _, moov_size = boxes[1]
            mdat_pos = boxes[2][0]
            self.assertEqual(moov_pos + moov_size, mdat_pos)
            self.assertEqual(mdat_pos + 8 + len(sample), len(repaired))
            self.assertEqual(repaired[mdat_pos + 8:], sample)

            moov = repaired[moov_pos:moov_pos + moov_size]
            stco = find_box(moov, b"stco")
            self.assertIsNotNone(stco)
            stco_pos, _ = stco
            offset = struct.unpack(">I", moov[stco_pos + 16:stco_pos + 20])[0]
            self.assertEqual(offset, sample_offset + delta)
            self.assertEqual(repaired[offset:offset + len(sample)], sample)

            entry = moov.find(b"hvcC")
            self.assertGreater(entry, 0)
            hvcc_pos = entry - 4
            hvcc_size = struct.unpack(">I", moov[hvcc_pos:hvcc_pos + 4])[0]
            payload = moov[hvcc_pos + 8:hvcc_pos + hvcc_size]
            self.assertEqual(payload[0], 1)
            self.assertEqual(payload[22], 3)
            self.assertEqual(payload[23], 0x80 | 32)

            ok, message = self.hdr.repair_hvcc(path)
            self.assertTrue(ok, message)
            self.assertIsNone(message)
            self.assertEqual(Path(path).read_bytes(), repaired)


class TestAtmosLabel(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mp4ify = load_module("mp4ify_atmos", "mp4ify.py")

    @staticmethod
    def audio(**overrides):
        track = {
            "stream_index": 1,
            "audio_index": 0,
            "codec": "eac3",
            "profile": "",
            "channels": 6,
            "channel_layout": "5.1(side)",
            "bit_rate_str": "768 kb/s",
            "language": "eng",
            "title": "",
            "default": True,
            "comment": False,
            "forced": False,
            "hearing_impaired": False,
        }
        track.update(overrides)
        return track

    def test_atmos_from_profile(self) -> None:
        track = self.audio(profile="Dolby Digital Plus + Dolby Atmos")
        self.assertTrue(self.mp4ify.is_atmos_track(track))
        desc = self.mp4ify.format_audio_desc(track)
        self.assertIn("[Atmos, default]", desc)

    def test_atmos_from_title(self) -> None:
        track = self.audio(codec="truehd", title="Atmos 7.1", default=False)
        self.assertTrue(self.mp4ify.is_atmos_track(track))
        self.assertIn("[Atmos]", self.mp4ify.format_audio_desc(track))

    def test_non_atmos(self) -> None:
        track = self.audio(profile="Dolby Digital Plus")
        self.assertFalse(self.mp4ify.is_atmos_track(track))
        self.assertNotIn("Atmos", self.mp4ify.format_audio_desc(track))


if __name__ == "__main__":
    unittest.main()
