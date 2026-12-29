#!/usr/bin/env python3
import argparse
import glob
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from tqdm import tqdm


HDR10PLUS_SCRIPT = Path(__file__).with_name("remove-hdr10plus.py")
CHAPTERS_SCRIPT = Path(__file__).with_name("chapters.py")
_CHAPTERS_MODULE = None


TEXT_SUBTITLE_CODECS = {
    "subrip",
    "srt",
    "ass",
    "ssa",
    "mov_text",
    "webvtt",
    "text",
    "ttml",
    "microdvd",
    "jacosub",
    "sami",
    "stl",
    "subviewer",
    "subviewer1",
    "vplayer",
    "mpl2",
    "pjs",
    "realtext",
}

BITMAP_SUBTITLE_CODECS = {
    "hdmv_pgs_subtitle",
    "dvd_subtitle",
    "dvb_subtitle",
    "dvdsub",
    "pgssub",
    "xsub",
    "dvb_teletext",
    "eia_608",
}

# webOS (and several other TV players) become unreliable - wrong duration,
# seeks that never resume - when an MP4 carries dozens of subtitle tracks.
# Keep the count small by default on releases that ship a track per language.
SUBTITLE_TRACK_LIMIT = 8

# Track titles that mean "only the non-dialogue / foreign-language bits".
# These tracks legitimately end early, so they must never be dropped by the
# truncation check, and they should carry the forced disposition so Jellyfin
# selects them automatically.
FORCED_SUBTITLE_TITLE_HINTS = (
    "forced",
    "foreign parts",
    "foreign only",
    "foreign dialogue",
    "foreign language",
    "signs & songs",
    "signs and songs",
    "signs/songs",
    "signs & song",
    "songs & signs",
    "songs and signs",
)


def subtitle_title_is_forced(title):
    """Return True when a subtitle track title describes a forced-only track."""
    lowered = (title or "").lower()
    return any(hint in lowered for hint in FORCED_SUBTITLE_TITLE_HINTS)


def forced_subtitle_output_indices(active_text_subs, sub_info):
    """Return output subtitle indices that should be flagged forced."""
    forced = []
    for out_idx, s_idx in enumerate(active_text_subs):
        info = sub_info.get(s_idx, {})
        if info.get("forced") or subtitle_title_is_forced(info.get("title")):
            forced.append(out_idx)
    return forced

LANGUAGE_ALIASES = {
    "en": "eng", "fr": "fre", "de": "ger", "es": "spa", "it": "ita",
    "ja": "jpn", "ko": "kor", "pt": "por", "zh": "chi", "hi": "hin",
    "nl": "dut", "sv": "swe", "no": "nor", "da": "dan", "fi": "fin",
    "pl": "pol", "ru": "rus", "tr": "tur", "ar": "ara", "he": "heb",
    "cs": "cze", "el": "gre", "hu": "hun", "ro": "rum", "th": "tha",
    "uk": "ukr", "vi": "vie", "id": "ind", "ms": "may", "hr": "hrv",
    "sk": "slo", "sl": "slv", "sr": "srp", "bg": "bul", "et": "est",
    "lv": "lav", "lt": "lit", "is": "ice", "fa": "per", "ca": "cat",
    "gl": "glg", "eu": "baq",
    # ISO 639-2/T variants mapped to the 639-2/B codes ffmpeg uses.
    "fra": "fre", "deu": "ger", "zho": "chi", "nld": "dut",
    "ces": "cze", "ell": "gre", "ron": "rum", "slk": "slo",
    "sqi": "alb", "hye": "arm", "eus": "baq", "kat": "geo",
    "isl": "ice", "mkd": "mac", "mri": "mao", "msa": "may",
    "mya": "bur", "fas": "per", "bod": "tib", "cym": "wel",
    "gle": "gle", "gla": "gla",
}
LANGUAGE_NAMES = {
    "english": "eng", "french": "fre", "german": "ger",
    "spanish": "spa", "italian": "ita", "japanese": "jpn",
    "korean": "kor", "portuguese": "por", "chinese": "chi",
    "hindi": "hin", "dutch": "dut", "swedish": "swe",
    "norwegian": "nor", "danish": "dan", "finnish": "fin",
    "polish": "pol", "russian": "rus", "turkish": "tur",
    "arabic": "ara", "hebrew": "heb", "czech": "cze",
    "greek": "gre", "hungarian": "hun", "romanian": "rum",
    "thai": "tha", "ukrainian": "ukr", "vietnamese": "vie",
    "indonesian": "ind", "malay": "may", "croatian": "hrv",
    "slovak": "slo", "slovenian": "slv", "serbian": "srp",
    "bulgarian": "bul", "estonian": "est", "latvian": "lav",
    "lithuanian": "lit", "icelandic": "ice", "persian": "per",
    "farsi": "per", "catalan": "cat", "galician": "glg",
    "basque": "baq", "welsh": "wel", "irish": "gle",
    "albanian": "alb", "armenian": "arm", "georgian": "geo",
    "macedonian": "mac", "maori": "mao", "burmese": "bur",
    "tibetan": "tib",
}


