"""Onkyo / Integra eISCP client (TCP port 60128).

The wire format is a 16-byte header followed by an ISCP message::

    "ISCP" | header size (16) | data size | version (1) | reserved (3 bytes)
    "!1" + command + "\\r\\n"

Responses look like ``!1PWR01\\x1a\\r\\n``.  A single connection can carry
several commands; unsolicited status messages are ignored.
"""

from __future__ import annotations

import socket
import struct
import threading
import time
from typing import Any, Dict, Iterable, Optional

from .util import send_wol, tcp_open


class OnkyoError(Exception):
    """Base class for receiver errors."""


class OnkyoOffline(OnkyoError):
    """The receiver cannot be reached (or is in a deep standby)."""


def build_packet(command: str) -> bytes:
    """Wrap an ISCP command such as ``PWR01`` in an eISCP packet."""
    data = f"!1{command}\r\n".encode("ascii")
    return (
        b"ISCP"
        + struct.pack(">I", 16)
        + struct.pack(">I", len(data))
        + b"\x01\x00\x00\x00"
        + data
    )


def parse_packet(data: bytes) -> str:
    """Extract the ISCP message from a complete eISCP packet."""
    if len(data) < 16 or data[:4] != b"ISCP":
        raise OnkyoError("not an eISCP packet")
    size = struct.unpack(">I", data[8:12])[0]
    body = data[16 : 16 + size].decode("ascii", "replace")
    if body.startswith("!1"):
        body = body[2:]
    return body.rstrip("\x1a\r\n")


def parse_response(message: str) -> tuple[str, str]:
    """Split ``PWR01`` into ``("PWR", "01")``."""
    message = message.rstrip("\x1a\r\n")
    if message.startswith("!1"):
        message = message[2:]
    if len(message) < 3:
        return message, ""
    return message[:3], message[3:]


