"""High-level device manager used by both the CLI and the web server."""

from __future__ import annotations

import copy
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

from .config import save_config
from .demo import DemoReceiver, DemoTV
from .lg import LGError, LGNotPaired, LGOffline, LGTV
from .onkyo import OnkyoError, OnkyoOffline, OnkyoReceiver
from .util import now_iso


class DeviceManager:
    def __init__(self, config: Dict[str, Any], demo: bool = False) -> None:
        self.config = config
        self._force_demo = bool(demo)
        self.demo = bool(self._force_demo or config.get("demo"))
        self._cache: Optional[Dict[str, Any]] = None
        self._cache_time = 0.0
        self._cache_lock = threading.Lock()
        self._macro_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._pair_lock = threading.Lock()
        self._macro_state: Dict[str, Any] = {
            "running": False,
            "name": None,
            "label": None,
            "steps": [],
            "ok": None,
            "error": None,
            "started": None,
            "finished": None,
        }
        self._build_clients()

    # ------------------------------------------------------------------ setup
    def _build_clients(self) -> None:
        tv_config = self.config["tv"]
        receiver_config = self.config["receiver"]
        if self.demo:
            self.tv: Any = DemoTV(tv_config.get("apps", {}), ip=str(tv_config.get("ip", "demo-tv")))
            self.receiver: Any = DemoReceiver(
                receiver_config.get("inputs", {}),
                int(receiver_config.get("max_volume", 80)),
                ip=str(receiver_config.get("ip", "demo-receiver")),
            )
            return

        self.tv = LGTV(
            ip=str(tv_config.get("ip", "")),
            client_key=str(tv_config.get("client_key", "")),
            mac=str(tv_config.get("mac", "")),
            port=int(tv_config.get("port", 3000)),
            protocol=str(tv_config.get("protocol", "ws")),
        )
        self.receiver = OnkyoReceiver(
            ip=str(receiver_config.get("ip", "")),
            port=int(receiver_config.get("port", 60128)),
            mac=str(receiver_config.get("mac", "")),
            max_volume=int(receiver_config.get("max_volume", 80)),
            inputs=receiver_config.get("inputs", {}),
        )

    def close(self) -> None:
        try:
            self.tv.close()
        except Exception:
            pass

    def reconfigure(self, config: Dict[str, Any]) -> None:
        with self._cache_lock:
            self.close()
            self.config = config
            self.demo = bool(self._force_demo or config.get("demo"))
            self._build_clients()
            self._cache = None
            self._cache_time = 0.0

    def invalidate(self) -> None:
        with self._cache_lock:
            self._cache = None
            self._cache_time = 0.0

    # ------------------------------------------------------------------ status
    def _tv_status(self) -> Dict[str, Any]:
        name = str(self.config["tv"].get("name", "LG TV"))
        try:
            status = self.tv.status()
        except Exception as exc:  # defensive: status must never 500
            status = {
                "online": False,
                "paired": bool(getattr(self.tv, "client_key", "")),
                "error": str(exc),
            }
        status["name"] = name
        status["ip"] = str(self.config["tv"].get("ip", ""))
        return status

    def _receiver_status(self) -> Dict[str, Any]:
        name = str(self.config["receiver"].get("name", "Receiver"))
        try:
            status = self.receiver.status()
        except Exception as exc:
            status = {"online": False, "error": str(exc)}
        status["name"] = name
        status["ip"] = str(self.config["receiver"].get("ip", ""))
        return status

    def status(self, force: bool = False) -> Dict[str, Any]:
        with self._cache_lock:
            if (
                not force
                and self._cache is not None
                and time.time() - self._cache_time < 2.0
            ):
                return copy.deepcopy(self._cache)

        with ThreadPoolExecutor(max_workers=2) as pool:
            tv_future = pool.submit(self._tv_status)
            receiver_future = pool.submit(self._receiver_status)
            tv_status = tv_future.result()
            receiver_status = receiver_future.result()

        macros = []
        for name, macro in self.config.get("macros", {}).items():
            macros.append(
                {
                    "name": name,
                    "label": macro.get("label", name),
                    "icon": macro.get("icon", ""),
                    "description": macro.get("description", ""),
                }
            )

        result = {
            "ok": True,
            "tv": tv_status,
            "receiver": receiver_status,
            "macro": self.macro_state(),
            "macros": macros,
            "config": {
                "tv_apps": self.config["tv"].get("apps", {}),
                "receiver_inputs": self.config["receiver"].get("inputs", {}),
                "default_input": self.config["receiver"].get("default_input", ""),
                "default_volume": self.config["receiver"].get("default_volume", 35),
                "max_volume": self.config["receiver"].get("max_volume", 80),
                "tv_paired": bool(getattr(self.tv, "client_key", "")),
                "demo": self.demo,
            },
            "server": {
                "demo": self.demo,
                "version": "0.1.0",
            },
        }
        with self._cache_lock:
            self._cache = copy.deepcopy(result)
            self._cache_time = time.time()
        return result

    def macro_state(self) -> Dict[str, Any]:
        with self._state_lock:
            return copy.deepcopy(self._macro_state)

    # ------------------------------------------------------------------ pairing
    def pair_tv(self, timeout: float = 90.0) -> str:
        if self.demo:
            return "demo"
        with self._pair_lock:
            tv_config = self.config["tv"]
            try:
                self.tv.close()
            except Exception:
                pass
            client = LGTV(
                ip=str(tv_config.get("ip", "")),
                mac=str(tv_config.get("mac", "")),
                port=int(tv_config.get("port", 3000)),
                protocol=str(tv_config.get("protocol", "ws")),
            )
            key = client.pair(timeout=timeout)
            tv_config["client_key"] = key
            save_config(self.config)
            self._build_clients()
            self.invalidate()
            return key

    # ------------------------------------------------------------------ commands
    def tv_power(self, on: bool) -> None:
        if on:
            self.tv.ensure_on(timeout=float(self.config["tv"].get("wake_timeout", 35)))
        else:
            self.tv.power_off()
        self.invalidate()

    def tv_launch(self, app_id: str) -> None:
        self.tv.launch(app_id)
        self.invalidate()

    def tv_volume(self, volume: Optional[int] = None, delta: Optional[int] = None, mute: Optional[bool] = None) -> None:
        if mute is not None:
            self.tv.set_mute(bool(mute))
        if delta:
            for _ in range(abs(int(delta))):
                if delta > 0:
                    self.tv.volume_up()
                else:
                    self.tv.volume_down()
        if volume is not None:
            self.tv.set_volume(int(volume))
        self.invalidate()

    def tv_button(self, name: str) -> None:
        self.tv.button(name)
        self.invalidate()

    def tv_input(self, input_id: str) -> None:
        self.tv.switch_input(input_id)
        self.invalidate()

    def tv_toast(self, message: str) -> None:
        self.tv.toast(message)

    def tv_apps(self) -> List[Dict[str, Any]]:
        return self.tv.list_apps()

    def tv_inputs(self) -> List[Dict[str, Any]]:
        return self.tv.list_inputs()

    def receiver_power(self, on: bool) -> None:
        if on:
            self.receiver.ensure_on(
                timeout=float(self.config["receiver"].get("wake_timeout", 30))
            )
        else:
            self.receiver.power_off()
        self.invalidate()

    def receiver_volume(
        self,
        percent: Optional[float] = None,
        raw: Optional[int] = None,
        delta: Optional[int] = None,
    ) -> None:
        if delta:
            for _ in range(abs(int(delta))):
                if delta > 0:
                    self.receiver.volume_up()
                else:
                    self.receiver.volume_down()
        if raw is not None:
            self.receiver.set_volume_raw(int(raw))
        if percent is not None:
            self.receiver.set_volume_percent(float(percent))
        self.invalidate()

    def receiver_mute(self, mute: bool) -> None:
        self.receiver.set_mute(bool(mute))
        self.invalidate()

    def receiver_input(self, code: str) -> None:
        self.receiver.set_input(code)
        self.invalidate()

    # ------------------------------------------------------------------ macros
    @staticmethod
    def _describe_step(step: Dict[str, Any]) -> str:
        device = str(step.get("device", ""))
        action = str(step.get("action", ""))
        value = step.get("value")
        if device == "delay":
            return f"Wait {step.get('seconds', value or 1)}s"
        if device == "tv":
            return {
                "on": "TV: power on",
                "off": "TV: power off",
                "launch": f"TV: open {value}",
                "close": f"TV: close {value}",
                "input": f"TV: input {value}",
                "button": f"TV: press {value}",
                "toast": "TV: show message",
                "volume": f"TV: volume {value}",
                "mute": f"TV: mute {value}",
            }.get(action, f"TV: {action} {value or ''}").strip()
        if device == "receiver":
            return {
                "on": "Receiver: power on",
                "off": "Receiver: power off",
                "input": f"Receiver: input {value}",
                "volume": f"Receiver: volume {value}%",
                "raw_volume": f"Receiver: volume {value}",
                "mute": f"Receiver: mute {value}",
                "listening_mode": f"Receiver: listening mode {value}",
            }.get(action, f"Receiver: {action} {value or ''}").strip()
        return f"{device or 'unknown'}: {action}"

    def _run_step(self, step: Dict[str, Any]) -> None:
        device = str(step.get("device", ""))
        action = str(step.get("action", ""))
        value = step.get("value")

        if device == "delay":
            seconds = step.get("seconds", value if value is not None else 1)
            time.sleep(max(0.0, float(seconds)))
            return

        if device == "tv":
            if action == "on":
                self.tv.ensure_on(timeout=float(self.config["tv"].get("wake_timeout", 35)))
            elif action == "off":
                self.tv.power_off()
            elif action == "launch":
                self.tv.launch(str(value))
            elif action == "close":
                self.tv.close_app(str(value))
            elif action == "input":
                self.tv.switch_input(str(value))
            elif action == "button":
                self.tv.button(str(value))
            elif action == "toast":
                self.tv.toast(str(value))
            elif action == "volume":
                self.tv.set_volume(int(value))
            elif action == "mute":
                self.tv.set_mute(bool(value))
            else:
                raise ValueError(f"unknown TV action: {action}")
            return

        if device == "receiver":
            if action == "on":
                self.receiver.ensure_on(
                    timeout=float(self.config["receiver"].get("wake_timeout", 30))
                )
            elif action == "off":
                self.receiver.power_off()
            elif action == "input":
                self.receiver.set_input(str(value))
            elif action == "volume":
                self.receiver.set_volume_percent(float(value))
            elif action == "raw_volume":
                self.receiver.set_volume_raw(int(value))
            elif action == "mute":
                self.receiver.set_mute(bool(value))
            elif action == "listening_mode":
                self.receiver.set_listening_mode(str(value))
            else:
                raise ValueError(f"unknown receiver action: {action}")
            return

        raise ValueError(f"unknown macro device: {device!r}")

    def _execute_macro(self, name: str) -> None:
        macro = self.config.get("macros", {}).get(name)
        if not macro:
            with self._state_lock:
                self._macro_state.update(
                    {
                        "running": False,
                        "ok": False,
                        "error": f"unknown macro: {name}",
                        "finished": now_iso(),
                    }
                )
            return

        stop_on_error = bool(macro.get("stop_on_error", False))
        for step in macro.get("steps", []):
            label = self._describe_step(step)
            entry = {
                "step": label,
                "ok": True,
                "error": None,
                "time": now_iso(),
            }
            try:
                self._run_step(step)
            except (LGError, OnkyoError, OSError, ValueError) as exc:
                entry["ok"] = False
                entry["error"] = str(exc)
            except Exception as exc:  # keep the macro log useful
                entry["ok"] = False
                entry["error"] = f"{type(exc).__name__}: {exc}"

            with self._state_lock:
                self._macro_state["steps"].append(entry)
            if not entry["ok"] and stop_on_error:
                break

        with self._state_lock:
            steps = self._macro_state["steps"]
            self._macro_state["running"] = False
            self._macro_state["ok"] = all(item["ok"] for item in steps)
            self._macro_state["finished"] = now_iso()
        self.invalidate()

    def _begin_macro(self, name: str) -> None:
        macro = self.config.get("macros", {}).get(name)
        if not macro:
            raise KeyError(f"unknown macro: {name}")
        with self._state_lock:
            self._macro_state = {
                "running": True,
                "name": name,
                "label": macro.get("label", name),
                "steps": [],
                "ok": None,
                "error": None,
                "started": now_iso(),
                "finished": None,
            }
        self.invalidate()

    def run_macro(self, name: str) -> Dict[str, Any]:
        """Run a macro synchronously (used by the CLI)."""
        with self._macro_lock:
            if self._macro_state.get("running"):
                raise RuntimeError("a macro is already running")
            self._begin_macro(name)
            self._execute_macro(name)
        return self.macro_state()

    def start_macro(self, name: str) -> Dict[str, Any]:
        """Start a macro in the background (used by the web UI)."""
        with self._macro_lock:
            if self._macro_state.get("running"):
                raise RuntimeError("a macro is already running")
            self._begin_macro(name)
            thread = threading.Thread(
                target=self._execute_macro, args=(name,), daemon=True, name=f"macro-{name}"
            )
            thread.start()
        return self.macro_state()

    # ------------------------------------------------------------------ settings
    def update_settings(self, payload: Dict[str, Any]) -> None:
        tv_update = payload.get("tv") or {}
        receiver_update = payload.get("receiver") or {}

        for key in ("name", "ip", "mac", "protocol"):
            if key in tv_update and tv_update[key] is not None:
                self.config["tv"][key] = str(tv_update[key]).strip()
        if "port" in tv_update:
            self.config["tv"]["port"] = int(tv_update["port"])
        if "wake_timeout" in tv_update:
            self.config["tv"]["wake_timeout"] = max(5, int(tv_update["wake_timeout"]))

        for key in ("name", "ip", "mac"):
            if key in receiver_update and receiver_update[key] is not None:
                self.config["receiver"][key] = str(receiver_update[key]).strip()
        if "port" in receiver_update:
            self.config["receiver"]["port"] = int(receiver_update["port"])
        if "wake_timeout" in receiver_update:
            self.config["receiver"]["wake_timeout"] = max(5, int(receiver_update["wake_timeout"]))
        if "max_volume" in receiver_update:
            self.config["receiver"]["max_volume"] = max(1, min(100, int(receiver_update["max_volume"])))
        if "default_input" in receiver_update:
            self.config["receiver"]["default_input"] = str(receiver_update["default_input"]).strip().upper()
        if "default_volume" in receiver_update:
            self.config["receiver"]["default_volume"] = max(0, min(100, int(receiver_update["default_volume"])))

        apps = payload.get("apps")
        if isinstance(apps, dict):
            cleaned = {}
            for label, app_id in apps.items():
                label = str(label).strip()
                app_id = str(app_id).strip()
                if label and app_id:
                    cleaned[label] = app_id
            self.config["tv"]["apps"] = cleaned

        if not self.demo:
            save_config(self.config)
        self.reconfigure(self.config)
