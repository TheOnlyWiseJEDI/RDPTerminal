import errno
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from rdpterminal.documentation import render_guide
from rdpterminal.server import Server
from rdpterminal.sessions import ViewerUnavailable
from rdpterminal.storage import Storage, password_hash, website_url

ADMIN = "test-only admin passphrase"
TARGET_SECRET = "test-only remote password"
HEADERS = {"Content-Type": "application/json", "X-RDP-Request": "1"}


class FakeRdpSessions:
    def __init__(self):
        self.active = {}
        self.operations = []

    def states(self):
        return self.active.copy()

    def snapshot(self):
        return {key: (state, "") for key, state in self.active.items()}

    def connect(self, target_id, dimensions):
        self.operations.append(("connect", target_id))
        self.active[target_id] = "connecting"

    def disconnect(self, target_id):
        self.operations.append(("disconnect", target_id))
        self.active.pop(target_id)

    def forget(self, target_id):
        self.active.pop(target_id, None)

    def revoke(self, token):
        pass

    def close(self):
        pass

    def claim(self, target_id, viewer):
        raise ViewerUnavailable


class HttpFixture:
    def setUp(self):
        self.temp = TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.storage = Storage(self.directory)
        self.storage.set_setting("admin_password", password_hash(ADMIN))
        # Bind without listening so there is deterministically no guacd at this port.
        unavailable = socket.socket()
        self.addCleanup(unavailable.close)
        unavailable.bind(("127.0.0.1", 0))
        self.server = Server(("127.0.0.1", 0), self.storage, guacd_address=unavailable.getsockname())
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.cookie = ""

    def stop(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def request(self, path, body=None, *, headers=None):
        request_headers = {"Cookie": self.cookie}
        if headers is not None:
            request_headers.update(headers)
        elif body is not None:
            request_headers.update(HEADERS)
        with_connection = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        try:
            with_connection.request("GET" if body is None else "POST", path,
                                    None if body is None else json.dumps(body), request_headers)
            response = with_connection.getresponse()
            raw = response.read().decode()
            self.assertNotIn(TARGET_SECRET, raw)
            data = json.loads(raw) if raw and response.getheader("Content-Type").startswith("application/json") else raw
            return response.status, data, dict(response.getheaders())
        finally:
            with_connection.close()

    def login(self):
        status, _, headers = self.request("/api/login", {"password": ADMIN})
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.cookie = cookie.split(";")[0]

    def add_target(self, name, password=""):
        status, data, _ = self.request("/api/targets", {
            "name": name, "host": "desktop.example.test", "username": "operator", "password": password,
        })
        self.assertEqual(status, 200, data)
        return next(item for item in data["targets"] if item["name"] == name)


class ApplicationTests(HttpFixture, unittest.TestCase):
    def test_documentation_requires_authentication_and_escapes_unsafe_markdown(self):
        self.assertEqual(self.request("/api/documentation")[0], 401)
        self.login()
        for path in ("/docs/getting-started.md", "/api/documentation/../app.py",
                     "/api/documentation/%2e%2e%2frdpterminal-credentials.key"):
            self.assertEqual(self.request(path)[0], 404)
        response, guides, _ = self.request("/api/documentation")
        self.assertEqual(response, 200)
        self.assertEqual(len(guides), 6)
        self.assertEqual(guides[3]["title"], "Controls")
        self.assertIn("<table>", guides[3]["html"])
        html = render_guide("workspace", """
# Sample

<script>alert(1)</script>
<img src=x onerror=alert(1)>

[bad](javascript:alert%281%29) [encoded](jav&#x61;script:alert%281%29)
[data](data:text/html,hello) [network](//example.net/script)
[local](../../app.py) [site](https://example.net/) [anchor](#sample)
[guide](getting-started.md#sign-in-and-add-a-machine)
""")["html"]
        self.assertNotIn("<script>", html)
        self.assertNotIn("<img ", html)
        self.assertEqual(html.count("href="), 3)
        self.assertIn('id="doc-workspace--sample"', html)
        self.assertIn('href="#doc-workspace--sample"', html)
        self.assertIn('href="#doc-getting-started--sign-in-and-add-a-machine"', html)
        self.assertIn('target="_blank" rel="noopener noreferrer"', html)

    def test_authentication_logout_and_cross_origin_requests(self):
        self.assertEqual(self.request("/")[2]["Location"], "/login")
        for path in ("/api/session", "/api/state", "/api/activity", "/api/targets/1/stream"):
            self.assertEqual(self.request(path)[0], 401)
        self.assertEqual(self.request("/api/login", {"password": "wrong"})[0], 401)
        self.assertEqual(self.request("/api/login", {"password": ADMIN}, headers={})[0], 403)
        self.login()
        status, body, headers = self.request("/api/session")
        self.assertEqual((status, body, headers["Cache-Control"]), (204, "", "no-store"))
        status, page, headers = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("RDPTerminal", page)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(self.request("/api/settings", {"theme": "light"},
                                      headers={**HEADERS, "Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.request("/api/logout", {})[0], 200)
        self.assertEqual(self.request("/api/session")[0], 401)
        self.assertEqual(self.request("/api/state")[0], 401)
        self.assertEqual(self.request("/api/targets/1/stream")[0], 401)

    def test_legacy_password_verifier_accepts_the_original_utf8_password(self):
        password = "test-only café 🔐 passphrase"
        # Synthetic verifier generated before the verifier reimplementation.
        verifier = ("bGVnYWN5IHNhbHQ=$ocz6WYDcsingReqLRvQQRLvxcxOmJo4nG1nR73M6TaVk7DqD"
                    "dA8QsO/nWOrYME4jEvs4YtyM4C10yzDqHUXmSg==")
        self.assertEqual(password_hash(password, b"legacy salt"), verifier)
        self.storage.set_setting("admin_password", verifier)
        self.assertEqual(self.request("/api/login", {"password": "wrong"})[0], 401)
        self.assertEqual(self.request("/api/login", {"password": password})[0], 200)
        self.assertEqual(self.storage.get_setting("admin_password"), verifier)

    def test_malformed_stored_password_verifiers_reject_sign_in(self):
        _, digest = password_hash(ADMIN, b"a").split("$")
        malformed = (
            "missing-delimiter", f"${digest}", "YQ==$", f"!YQ==${digest}",
            f"YR==${digest}",  # Decodes to the same salt with noncanonical padding bits.
            f"YQ==${digest}$extra", f"YQ==${digest[:-1]}", "YQ==$é", b"not a text verifier",
        )
        for verifier in malformed:
            with self.subTest(verifier=verifier):
                self.storage.set_setting("admin_password", verifier)
                status, body, headers = self.request("/api/login", {"password": ADMIN})
                self.assertEqual((status, body["error"]), (401, "Invalid password."))
                self.assertNotIn("Set-Cookie", headers)

    def test_login_origin_does_not_trust_forwarded_headers(self):
        path = "/api/login"
        browser = {**HEADERS, "Host": "rdp.example.test:3320", "Sec-Fetch-Site": "same-origin"}
        forwarded = {"Forwarded": "proto=https;host=other.example.test", "X-Forwarded-Proto": "https",
                     "X-Forwarded-Host": "other.example.test"}
        for origin in ("https://other.example.test", "https://rdp.example.test:3320", "null"):
            status, data, headers = self.request(path, {"password": ADMIN},
                                                 headers={**browser, **forwarded, "Origin": origin})
            self.assertEqual((status, data["error"]), (403, "Invalid sign-in origin."))
            self.assertNotIn("Set-Cookie", headers)
        self.assertEqual(self.request(path, {"password": ADMIN},
                                      headers={**browser, "Origin": "http://rdp.example.test:3320"})[0], 200)

    def test_targets_storage_validation_and_secret_redaction(self):
        self.login()
        self.add_target("Zulu")
        alpha = self.add_target("alpha", TARGET_SECRET)
        self.add_target("Beta")
        self.assertEqual(alpha["port"], 3389)
        self.assertTrue(alpha["has_password"])
        self.assertNotIn("password", alpha)
        self.assertEqual([item["name"] for item in self.request("/api/state")[1]["targets"]],
                         ["alpha", "Beta", "Zulu"])
        path = f"/api/targets/{alpha['id']}"
        edit = {"name": "A revised", "host": "::1", "username": "other", "domain": "LAB", "port": 3390, "password": ""}
        self.assertEqual(self.request(path, {**edit, "port": True})[0], 400)
        self.assertEqual(self.request(path, edit)[0], 200)
        reopened = Storage(self.directory)
        row = reopened.connection_target(alpha["id"])
        self.assertEqual((row["host"], row["domain"], row["port"], row["password"]),
                         ("::1", "LAB", 3390, TARGET_SECRET))
        self.assertNotIn(TARGET_SECRET.encode(), reopened.path.read_bytes())
        self.assertEqual(Storage(self.directory / "other").inventory()["targets"], [])
        self.assertEqual(self.request(path, {**edit, "clear_password": True})[0], 200)
        self.assertIsNone(reopened.connection_target(alpha["id"])["password"])
        self.assertEqual(self.request("/api/activity")[0], 200)

    def test_unavailable_transport_reports_failure_and_can_retry(self):
        self.login()
        target = self.add_target("desktop")
        path = f'/api/targets/{target["id"]}'
        for _ in range(2):
            self.assertEqual(self.request(path + "/connect", {})[0], 200)
            deadline = monotonic() + 2
            while True:
                item = self.request("/api/state")[1]["targets"][0]
                if item["state"] == "failed":
                    break
                self.assertLess(monotonic(), deadline)
                sleep(.02)
            self.assertIn("guacd is unavailable", item["error"])
        self.assertEqual(self.request(path + "/disconnect", {})[0], 200)
        self.assertEqual(self.request(path + "/stream")[0], 404)

    def test_target_graphics_validation_and_persistence(self):
        self.login()
        data = {"name": "Desktop", "host": "desktop", "username": "operator"}
        fields = ("font_smoothing", "gfx_enabled", "desktop_background")
        for field in fields:
            for invalid in (None, 0, 1, "false", []):
                with self.subTest(field=field, invalid=invalid):
                    self.assertEqual(self.request("/api/targets", {**data, field: invalid})[0], 400)
        status, state, _ = self.request("/api/targets", {**data, "font_smoothing": False, "gfx_enabled": False})
        self.assertEqual(status, 200)
        target, = state["targets"]
        path = f"/api/targets/{target['id']}"
        self.assertEqual(tuple(target[field] for field in fields), (0, 0, 1))
        status, state, _ = self.request("/api/targets", {
            **data, "name": "No wallpaper", "desktop_background": False,
        })
        self.assertEqual(status, 200)
        explicit = next(item for item in state["targets"] if item["name"] == "No wallpaper")
        self.assertEqual(explicit["desktop_background"], 0)
        self.assertEqual(Storage(self.directory).connection_target(explicit["id"])["desktop_background"], 0)
        # Edits from older clients omit these settings. A one-field edit also preserves the other.
        for changes, expected in (({}, (0, 0, 1)), ({"desktop_background": False}, (0, 0, 0)),
                                  ({"gfx_enabled": True}, (0, 1, 0)), ({"desktop_background": True}, (0, 1, 1)),
                                  ({"font_smoothing": True, "gfx_enabled": False}, (1, 0, 1)),
                                  ({"desktop_background": False}, (1, 0, 0)),
                                  ({"gfx_enabled": True}, (1, 1, 0))):
            with self.subTest(changes=changes):
                status, state, _ = self.request(path, {**data, **changes})
                self.assertEqual(status, 200)
                self.assertEqual(tuple(state["targets"][0][field] for field in fields), expected)
                reopened = Storage(self.directory)
                self.assertEqual(tuple(reopened.inventory()["targets"][0][field] for field in fields), expected)

    def test_backend_state_and_logout_are_independent_of_browser_selection(self):
        backend = FakeRdpSessions()
        self.server.sessions = backend
        self.login()
        a = self.add_target("alpha")["id"]
        b = self.add_target("beta")["id"]
        for target_id in (a, b, a):
            self.assertEqual(self.request(f"/api/targets/{target_id}/connect", {})[0], 200)
        self.assertEqual(backend.operations, [("connect", a), ("connect", b)])
        backend.active[a] = "connected"
        self.assertEqual(self.request(f"/api/targets/{a}/delete", {})[0], 409)
        self.assertEqual(self.request("/api/logout", {})[0], 200)
        self.login()
        self.assertEqual([item["state"] for item in self.request("/api/state")[1]["targets"]],
                         ["connected", "connecting"])
        self.assertEqual(self.request(f"/api/targets/{b}/disconnect", {})[0], 200)
        self.assertEqual(backend.operations[-1], ("disconnect", b))
        self.assertEqual(backend.active, {a: "connected"})

    def test_website_crud_and_validation(self):
        self.login()
        for url in ("javascript:alert(1)", "file:///etc/config", "//example.test", "http://",
                    "https://name:secret@example.test", "https://example.test:0",
                    "https://example.test\\example", "https://example.test:65536", "http:///example.test"):
            with self.subTest(url=url):
                self.assertEqual(self.request("/api/websites", {"name": "Invalid", "url": url})[0], 400)
        self.assertEqual(website_url({"url": "http://[::1]:8006"}), "http://[::1]:8006")
        data = {"name": "Console", "url": "https://console.example.test:8006/#home"}
        status, result, _ = self.request("/api/websites", data)
        self.assertEqual(status, 200)
        item = result["websites"][0]
        path = f"/api/websites/{item['id']}"
        self.assertEqual(item, {"id": item["id"], "name": "Console"})
        status, result, _ = self.request(path, {**data, "name": "Firewall"})
        self.assertEqual((status, result["websites"][0]["name"]), (200, "Firewall"))
        self.assertEqual(Storage(self.directory).inventory()["websites"][0]["name"], "Firewall")
        status, _, headers = self.request(path + "/open")
        self.assertEqual((status, headers["Location"], headers["Referrer-Policy"]),
                         (303, data["url"], "no-referrer"))
        self.assertEqual(self.request(path + "/edit", {})[1], {"url": data["url"]})
        self.assertEqual(self.request(path + "/stream", headers={"Upgrade": "websocket"})[0], 404)
        for action in ("connect", "disconnect"):
            self.assertEqual(self.request(path + "/" + action, {})[0], 404)
        self.assertNotIn(data["url"], str(self.request("/api/activity")[1]))
        cookie, self.cookie = self.cookie, ""
        self.assertEqual(self.request(path + "/open")[0], 401)
        self.cookie = cookie
        self.assertEqual(self.request(path + "/delete", {})[1]["websites"], [])
        self.assertEqual(self.request(path + "/open")[0], 404)
        self.assertEqual(self.request(path, data)[0], 404)

    def test_legacy_shortcuts_preserve_both_preferences_and_allow_url_repair(self):
        urls = ("https://console.example.test/#home", "http://firewall.example.test:8006", "file:///old")
        with self.storage.connection() as db:
            db.executemany("INSERT INTO websites (name, url, external) VALUES (?, ?, ?)",
                           (("Console", urls[0], 0), ("Firewall", urls[1], 1), ("Legacy", urls[2], 0)))
        self.server.storage = Storage(self.directory)
        self.login()
        self.assertEqual(self.request("/api/state")[1]["websites"], [
            {"id": 1, "name": "Console"}, {"id": 2, "name": "Firewall"}, {"id": 3, "name": "Legacy"},
        ])
        for record_id, url in enumerate(urls, 1):
            path = f"/api/websites/{record_id}"
            status, _, headers = self.request(path + "/open")
            if record_id == 3:
                self.assertEqual(status, 400)
                self.assertNotIn("Location", headers)
            else:
                self.assertEqual((status, headers["Location"]), (303, url))
            self.assertEqual(self.request(path + "/edit", {})[1], {"url": url})
        repaired = "https://legacy.example.test"
        self.assertEqual(self.request("/api/websites/3", {"name": "Legacy", "url": repaired})[0], 200)
        self.assertEqual(self.request("/api/websites/3/open")[2]["Location"], repaired)
        with self.storage.connection() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT url, external FROM websites ORDER BY id")],
                             [(urls[0], 0), (urls[1], 1), (repaired, 0)])

    def test_start_from_another_directory_preserves_address_in_use_error(self):
        start = Path(__file__).resolve().parents[1] / "start"
        with socket.create_server(("127.0.0.1", 0)) as listener:
            address, port = listener.getsockname()
            result = subprocess.run([str(start), "--host", address, "--secure-cookie",
                                     "--origin", "https://rdp.example.test"],
                                    cwd=self.directory, capture_output=True, text=True, timeout=5,
                                    env={**os.environ, "RDPTERMINAL_PORT": str(port),
                                         "RDPTERMINAL_DATA_DIR": str(self.directory),
                                         "RDP_WEBSITE_TOKEN_FILE": str(self.directory / "missing-token"),
                                         "RDP_WEBSITE_BACKEND_PORT": "invalid"})
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(os.strerror(errno.EADDRINUSE), result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertNotIn("Website backend configuration", result.stderr)
            listener.settimeout(2)
            with socket.create_connection((address, port), timeout=2):
                connection, _ = listener.accept()
                connection.close()

    def test_existing_storage_upgrades_in_place(self):
        self.login()
        target = self.add_target("Existing", TARGET_SECRET)
        self.storage.save_website({"name": "Firewall", "url": "https://firewall.example.test"}, None)
        self.storage.set_setting("theme", "light")
        with self.storage.connection() as db:
            db.execute("DROP TABLE wake_destinations")
            db.execute("ALTER TABLE targets DROP COLUMN mac_address")
            db.execute("ALTER TABLE targets DROP COLUMN ignore_certificate")
            db.execute("ALTER TABLE targets DROP COLUMN font_smoothing")
            db.execute("ALTER TABLE targets DROP COLUMN gfx_enabled")
            db.execute("ALTER TABLE targets DROP COLUMN desktop_background")
        reopened = Storage(self.directory)
        self.assertEqual(reopened.get_setting("admin_password"), self.storage.get_setting("admin_password"))
        data = reopened.inventory()
        self.assertEqual(data["theme"], "light")
        self.assertEqual(data["websites"][0]["name"], "Firewall")
        self.assertFalse(data["targets"][0]["ignore_certificate"])
        self.assertEqual((data["targets"][0]["font_smoothing"], data["targets"][0]["gfx_enabled"]), (1, 1))
        self.assertEqual(data["targets"][0]["desktop_background"], 1)
        self.assertEqual(data["targets"][0]["mac_address"], "")
        self.assertEqual((data["targets"][0]["wake_broadcast"], data["targets"][0]["wake_port"]), ("", 9))
        self.assertEqual(reopened.connection_target(target["id"])["password"], TARGET_SECRET)

    def test_wallpaper_migration_enables_existing_targets_once(self):
        machine = {"name": "Desktop", "host": "desktop", "username": "operator", "domain": "LAB",
                   "port": 3391, "password": TARGET_SECRET, "ignore_certificate": True,
                   "font_smoothing": False, "gfx_enabled": False, "mac_address": "00-aa-bb-cc-dd-ee"}
        self.storage.save_target(machine, None)
        self.storage.save_target({**machine, "name": "Other desktop"}, None)
        self.storage.save_target({**machine, "wake_broadcast": "192.168.1.255"}, 1)
        with self.storage.connection() as db:
            db.execute("DELETE FROM settings WHERE key = 'desktop_background_enabled_migration'")
            db.execute("ALTER TABLE targets DROP COLUMN desktop_background")
            db.execute("ALTER TABLE targets ADD COLUMN desktop_background INTEGER NOT NULL DEFAULT 0 "
                       "CHECK (desktop_background IN (0, 1))")
            db.execute("UPDATE targets SET desktop_background = 1 WHERE id = 2")
            original = [dict(row) for row in db.execute("SELECT * FROM targets ORDER BY id")]
        self.assertEqual([row["desktop_background"] for row in original], [0, 1])

        reopened = Storage(self.directory)
        with reopened.connection() as db:
            migrated = [dict(row) for row in db.execute("SELECT * FROM targets ORDER BY id")]
            db.execute("INSERT INTO targets (name, host, port, username, domain) VALUES "
                       "('SQLite default', 'desktop', 3389, 'operator', '')")
        self.assertEqual(migrated, [{**row, "desktop_background": 1} for row in original])
        self.assertEqual(reopened.connection_target(3)["desktop_background"], 1)
        self.assertEqual(reopened.connection_target(1)["password"], TARGET_SECRET)

        self.login()
        edit = {key: machine[key] for key in ("name", "host", "port", "username", "domain")}
        self.assertEqual(self.request("/api/targets/1", {**edit, "desktop_background": False})[0], 200)
        reopened = Storage(self.directory)
        self.assertEqual(reopened.connection_target(1)["desktop_background"], 0)
        self.assertEqual(reopened.connection_target(2)["desktop_background"], 1)

    def test_machine_wake_validation_and_lifecycle(self):
        self.login()
        target = self.add_target("Desktop", TARGET_SECRET)
        target_path = f"/api/targets/{target['id']}"
        path = target_path + "/wake"
        target_data = {key: target[key] for key in ("name", "host", "username")}
        self.assertEqual(target["mac_address"], "")
        for invalid in ("00:11:22:33:44", "00-11:22-33-44-55", "00:11:22:33:44:GG", None):
            with self.subTest(mac=invalid):
                self.assertEqual(self.request(target_path, {**target_data, "mac_address": invalid})[0], 400)
        self.assertEqual(self.request(target_path, {**target_data, "mac_address": " 00-1a-2b-3c-4d-5e "})[0], 200)
        self.assertEqual(self.request(path, {})[0], 409)
        destination = {"wake_broadcast": "192.168.1.255"}
        for invalid in ("desktop.test", "::1", "127.0.0.1", "224.0.0.255", "0.0.0.0", "192.168.1.10"):
            with self.subTest(broadcast=invalid):
                self.assertEqual(self.request(target_path, {**target_data, "wake_broadcast": invalid})[0], 400)
        for invalid in (0, 65536, True):
            with self.subTest(port=invalid):
                self.assertEqual(self.request(target_path, {**target_data, **destination, "wake_port": invalid})[0], 400)
        status, data, _ = self.request(target_path, {**target_data, **destination})
        self.assertEqual(status, 200)
        self.assertEqual(data["targets"][0]["wake_port"], 9)
        self.assertEqual(self.request(target_path, {**target_data, "wake_broadcast": "255.255.255.255",
                                                    "wake_port": 7})[0], 200)
        self.request(target_path, {**target_data, "name": "Renamed"})
        saved = Storage(self.directory).inventory()["targets"][0]
        self.assertEqual((saved["name"], saved["mac_address"], saved["wake_broadcast"], saved["wake_port"]),
                         ("Renamed", "00:1A:2B:3C:4D:5E", "255.255.255.255", 7))
        self.assertEqual(self.storage.connection_target(target["id"])["password"], TARGET_SECRET)
        with patch("rdpterminal.server.socket") as factory:
            sender = factory.return_value.__enter__.return_value
            sender.sendto.return_value = 102
            cookie, self.cookie = self.cookie, ""
            self.assertEqual(self.request(path, {})[0], 401)
            self.cookie = cookie
            self.assertEqual(self.request(path, {}, headers={"Sec-Fetch-Site": "cross-site", **HEADERS})[0], 403)
            factory.assert_not_called()
            self.assertEqual(self.request(path, {"packet": "ignored", "port": 99})[:2], (200, {"sent": True}))
            factory.assert_called_once_with(socket.AF_INET, socket.SOCK_DGRAM)
            sender.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sender.sendto.assert_called_once_with(b"\xff" * 6 + bytes.fromhex("001a2b3c4d5e") * 16,
                                                  ("255.255.255.255", 7))
            self.assertIn("packet sent", self.request("/api/activity")[1][0]["message"])
            sender.sendto.side_effect = OSError("test error detail")
            self.assertEqual(self.request(path, {})[0], 502)
            message = self.request("/api/activity")[1][0]["message"]
            self.assertIn("packet send failed", message)
            self.assertNotIn("test error detail", message)
            self.request(target_path, {**target_data, "mac_address": ""})
            self.assertEqual(self.request(path, {})[0], 409)
            self.assertEqual(factory.call_count, 2)
        self.assertEqual(self.request("/api/state")[1]["targets"][0]["mac_address"], "")
        self.request(target_path, {**target_data, "mac_address": "00:1a:2b:3c:4d:5e", "wake_broadcast": ""})
        self.assertEqual(self.request(path, {})[0], 409)
        self.assertEqual(self.request(target_path + "/delete", {})[1]["targets"], [])
        self.assertEqual(self.request(path, {})[0], 404)

    def test_legacy_wake_destinations_migrate_only_when_they_agree(self):
        for name in ("Duplicate", "Conflict"):
            self.storage.save_target({"name": name, "host": "desktop", "username": "operator"}, None)
        with self.storage.connection() as db:
            db.execute("ALTER TABLE targets DROP COLUMN wake_broadcast")
            db.execute("ALTER TABLE targets DROP COLUMN wake_port")
            db.executemany("INSERT INTO wake_destinations (target_id, broadcast, port) VALUES (?, ?, ?)", (
                (1, "192.0.2.255", 7), (1, "192.0.2.255", 7),
                (2, "192.0.2.255", 7), (2, "192.0.2.255", 9),
            ))
        reopened = Storage(self.directory)
        conflict, duplicate = reopened.inventory()["targets"]
        self.assertEqual((duplicate["wake_broadcast"], duplicate["wake_port"]), ("192.0.2.255", 7))
        self.assertFalse(duplicate["legacy_wake_conflict"])
        self.assertEqual(conflict["wake_broadcast"], "")
        self.assertTrue(conflict["legacy_wake_conflict"])
        self.assertEqual(len(reopened.configuration_snapshot()["wake_destinations"]), 4)
        reopened.save_target({"name": "Duplicate", "host": "desktop", "username": "operator",
                              "wake_broadcast": ""}, 1)
        self.assertEqual(Storage(self.directory).machine_wake_destination(1)["broadcast"], "")

    def test_disconnect_all_rejects_unauthorized_requests_and_reports_partial_failure(self):
        route = "/api/targets/disconnect-all"
        self.assertEqual(self.request(route, {})[0], 401)
        self.login()
        first = self.add_target("A")
        second = self.add_target("B")
        third = self.add_target("C")
        backend = self.server.sessions = FakeRdpSessions()
        backend.active = {first["id"]: "connected", second["id"]: "connecting", third["id"]: "failed"}
        self.assertEqual(self.request(route, {}, headers={**HEADERS, "Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.request(route, {}, headers={})[0], 403)
        self.assertEqual(backend.operations, [])
        disconnect = backend.disconnect

        def stop(target_id):
            if target_id == first["id"]:
                raise OSError("private failure detail")
            disconnect(target_id)

        with patch.object(backend, "disconnect", side_effect=stop):
            status, data, _ = self.request(route, {})
        self.assertEqual(status, 200)
        self.assertEqual((data["requested"], data["failed"]), (1, [first["id"]]))
        self.assertEqual([target["state"] for target in data["targets"]], ["connected", "disconnected", "failed"])
        self.assertNotIn("private failure detail", str(self.request("/api/activity")[1]))
        self.assertEqual(self.request(f"/api/targets/{first['id']}/disconnect", {})[0], 200)
        self.assertEqual(self.request(route, {})[1]["requested"], 0)
        self.assertEqual(self.request("/api/session")[0], 204)


if __name__ == "__main__":
    unittest.main()