class OnkyoReceiver:
    def __init__(
        self,
        ip: str,
        port: int = 60128,
        mac: str = "",
        max_volume: int = 80,
        inputs: Optional[Dict[str, str]] = None,
        timeout: float = 2.5,
    ) -> None:
        self.ip = ip
        self.port = int(port)
        self.mac = mac
        self.max_volume = int(max_volume) or 80
        self.inputs = dict(inputs or {})
        self.timeout = float(timeout)
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ transport
    def probe(self, timeout: float = 0.8) -> bool:
        return tcp_open(self.ip, self.port, timeout=timeout)

    def _read_packet(self, sock: socket.socket, deadline: float) -> str:
        remaining = deadline - time.time()
        if remaining <= 0:
            raise TimeoutError
        sock.settimeout(max(0.05, remaining))
        header = b""
        while len(header) < 16:
            chunk = sock.recv(16 - len(header))
            if not chunk:
                raise OnkyoOffline("receiver closed the connection")
            header += chunk
        if header[:4] != b"ISCP":
            raise OnkyoError("receiver sent an invalid eISCP header")
        size = struct.unpack(">I", header[8:12])[0]
        if size > 1024 * 1024:
            raise OnkyoError("receiver sent an implausibly large packet")
        body = b""
        while len(body) < size:
            chunk = sock.recv(size - len(body))
            if not chunk:
                break
            body += chunk
        return body.decode("ascii", "replace")

    def transact(
        self, commands: Iterable[str], timeout: Optional[float] = None
    ) -> Dict[str, str]:
        """Send commands on one connection and return ``{prefix: value}``."""
        commands = list(commands)
        if not commands:
            return {}
        timeout = float(timeout or self.timeout)
        deadline = time.time() + timeout
        with self._lock:
            try:
                sock = socket.create_connection(
                    (self.ip, self.port), timeout=min(self.timeout, timeout)
                )
            except OSError as exc:
                raise OnkyoOffline(
                    f"cannot connect to receiver at {self.ip}:{self.port}: {exc}"
                ) from exc

            responses: Dict[str, str] = {}
            try:
                for command in commands:
                    sock.sendall(build_packet(command))
                pending = {command[:3] for command in commands}
                while pending and time.time() < deadline:
                    try:
                        message = self._read_packet(sock, deadline)
                    except TimeoutError:
                        break
                    prefix, value = parse_response(message)
                    if prefix in pending:
                        responses[prefix] = value
                        pending.discard(prefix)
            except (OSError, TimeoutError) as exc:
                raise OnkyoOffline(f"receiver connection failed: {exc}") from exc
            finally:
                try:
                    sock.close()
                except OSError:
                    pass
            return responses

    def _send(self, command: str, timeout: Optional[float] = None) -> Optional[str]:
        responses = self.transact([command], timeout=timeout)
        return responses.get(command[:3])

    def _query(self, command: str, timeout: Optional[float] = None) -> str:
        value = self._send(command, timeout=timeout)
        if value is None:
            raise OnkyoOffline(
                "receiver did not answer (it may be in standby with Network "
                "Control/Network Standby switched off)"
            )
        return value

    # ------------------------------------------------------------------ power
    def is_on(self, timeout: Optional[float] = None) -> bool:
        return self._query("PWRQSTN", timeout=timeout) == "01"

    def power_on(self) -> None:
        self._send("PWR01")

    def power_off(self) -> None:
        self._send("PWR00")

    def wake(self) -> None:
        if self.mac:
            send_wol(self.mac, ip=self.ip)

    def ensure_on(self, timeout: float = 30.0) -> bool:
        """Power the receiver on, using eISCP first and WoL as a fallback."""
        try:
            if self.is_on(timeout=1.5):
                return True
        except OnkyoOffline:
            pass

        # If Network Standby is enabled the receiver accepts this in standby.
        try:
            self.power_on()
        except OnkyoOffline:
            pass

        deadline = time.time() + timeout
        wol_sent = False
        while time.time() < deadline:
            try:
                if self.is_on(timeout=1.2):
                    return True
            except OnkyoOffline:
                pass
            if not wol_sent:
                self.wake()
                wol_sent = True
            time.sleep(2)

        raise OnkyoOffline(
            f"Receiver at {self.ip} did not wake up. On the receiver, enable "
            "Setup > Network > Network Control (Network Standby), or turn it on "
            "manually. Without that setting eISCP and Wake-on-LAN are unavailable "
            "while it is in standby."
        )

    # ------------------------------------------------------------------ inputs
    def get_input(self, timeout: Optional[float] = None) -> str:
        return self._query("SLIQSTN", timeout=timeout)

    def set_input(self, code: str) -> None:
        code = str(code).strip().upper()
        if not code:
            raise ValueError("input code must not be empty")
        self._send(f"SLI{code}")

    def input_name(self, code: Optional[str]) -> Optional[str]:
        if code is None:
            return None
        return self.inputs.get(code.upper(), code.upper())

    # ------------------------------------------------------------------ volume
    def get_volume_raw(self, timeout: Optional[float] = None) -> int:
        value = self._query("MVLQSTN", timeout=timeout)
        try:
            return int(value, 16)
        except ValueError as exc:
            raise OnkyoError(f"unexpected volume value: {value!r}") from exc

    def set_volume_raw(self, raw: int) -> None:
        raw = max(0, min(self.max_volume, int(raw)))
        self._send(f"MVL{raw:02X}")

    def set_volume_percent(self, percent: float) -> None:
        percent = max(0.0, min(100.0, float(percent)))
        self.set_volume_raw(round(percent / 100.0 * self.max_volume))

    def volume_up(self) -> None:
        self._send("MVLUP")

    def volume_down(self) -> None:
        self._send("MVLDOWN")

    def get_mute(self, timeout: Optional[float] = None) -> bool:
        return self._query("AMTQSTN", timeout=timeout) == "01"

    def set_mute(self, mute: bool) -> None:
        self._send("AMT01" if mute else "AMT00")

    def set_listening_mode(self, code: str) -> None:
        self._send(f"LMD{str(code).strip().upper()}")

    def get_listening_mode(self, timeout: Optional[float] = None) -> str:
        return self._query("LMDQSTN", timeout=timeout)

    # ------------------------------------------------------------------ status
    def status(self) -> Dict[str, Any]:
        responses = self.transact(
            ["PWRQSTN", "MVLQSTN", "SLIQSTN", "AMTQSTN", "LMDQSTN"],
            timeout=self.timeout,
        )
        if not responses:
            raise OnkyoOffline(
                "receiver did not answer (standby with Network Control off?)"
            )

        power = responses.get("PWR")
        volume: Optional[int] = None
        if "MVL" in responses:
            try:
                volume = int(responses["MVL"], 16)
            except ValueError:
                volume = None
        input_code = responses.get("SLI")
        muted = responses.get("AMT") == "01" if "AMT" in responses else None
        listening_mode = responses.get("LMD")

        return {
            "online": True,
            "power": power == "01" if power is not None else None,
            "volume": volume,
            "volume_percent": (
                round(volume / self.max_volume * 100) if volume is not None else None
            ),
            "max_volume": self.max_volume,
            "muted": muted,
            "input": input_code,
            "input_name": self.input_name(input_code),
            "listening_mode": listening_mode,
        }
