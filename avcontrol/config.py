"""Configuration loading and defaults."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional


DEFAULT_CONFIG: Dict[str, Any] = {
    "server": {
        "host": "0.0.0.0",
        "port": 8765,
        "token": "",
    },
    "demo": False,
    "tv": {
        "name": "LG TV",
        "ip": "192.168.1.100",
        "mac": "AA:BB:CC:DD:EE:FF",
        "port": 3000,
        "protocol": "ws",
        "client_key": "",
        "wake_timeout": 35,
        "apps": {
            "Jellyfin": "jellyfin",
            "Netflix": "netflix",
            "YouTube": "youtube.leanback.v4",
            "Plex": "cdp-30",
            "Disney+": "com.disney.disneyplus-prod",
            "Prime Video": "amazon",
        },
    },
    "receiver": {
        "name": "Onkyo TX-NR646",
        "ip": "192.168.1.101",
        "mac": "AA:BB:CC:DD:EE:01",
        "port": 60128,
        "wake_timeout": 30,
        "max_volume": 80,
        "default_input": "12",
        "default_volume": 35,
        "inputs": {
            "10": "BD/DVD",
            "01": "CBL/SAT",
            "02": "GAME",
            "11": "STRM BOX",
            "05": "PC",
            "03": "AUX",
            "12": "TV (ARC)",
            "23": "CD",
            "2B": "NET",
            "2E": "Bluetooth",
            "24": "FM",
            "25": "AM",
        },
    },
    "macros": {
        "jellyfin": {
            "label": "Jellyfin",
            "icon": "🍿",
            "description": "Receiver on, TV on, then open Jellyfin",
            "steps": [
                {"device": "receiver", "action": "on"},
                {"device": "receiver", "action": "input", "value": "12"},
                {"device": "receiver", "action": "volume", "value": 35},
                {"device": "tv", "action": "on"},
                {"device": "tv", "action": "launch", "value": "jellyfin"},
            ],
        },
        "movie": {
            "label": "Movie night",
            "icon": "🎬",
            "description": "Receiver on BD/DVD input, TV on",
            "steps": [
                {"device": "receiver", "action": "on"},
                {"device": "receiver", "action": "input", "value": "10"},
                {"device": "receiver", "action": "volume", "value": 40},
                {"device": "tv", "action": "on"},
            ],
        },
        "tv": {
            "label": "Watch TV",
            "icon": "📺",
            "description": "Receiver on ARC/TV input, TV on",
            "steps": [
                {"device": "receiver", "action": "on"},
                {"device": "receiver", "action": "input", "value": "12"},
                {"device": "receiver", "action": "volume", "value": 30},
                {"device": "tv", "action": "on"},
            ],
        },
        "all_off": {
            "label": "All off",
            "icon": "⏻",
            "description": "Turn the TV and receiver off",
            "steps": [
                {"device": "tv", "action": "off"},
                {"device": "receiver", "action": "off"},
            ],
        },
    },
}


def default_config_path() -> Path:
    """``$AVCONTROL_CONFIG`` if set, otherwise ``config.json`` in the repo."""
    env = os.environ.get("AVCONTROL_CONFIG")
    if env:
        return Path(env).expanduser().resolve()
    return Path(__file__).resolve().parent.parent / "config.json"


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge ``override`` into a copy of ``base``."""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if (
            key in result
            and isinstance(result[key], dict)
            and isinstance(value, dict)
        ):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def load_config(path: Optional[os.PathLike | str] = None) -> Dict[str, Any]:
    """Load config.json, filling in anything the file does not define."""
    config_path = Path(path).expanduser() if path else default_config_path()
    config = copy.deepcopy(DEFAULT_CONFIG)
    if config_path.exists():
        try:
            with config_path.open("r", encoding="utf-8") as handle:
                user_config = json.load(handle)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{config_path} is not valid JSON: {exc}") from exc
        if not isinstance(user_config, dict):
            raise ValueError(f"{config_path} must contain a JSON object")
        config = deep_merge(config, user_config)
    config["_path"] = str(config_path)
    return config


def save_config(config: Dict[str, Any], path: Optional[os.PathLike | str] = None) -> Path:
    """Write config back to disk, creating parent directories as needed."""
    config_path = Path(path).expanduser() if path else Path(config.get("_path") or default_config_path())
    data = {key: value for key, value in config.items() if not key.startswith("_")}
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with config_path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    return config_path


def public_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """Config that is safe to send to the browser (no client key)."""
    result = copy.deepcopy({key: value for key, value in config.items() if not key.startswith("_")})
    tv = result.get("tv", {})
    tv["paired"] = bool(tv.get("client_key"))
    tv.pop("client_key", None)
    return result
