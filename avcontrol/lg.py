"""Minimal LG webOS (SSAP) client.

Tested against webOS 4.x/5.x/6.x TVs.  The TV exposes a WebSocket API on port
3000 (plain ``ws``) and usually port 3001 (``wss`` with a self-signed
certificate).  The first connection must be approved on the TV; the resulting
``client-key`` is stored in config.json and reused afterwards.
"""

from __future__ import annotations

import json
import ssl
import threading
import time
from typing import Any, Dict, List, Optional

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from .util import send_wol, tcp_open

# This is the well-tested unsigned manifest used by lgtv2 / webostv.  Keeping
# the permission list broad avoids surprising "insufficient permissions"
# errors on newer firmware.
MANIFEST: Dict[str, Any] = {
    "manifestVersion": 1,
    "appVersion": "1.0",
    "permissions": [
        "LAUNCH",
        "LAUNCH_WEBAPP",
        "APP_TO_APP",
        "CLOSE",
        "TEST_OPEN",
        "TEST_PROTECTED",
        "CONTROL_AUDIO",
        "CONTROL_DISPLAY",
        "CONTROL_INPUT_JOYSTICK",
        "CONTROL_INPUT_MEDIA_RECORDING",
        "CONTROL_INPUT_MEDIA_PLAYBACK",
        "CONTROL_INPUT_TV",
        "CONTROL_INPUT_TEXT",
        "CONTROL_MOUSE_AND_KEYBOARD",
        "CONTROL_POWER",
        "READ_APP_STATUS",
        "READ_CURRENT_CHANNEL",
        "READ_INPUT_DEVICE_LIST",
        "READ_NETWORK_STATE",
        "READ_RUNNING_APPS",
        "READ_TV_CHANNEL_LIST",
        "WRITE_NOTIFICATION_TOAST",
        "READ_POWER_STATE",
        "READ_COUNTRY_INFO",
        "READ_SETTINGS",
        "CONTROL_TV_SCREEN",
        "CONTROL_TV_STANBY",
        "CONTROL_FAVORITE_GROUP",
        "CONTROL_USER_INFO",
        "CHECK_BLUETOOTH_DEVICE",
        "CONTROL_BLUETOOTH",
        "CONTROL_TIMER_INFO",
        "STB_INTERNAL_CONNECTION",
        "CONTROL_RECORDING",
        "READ_RECORDING_STATE",
        "WRITE_RECORDING_LIST",
        "READ_RECORDING_LIST",
        "READ_RECORDING_SCHEDULE",
        "WRITE_RECORDING_SCHEDULE",
        "READ_STORAGE_DEVICE_LIST",
        "READ_TV_PROGRAM_INFO",
        "CONTROL_BOX_CHANNEL",
        "READ_TV_ACR_AUTH_TOKEN",
        "READ_TV_CONTENT_STATE",
        "READ_TV_CURRENT_TIME",
        "ADD_LAUNCHER_CHANNEL",
        "SET_CHANNEL_SKIP",
        "RELEASE_CHANNEL_SKIP",
        "CONTROL_CHANNEL_BLOCK",
        "DELETE_SELECT_CHANNEL",
        "CONTROL_CHANNEL_GROUP",
        "SCAN_TV_CHANNELS",
        "CONTROL_TV_POWER",
        "CONTROL_WOL",
        "TEST_SECURE",
        "READ_INSTALLED_APPS",
        "READ_LGE_SDX",
        "READ_NOTIFICATIONS",
        "SEARCH",
        "WRITE_SETTINGS",
        "WRITE_NOTIFICATION_ALERT",
        "READ_UPDATE_INFO",
        "UPDATE_FROM_REMOTE_APP",
        "READ_LGE_TV_INPUT_EVENTS",
    ],
}


class LGError(Exception):
    """Base class for TV errors."""


class LGOffline(LGError):
    """The TV cannot be reached (or the connection timed out)."""


class LGNotPaired(LGError):
    """The TV has not approved this app yet."""


class LGPairingBusy(LGError):
    """The TV is rate-limiting pairing requests."""


class LGResponseError(LGError):
    """The TV answered, but rejected the request."""


