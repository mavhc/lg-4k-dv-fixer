#!/usr/bin/env python3
"""Automatic chapter detection for TV episodes and films.

Detection is heuristic and deliberately opt-in.  It uses only tools that are
already required by the project (ffmpeg/ffprobe) plus numpy:

* Intro / title sequence - Chromaprint audio fingerprints of the nearest
  sibling episodes from the same season.  A theme that repeats at a fixed
  position in the current episode is the title sequence.  This is the same
  idea Plex and Jellyfin use, and it needs no OCR.  Only the opening window is
  decoded, and fingerprints are cached between runs.
* Recap - a "previously on ..." phrase in the first two minutes of the
  subtitle track, when one is available.
* End credits - a long, mostly-black tail that runs to the end of the file.
  Credits that play over live action cannot be found this way and are skipped.
* Mid-credits scene - a short, colourful, live-action interruption inside the
  black credits (credit cards themselves are monochrome, so they are ignored).

Every result is best-effort.  ``detect_for_file`` returns a list of chapter
dicts (``start``, ``end``, ``title`` in seconds) ready for
``write_ffmetadata``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import numpy as np

try:
    from tqdm import tqdm
except ImportError:  # progress bars are optional
    tqdm = None


# Chromaprint produces ~8 fingerprints per second.  The exact rate is derived
# from the audio duration when possible; this is only a fallback.
FINGERPRINT_FALLBACK_RATE = 8.0

# The title sequence is always near the start of an episode.  Searching the
# first twelve minutes (and never more than half the runtime) avoids matching
# the shared production logo that sits at the end of every episode.
INTRO_SEARCH_LIMIT = 720.0
# Fingerprints are only needed for that same opening window.  Decoding the full
# audio track of every sibling is the slow part of detection, and the tail can
# never contribute a match, so stop reading after this many seconds.
INTRO_FINGERPRINT_WINDOW = INTRO_SEARCH_LIMIT
# Comparing against every episode of a 24-episode season is unnecessary and
# makes the first run read tens of gigabytes.  The nearest few episodes give
# plenty of consensus support.
MAX_INTRO_SIBLINGS = 4
INTRO_PAD = 3.0          # seconds added either side of the audio match
INTRO_MIN_SECONDS = 4.0

RECAP_WINDOW = 180.0     # only look at the start of the episode
RECAP_PATTERNS = (
    "previously on",
    "previously,",
    "last time on",
    "last time,",
    "story so far",
    "on the previous episode",
    "coming up on",
)

# Credits must be a long dark tail.  A short dark scene must not qualify.
CREDITS_MIN_SECONDS = 45.0
CREDITS_TAIL_FRACTION = 0.15
CREDITS_TAIL_MIN = 300.0
CREDITS_TAIL_MAX = 900.0
BLACK_THRESHOLD = 0.80   # fraction of near-black pixels for a "black" frame
# Dark live-action scenes sit around 0.4-0.75; real credit frames are 0.9+.
# Keeping the bar high stops a dim final act from being called "credits".

MID_CREDITS_MIN_SECONDS = 6.0
MID_CREDITS_COLOR = 0.055
MID_CREDITS_LUMA = 0.16

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".m4v", ".mov", ".avi", ".ts", ".webm"}

_POPCOUNT = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)
# Keyed by the same content hash used for the on-disk cache.
_FP_CACHE: dict[str, np.ndarray] = {}
_DURATION_CACHE: dict[str, float] = {}
_AUDIO_DURATION_CACHE: dict[str, float | None] = {}

# Fingerprints are tiny (~23 KB for a twelve-minute window) and expensive to
# recompute (~1 minute per 4K episode), so keep them between runs.  Bump the
# version whenever the extraction command or window changes.
FINGERPRINT_CACHE_VERSION = "1"

_CHAPTER_PRIORITY = {
    "Recap": 5,
    "Intro": 5,
    "End Credits": 5,
    "Mid-Credits Scene": 5,
}


# ---------------------------------------------------------------------------
# Small process helpers
# ---------------------------------------------------------------------------

def _run(cmd: list[str]) -> bytes:
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        message = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"{cmd[0]} failed: {message or proc.returncode}")
    return proc.stdout


_PROGRESS_PREFIXES = (
    "bitrate=",
    "total_size=",
    "out_time_us=",
    "out_time_ms=",
    "out_time=",
    "dup_frames=",
    "drop_frames=",
    "speed=",
    "progress=",
)


def _run_progress(
    cmd: list[str],
    total: float | None,
    desc: str,
    bar=None,
    offset: float = 0.0,
) -> bytes:
    """Run an ffmpeg command that writes ``-progress pipe:2``, showing a bar.

    ``stdout`` carries the real payload (fingerprints or raw video), so it is
    drained by a thread while the progress lines on stderr are parsed.  Any
    non-progress stderr line is kept and reported if the command fails.

    When ``bar`` is supplied the caller owns it and ``offset`` shifts this
    file's position inside a larger, shared bar.
    """
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    output: list[bytes] = []
    errors: list[str] = []

    def drain_stdout() -> None:
        output.append(proc.stdout.read())
        proc.stdout.close()

    reader = threading.Thread(target=drain_stdout, daemon=True)
    reader.start()

    owns_bar = bar is None
    if owns_bar:
        bar_total = int(total) if total and total > 0 else None
        bar = tqdm(
            total=bar_total,
            desc=desc,
            unit="s",
            leave=False,
            dynamic_ncols=True,
            mininterval=0.3,
        )
    try:
        for raw_line in proc.stderr:
            line = raw_line.decode("utf-8", "replace").strip()
            if line.startswith("out_time_us="):
                value = line.split("=", 1)[1]
                if value.isdigit():
                    seconds = offset + int(value) / 1_000_000
                    bar.n = min(bar.total, seconds) if bar.total else seconds
                    bar.refresh()
            elif line == "progress=end":
                if bar.total:
                    bar.n = min(bar.total, offset + (total or 0))
                    bar.refresh()
            elif (
                line
                and not line.startswith(_PROGRESS_PREFIXES)
                and not line.startswith("stream_")
            ):
                errors.append(line)
    finally:
        reader.join()
        if owns_bar:
            bar.close()

    returncode = proc.wait()
    if returncode != 0:
        message = "\n".join(errors).strip()
        raise RuntimeError(f"{cmd[0]} failed: {message or returncode}")
    return output[0] if output else b""


def _media_duration(path: str | Path) -> float:
    key = str(path)
    if key in _DURATION_CACHE:
        return _DURATION_CACHE[key]
    out = _run([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", key,
    ])
    duration = float(out.decode().strip() or 0.0)
    _DURATION_CACHE[key] = duration
    return duration


def _audio_duration(path: str | Path) -> float | None:
    key = str(path)
    if key in _AUDIO_DURATION_CACHE:
        return _AUDIO_DURATION_CACHE[key]
    try:
        out = _run([
            "ffprobe", "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=duration",
            "-of", "default=nw=1:nk=1", key,
        ])
    except RuntimeError:
        _AUDIO_DURATION_CACHE[key] = None
        return None
    text = out.decode().strip()
    if not text or text == "N/A":
        _AUDIO_DURATION_CACHE[key] = None
        return None
    try:
        duration = float(text)
    except ValueError:
        _AUDIO_DURATION_CACHE[key] = None
        return None
    _AUDIO_DURATION_CACHE[key] = duration
    return duration


# ---------------------------------------------------------------------------
# Audio fingerprint matching
# ---------------------------------------------------------------------------

def _with_progress(cmd: list[str]) -> list[str]:
    """Insert ffmpeg's progress reporting flags after the binary name."""
    return cmd[:1] + ["-nostats", "-progress", "pipe:2"] + cmd[1:]