def parse_duration_seconds(val):
    """Parse a duration string (seconds or HH:MM:SS[.frac]) or number into seconds float."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    val_str = str(val).strip()
    if not val_str:
        return None
    try:
        return float(val_str)
    except ValueError:
        pass
    parts = val_str.split(":")
    if len(parts) == 3:
        try:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        except ValueError:
            return None
    elif len(parts) == 2:
        try:
            return int(parts[0]) * 60 + float(parts[1])
        except ValueError:
            return None
    return None


def format_seconds(seconds):
    """Format seconds into HH:MM:SS or MM:SS."""
    if seconds is None:
        return "unknown"
    s = max(0, int(seconds))
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def normalise_language_code(code):
    """Map a language name or ISO code to the 639-2 code ffmpeg uses.

    Accepts ISO 639-1 (``en``), 639-2/B (``eng``), 639-2/T (``fra``),
    region variants (``en-US``) and English names (``english``).
    """
    text = str(code or "").strip().lower().replace("_", "-")
    if not text:
        return ""
    if text in LANGUAGE_NAMES:
        return LANGUAGE_NAMES[text]
    base = text.split("-", 1)[0]
    if base in LANGUAGE_NAMES:
        return LANGUAGE_NAMES[base]
    return LANGUAGE_ALIASES.get(base, base)


def choose_subtitle_tracks(indices, languages, requested, audio_languages):
    """Pick the embedded text subtitle tracks to keep.

    ``requested`` is an explicit language list (from ``--subs-langs``) or
    ``None``.  Without one, a release with more tracks than a TV can
    comfortably parse keeps only the tracks matching the audio language, so
    the output stays seekable.  Returns ``(kept, reason)``.
    """
    if requested:
        wanted = {normalise_language_code(code) for code in requested}
        kept = [
            idx for idx in indices
            if languages.get(idx, "und") in wanted
        ]
        return kept, "language filter"

    if len(indices) > SUBTITLE_TRACK_LIMIT and audio_languages:
        wanted = {
            normalise_language_code(code)
            for code in audio_languages
            if code
        }
        kept = [
            idx for idx in indices
            if languages.get(idx, "und") in wanted
        ]
        if kept:
            return kept, "audio language"

    return indices, None


def drop_truncated_subtitles(indices, sub_info, duration_secs):
    """Warn about and drop embedded subtitle tracks that end early.

    A track that stops more than 20% (and at least two minutes) before the
    video is usually truncated.  webOS can freeze or lose seeking when it
    reaches the end of such a track, so warn and leave it out of the output.
    """
    kept = []
    dropped = 0
    for s_idx in indices:
        info = sub_info.get(s_idx, {})
        sub_dur = info.get("duration")
        is_forced = info.get("forced", False) or subtitle_title_is_forced(
            info.get("title")
        )
        if (
            duration_secs
            and duration_secs > 60
            and sub_dur is not None
            and not is_forced
            and sub_dur < duration_secs * 0.80
            and (duration_secs - sub_dur) > 120
        ):
            lang = info.get("language") or "und"
            title = info.get("title")
            title_str = f', "{title}"' if title else ""
            print(
                f"  Warning: Subtitle track #{s_idx} ({lang}{title_str}) ends at "
                f"{format_seconds(sub_dur)} (video duration: "
                f"{format_seconds(duration_secs)}); track appears truncated and "
                "may freeze playback on some TVs (LG webOS). Removing it from "
                "the output."
            )
            dropped += 1
            continue
        kept.append(s_idx)
    if dropped:
        print(
            f"  Subtitles: removed {dropped} truncated track(s)."
        )
    return kept


def load_hdr10plus_module():
    """Load the sibling remove-hdr10plus.py script as a module."""
    if not HDR10PLUS_SCRIPT.is_file():
        raise FileNotFoundError(
            f"HDR10+ removal helper not found: {HDR10PLUS_SCRIPT}"
        )
    spec = importlib.util.spec_from_file_location(
        "remove_hdr10plus", HDR10PLUS_SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_chapters_module():
    """Load the sibling chapters.py helper once per process (shares its cache)."""
    global _CHAPTERS_MODULE
    if _CHAPTERS_MODULE is not None:
        return _CHAPTERS_MODULE
    if not CHAPTERS_SCRIPT.is_file():
        raise FileNotFoundError(f"Chapter helper not found: {CHAPTERS_SCRIPT}")
    spec = importlib.util.spec_from_file_location("chapters", CHAPTERS_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _CHAPTERS_MODULE = module
    return module


def ensure_hevc_config(path, module=None):
    """Rebuild an empty HEVC hvcC box written by a broken muxer.

    Returns True when the output is usable (including files that were already
    fine or carry no HEVC track).
    """
    try:
        if module is None:
            module = load_hdr10plus_module()
        ok, message = module.repair_hvcc(str(path))
    except (FileNotFoundError, OSError) as exc:
        print(f"  Warning: could not inspect the HEVC configuration record: {exc}")
        return True

    if message:
        print(f"  {message}")
    return ok


def infer_missing_dovi_config(path, module=None):
    """Infer DOVI box fields from frame RPU data when stream metadata is absent."""
    try:
        if module is None:
            module = load_hdr10plus_module()
        return module.infer_dovi_from_frame(str(path))
    except (FileNotFoundError, OSError):
        return None


def ensure_dovi_config(path, dovi_config, module=None):
    """Inject a missing dvcC/dvvC box into an MP4 when RPU data is present."""
    if not dovi_config:
        return True
    try:
        if module is None:
            module = load_hdr10plus_module()
        ok, message = module.repair_dovi_box(str(path), dovi_config)
    except (FileNotFoundError, OSError) as exc:
        print(f"  Warning: could not inject Dolby Vision configuration box: {exc}")
        return False

    if message:
        print(f"  {message}")
    return ok


def read_text_file(path):
    """Return a log file's contents, or an empty string if it is unreadable."""
    try:
        with open(path, "r", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def run_with_progress(proc, total_us):
    """Show a tqdm bar while a muxer writes -progress output to stdout."""

    def _format_time(us):
        secs = us / 1_000_000
        m, s = divmod(int(secs), 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

    if total_us:
        bar = tqdm(
            total=total_us,
            unit="us",
            bar_format="  {l_bar}{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}, {rate_fmt}]",
            leave=True,
            file=sys.stderr,
        )
        bar.unit = ""
        bar.bar_format = "  {l_bar}{bar}| {desc} [{elapsed}<{remaining}]"
        bar.set_description(f"0:00 / {_format_time(total_us)}")
    else:
        bar = tqdm(
            unit=" chunks",
            bar_format="  Remuxing... {n_fmt} chunks [{elapsed}]",
            leave=True,
            file=sys.stderr,
        )

    last_update = 0.0
    for line in proc.stdout:
        line = line.strip()
        if line.startswith("out_time_us="):
            try:
                current_us = int(line.split("=", 1)[1])
            except (ValueError, IndexError):
                continue
            now = time.monotonic()
            if now - last_update < 0.1:
                continue
            last_update = now
            if total_us:
                increment = current_us - bar.n
                if increment > 0:
                    bar.update(increment)
                bar.set_description(
                    f"{_format_time(current_us)} / {_format_time(total_us)}"
                )
            else:
                bar.update(1)
        elif line == "progress=end":
            if total_us and bar.n < total_us:
                bar.update(total_us - bar.n)
                bar.set_description(
                    f"{_format_time(total_us)} / {_format_time(total_us)}"
                )

    bar.close()


def make_analysis_progress(label):
    """Return (callback, close) for a tqdm bar driven by packet scanning.

    The total frame count is not known until the scanner reports it, so the
    bar is created with an unknown total and upgraded on the first update.
    """
    state = {"bar": None}

    def callback(count, total=0, done=False):
        bar = state["bar"]
        if bar is None:
            bar = tqdm(
                total=total or None,
                unit=" frames",
                bar_format=(
                    f"  {label}: {{l_bar}}{{bar}}| "
                    "{n_fmt}/{total_fmt} [{elapsed}<{remaining}]"
                ),
                leave=True,
                file=sys.stderr,
            )
            state["bar"] = bar
        elif total and bar.total != total:
            bar.total = total
            bar.refresh()
        if count > bar.n:
            bar.update(count - bar.n)
        elif done:
            bar.refresh()
        if done:
            bar.close()
            state["bar"] = None

    def close():
        bar = state["bar"]
        if bar is not None:
            bar.close()
            state["bar"] = None

    return callback, close


def probe_media_file(file_path):
    """
    Probe format tags and stream information using ffprobe.
    Returns:
        (metadata_tuple_or_None, text_sub_indices, skipped_bitmap_count, duration_secs_or_None, probe_succeeded, tags_lower, is_hevc, has_dovi, audio_streams, primary_video_idx, text_sub_langs, text_sub_info)
    """
    try:
        cmd = [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(file_path),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
    except (
        subprocess.SubprocessError,
        FileNotFoundError,
        ValueError,
        json.JSONDecodeError,
    ):
        return None, [], 0, None, False, {}, False, False, [], 0, {}, {}

    metadata = None
    fmt = data.get("format", {})
    tags = fmt.get("tags", {})
    tags_lower = {k.lower(): v for k, v in tags.items()}

    # Duration in seconds (float)
    duration = None
    try:
        duration = float(fmt.get("duration", 0)) or None
    except (TypeError, ValueError):
        pass

    show = tags_lower.get("show") or tags_lower.get("tvshow")
    season = tags_lower.get("season_number") or tags_lower.get("season")
    episode = tags_lower.get("episode_sort") or tags_lower.get("episode_number")

    if show and season and episode:
        try:
            metadata = (
                show.strip(),
                int(season),
                int(episode),
                tags_lower.get("title"),
            )
        except ValueError:
            pass

    streams = data.get("streams", [])
    text_sub_indices = []
    text_sub_langs = {}
    text_sub_info = {}
    skipped_bitmap_count = 0
    is_hevc = False
    has_dovi = False
    audio_streams = []
    all_video_streams = []

    for s in streams:
        codec_type = s.get("codec_type")
        codec_name = s.get("codec_name", "").lower()
        if codec_type == "video":
            all_video_streams.append(s)
        elif codec_type == "subtitle":
            idx = s.get("index")
            if codec_name in BITMAP_SUBTITLE_CODECS:
                skipped_bitmap_count += 1
            else:
                text_sub_indices.append(idx)
                stags = s.get("tags", {})
                lang = stags.get("language") or stags.get("LANGUAGE") or "und"
                lang_str = str(lang).lower()
                text_sub_langs[idx] = lang_str
                disp = s.get("disposition", {})
                title = stags.get("title") or stags.get("TITLE") or ""
                dur_str = stags.get("DURATION") or stags.get("duration")
                sub_dur = parse_duration_seconds(dur_str)
                if sub_dur is None:
                    sub_dur = parse_duration_seconds(s.get("duration"))
                is_forced = bool(disp.get("forced", 0)) or subtitle_title_is_forced(title)
                text_sub_info[idx] = {
                    "index": idx,
                    "codec": codec_name,
                    "language": lang_str,
                    "title": title,
                    "duration": sub_dur,
                    "forced": is_forced,
                    "hearing_impaired": bool(disp.get("hearing_impaired", 0)),
                }
        elif codec_type == "audio":
            s_idx = s.get("index")
            profile = s.get("profile") or ""
            channels = s.get("channels")
            ch_layout = s.get("channel_layout") or (f"{channels}ch" if channels else "")
            bit_rate = s.get("bit_rate")
            br_str = f"{int(bit_rate)//1000} kb/s" if bit_rate and str(bit_rate).isdigit() else ""
            stags = s.get("tags", {})
            lang = stags.get("language") or stags.get("LANGUAGE") or "und"
            title = stags.get("title") or stags.get("TITLE") or ""
            disp = s.get("disposition", {})
            audio_streams.append({
                "stream_index": s_idx,
                "audio_index": len(audio_streams),
                "codec": codec_name,
                "profile": profile,
                "channels": channels,
                "channel_layout": ch_layout,
                "bit_rate_str": br_str,
                "language": lang,
                "title": title,
                "default": bool(disp.get("default", 0)),
                "comment": bool(disp.get("comment", 0)),
                "forced": bool(disp.get("forced", 0)),
                "hearing_impaired": bool(disp.get("hearing_impaired", 0)),
                "disposition": dict(disp),
            })

    # Identify primary video stream: skip attached pictures and cover art (mjpeg/png with 1 frame or duration 0)
    primary_video_idx = None
    for v in all_video_streams:
        if any(
            "DOVI" in (sd.get("side_data_type") or "").upper()
            for sd in v.get("side_data_list", [])
        ):
            has_dovi = True
        disp = v.get("disposition", {})
        is_attached = bool(disp.get("attached_pic", 0))
        c_name = v.get("codec_name", "").lower()
        # If there are multiple video streams, skip image tracks/cover art
        if len(all_video_streams) > 1 and (is_attached or c_name in {"mjpeg", "png", "bmp", "tiff"}):
            continue
        primary_video_idx = v.get("index")
        if c_name in {"hevc", "h265"}:
            is_hevc = True
        break

    # Fallback to the first video stream if none matched
    if primary_video_idx is None and all_video_streams:
        primary_video_idx = all_video_streams[0].get("index", 0)
        if all_video_streams[0].get("codec_name", "").lower() in {"hevc", "h265"}:
            is_hevc = True

    if duration is None and all_video_streams:
        v_dur = parse_duration_seconds(all_video_streams[0].get("duration"))
        if v_dur is None:
            v_dur = parse_duration_seconds(all_video_streams[0].get("tags", {}).get("DURATION"))
        if v_dur:
            duration = v_dur

    return metadata, text_sub_indices, skipped_bitmap_count, duration, True, tags_lower, is_hevc, has_dovi, audio_streams, primary_video_idx, text_sub_langs, text_sub_info


def probe_chapters(file_path):
    """Return the source file's chapters as (start, end, title) tuples."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_chapters",
                str(file_path),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(result.stdout or "{}")
    except (
        subprocess.SubprocessError,
        FileNotFoundError,
        ValueError,
        json.JSONDecodeError,
    ):
        return []

    chapters = []
    for chapter in data.get("chapters", []):
        try:
            start = float(chapter["start_time"])
            end = float(chapter["end_time"])
        except (KeyError, TypeError, ValueError):
            continue
        title = (chapter.get("tags") or {}).get("title", "")
        chapters.append((start, end, title))
    return chapters


def plan_chapter_mode(source_chapters, keep_chapters, replace_chapters, interactive):
    """Decide what to do with chapters already present in the source.

    Returns one of:
        ``detect``  - no source chapters, run detection and write them
        ``keep``    - keep the source chapters, skip detection
        ``replace`` - run detection and replace the source chapters
        ``ask``     - ask the user (pass ``keep``/``replace`` back in)
    """
    if not source_chapters:
        return "detect"
    if keep_chapters:
        return "keep"
    if replace_chapters:
        return "replace"
    return "ask" if interactive else "keep"



def is_atmos_track(audio):
    """Return True when ffprobe or the track title identifies Dolby Atmos."""
    profile = (audio.get("profile") or "").lower()
    title = (audio.get("title") or "").lower()
    return "atmos" in profile or "atmos" in title


def format_audio_desc(a):
    """Return a human-readable description of an audio track dictionary."""
    lang = a.get("language") or "und"
    codec = (a.get("codec") or "unknown").upper()
    layout = a.get("channel_layout") or ""
    bitrate = a.get("bit_rate_str") or ""
    title = a.get("title") or ""

    desc = f"Stream #{a['stream_index']} ({lang}): {codec}"
    if layout:
        desc += f" {layout}"
    if bitrate:
        desc += f" @ {bitrate}"
    if title:
        desc += f' - "{title}"'

    flags = []
    if is_atmos_track(a):
        flags.append("Atmos")
    if a.get("default"):
        flags.append("default")
    if a.get("comment"):
        flags.append("commentary")
    if a.get("hearing_impaired"):
        flags.append("SDH")
    if flags:
        desc += f" [{', '.join(flags)}]"

    return desc


AUDIO_DISPOSITION_FLAGS = (
    "default", "dub", "original", "comment", "lyrics", "karaoke",
    "forced", "hearing_impaired", "visual_impaired", "clean_effects",
    "attached_pic", "captions", "descriptions", "metadata", "dependent",
    "still_image",
)


def parse_audio_track_spec(value):
    """Return ('index', int) or ('language', str) for --audio-track."""
    if isinstance(value, int):
        return ("index", value)
    text = str(value).strip()
    if re.fullmatch(r"\d+", text):
        return ("index", int(text))
    return ("language", text)


def language_match_tokens(language):
    """Return spellings of a language that may appear in a track title."""
    raw = str(language or "").strip().lower()
    canonical = normalise_language_code(raw)
    tokens = {canonical}
    if len(raw) >= 3:
        tokens.add(raw)
    if canonical:
        for name, code in LANGUAGE_NAMES.items():
            if code == canonical:
                tokens.add(name)
    return {token for token in tokens if token}


def is_english_audio(audio):
    return normalise_language_code(audio.get("language")) == "eng"


def audio_language_matches(audio, language):
    wanted = normalise_language_code(language)
    if not wanted:
        return False
    track_language = normalise_language_code(audio.get("language"))
    if track_language == wanted:
        return True
    if track_language in {"", "und", "unknown"}:
        title = str(audio.get("title") or "").lower()
        if not title:
            return False
        for token in language_match_tokens(language):
            if re.search(
                rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", title
            ):
                return True
    return False


def audio_tracks_for_language(audio_streams, language):
    if not normalise_language_code(language):
        return []
    return [
        audio for audio in audio_streams
        if audio_language_matches(audio, language)
    ]


def primary_english_track(english_tracks):
    return min(
        english_tracks,
        key=lambda audio: (
            1 if audio.get("comment") else 0,
            0 if audio.get("default") else 1,
            int(audio.get("audio_index") or 0),
        ),
    )


def order_audio_tracks(audio_streams):
    """Return audio tracks with English first, preserving relative order."""
    tracks = list(audio_streams)
    english = [audio for audio in tracks if is_english_audio(audio)]
    if not english:
        return tracks
    primary = primary_english_track(english)
    ordered = [primary]
    ordered.extend(
        audio for audio in tracks
        if audio is not primary and is_english_audio(audio)
    )
    ordered.extend(audio for audio in tracks if not is_english_audio(audio))
    return ordered


def english_audio_tracks(audio_streams):
    return order_audio_tracks(
        [audio for audio in audio_streams if is_english_audio(audio)]
    )


def format_audio_disposition(audio, make_default=False, clear_default=False):
    """Return an ffmpeg disposition string for one audio track."""
    raw = audio.get("disposition")
    if isinstance(raw, dict):
        flags = [name for name in AUDIO_DISPOSITION_FLAGS if raw.get(name)]
    else:
        flags = [
            name for name in ("comment", "forced", "hearing_impaired")
            if audio.get(name)
        ]
        if audio.get("default"):
            flags.append("default")
    if clear_default:
        flags = [name for name in flags if name != "default"]
    if make_default and "default" not in flags:
        flags.append("default")
    return "+".join(flags) if flags else "0"


def audio_map_args(audio_tracks, input_prefix="0"):
    """Return -map arguments for audio tracks in output order."""
    if audio_tracks:
        args = []
        for track in audio_tracks:
            args.extend(["-map", f"{input_prefix}:{track['stream_index']}"])
        return args
    return ["-map", f"{input_prefix}:a?"]


def audio_disposition_args(
    audio_tracks, selected_audio=None, force_default_first=False
):
    """Return output disposition args that make the right audio default."""
    if selected_audio is not None and selected_audio != "all":
        return ["-disposition:a:0", "default"]
    if not audio_tracks or not force_default_first:
        return []
    args = []
    for index, track in enumerate(audio_tracks):
        value = format_audio_disposition(
            track,
            make_default=(index == 0),
            clear_default=(index > 0),
        )
        args.extend([f"-disposition:a:{index}", value])
    return args


def select_audio_by_language(
    audio_streams, language, filename, dry_run=False, interactive=None
):
    """Pick an audio track matching a language.

    With several matches the user is prompted to choose.  In dry runs or
    when there is no terminal, the default/first matching track is used.
    """
    matches = audio_tracks_for_language(audio_streams, language)
    if not matches:
        return None
    if len(matches) == 1:
        chosen = matches[0]
        print(
            f"  Specified audio language '{language}': "
            f"{format_audio_desc(chosen)}"
        )
        return chosen

    default_track = next(
        (audio for audio in matches if audio.get("default")), matches[0]
    )
    if dry_run:
        print(
            f"  [DRY RUN] {len(matches)} audio tracks match language "
            f"'{language}':"
        )
        for audio in matches:
            print(
                f"    [{audio['audio_index']}] "
                f"{format_audio_desc(audio)}"
            )
        print(
            "  [DRY RUN] Would prompt to select one; defaulting to "
            f"[{default_track['audio_index']}]: "
            f"{format_audio_desc(default_track)}"
        )
        return default_track

    if interactive is None:
        interactive = sys.stdin.isatty()
    if not interactive:
        print(
            f"  Multiple audio tracks match language '{language}'; no terminal "
            f"to choose. Using [{default_track['audio_index']}]: "
            f"{format_audio_desc(default_track)}"
        )
        return default_track

    chosen = prompt_user_select_audio(
        matches,
        filename,
        allow_all=False,
        heading=(
            f"Found {len(matches)} audio tracks matching language "
            f"'{language}' in '{filename}':"
        ),
    )
    if chosen == "all":
        return default_track
    return chosen


def prompt_user_select_audio(
    audio_streams, filename, allow_all=True, heading=None
):
    """
    Interactively lists audio tracks and prompts the user to select one.
    Returns:
        dict of selected audio track, "all" to keep all tracks, or None.
    """
    if not audio_streams:
        print("  Notice: No audio tracks found to select from.")
        return None

    if len(audio_streams) == 1:
        print(f"  Only 1 audio track found: [{audio_streams[0]['audio_index']}] {format_audio_desc(audio_streams[0])} (auto-selected)")
        return audio_streams[0]

    # Find default track index
    default_idx = 0
    for i, a in enumerate(audio_streams):
        if a.get("default"):
            default_idx = i
            break

    if heading:
        print(f"\n  {heading}")
    else:
        print(f"\n  Found {len(audio_streams)} audio tracks in '{filename}':")
    for i, a in enumerate(audio_streams):
        marker = " *" if i == default_idx else "  "
        print(f"   {marker}[{i}] {format_audio_desc(a)}")

    all_text = ", 'a' for all" if allow_all else ""
    while True:
        try:
            prompt = f"  Select audio track to keep [0-{len(audio_streams)-1}]{all_text} [default: {default_idx}]: "
            user_input = input(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print(f"\n  Selection cancelled or EOF. Using default track [{default_idx}].")
            return audio_streams[default_idx]

        if not user_input:
            print(f"  Using default track [{default_idx}].")
            return audio_streams[default_idx]

        if allow_all and user_input in ("a", "all"):
            print("  Keeping all audio tracks.")
            return "all"

        try:
            choice = int(user_input)
            if 0 <= choice < len(audio_streams):
                print(f"  Selected track [{choice}]: {format_audio_desc(audio_streams[choice])}")
                return audio_streams[choice]
            else:
                if allow_all:
                    print(f"  Please enter a number between 0 and {len(audio_streams)-1}, or 'a'.")
                else:
                    print(f"  Please enter a number between 0 and {len(audio_streams)-1}.")
        except ValueError:
            if allow_all:
                print(f"  Invalid choice '{user_input}'. Please enter a track number or 'a'.")
            else:
                print(f"  Invalid choice '{user_input}'. Please enter a track number.")


def format_timestamp(seconds):
    """Format seconds as m:ss or h:mm:ss."""
    total = max(0, int(round(float(seconds))))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def prompt_user_chapter_action(chapters, filename):
    """Ask whether to keep the source chapters or replace them.

    Keeping is the default so a file is never stripped just to have a
    slightly different set of markers added back.  The existing chapters are
    listed so it is obvious whether they describe titles/credits or are just
    arbitrary length splits.
    """
    count = len(chapters)
    print(f"  '{filename}' already has {count} chapter marker(s):")
    for index, (start, end, title) in enumerate(chapters, 1):
        label = (title or "").strip() or "(untitled)"
        print(
            f"    {index:2d}. {format_timestamp(start)}"
            f" - {format_timestamp(end)}  {label}"
        )
    print("    [k] Keep the existing chapters (default)")
    print("    [r] Replace them with newly detected chapters")
    while True:
        try:
            answer = input("  Keep or replace chapters? [K/r]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n  Keeping existing chapters.")
            return "keep"
        if answer in ("", "k", "keep"):
            print("  Keeping existing chapters.")
            return "keep"
        if answer in ("r", "replace"):
            print("  Replacing existing chapters with detected ones.")
            return "replace"
        print("  Please answer 'k' to keep or 'r' to replace.")



def get_metadata_via_ffprobe(file_path):
    """Attempt to extract embedded show name, season, and episode using ffprobe."""
    res = probe_media_file(file_path)
    return res[0]


def find_external_subtitles(video_path):
    """Find sidecar subtitle files matching the video file stem."""
    sub_exts = {".srt", ".vtt", ".ass", ".ssa"}
    parent = video_path.parent
    stem = video_path.stem
    subs = []
    if not parent.exists():
        return subs
    for p in sorted(parent.iterdir()):
        if p.is_file() and p.suffix.lower() in sub_exts:
            if p.name.startswith(stem):
                suffix_part = p.name[len(stem) : -len(p.suffix)].strip("._-")
                lang = suffix_part if suffix_part else None
                subs.append((p, lang))
    return subs


ROMAN_NUMERALS = {"i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x", "xi", "xii"}


def format_title_dotted(name_raw):
    """Format string into Title.Case.With.Dots, preserving Roman numerals."""
    words = []
    for w in name_raw.split():
        if w.lower() in ROMAN_NUMERALS:
            words.append(w.upper())
        else:
            words.append(w.capitalize())
    return ".".join(words)


def parse_tv_filename(file_path):
    """Fallback parser using standard regex patterns for TV filenames."""
    filename = Path(file_path).stem

    # Pattern 1: Show.Name.S01E05.Optional.Title or Show Name - S01E05
    match = re.search(
        r"^(.*?)[. _-]+[Ss](\d{1,2})[Ee](\d{1,2})(?:[. _-]+(.*))?$", filename
    )
    if match:
        show = match.group(1).replace(".", " ").replace("_", " ").strip()
        season = int(match.group(2))
        episode = int(match.group(3))
        ep_title = (
            match.group(4).replace(".", " ").replace("_", " ").strip()
            if match.group(4)
            else None
        )
        return show, season, episode, ep_title

    # Pattern 2: Show.Name.1x05
    match = re.search(
        r"^(.*?)[. _-]+(\d{1,2})x(\d{1,2})(?:[. _-]+(.*))?$", filename
    )
    if match:
        show = match.group(1).replace(".", " ").replace("_", " ").strip()
        season = int(match.group(2))
        episode = int(match.group(3))
        ep_title = (
            match.group(4).replace(".", " ").replace("_", " ").strip()
            if match.group(4)
            else None
        )
        return show, season, episode, ep_title

    return None


parse_filename = parse_tv_filename


def parse_film_filename(file_path):
    """
    Parser for film/movie filenames.
    Extracts film title and optional release year.
    Returns:
        (film_title, year_or_None) or None
    """
    path = Path(file_path)
    stem = path.stem

    # If the file stem is generic, fallback to parent directory name
    generic_stems = {"movie", "feature", "video", "main", "film", "cd1", "cd2"}
    if stem.lower() in generic_stems and path.parent.name:
        stem = path.parent.name

    # Strip release group brackets like [IPT], [rarbg], etc.
    clean = re.sub(r"\[[^\]]*\]", "", stem).strip()

    # Pattern 1: Title (Year) or Title [Year]
    m = re.search(r"^(.*?)[. _-]+[\(\[]((?:18|19|20)\d{2})[\)\]]", clean)
    if m and m.group(1).strip(" ._-"):
        title = m.group(1).replace(".", " ").replace("_", " ").strip()
        year = int(m.group(2))
        return title, year

    # Pattern 2: 4-digit year bounded by word boundaries
    matches = list(re.finditer(r"\b((?:18|19|20)\d{2})\b", clean))
    if matches:
        last = matches[-1]
        if last.start() == 0:
            # Starts with 4 digits and has no subsequent year (e.g. 2012.1080p)
            tag_pattern = r"[. _-]+(?:2160p|1080p|1080i|720p|576p|480p|4k|uhd|bluray|blu-ray|web-dl|webdl|webrip|web-rip|web|hdtv|pdtv|dvdrip|dvd|remux|x264|x265|hevc|h264|h265|avc|av1|10bit|dovi|dv|hdr|hdr10).*$"
            rem = re.sub(tag_pattern, "", clean, flags=re.IGNORECASE)
            title = rem.replace(".", " ").replace("_", " ").strip()
            return title or clean, None
        else:
            title_part = clean[:last.start()].strip(" ._-")
            tag_pattern = r"[. _-]+(?:2160p|1080p|1080i|720p|576p|480p|4k|uhd|bluray|blu-ray|web-dl|webdl|webrip|web-rip|web|hdtv|pdtv|dvdrip|dvd|remux|x264|x265|hevc|h264|h265|avc|av1|10bit|dovi|dv|hdr|hdr10).*$"
            cleaned_title = re.sub(tag_pattern, "", title_part, flags=re.IGNORECASE)
            title = cleaned_title.replace(".", " ").replace("_", " ").strip()
            year = int(last.group(1))
            return title or title_part.replace(".", " ").replace("_", " ").strip(), year

    # Pattern 3: No year found - strip standard release tokens from the end
    tag_pattern = r"[. _-]+(?:2160p|1080p|1080i|720p|576p|480p|4k|uhd|bluray|blu-ray|web-dl|webdl|webrip|web-rip|web|hdtv|pdtv|dvdrip|dvd|remux|x264|x265|hevc|h264|h265|avc|av1|10bit|dovi|dv|hdr|hdr10).*$"
    cleaned = re.sub(tag_pattern, "", clean, flags=re.IGNORECASE)
    title = cleaned.replace(".", " ").replace("_", " ").strip()
    return title or clean, None


def identify_media(file_path, probe_meta=None, tags_lower=None):
    """
    Determine if file is a TV Episode or Film, and extract metadata.
    Returns:
        dict with metadata or None
    """
    tags_lower = tags_lower or {}

    # 1. Embedded TV tags
    if probe_meta:
        show, season, ep, title = probe_meta
        return {
            "type": "episode",
            "show": show,
            "season": season,
            "episode": ep,
            "title": title,
        }

    # 2. TV filename patterns (S01E05, 1x05)
    tv_match = parse_tv_filename(file_path)
    if tv_match:
        show, season, ep, title = tv_match
        return {
            "type": "episode",
            "show": show,
            "season": season,
            "episode": ep,
            "title": title,
        }

    # 3. Film filename patterns
    film_match = parse_film_filename(file_path)
    if film_match:
        film_title, year = film_match
        if not year:
            date_val = tags_lower.get("date") or tags_lower.get("year") or tags_lower.get("creation_time")
            if date_val:
                m_yr = re.search(r"\b((?:18|19|20)\d{2})\b", str(date_val))
                if m_yr:
                    year = int(m_yr.group(1))
        return {
            "type": "film",
            "title": film_title,
            "year": year,
        }

    return None


def find_or_create_show_dir(base_path, show_name_raw):
    """
    Checks base_path for an existing folder matching the show name.
    Matches case-insensitively and standardizes spaces/dots for comparison.
    If found, returns existing folder path. Otherwise returns base_path / Formatted.Show.Name
    """
    target_clean = re.sub(r"[._\s]+", "", show_name_raw).lower()

    if base_path.exists():
        for item in base_path.iterdir():
            if item.is_dir():
                existing_clean = re.sub(r"[._\s]+", "", item.name).lower()
                if existing_clean == target_clean:
                    return item

    # Fallback to Title.Case.With.Dots if no matching folder exists
    formatted_dotted = format_title_dotted(show_name_raw)
    return base_path / formatted_dotted


def find_or_create_film_dir(base_path, film_title_raw, year=None):
    """
    Checks base_path for an existing folder matching the film name and year.
    Matches case-insensitively and standardizes spaces/dots for comparison.
    If found, returns existing folder path. Otherwise returns base_path / Formatted.Film.Name[.Year]
    """
    film_clean = re.sub(r"[._\s]+", "", film_title_raw).lower()
    film_year_clean = f"{film_clean}{year}" if year else film_clean

    if base_path.exists():
        # Check if base_path itself is the film directory
        base_clean = re.sub(r"[._\s]+", "", base_path.name).lower()
        if base_clean in (film_clean, film_year_clean):
            return base_path

        # 1. Exact match with year (e.g. "Scream.1996" or "Scream (1996)")
        if year:
            for item in base_path.iterdir():
                if item.is_dir():
                    existing_clean = re.sub(r"[._\s]+", "", item.name).lower()
                    if existing_clean == film_year_clean:
                        return item

        # 2. Match without year
        for item in base_path.iterdir():
            if item.is_dir():
                existing_clean = re.sub(r"[._\s]+", "", item.name).lower()
                if existing_clean == film_clean:
                    return item

    # Fallback: create Formatted.Film.Title[.Year]
    formatted_dotted = format_title_dotted(film_title_raw)
    if year:
        return base_path / f"{formatted_dotted}.{year}"
    return base_path / formatted_dotted


def check_disk_space(target_dir, required_bytes, buffer_ratio=1.1):
    """Check if the target directory's filesystem has enough free space."""
    check_path = target_dir
    while not check_path.exists() and check_path.parent != check_path:
        check_path = check_path.parent

    total, used, free = shutil.disk_usage(check_path)
    needed_bytes = int(required_bytes * buffer_ratio)

    if free < needed_bytes:
        free_gb = free / (1024**3)
        needed_gb = needed_bytes / (1024**3)
        return False, free_gb, needed_gb
    return True, free / (1024**3), needed_bytes / (1024**3)


SUBTITLE_EXTENSIONS = {".srt", ".vtt", ".ass", ".ssa"}


def clean_matching_episodes(target_dir, season_num, ep_num, label="same", dry_run=False, exclude_file=None):
    """Find and remove existing episode .mp4 files matching SXXEXX in the target directory."""
    if not target_dir.exists() or ep_num < 1:
        return

    pattern = re.compile(rf"[Ss]{season_num:02d}[Ee]{ep_num:02d}", re.IGNORECASE)

    for item in target_dir.iterdir():
        if item.is_file() and pattern.search(item.name):
            # Only delete MP4 files - never delete subtitles (.srt, etc.) or other file types
            if item.suffix.lower() != ".mp4":
                continue
            if exclude_file and item.resolve() == Path(exclude_file).resolve():
                continue
            if dry_run:
                print(f"  [DRY RUN] Would remove ({label} episode S{season_num:02d}E{ep_num:02d}): {item.name}")
            else:
                print(f"  Removing previous MP4 ({label} episode S{season_num:02d}E{ep_num:02d}): {item.name}")
                item.unlink()


def clean_matching_film(target_dir, film_title, year=None, dry_run=False, exclude_file=None, destination=None, is_dedicated_dir=False):
    """Find and remove existing movie .mp4 files matching the film in the target directory."""
    if not target_dir.exists():
        return

    film_clean = re.sub(r"[._\s]+", "", film_title).lower()
    film_year_clean = f"{film_clean}{year}" if year else film_clean

    for item in target_dir.iterdir():
        if not item.is_file() or item.suffix.lower() != ".mp4":
            continue
        if exclude_file and item.resolve() == Path(exclude_file).resolve():
            continue

        should_remove = False
        if destination and item.resolve() == destination.resolve():
            should_remove = True
        elif is_dedicated_dir:
            should_remove = True
        else:
            item_clean = re.sub(r"[._\s]+", "", item.stem).lower()
            if item_clean in (film_clean, film_year_clean):
                should_remove = True

        if should_remove:
            if dry_run:
                print(f"  [DRY RUN] Would remove previous movie MP4: {item.name}")
            else:
                print(f"  Removing previous movie MP4: {item.name}")
                item.unlink()


def load_file_list(list_path):
    """
    Read paths to media files from a text file (one path or wildcard pattern per line).
    Strips whitespace, surrounding quotes, and ignores blank lines and comments (#).
    Resolves wildcards and relative paths against the current working directory, or relative to the list file location.
    """
    path = Path(list_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"List file not found: {list_path}")

    files = []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            clean = line.strip()
            if not clean or clean.startswith("#"):
                continue
            # Strip surrounding quotes if present
            if (clean.startswith('"') and clean.endswith('"')) or (
                clean.startswith("'") and clean.endswith("'")
            ):
                clean = clean[1:-1].strip()

            if glob.has_magic(clean):
                expanded = os.path.expanduser(clean)
                matches = glob.glob(expanded, recursive=True)
                if not matches and not os.path.isabs(expanded):
                    candidate = str(path.parent / clean)
                    matches = glob.glob(candidate, recursive=True)
                for m in sorted(matches):
                    if os.path.isfile(m):
                        files.append(str(Path(m).resolve()))
            else:
                item_path = Path(os.path.expanduser(clean))
                # If relative, check relative to current dir first, then relative to list file dir
                if not item_path.is_absolute():
                    if not item_path.exists() and (path.parent / item_path).exists():
                        item_path = (path.parent / item_path).resolve()
                    else:
                        item_path = item_path.resolve()
                files.append(str(item_path))

    return files


def remux_hdr10plus(
    file_path,
    destination,
    info,
    dovi_box,
    selected_audio,
    include_subs,
    active_text_subs,
    forced_sub_outputs,
    probe_ok,
    external_subs,
    keep_chapters,
    duration_secs,
    dv_at_cuts=False,
    dv_crop=False,
    drop_hdr10plus=True,
    chapters_file=None,
    audio_tracks=None,
    force_audio_default=False,
):
    """Stream HEVC through dovi_tool and mux straight into the final MP4.

    No full-size intermediate video or audio file is created: ffmpeg pipes the
    primary HEVC stream through dovi_tool (optionally dropping HDR10+ and/or
    resetting Dolby Vision active-area metadata) into a second ffmpeg that
    muxes the original audio/subtitles.  Neither the input file nor any temp
    media file persists.
    """
    module = load_hdr10plus_module()
    if not shutil.which("dovi_tool"):
        print("  Error: dovi_tool not found on PATH; cannot remove HDR10+.")
        return False

    rate = module.rate_arg(info["rate"])
    factor = max(1, -(-1000 // info["rate"].numerator))
    timescale = info["rate"].numerator * factor
    # Raw HEVC has no timestamps, so the muxer cannot interleave audio with
    # video and writes the whole video track first.  Stamp the packets at the
    # constant frame rate and wrap them in a timed pipe (NUT) so the muxer can
    # interleave normally.
    ticks = factor * info["rate"].denominator
    wrap_cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-r",
        rate,
        "-f",
        "hevc",
        "-i",
        "pipe:0",
        "-c",
        "copy",
        "-bsf:v",
        f"setts=dts=N*{ticks}:pts=N*{ticks}:time_base=1/{timescale}",
        "-f",
        "nut",
        "pipe:1",
    ]
    offset = module.audio_offset_for_mux(info)
    base_input = 1  # input 0 is the cleaned HEVC pipe, input 1 the original

    extract_cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(file_path),
        "-map",
        f"0:{info['video_index']}",
        "-an",
        "-sn",
        "-dn",
        "-c:v",
        "copy",
        "-bsf:v",
        "hevc_mp4toannexb",
        "-f",
        "hevc",
        "pipe:1",
    ]

    # Input 0 is the timed NUT stream produced by wrap_cmd, so let ffmpeg
    # detect the format.  Declaring it as raw HEVC here makes the demuxer
    # misparse the wrapper and silently truncate the video track.
    mux_cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        "pipe:0",
    ]
    # Keep audio aligned with the piped video (positive offsets are clamped to
    # zero so the track starts at 0, which some TVs require).  The duration cap
    # is an input option so it trims trailing audio/subtitles from the source
    # without dropping video packets from the pipe.
    if abs(offset) >= 0.0005:
        mux_cmd += ["-itsoffset", f"{offset:.6f}"]
    if info["video_media_end"]:
        mux_cmd += ["-t", f"{info['video_media_end']:.6f}"]
    mux_cmd += ["-i", str(file_path)]
    for sub_path, _ in external_subs:
        mux_cmd += ["-i", str(sub_path)]
    if chapters_file is not None:
        mux_cmd += ["-f", "ffmetadata", "-i", str(chapters_file)]

    # Video always comes from the cleaned pipe.
    mux_cmd += ["-map", "0:v:0"]

    if audio_tracks:
        for track in audio_tracks:
            mux_cmd += ["-map", f"{base_input}:{track['stream_index']}"]
    elif selected_audio is not None and selected_audio != "all":
        mux_cmd += ["-map", f"{base_input}:{selected_audio['stream_index']}"]
    else:
        mux_cmd += ["-map", f"{base_input}:a?"]

    if include_subs:
        if probe_ok:
            for s_idx in active_text_subs:
                mux_cmd += ["-map", f"{base_input}:{s_idx}"]
        else:
            mux_cmd += ["-map", f"{base_input}:s?"]
        for ext_idx, _ in enumerate(external_subs):
            mux_cmd += ["-map", f"{base_input + 1 + ext_idx}:0"]

    if chapters_file is not None:
        chapters_input = base_input + 1 + len(external_subs)
        mux_cmd += ["-map_chapters", str(chapters_input)]
    elif not keep_chapters:
        mux_cmd += ["-map_chapters", "-1"]

    mux_cmd += ["-c", "copy"]
    if include_subs and (active_text_subs or external_subs or not probe_ok):
        mux_cmd += ["-c:s", "mov_text"]
    mux_cmd += audio_disposition_args(
        audio_tracks, selected_audio, force_audio_default
    )
    mux_cmd += ["-tag:v", "hvc1", "-video_track_timescale", str(timescale)]

    if include_subs and external_subs:
        for out_sub_idx, (_, lang) in enumerate(
            external_subs, start=len(active_text_subs)
        ):
            if lang:
                mux_cmd += [
                    f"-metadata:s:s:{out_sub_idx}",
                    f"language={lang}",
                ]

    if include_subs:
        for out_idx in forced_sub_outputs:
            mux_cmd += [f"-disposition:s:{out_idx}", "forced"]

    mux_cmd += [
        "-strict",
        "unofficial",
        "-max_muxing_queue_size",
        "4096",
        "-progress",
        "pipe:1",
        "-nostats",
        str(destination),
    ]

    total_us = int(duration_secs * 1_000_000) if duration_secs else None
    work_dir = tempfile.mkdtemp(
        prefix=".hdr10plus-", dir=str(destination.parent)
    )
    dv_cuts = None
    if dv_at_cuts:
        print("  Rebuilding Dolby Vision metadata at shot changes...")
        try:
            dv_cuts = module.prepare_dv_at_cuts(
                str(file_path), info, work_dir, crop=dv_crop
            )
        except SystemExit:
            print("  Error: could not rebuild the Dolby Vision metadata.")
            shutil.rmtree(work_dir, ignore_errors=True)
            return False
    log_paths = {
        name: os.path.join(work_dir, f"{name}.log")
        for name in ("extract", "dovi", "wrap", "mux")
    }
    log_files = {}
    procs = []

    try:
        for name, path in log_paths.items():
            log_files[name] = open(path, "w")

        p_extract = subprocess.Popen(
            extract_cmd,
            stdout=subprocess.PIPE,
            stderr=log_files["extract"],
        )
        procs.append(p_extract)
        dovi_cmd = ["dovi_tool"]
        if drop_hdr10plus:
            dovi_cmd.append("--drop-hdr10plus")
        if dv_crop:
            dovi_cmd.append("--crop")
        dovi_cmd += ["convert", "-", "-o", "/dev/stdout"]
        p_dovi = subprocess.Popen(
            dovi_cmd,
            stdin=p_extract.stdout,
            stdout=subprocess.PIPE,
            stderr=log_files["dovi"],
        )
        procs.append(p_dovi)
        p_extract.stdout.close()
        p_wrap = subprocess.Popen(
            wrap_cmd,
            stdin=subprocess.PIPE if dv_cuts is not None else p_dovi.stdout,
            stdout=subprocess.PIPE,
            stderr=log_files["wrap"],
        )
        procs.append(p_wrap)
        if dv_cuts is None:
            p_dovi.stdout.close()
        p_mux = subprocess.Popen(
            mux_cmd,
            stdin=p_wrap.stdout,
            stdout=subprocess.PIPE,
            stderr=log_files["mux"],
            text=True,
        )
        procs.append(p_mux)
        p_wrap.stdout.close()

        injection = {"error": None}
        injection_thread = None
        if dv_cuts is not None:
            cut_rpu, order = dv_cuts

            def run_injection():
                try:
                    module.inject_rpu_stream(
                        p_dovi.stdout.read, p_wrap.stdin.write, cut_rpu, order
                    )
                except (RuntimeError, OSError) as exc:
                    injection["error"] = exc
                finally:
                    p_dovi.stdout.close()
                    try:
                        p_wrap.stdin.close()
                    except OSError:
                        pass

            injection_thread = threading.Thread(
                target=run_injection, daemon=True
            )
            injection_thread.start()

        run_with_progress(p_mux, total_us)
        if injection_thread is not None:
            injection_thread.join()
        mux_rc = p_mux.wait()
        dovi_rc = p_dovi.wait()
        wrap_rc = p_wrap.wait()
        extract_rc = p_extract.wait()

        if injection["error"] is not None:
            print(f"  Error: metadata injection failed: {injection['error']}")
            mux_rc = 1

        if mux_rc != 0 or dovi_rc != 0 or wrap_rc != 0 or extract_rc != 0:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
            for name in ("extract", "dovi", "wrap", "mux"):
                log_files[name].flush()
                text = read_text_file(log_paths[name])
                if text:
                    print(f"--- {name} ---\n{text}", file=sys.stderr)
            if destination.exists():
                destination.unlink()
            return False
    finally:
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
        for handle in log_files.values():
            handle.close()
        shutil.rmtree(work_dir, ignore_errors=True)

    if not destination.exists() or destination.stat().st_size == 0:
        print("  Error: FFmpeg produced no output file.")
        return False

    print("  Restoring original frame timing (B-frame order)...")
    if not module.repair_video_timing(str(destination), info):
        print("  Error: could not restore B-frame timing; output removed.")
        destination.unlink(missing_ok=True)
        return False

    if dovi_box:
        print("  Restoring Dolby Vision configuration record...")
        if not module.inject_dovi_box(str(destination), dovi_box):
            print(
                "  Error: could not inject the Dolby Vision configuration "
                "record; output removed."
            )
            destination.unlink(missing_ok=True)
            return False

    print("  Normalising MP4 index...")
    if not module.normalise_container(str(destination)):
        print(
            "  Error: could not normalise the MP4 sample index; "
            "output removed."
        )
        destination.unlink(missing_ok=True)
        return False

    module.relocate_moov(str(destination))

    if not ensure_hevc_config(destination, module):
        print(
            "  Error: output has an unusable HEVC configuration record; "
            "output removed."
        )
        destination.unlink(missing_ok=True)
        return False

    problems, _ = module.verify_output(
        str(destination), info, True, bool(info["audio_streams"])
    )
    for problem in problems:
        print(f"  Warning: {problem}")

    return True


def process_single_file(
    input_file,
    base_path,
    remove_previous=False,
    dry_run=False,
    skip_space_check=False,
    include_subs=True,
    flat=False,
    delete_source=False,
    select_audio=False,
    audio_track=None,
    english_audio_only=False,
    keep_chapters=False,
    remove_chapters=False,
    remove_hdr10plus=False,
    dv_at_cuts=False,
    dv_crop=False,
    subs_langs=None,
    all_subs=False,
    detect_chapters=False,
    replace_chapters=False,
):
    file_path = Path(input_file).resolve()
    base = Path(base_path).resolve()

    print(f"\nProcessing: {file_path.name}")

    if not file_path.exists():
        print(f"  Error: File '{file_path}' does not exist. Skipping.")
        return False

    file_size = file_path.stat().st_size

    # 1. Parse Metadata & Probe Streams
    probe_meta, text_sub_indices, skipped_bitmap_count, duration_secs, probe_ok, tags_lower, is_hevc, has_dovi, audio_streams, primary_video_idx, text_sub_langs, text_sub_info = probe_media_file(file_path)
    if not probe_ok and not is_hevc:
        if re.search(r"\b(hevc|x265|h265|h\.265)\b", file_path.name, re.IGNORECASE):
            is_hevc = True
    inferred_dovi = None
    if probe_ok and is_hevc and not has_dovi:
        inferred_dovi = infer_missing_dovi_config(file_path)
        if inferred_dovi is not None:
            has_dovi = True
            box_name = "dvcC" if inferred_dovi["dv_profile"] == 5 else "dvvC"
            print(
                f"  Warning: source has Dolby Vision RPU data (Profile "
                f"{inferred_dovi['dv_profile']}) but is missing the "
                f"stream-level DOVI configuration record ({box_name}); will "
                f"inject {box_name} into the MP4 automatically."
            )
    media_info = identify_media(file_path, probe_meta=probe_meta, tags_lower=tags_lower)

    if not media_info:
        print(
            f"  Error: Could not determine TV or film metadata from '{file_path.name}'. Skipping."
        )
        return False

    media_type = media_info["type"]
    is_dedicated = False

    if media_type == "episode":
        show_name_raw = media_info["show"]
        season_num = media_info["season"]
        ep_num = media_info["episode"]
        ep_title = media_info["title"]

        # Target directory: show folder (no Season subfolders)
        target_dir = find_or_create_show_dir(base, show_name_raw)
        show_name_dotted = format_title_dotted(show_name_raw)

        # Destination Filename: Force extension to .mp4
        if ep_title:
            clean_title = re.sub(r'[\\/*?:"<>|]', "", ep_title).replace(" ", ".")
            new_filename = (
                f"{show_name_dotted}.S{season_num:02d}E{ep_num:02d}.{clean_title}.mp4"
            )
        else:
            new_filename = f"{show_name_dotted}.S{season_num:02d}E{ep_num:02d}.mp4"

        destination = target_dir / new_filename
    else:
        # Film
        film_title = re.sub(r'[\\/*?:"<>|]', "", media_info["title"]).strip()
        year = media_info["year"]
        film_dotted = format_title_dotted(film_title)

        if flat:
            target_dir = base
            is_dedicated = False
        else:
            target_dir = find_or_create_film_dir(base, film_title, year)
            is_dedicated = (target_dir.resolve() != base.resolve())

        if year:
            new_filename = f"{film_dotted}.{year}.mp4"
        else:
            new_filename = f"{film_dotted}.mp4"

        destination = target_dir / new_filename

    # Audio stream selection
    selected_audio = None
    if audio_track is not None:
        kind, value = parse_audio_track_spec(audio_track)
        if kind == "index":
            matching = [
                a for a in audio_streams if a["audio_index"] == value
            ]
            if matching:
                selected_audio = matching[0]
                print(
                    f"  Specified audio track [{value}]: "
                    f"{format_audio_desc(selected_audio)}"
                )
            else:
                available = (
                    f"0-{len(audio_streams)-1}" if audio_streams else "none"
                )
                print(
                    f"  Warning: Specified audio track #{value} not found "
                    f"(available: {available}). Using all audio tracks."
                )
        else:
            selected_audio = select_audio_by_language(
                audio_streams,
                value,
                file_path.name,
                dry_run=dry_run,
            )
            if selected_audio is None:
                available_languages = sorted({
                    normalise_language_code(a.get("language")) or "und"
                    for a in audio_streams
                })
                print(
                    f"  Warning: No audio track matches language '{value}' "
                    f"(available: {', '.join(available_languages) or 'none'}). "
                    "Using all audio tracks."
                )
    elif select_audio:
        if dry_run:
            print(f"  [DRY RUN] Found {len(audio_streams)} audio track(s):")
            for a in audio_streams:
                print(f"    [{a['audio_index']}] {format_audio_desc(a)}")
            default_audio = next((a for a in audio_streams if a.get("default")), audio_streams[0] if audio_streams else None)
            if default_audio:
                selected_audio = default_audio
                print(f"  [DRY RUN] Would prompt to select audio track (defaulting to [{default_audio['audio_index']}]).")
        else:
            selected_audio = prompt_user_select_audio(audio_streams, file_path.name)

    # Build the final audio track list in output order.  Even when every
    # track is kept, English comes first and becomes the default track.
    audio_tracks = None
    english_only_applied = False
    force_audio_default = False
    if selected_audio is not None and selected_audio != "all":
        audio_tracks = [selected_audio]
    elif audio_streams:
        if english_audio_only:
            english_tracks = english_audio_tracks(audio_streams)
            if english_tracks:
                audio_tracks = english_tracks
                english_only_applied = True
            else:
                print(
                    "  Warning: --english-audio-only requested but no "
                    "English audio track was found; keeping all audio tracks."
                )
                audio_tracks = order_audio_tracks(audio_streams)
        else:
            audio_tracks = order_audio_tracks(audio_streams)
        if any(is_english_audio(a) for a in audio_tracks):
            force_audio_default = True
        original_order = [a["stream_index"] for a in audio_streams]
        new_order = [a["stream_index"] for a in audio_tracks]
        if english_only_applied and len(audio_tracks) < len(audio_streams):
            removed = len(audio_streams) - len(audio_tracks)
            print(
                f"  Audio: keeping only {len(audio_tracks)} English track(s); "
                f"removing {removed} other audio track(s)."
            )
        elif new_order != original_order:
            order_text = " > ".join(
                f"#{a['stream_index']} "
                f"{normalise_language_code(a.get('language')) or 'und'}"
                for a in audio_tracks
            )
            print(f"  Audio: English first ({order_text}).")

    # Subtitle discovery
    external_subs = find_external_subtitles(file_path) if include_subs else []
    active_text_subs = text_sub_indices if include_subs else []
    if include_subs and text_sub_indices and not all_subs:
        audio_languages = []
        if selected_audio is not None and selected_audio != "all":
            audio_languages = [selected_audio.get("language")]
        else:
            reference_audio = audio_tracks if audio_tracks else audio_streams
            audio_languages = [
                a.get("language") for a in reference_audio if a.get("language")
            ]
        kept, reason = choose_subtitle_tracks(
            text_sub_indices, text_sub_langs, subs_langs, audio_languages
        )
        if reason and len(kept) < len(text_sub_indices):
            active_text_subs = kept
            hint = (
                " (use --all-subs to keep every language)"
                if reason == "audio language"
                else ""
            )
            print(
                f"  Subtitles: keeping {len(kept)} of {len(text_sub_indices)} "
                f"track(s) by {reason}{hint}."
            )
    if include_subs and active_text_subs:
        active_text_subs = drop_truncated_subtitles(
            active_text_subs, text_sub_info, duration_secs
        )
    if include_subs and len(active_text_subs) > SUBTITLE_TRACK_LIMIT:
        print(
            f"  Warning: {len(active_text_subs)} embedded subtitle tracks; "
            "some TVs (LG webOS) fail to seek in such files. "
            "Use --subs-langs or --no-subs."
        )
    total_subs = len(active_text_subs) + len(external_subs)

    # Identify forced / foreign-parts-only tracks: they are exempt from the
    # truncation check above and get the forced disposition below so Jellyfin
    # selects them automatically for foreign dialogue.
    forced_sub_outputs = (
        forced_subtitle_output_indices(active_text_subs, text_sub_info)
        if include_subs and probe_ok
        else []
    )
    for out_idx in forced_sub_outputs:
        s_idx = active_text_subs[out_idx]
        info = text_sub_info.get(s_idx, {})
        title = info.get("title") or "forced"
        lang = info.get("language") or "und"
        print(
            f"  Subtitles: marking track #{s_idx} ({lang}, \"{title}\") as "
            "forced so players select it for foreign dialogue."
        )

    # HDR10+ / Dolby Vision processing (opt-in): requires HEVC and DV metadata.
    requested = [
        label
        for label, enabled in (
            ("HDR10+ removal", remove_hdr10plus),
            ("--dv-at-cuts", dv_at_cuts),
            ("--dv-crop", dv_crop),
        )
        if enabled
    ]
    requested_text = ", ".join(requested)
    use_hdr10plus = False
    hdr_info = None
    hdr_dovi_box = None
    if requested:
        if not is_hevc:
            print(
                f"  Note: {requested_text} need HEVC video; "
                "remuxing without them."
            )
        elif dry_run:
            if has_dovi:
                use_hdr10plus = True
            else:
                print(
                    f"  Note: no Dolby Vision metadata found; "
                    f"{requested_text} skipped."
                )
        else:
            try:
                hdr_module = load_hdr10plus_module()
                hdr_progress, hdr_progress_close = make_analysis_progress(
                    "Analysing HDR10+ / Dolby Vision metadata"
                )
                try:
                    hdr_info = hdr_module.probe_source(
                        str(file_path), progress=hdr_progress
                    )
                finally:
                    hdr_progress_close()
            except (SystemExit, FileNotFoundError, OSError) as exc:
                print(f"  Warning: HDR10+ analysis failed ({exc}); remuxing without it.")
                hdr_info = None
            if hdr_info is not None:
                dovi_record = hdr_info["dovi"] or inferred_dovi
                if dovi_record is None:
                    print(
                        f"  Note: no Dolby Vision metadata found; "
                        f"{requested_text} skipped."
                    )
                else:
                    hdr_dovi_box = hdr_module.extract_dovi_box(
                        str(file_path), dovi_record
                    )
                    if hdr_dovi_box is None:
                        print(
                            "  Warning: Dolby Vision configuration could not be "
                            "read; remuxing without HDR10+ removal."
                        )
                    else:
                        use_hdr10plus = True

    # Optional automatic chapter detection (opt-in).  If the source already
    # carries chapters, ask before doing any work: stripping a reasonable set
    # of source chapters just to add detected ones back is usually a downgrade.
    # Existing chapters are kept by default.
    chapters_list = []
    chapters_file = None
    strip_chapters = remove_chapters and not keep_chapters
    if strip_chapters:
        # An explicit strip request wins over chapter detection/replacement.
        detect_chapters = False
        replace_chapters = False
    source_chapters = probe_chapters(file_path) if detect_chapters else []
    preserve_source_chapters = not strip_chapters
    if detect_chapters:
        interactive = sys.stdin.isatty() and not dry_run
        mode = plan_chapter_mode(
            source_chapters, keep_chapters, replace_chapters, interactive
        )
        if mode == "ask":
            mode = prompt_user_chapter_action(source_chapters, file_path.name)
        if mode == "keep":
            preserve_source_chapters = True
            detect_chapters = False
        elif mode == "replace":
            preserve_source_chapters = False
    if detect_chapters:
        try:
            chapters_module = load_chapters_module()
        except Exception as exc:
            print(
                f"  Warning: chapter detection unavailable ({exc}); "
                "continuing without chapters."
            )
            detect_chapters = False
            if source_chapters:
                preserve_source_chapters = True
    if detect_chapters:
        if not duration_secs:
            print("  Chapter detection: skipped (unknown duration).")
        else:
            siblings = []
            if media_type == "episode":
                search_dirs = [file_path.parent]
                if target_dir.resolve() != file_path.parent.resolve():
                    search_dirs.append(target_dir)
                siblings = chapters_module.find_siblings(
                    file_path,
                    search_dirs,
                    season_num,
                    show_name_raw,
                )
                siblings = [
                    sibling
                    for sibling in siblings
                    if sibling.resolve() != destination.resolve()
                ]
            subtitle_index = None
            if active_text_subs:
                subtitle_index = active_text_subs[0]
            elif text_sub_indices:
                subtitle_index = text_sub_indices[0]
            try:
                chapters_list = chapters_module.detect_for_file(
                    file_path,
                    duration_secs,
                    siblings=siblings,
                    subtitle_index=subtitle_index,
                    is_episode=(media_type == "episode"),
                )
            except Exception as exc:  # detection must never block a remux
                print(
                    f"  Warning: chapter detection failed ({exc}); "
                    "continuing without chapters."
                )
                chapters_list = []
            if chapters_list:
                print(
                    "  Detected chapters: "
                    + chapters_module.describe(chapters_list)
                )
            else:
                print("  Chapter detection: no markers found.")
                if source_chapters:
                    preserve_source_chapters = True
                    print(
                        f"  Keeping the existing {len(source_chapters)} "
                        "source chapter(s) instead."
                    )

    if dry_run:
        if media_type == "episode":
            print(f"  [DRY RUN] Detected TV Episode: {show_name_raw} S{season_num:02d}E{ep_num:02d}")
            print(f"  [DRY RUN] Target directory: {target_dir}")
            clean_matching_episodes(target_dir, season_num, ep_num, label="same", dry_run=True, exclude_file=file_path)
            if remove_previous and ep_num > 1:
                clean_matching_episodes(target_dir, season_num, ep_num - 1, label="predecessor", dry_run=True, exclude_file=file_path)
        else:
            year_info = f" ({year})" if year else ""
            print(f"  [DRY RUN] Detected Film: {film_title}{year_info}")
            print(f"  [DRY RUN] Target directory: {target_dir}")
            clean_matching_film(target_dir, film_title, year=year, dry_run=True, exclude_file=file_path, destination=destination, is_dedicated_dir=is_dedicated)

        print(f"  [DRY RUN] Would remux {file_path.suffix} -> MP4 at: {destination}")
        v_idx_str = f"stream #{primary_video_idx}" if primary_video_idx is not None else "primary"
        if is_hevc:
            print(f"  [DRY RUN] Video codec: HEVC ({v_idx_str}) -> tagging as hvc1 (Apple/Smart TV compatible, avoiding hev1)")
        else:
            print(f"  [DRY RUN] Video stream: {v_idx_str}")

        if remove_hdr10plus or dv_at_cuts or dv_crop:
            if use_hdr10plus:
                if remove_hdr10plus:
                    print("  [DRY RUN] HDR10+: strip HDR10+ metadata, keep Dolby Vision (streamed through dovi_tool)")
                if dv_at_cuts:
                    print("  [DRY RUN] Dolby Vision: rebuild metadata so it only changes at shot cuts")
                if dv_crop:
                    print("  [DRY RUN] Dolby Vision: reset active-area metadata to zero (no letterbox bars)")
            elif not is_hevc:
                print("  [DRY RUN] HDR10+ / Dolby Vision processing: skipped (source video is not HEVC)")
            else:
                print("  [DRY RUN] HDR10+ / Dolby Vision processing: skipped (no Dolby Vision metadata)")

        if inferred_dovi is not None:
            box_name = "dvcC" if inferred_dovi["dv_profile"] == 5 else "dvvC"
            print(
                f"  [DRY RUN] Dolby Vision: Would inject missing {box_name} box "
                f"(Profile {inferred_dovi['dv_profile']}, Level {inferred_dovi['dv_level']})"
            )

        if chapters_list:
            replaced = " (replacing the source chapters)" if source_chapters else ""
            print(
                f"  [DRY RUN] Chapters: Would write {len(chapters_list)} "
                f"detected chapter(s){replaced}"
            )
        elif preserve_source_chapters:
            if source_chapters:
                print(
                    f"  [DRY RUN] Chapters: Keeping the existing "
                    f"{len(source_chapters)} source chapter(s)"
                )
            else:
                print("  [DRY RUN] Chapters: Preserving chapter markers")
        elif detect_chapters:
            print("  [DRY RUN] Chapters: Detection found none; stripping chapter markers")
        else:
            print("  [DRY RUN] Chapters: Stripping chapter markers (-map_chapters -1) to prevent webOS pause bug")

        if selected_audio is not None and selected_audio != "all":
            print(f"  [DRY RUN] Audio: Keeping single track [{selected_audio['audio_index']}] {format_audio_desc(selected_audio)}")
        elif audio_tracks:
            if english_only_applied:
                print(
                    f"  [DRY RUN] Audio: Keeping only "
                    f"{len(audio_tracks)} English track(s):"
                )
            elif force_audio_default:
                print(
                    f"  [DRY RUN] Audio: Keeping {len(audio_tracks)} track(s), "
                    "English first:"
                )
            else:
                print(
                    f"  [DRY RUN] Audio: Keeping all "
                    f"{len(audio_tracks)} audio track(s):"
                )
            for audio in audio_tracks:
                print(
                    f"    [{audio['audio_index']}] "
                    f"{format_audio_desc(audio)}"
                )
        else:
            print(f"  [DRY RUN] Audio: Mapping all audio tracks (-map 0:a?) ({len(audio_streams)} track(s) found)")

        if include_subs:
            if total_subs > 0:
                print(
                    f"  [DRY RUN] Subtitles to include: {total_subs} track(s) "
                    f"({len(active_text_subs)} embedded, {len(external_subs)} external) -> mov_text"
                )
            elif not probe_ok:
                print("  [DRY RUN] Subtitles: Probing unavailable, will attempt to include via -map 0:s?")
            else:
                print("  [DRY RUN] Subtitles: None found.")
            if skipped_bitmap_count > 0:
                print(
                    f"  [DRY RUN] Notice: Skipping {skipped_bitmap_count} bitmap subtitle track(s) "
                    "(PGS/VobSub unsupported in MP4 container)."
                )
        else:
            print("  [DRY RUN] Subtitles: Disabled.")
        if delete_source:
            print(f"  [DRY RUN] Would delete original file after remux: {file_path.name}")
        else:
            print(f"  [DRY RUN] Original file left intact at: {file_path}")
        return True

    # 4. Clean up destination directory FIRST (frees storage before checking space)
    target_dir.mkdir(parents=True, exist_ok=True)
    
    if media_type == "episode":
        # Clean older MP4 files matching the SAME episode
        clean_matching_episodes(target_dir, season_num, ep_num, label="same", dry_run=False, exclude_file=file_path)
        # Optionally clean the PREVIOUS numerical episode's MP4 (e.g., S03E02.mp4)
        if remove_previous and ep_num > 1:
            clean_matching_episodes(target_dir, season_num, ep_num - 1, label="predecessor", dry_run=False, exclude_file=file_path)
    else:
        # Clean older MP4 files matching the film
        clean_matching_film(target_dir, film_title, year=year, dry_run=False, exclude_file=file_path, destination=destination, is_dedicated_dir=is_dedicated)

    # 5. Check Free Disk Space AFTER space-reclaiming deletes
    if not skip_space_check:
        has_space, free_gb, needed_gb = check_disk_space(target_dir, file_size)
        if not has_space:
            print(
                f"  Error: Insufficient disk space on target partition.\n"
                f"  Free: {free_gb:.2f} GB | Required (with 10% buffer): {needed_gb:.2f} GB. Skipping."
            )
            return False

    # 6. Remux file directly to MP4 in destination folder using FFmpeg
    if destination.resolve() == file_path.resolve():
        print("  Error: output path is the same as the input file; refusing to overwrite the original.")
        return False
    print(f"  Remuxing to MP4: {destination.name}")
    if is_hevc:
        print("  Tagging HEVC video stream as hvc1 (Apple/Smart TV compatible, avoiding hev1)")
    if chapters_list:
        fd, tmp_path = tempfile.mkstemp(prefix="chapters-", suffix=".ffmeta")
        os.close(fd)
        chapters_file = Path(tmp_path)
        chapters_module.write_ffmetadata(chapters_list, chapters_file)
        replaced = " (replacing the source chapters)" if source_chapters else ""
        print(
            f"  Writing {len(chapters_list)} detected chapter(s){replaced}"
        )
    elif preserve_source_chapters:
        if source_chapters:
            print(
                f"  Keeping the existing {len(source_chapters)} source chapter(s)"
            )
        else:
            print("  Preserving source chapters")
    else:
        print("  Stripping chapter markers (avoids smart TV / webOS playback pause bug)")
    if selected_audio is not None and selected_audio != "all":
        print(f"  Keeping single audio track: [{selected_audio['audio_index']}] {format_audio_desc(selected_audio)}")
    if include_subs:
        if total_subs > 0:
            print(
                f"  Including {total_subs} subtitle track(s) "
                f"({len(active_text_subs)} embedded, {len(external_subs)} external) converted to mov_text."
            )
        if skipped_bitmap_count > 0:
            print(
                f"  Notice: Skipping {skipped_bitmap_count} bitmap subtitle track(s) "
                "(PGS/VobSub unsupported in MP4 container)."
            )

    def _finish_remux():
        """Report the result and apply the opt-in source deletion."""
        if chapters_file is not None:
            chapters_file.unlink(missing_ok=True)
        if not ensure_hevc_config(destination):
            print(
                "  Error: output has an unusable HEVC configuration record; "
                "output removed."
            )
            destination.unlink(missing_ok=True)
            return False
        if inferred_dovi is not None:
            if not ensure_dovi_config(destination, inferred_dovi):
                print(
                    "  Warning: could not inject Dolby Vision configuration "
                    "record (dvcC/dvvC); output may not play in Dolby Vision."
                )
        if delete_source:
            print("  Remux complete.")
            if destination.exists() and destination.stat().st_size > 0:
                if destination.resolve() != file_path.resolve() and file_path.exists():
                    print(f"  Deleting original file: {file_path.name}")
                    file_path.unlink()
                    print("  Original file deleted successfully.")
                else:
                    print("  Warning: Source file equals destination or does not exist, skipping deletion.")
            else:
                print("  Warning: Output destination missing or empty, original file kept.")
        else:
            print("  Remux complete. Original file left untouched.")
        return True

    if use_hdr10plus and hdr_info is not None:
        if remove_hdr10plus:
            print("  Removing HDR10+ metadata (Dolby Vision preserved, streamed through dovi_tool)...")
        if dv_at_cuts:
            print("  Rebuilding Dolby Vision metadata at shot changes (streamed through dovi_tool)...")
        if dv_crop:
            print("  Resetting Dolby Vision active-area metadata (streamed through dovi_tool)...")
        try:
            ok = remux_hdr10plus(
                file_path,
                destination,
                hdr_info,
                hdr_dovi_box,
                selected_audio,
                include_subs,
                active_text_subs,
                forced_sub_outputs,
                probe_ok,
                external_subs,
                preserve_source_chapters,
                duration_secs,
                dv_at_cuts=dv_at_cuts,
                dv_crop=dv_crop,
                drop_hdr10plus=remove_hdr10plus or dv_at_cuts,
                chapters_file=chapters_file,
                audio_tracks=audio_tracks,
                force_audio_default=force_audio_default,
            )
        except (FileNotFoundError, OSError) as exc:
            print(f"  Error during HDR10+ remux: {exc}")
            ok = False

        if not ok:
            if chapters_file is not None:
                chapters_file.unlink(missing_ok=True)
            if destination.exists():
                destination.unlink()
            return False
        return _finish_remux()

    ffmpeg_cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(file_path),
    ]

    # Add external subtitle inputs
    for sub_path, _ in external_subs:
        ffmpeg_cmd.extend(["-i", str(sub_path)])

    # Generated chapter metadata is another (streamless) input.
    if chapters_file is not None:
        ffmpeg_cmd.extend(["-f", "ffmetadata", "-i", str(chapters_file)])

    # Map only primary video stream (avoiding extra video tracks / embedded cover art)
    if primary_video_idx is not None:
        ffmpeg_cmd.extend(["-map", f"0:{primary_video_idx}"])
    else:
        ffmpeg_cmd.extend(["-map", "0:v:0"])

    # Map audio in output order (English first when present)
    ffmpeg_cmd.extend(audio_map_args(audio_tracks, "0"))

    # Map subtitles
    if include_subs:
        if probe_ok:
            for s_idx in active_text_subs:
                ffmpeg_cmd.extend(["-map", f"0:{s_idx}"])
        else:
            # Fallback if ffprobe failed: attempt to map subtitles optionally
            ffmpeg_cmd.extend(["-map", "0:s?"])

        for ext_idx, _ in enumerate(external_subs, start=1):
            ffmpeg_cmd.extend(["-map", f"{ext_idx}:0"])

        for out_idx in forced_sub_outputs:
            ffmpeg_cmd.extend([f"-disposition:s:{out_idx}", "forced"])

    # Write detected chapters, or strip/preserve source chapters as requested.
    if chapters_file is not None:
        ffmpeg_cmd.extend(["-map_chapters", str(1 + len(external_subs))])
    elif not preserve_source_chapters:
        ffmpeg_cmd.extend(["-map_chapters", "-1"])

    # Codecs: stream copy video and audio
    ffmpeg_cmd.extend([
        "-c:v",
        "copy",
        "-c:a",
        "copy",
    ])

    # Ensure HEVC tag is always hvc1 (never hev1) for Apple, QuickTime, and Smart TV compatibility
    if is_hevc:
        ffmpeg_cmd.extend(["-tag:v", "hvc1"])

    # Make the selected/English first track the default (and clear any old
    # default flag from the other audio tracks).
    ffmpeg_cmd.extend(
        audio_disposition_args(
            audio_tracks, selected_audio, force_audio_default
        )
    )

    # Subtitle codec: transcode text subtitles to mov_text for MP4 compatibility
    if include_subs and (total_subs > 0 or not probe_ok):
        ffmpeg_cmd.extend(["-c:s", "mov_text"])

    # Language tags for external subtitles
    if include_subs and external_subs:
        for out_sub_idx, (_, lang) in enumerate(external_subs, start=len(active_text_subs)):
            if lang:
                ffmpeg_cmd.extend([f"-metadata:s:s:{out_sub_idx}", f"language={lang}"])

    ffmpeg_cmd.extend([
        "-movflags",
        "+faststart",
        "-strict",
        "unofficial",
        "-progress",
        "pipe:1",
        "-nostats",
        str(destination),
    ])

    try:
        total_us = int(duration_secs * 1_000_000) if duration_secs else None

        proc = subprocess.Popen(
            ffmpeg_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        run_with_progress(proc, total_us)
        proc.wait()

        if proc.returncode != 0:
            stderr_output = proc.stderr.read() if proc.stderr else ""
            raise subprocess.CalledProcessError(proc.returncode, ffmpeg_cmd, stderr=stderr_output)
    except subprocess.CalledProcessError as e:
        stderr_text = e.stderr if isinstance(e.stderr, str) else e.stderr.decode() if e.stderr else ""
        print(f"  Error during FFmpeg remux: {stderr_text.strip()}")
        if chapters_file is not None:
            chapters_file.unlink(missing_ok=True)
        if destination.exists():
            destination.unlink()
        return False

    return _finish_remux()


process_single_episode = process_single_file


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Organize and remux TV episodes and films into MP4 files.",
        add_help=False,
    )

    parser.add_argument(
        "-h",
        "--help",
        "-?",
        action="help",
        help="Show this help message and exit",
    )
    parser.add_argument(
        "-i",
        "--input",
        type=str,
        nargs="+",
        help="Path to one or more input video files (space-separated or wildcards), or a text file (.txt/.list) containing file paths",
    )
    parser.add_argument(
        "-l",
        "--list",
        type=str,
        nargs="+",
        help="Path to one or more text files containing lists of video files to convert (one path per line)",
    )
    parser.add_argument(
        "-b",
        "--base-path",
        type=str,
        help="Base directory for your media library (e.g. /path/to/media/library)",
    )
    parser.add_argument(
        "-d",
        "--delete-source",
        "--delete-original",
        "--delete-originals",
        action="store_true",
        help="Delete each original input file immediately after successful conversion (one by one)",
    )
    parser.add_argument(
        "-r",
        "--remove-previous",
        action="store_true",
        help="Remove the previous episode (e.g., S03E02 when processing S03E03) from the destination folder (TV only)",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Preview actions without making changes",
    )
    parser.add_argument(
        "--skip-space-check",
        action="store_true",
        help="Bypass disk free space estimation",
    )
    parser.add_argument(
        "--no-subs",
        action="store_true",
        help="Do not include subtitles in the output MP4 files",
    )
    parser.add_argument(
        "--subs-langs",
        type=str,
        default=None,
        help=(
            "Comma-separated subtitle languages to embed (ISO 639-1 or "
            "639-2, e.g. 'eng,en'). Other languages are dropped, keeping the "
            "track count low enough for TV players"
        ),
    )
    parser.add_argument(
        "--all-subs",
        action="store_true",
        help=(
            "Keep every embedded text subtitle track. By default a release "
            f"with more than {SUBTITLE_TRACK_LIMIT} tracks keeps only the "
            "audio language, because LG webOS fails to seek in MP4s with "
            "dozens of subtitle tracks"
        ),
    )
    parser.add_argument(
        "--flat",
        action="store_true",
        help="Do not create subdirectories for films; remux directly into the base directory",
    )
    parser.add_argument(
        "-a",
        "--select-audio",
        "--choose-audio",
        action="store_true",
        help="List audio tracks found in each file and prompt to choose which one to keep in the output MP4",
    )
    parser.add_argument(
        "--audio-track",
        type=str,
        default=None,
        help=(
            "Audio track to keep, by zero-based index (e.g. 0) or by language "
            "code/name (e.g. eng, en, english).  With several tracks in that "
            "language you are prompted to choose; without a terminal the "
            "default/first matching track is used"
        ),
    )
    parser.add_argument(
        "--english-audio-only",
        "--only-english-audio",
        "--remove-other-audio",
        dest="english_audio_only",
        action="store_true",
        help=(
            "Keep only English audio tracks and remove all other audio "
            "languages.  When English audio is present it is already placed "
            "first and marked default even without this option"
        ),
    )
    parser.add_argument(
        "--keep-chapters",
        action="store_true",
        help=(
            "Preserve chapter markers in the output MP4 (now the default; "
            "kept for backwards compatibility)"
        ),
    )
    parser.add_argument(
        "--remove-chapters",
        action="store_true",
        help=(
            "Strip chapter markers from the output MP4 "
            "(-map_chapters -1, avoiding the smart TV / webOS playback pause "
            "bug).  Source chapters are kept by default"
        ),
    )
    parser.add_argument(
        "--detect-chapters",
        action="store_true",
        help=(
            "Detect and write chapters during the remux: intro/title sequence "
            "(cross-episode Chromaprint audio matching), recap (subtitle "
            "phrase), end credits and mid-credits scenes (black-frame "
            "heuristics).  Opt-in.  If the source already has chapters they "
            "are kept by default (and detection is skipped); pass "
            "--replace-chapters to overwrite them."
        ),
    )
    parser.add_argument(
        "--replace-chapters",
        action="store_true",
        help=(
            "With --detect-chapters, replace chapters already present in the "
            "source with detected ones.  Without it (or in non-interactive "
            "runs) existing source chapters are kept."
        ),
    )
    parser.add_argument(
        "--remove-hdr10plus",
        "--remove-hdr10plus-metadata",
        action="store_true",
        help=(
            "Strip HDR10+ metadata from Dolby Vision HEVC sources while keeping "
            "Dolby Vision and original A/V timing (opt-in; ignored for non-HEVC "
            "or non-Dolby-Vision files)"
        ),
    )
    parser.add_argument(
        "--dv-at-cuts",
        action="store_true",
        help=(
            "Rebuild Dolby Vision metadata so it only changes at real shot "
            "cuts (one averaged block per shot).  Fixes brightness pumping on "
            "TVs that apply mid-shot metadata refreshes as brightness steps "
            "(e.g. LG C9).  Needs an extra decode pass; implies Dolby Vision "
            "processing for HEVC sources"
        ),
    )
    parser.add_argument(
        "--dv-crop",
        action="store_true",
        help=(
            "Reset Dolby Vision Level 5 active-area offsets to zero.  Use "
            "this for releases cropped from a letterboxed master: the RPU "
            "still describes the old black bars and Dolby Vision TVs (e.g. "
            "LG C9) may crop or zoom the already-cropped picture.  Implies "
            "Dolby Vision processing for HEVC sources"
        ),
    )

    if len(sys.argv) == 1:
        parser.print_help()
        sys.exit(0)

    args = parser.parse_args()

    if not args.base_path:
        parser.error("the following arguments are required: -b/--base-path")

    if args.subs_langs and args.all_subs:
        parser.error("--subs-langs and --all-subs are mutually exclusive")

    input_files = []
    if args.list:
        expanded_lists = []
        for list_path in args.list:
            if glob.has_magic(list_path):
                matches = sorted(glob.glob(os.path.expanduser(list_path), recursive=True))
                expanded_lists.extend(matches)
            else:
                expanded_lists.append(list_path)

        for list_path in expanded_lists:
            try:
                input_files.extend(load_file_list(list_path))
            except Exception as e:
                parser.error(f"Error reading list file '{list_path}': {e}")

    if args.input:
        for item in args.input:
            if glob.has_magic(item):
                expanded = os.path.expanduser(item)
                matches = sorted(glob.glob(expanded, recursive=True))
                if not matches:
                    print(f"  Warning: Wildcard pattern '{item}' did not match any files.")
                for m in matches:
                    if os.path.isfile(m):
                        input_files.append(str(Path(m).resolve()))
            else:
                p = Path(item).expanduser()
                if p.is_file() and p.suffix.lower() in {".txt", ".list"}:
                    try:
                        input_files.extend(load_file_list(p))
                    except Exception as e:
                        parser.error(f"Error reading list file '{item}': {e}")
                else:
                    input_files.append(str(p))

    if not input_files:
        parser.error("No input files specified. Provide files via -i/--input or a list via -l/--list.")

    # Deduplicate while preserving order
    seen = set()
    unique_input_files = []
    for f in input_files:
        resolved = str(Path(f).resolve())
        if resolved not in seen:
            seen.add(resolved)
            unique_input_files.append(f)

    successful = 0
    total = len(unique_input_files)

    subs_langs = None
    if args.subs_langs:
        subs_langs = [
            code.strip() for code in args.subs_langs.split(",") if code.strip()
        ]

    run_start = time.time()
    for file_path in unique_input_files:
        if process_single_file(
            file_path,
            args.base_path,
            remove_previous=args.remove_previous,
            dry_run=args.dry_run,
            skip_space_check=args.skip_space_check,
            include_subs=not args.no_subs,
            flat=args.flat,
            delete_source=args.delete_source,
            select_audio=args.select_audio,
            audio_track=args.audio_track,
            english_audio_only=args.english_audio_only,
            keep_chapters=args.keep_chapters,
            remove_chapters=args.remove_chapters,
            remove_hdr10plus=args.remove_hdr10plus,
            dv_at_cuts=args.dv_at_cuts,
            dv_crop=args.dv_crop,
            subs_langs=subs_langs,
            all_subs=args.all_subs,
            detect_chapters=args.detect_chapters,
            replace_chapters=args.replace_chapters,
        ):
            successful += 1

    print(f"\nFinished processing {successful}/{total} files.")
    print(f"Total time: {format_timestamp(time.time() - run_start)}")
