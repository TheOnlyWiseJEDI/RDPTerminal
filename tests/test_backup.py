import base64
import copy
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, time
import unittest
from unittest.mock import patch

from rdpterminal import backup
from rdpterminal.availability import Result
from rdpterminal.server import Server
from rdpterminal.storage import Storage, password_hash
from tests.test_app import ADMIN, HEADERS, TARGET_SECRET, FakeRdpSessions, HttpFixture
from tests.test_availability import TOKEN, MockNetAlertX

PASSPHRASE = "separate test backup passphrase"
SOURCE_ADMIN = "source test administrator password"


class BackupTests(HttpFixture, unittest.TestCase):
    def exchange(self, path, data, *, server=None, cookie=None, headers=None, length=None):
        server = server or self.server
        host, port = server.server_address
        if cookie is None:
            cookie = self.cookie
        request_headers = {**HEADERS, "Cookie": cookie, "Origin": f"http://{host}:{port}", **(headers or {})}
        if length is not None:
            request_headers["Content-Length"] = str(length)
        connection = HTTPConnection(host, port, timeout=10)
        try:
            connection.request("POST", path, None if length is not None else json.dumps(data), request_headers)
            response = connection.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            connection.close()

    def download(self, **options):
        return self.exchange("/api/backup/download", {"passphrase": PASSPHRASE, "confirmation": PASSPHRASE}, **options)

    def restore(self, content, **changes):
        return self.exchange("/api/backup/restore", {
            "backup": base64.b64encode(content).decode(), "passphrase": PASSPHRASE,
            "admin_password": ADMIN, "replace": True, **changes,
        })

    def test_portable_round_trip_replaces_configuration_keeps_key_and_history(self):
        directory = Path(self.enterContext(TemporaryDirectory(dir=self.directory)))
        source = Storage(directory)
        source.set_setting("admin_password", password_hash(SOURCE_ADMIN, b"fixture verifier salt"))
        source.save_target({
            "name": "Source desktop", "host": "127.0.0.1", "port": 3392, "username": "operator",
            "domain": "LAB", "password": TARGET_SECRET, "ignore_certificate": True,
            "font_smoothing": False, "gfx_enabled": False, "desktop_background": False,
            "mac_address": "00-11-22-33-44-55", "monitor_ping": True, "monitor_netalertx": True,
            "wake_broadcast": "192.0.2.255", "wake_port": 7,
        }, None)
        source.save_target({"name": "Wake MAC cleared", "host": "127.0.0.2", "username": "operator",
                            "mac_address": "10:11:22:33:44:55", "wake_broadcast": "255.255.255.255"}, None)
        source.save_target({"name": "Wake MAC cleared", "host": "127.0.0.2", "username": "operator",
                            "mac_address": ""}, 2)
        source.save_website({"name": "Source link", "url": "https://example.test/#settings"}, None)
        with source.connection() as db:
            db.execute("INSERT INTO websites (name, url, external) VALUES ('Legacy shortcut', 'file:///obsolete', 0)")
        netalertx = MockNetAlertX()
        self.addCleanup(netalertx.close)
        source.save_preferences({
            "theme": "light", "bind_host": "localhost", "bind_port": 4412, "ping_interval": 45,
            "netalertx_interval": 120, "netalertx_url": netalertx.url, "netalertx_token": TOKEN,
        })
        source.log("Source activity stays at source.")
        source_server = Server(("127.0.0.1", 0), source, sessions=FakeRdpSessions())
        source_server.sessions.active[1] = "connected"
        source_thread = Thread(target=source_server.serve_forever, kwargs={"poll_interval": .02})
        source_thread.start()
        self.addCleanup(source_server.server_close)
        self.addCleanup(source_thread.join)
        self.addCleanup(source_server.shutdown)
        status, _, headers = self.exchange("/api/login", {"password": SOURCE_ADMIN}, server=source_server)
        self.assertEqual(status, 200)
        source_cookie = headers["Set-Cookie"].split(";")[0]
        status, content, headers = self.download(server=source_server, cookie=source_cookie)
        self.assertEqual(status, 200)
        self.assertRegex(headers["Content-Disposition"], r'filename="rdpterminal-\d{8}T\d{6}Z\.rdpbackup"')
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertTrue(content.startswith(backup.MAGIC + backup.VERSION))
        self.assertNotEqual(content, self.download(server=source_server, cookie=source_cookie)[1])
        for secret in (SOURCE_ADMIN, TARGET_SECRET, TOKEN, PASSPHRASE, source_cookie,
                       "Source activity stays at source.", "https://example.test/#settings"):
            self.assertTrue(secret.encode() not in content)

        self.login()
        first_cookie = self.cookie
        self.cookie = ""
        self.login()
        self.add_target("Destination desktop", "destination test secret")
        self.storage.save_website({"name": "Destination link", "url": "https://destination.test"}, None)
        self.storage.log("Destination activity stays.")
        destination_key = self.storage.get_setting("credential_key_id")
        self.assertNotEqual(destination_key, source.get_setting("credential_key_id"))
        status, body, headers = self.restore(content)
        self.assertEqual((status, json.loads(body)), (200, {"restored": True}))
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertEqual(self.request("/api/session")[0], 401)
        self.cookie = first_cookie
        self.assertEqual(self.request("/api/session")[0], 401)
        self.assertEqual(self.request("/api/login", {"password": ADMIN})[0], 401)
        status, _, headers = self.request("/api/login", {"password": SOURCE_ADMIN})
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";")[0]
        state = self.request("/api/state")[1]
        self.assertEqual([item["state"] for item in state["targets"]], ["disconnected", "disconnected"])
        self.assertEqual([item["name"] for item in state["targets"]], ["Source desktop", "Wake MAC cleared"])
        self.assertEqual(state["theme"], "light")
        self.assertTrue(state["settings"]["restart_required"])
        self.assertEqual(state["settings"]["effective_port"], self.server.server_address[1])
        self.assertEqual(self.storage.listener(), ("localhost", 4412))
        self.assertEqual(self.storage.get_setting("credential_key_id"), destination_key)
        self.assertTrue(self.storage.configuration_snapshot() == source.configuration_snapshot())
        self.assertTrue(self.storage.connection_target(1)["password"] == TARGET_SECRET)
        self.assertTrue(self.storage.availability_preferences(include_token=True)["netalertx_token"] == TOKEN)
        self.assertTrue(Storage(self.directory).connection_target(1)["password"] == TARGET_SECRET)
        messages = [row["message"] for row in self.storage.activity()]
        self.assertIn("Destination activity stays.", messages)
        self.assertNotIn("Source activity stays at source.", messages)
        self.assertTrue(all(secret not in json.dumps(messages) for secret in (SOURCE_ADMIN, TARGET_SECRET, TOKEN, PASSPHRASE)))

    def test_pre_rename_download_restores_with_a_fresh_destination_key(self):
        # This synthetic fixture came from the original application's HTTP download route.
        content = (Path(__file__).parent / "fixtures" / "pre-rename-v2.rdpbackup").read_bytes()
        self.login()
        destination_key = self.storage.get_setting("credential_key_id")
        corrupt = content[:-1] + bytes([content[-1] ^ 1])
        self.assertEqual(self.restore(content, passphrase="incorrect backup passphrase")[0], 400)
        self.assertEqual(self.restore(corrupt)[0], 400)
        self.assertEqual(self.restore(content)[0], 200)
        self.assertEqual(self.request("/api/session")[0], 401)
        self.assertEqual(self.request("/api/login", {"password": ADMIN})[0], 401)
        status, _, headers = self.request("/api/login", {"password": SOURCE_ADMIN})
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";")[0]
        state = self.request("/api/state")[1]
        machine, = state["targets"]
        self.assertEqual(machine["name"], "Legacy lab desktop")
        self.assertEqual((machine["mac_address"], machine["wake_broadcast"], machine["wake_port"]),
                         ("02:00:00:00:00:13", "192.0.2.255", 7))
        self.assertTrue(machine["monitor_ping"] and machine["monitor_netalertx"])
        self.assertEqual(state["websites"], [{"id": 1, "name": "Legacy lab link"}])
        self.assertEqual(state["theme"], "light")
        reopened = Storage(self.directory)
        self.assertEqual(reopened.listener(), ("127.0.0.2", 4412))
        self.assertEqual(reopened.get_setting("credential_key_id"), destination_key)
        self.assertTrue(reopened.connection_target(1)["password"] == TARGET_SECRET)
        self.assertEqual(reopened.saved_website_url(1), "https://links.example.test/controls")
        preferences = reopened.availability_preferences(include_token=True)
        self.assertEqual(preferences["netalertx_url"], "http://127.0.0.1:1/lab")
        self.assertTrue(preferences["netalertx_token"] == TOKEN)

    def test_v1_restore_preserves_legacy_destinations_and_migrates_unambiguous_settings(self):
        self.login()
        first = self.add_target("Single destination", TARGET_SECRET)
        second = self.add_target("Conflicting destinations", TARGET_SECRET)
        old = self.storage.configuration_snapshot()
        for target in old["targets"]:
            del target["wake_broadcast"], target["wake_port"]
        old["wake_destinations"] = [
            {"id": 1, "target_id": first["id"], "broadcast": "192.0.2.255", "port": 7},
            {"id": 2, "target_id": second["id"], "broadcast": "192.0.2.255", "port": 7},
            {"id": 3, "target_id": second["id"], "broadcast": "198.51.100.255", "port": 9},
        ]
        salt, nonce = os.urandom(backup.SALT_SIZE), os.urandom(backup.NONCE_SIZE)
        header = backup.MAGIC + b"\x01" + salt + nonce
        cipher = backup.encryption(PASSPHRASE.encode(), salt)
        content = header + cipher.encrypt(nonce, json.dumps(old).encode(), header)
        self.assertEqual(self.restore(content)[0], 200)
        restored = self.storage.configuration_snapshot()
        self.assertEqual(restored["wake_destinations"], old["wake_destinations"])
        migrated, unresolved = restored["targets"]
        self.assertEqual((migrated["wake_broadcast"], migrated["wake_port"]), ("192.0.2.255", 7))
        self.assertEqual(unresolved["wake_broadcast"], "")

    def test_rejected_uploads_leave_existing_configuration_and_sign_in_usable(self):
        self.login()
        self.add_target("Original", TARGET_SECRET)
        saved = self.storage.configuration_snapshot()
        content = self.download()[1]
        unsupported = content[:len(backup.MAGIC)] + b"\xff" + content[len(backup.MAGIC) + 1:]
        corrupt = content[:-1] + bytes([content[-1] ^ 1])
        self.assertEqual(self.download(cookie="")[0], 401)
        self.assertEqual(self.download(headers={"Origin": "https://other.test"})[0], 403)
        valid = {"backup": base64.b64encode(content).decode(), "passphrase": PASSPHRASE,
                 "admin_password": ADMIN, "replace": True}
        for code, options in (
            (401, {"cookie": ""}), (403, {"headers": {"Origin": "https://other.test"}}),
            (403, {"headers": {"Sec-Fetch-Site": "cross-site"}}), (403, {"headers": {"X-RDP-Request": "0"}}),
            (413, {"length": backup.MAX_REQUEST + 1}),
        ):
            with self.subTest(code=code, options=options):
                self.assertEqual(self.exchange("/api/backup/restore", valid, **options)[0], code)

        for bad_file, changes, message in (
            (content, {"passphrase": "wrong passphrase"}, b"incorrect"),
            (corrupt, {}, b"damaged"), (unsupported, {}, b"unsupported"),
            (content[:backup.HEADER_SIZE], {}, b"Invalid backup file"),
            (content, {"backup": "%%%"}, b"Invalid backup file"),
            (content, {"replace": False}, b"Confirm"),
            (content, {"admin_password": "incorrect admin password"}, b"current administrator password"),
        ):
            status, body, _ = self.restore(bad_file, **changes)
            self.assertEqual(status, 403 if "admin_password" in changes else 400)
            self.assertIn(message, body)
        header = content[:backup.HEADER_SIZE]
        salt = header[-(backup.NONCE_SIZE + backup.SALT_SIZE):-backup.NONCE_SIZE]
        nonce = header[-backup.NONCE_SIZE:]
        aes = backup.encryption(PASSPHRASE.encode(), salt)
        invalid = copy.deepcopy(saved)
        invalid["wake_destinations"].append({"id": 1, "target_id": 99, "broadcast": "192.0.2.255", "port": 9})
        invalid_port = copy.deepcopy(saved)
        invalid_port["targets"][0]["port"] = 0
        invalid_secret = copy.deepcopy(saved)
        invalid_secret["targets"][0]["password"] = {"ciphertext": "not a password"}
        invalid_verifier = copy.deepcopy(saved)
        invalid_verifier["settings"]["admin_password"] = "invalid"
        invalid_data = (invalid, invalid_port, invalid_secret, invalid_verifier)
        for payload in (b'{"settings":', *(json.dumps(data).encode() for data in invalid_data)):
            # Independently authenticate an invalid payload to exercise schema validation after decryption.
            nonce = os.urandom(backup.NONCE_SIZE)
            header = header[:-backup.NONCE_SIZE] + nonce
            malformed = header + aes.encrypt(nonce, payload, header)
            status, body, _ = self.restore(malformed)
            self.assertEqual(status, 400)
            self.assertIn(b"invalid configuration", body)
        self.assertTrue(saved == self.storage.configuration_snapshot())
        self.assertEqual(self.request("/api/session")[0], 204)

    def test_active_owners_are_checked_before_and_after_decryption(self):
        self.login()
        target = self.add_target("Connected")
        content = self.download()[1]
        sessions = FakeRdpSessions()
        self.server.sessions = sessions
        for state in ("connecting", "connected", "disconnecting"):
            sessions.active[target["id"]] = state
            status, body, _ = self.restore(content)
            self.assertEqual(status, 409)
            self.assertIn(b"Disconnect all RDP sessions", body)
            self.assertEqual(sessions.active[target["id"]], state)
        sessions.active.clear()
        entered = Event()
        proceed = Event()
        result = []
        decode = backup.decode

        def delayed_decode(*args):
            entered.set()
            if not proceed.wait(5):
                raise RuntimeError("Restore test did not release validation.")
            return decode(*args)

        with patch("rdpterminal.server.backup.decode", side_effect=delayed_decode):
            worker = Thread(target=lambda: result.append(self.restore(content)))
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.request(f"/api/targets/{target['id']}/connect", {})[0], 200)
            finally:
                proceed.set()
                worker.join(10)
        self.assertEqual(result[0][0], 409)
        self.assertEqual(sessions.operations, [("connect", target["id"])])
        self.assertEqual(self.request("/api/session")[0], 204)

    def test_mid_restore_sqlite_failure_rolls_back_settings_and_records(self):
        self.login()
        self.add_target("Replacement", TARGET_SECRET)
        content = self.download()[1]
        self.storage.delete("targets", 1)
        self.add_target("Original", "destination secret")
        self.storage.save_preferences({"theme": "light"})
        self.storage.log("Original history.")
        saved = self.storage.configuration_snapshot()
        activity = self.storage.activity()
        with self.storage.connection() as db:
            db.execute("""CREATE TRIGGER abort_restore BEFORE INSERT ON targets
                          BEGIN SELECT RAISE(ABORT, 'test restore failure'); END""")
        with self.assertLogs("rdpterminal", level="ERROR") as logs:
            status, body, _ = self.restore(content)
        self.assertEqual(status, 500)
        self.assertNotIn(b"test restore failure", body)
        self.assertEqual(logs.output, ["ERROR:rdpterminal:Request failed."])
        self.assertTrue(saved == self.storage.configuration_snapshot())
        self.assertEqual(activity, self.storage.activity())
        self.assertEqual(self.request("/api/session")[0], 204)

    def test_restore_rejects_results_from_monitoring_jobs_with_reused_ids(self):
        self.login()
        availability = self.server.availability
        with availability.change():
            self.storage.save_target({"name": "Observed", "host": "127.0.0.1", "username": "operator",
                                      "monitor_netalertx": True}, None)
        job = availability.jobs["netalertx"]
        watch = availability.watches["netalertx"][1]
        self.assertEqual(self.restore(self.download()[1])[0], 200)
        self.assertIsNot(availability.jobs["netalertx"], job)
        self.assertIsNot(availability.watches["netalertx"][1], watch)
        availability.record("netalertx", job, 1, watch, Result("online", "Old observation."),
                            monotonic(), time(), "00:11:22:33:44:55")
        self.assertEqual(self.storage.connection_target(1)["mac_address"], "")
