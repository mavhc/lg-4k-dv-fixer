"""Small helpers shared by the TV, receiver and server code."""

from __future__ import annotations

import ipaddress
import socket
import subprocess
import time
from datetime import datetime
from typing import Iterable, Iterator, List, Optional


def mac_to_bytes(mac: str) -> bytes:
    """Turn ``aa:bb:cc:dd:ee:ff`` into six bytes."""
    cleaned = mac.replace(":", "").replace("-", "").replace(".", "").strip()
    if len(cleaned) != 12:
        raise ValueError(f"invalid MAC address: {mac!r}")
    return bytes.fromhex(cleaned)


def send_wol(mac: str, ip: Optional[str] = None, repeat: int = 3) -> None:
    """Send a Wake-on-LAN magic packet.

    Broadcasts are sent on the global broadcast address and (when an IP is
    supplied) on the /24 broadcast address that contains that IP.  The packet
    is also unicast to the device, which some switches and Wi-Fi bridges need.
    """
    payload = b"\xff" * 6 + mac_to_bytes(mac) * 16
    targets = ["255.255.255.255"]
    if ip:
        try:
            network = ipaddress.ip_network(f"{ip}/24", strict=False)
            targets.append(str(network.broadcast_address))
        except ValueError:
            pass

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(repeat):
            for target in targets:
                for port in (9, 7):
                    try:
                        sock.sendto(payload, (target, port))
                    except OSError:
                        pass
            if ip:
                for port in (9, 7):
                    try:
                        sock.sendto(payload, (ip, port))
                    except OSError:
                        pass
            time.sleep(0.05)
    finally:
        sock.close()


def tcp_open(host: str, port: int, timeout: float = 0.8) -> bool:
    """Return True when a TCP connection can be established."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def local_ipv4_networks() -> List[ipaddress.IPv4Network]:
    """Best-effort list of non-loopback IPv4 networks on this machine."""
    networks: List[ipaddress.IPv4Network] = []
    try:
        output = subprocess.check_output(
            ["ip", "-4", "-o", "addr", "show"], text=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return networks

    for line in output.splitlines():
        parts = line.split()
        if "inet" not in parts:
            continue
        try:
            address = parts[parts.index("inet") + 1]
            interface = parts[1].rstrip(":")
            network = ipaddress.ip_interface(address).network
        except (ValueError, IndexError):
            continue
        if interface == "lo" or network.is_loopback:
            continue
        if interface.startswith(("docker", "br-", "veth", "virbr", "tun", "tap")):
            continue
        networks.append(network)
    return networks


def iter_hosts(network: ipaddress.IPv4Network, limit: int = 1024) -> Iterator[str]:
    """Yield host addresses, but cap huge networks so discovery stays sane."""
    for index, host in enumerate(network.hosts()):
        if index >= limit:
            break
        yield str(host)


def get_mac_from_neigh(ip: str) -> Optional[str]:
    """Read a MAC address from the kernel neighbour table (Linux)."""
    try:
        output = subprocess.check_output(
            ["ip", "neigh", "show", ip], text=True, timeout=3
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for part in output.split():
        if part.count(":") == 5:
            return part.lower()
    return None


def chunked(items: Iterable, size: int):
    chunk = []
    for item in items:
        chunk.append(item)
        if len(chunk) >= size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk
