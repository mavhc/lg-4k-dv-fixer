"""Tiny threaded HTTP server and JSON API for the AV control page."""

from __future__ import annotations

import json
import mimetypes
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .config import public_config
from .lg import (
    LGError,
    LGNotPaired,
    LGOffline,
    LGPairingBusy,
    LGResponseError,
)
from .manager import DeviceManager
from .onkyo import OnkyoError, OnkyoOffline

WEB_ROOT = Path(__file__).resolve().parent / "web"


class AVRequestHandler(BaseHTTPRequestHandler):
    server_version = "AVControl/0.1"
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------------ helpers
    @property
    def manager(self) -> DeviceManager:
        return self.server.manager  # type: ignore[attr-defined]

    def _token(self) -> str:
        return str(self.manager.config.get("server", {}).get("token", "") or "")

    def _authorized(self, parsed) -> bool:
        expected = self._token()
        if not expected:
            return True
        supplied = self.headers.get("X-Auth-Token", "")
        if not supplied:
            values = parse_qs(parsed.query).get("token", [])
            supplied = values[0] if values else ""
        if not supplied:
            auth = self.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                supplied = auth[7:].strip()
        return supplied == expected

    def _json(self, code: int, payload: Dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _error(self, exc: Exception) -> None:
        if isinstance(exc, (LGNotPaired, LGPairingBusy, RuntimeError)):
            code = 409
        elif isinstance(exc, (LGOffline, OnkyoOffline)):
            code = 503
        elif isinstance(exc, (LGError, OnkyoError)):
            code = 502
        elif isinstance(exc, (ValueError, KeyError)):
            code = 400
        elif isinstance(exc, PermissionError):
            code = 403
        else:
            code = 500
        message = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
        self._json(code, {"ok": False, "error": str(message)})

    def _body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        if length > 2_000_000:
            raise ValueError("request body too large")
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("JSON body must be an object")
        return payload

    # ------------------------------------------------------------------ HTTP
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/api/"):
            self._serve_static(parsed.path)
            return
        if not self._authorized(parsed):
            self._json(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            self._handle_get(parsed.path, parse_qs(parsed.query))
        except Exception as exc:
            self._error(exc)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not self._authorized(parsed):
            self._json(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            payload = self._body()
            self._handle_post(parsed.path, payload)
        except Exception as exc:
            self._error(exc)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Allow", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ------------------------------------------------------------------ API
    def _handle_get(self, path: str, query: Dict[str, list]) -> None:
        if path == "/api/status":
            force = (query.get("force") or ["0"])[0] in ("1", "true", "yes")
            self._json(200, self.manager.status(force=force))
            return
        if path == "/api/config":
            self._json(200, {"ok": True, "config": public_config(self.manager.config)})
            return
        if path == "/api/tv/apps":
            self._json(200, {"ok": True, "apps": self.manager.tv_apps()})
            return
        if path == "/api/tv/inputs":
            self._json(200, {"ok": True, "inputs": self.manager.tv_inputs()})
            return
        if path == "/api/ping":
            self._json(200, {"ok": True})
            return
        self._json(404, {"ok": False, "error": "unknown API endpoint"})

    def _handle_post(self, path: str, payload: Dict[str, Any]) -> None:
        if path == "/api/tv/pair":
            self.manager.pair_tv(timeout=float(payload.get("timeout", 90)))
            self._json(200, {"ok": True, "paired": True})
            return
        if path == "/api/tv/power":
            self.manager.tv_power(bool(payload.get("on")))
            self._json(200, {"ok": True})
            return
        if path == "/api/tv/launch":
            app_id = payload.get("app") or payload.get("id")
            if not app_id:
                raise ValueError("missing app id")
            self.manager.tv_launch(str(app_id))
            self._json(200, {"ok": True})
            return
        if path == "/api/tv/volume":
            self.manager.tv_volume(
                volume=payload.get("volume"),
                delta=payload.get("delta"),
                mute=payload.get("mute"),
            )
            self._json(200, {"ok": True})
            return
        if path == "/api/tv/button":
            name = payload.get("name")
            if not name:
                raise ValueError("missing button name")
            self.manager.tv_button(str(name))
            self._json(200, {"ok": True})
            return
        if path == "/api/tv/input":
            input_id = payload.get("input") or payload.get("id")
            if not input_id:
                raise ValueError("missing input id")
            self.manager.tv_input(str(input_id))
            self._json(200, {"ok": True})
            return
        if path == "/api/tv/toast":
            self.manager.tv_toast(str(payload.get("message", "")))
            self._json(200, {"ok": True})
            return
        if path == "/api/receiver/power":
            self.manager.receiver_power(bool(payload.get("on")))
            self._json(200, {"ok": True})
            return
        if path == "/api/receiver/volume":
            self.manager.receiver_volume(
                percent=payload.get("percent"),
                raw=payload.get("raw"),
                delta=payload.get("delta"),
            )
            self._json(200, {"ok": True})
            return
        if path == "/api/receiver/mute":
            self.manager.receiver_mute(bool(payload.get("mute")))
            self._json(200, {"ok": True})
            return
        if path == "/api/receiver/input":
            code = payload.get("input") or payload.get("code")
            if code is None:
                raise ValueError("missing input code")
            self.manager.receiver_input(str(code))
            self._json(200, {"ok": True})
            return
        if path == "/api/macro":
            name = payload.get("name")
            if not name:
                raise ValueError("missing macro name")
            state = self.manager.start_macro(str(name))
            self._json(200, {"ok": True, "macro": state})
            return
        if path == "/api/settings":
            self.manager.update_settings(payload)
            self._json(
                200,
                {"ok": True, "config": public_config(self.manager.config)},
            )
            return
        self._json(404, {"ok": False, "error": "unknown API endpoint"})

    # ------------------------------------------------------------------ static
    def _serve_static(self, path: str) -> None:
        if path in ("", "/"):
            path = "/index.html"
        relative = path.lstrip("/")
        candidate = (self.server.web_root / relative).resolve()  # type: ignore[attr-defined]
        root = self.server.web_root.resolve()  # type: ignore[attr-defined]
        try:
            candidate.relative_to(root)
        except ValueError:
            self._json(403, {"ok": False, "error": "forbidden"})
            return
        if not candidate.is_file():
            self._json(404, {"ok": False, "error": "not found"})
            return
        content_type, _ = mimetypes.guess_type(str(candidate))
        content_type = content_type or "application/octet-stream"
        if content_type.startswith("text/") or content_type in (
            "application/javascript",
            "application/json",
            "image/svg+xml",
        ):
            content_type += "; charset=utf-8"
        data = candidate.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ------------------------------------------------------------------ logging
    def log_message(self, format: str, *args: Any) -> None:
        if self.path.startswith("/api/"):
            sys.stderr.write(
                f"[avcontrol] {self.address_string()} {format % args}\n"
            )


def create_server(
    config: Dict[str, Any],
    demo: bool = False,
    host: Optional[str] = None,
    port: Optional[int] = None,
) -> Tuple[ThreadingHTTPServer, DeviceManager]:
    manager = DeviceManager(config, demo=demo)
    server = ThreadingHTTPServer(
        (
            host if host is not None else str(config["server"].get("host", "0.0.0.0")),
            int(port if port is not None else config["server"].get("port", 8765)),
        ),
        AVRequestHandler,
    )
    server.daemon_threads = True
    server.manager = manager  # type: ignore[attr-defined]
    server.web_root = WEB_ROOT  # type: ignore[attr-defined]
    return server, manager


def _display_hosts() -> list[str]:
    hosts = ["127.0.0.1"]
    try:
        output = subprocess.check_output(["hostname", "-I"], text=True, timeout=3)
        for value in output.split():
            if ":" not in value and value not in hosts:
                hosts.append(value)
    except Exception:
        pass
    return hosts


def serve(
    config: Dict[str, Any],
    demo: bool = False,
    host: Optional[str] = None,
    port: Optional[int] = None,
) -> None:
    server, manager = create_server(config, demo=demo, host=host, port=port)
    actual_host, actual_port = server.server_address[:2]
    print(f"AV Control listening on {actual_host}:{actual_port}")
    for address in _display_hosts():
        print(f"  http://{address}:{actual_port}/")
    if demo:
        print("  demo mode: no real devices are touched")
    if manager.config.get("server", {}).get("token"):
        print("  access token is required (X-Auth-Token header or ?token=...)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        server.server_close()
        manager.close()
