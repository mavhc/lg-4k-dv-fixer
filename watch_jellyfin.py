#!/usr/bin/env python3
"""Watch Jellyfin and remux the next episode once one is marked played.

The reason for this tool is disk space: converting a whole season up front can
need more room than the downloads volume has.  Instead it waits until Jellyfin
reports an episode as played, then runs ``mp4ify.py`` for the next episode in
the same source folder, reusing the options that were used last time for that
show (learned from shell history).

Typical setup::

    ./watch_jellyfin.py --init-config
    # paste an API key into ~/.config/mp4ify-watcher.json
    ./watch_jellyfin.py --test-connection
    ./watch_jellyfin.py --show-learned
    ./watch_jellyfin.py --once --dry-run
    ./watch_jellyfin.py --install-service

The first run seeds the state file with everything Jellyfin already considers
played, so installing the watcher does not immediately start converting shows
watched months ago.  Use ``--include-existing`` for a one-off catch-up.
"""

from __future__ import annotations

import argparse
import difflib
import fcntl
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = Path.home() / ".config" / "mp4ify-watcher.json"
DEFAULT_STATE_PATH = (
    Path.home() / ".local" / "state" / "mp4ify-watcher" / "state.json"
)
DEFAULT_LOG_PATH = (
    Path.home() / ".local" / "state" / "mp4ify-watcher" / "watcher.log"
)
DEFAULT_LOCK_PATH = (
    Path.home() / ".local" / "state" / "mp4ify-watcher" / "watcher.lock"
)
SERVICE_NAME = "mp4ify-watcher.service"

VIDEO_EXTENSIONS = {
    ".mkv",
    ".mp4",
    ".m4v",
    ".ts",
    ".m2ts",
    ".avi",
    ".mov",
    ".webm",
}

# Jellyfin exposes HDR information on the video stream.  These are the
# transfer functions used by HDR10/HLG, plus the primaries used by UHD HDR.
HDR_COLOR_TRANSFERS = {"smpte2084", "arib-std-b67", "smpte428"}
HDR_COLOR_PRIMARIES = {"bt2020"}

# Config keys that are only read at startup.  Everything else can be applied
# to a running watcher when the config file changes on disk.
RESTART_ONLY_CONFIG_KEYS = ("state_file", "log_file")

# Flags that may be learned from history and passed straight through to
# mp4ify.py.  Interactive, destructive and preview-only flags are deliberately
# excluded: unattended conversion must never prompt, delete a source or skip
# its own disk-space check.
LEARNED_BOOLEAN_FLAGS = {
    "--no-subs",
    "--all-subs",
    "--keep-chapters",
    "--remove-chapters",
    "--detect-chapters",
    "--replace-chapters",
    "--remove-hdr10plus",
    "--remove-hdr10plus-metadata",
    "--dv-at-cuts",
    "--dv-crop",
    "--flat",
    "--english-audio-only",
    "--only-english-audio",
    "--remove-other-audio",
}
LEARNED_VALUE_FLAGS = {
    "--subs-langs",
    "--audio-track",
}
SHELL_META = {"&&", "||", ";", "|", ">", ">>", "<", "2>", "2>&1"}

# Used to drop tqdm progress redraws from mp4ify's output before logging it.
PROGRESS_RE = re.compile(r"\d+%\|")

EPISODE_RE = re.compile(
    r"(?i)(?<![a-z0-9])s(\d{1,2})[ ._-]?e(\d{1,3})(?!\d)"
)
SEASON_RE = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,2})(?!\d)")
SEASON_WORD_RE = re.compile(r"(?i)\bseason[ ._-]*(\d{1,2})\b")

LOGGER = logging.getLogger("mp4ify-watcher")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def utc_now() -> float:
    """Return the current time as epoch seconds."""
    return datetime.now(timezone.utc).timestamp()


def parse_jellyfin_timestamp(value: object) -> datetime | None:
    """Parse Jellyfin's ISO date, including 7-digit fractional seconds."""
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def expand_path(value: str | Path) -> Path:
    return Path(os.path.expanduser(str(value)))


def file_signature(path: str | Path) -> tuple[int, int] | None:
    """Return ``(mtime_ns, size)`` so config edits are noticed.

    Size is included because a quick rewrite can land within the same
    filesystem timestamp tick on some editors.
    """
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def parse_episode(name: str) -> tuple[int, int] | None:
    """Return ``(season, episode)`` from ``Show.S01E02.mkv`` style names."""
    match = EPISODE_RE.search(name)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def parse_season(name: str) -> int | None:
    """Return the season number from ``S03`` or ``Season 3`` style names."""
    match = SEASON_RE.search(name)
    if match:
        return int(match.group(1))
    match = SEASON_WORD_RE.search(name)
    if match:
        return int(match.group(1))
    return None


