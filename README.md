# lg-4k-dv-fixer

Utilities for making 4K Dolby Vision / HDR10+ remuxes behave on LG TVs and
older AV receivers connected over plain HDMI ARC.

The tools focus on three things that commonly break playback on webOS:

- HDR10+ metadata that the TV or receiver mishandles (removed while keeping
  Dolby Vision intact).
- MP4 layouts that webOS cannot direct-play (padded `moov` boxes, fragmented
  MP4, chapter markers).
- Audio tracks that start at a non-zero timestamp, which some TVs refuse to
  play over ARC.

There is also an opt-in fix for Dolby Vision releases whose metadata refreshes
several times inside a single shot: some TVs (notably the LG C9) apply each
refresh as a visible brightness step, so long bright takes appear to pump.
`--dv-at-cuts` rebuilds the metadata so it only changes on real cuts.

Everything is stream-copy based. No re-encoding, no full-size intermediate
video files, and low memory/disk use.

## Files

| File | Purpose |
| --- | --- |
| `mp4ify.py` | Batch-organises TV episodes and films into MP4 files for a media library. Tags HEVC as `hvc1`, converts text subtitles to `mov_text`, strips chapters by default, and optionally removes HDR10+ while keeping Dolby Vision. |
| `remove-hdr10plus.py` | Standalone streaming HDR10+ stripper for Dolby Vision HEVC sources. Pipes `ffmpeg -> dovi_tool -> ffmpeg`, restores the Dolby Vision configuration record (`dvvC`/`dvcC`), and repairs B-frame presentation timing. |
| `check_mp4.py` | Integrity checker: container structure, HDR/DV metadata, decode errors, frozen frames, PTS discontinuities, and audio decode. |
| `fix_subtitles.py` | Repairs `.srt` files: mojibake, smart quotes/typography, and UTF-8 BOM, with optional ASCII transliteration. |

## Requirements