class LGTV:
    def __init__(
        self,
        ip: str,
        client_key: str = "",
        mac: str = "",
        port: int = 3000,
        protocol: str = "ws",
        timeout: float = 4.0,
    ) -> None:
        self.ip = ip
        self.client_key = client_key
        self.mac = mac
        self.port = int(port)
        self.protocol = protocol or "ws"
        self.timeout = float(timeout)
        self._ws: Any = None
        self._lock = threading.RLock()
        self._next_id = 0
        self._registered = False

    # ------------------------------------------------------------------ transport
    def _uri(self) -> str:
        return f"{self.protocol}://{self.ip}:{self.port}"

    def _connect_locked(self) -> None:
        context = ssl._create_unverified_context() if self.protocol == "wss" else None
        try:
            self._ws = connect(
                self._uri(),
                ssl=context,
                open_timeout=self.timeout,
                close_timeout=2,
                max_size=None,
                ping_interval=None,
            )
        except (OSError, TimeoutError, WebSocketException) as exc:
            self._ws = None
            raise LGOffline(f"cannot connect to TV at {self.ip}:{self.port}: {exc}") from exc
        self._next_id = 0
        self._registered = False

    def close(self) -> None:
        with self._lock:
            if self._ws is not None:
                try:
                    self._ws.close()
                except Exception:
                    pass
            self._ws = None
            self._registered = False

    def probe(self, timeout: float = 0.8) -> bool:
        """Cheap liveness check that works even before pairing."""
        return tcp_open(self.ip, self.port, timeout=timeout)

    # ------------------------------------------------------------------ pairing
    def _send_register_locked(self, timeout: float) -> str:
        if self._ws is None:
            self._connect_locked()

        payload: Dict[str, Any] = {
            "forcePairing": False,
            "pairingType": "PROMPT",
            "manifest": MANIFEST,
        }
        if self.client_key:
            payload["client-key"] = self.client_key
        request_id = "register"
        self._ws.send(
            json.dumps(
                {"id": request_id, "type": "register", "payload": payload},
                separators=(",", ":"),
            )
        )

        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise LGNotPaired(
                    "Timed out waiting for the TV to approve this app. "
                    "On the TV, accept the pairing prompt (and make sure "
                    "Settings > General > Devices > LG Connect Apps is on)."
                )
            try:
                message = self._ws.recv(timeout=remaining)
            except TimeoutError as exc:
                raise LGNotPaired(
                    "Timed out waiting for the TV to approve this app. "
                    "Accept the prompt on the TV, then try again."
                ) from exc
            except (OSError, WebSocketException) as exc:
                raise LGOffline(f"TV connection lost while pairing: {exc}") from exc

            try:
                data = json.loads(message)
            except (TypeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue

            kind = data.get("type")
            error = data.get("error")
            if kind == "error":
                text = str(error or "unknown error")
                if "too many pairing" in text.lower():
                    raise LGPairingBusy(
                        "The TV is rate-limiting pairing requests. Wait about a "
                        "minute, then try pairing once more."
                    )
                if "401" in text or "403" in text:
                    raise LGNotPaired(
                        f"The TV rejected the saved pairing key ({text}). "
                        "Run the pairing command again and accept the prompt on the TV."
                    )
                raise LGError(f"TV registration failed: {text}")

            body = data.get("payload") if isinstance(data.get("payload"), dict) else {}
            key = body.get("client-key")
            if kind == "registered" or (data.get("id") == request_id and key):
                if key:
                    self.client_key = key
                self._registered = True
                return key or self.client_key

            # A PROMPT response without a key means "waiting for the user";
            # keep reading until the TV sends the key or we time out.

    def pair(self, timeout: float = 90.0) -> str:
        """Register with the TV, showing a prompt on screen.  Returns the key."""
        with self._lock:
            self.close()
            self.client_key = ""
            self._connect_locked()
            try:
                key = self._send_register_locked(timeout)
            finally:
                self.close()
            if not key:
                raise LGNotPaired("The TV did not return a client key")
            self.client_key = key
            return key

    def _ensure_registered_locked(self) -> None:
        if self._ws is not None and self._registered:
            return
        if self._ws is None:
            self._connect_locked()
        if not self.client_key:
            raise LGNotPaired(
                "The TV is not paired yet. Use the Pair button or run "
                "`./avctl pair` and accept the prompt on the TV."
            )
        self._send_register_locked(timeout=self.timeout)

    # ------------------------------------------------------------------ requests
    def _recv_for_id_locked(self, request_id: str, deadline: float) -> Dict[str, Any]:
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise LGOffline("timed out waiting for the TV")
            try:
                message = self._ws.recv(timeout=remaining)
            except TimeoutError as exc:
                raise LGOffline("timed out waiting for the TV") from exc
            except (OSError, WebSocketException) as exc:
                raise LGOffline(f"TV connection lost: {exc}") from exc

            try:
                data = json.loads(message)
            except (TypeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            if data.get("id") != request_id:
                # Unsolicited state updates and hello messages are normal.
                continue
            if data.get("type") == "error":
                raise LGResponseError(str(data.get("error") or "TV rejected the request"))
            payload = data.get("payload")
            return payload if isinstance(payload, dict) else {}

    def request(
        self, uri: str, payload: Optional[Dict[str, Any]] = None, timeout: Optional[float] = None
    ) -> Dict[str, Any]:
        """Send one SSAP request, reconnecting once if the socket went stale."""
        timeout = float(timeout or self.timeout)
        with self._lock:
            last_error: Optional[Exception] = None
            for attempt in range(2):
                try:
                    self._ensure_registered_locked()
                    self._next_id += 1
                    request_id = str(self._next_id)
                    self._ws.send(
                        json.dumps(
                            {
                                "id": request_id,
                                "type": "request",
                                "uri": uri,
                                "payload": payload or {},
                            },
                            separators=(",", ":"),
                        )
                    )
                    return self._recv_for_id_locked(request_id, time.time() + timeout)
                except (LGResponseError, LGNotPaired, LGPairingBusy):
                    raise
                except LGOffline as exc:
                    last_error = exc
                    self.close()
                    if attempt == 1:
                        raise
                except (OSError, TimeoutError, WebSocketException) as exc:
                    last_error = exc
                    self.close()
                    if attempt == 1:
                        raise LGOffline(f"TV connection failed: {exc}") from exc
            raise LGOffline(str(last_error or "TV connection failed"))

    # ------------------------------------------------------------------ power
    def wake(self, timeout: float = 35.0) -> bool:
        """Send Wake-on-LAN until the TV answers (or raise LGOffline)."""
        if self.probe():
            return True
        if not self.mac:
            raise LGOffline(
                f"TV at {self.ip} is off and no MAC address is configured, so "
                "it cannot be woken. Set tv.mac in config.json."
            )
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.mac:
                send_wol(self.mac, ip=self.ip)
            for _ in range(8):
                if self.probe(timeout=0.6):
                    return True
                time.sleep(0.35)
        raise LGOffline(
            f"TV at {self.ip} did not wake up. Check that 'TV On With Mobile' / "
            "'Mobile TV On' is enabled on the TV and that the MAC address is correct."
        )

    def ensure_on(self, timeout: float = 35.0) -> bool:
        """Wake the TV and, if the panel is off, turn the screen on."""
        if not self.probe():
            self.wake(timeout=timeout)
        try:
            state = self.request(
                "ssap://com.webos.service.tvpower/power/getPowerState", timeout=3
            ).get("state", "")
        except LGNotPaired:
            return True
        except LGOffline:
            return True
        if state and state.lower() not in ("active", "screen on"):
            try:
                self.request("ssap://com.webos.service.tvpower/power/turnOnScreen", timeout=5)
            except (LGError, OSError):
                pass
        return True

    def power_off(self) -> None:
        try:
            self.request("ssap://system/turnOff", timeout=4)
        except (LGOffline, LGResponseError):
            # Many TVs drop the socket before replying.
            pass
        finally:
            self.close()

    def get_power_state(self) -> str:
        payload = self.request("ssap://com.webos.service.tvpower/power/getPowerState")
        return str(payload.get("state", ""))

    # ------------------------------------------------------------------ apps
    def list_apps(self) -> List[Dict[str, Any]]:
        payload = self.request(
            "ssap://com.webos.applicationManager/listApps", timeout=10
        )
        apps = payload.get("apps") or []
        result = []
        for app in apps:
            if not isinstance(app, dict):
                continue
            app_id = app.get("id") or app.get("appId")
            if not app_id:
                continue
            result.append(
                {
                    "id": app_id,
                    "title": app.get("title") or app_id,
                    "icon": app.get("icon") or "",
                }
            )
        return result

    def launch(self, app_id: str) -> None:
        payload = self.request(
            "ssap://system.launcher/launch", {"id": app_id}, timeout=12
        )
        if payload.get("returnValue") is False:
            raise LGResponseError(
                f"TV could not launch {app_id!r}: "
                f"{payload.get('errorText') or payload.get('errorCode') or 'unknown error'}"
            )

    def close_app(self, app_id: str) -> None:
        self.request("ssap://system.launcher/close", {"id": app_id}, timeout=8)

    def foreground_app(self) -> Dict[str, Any]:
        return self.request("ssap://com.webos.applicationManager/getForegroundAppInfo")

    # ------------------------------------------------------------------ audio
    def get_volume(self) -> Dict[str, Any]:
        return self.request("ssap://audio/getVolume")

    def set_volume(self, volume: int) -> None:
        self.request("ssap://audio/setVolume", {"volume": int(volume)})

    def volume_up(self) -> None:
        self.request("ssap://audio/volumeUp")

    def volume_down(self) -> None:
        self.request("ssap://audio/volumeDown")

    def set_mute(self, mute: bool) -> None:
        self.request("ssap://audio/setMute", {"mute": bool(mute)})

    # ------------------------------------------------------------------ inputs
    def list_inputs(self) -> List[Dict[str, Any]]:
        payload = self.request("ssap://tv/getExternalInputList", timeout=8)
        devices = payload.get("devices") or []
        result = []
        for device in devices:
            if not isinstance(device, dict):
                continue
            input_id = device.get("id")
            if not input_id:
                continue
            result.append(
                {
                    "id": input_id,
                    "label": device.get("label") or input_id,
                    "connected": bool(device.get("connected")),
                    "icon": device.get("icon") or "",
                }
            )
        return result

    def switch_input(self, input_id: str) -> None:
        self.request("ssap://tv/switchInput", {"inputId": input_id}, timeout=8)

    # ------------------------------------------------------------------ remote
    def button(self, name: str) -> None:
        """Press a virtual remote button (UP, DOWN, ENTER, BACK, HOME, ...)."""
        payload = self.request(
            "ssap://com.webos.service.networkinput/getPointerInputSocket", timeout=6
        )
        socket_path = payload.get("socketPath")
        if not socket_path:
            raise LGError("TV did not return a pointer input socket")
        context = ssl._create_unverified_context() if socket_path.startswith("wss") else None
        try:
            pointer = connect(
                socket_path,
                ssl=context,
                open_timeout=5,
                close_timeout=2,
                max_size=None,
                ping_interval=None,
            )
        except (OSError, TimeoutError, WebSocketException) as exc:
            raise LGOffline(f"cannot open TV remote socket: {exc}") from exc
        try:
            pointer.send(json.dumps({"type": "button", "name": name}))
            time.sleep(0.06)
        finally:
            try:
                pointer.close()
            except Exception:
                pass

    def toast(self, message: str) -> None:
        self.request(
            "ssap://system.notifications/createToast", {"message": str(message)}
        )

    # ------------------------------------------------------------------ status
    def status(self) -> Dict[str, Any]:
        online = self.probe()
        if not self.client_key:
            return {
                "online": online,
                "paired": False,
                "power": None,
                "volume": None,
                "muted": None,
                "app": None,
                "app_title": None,
            }
        if not online:
            return {
                "online": False,
                "paired": True,
                "power": None,
                "volume": None,
                "muted": None,
                "app": None,
                "app_title": None,
            }
        try:
            power = self.request(
                "ssap://com.webos.service.tvpower/power/getPowerState", timeout=3
            ).get("state")
            volume_payload = self.get_volume()
            app_payload = self.foreground_app()
        except LGNotPaired as exc:
            return {
                "online": self.probe(),
                "paired": False,
                "error": str(exc),
                "power": None,
                "volume": None,
                "muted": None,
                "app": None,
                "app_title": None,
            }
        except (LGOffline, OSError) as exc:
            return {
                "online": False,
                "paired": True,
                "error": str(exc),
                "power": None,
                "volume": None,
                "muted": None,
                "app": None,
                "app_title": None,
            }
        except LGResponseError as exc:
            return {
                "online": True,
                "paired": True,
                "error": str(exc),
                "power": None,
                "volume": None,
                "muted": None,
                "app": None,
                "app_title": None,
            }
        return {
            "online": True,
            "paired": True,
            "power": power,
            "volume": volume_payload.get("volume"),
            "muted": volume_payload.get("muted"),
            "app": app_payload.get("appId"),
            "app_title": app_payload.get("appId"),
        }