def normalize_show_name(text: str) -> str:
    """Normalise a series name for fuzzy cross-source matching.

    Apostrophes are removed rather than turned into spaces, so
    ``The Handmaid's Tale`` and ``The.Handmaids.Tale`` share a key.
    """
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    text = text.replace("'", "")
    text = re.sub(r"[^A-Za-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def strip_show_suffix(text: str) -> str:
    """Drop the SxxExx / Sxx / Season N marker and everything after it."""
    head = text
    match = EPISODE_RE.search(head)
    if match:
        return head[: match.start()]
    match = SEASON_RE.search(head)
    if match:
        return head[: match.start()]
    match = SEASON_WORD_RE.search(head)
    if match:
        return head[: match.start()]
    return head


def show_key_from_path(path: str | Path) -> str:
    """Derive a normalised series key from a filename or folder name."""
    path = Path(path)
    name = path.name
    if path.suffix.lower() in VIDEO_EXTENSIONS:
        name = path.stem
    key = normalize_show_name(strip_show_suffix(name))
    if key:
        return key
    return normalize_show_name(path.parent.name)


def folder_key(name: str) -> str:
    """Match the folder comparison used by mp4ify.find_or_create_show_dir."""
    return re.sub(r"[._\s]+", "", name).lower()


def free_gb(path: str | Path) -> float:
    target = Path(path)
    while not target.exists() and target != target.parent:
        target = target.parent
    try:
        return shutil.disk_usage(target).free / (1024**3)
    except OSError:
        return 0.0


# ---------------------------------------------------------------------------
# Learning from shell history
# ---------------------------------------------------------------------------


@dataclass
class ShowProfile:
    show_key: str
    args: list[str] = field(default_factory=list)
    base_path: str | None = None
    source_dirs: dict[int, str] = field(default_factory=dict)
    aliases: set[str] = field(default_factory=set)
    last_seen: int = -1
    example: str = ""

    def describe(self) -> str:
        dirs = ", ".join(
            f"S{season:02d}={path}" for season, path in sorted(self.source_dirs.items())
        )
        return (
            f"{self.show_key}: args={self.args or ['<defaults>']} "
            f"base={self.base_path or '<none>'} dirs={dirs or '<none>'}"
        )


def read_history_lines(paths: list[str]) -> list[str]:
    """Read bash and zsh history, joining backslash continuations."""
    lines: list[str] = []
    for spec in paths:
        history = expand_path(spec)
        if not history.is_file():
            continue
        try:
            text = history.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        pending = ""
        for raw in text.splitlines():
            line = raw.strip()
            if line.startswith(": ") and ";" in line:
                # zsh extended history: ": 1234567890:0;command"
                line = line.split(";", 1)[1]
            if line.startswith("#") and line[1:].isdigit():
                # bash timestamp entry
                continue
            if pending:
                line = pending + line
                pending = ""
            if line.endswith("\\"):
                pending = line[:-1] + " "
                continue
            if line:
                lines.append(line)
    return lines


def command_tokens(line: str) -> list[str] | None:
    """Return the arguments after ``mp4ify.py`` in a history line."""
    try:
        tokens = shlex.split(line, posix=True)
    except ValueError:
        return None
    for index, token in enumerate(tokens):
        if Path(token).name == "mp4ify.py":
            return tokens[index + 1 :]
    return None


def parse_command_tokens(tokens: list[str]) -> dict:
    """Extract the safe subset of mp4ify options from a command line."""
    result: dict = {
        "args": [],
        "base": None,
        "inputs": [],
        "interactive_audio": False,
    }
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in SHELL_META:
            break
        if token in {
            "-d",
            "--delete-source",
            "--delete-original",
            "--delete-originals",
            "-n",
            "--dry-run",
            "--skip-space-check",
        }:
            index += 1
            continue
        if token in {"-a", "--select-audio", "--choose-audio"}:
            result["interactive_audio"] = True
            index += 1
            continue
        if token.startswith("--input="):
            result["inputs"].append(token.split("=", 1)[1])
            index += 1
            continue
        if token.startswith("--base-path="):
            result["base"] = token.split("=", 1)[1]
            index += 1
            continue
        if token in {"-i", "--input"}:
            index += 1
            while (
                index < len(tokens)
                and not tokens[index].startswith("-")
                and tokens[index] not in SHELL_META
            ):
                result["inputs"].append(tokens[index])
                index += 1
            continue
        if token in {"-l", "--list"}:
            index += 1
            while (
                index < len(tokens)
                and not tokens[index].startswith("-")
                and tokens[index] not in SHELL_META
            ):
                index += 1
            continue
        if token in {"-b", "--base-path"}:
            if index + 1 < len(tokens):
                result["base"] = tokens[index + 1]
                index += 2
            else:
                index += 1
            continue
        if token in {"-r", "--remove-previous"}:
            result["args"].append("-r")
            index += 1
            continue
        if token.startswith("--") and "=" in token:
            name, value = token.split("=", 1)
            if name in LEARNED_BOOLEAN_FLAGS:
                result["args"].append(name)
            elif name in LEARNED_VALUE_FLAGS:
                result["args"].extend([name, value])
            index += 1
            continue
        if token in LEARNED_BOOLEAN_FLAGS:
            result["args"].append(token)
            index += 1
            continue
        if token in LEARNED_VALUE_FLAGS:
            if index + 1 < len(tokens):
                result["args"].extend([token, tokens[index + 1]])
                index += 2
            else:
                index += 1
            continue
        index += 1
    return result


def learn_profiles(lines: list[str]) -> tuple[dict[str, ShowProfile], dict[str, str]]:
    """Build one profile per show; the most recent matching command wins."""
    profiles: dict[str, ShowProfile] = {}
    alias_index: dict[str, str] = {}
    for line_number, line in enumerate(lines):
        tokens = command_tokens(line)
        if not tokens:
            continue
        parsed = parse_command_tokens(tokens)
        inputs = [
            item
            for item in parsed["inputs"]
            if item
            and not item.startswith("-")
            and Path(item).suffix.lower() not in {".txt", ".list"}
        ]
        if not inputs:
            continue

        for raw_input in inputs:
            primary = expand_path(raw_input)
            key = show_key_from_path(primary)
            if not key:
                continue

            profile = profiles.setdefault(key, ShowProfile(show_key=key))
            profile.args = list(parsed["args"])
            if parsed["base"]:
                profile.base_path = str(expand_path(parsed["base"]))
            profile.last_seen = line_number
            profile.example = line

            episode = parse_episode(primary.name)
            parent = primary.parent
            if str(parent) not in {"", "."}:
                if episode:
                    profile.source_dirs[episode[0]] = str(parent)

            aliases = {key}
            parent_key = normalize_show_name(strip_show_suffix(parent.name))
            if parent.name and (
                parse_season(parent.name) is not None or key in parent_key
            ):
                aliases.add(parent_key)
            for alias in aliases:
                if alias:
                    profile.aliases.add(alias)
                    alias_index.setdefault(alias, key)
    return profiles, alias_index


def lookup_profile(
    profiles: dict[str, ShowProfile],
    alias_index: dict[str, str],
    series_name: str,
    played_path: str | None,
) -> ShowProfile | None:
    """Find the learned profile for a Jellyfin series."""
    candidates = []
    if series_name:
        candidates.append(normalize_show_name(series_name))
    if played_path:
        candidates.append(show_key_from_path(played_path))
    for candidate in candidates:
        if not candidate:
            continue
        if candidate in profiles:
            return profiles[candidate]
        if candidate in alias_index:
            return profiles[alias_index[candidate]]
    for candidate in candidates:
        if not candidate:
            continue
        pool = list(profiles) + list(alias_index)
        matches = difflib.get_close_matches(candidate, pool, n=1, cutoff=0.88)
        if matches:
            match = matches[0]
            return profiles.get(match) or profiles.get(alias_index.get(match, ""))
    return None


# ---------------------------------------------------------------------------
# Finding the next episode
# ---------------------------------------------------------------------------


def find_next_episode(
    source_dir: Path, season: int, episode: int
) -> Path | None:
    """Return the next episode file after ``episode`` in ``source_dir``."""
    if not source_dir.is_dir():
        return None
    best: tuple[int, str, Path] | None = None
    try:
        entries = list(source_dir.iterdir())
    except OSError:
        return None
    for item in entries:
        if not item.is_file() or item.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        parsed = parse_episode(item.name)
        if not parsed:
            continue
        item_season, item_episode = parsed
        if item_season != season or item_episode <= episode:
            continue
        candidate = (item_episode, item.name, item)
        if best is None or candidate[:2] < best[:2]:
            best = candidate
    return best[2] if best else None


def find_next_episode_in_show(
    source_dir: Path,
    show_key: str,
    season: int,
    episode: int,
) -> tuple[Path, int, int] | None:
    """Find the next episode, moving into a later season folder if needed."""
    direct = find_next_episode(source_dir, season, episode)
    if direct is not None:
        parsed = parse_episode(direct.name)
        if parsed:
            return direct, parsed[0], parsed[1]

    parent = source_dir.parent
    if not parent.is_dir():
        return None
    best: tuple[int, int, str, Path] | None = None
    try:
        entries = list(parent.iterdir())
    except OSError:
        return None
    for sibling in entries:
        if not sibling.is_dir() or sibling == source_dir:
            continue
        sibling_key = normalize_show_name(strip_show_suffix(sibling.name))
        if not (
            sibling_key == show_key
            or show_key in sibling_key
            or sibling_key in show_key
        ):
            continue
        sibling_season = parse_season(sibling.name)
        if sibling_season is None or sibling_season <= season:
            continue
        first = find_next_episode(sibling, sibling_season, -1)
        if first is None:
            continue
        parsed = parse_episode(first.name)
        if not parsed:
            continue
        candidate = (parsed[0], parsed[1], first.name, first)
        if best is None or candidate[:3] < best[:3]:
            best = candidate
    if best is None:
        return None
    return best[3], best[0], best[1]


def episode_output_exists(
    target_dir: Path, season: int, episode: int
) -> bool:
    """Return True when an MP4 for this episode already exists."""
    if not target_dir.is_dir():
        return False
    pattern = re.compile(rf"(?i)S0*{season}E0*{episode}(?!\d)")
    try:
        entries = list(target_dir.iterdir())
    except OSError:
        return False
    return any(
        item.is_file()
        and item.suffix.lower() == ".mp4"
        and pattern.search(item.name)
        for item in entries
    )


def output_exists(base_path: Path | None, show_name: str, season: int, episode: int) -> bool:
    """Check the library for an existing MP4, without walking all of it."""
    if base_path is None or not base_path.is_dir():
        return False
    wanted = folder_key(show_name)
    try:
        entries = list(base_path.iterdir())
    except OSError:
        return False
    for item in entries:
        if item.is_dir() and folder_key(item.name) == wanted:
            return episode_output_exists(item, season, episode)
    return False


def is_inside(path: Path, directory: Path | None) -> bool:
    if directory is None:
        return False
    try:
        path.resolve().relative_to(directory.resolve())
    except (OSError, ValueError):
        return False
    return True


# ---------------------------------------------------------------------------
# Jellyfin API
# ---------------------------------------------------------------------------


class JellyfinError(RuntimeError):
    pass


class JellyfinClient:
    def __init__(self, url: str, api_key: str, timeout: float = 20.0) -> None:
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _get(self, path: str, params: dict | None = None) -> dict:
        query = ""
        if params:
            query = "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(
            f"{self.url}{path}{query}",
            headers={
                "X-Emby-Token": self.api_key,
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:300]
            raise JellyfinError(
                f"Jellyfin returned HTTP {exc.code} for {path}: {body}"
            ) from exc
        except urllib.error.URLError as exc:
            raise JellyfinError(
                f"Cannot reach Jellyfin at {self.url}: {exc.reason}"
            ) from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise JellyfinError(f"Invalid Jellyfin response for {path}: {exc}") from exc

    def users(self) -> list[dict]:
        data = self._get("/Users")
        if not isinstance(data, list):
            raise JellyfinError("Jellyfin /Users did not return a list")
        return [
            user
            for user in data
            if not user.get("Policy", {}).get("IsDisabled")
        ]

    def played_episodes(self, user_id: str, limit: int = 100) -> list[dict]:
        data = self._get(
            f"/Users/{user_id}/Items",
            {
                "Recursive": "true",
                "IncludeItemTypes": "Episode",
                "Filters": "IsPlayed",
                "Fields": "Path,MediaStreams,Chapters",
                "EnableUserData": "true",
                "SortBy": "DatePlayed",
                "SortOrder": "Descending",
                "Limit": str(limit),
            },
        )
        return list(data.get("Items") or [])

    def sessions(self) -> list[dict]:
        """Return Jellyfin's active sessions, including playback state."""
        data = self._get("/Sessions")
        if not isinstance(data, list):
            raise JellyfinError("Jellyfin /Sessions did not return a list")
        return data


def item_episode(item: dict) -> tuple[int | None, int | None]:
    season = item.get("ParentIndexNumber")
    episode = item.get("IndexNumber")
    if season is None or episode is None:
        parsed = parse_episode(item.get("Path") or "")
        if parsed:
            return parsed
    try:
        return (
            int(season) if season is not None else None,
            int(episode) if episode is not None else None,
        )
    except (TypeError, ValueError):
        return None, None


def item_show_key(item: dict) -> str:
    series = item.get("SeriesName") or ""
    key = normalize_show_name(series)
    if key:
        return key
    return show_key_from_path(item.get("Path") or "")


def item_last_played(item: dict) -> str:
    """Return Jellyfin's per-user played timestamp as an ISO string."""
    user_data = item.get("UserData") or {}
    return str(user_data.get("LastPlayedDate") or "")


def item_is_hdr(item: dict) -> bool | None:
    """Best-effort HDR/Dolby Vision flag from Jellyfin's media streams.

    ``None`` means Jellyfin did not return enough information; callers should
    treat that as unknown rather than SDR, so a metadata hiccup never skips an
    HDR episode.
    """
    streams = item.get("MediaStreams") or []
    videos = [
        stream
        for stream in streams
        if str(stream.get("Type") or "").lower() == "video"
        and str(stream.get("Codec") or "").lower()
        not in {"mjpeg", "png", "bmp", "gif"}
    ]
    if not videos:
        return None

    for video in videos:
        video_range = str(video.get("VideoRange") or "").upper()
        range_type = str(video.get("VideoRangeType") or "").upper()
        transfer = str(video.get("ColorTransfer") or "").lower()
        primaries = str(video.get("ColorPrimaries") or "").lower()
        depth = video.get("BitDepth")
        if (
            video_range == "HDR"
            or "HDR" in range_type
            or "DOVI" in range_type
            or "DOLBY" in range_type
            or transfer in HDR_COLOR_TRANSFERS
        ):
            return True
        if (
            primaries in HDR_COLOR_PRIMARIES
            and isinstance(depth, int)
            and depth >= 10
        ):
            return True
    return False


def item_runtime_ticks(item: dict) -> int | None:
    """Return a positive runtime in Jellyfin ticks, if it is known."""
    value = item.get("RunTimeTicks")
    try:
        ticks = int(value)
    except (TypeError, ValueError):
        return None
    return ticks if ticks > 0 else None


def item_credits_start(item: dict) -> int | None:
    """Return the start of the credits chapter, in Jellyfin ticks.

    Jellyfin exposes chapter names from the MP4.  Both the detected
    ``End Credits`` marker and source chapters such as ``Credits`` are
    accepted.
    """
    for chapter in item.get("Chapters") or []:
        name = str(chapter.get("Name") or "").casefold()
        if "credit" not in name:
            continue
        try:
            start = int(chapter.get("StartPositionTicks"))
        except (TypeError, ValueError):
            continue
        if start > 0:
            return start
    return None


def item_stable_key(item: dict) -> str | None:
    season, episode = item_episode(item)
    show_key = item_show_key(item)
    if not show_key or season is None or episode is None:
        return None
    return episode_state_key(show_key, season, episode)


def session_episode_item(session: dict) -> dict | None:
    """Return the episode a Jellyfin session is currently playing."""
    item = session.get("NowPlayingItem") or {}
    if not isinstance(item, dict):
        return None
    item_type = str(item.get("Type") or "").lower()
    if item_type and item_type != "episode":
        return None
    season, episode = item_episode(item)
    if season is None or episode is None:
        return None
    return item


def session_position_ticks(session: dict) -> int | None:
    """Return the current playback position from a Jellyfin session."""
    play_state = session.get("PlayState") or {}
    value = play_state.get("PositionTicks")
    if value is None:
        item = session.get("NowPlayingItem") or {}
        user_data = item.get("UserData") or {}
        value = user_data.get("PlaybackPositionTicks")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def dedupe_items(items: list[dict]) -> list[dict]:
    seen: dict[str, dict] = {}
    for item in items:
        item_id = item.get("Id")
        if item_id and item_id not in seen:
            seen[item_id] = item
    return list(seen.values())


def episode_state_key(show_key: str, season: int, episode: int) -> str:
    """Stable identity that survives a Jellyfin library rescan (new Id)."""
    return f"{show_key}|{season}|{episode}"


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


class State:
    """Durable memory of what has been seen, converted and retried."""

    def __init__(self, path: Path) -> None:
        self.path = path
        data: dict = {}
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
        self.data = {
            "version": 1,
            "initialized": bool(data.get("initialized", False)),
            "seen": dict(data.get("seen") or {}),
            "seen_keys": dict(data.get("seen_keys") or {}),
            "converted": dict(data.get("converted") or {}),
            "attempts": dict(data.get("attempts") or {}),
            "deferred": dict(data.get("deferred") or {}),
            "playback": dict(data.get("playback") or {}),
            "last_playing": dict(data.get("last_playing") or {}),
            "last_stopped": dict(data.get("last_stopped") or {}),
        }

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(self.data, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(self.path)

    def is_seen(self, item_id: str) -> bool:
        return item_id in self.data["seen"]

    def is_seen_key(self, key: str) -> bool:
        return key in self.data["seen_keys"]

    def mark_seen(self, item_id: str, now: float | None = None) -> None:
        if item_id:
            self.data["seen"][item_id] = now or utc_now()

    def mark_seen_key(self, key: str, now: float | None = None) -> None:
        if key:
            self.data["seen_keys"][key] = now or utc_now()

    def mark_seen_many(self, item_ids: list[str], now: float | None = None) -> None:
        for item_id in item_ids:
            self.mark_seen(item_id, now)

    def mark_seen_keys(self, keys: list[str], now: float | None = None) -> None:
        for key in keys:
            self.mark_seen_key(key, now)

    def mark_converted(self, target: Path, now: float | None = None) -> None:
        timestamp = now or utc_now()
        self.data["converted"][str(target)] = timestamp
        self.data["attempts"].pop(str(target), None)

    def record_failure(self, target: Path, reason: str, now: float | None = None) -> None:
        key = str(target)
        previous = self.data["attempts"].get(key) or {}
        self.data["attempts"][key] = {
            "at": now or utc_now(),
            "count": int(previous.get("count", 0)) + 1,
            "ok": False,
            "reason": reason,
        }

    def should_retry(self, target: Path, now: float, retry_seconds: int) -> bool:
        record = self.data["attempts"].get(str(target))
        if not record:
            return True
        if record.get("ok"):
            return False
        return now - float(record.get("at", 0)) >= retry_seconds

    def defer(self, key: str, now: float | None = None) -> None:
        self.data["deferred"][key] = now or utc_now()

    def is_deferred(self, key: str, seconds: float, now: float) -> bool:
        recorded = self.data["deferred"].get(key)
        if recorded is None:
            return False
        try:
            return now - float(recorded) < seconds
        except (TypeError, ValueError):
            return False

    def clear_deferred(self, key: str) -> None:
        self.data["deferred"].pop(key, None)

    # -- playback observation -------------------------------------------

    def record_playback(
        self,
        stable_key: str | None,
        position_ticks: int | None,
        runtime_ticks: int | None = None,
        now: float | None = None,
    ) -> None:
        """Remember the furthest point seen in a playing episode.

        Jellyfin resets ``PlaybackPositionTicks`` to zero once an item is
        marked played, so the watcher has to record progress while the item is
        still playing.
        """
        if not stable_key:
            return
        timestamp = now or utc_now()
        record = self.data["playback"].setdefault(stable_key, {})
        try:
            position = int(position_ticks)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            position = None
        if position is not None:
            try:
                previous = int(record.get("position") or 0)
            except (TypeError, ValueError):
                previous = 0
            record["position"] = max(previous, position)
        try:
            runtime = int(runtime_ticks)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            runtime = None
        if runtime is not None and runtime > 0:
            record["runtime"] = runtime
        record["last_seen"] = timestamp

    def playback_position(self, stable_key: str | None) -> int | None:
        if not stable_key:
            return None
        record = self.data["playback"].get(stable_key) or {}
        try:
            return int(record.get("position"))
        except (TypeError, ValueError):
            return None

    def mark_playing(self, show_key: str, now: float | None = None) -> None:
        if show_key:
            self.data["last_playing"][show_key] = now or utc_now()

    def last_playing(self, show_key: str) -> float | None:
        try:
            return float(self.data["last_playing"].get(show_key))
        except (TypeError, ValueError):
            return None

    def mark_stopped(self, show_key: str, now: float | None = None) -> None:
        if show_key:
            self.data["last_stopped"][show_key] = now or utc_now()

    def last_stopped(self, show_key: str) -> float | None:
        try:
            return float(self.data["last_stopped"].get(show_key))
        except (TypeError, ValueError):
            return None

    def clear_stopped(self, show_key: str) -> None:
        self.data["last_stopped"].pop(show_key, None)

    def prune(self, maximum: int = 10000) -> None:
        def timestamp(pair: tuple[str, object]) -> float:
            try:
                return float(pair[1])
            except (TypeError, ValueError):
                return 0.0

        for name, limit in (
            ("seen", maximum),
            ("seen_keys", maximum),
            ("deferred", 2000),
            ("last_playing", 2000),
            ("last_stopped", 2000),
        ):
            values = self.data.get(name) or {}
            if len(values) <= limit:
                continue
            ordered = sorted(values.items(), key=timestamp)
            self.data[name] = dict(ordered[-limit:])

        playback = self.data.get("playback") or {}
        if len(playback) > maximum:
            def playback_timestamp(pair: tuple[str, object]) -> float:
                record = pair[1] if isinstance(pair[1], dict) else {}
                try:
                    return float(record.get("last_seen", 0))
                except (TypeError, ValueError):
                    return 0.0

            ordered = sorted(playback.items(), key=playback_timestamp)
            self.data["playback"] = dict(ordered[-maximum:])


# ---------------------------------------------------------------------------
# Watcher
# ---------------------------------------------------------------------------


@dataclass
class Candidate:
    show_key: str
    series_name: str
    season: int
    episode: int
    item_ids: list[str]
    stable_keys: list[str]
    played_path: str | None
    date_played: str
    is_hdr: bool | None = None
    credits_start: int | None = None
    runtime_ticks: int | None = None


def ignored_show_keys(config: dict) -> set[str]:
    """Normalise the ``ignore_shows`` config list."""
    value = config.get("ignore_shows") or []
    if isinstance(value, str):
        value = [value]
    keys = set()
    for item in value:
        key = normalize_show_name(str(item))
        if key:
            keys.add(key)
    return keys


def candidate_skip_reason(config: dict, candidate: Candidate) -> str | None:
    """Return why a played episode should not start a conversion."""
    ignored = ignored_show_keys(config)
    if candidate.show_key in ignored:
        return "ignore_shows"
    if normalize_show_name(candidate.series_name) in ignored:
        return "ignore_shows"
    if config.get("skip_non_hdr", True) and candidate.is_hdr is False:
        return "skip_non_hdr"
    return None


class Watcher:
    def __init__(
        self,
        config: dict,
        state: State,
        client: JellyfinClient,
        profiles: dict[str, ShowProfile],
        alias_index: dict[str, str],
    ) -> None:
        self.config = config
        self.state = state
        self.client = client
        self.profiles = profiles
        self.alias_index = alias_index
        self._last_space_warning = 0.0
        self._last_profile_reload = utc_now()
        self._skip_notified: set[str] = set()
        self._active_shows: set[str] = set()

    def apply_config(self, config: dict) -> None:
        """Swap in a reloaded config while the poll loop keeps running.

        The config file is shared between the CLI and the service, so editing
        it should not require remembering to restart.  ``state_file`` and
        ``log_file`` are bound at startup and only take effect after a
        restart; everything else is read from ``self.config`` per poll.
        """
        previous = self.config
        config["_path"] = previous.get("_path")
        changed = sorted(
            key
            for key in set(previous) | set(config)
            if previous.get(key) != config.get(key)
        )
        restart_only = sorted(
            key
            for key in RESTART_ONLY_CONFIG_KEYS
            if previous.get(key) != config.get(key)
        )
        self.config = config
        self.client.url = str(config.get("jellyfin_url") or "").rstrip("/")
        self.client.api_key = str(config.get("api_key") or "")
        if previous.get("history_files") != config.get("history_files"):
            # Re-read the new history files on the next poll rather than
            # waiting for reload_history_seconds to elapse.
            self._last_profile_reload = 0.0
        if changed:
            LOGGER.info("Reloaded config; changed: %s", ", ".join(changed))
        if restart_only:
            LOGGER.warning(
                "Config changed %s; restart mp4ify-watcher.service to apply "
                "that setting.",
                ", ".join(restart_only),
            )

    # -- Jellyfin ---------------------------------------------------------

    def played_items(self) -> list[dict]:
        user_id = self.config.get("user_id") or ""
        if user_id:
            users = [{"Id": user_id}]
        else:
            users = self.client.users()
        if not users:
            raise JellyfinError("Jellyfin returned no enabled users")
        items: list[dict] = []
        for user in users:
            items.extend(self.client.played_episodes(user["Id"]))
        return dedupe_items(items)

    # -- playback gating --------------------------------------------------

    def record_sessions(self, sessions: list[dict], now: float) -> None:
        """Record what is playing and remember where playback reached.

        Jellyfin marks an episode played before the credits have finished, so
        the position has to be sampled while the session is still active.
        """
        active: set[str] = set()
        for session in sessions:
            item = session_episode_item(session)
            if item is None:
                continue
            show_key = item_show_key(item)
            if not show_key:
                continue
            active.add(show_key)
            self.state.mark_playing(show_key, now)
            self.state.clear_stopped(show_key)
            self.state.record_playback(
                item_stable_key(item),
                session_position_ticks(session),
                item_runtime_ticks(item),
                now,
            )
        self._active_shows = active

        # A session disappears between polls when playback stops.  Start the
        # settling window when that is first seen, so a stop just before a poll
        # still gets the full grace period.
        for show_key in list(self.state.data["last_playing"]):
            if show_key in active:
                continue
            if self.state.last_stopped(show_key) is not None:
                continue
            last_seen = self.state.last_playing(show_key)
            if last_seen is None:
                continue
            # If the watcher was down for a long time, the grace period has
            # already passed; do not impose a fresh wait on every restart.
            self.state.mark_stopped(
                show_key, now if now - last_seen <= 3600 else last_seen
            )

    def has_active_playback(self) -> bool:
        return bool(self._active_shows)

    def sessions_playing_show(
        self, sessions: list[dict], show_key: str
    ) -> bool:
        for session in sessions:
            item = session_episode_item(session)
            if item is not None and item_show_key(item) == show_key:
                return True
        return False

    def credits_threshold(self, candidate: Candidate) -> int | None:
        """Return the position an episode must reach to count as watched."""
        runtime = candidate.runtime_ticks
        if candidate.credits_start and (
            runtime is None or 0 < candidate.credits_start < runtime
        ):
            return candidate.credits_start
        if not runtime:
            return None
        try:
            percent = float(self.config.get("credits_fallback_percent", 95) or 95)
        except (TypeError, ValueError):
            percent = 95.0
        percent = min(100.0, max(0.0, percent))
        return int(runtime * percent / 100.0)

    def playback_hold_reason(
        self, candidate: Candidate, now: float
    ) -> str | None:
        """Return why playback must settle before converting this candidate."""
        if candidate.show_key in self._active_shows:
            return "playing"
        try:
            grace = max(
                0,
                int(self.config.get("playback_stop_grace_seconds", 120) or 0),
            )
        except (TypeError, ValueError):
            grace = 120
        stopped = self.state.last_stopped(candidate.show_key)
        if stopped is not None and now - stopped < grace:
            return "settling"
        if not self.config.get("require_credits", True):
            return None
        threshold = self.credits_threshold(candidate)
        if threshold is None:
            # No runtime or chapter metadata: Jellyfin cannot tell us where
            # the credits are, so do not stall the show forever.
            return None
        stable = episode_state_key(
            candidate.show_key, candidate.season, candidate.episode
        )
        position = self.state.playback_position(stable)
        if position is None:
            # The watcher did not sample this play (it was stopped, or the
            # episode was played before this feature existed).  Fall back to
            # Jellyfin's played flag rather than stalling the show forever.
            return None
        if position < threshold:
            return "before-credits"
        return None

    # -- candidates -------------------------------------------------------

    def reload_profiles(self, now: float) -> None:
        """Pick up commands added to shell history since the last poll."""
        interval = int(self.config.get("reload_history_seconds", 600) or 0)
        if interval <= 0 or now - self._last_profile_reload < interval:
            return
        self._last_profile_reload = now
        paths = history_files_from_config(self.config)
        if not paths:
            return
        profiles, aliases = learn_profiles(read_history_lines(paths))
        if profiles and profiles != self.profiles:
            LOGGER.info(
                "Reloaded %d show profile(s) from shell history.", len(profiles)
            )
            self.profiles = profiles
            self.alias_index = aliases

    def candidates(self, items: list[dict]) -> list[Candidate]:
        groups: dict[tuple[str, int], Candidate] = {}

        def ordered(candidate: Candidate) -> tuple[int, str]:
            parsed = candidate.date_played or ""
            return candidate.episode, parsed

        for item in items:
            item_id = item.get("Id")
            if not item_id:
                continue
            season, episode = item_episode(item)
            key = item_show_key(item)
            if season is None or episode is None or not key:
                continue
            stable = episode_state_key(key, season, episode)
            if self.state.is_seen(item_id) or self.state.is_seen_key(stable):
                # Backfill the stable key for state written by older versions.
                self.state.mark_seen(item_id)
                self.state.mark_seen_key(stable)
                continue
            series = item.get("SeriesName") or key
            group_key = (key, season)
            candidate = groups.get(group_key)
            if candidate is None:
                groups[group_key] = Candidate(
                    show_key=key,
                    series_name=series,
                    season=season,
                    episode=episode,
                    item_ids=[item_id],
                    stable_keys=[stable],
                    played_path=item.get("Path"),
                    date_played=item_last_played(item),
                    is_hdr=item_is_hdr(item),
                    credits_start=item_credits_start(item),
                    runtime_ticks=item_runtime_ticks(item),
                )
            else:
                candidate.item_ids.append(item_id)
                candidate.stable_keys.append(stable)
                # The highest episode in the group decides what is "next".
                if (episode, item_last_played(item)) > ordered(candidate):
                    candidate.episode = episode
                    candidate.played_path = item.get("Path")
                    candidate.date_played = item_last_played(item)
                    candidate.series_name = series
                    candidate.is_hdr = item_is_hdr(item)
                    candidate.credits_start = item_credits_start(item)
                    candidate.runtime_ticks = item_runtime_ticks(item)
        return list(groups.values())

    def mark_candidate_seen(self, candidate: Candidate, now: float) -> None:
        self.state.mark_seen_many(candidate.item_ids, now)
        self.state.mark_seen_keys(candidate.stable_keys, now)

    # -- conversion -------------------------------------------------------

    def resolve_base(self, profile: ShowProfile | None) -> Path | None:
        base = self.config.get("base_path") or ""
        if not base and profile is not None:
            base = profile.base_path or ""
        if not base:
            bases = [
                item.base_path
                for item in self.profiles.values()
                if item.base_path
            ]
            if bases:
                base = max(set(bases), key=bases.count)
        if not base:
            return None
        return expand_path(base)

    def source_roots(self, base: Path | None) -> list[Path]:
        """Likely parents for a source folder learned as a relative path.

        A command run after ``cd`` into a media mount stores the folder
        relative to an unknown working directory.  Other absolute paths in
        history reveal the media roots, so try those (plus their children)
        before falling back to the library's parent.
        """
        ordered: list[Path] = []

        def add(candidate: Path | None) -> None:
            if candidate is not None and candidate not in ordered:
                ordered.append(candidate)

        absolute: list[Path] = []
        for profile in self.profiles.values():
            for value in profile.source_dirs.values():
                path = expand_path(value)
                if path.is_absolute():
                    absolute.append(path)
        for path in absolute:
            add(path.parent)
            add(path.parent.parent)
        if len(absolute) > 1:
            try:
                add(
                    Path(
                        os.path.commonpath(
                            [str(path.parent) for path in absolute]
                        )
                    )
                )
            except ValueError:
                pass
        if base is not None:
            add(base.parent)

        for root in list(ordered):
            if root.is_dir():
                try:
                    for child in sorted(root.iterdir()):
                        if child.is_dir():
                            add(child)
                except OSError:
                    pass
        return ordered

    def resolve_source_dir(
        self, saved: str, base: Path | None
    ) -> Path | None:
        direct = expand_path(saved)
        if direct.is_dir():
            return direct
        if direct.is_absolute():
            return None
        for root in self.source_roots(base):
            candidate = root / saved
            if candidate.is_dir():
                return candidate
        return None

    def build_command(
        self,
        profile: ShowProfile | None,
        source: Path,
        base: Path,
    ) -> list[str]:
        args = list(profile.args) if profile else []
        if "-r" in args and not self.config.get("allow_remove_previous", True):
            args = [item for item in args if item != "-r"]
        script = expand_path(self.config.get("mp4ify") or (SCRIPT_DIR / "mp4ify.py"))
        return [sys.executable, str(script), *args, "-b", str(base), "-i", str(source)]

    def run_mp4ify(self, command: list[str]) -> tuple[bool, str]:
        LOGGER.info("Running: %s", shlex.join(command))
        process = subprocess.Popen(
            command,
            cwd=str(SCRIPT_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert process.stdout is not None
        for line in process.stdout:
            line = line.rstrip()
            if not line:
                continue
            if PROGRESS_RE.search(line):
                LOGGER.debug("mp4ify: %s", line)
                continue
            LOGGER.info("mp4ify: %s", line)
        return_code = process.wait()
        if return_code == 0:
            return True, "ok"
        return False, f"mp4ify exited with status {return_code}"

    def poll(
        self,
        include_existing: bool = False,
        dry_run: bool = False,
    ) -> list[str]:
        """Check Jellyfin once and convert at most one episode per show/season."""
        items = self.played_items()
        now = utc_now()
        self.reload_profiles(now)

        if not self.state.data["initialized"] and not include_existing:
            for item in items:
                self.state.mark_seen(item.get("Id", ""), now)
                season, episode = item_episode(item)
                key = item_show_key(item)
                if key and season is not None and episode is not None:
                    self.state.mark_seen_key(
                        episode_state_key(key, season, episode), now
                    )
            self.state.data["initialized"] = True
            self.state.prune()
            self.state.save()
            LOGGER.info(
                "First run: seeded %d already-played episode(s); "
                "no conversions started. Use --include-existing to catch up.",
                len(items),
            )
            return []

        self.state.data["initialized"] = True
        converted: list[str] = []
        defer_seconds = max(60, int(self.config.get("deferred_seconds", 1800)))
        max_age_hours = float(
            self.config.get("max_played_age_hours", 72) or 0
        )
        reference = datetime.now(timezone.utc)

        self.record_sessions(self.client.sessions(), now)

        for candidate in self.candidates(items):
            reason = candidate_skip_reason(self.config, candidate)
            if reason:
                notice = f"{reason}:{candidate.show_key}"
                if notice not in self._skip_notified:
                    if reason == "ignore_shows":
                        LOGGER.info(
                            "Skipping %s: listed in ignore_shows.",
                            candidate.series_name,
                        )
                    else:
                        LOGGER.info(
                            "Skipping %s S%02dE%02d: source is SDR "
                            "(skip_non_hdr).",
                            candidate.series_name,
                            candidate.season,
                            candidate.episode,
                        )
                    self._skip_notified.add(notice)
                continue
            if max_age_hours > 0:
                played_at = parse_jellyfin_timestamp(candidate.date_played)
                if played_at is not None:
                    age_hours = (
                        reference - played_at
                    ).total_seconds() / 3600
                    if age_hours > max_age_hours:
                        LOGGER.info(
                            "Skipping %s S%02dE%02d: played %.1f hours ago "
                            "(max_played_age_hours=%.1f).",
                            candidate.series_name,
                            candidate.season,
                            candidate.episode,
                            age_hours,
                            max_age_hours,
                        )
                        self.mark_candidate_seen(candidate, now)
                        continue

            hold = self.playback_hold_reason(candidate, now)
            if hold:
                stable = episode_state_key(
                    candidate.show_key, candidate.season, candidate.episode
                )
                notice_key = (
                    f"playback:{hold}:{stable}"
                    if hold == "before-credits"
                    else f"playback:{hold}:{candidate.show_key}"
                )
                if not self.state.is_deferred(
                    notice_key, defer_seconds, now
                ):
                    if hold == "playing":
                        LOGGER.info(
                            "Waiting for %s S%02dE%02d to finish playing "
                            "before converting the next episode.",
                            candidate.series_name,
                            candidate.season,
                            candidate.episode,
                        )
                    elif hold == "settling":
                        LOGGER.info(
                            "Waiting for playback of %s to settle before "
                            "converting the next episode.",
                            candidate.series_name,
                        )
                    else:
                        threshold = self.credits_threshold(candidate)
                        position = self.state.playback_position(stable)
                        runtime = candidate.runtime_ticks or 0
                        if (
                            runtime
                            and position is not None
                            and threshold is not None
                        ):
                            LOGGER.info(
                                "Waiting for %s S%02dE%02d to reach the "
                                "credits (%.1f%% played, %.1f%% needed).",
                                candidate.series_name,
                                candidate.season,
                                candidate.episode,
                                position * 100.0 / runtime,
                                threshold * 100.0 / runtime,
                            )
                        else:
                            LOGGER.info(
                                "Waiting for %s S%02dE%02d to reach the "
                                "credits; no playback position seen yet.",
                                candidate.series_name,
                                candidate.season,
                                candidate.episode,
                            )
                    self.state.defer(notice_key, now)
                continue

            profile = lookup_profile(
                self.profiles,
                self.alias_index,
                candidate.series_name,
                candidate.played_path,
            )
            base = self.resolve_base(profile)
            if base is None:
                key = f"nobase:{candidate.show_key}"
                if not self.state.is_deferred(key, defer_seconds, now):
                    LOGGER.warning(
                        "No base path configured or learned for %s; leaving "
                        "S%02dE%02d pending.",
                        candidate.series_name,
                        candidate.season,
                        candidate.episode,
                    )
                    self.state.defer(key, now)
                continue
            self.state.clear_deferred(f"nobase:{candidate.show_key}")

            source_dir = None
            played = (
                expand_path(candidate.played_path)
                if candidate.played_path
                else None
            )
            # If Jellyfin points at the source file (rather than the converted
            # library), its folder is authoritative.
            if played and played.is_file() and not is_inside(played, base):
                source_dir = played.parent
            if source_dir is None and profile is not None:
                saved = profile.source_dirs.get(candidate.season)
                if saved:
                    source_dir = self.resolve_source_dir(saved, base)
                    if source_dir is None:
                        LOGGER.warning(
                            "Learned source folder for %s could not be "
                            "resolved: %s",
                            candidate.series_name,
                            saved,
                        )
            if source_dir is None and played and played.parent.is_dir():
                source_dir = played.parent
            if source_dir is None:
                key = f"nosource:{candidate.show_key}:{candidate.season}"
                if not self.state.is_deferred(key, defer_seconds, now):
                    LOGGER.warning(
                        "No source folder known for %s S%02dE%02d; "
                        "leaving it pending.",
                        candidate.series_name,
                        candidate.season,
                        candidate.episode,
                    )
                    self.state.defer(key, now)
                continue
            self.state.clear_deferred(
                f"nosource:{candidate.show_key}:{candidate.season}"
            )

            show_key = profile.show_key if profile else candidate.show_key
            next_episode = find_next_episode_in_show(
                source_dir,
                show_key,
                candidate.season,
                candidate.episode,
            )
            next_key = (
                f"nonext:{candidate.show_key}:"
                f"{candidate.season}:{candidate.episode}"
            )
            if next_episode is None:
                if not self.state.is_deferred(next_key, defer_seconds, now):
                    LOGGER.info(
                        "%s S%02dE%02d has no later episode in %s yet; "
                        "will check again.",
                        candidate.series_name,
                        candidate.season,
                        candidate.episode,
                        source_dir,
                    )
                    self.state.defer(next_key, now)
                continue
            self.state.clear_deferred(next_key)

            target, target_season, target_episode = next_episode
            played_target = (
                expand_path(candidate.played_path)
                if candidate.played_path
                else None
            )
            if played_target is not None and target == played_target:
                LOGGER.info(
                    "Next episode for %s is the played file; skipping.",
                    candidate.series_name,
                )
                self.mark_candidate_seen(candidate, now)
                continue
            if target.suffix.lower() == ".mp4" and is_inside(target, base):
                LOGGER.info(
                    "Next episode %s is already inside the library; skipping.",
                    target.name,
                )
                self.mark_candidate_seen(candidate, now)
                continue
            if output_exists(base, show_key, target_season, target_episode):
                LOGGER.info(
                    "%s S%02dE%02d already has an MP4 in %s; skipping.",
                    candidate.series_name,
                    target_season,
                    target_episode,
                    base,
                )
                self.mark_candidate_seen(candidate, now)
                continue
            if str(target) in self.state.data["converted"]:
                LOGGER.info("%s was already converted; skipping.", target.name)
                self.mark_candidate_seen(candidate, now)
                continue
            if not self.state.should_retry(
                target, now, int(self.config.get("retry_seconds", 3600))
            ):
                LOGGER.info(
                    "%s failed recently; retrying later.", target.name
                )
                continue

            minimum = float(self.config.get("min_free_gb", 0) or 0)
            available = free_gb(base)
            if minimum and available < minimum:
                if now - self._last_space_warning > 1800:
                    LOGGER.warning(
                        "Only %.1f GB free on %s (minimum %.1f GB); "
                        "waiting before converting %s.",
                        available,
                        base,
                        minimum,
                        target.name,
                    )
                    self._last_space_warning = now
                continue

            command = self.build_command(profile, target, base)
            if dry_run:
                LOGGER.info("[dry-run] Would run: %s", shlex.join(command))
                continue

            # Re-check just before starting: the user may have opened the
            # previous episode while this poll was resolving paths.
            check_now = utc_now()
            try:
                sessions = self.client.sessions()
            except JellyfinError as exc:
                LOGGER.warning(
                    "Could not check playback before converting %s: %s",
                    target.name,
                    exc,
                )
                continue
            if self.sessions_playing_show(sessions, candidate.show_key):
                self.record_sessions(sessions, check_now)
                LOGGER.info(
                    "Playback started again for %s; not converting %s.",
                    candidate.series_name,
                    target.name,
                )
                continue

            LOGGER.info(
                "Watched %s S%02dE%02d -> converting %s",
                candidate.series_name,
                candidate.season,
                candidate.episode,
                target.name,
            )
            ok, reason = self.run_mp4ify(command)
            if ok:
                self.state.mark_converted(target, now)
                self.mark_candidate_seen(candidate, now)
                converted.append(str(target))
                LOGGER.info("Converted %s", target.name)
            else:
                self.state.record_failure(target, reason, now)
                LOGGER.error("Failed to convert %s: %s", target.name, reason)

        self.state.prune()
        self.state.save()
        return converted


# ---------------------------------------------------------------------------
# Config, logging and service management
# ---------------------------------------------------------------------------


def default_config() -> dict:
    return {
        "jellyfin_url": "http://localhost:8096",
        "api_key": "",
        "user_id": "",
        "base_path": "",
        "poll_seconds": 60,
        "playing_poll_seconds": 10,
        "min_free_gb": 10,
        "retry_seconds": 3600,
        "deferred_seconds": 1800,
        "max_played_age_hours": 72,
        "allow_remove_previous": True,
        "skip_non_hdr": True,
        "ignore_shows": [],
        "playback_stop_grace_seconds": 120,
        "require_credits": True,
        "credits_fallback_percent": 95,
        "history_files": ["~/.bash_history", "~/.zsh_history"],
        "reload_history_seconds": 600,
        "state_file": str(DEFAULT_STATE_PATH),
        "log_file": str(DEFAULT_LOG_PATH),
        "mp4ify": str(SCRIPT_DIR / "mp4ify.py"),
    }


def load_config(path: str | None, required: bool = True) -> dict:
    config = default_config()
    config_path = (
        Path(os.path.expanduser(path)).resolve()
        if path
        else DEFAULT_CONFIG_PATH
    )
    if config_path.is_file():
        try:
            user_config = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"Cannot read {config_path}: {exc}") from exc
        if not isinstance(user_config, dict):
            raise SystemExit(f"{config_path} must contain a JSON object")
        config.update(user_config)
    elif required:
        raise SystemExit(
            f"Config not found: {config_path}\n"
            f"Run: {sys.argv[0]} --init-config"
        )
    config["_path"] = str(config_path)
    for env_name, key in (
        ("JELLYFIN_URL", "jellyfin_url"),
        ("JELLYFIN_API_KEY", "api_key"),
        ("JELLYFIN_USER_ID", "user_id"),
    ):
        if os.environ.get(env_name):
            config[key] = os.environ[env_name]
    return config


def reload_config_if_changed(
    watcher: "Watcher",
    path: str | Path,
    signature: tuple[int, int] | None,
) -> tuple[int, int] | None:
    """Apply a config edit to a running watcher.

    Returns the signature to compare against next time.  A broken or
    half-written file leaves the old settings in place and is retried when the
    file changes again.
    """
    current = file_signature(path)
    if current == signature:
        return signature
    if current is None:
        LOGGER.warning(
            "Config %s disappeared; keeping the loaded settings.", path
        )
        return None
    try:
        watcher.apply_config(load_config(str(path)))
    except SystemExit as exc:
        LOGGER.warning("Could not reload config: %s", exc)
    return current


def poll_seconds_from_config(config: dict) -> int:
    try:
        value = int(config.get("poll_seconds", 60) or 60)
    except (TypeError, ValueError):
        value = 60
    return max(10, value)


def playing_poll_seconds_from_config(config: dict) -> int:
    try:
        value = int(config.get("playing_poll_seconds", 10) or 10)
    except (TypeError, ValueError):
        value = 10
    return max(5, value)


def inferred_base(profiles: dict[str, ShowProfile]) -> str:
    bases = [item.base_path for item in profiles.values() if item.base_path]
    if not bases:
        return ""
    return max(set(bases), key=bases.count)


def history_files_from_config(config: dict) -> list[str]:
    value = config.get("history_files") or []
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value]


def init_config(path: str | None, history_files: list[str]) -> int:
    config_path = (
        Path(os.path.expanduser(path)).resolve()
        if path
        else DEFAULT_CONFIG_PATH
    )
    if config_path.exists():
        print(f"Config already exists: {config_path}")
        return 0
    profiles, _ = learn_profiles(read_history_lines(history_files))
    config = default_config()
    config["base_path"] = inferred_base(profiles)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps(config, indent=2) + "\n", encoding="utf-8"
    )
    try:
        os.chmod(config_path, 0o600)
    except OSError:
        pass
    print(f"Wrote {config_path}")
    if config["base_path"]:
        print(f"Base path inferred from history: {config['base_path']}")
    print(
        "\nNext steps:\n"
        "  1. Create an API key in Jellyfin: Dashboard -> API Keys -> +.\n"
        "  2. Put it in the \"api_key\" field of the config above.\n"
        "  3. Check access:  %s --test-connection\n"
        "  4. Review learning: %s --show-learned\n"
        "  5. Try one poll:   %s --once --dry-run"
        % (sys.argv[0], sys.argv[0], sys.argv[0])
    )
    return 0


def setup_logging(log_file: str | None, verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"
    )
    LOGGER.setLevel(level)
    LOGGER.handlers.clear()
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    LOGGER.addHandler(stream)
    if log_file:
        target = expand_path(log_file)
        target.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            target, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(formatter)
        LOGGER.addHandler(handler)


def acquire_lock(path: Path | None = None):
    lock_path = path or DEFAULT_LOCK_PATH
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def service_unit(config_path: str) -> str:
    path_env = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    unique_path: list[str] = []
    for part in path_env.split(":"):
        if part and part not in unique_path:
            unique_path.append(part)
    path_env = ":".join(unique_path)
    return f"""[Unit]
Description=mp4ify Jellyfin next-episode watcher
After=network-online.target

[Service]
Type=simple
WorkingDirectory={SCRIPT_DIR}
ExecStart={sys.executable} {SCRIPT_DIR / 'watch_jellyfin.py'} --watch --config {config_path}
Environment=PYTHONUNBUFFERED=1
Environment=PATH={path_env}
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
"""


def install_service(config_path: str, start: bool = True) -> int:
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_path = unit_dir / SERVICE_NAME
    unit_path.write_text(service_unit(config_path), encoding="utf-8")
    print(f"Wrote {unit_path}")
    systemctl = shutil.which("systemctl")
    if not systemctl:
        print("systemctl not found; enable the unit with your init system.")
        return 1
    commands = [[systemctl, "--user", "daemon-reload"]]
    if start:
        commands.append(
            [systemctl, "--user", "enable", "--now", SERVICE_NAME]
        )
    for command in commands:
        print("+", shlex.join(command))
        result = subprocess.run(command, check=False)
        if result.returncode != 0:
            print(f"Command failed with status {result.returncode}")
            return result.returncode
    if not start:
        print(
            "Start it with: systemctl --user enable --now "
            f"{SERVICE_NAME}"
        )
    return 0


def uninstall_service() -> int:
    systemctl = shutil.which("systemctl")
    if systemctl:
        subprocess.run(
            [systemctl, "--user", "disable", "--now", SERVICE_NAME],
            check=False,
        )
    unit_path = Path.home() / ".config" / "systemd" / "user" / SERVICE_NAME
    if unit_path.exists():
        unit_path.unlink()
        print(f"Removed {unit_path}")
    if systemctl:
        subprocess.run([systemctl, "--user", "daemon-reload"], check=False)
    return 0


def show_learned(config: dict) -> int:
    profiles, _ = learn_profiles(
        read_history_lines(history_files_from_config(config))
    )
    if not profiles:
        print("No mp4ify.py commands found in shell history.")
        return 0
    for key in sorted(profiles):
        profile = profiles[key]
        print(profile.describe())
        print(f"  last: {profile.example[:200]}")
    return 0


def test_connection(config: dict) -> int:
    api_key = str(config.get("api_key") or "")
    if not api_key:
        print(
            "No API key configured. Create one in Jellyfin under "
            "Dashboard -> API Keys, then set \"api_key\" in "
            f"{config['_path']} or export JELLYFIN_API_KEY."
        )
        return 1
    client = JellyfinClient(str(config.get("jellyfin_url")), api_key)
    try:
        users = client.users()
        selected = str(config.get("user_id") or "")
        if selected:
            users = [
                user for user in users if user.get("Id") == selected
            ] or [{"Id": selected, "Name": "(configured user)"}]
        print(f"Connected to {config.get('jellyfin_url')}")
        for user in users:
            print(f"  User: {user.get('Name')} ({user.get('Id')})")
            items = client.played_episodes(user["Id"], limit=5)
            for item in items:
                season, episode = item_episode(item)
                print(
                    "    %s S%02dE%02d  %s"
                    % (
                        item.get("SeriesName") or "?",
                        season or 0,
                        episode or 0,
                        item_last_played(item),
                    )
                )
    except JellyfinError as exc:
        print(f"Error: {exc}")
        return 1
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Watch Jellyfin and run mp4ify.py for the next episode once the "
            "current one is marked played."
        )
    )
    parser.add_argument(
        "--config",
        default=None,
        help=f"Config file (default: {DEFAULT_CONFIG_PATH})",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--watch",
        action="store_true",
        help="Poll forever (used by the systemd service)",
    )
    mode.add_argument(
        "--once",
        action="store_true",
        help="Poll once and exit (default)",
    )
    parser.add_argument(
        "--include-existing",
        action="store_true",
        help="Process episodes Jellyfin already considers played",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be converted without running mp4ify.py",
    )
    parser.add_argument(
        "--init-config",
        action="store_true",
        help="Write a config template inferred from shell history",
    )
    parser.add_argument(
        "--show-learned",
        action="store_true",
        help="Print the per-show options learned from shell history",
    )
    parser.add_argument(
        "--test-connection",
        action="store_true",
        help="Check the Jellyfin URL and API key, and list recent plays",
    )
    parser.add_argument(
        "--install-service",
        action="store_true",
        help="Install and start the systemd user service",
    )
    parser.add_argument(
        "--print-service",
        action="store_true",
        help="Print the systemd unit without installing it",
    )
    parser.add_argument(
        "--no-start",
        action="store_true",
        help="With --install-service, write the unit but do not start it",
    )
    parser.add_argument(
        "--uninstall-service",
        action="store_true",
        help="Stop and remove the systemd user service",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Log every mp4ify output line",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.init_config:
        config_path = expand_path(args.config) if args.config else DEFAULT_CONFIG_PATH
        history_files = default_config()["history_files"]
        return init_config(str(config_path), history_files)

    config = load_config(
        args.config,
        required=not (args.show_learned or args.print_service),
    )

    if args.show_learned:
        return show_learned(config)
    if args.print_service:
        print(service_unit(str(config["_path"])))
        return 0
    if args.uninstall_service:
        return uninstall_service()
    if args.install_service:
        if not str(config.get("api_key") or ""):
            print(
                "No API key configured yet; writing the unit but not "
                "starting it. Add the key, then run: systemctl --user "
                f"enable --now {SERVICE_NAME}"
            )
            return install_service(str(config["_path"]), start=False)
        return install_service(
            str(config["_path"]), start=not args.no_start
        )
    if args.test_connection:
        return test_connection(config)

    api_key = str(config.get("api_key") or "")
    if not api_key:
        print(
            "No API key configured. Create one in Jellyfin under "
            "Dashboard -> API Keys, then set \"api_key\" in "
            f"{config['_path']} or export JELLYFIN_API_KEY."
        )
        return 1

    setup_logging(
        str(config.get("log_file") or ""), verbose=args.verbose
    )
    state_path = expand_path(config.get("state_file") or DEFAULT_STATE_PATH)
    lock = acquire_lock(state_path.with_suffix(".lock"))
    if lock is None:
        LOGGER.error("Another watcher instance is already running; exiting.")
        return 0

    profiles, aliases = learn_profiles(
        read_history_lines(history_files_from_config(config))
    )
    LOGGER.info(
        "Learned %d show profile(s) from %s",
        len(profiles),
        ", ".join(history_files_from_config(config)),
    )
    state = State(state_path)
    client = JellyfinClient(
        str(config.get("jellyfin_url")), api_key
    )
    watcher = Watcher(config, state, client, profiles, aliases)

    poll_seconds = poll_seconds_from_config(config)
    if args.once or not args.watch:
        try:
            converted = watcher.poll(
                include_existing=args.include_existing,
                dry_run=args.dry_run,
            )
        except JellyfinError as exc:
            LOGGER.error("%s", exc)
            return 1
        LOGGER.info("Poll complete; %d conversion(s).", len(converted))
        return 0

    config_path = str(config["_path"])
    signature = file_signature(config_path)
    LOGGER.info("Watching Jellyfin every %d second(s).", poll_seconds)
    try:
        while True:
            signature = reload_config_if_changed(watcher, config_path, signature)
            try:
                watcher.poll(
                    include_existing=args.include_existing,
                    dry_run=args.dry_run,
                )
            except JellyfinError as exc:
                LOGGER.warning("%s", exc)
            except Exception:  # noqa: BLE001 - keep the daemon alive
                LOGGER.exception("Unexpected error while polling")
            interval = poll_seconds_from_config(watcher.config)
            if watcher.has_active_playback():
                # Sample playback positions often enough to see the credits
                # and to notice a stop promptly.
                interval = min(
                    interval,
                    playing_poll_seconds_from_config(watcher.config),
                )
            time.sleep(interval)
    except KeyboardInterrupt:
        LOGGER.info("Stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