def _fingerprint_window(path: str | Path) -> float:
    """Seconds of audio that fingerprinting actually reads."""
    audio = _audio_duration(path) or _media_duration(path)
    if not audio or audio <= 0:
        return INTRO_FINGERPRINT_WINDOW
    return min(audio, INTRO_FINGERPRINT_WINDOW)


def _fingerprint_cache_enabled() -> bool:
    value = os.environ.get("MP4IFY_CHAPTER_CACHE", "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def _fingerprint_cache_dir() -> Path:
    root = os.environ.get("XDG_CACHE_HOME")
    base = Path(root) if root else Path.home() / ".cache"
    return base / "mp4ify" / "chapters"


def _fingerprint_cache_key(path: str | Path) -> str | None:
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    payload = "\0".join((
        FINGERPRINT_CACHE_VERSION,
        str(Path(path).resolve()),
        str(stat.st_mtime_ns),
        str(stat.st_size),
        str(INTRO_FINGERPRINT_WINDOW),
    ))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _load_cached_fingerprints(path: str | Path) -> np.ndarray | None:
    """Return fingerprints from memory or the on-disk cache, if usable."""
    key = _fingerprint_cache_key(path)
    if key is None:
        return None
    cached = _FP_CACHE.get(key)
    if cached is not None:
        return cached
    if not _fingerprint_cache_enabled():
        return None
    target = _fingerprint_cache_dir() / f"{key}.npy"
    try:
        values = np.load(target, allow_pickle=False)
    except (OSError, ValueError, EOFError):
        return None
    if (
        values.ndim != 1
        or values.dtype != np.uint32
        or values.size < 16
    ):
        return None
    values = values.copy()
    _FP_CACHE[key] = values
    return values


def _store_fingerprints(path: str | Path, values: np.ndarray) -> None:
    key = _fingerprint_cache_key(path)
    if key is None:
        return
    _FP_CACHE[key] = values
    # An empty result usually means the decode failed; do not persist it and
    # risk poisoning later runs.
    if values.size == 0 or not _fingerprint_cache_enabled():
        return
    target = _fingerprint_cache_dir() / f"{key}.npy"
    temporary = target.with_name(f"{key}.{os.getpid()}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(temporary, "wb") as handle:
            np.save(handle, values, allow_pickle=False)
        os.replace(temporary, target)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass


def fingerprint_audio(
    path: str | Path,
    progress: bool = False,
    bar=None,
    offset: float = 0.0,
) -> np.ndarray:
    """Return the Chromaprint fingerprints of the first audio stream.

    Only the opening ``INTRO_FINGERPRINT_WINDOW`` seconds are decoded: the
    title sequence cannot appear later, and reading the rest of a 4K episode
    costs most of the detection time.  Results are cached in memory and under
    ``~/.cache/mp4ify/chapters`` so the other episodes of a season are free on
    later runs.
    """
    cached = _load_cached_fingerprints(path)
    if cached is not None:
        return cached

    key = str(path)
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-i", key,
        "-map", "0:a:0",
        "-ac", "2",
        "-t", str(INTRO_FINGERPRINT_WINDOW),
        "-f", "chromaprint", "-fp_format", "raw", "-",
    ]
    try:
        if progress and tqdm is not None:
            raw = _run_progress(
                _with_progress(cmd),
                _fingerprint_window(key),
                f"Audio {Path(key).stem[:32]}",
                bar=bar,
                offset=offset,
            )
        else:
            raw = _run(cmd)
    except RuntimeError:
        raw = b""
    fingerprints = np.frombuffer(raw, dtype="<u4").copy()
    _store_fingerprints(path, fingerprints)
    return fingerprints


def _fingerprint_rate(path: str | Path, count: int) -> float:
    if count <= 0:
        return FINGERPRINT_FALLBACK_RATE
    audio = _audio_duration(path)
    if audio and audio > 1:
        rate = count / min(audio, INTRO_FINGERPRINT_WINDOW)
        # Sanity-check against the known Chromaprint cadence.
        if 4.0 <= rate <= 16.0:
            return rate
    return FINGERPRINT_FALLBACK_RATE


def _popcount(values: np.ndarray) -> np.ndarray:
    raw = np.ascontiguousarray(values, dtype="<u4").tobytes()
    bits = np.frombuffer(raw, dtype=np.uint8)
    return _POPCOUNT[bits].reshape(-1, 4).sum(axis=1)


def _informative(
    values: np.ndarray,
    min_unique: int = 8,
    max_dominant: float = 0.85,
) -> bool:
    """Reject runs whose fingerprints barely change.

    Digital silence (and other static audio) yields a single repeating
    fingerprint, which would otherwise match at any offset and be mistaken
    for a shared intro.  Real speech or music has plenty of distinct values.
    """
    if len(values) < 8:
        return False
    counts = np.unique(values, return_counts=True)[1]
    return len(counts) >= min_unique and counts.max() / len(values) <= max_dominant


def _static_mask(values: np.ndarray, min_frames: int) -> np.ndarray:
    """Mark frames that sit inside a run of identical fingerprints.

    Silence (or any static audio) repeats one value, so these stretches are
    trimmed from the ends of a matched run: the shared intro should not
    include a frozen lead-in or tail.
    """
    count = len(values)
    mask = np.zeros(count, dtype=bool)
    run_start = 0
    for index in range(1, count + 1):
        if index == count or values[index] != values[run_start]:
            if index - run_start >= min_frames:
                mask[run_start:index] = True
            run_start = index
    return mask


def shared_runs(
    a: np.ndarray,
    b: np.ndarray,
    rate: float,
    threshold: int = 3,
    min_seconds: float = INTRO_MIN_SECONDS,
    max_deltas: int = 12,
    max_occurrences: int = 64,
) -> list[tuple[float, float]]:
    """Find audio intervals in ``a`` that also occur somewhere in ``b``.

    The returned intervals are in ``a``'s timeline (seconds).  We locate the
    likely offset from exact-value votes, then keep sustained runs where the
    aligned fingerprints are within ``threshold`` bits of each other.

    A value that repeats very often in ``b`` (silence is one constant value,
    for example) is ignored for the vote: it carries no positional
    information and would make the vote quadratic.
    """
    if len(a) < 16 or len(b) < 16:
        return []

    index: dict[int, list[int]] = {}
    for j, value in enumerate(b):
        positions = index.setdefault(int(value), [])
        if len(positions) <= max_occurrences:
            positions.append(j)
    index = {
        value: positions
        for value, positions in index.items()
        if len(positions) <= max_occurrences
    }

    votes: dict[int, int] = {}
    for i, value in enumerate(a):
        for j in index.get(int(value), ()):
            delta = j - i
            votes[delta] = votes.get(delta, 0) + 1
    if not votes:
        return []

    window = max(1, int(round(rate)))  # ~one second
    min_frames = max(4, int(round(min_seconds * rate)))
    static_a = _static_mask(a, max(2, window))
    runs: list[tuple[float, float]] = []

    for delta, _votes in sorted(votes.items(), key=lambda kv: -kv[1])[:max_deltas]:
        start = max(0, -delta)
        stop = min(len(a), len(b) - delta)
        if stop - start < min_frames:
            continue
        distance = _popcount(a[start:stop] ^ b[start + delta:stop + delta])
        match = (distance <= threshold).astype(np.float64)
        density = np.convolve(match, np.ones(window) / window, mode="same")

        run_start = None

        def add_run(begin: int, stop_index: int) -> None:
            absolute_begin = start + begin
            absolute_stop = start + stop_index
            while absolute_begin < absolute_stop and static_a[absolute_begin]:
                absolute_begin += 1
            while absolute_stop > absolute_begin and static_a[absolute_stop - 1]:
                absolute_stop -= 1
            if absolute_stop - absolute_begin < min_frames:
                return
            if not _informative(a[absolute_begin:absolute_stop]):
                return
            runs.append((
                absolute_begin / rate,
                absolute_stop / rate,
            ))

        for idx, value in enumerate(density):
            if value >= 0.55 and run_start is None:
                run_start = idx
            elif value < 0.55 and run_start is not None:
                add_run(run_start, idx)
                run_start = None
        if run_start is not None:
            add_run(run_start, len(density))

    runs.sort()
    merged: list[list[float]] = []
    for start, end in runs:
        if merged and start <= merged[-1][1] + 0.5:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(round(start, 3), round(end, 3)) for start, end in merged]