- Python 3.9+
- `ffmpeg` and `ffprobe` on `PATH`
- `tqdm` for `mp4ify.py` (`pip install tqdm`)
- [`dovi_tool`](https://github.com/quietvoid/dovi_tool) on `PATH` for HDR10+
  removal and `--dv-at-cuts`

`mp4ify.py --remove-hdr10plus` loads `remove-hdr10plus.py` from the same
directory, so keep the two files together.

## Usage

### Convert and file TV episodes / films

```bash
./mp4ify.py -b /path/to/media/library -i /path/to/downloads/Show.S01E01.mkv
```

Preview first:

```bash
./mp4ify.py -b /path/to/media/library --dry-run -i /path/to/downloads/*.mkv
```

Useful options:

| Option | Effect |
| --- | --- |
| `-d`, `--delete-source` | Delete each original input after a successful conversion (off by default). |
| `-r`, `--remove-previous` | Remove the previous episode's MP4 from the destination folder. |
| `--no-subs` | Do not include subtitles. |
| `--subs-langs eng,en` | Embed only these subtitle languages (ISO 639-1 or 639-2). Keeps the track count low. |
| `--all-subs` | Embed every subtitle language. A release with more than 8 tracks keeps only the audio language unless this is set. |
| `--flat` | Do not create subdirectories for films. |
| `-a`, `--select-audio` | Prompt for which audio track to keep. |
| `--audio-track N` | Non-interactive audio track selection. |
| `--keep-chapters` | Keep chapter markers (default strips them). |
| `--remove-hdr10plus` | Strip HDR10+ from Dolby Vision HEVC while keeping Dolby Vision. |
| `--dv-at-cuts` | Rebuild Dolby Vision metadata so it only changes at real shot cuts (fixes brightness pumping; implies Dolby Vision processing). |
| `--skip-space-check` | Bypass the free-space estimate. |

### Remove HDR10+ from a single file

```bash
./remove-hdr10plus.py -k input.mkv
```

`-k` keeps the original. Without it the source is deleted after a successful
conversion; use `-k` when you want to keep it.

### Check a finished file

```bash
./check_mp4.py output.mp4
./check_mp4.py output.mp4 --full        # decode the whole file
./check_mp4.py output.mp4 --first-minutes 10
```

### Repair .srt files

```bash
./fix_subtitles.py -n -r /path/to/subtitles     # preview only
./fix_subtitles.py -r /path/to/subtitles        # apply fixes
./fix_subtitles.py --ascii -r /path/to/subtitles
```

## How the fixes work

### HDR10+ removal

The HEVC stream is extracted to a pipe, cleaned by
`dovi_tool --drop-hdr10plus convert`, stamped and wrapped in a timed stream
(see below), and muxed straight into the output MP4. Dolby Vision RPU data is
preserved. No intermediate video or audio file is written, so a two-hour 4K
episode needs only a few megabytes of temporary space.

### Interleaved, timed video stream

Raw HEVC carries no packet timestamps. Piping it straight into the final mux
means ffmpeg cannot interleave it with the audio, so it writes the whole video
track first and the audio track afterwards. A desktop player can seek around
that, but LG webOS stalls: by the end of a two-hour 4K episode the audio sits
several gigabytes away from the video it belongs to, and the set never gets
past the first frame.

The muxing step therefore gives the video packets real timestamps before they
reach the final mux:

- `setts` stamps every frame at the constant frame rate (the source is CFR),
- the stamped stream is wrapped in a timed NUT pipe,
- the final mux then sees ordinary DTS/PTS and interleaves video and audio in
  short chunks.

Packet payloads are copied unchanged, so the video and audio data are identical
to the source after HDR10+ removal.

### Dolby Vision metadata at shot cuts

`--dv-at-cuts` (available in both scripts) addresses a different problem: a
release whose Dolby Vision metadata refreshes every couple of seconds, even
while the picture stays on the same shot. The RPU itself is valid, but some
TVs — the LG C9 among them — treat every refresh as a brightness step. On a
long, bright, uniform take (sky, snow, a lit room) that reads as visible
pumping, while the same file is fine on players that ignore mid-shot changes.

The fix keeps the release's own grade but stops it changing mid-shot:

1. The video is decoded once with ffmpeg's `scdet` filter and every frame's
   scene-change score is recorded. Scores of 9 or more are real cuts; camera
   pans and motion stay below 1.
2. The Dolby Vision RPU is exported with `dovi_tool` and its per-frame Level 1
   (brightness) and Level 2 (trim) values are averaged over each shot.
3. `dovi_tool generate` writes a CM v2.9 RPU with one block per shot, flagged
   as a scene refresh only at the cuts, and the result is interleaved back into
   the video while it streams through the pipe.

No intermediate video file is written. The cost is one extra decode pass for
cut detection (roughly real-time on a 4K HEVC source), which is why the option
is opt-in. Frame count, video payloads, audio and Dolby Vision configuration
are unchanged; only the RPU differs.

```bash
./mp4ify.py -b /path/to/library --dv-at-cuts -i Show.S01E01.mkv
./remove-hdr10plus.py --dv-at-cuts -k input.mp4
```

Because the video arrives as a pipe, ffmpeg also cannot know the original
B-frame presentation order. The script copies the source packet timestamps into
fresh `stts`/`ctts` tables after muxing and re-inserts the Dolby Vision
configuration record, without touching the media data.

As a final compatibility step the index is rewritten into the layout ffmpeg
emits for a normally timed input:

- one sample per chunk (a single `stsc` entry, one chunk offset per sample),
- ffmpeg child order (`stsd`, `stts`, `stss`, `ctts`, `stsc`, `stsz`, `co64`),
- `tkhd`, `elst` and `mvhd` durations consistent with `mdhd`.

The normaliser changes only index bytes; no temporary file is written. The
`moov` is then shifted to the front in place (`ftyp / moov / free / mdat`) so
playback starts without seeking to the end of the file. Interleaving was the
decisive fix for webOS; the index rewrite and faststart keep the file in the
same shape as ffmpeg's own output.

### Subtitle track count

Releases from the streaming services often ship a subtitle track per language
— 48 tracks (four English variants plus French, German, Spanish, Japanese,
Korean, Portuguese, Chinese and Hindi) is typical. That is fine in an MKV, but
an MP4 with 50 tracks (video, audio, 48 subtitles) confuses the LG webOS
player: it may report an unknown duration (`--:--`) and refuses to resume after
a seek, even though the index itself is valid and ffmpeg seeks through it
without complaint.

`mp4ify.py` therefore keeps the track count down. A release with more than
eight text subtitle tracks keeps only the tracks matching the audio language by
default; `--subs-langs` chooses languages explicitly and `--all-subs` keeps
everything. Bitmap subtitles (PGS/VobSub) are still skipped, since MP4 cannot
carry them.

### Audio over ARC

Positive audio start offsets make ffmpeg insert an empty edit, which some LG
sets refuse to play (silent output, no Dolby Digital lock over ARC). The tools
clamp those offsets so the audio track starts at zero. Atmos is carried as
E-AC-3, which older receivers accept over plain ARC.

## Safety notes

- Input files are never deleted unless you pass `--delete-source` (for
  `mp4ify.py`) or omit `-k` (for `remove-hdr10plus.py`).
- `mp4ify.py` refuses to run when the output path would overwrite the input.
- Temporary files are created inside the destination directory and removed
  automatically.
- Always keep a backup of irreplaceable media. These scripts remux rather than
  re-encode, but container-level surgery is still surgery.

## License

No license file is included yet. Add one before redistributing.
