"""Network discovery for LG TVs (SSDP) and Onkyo receivers (port 60128)."""

from __future__ import annotations

import ipaddress
import re
import socket
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, List, Optional

from .onkyo import OnkyoReceiver
from .util import get_mac_from_neigh, iter_hosts, local_ipv4_networks

SSDP_ADDRESS = ("239.255.255.250", 1900)
SSDP_MESSAGE = (
    "M-SEARCH * HTTP/1.1\r\n"
    "HOST: 239.255.255.250:1900\r\n"
    'MAN: "ssdp:discover"\r\n'
    "MX: 2\r\n"
    "ST: ssdp:all\r\n\r\n"
).encode("ascii")


def _parse_headers(text: str) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip().lower()
        if key:
            headers[key] = value.strip()
    return headers


def discover_lg(timeout: float = 4.0) -> List[Dict[str, Any]]:
    """Find LG webOS TVs that answer SSDP."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.settimeout(0.5)
    try:
        for _ in range(3):
            sock.sendto(SSDP_MESSAGE, SSDP_ADDRESS)
            time.sleep(0.15)

        deadline = time.time() + timeout
        found: Dict[str, Dict[str, Any]] = {}
        while time.time() < deadline:
            try:
                data, address = sock.recvfrom(65535)
            except socket.timeout:
                continue
            text = data.decode("utf-8", "replace")
            headers = _parse_headers(text)
            marker = " ".join(
                [
                    headers.get("server", ""),
                    headers.get("usn", ""),
                    headers.get("st", ""),
                ]
            ).lower()
            if not any(token in marker for token in ("lgtv", "webos", "lge-com", "lg electronics")):
                continue
            ip = address[0]
            found[ip] = {
                "ip": ip,
                "mac": get_mac_from_neigh(ip),
                "server": headers.get("server", ""),
                "usn": headers.get("usn", ""),
                "location": headers.get("location", ""),
            }
        return sorted(found.values(), key=lambda item: item["ip"])
    finally:
        sock.close()


def _onkyo_http_info(ip: str, timeout: float = 1.5) -> Dict[str, Any]:
    info: Dict[str, Any] = {}
    try:
        with urllib.request.urlopen(f"http://{ip}/info.cgi", timeout=timeout) as response:
            html = response.read(200_000).decode("utf-8", "replace")
    except Exception:
        return info
    model = re.search(r"\b(?:TX|HT|DTR|PR|VSX|Pioneer)-[A-Z0-9]+\b", html)
    if model:
        info["model"] = model.group(0)
    name = re.search(r"Friendly Name[^<]*</td>\s*<td[^>]*>\s*([^<]+)", html, re.I)
    if name:
        value = name.group(1).strip()
        if value and value.lower() not in ("&nbsp;", "none"):
            info["friendly_name"] = value
    return info


def _probe_onkyo(ip: str) -> Optional[Dict[str, Any]]:
    receiver = OnkyoReceiver(ip, timeout=1.5)
    if not receiver.probe(timeout=0.35):
        return None
    entry: Dict[str, Any] = {"ip": ip, "mac": get_mac_from_neigh(ip)}
    try:
        responses = receiver.transact(["PWRQSTN"], timeout=1.5)
    except Exception:
        responses = {}
    if responses:
        entry["eiscp"] = True
        entry["power"] = responses.get("PWR") == "01"
    else:
        entry["eiscp"] = False
        entry["power"] = None
    entry.update(_onkyo_http_info(ip))
    return entry


def discover_onkyo(
    networks: Optional[Iterable[ipaddress.IPv4Network]] = None,
    timeout: float = 0.35,
    max_workers: int = 128,
) -> List[Dict[str, Any]]:
    """Scan local subnets for Onkyo-family receivers on TCP 60128."""
    if networks is None:
        networks = local_ipv4_networks()
    hosts: List[str] = []
    for network in networks:
        hosts.extend(iter_hosts(network, limit=1024))
    if not hosts:
        return []

    def check(ip: str) -> Optional[Dict[str, Any]]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect((ip, 60128))
        except OSError:
            return None
        finally:
            sock.close()
        return _probe_onkyo(ip)

    results: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for entry in pool.map(check, hosts):
            if entry:
                results.append(entry)
    return sorted(results, key=lambda item: item["ip"])


def discover_all() -> Dict[str, List[Dict[str, Any]]]:
    with ThreadPoolExecutor(max_workers=2) as pool:
        lg_future = pool.submit(discover_lg)
        onkyo_future = pool.submit(discover_onkyo)
        return {"tv": lg_future.result(), "receiver": onkyo_future.result()}