def consensus_intro(
    runs_per_sibling: list[list[tuple[float, float]]],
    duration: float,
    min_support: int | None = None,
    pad: float = INTRO_PAD,
) -> tuple[float, float] | None:
    """Pick the interval supported by the most sibling episodes."""
    limit = min(INTRO_SEARCH_LIMIT, duration * 0.5)
    candidates: list[tuple[float, float, int]] = []
    for sibling_index, runs in enumerate(runs_per_sibling):
        for start, end in runs:
            if end <= limit and end - start >= INTRO_MIN_SECONDS:
                candidates.append((start, end, sibling_index))
    if not candidates:
        return None

    candidates.sort()
    clusters: list[dict] = []
    for start, end, sibling_index in candidates:
        if clusters and start <= clusters[-1]["max_start"] + 8.0:
            cluster = clusters[-1]
            cluster["runs"].append((start, end, sibling_index))
            cluster["max_start"] = max(cluster["max_start"], start)
        else:
            clusters.append({
                "runs": [(start, end, sibling_index)],
                "max_start": start,
            })

    best_key = None
    best_cluster = None
    for cluster in clusters:
        support = len({run[2] for run in cluster["runs"]})
        total = sum(run[1] - run[0] for run in cluster["runs"])
        key = (support, total)
        if best_key is None or key > best_key:
            best_key = key
            best_cluster = cluster
    if best_cluster is None or best_key is None:
        return None

    support = best_key[0]
    required = min_support
    if required is None:
        required = min(2, len(runs_per_sibling))
    if support < required:
        return None

    starts = np.array([run[0] for run in best_cluster["runs"]])
    ends = np.array([run[1] for run in best_cluster["runs"]])
    start = float(np.median(starts)) - pad
    end = float(np.median(ends)) + pad
    start = max(0.0, start)
    end = min(duration, end)
    if end - start < INTRO_MIN_SECONDS:
        return None
    return (round(start, 3), round(end, 3))


_EPISODE_PATTERN = re.compile(r"S(\d{1,2})E(\d{1,3})", re.IGNORECASE)


def _episode_number(path: str | Path) -> int | None:
    match = _EPISODE_PATTERN.search(Path(path).name)
    if not match:
        return None
    return int(match.group(2))


def _nearest_siblings(
    current: str | Path,
    siblings: list[str | Path],
    limit: int = MAX_INTRO_SIBLINGS,
) -> list[str | Path]:
    """Pick the episodes closest to ``current``; intros rarely vary."""
    if limit <= 0 or len(siblings) <= limit:
        return list(siblings)
    current_episode = _episode_number(current)
    if current_episode is None:
        return list(siblings)[:limit]

    def sort_key(indexed: tuple[int, str | Path]):
        index, item = indexed
        episode = _episode_number(item)
        if episode is None:
            return (1, index, index)
        return (0, abs(episode - current_episode), index)

    return [item for _, item in sorted(enumerate(siblings), key=sort_key)[:limit]]


def detect_intro(
    current: str | Path,
    siblings: list[str | Path],
    duration: float,
    progress: bool = False,
) -> tuple[float, float] | None:
    if not siblings:
        return None

    selected = _nearest_siblings(current, siblings)
    files: list[Path] = []
    seen: set[Path] = set()
    for item in [current, *selected]:
        resolved = Path(item).resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        files.append(resolved)

    # One shared bar for the whole season.  Files already in the cache do no
    # work, so only count the ones that actually need decoding.
    bar = None
    pending: set[Path] = set()
    if progress and tqdm is not None:
        pending = {
            item for item in files
            if _load_cached_fingerprints(item) is None
        }
        if pending:
            total = sum(_fingerprint_window(item) for item in pending)
            bar = tqdm(
                total=int(total) if total > 0 else None,
                desc=f"Chapter audio ({len(pending)} ep)",
                unit="s",
                leave=False,
                dynamic_ncols=True,
            )

    fingerprints: dict[Path, np.ndarray] = {}
    offset = 0.0
    try:
        for item in files:
            is_pending = item in pending
            fingerprints[item] = fingerprint_audio(
                item,
                progress=bar is not None and is_pending,
                bar=bar,
                offset=offset,
            )
            if is_pending:
                offset += _fingerprint_window(item)
    finally:
        if bar is not None:
            bar.close()

    current_fp = fingerprints.get(Path(current).resolve())
    if current_fp is None or len(current_fp) < 16:
        return None
    rate = _fingerprint_rate(current, len(current_fp))

    runs_per_sibling = []
    for sibling in selected:
        sibling_fp = fingerprints.get(Path(sibling).resolve())
        if sibling_fp is None or len(sibling_fp) < 16:
            continue
        runs_per_sibling.append(shared_runs(current_fp, sibling_fp, rate))
    return consensus_intro(runs_per_sibling, duration)


