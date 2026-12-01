"""In-memory stand-ins for the TV and receiver.

They implement the same small surface as :class:`avcontrol.lg.LGTV` and
:class:`avcontrol.onkyo.OnkyoReceiver`, which makes it possible to try the web
interface without any hardware (``./avctl serve --demo``).
"""

from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional


class DemoTV:
    def __init__(self, apps: Optional[Dict[str, str]] = None, ip: str = "demo-tv") -> None:
        self.ip = ip
        self.mac = "00:00:00:00:00:00"
        self.client_key = "demo"
        self._apps = dict(apps or {})
        self._lock = threading.RLock()
        self.online = True
        self.power = "Active"
        self.volume = 15
        self.muted = False
        self.app = "com.webos.app.home"
        self.app_title = "Home"

    def probe(self, timeout: float = 0.8) -> bool:
        return self.online

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "online": self.online,
                "paired": True,
                "power": self.power,
                "volume": self.volume,
                "muted": self.muted,
                "app": self.app,
                "app_title": self.app_title,
            }

    def wake(self, timeout: float = 35.0) -> bool:
        self.online = True
        self.power = "Active"
        return True

    def ensure_on(self, timeout: float = 35.0) -> bool:
        self.wake(timeout)
        return True

    def power_off(self) -> None:
        self.power = "Power Off"

    def power_on(self) -> None:
        self.ensure_on()

    def get_power_state(self) -> str:
        return self.power

    def pair(self, timeout: float = 90.0) -> str:
        return "demo"

    def list_apps(self) -> List[Dict[str, Any]]:
        return [
            {"id": app_id, "title": title, "icon": ""}
            for title, app_id in self._apps.items()
        ]

    def launch(self, app_id: str) -> None:
        with self._lock:
            self.app = app_id
            for title, value in self._apps.items():
                if value == app_id:
                    self.app_title = title
                    break
            else:
                self.app_title = app_id

    def close_app(self, app_id: str) -> None:
        with self._lock:
            if self.app == app_id:
                self.app = "com.webos.app.home"
                self.app_title = "Home"

    def foreground_app(self) -> Dict[str, Any]:
        return {"appId": self.app}

    def get_volume(self) -> Dict[str, Any]:
        return {"volume": self.volume, "muted": self.muted}

    def set_volume(self, volume: int) -> None:
        self.volume = max(0, min(100, int(volume)))

    def volume_up(self) -> None:
        self.set_volume(self.volume + 1)

    def volume_down(self) -> None:
        self.set_volume(self.volume - 1)

    def set_mute(self, mute: bool) -> None:
        self.muted = bool(mute)

    def list_inputs(self) -> List[Dict[str, Any]]:
        return [
            {"id": f"HDMI_{number}", "label": f"HDMI {number}", "connected": True, "icon": ""}
            for number in range(1, 5)
        ]

    def switch_input(self, input_id: str) -> None:
        self.app = input_id
        self.app_title = input_id

    def button(self, name: str) -> None:
        if name == "HOME":
            self.app = "com.webos.app.home"
            self.app_title = "Home"

    def toast(self, message: str) -> None:
        pass


class DemoReceiver:
    def __init__(
        self,
        inputs: Optional[Dict[str, str]] = None,
        max_volume: int = 80,
        ip: str = "demo-receiver",
    ) -> None:
        self.ip = ip
        self.mac = "00:00:00:00:00:00"
        self.inputs = dict(inputs or {})
        self.max_volume = max_volume
        self._lock = threading.RLock()
        self.online = True
        self.power = True
        self.volume = round(max_volume * 0.35)
        self.muted = False
        self.input = "12"
        self.listening_mode = "0C"

    def probe(self, timeout: float = 0.8) -> bool:
        return self.online

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "online": self.online,
                "power": self.power,
                "volume": self.volume,
                "volume_percent": round(self.volume / self.max_volume * 100),
                "max_volume": self.max_volume,
                "muted": self.muted,
                "input": self.input,
                "input_name": self.inputs.get(self.input, self.input),
                "listening_mode": self.listening_mode,
            }

    def ensure_on(self, timeout: float = 30.0) -> bool:
        self.power = True
        self.online = True
        return True

    def power_on(self) -> None:
        self.power = True

    def power_off(self) -> None:
        self.power = False

    def wake(self) -> None:
        self.online = True

    def get_input(self, timeout: Optional[float] = None) -> str:
        return self.input

    def set_input(self, code: str) -> None:
        self.input = str(code).strip().upper()

    def input_name(self, code: Optional[str]) -> Optional[str]:
        if code is None:
            return None
        return self.inputs.get(code.upper(), code.upper())

    def set_volume_percent(self, percent: float) -> None:
        percent = max(0.0, min(100.0, float(percent)))
        self.volume = round(percent / 100.0 * self.max_volume)

    def set_volume_raw(self, raw: int) -> None:
        self.volume = max(0, min(self.max_volume, int(raw)))

    def volume_up(self) -> None:
        self.set_volume_raw(self.volume + 1)

    def volume_down(self) -> None:
        self.set_volume_raw(self.volume - 1)

    def set_mute(self, mute: bool) -> None:
        self.muted = bool(mute)

    def set_listening_mode(self, code: str) -> None:
        self.listening_mode = str(code).strip().upper()

    def get_listening_mode(self, timeout: Optional[float] = None) -> str:
        return self.listening_mode
