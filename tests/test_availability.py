import errno
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import product
import json
import os
from pathlib import Path
import socket
import subprocess
from threading import Event, Lock, Thread
import unittest
from unittest.mock import patch

from rdpterminal.availability import Availability, AvailabilityError, Inventory, Result, indicator, ping, resolve
from rdpterminal.storage import Storage
from tests.test_app import ADMIN, HEADERS, HttpFixture
from tests.test_transport import wait_for

TOKEN = "fixture-private-token"
MAC = "02:11:22:33:44:55"
OTHER_MAC = "02:AA:BB:CC:DD:EE"
IP = "192.0.2.11"
OTHER_IP = "192.0.2.12"


def device(mac=MAC, ip=IP, **presence):
    return {"devMac": mac, "devLastIP": ip, **(presence or {"devPresentLastScan": 1})}


def payload(*devices, **metadata):
    return json.dumps({"success": True, "devices": list(devices), **metadata}).encode()


class NetAlertXHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get("Authorization")))
        if self.server.delay:
            self.server.delay.wait(4)
        status = self.server.status if self.headers.get("Authorization") == f"Bearer {TOKEN}" else 403
        self.send_response(status)
        if self.server.location:
            self.send_header("Location", self.server.location)
        body = self.server.body
        self.send_header("Content-Length", str(self.server.length if self.server.length is not None else len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def log_message(self, *args):
        pass


class MockNetAlertX(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), NetAlertXHandler)
        self.requests = []
        self.body = payload(device(), device(OTHER_MAC, OTHER_IP, devStatus="Off-line"))
        self.status = 200
        self.location = ""
        self.length = None
        self.delay = None
        self.thread = Thread(target=self.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server_port}/api/v1"

    def close(self):
        self.shutdown()
        self.thread.join()
        self.server_close()


class ProbeTests(unittest.TestCase):
    def test_indicators_cover_all_source_combinations_and_owner_precedence(self):
        values = ["online", "offline", "unknown", None]
        expected = [
            ["online", "online", "online", "online"],
            ["online", "offline", "unknown", "offline"],
            ["online", "unknown", "unknown", "unknown"],
            ["online", "offline", "unknown", "unknown"],
        ]
        for (x, a), (y, b) in product(enumerate(values), repeat=2):
            sources = {name: {"state": state} for name, state in zip(("ping", "netalertx"), (a, b)) if state}
            with self.subTest(ping=a, netalertx=b):
                self.assertEqual(indicator("disconnected", sources), expected[x][y])
                self.assertEqual(indicator("connected", sources), "connected")
                self.assertEqual(indicator("connecting", sources), "connecting")

    def test_inventory_identity_and_presence(self):
        inventory = Inventory(payload(
            device("0211.2233.4455", IP, devPresentLastScan=1, devStatus="archived"),
            {"devMAC": OTHER_MAC, "devIP": OTHER_IP, "devStatus": "Down", "devPrimaryIPv6": "2001:db8::11"},
            device("02:33:44:55:66:77", "192.0.2.16", devStatus="flapping"),
            device("Internet", "192.0.2.1"),
        ))
        self.assertEqual(inventory.match("ignored.example.test", MAC).result.state, "online")
        self.assertEqual(inventory.match("2001:0db8::11").result.state, "offline")
        self.assertEqual(inventory.match("192.0.2.16").result.state, "unknown")
        with self.assertRaisesRegex(AvailabilityError, "No NetAlertX device"):
            inventory.match(IP, "02:01:02:03:04:05")
        with self.assertRaisesRegex(AvailabilityError, "no valid MAC"):
            inventory.match("192.0.2.1")
        with self.assertRaisesRegex(AvailabilityError, "complete IP"):
            inventory.match("192.0.2")
        with patch("rdpterminal.availability.resolve", return_value=[IP, "2001:db8::999"]):
            self.assertEqual(inventory.match("desktop.example.test").mac, MAC)
        with patch("rdpterminal.availability.resolve", return_value=[IP, OTHER_IP]):
            with self.assertRaisesRegex(AvailabilityError, "Multiple"):
                inventory.match("desktop.example.test")
        with self.assertRaisesRegex(AvailabilityError, "Multiple"):
            Inventory(payload(device(), device(OTHER_MAC, IP))).match(IP)
        with self.assertRaisesRegex(AvailabilityError, "more than once"):
            Inventory(payload(device(), device(MAC, OTHER_IP))).match(IP)
        for malformed in (payload(device(), count=2), payload({"devLastIP": IP}), b'{"devices": []}'):
            with self.assertRaises(AvailabilityError):
                Inventory(malformed)

    def test_bounded_dns_and_ping_failures(self):
        self.assertIn("127.0.0.1", resolve("localhost"))
        with self.assertRaisesRegex(AvailabilityError, "unsupported"):
            resolve("--help")
        with patch("rdpterminal.availability.subprocess.run", side_effect=subprocess.TimeoutExpired("dns", 2)):
            with self.assertRaisesRegex(AvailabilityError, "DNS lookup timed out"):
                resolve("desktop.example.test")
        with patch("rdpterminal.availability.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 2, b"", b"")
            self.assertEqual(ping("desktop.example.test").state, "unknown")
            self.assertEqual(run.call_count, 1)
            self.assertLessEqual(run.call_args.kwargs["timeout"], 2)
        cases = [
            (subprocess.CompletedProcess([], 0, b"", b""), "online"),
            (subprocess.CompletedProcess([], 1, b"1 packets transmitted, 0 received", b""), "offline"),
            (subprocess.CompletedProcess([], 1, b"", b"Permission denied"), "unknown"),
            (subprocess.CompletedProcess([], 2, b"", b"Network unreachable"), "unknown"),
            (FileNotFoundError(), "unknown"), (PermissionError(), "unknown"),
            (subprocess.TimeoutExpired("ping", 2), "unknown"),
        ]
        for outcome, expected in cases:
            with self.subTest(outcome=outcome), patch("rdpterminal.availability.subprocess.run") as run:
                if isinstance(outcome, Exception):
                    run.side_effect = outcome
                else:
                    run.return_value = outcome
                self.assertEqual(ping("2001:db8::11").state, expected)
                self.assertEqual(run.call_args.args[0][-2:], ["--", "2001:db8::11"])
                self.assertNotIn("shell", run.call_args.kwargs)


class MonitoringTests(HttpFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.net = MockNetAlertX()
        self.addCleanup(self.net.close)
        self.api_settings = {"netalertx_url": self.net.url, "netalertx_token": TOKEN}

    def target(self, name, host, **monitoring):
        target = {"name": name, "host": host, "username": "operator", **monitoring}
        code, data, _ = self.request("/api/targets", target)
        self.assertEqual(code, 200, data)
        return next(item for item in data["targets"] if item["name"] == name)

    def get_target(self, target_id):
        return next(target for target in self.request("/api/state")[1]["targets"] if target["id"] == target_id)

    def test_defaults_and_migration_keep_probes_disabled(self):
        self.assertEqual(self.request("/api/targets/retrieve-mac", {"host": IP})[0], 401)
        self.assertEqual(self.request("/api/settings/test-netalertx", self.api_settings)[0], 401)
        self.login()
        settings = self.request("/api/state")[1]["settings"]
        self.assertEqual((settings["ping_interval"], settings["netalertx_interval"]), (30, 60))
        self.assertFalse(settings["has_netalertx_token"])
        target = self.target("Existing", IP)
        self.assertEqual((target["monitor_ping"], target["monitor_netalertx"]), (0, 0))
        self.assertEqual(target["availability"], {"indicator": "unknown", "sources": {}})
        with self.storage.connection() as db:
            for field in ("monitor_ping", "monitor_netalertx"):
                db.execute(f"ALTER TABLE targets DROP COLUMN {field}")
        old = Storage(self.directory).inventory()["targets"][0]
        new = Storage(self.directory).inventory()["targets"][0]
        self.assertEqual(old, new)
        self.assertEqual((old["monitor_ping"], old["monitor_netalertx"]), (0, 0))
        self.assertEqual(self.net.requests, [])

    def test_test_connection_uses_draft_and_validates_without_exposing_or_saving_token(self):
        self.login()
        self.assertEqual(self.request("/api/settings/test-netalertx", self.api_settings)[:2], (200, {"devices": 2}))
        path, auth = self.net.requests[-1]
        self.assertEqual((path, auth), ("/api/v1/devices", f"Bearer {TOKEN}"))
        self.assertIsNone(self.storage.get_setting("netalertx_url"))
        self.assertIsNone(self.storage.get_setting("netalertx_token"))
        code, response, _ = self.request("/api/settings", self.api_settings)
        self.assertEqual(code, 200)
        self.assertNotIn(TOKEN, json.dumps(response))
        self.assertNotIn(TOKEN, self.request("/")[1])
        encrypted = self.storage.get_setting("netalertx_token")
        self.assertNotIn(TOKEN.encode(), self.storage.path.read_bytes())
        self.assertEqual(self.storage.cipher.decrypt(encrypted).decode(), TOKEN)
        self.assertEqual(self.storage.availability_preferences(include_token=True)["netalertx_token"], TOKEN)
        self.assertEqual(self.request("/api/settings", {"theme": "light", "netalertx_token": ""})[0], 200)
        self.assertEqual(self.storage.get_setting("netalertx_token"), encrypted)
        self.assertNotIn(TOKEN, json.dumps(self.request("/api/activity")[1]))
        self.assertEqual(self.request("/api/settings/test-netalertx", {})[0], 200)
        destination = MockNetAlertX()
        self.addCleanup(destination.close)
        self.assertEqual(self.request("/api/settings/test-netalertx", {"netalertx_url": destination.url})[0], 400)
        self.assertEqual(self.request("/api/settings", {"netalertx_url": destination.url})[0], 400)
        self.assertEqual(destination.requests, [])
        self.assertEqual(self.request("/api/settings", {"clear_netalertx_token": True})[0], 200)
        self.assertFalse(self.request("/api/state")[1]["settings"]["has_netalertx_token"])
        self.assertEqual(self.request("/api/settings/test-netalertx", {})[0], 422)

    def test_api_failures_are_sanitized_and_redirect_is_never_followed(self):
        self.login()
        other_origin = MockNetAlertX()
        self.addCleanup(other_origin.close)
        for suffix, status, body, length, expected in (
            ("auth", 403, TOKEN.encode(), None, "rejected the bearer"),
            ("json", 200, TOKEN.encode(), None, "invalid inventory JSON"),
            ("partial", 200, payload(device(), count=2), None, "incomplete inventory"),
            ("truncated", 200, payload(device()), 400, "incomplete HTTP"),
            ("limit", 200, b"", 8 * 1024 * 1024 + 1, "exceeds 8 MiB"),
            ("redirect", 302, b"", None, "returned a redirect"),
        ):
            with self.subTest(suffix=suffix):
                self.net.status, self.net.body, self.net.length = status, body, length
                self.net.location = other_origin.url + "/must-not-be-followed"
                code, data, _ = self.request("/api/settings/test-netalertx", {
                    **self.api_settings, "netalertx_url": self.net.url + "/" + suffix,
                })
                self.assertEqual(code, 422)
                self.assertIn(expected, data["error"])
                self.assertNotIn(TOKEN, json.dumps(data))
        self.assertEqual(len(self.net.requests), 6)
        self.assertEqual(other_origin.requests, [])
        self.net.delay = Event()
        self.addCleanup(self.net.delay.set)
        code, data, _ = self.request("/api/settings/test-netalertx", {
            **self.api_settings, "netalertx_url": self.net.url + "/timeout",
        })
        self.assertEqual(code, 422)
        self.assertIn("timed out", data["error"])

    def test_concurrent_manual_fetches_coalesce(self):
        self.login()
        self.net.delay = Event()
        replies = []

        def test_connection():
            replies.append(self.request("/api/settings/test-netalertx", self.api_settings)[:2])

        threads = [Thread(target=test_connection) for _ in range(3)]
        for thread in threads:
            thread.start()
        try:
            wait_for(lambda: len(self.net.requests) == 1)
        finally:
            self.net.delay.set()
            for thread in threads:
                thread.join()
        self.assertEqual(replies, [(200, {"devices": 2})] * len(threads))
        self.assertEqual(len(self.net.requests), 1)

    def test_bulk_polling_is_shared_and_auto_mac_is_not_remapped(self):
        self.login()
        first = self.target("A", IP, monitor_netalertx=True, port=3393)
        second = self.target("B", OTHER_IP, monitor_netalertx=True)
        self.assertEqual(self.net.requests, [])
        self.assertEqual(self.request("/api/settings", self.api_settings)[0], 200)
        wait_for(lambda: self.get_target(second["id"])["availability"]["indicator"] == "offline")
        browser_one = self.cookie
        self.cookie = ""
        self.login()
        browser_two = self.cookie
        for self.cookie in (browser_one, browser_two, browser_one):
            one = self.get_target(first["id"])
            self.assertEqual(one["availability"]["indicator"], "online")
            self.assertEqual((one["host"], one["port"], one["mac_address"]), (IP, 3393, MAC))
        self.assertEqual(self.get_target(second["id"])["mac_address"], OTHER_MAC)
        self.assertEqual(self.request("/api/targets/retrieve-mac", {"host": OTHER_IP})[:2],
                         (200, {"mac_address": OTHER_MAC}))
        self.assertEqual(self.request("/api/targets/retrieve-mac", {"host": "192.0.2.99"})[0], 422)
        self.assertEqual(len(self.net.requests), 1)
        self.request(f"/api/targets/{first['id']}", {"name": "A", "host": OTHER_IP, "port": 3393, "username": "op"})
        self.assertEqual(self.get_target(first["id"])["mac_address"], MAC)
        self.assertEqual(self.get_target(first["id"])["availability"]["indicator"], "unknown")
        self.assertEqual(len(self.net.requests), 1)

    def test_concurrent_edit_discards_pending_lookup_and_conditional_write(self):
        self.login()
        target = self.target("A", "desktop.example.test", monitor_netalertx=True)
        entered, release = Event(), Event()
        self.addCleanup(release.set)

        def hold_dns(_host):
            entered.set()
            release.wait(4)
            return [IP]

        with patch("rdpterminal.availability.resolve", side_effect=hold_dns):
            self.assertEqual(self.request("/api/settings", self.api_settings)[0], 200)
            try:
                self.assertTrue(entered.wait(3))
                edit = {"name": "A", "host": "desktop.example.test", "username": "op", "mac_address": OTHER_MAC}
                self.assertEqual(self.request(f"/api/targets/{target['id']}", edit)[0], 200)
                self.assertFalse(self.storage.populate_mac(target["id"], edit["host"], MAC))
            finally:
                release.set()
        self.assertEqual(self.get_target(target["id"])["mac_address"], OTHER_MAC)
        self.assertEqual(self.get_target(target["id"])["availability"]["indicator"], "unknown")

    def test_settings_validation_is_atomic(self):
        self.login()
        for entry in (
            {"ping_interval": 4}, {"netalertx_interval": 14}, {"ping_interval": True}, {"netalertx_interval": 3601},
            {"netalertx_url": "http://name:password@example.test"}, {"netalertx_url": "ftp://example.test"},
            {"netalertx_url": "https://example.test#fragment"}, {"netalertx_url": "https://example.test?"},
            {"netalertx_token": "token\r\ninvalid"}, {"bind_host": "::1"}, {"bind_host": "127.1"},
            {"bind_port": 0}, {"bind_port": 65536}, {"bind_port": "3320"},
        ):
            with self.subTest(entry=entry):
                self.assertEqual(self.request("/api/settings", {"theme": "light", **entry})[0], 400)
                self.assertEqual(self.storage.inventory()["theme"], "dark")
        self.assertEqual(self.request("/api/targets", {
            "name": "A", "host": IP, "username": "op", "monitor_ping": "yes",
        })[0], 400)

    def test_periodic_failure_recovery_expiry_and_worker_shutdown(self):
        # Compress the interval here without broadening the public settings validator.
        self.storage.save_preferences(self.api_settings)
        self.storage.set_setting("netalertx_interval", "1")
        for index in range(3):
            self.storage.save_target({"name": str(index), "host": IP, "username": "op", "monitor_netalertx": True}, None)
        service = Availability(self.storage)
        self.addCleanup(service.close)

        def statuses():
            targets = self.storage.inventory()["targets"]
            return [service.status(dict(target, state="disconnected")) for target in targets]

        wait_for(lambda: all(item["indicator"] == "online" for item in statuses()))
        self.assertEqual(len(self.net.requests), 1)
        self.net.status = 403
        with self.assertLogs("rdpterminal", "INFO") as logs:
            wait_for(lambda: all(item["indicator"] == "unknown" for item in statuses()))
            self.assertEqual(len(self.net.requests), 2)
            for item in statuses():
                result = item["sources"]["netalertx"]
                self.assertIn("rejected", result["reason"])
                self.assertLess(result["observed_at"], result["checked_at"])
            self.net.status = 200
            wait_for(lambda: all(item["indicator"] == "online" for item in statuses()))
        self.assertEqual(len(self.net.requests), 3)
        self.assertIn("recovered", "\n".join(logs.output))
        with service.condition:
            for watch in service.watches["netalertx"].values():
                watch.observation.tick -= 100
            self.assertTrue(all(item["indicator"] == "unknown" for item in statuses()))
            self.assertIn("expired", statuses()[0]["sources"]["netalertx"]["reason"])
        service.close()
        self.assertFalse(any(worker.is_alive() for worker in service.workers))

    def test_ping_batch_has_bounded_concurrency_and_only_probes_enabled_targets(self):
        active = 0
        max_active = 0
        calls = []
        lock = Lock()
        release = Event()

        def probe(host):
            nonlocal active, max_active
            with lock:
                calls.append(host)
                active += 1
                max_active = max(max_active, active)
            release.wait(4)
            with lock:
                active -= 1
            return Result("online", "ICMP reply received.")

        hosts = [f"192.0.2.{number}" for number in range(11, 20)]
        for host in hosts:
            self.storage.save_target({"name": host, "host": host, "username": "op", "monitor_ping": True}, None)
        self.storage.save_target({"name": "Disabled", "host": "192.0.2.90", "username": "op"}, None)
        with patch("rdpterminal.availability.ping", side_effect=probe):
            service = Availability(self.storage)
            try:
                wait_for(lambda: len(calls) >= 4)
                self.assertEqual(len(calls), 4)
                release.set()
                wait_for(lambda: len(calls) >= len(hosts))
                self.assertCountEqual(calls, hosts)
                self.assertLessEqual(max_active, 4)
            finally:
                release.set()
                service.close()


class ListenerTests(HttpFixture, unittest.TestCase):
    def free_port(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            return server.getsockname()[1]

    def test_pending_listener_is_loaded_at_startup_and_overrides_recover(self):
        self.login()
        start = Path(__file__).resolve().parents[1] / "start"
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith(("RDPTERMINAL_", "RDP_MANAGER_"))}
        active = self.server.server_address
        free = self.free_port()
        self.assertEqual(self.request("/api/settings", {"bind_host": "127.0.0.2", "bind_port": free})[0], 200)
        settings = self.request("/api/state")[1]["settings"]
        self.assertTrue(settings["restart_required"])
        self.assertEqual((settings["effective_host"], settings["effective_port"]), active)
        self.assertEqual(self.request("/api/session")[0], 204)
        self.assertEqual(Storage(self.directory).listener(), ("127.0.0.2", free))
        command = [str(start), "--data-dir", str(self.directory)]
        with socket.create_server(("127.0.0.2", free)):
            failed = subprocess.run(command, env=environment, cwd=self.directory, capture_output=True,
                                    text=True, timeout=5)
        self.assertEqual(failed.returncode, 2)
        self.assertIn(os.strerror(errno.EADDRINUSE), failed.stderr)
        other = self.free_port()
        variants = [
            (("127.0.0.2", free), {}, ["--secure-cookie", "--origin", "https://rdp.example.test"]),
            (("127.0.0.1", other), {"RDP_MANAGER_HOST": "127.0.0.1", "RDP_MANAGER_PORT": str(other)}, []),
            (("127.0.0.1", other), {
                "RDPTERMINAL_HOST": "127.0.0.1", "RDPTERMINAL_PORT": str(other),
                "RDP_MANAGER_HOST": "invalid address", "RDP_MANAGER_PORT": "invalid",
                "RDP_MANAGER_ORIGINS": "invalid", "RDP_MANAGER_SECURE_COOKIE": "invalid",
            }, []),
            (("127.0.0.1", other), {"RDPTERMINAL_HOST": "invalid address", "RDPTERMINAL_PORT": "invalid"},
             ["--host", "127.0.0.1", "--port", str(other)]),
        ]
        environment.update(RDPTERMINAL_SECURE_COOKIE="1", RDPTERMINAL_ORIGINS="https://rdp.example.test")
        for address, overrides, flags in variants:
            with self.subTest(address=address, flags=flags), subprocess.Popen(
                command + flags, env={**environment, **overrides}, cwd=self.directory, stderr=subprocess.PIPE, text=True,
            ) as app:
                try:
                    def login():
                        if app.poll() is not None:
                            self.fail(app.stderr.read())
                        conn = http.client.HTTPConnection(*address, timeout=.3)
                        try:
                            conn.request("POST", "/api/login", json.dumps({"password": ADMIN}), {
                                **HEADERS, "Origin": "https://rdp.example.test",
                            })
                            response = conn.getresponse()
                            response.read()
                            self.assertEqual(response.status, 200)
                            self.assertIn("Secure", response.getheader("Set-Cookie"))
                            return True
                        except OSError:
                            return False
                        finally:
                            conn.close()
                    wait_for(login)
                finally:
                    if app.poll() is None:
                        app.terminate()
                    app.wait(timeout=5)