# ---------------------------------------------------------------------------
# Frame statistics
# ---------------------------------------------------------------------------

def _keyframe_stats(
    path: str | Path,
    start: float,
    end: float,
    width: int = 320,
    height: int = 180,
    progress: bool = False,
    desc: str = "Analysing credits",
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Return (times, black_fraction, mean_luma, colourfulness) for keyframes."""
    interval = f"{start}%{end}"
    probe = _run([
        "ffprobe", "-v", "error",
        "-select_streams", "v:0", "-skip_frame", "nokey",
        "-read_intervals", interval,
        "-show_frames", "-show_entries", "frame=pts_time",
        "-of", "json", str(path),
    ])
    frames_meta = json.loads(probe.decode() or "{}").get("frames", [])
    times = np.array(
        [float(item["pts_time"]) for item in frames_meta if "pts_time" in item]
    )

    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-skip_frame", "nokey",
        "-ss", f"{start}", "-t", f"{max(0.001, end - start)}",
        "-i", str(path),
        "-map", "0:v:0",
        "-vf", f"scale={width}:{height},format=rgb24",
        "-vsync", "0", "-f", "rawvideo", "-",
    ]
    if progress and tqdm is not None:
        raw = _run_progress(_with_progress(cmd), end - start, desc)
    else:
        raw = _run(cmd)
    pixels = np.frombuffer(raw, dtype=np.uint8)
    frame_size = width * height * 3
    count = min(len(times), len(pixels) // frame_size)
    if count == 0:
        empty = np.zeros(0)
        return empty, empty, empty, empty
    frames = pixels[: count * frame_size].reshape(count, height, width, 3)
    frames = frames.astype(np.float32) / 255.0

    luma = frames.mean(axis=3)
    black = (luma < 0.08).mean(axis=(1, 2))
    mean = luma.mean(axis=(1, 2))
    colour = (frames.max(axis=3) - frames.min(axis=3)).mean(axis=(1, 2))
    return times[:count], black, mean, colour


def credits_from_stats(
    times: np.ndarray,
    black: np.ndarray,
    mean: np.ndarray,
    colour: np.ndarray,
    duration: float,
) -> dict[str, float | None]:
    """Pure decision logic for end credits and mid-credits scenes."""
    count = len(times)
    if count < 3:
        return {"credits_start": None, "mid_credits": None}

    is_black = black >= BLACK_THRESHOLD

    # Cover of black frames in each suffix, ignoring the final logo card.
    suffix_black = np.zeros(count + 1)
    suffix_total = np.zeros(count + 1)
    for i in range(count - 1, -1, -1):
        suffix_black[i] = suffix_black[i + 1] + (1.0 if is_black[i] else 0.0)
        suffix_total[i] = suffix_total[i + 1] + 1.0

    credits_index = None
    for i in range(count):
        if duration - times[i] < CREDITS_MIN_SECONDS:
            continue
        # Ignore any bright end card sitting in the last 20 seconds.
        cutoff = np.searchsorted(times, max(times[i], duration - 20.0))
        effective_total = suffix_total[i] - (count - cutoff)
        effective_black = suffix_black[i] - (suffix_black[cutoff] if cutoff < count else 0.0)
        if effective_total <= 0:
            continue
        coverage = effective_black / effective_total
        if coverage >= 0.85 and is_black[i] and mean[i] < 0.10:
            credits_index = i
            break

    if credits_index is None:
        return {"credits_start": None, "mid_credits": None}

    credits_start = float(times[credits_index])

    mid_credits = None
    i = credits_index
    while i < count:
        if (not is_black[i]) and mean[i] > MID_CREDITS_LUMA and colour[i] > MID_CREDITS_COLOR:
            j = i + 1
            while (
                j < count
                and not is_black[j]
                and mean[j] > MID_CREDITS_LUMA
                and colour[j] > MID_CREDITS_COLOR
            ):
                j += 1
            scene_end = times[j - 1]
            long_enough = scene_end - times[i] >= MID_CREDITS_MIN_SECONDS
            black_before = times[i] - credits_start >= 8.0
            black_after = (
                j < count - 1
                and times[min(count - 1, j + 4)] - scene_end >= 8.0
            )
            if long_enough and black_before and black_after:
                mid_credits = float(times[i])
                break
            i = j
        else:
            i += 1

    return {"credits_start": credits_start, "mid_credits": mid_credits}


def _window_stats(
    path: str | Path,
    start: float,
    end: float,
    fps: float = 4.0,
    width: int = 320,
    height: int = 180,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Decode a short window at ``fps`` to pin down a boundary cheaply."""
    raw = _run([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-ss", f"{start}", "-t", f"{max(0.001, end - start)}",
        "-i", str(path),
        "-map", "0:v:0",
        "-vf", f"fps={fps},scale={width}:{height},format=rgb24",
        "-vsync", "0", "-f", "rawvideo", "-",
    ])
    pixels = np.frombuffer(raw, dtype=np.uint8)
    frame_size = width * height * 3
    count = len(pixels) // frame_size
    if count == 0:
        empty = np.zeros(0)
        return empty, empty, empty, empty
    frames = pixels[: count * frame_size].reshape(count, height, width, 3)
    frames = frames.astype(np.float32) / 255.0
    times = start + np.arange(count, dtype=np.float64) / fps
    luma = frames.mean(axis=3)
    black = (luma < 0.08).mean(axis=(1, 2))
    mean = luma.mean(axis=(1, 2))
    colour = (frames.max(axis=3) - frames.min(axis=3)).mean(axis=(1, 2))
    return times, black, mean, colour


def _refine_credits_start(
    path: str | Path,
    previous: float,
    coarse: float,
) -> float:
    """Narrow a coarse keyframe boundary down to ~half a second."""
    start = max(0.0, previous - 1.0)
    end = coarse + 3.0
    try:
        times, black, _mean, _colour = _window_stats(path, start, end, fps=4.0)
    except RuntimeError:
        return coarse
    if len(times) < 2:
        return coarse
    for i, value in enumerate(black):
        if value < BLACK_THRESHOLD:
            continue
        # Require the next second or two to stay black.
        tail = black[i: min(len(black), i + 8)]
        if tail.mean() >= 0.7:
            return float(times[i])
    return coarse


def detect_credits(
    path: str | Path,
    duration: float,
    progress: bool = False,
) -> dict[str, float | None]:
    tail = min(
        CREDITS_TAIL_MAX,
        max(CREDITS_TAIL_MIN, duration * CREDITS_TAIL_FRACTION),
    )
    start = max(0.0, duration - tail)
    try:
        times, black, mean, colour = _keyframe_stats(
            path, start, duration, progress=progress
        )
    except RuntimeError:
        return {"credits_start": None, "mid_credits": None}
    result = credits_from_stats(times, black, mean, colour, duration)

    credits_start = result["credits_start"]
    if credits_start is not None:
        prior = start
        for value in times:
            if value >= credits_start:
                break
            prior = float(value)
        if credits_start - prior > 1.5:
            refined = _refine_credits_start(path, prior, credits_start)
            result["credits_start"] = refined
    return result


# ---------------------------------------------------------------------------
# Recap detection
# ---------------------------------------------------------------------------

def _parse_srt(text: str) -> list[tuple[float, float, str]]:
    cues: list[tuple[float, float, str]] = []
    pattern = re.compile(
        r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*"
        r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})"
    )
    blocks = re.split(r"\n\s*\n", text.replace("\r\n", "\n").strip())
    for block in blocks:
        lines = block.splitlines()
        match = None
        match_index = None
        for index, line in enumerate(lines):
            match = pattern.search(line)
            if match:
                match_index = index
                break
        if not match or match_index is None:
            continue
        g = [int(part) for part in match.groups()]
        start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / (10 ** len(match.group(4)))
        end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / (10 ** len(match.group(8)))
        body = " ".join(lines[match_index + 1:])
        body = re.sub(r"<[^>]+>", "", body)
        body = re.sub(r"\{\\[^}]*\}", "", body)
        cues.append((start, end, body.strip()))
    cues.sort()
    return cues


def extract_subtitle_cues(
    path: str | Path,
    stream_index: int,
) -> list[tuple[float, float, str]]:
    with tempfile.TemporaryDirectory(prefix="chapters-") as tmp:
        target = Path(tmp) / "sub.srt"
        try:
            _run([
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-i", str(path),
                "-map", f"0:{stream_index}",
                # The recap scan only looks at the opening minutes; there is
                # no reason to convert the whole subtitle track.
                "-t", str(RECAP_WINDOW),
                "-c:s", "srt", "-f", "srt", str(target),
            ])
        except RuntimeError:
            return []
        if not target.exists():
            return []
        try:
            return _parse_srt(target.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return []


def detect_recap(
    cues: list[tuple[float, float, str]],
    duration: float,
    intro_start: float | None = None,
) -> tuple[float, float] | None:
    if not cues:
        return None
    window = min(RECAP_WINDOW, duration * 0.25)

    phrase_index = None
    for index, (start, _end, text) in enumerate(cues):
        if start > window:
            break
        lowered = text.lower()
        if any(pattern in lowered for pattern in RECAP_PATTERNS):
            phrase_index = index
            break
    if phrase_index is None:
        return None

    start = max(0.0, cues[phrase_index][0] - 1.0)
    end = cues[phrase_index][1]
    index = phrase_index + 1
    while index < len(cues):
        if cues[index][0] > window:
            break
        if cues[index][0] - end > 6.0:
            break
        end = max(end, cues[index][1])
        index += 1
    end = min(end, window)

    if intro_start is not None and start < intro_start < end:
        end = intro_start

    if end - start < 6.0:
        return None
    return (round(start, 3), round(min(end, duration), 3))


# ---------------------------------------------------------------------------
# Chapter assembly
# ---------------------------------------------------------------------------

def build_chapters(
    duration: float,
    intro: tuple[float, float] | None = None,
    recap: tuple[float, float] | None = None,
    credits_start: float | None = None,
    mid_credits: float | None = None,
    is_episode: bool = True,
) -> list[dict[str, float | str]]:
    """Turn detected markers into contiguous, non-overlapping chapters."""
    if duration <= 0:
        return []

    filler = "Episode" if is_episode else "Feature"

    intro = _clean_interval(intro, duration, INTRO_MIN_SECONDS)
    recap = _clean_interval(recap, duration, 6.0)
    if recap and intro and recap[1] > intro[0]:
        recap = (recap[0], intro[0])
        if recap[1] - recap[0] < 6.0:
            recap = None
    if recap and recap[0] <= 5.0:
        # A recap normally opens the episode; avoid a two-second stub chapter.
        recap = (0.0, recap[1])

    events: list[tuple[float, str]] = []
    if recap:
        events.append((recap[0], "Recap"))
        events.append((recap[1], filler))
    if intro:
        events.append((intro[0], "Intro"))
        events.append((intro[1], filler))
    if credits_start is not None and 0.0 < credits_start < duration:
        events.append((credits_start, "End Credits"))
    if (
        mid_credits is not None
        and credits_start is not None
        and credits_start < mid_credits < duration
    ):
        events.append((mid_credits, "Mid-Credits Scene"))

    events.sort(key=lambda item: item[0])
    deduped: list[tuple[float, str]] = []
    for time, label in events:
        if time <= 0.5:
            # A recap can start at zero; otherwise the synthetic opener wins.
            if label in ("Recap", "Intro"):
                deduped.append((0.0, label))
            continue
        if time >= duration - 0.5:
            continue
        if deduped and time - deduped[-1][0] < 3.0:
            # Keep the more specific label when two markers collide.
            if _CHAPTER_PRIORITY.get(label, 0) > _CHAPTER_PRIORITY.get(deduped[-1][1], 0):
                deduped[-1] = (deduped[-1][0], label)
            continue
        deduped.append((float(time), label))

    if deduped and deduped[0][0] > 0.5:
        deduped.insert(0, (0.0, "Opening"))

    chapters: list[dict[str, float | str]] = []
    for index, (time, label) in enumerate(deduped):
        end = deduped[index + 1][0] if index + 1 < len(deduped) else duration
        if end - time < 0.5:
            continue
        chapters.append({
            "start": round(time, 3),
            "end": round(end, 3),
            "title": label,
        })
    return chapters


def _clean_interval(
    interval: tuple[float, float] | None,
    duration: float,
    minimum: float,
) -> tuple[float, float] | None:
    if not interval:
        return None
    start, end = interval
    start = max(0.0, float(start))
    end = min(duration, float(end))
    if end - start < minimum:
        return None
    return (start, end)


def write_ffmetadata(chapters: list[dict[str, float | str]], path: str | Path) -> Path:
    """Write chapters in ffmpeg's ``ffmetadata`` format."""
    target = Path(path)
    lines = [";FFMETADATA1"]
    for chapter in chapters:
        start_ms = int(round(float(chapter["start"]) * 1000))
        end_ms = int(round(float(chapter["end"]) * 1000))
        if end_ms <= start_ms:
            continue
        lines.extend([
            "[CHAPTER]",
            "TIMEBASE=1/1000",
            f"START={start_ms}",
            f"END={end_ms}",
            f"title={_escape_metadata(str(chapter['title']))}",
        ])
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def _escape_metadata(value: str) -> str:
    value = value.replace("\\", "\\\\")
    value = value.replace("\n", "\\n")
    for character in ("=", ";", "#"):
        value = value.replace(character, "\\" + character)
    return value


# ---------------------------------------------------------------------------
# Sibling discovery and top-level entry point
# ---------------------------------------------------------------------------

def _normalise(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def find_siblings(
    current: str | Path,
    directories: list[str | Path],
    season: int,
    show_name: str | None = None,
) -> list[Path]:
    current_path = Path(current).resolve()
    pattern = re.compile(rf"S{season:02d}E\d{{1,3}}", re.IGNORECASE)
    wanted_show = _normalise(show_name) if show_name else None
    found: list[Path] = []
    seen: set[Path] = {current_path}
    for directory in directories:
        directory = Path(directory)
        if not directory.is_dir():
            continue
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_file() or entry.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            resolved = entry.resolve()
            if resolved in seen:
                continue
            if not pattern.search(entry.name):
                continue
            if wanted_show and wanted_show not in _normalise(entry.name):
                continue
            seen.add(resolved)
            found.append(resolved)
    return found


def detect_for_file(
    path: str | Path,
    duration: float,
    siblings: list[str | Path] | None = None,
    subtitle_index: int | None = None,
    is_episode: bool = True,
    progress: bool | None = None,
) -> list[dict[str, float | str]]:
    """Detect chapters for one file.  Never raises for missing signals."""
    if progress is None:
        progress = tqdm is not None and sys.stderr.isatty()

    intro = None
    if is_episode and siblings:
        try:
            intro = detect_intro(path, siblings, duration, progress=progress)
        except Exception:
            intro = None

    recap = None
    if is_episode and subtitle_index is not None:
        try:
            cues = extract_subtitle_cues(path, subtitle_index)
            recap = detect_recap(cues, duration, intro[0] if intro else None)
        except Exception:
            recap = None

    credits: dict[str, float | None] = {"credits_start": None, "mid_credits": None}
    try:
        credits = detect_credits(path, duration, progress=progress)
    except Exception:
        pass

    return build_chapters(
        duration,
        intro=intro,
        recap=recap,
        credits_start=credits.get("credits_start"),
        mid_credits=credits.get("mid_credits"),
        is_episode=is_episode,
    )


def describe(chapters: list[dict[str, float | str]]) -> str:
    if not chapters:
        return "no chapters detected"
    parts = []
    for chapter in chapters:
        parts.append(
            f"{format_time(float(chapter['start']))}-"
            f"{format_time(float(chapter['end']))} {chapter['title']}"
        )
    return "; ".join(parts)


def format_time(seconds: float) -> str:
    minutes, remainder = divmod(max(0, int(round(seconds))), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{remainder:02d}"
    return f"{minutes}:{remainder:02d}"


if __name__ == "__main__":  # pragma: no cover - manual debugging helper
    import argparse

    parser = argparse.ArgumentParser(description="Preview chapter detection")
    parser.add_argument("file")
    parser.add_argument("siblings", nargs="*")
    parser.add_argument("--subtitle-index", type=int, default=None)
    parser.add_argument("--film", action="store_true")
    args = parser.parse_args()

    duration = _media_duration(args.file)
    chapters = detect_for_file(
        args.file,
        duration,
        siblings=args.siblings,
        subtitle_index=args.subtitle_index,
        is_episode=not args.film,
    )
    print(f"duration {format_time(duration)}")
    print(describe(chapters))
