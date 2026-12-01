from __future__ import annotations

import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from avcontrol.config import DEFAULT_CONFIG, deep_merge, load_config, public_config
from avcontrol.demo import DemoReceiver, DemoTV
from avcontrol.manager import DeviceManager
from avcontrol.onkyo import (
    OnkyoReceiver,
    build_packet,
    parse_packet,
    parse_response,
)
from avcontrol.server import create_server
from avcontrol.util import mac_to_bytes


class TestEiscp(unittest.TestCase):
    def test_build_packet(self) -> None:
        packet = build_packet("PWR01")
        self.assertEqual(packet[:4], b"ISCP")
        self.assertEqual(packet[4:8], b"\x00\x00\x00\x10")
        self.assertEqual(packet[8:12], b"\x00\x00\x00\x09")
        self.assertEqual(packet[12:16], b"\x01\x00\x00\x00")
        self.assertEqual(packet[16:], b"!1PWR01\r\n")

    def test_parse_packet(self) -> None:
        packet = build_packet("PWRQSTN")
        self.assertEqual(parse_packet(packet), "PWRQSTN")

    def test_parse_response(self) -> None:
        self.assertEqual(parse_response("!1PWR01\x1a\r\n"), ("PWR", "01"))
        self.assertEqual(parse_response("MVL1F\x1a\r\n"), ("MVL", "1F"))

    def test_volume_conversion(self) -> None:
        receiver = OnkyoReceiver("127.0.0.1", max_volume=80)
        sent = []
        receiver._send = lambda command, timeout=None: sent.append(command)  # type: ignore[assignment]
        receiver.set_volume_percent(0)
        receiver.set_volume_percent(50)
        receiver.set_volume_percent(100)
        self.assertEqual(sent, ["MVL00", "MVL28", "MVL50"])

    def test_input_name(self) -> None:
        receiver = OnkyoReceiver(
            "127.0.0.1", inputs={"12": "TV (ARC)", "10": "BD/DVD"}
        )
        self.assertEqual(receiver.input_name("12"), "TV (ARC)")
        self.assertEqual(receiver.input_name("99"), "99")


class TestConfig(unittest.TestCase):
    def test_deep_merge_keeps_defaults(self) -> None:
        merged = deep_merge(DEFAULT_CONFIG, {"tv": {"ip": "10.0.0.2"}})
        self.assertEqual(merged["tv"]["ip"], "10.0.0.2")
        self.assertEqual(merged["tv"]["port"], DEFAULT_CONFIG["tv"]["port"])
        self.assertEqual(merged["receiver"]["ip"], DEFAULT_CONFIG["receiver"]["ip"])

    def test_public_config_hides_key(self) -> None:
        config = load_config()
        config["tv"]["client_key"] = "secret"
        public = public_config(config)
        self.assertNotIn("client_key", public["tv"])
        self.assertTrue(public["tv"]["paired"])

    def test_mac(self) -> None:
        self.assertEqual(mac_to_bytes("AA:BB:CC:DD:EE:FF"), bytes.fromhex("aabbccddeeff"))


class TestDemoDevices(unittest.TestCase):
    def test_demo_tv_and_receiver(self) -> None:
        tv = DemoTV({"Jellyfin": "jellyfin"})
        tv.launch("jellyfin")
        self.assertEqual(tv.status()["app"], "jellyfin")
        self.assertEqual(tv.status()["app_title"], "Jellyfin")

        receiver = DemoReceiver({"12": "TV (ARC)"}, max_volume=80)
        receiver.set_volume_percent(50)
        self.assertEqual(receiver.status()["volume"], 40)
        receiver.set_input("10")
        self.assertEqual(receiver.status()["input"], "10")


class TestManagerDemo(unittest.TestCase):
    def setUp(self) -> None:
        self.manager = DeviceManager(load_config(), demo=True)

    def tearDown(self) -> None:
        self.manager.close()

    def test_status(self) -> None:
        status = self.manager.status(force=True)
        self.assertTrue(status["tv"]["online"])
        self.assertTrue(status["receiver"]["online"])
        self.assertTrue(status["config"]["demo"])
        self.assertIn("jellyfin", [macro["name"] for macro in status["macros"]])

    def test_jellyfin_macro(self) -> None:
        state = self.manager.run_macro("jellyfin")
        self.assertTrue(state["ok"], state)
        self.assertEqual(self.manager.tv.status()["app"], "jellyfin")
        self.assertEqual(self.manager.receiver.status()["input"], "12")
        self.assertTrue(all(step["ok"] for step in state["steps"]))

    def test_macro_unknown(self) -> None:
        with self.assertRaises(KeyError):
            self.manager.run_macro("does-not-exist")


class TestServer(unittest.TestCase):
    def setUp(self) -> None:
        config = load_config()
        config["demo"] = True
        self.server, self.manager = create_server(
            config, demo=True, host="127.0.0.1", port=0
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.manager.close()
        self.thread.join(timeout=2)

    def get(self, path: str, headers=None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", headers=headers or {}
        )
        return urllib.request.urlopen(request, timeout=10)

    def test_index_and_status(self) -> None:
        with self.get("/") as response:
            self.assertEqual(response.status, 200)
            self.assertIn(b"AV Control", response.read())
        with self.get("/api/status") as response:
            data = json.loads(response.read())
        self.assertTrue(data["ok"])
        self.assertTrue(data["tv"]["online"])

    def test_macro_api(self) -> None:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/macro",
            data=json.dumps({"name": "jellyfin"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.loads(response.read())
        self.assertTrue(data["ok"])
        self.assertEqual(data["macro"]["name"], "jellyfin")

        # Wait for the background macro to finish.
        import time

        deadline = time.time() + 5
        while time.time() < deadline:
            with self.get("/api/status") as response:
                status = json.loads(response.read())
            if not status["macro"]["running"]:
                break
            time.sleep(0.1)
        self.assertFalse(status["macro"]["running"])
        self.assertTrue(status["macro"]["ok"], status["macro"])


class TestAuth(unittest.TestCase):
    def setUp(self) -> None:
        config = load_config()
        config["demo"] = True
        config["server"]["token"] = "hunter2"
        self.server, self.manager = create_server(
            config, demo=True, host="127.0.0.1", port=0
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.manager.close()
        self.thread.join(timeout=2)

    def test_token_required(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/api/status", timeout=5
            )
        self.assertEqual(caught.exception.code, 401)

        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/status",
            headers={"X-Auth-Token": "hunter2"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)


if __name__ == "__main__":
    unittest.main()
