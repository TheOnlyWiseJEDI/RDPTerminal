"""Wire-level tests using a local guacd fixture and real WebSocket clients."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from select import select
from socket import SO_RCVBUF, SO_SNDBUF, SOL_SOCKET, create_connection
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Event, Lock, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from wsproto import WSConnection
from wsproto.connection import ConnectionType
from wsproto.events import AcceptConnection, Request, TextMessage

from rdpterminal.guacamole import GuacdStream, Parser, ProtocolError, instruction
from tests.test_app import HttpFixture

PARAMETERS = ("username", "hostname", "domain", "disable-gfx", "password", "port", "ignore-cert", "resize-method",
              "force-lossless", "color-depth", "dpi", "enable-font-smoothing", "enable-wallpaper")
PIXEL = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"


class GuacdFixture(ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, *, dynamic_resize=False, clipboard_delay=None):
        super().__init__(("127.0.0.1", 0), GuacdPeer)
        self.lock = Lock()
        self.owners = {}
        self.history = []
        self.resize_history = []
        self.dynamic_resize = dynamic_resize
        self.displays = {}
        self.viewers = {}
        self.clipboard_delay = clipboard_delay
        self.clipboard = {}
        self.pastes = []
        self.clipboard_reads = Event()
        self.clipboard_reads.set()
        self.clipboard_blocked = Event()
        self.frame = 2
        self.frames_allowed = Event()
        self.frames_allowed.set()

    def record(self, selection, values):
        with self.lock:
            self.history.append((selection, values))

    def bitmap(self, sock, size):
        sock.sendall(b"".join((
            instruction("size", 0, *size),
            instruction("img", 1, 14, 0, "image/png", 0, 0),
            instruction("blob", 1, PIXEL),
            instruction("end", 1),
            instruction("sync", 2, 1),
        )))

    def send_clipboard(self, sock, payload):
        # Split inside a UTF-8 character so the browser must decode incrementally.
        sock.sendall(b"".join((
            instruction("clipboard", 42, "text/plain"),
            instruction("blob", 42, base64.b64encode(payload[:1]).decode()),
            instruction("blob", 42, base64.b64encode(payload[1:]).decode()),
            instruction("end", 42),
        )))

    def resize(self, selection, peer, command, dpi):
        with self.lock:
            self.resize_history.append((selection, peer is not None, command))
            if not self.dynamic_resize:
                return
            width, height = (int(value) * self.displays[selection][2] // dpi for value in command[1:])
            self.displays[selection] = (width & ~1, height, self.displays[selection][2])
            self.frame += 1
            packet = instruction("size", 0, width & ~1, height) + instruction("sync", self.frame, 1)
            for sock in (self.owners[selection], *self.viewers.get(selection, ())):
                try:
                    sock.sendall(packet)
                except OSError:
                    pass


class GuacdPeer(BaseRequestHandler):
    def handle(self):
        sock = self.request
        sock.settimeout(6)
        parser = Parser()

        def commands():
            while chunk := sock.recv(8192):
                yield from parser.feed(chunk)

        incoming = commands()
        peer = None
        selection = None
        try:
            select_opcode, selection = next(incoming)
            assert select_opcode == "select"
            with self.server.lock:
                if selection == "rdp":
                    peer = "$fixture-" + str(len(self.server.history))
                    self.server.owners[peer] = sock
                    self.server.history.append((peer, ("owner",)))
                elif selection not in self.server.owners:
                    return
            sock.sendall(instruction("args", "VERSION_1_5_0", *PARAMETERS))
            for command in incoming:
                self.server.record(selection if peer is None else peer, command)
                if command[0] == "size":
                    width, height, dpi = map(int, command[1:])
                if command[0] == "connect":
                    break
            else:
                return
            if peer and command[2] == "bad-handshake":
                sock.sendall(instruction("error", "private diagnostic", 512))
                return
            sock.sendall(instruction("ready", peer or selection))
            if peer and command[2] == "rejected":
                sock.sendall(instruction("error", "private diagnostic", 769))
                return
            if peer:
                sock.sendall(instruction("sync", 1, 0))
                deadline = monotonic() + 5
                while not self.server.frames_allowed.is_set():
                    if monotonic() >= deadline:
                        return
                    if select([sock], [], [], .05)[0]:
                        self.server.record(peer, next(incoming))
            with self.server.lock:
                if peer:
                    settings = dict(zip(PARAMETERS, command[2:]))
                    self.server.displays[peer] = (800, 600, dpi)
                    if self.server.dynamic_resize:
                        self.server.displays[peer] = (width & ~3, height, int(settings["dpi"] or dpi))
                else:
                    self.server.viewers.setdefault(selection, set()).add(sock)
                self.server.bitmap(sock, self.server.displays[peer or selection][:2])
            clipboard = bytearray()
            control = False
            for command in incoming:
                self.server.record(selection if peer is None else peer, command)
                if not peer and command[0] == "clipboard" and not self.server.clipboard_reads.is_set():
                    sock.sendall(instruction("sync", 17, 1))
                    self.server.clipboard_blocked.set()
                    if not self.server.clipboard_reads.wait(5):
                        return
                if command[0] == "size":
                    self.server.resize(peer or selection, peer, command, dpi)
                if peer or self.server.clipboard_delay is None:
                    continue
                if command[0] == "clipboard":
                    clipboard.clear()
                elif command[0] == "blob":
                    clipboard.extend(base64.b64decode(command[2]))
                elif command[0] == "end":
                    with self.server.lock:
                        self.server.clipboard[selection] = (
                            bytes(clipboard), monotonic() + self.server.clipboard_delay)
                elif command[:2] == ("key", "65507"):
                    control = command[2] == "1"
                elif control and command == ("key", "118", "1"):
                    with self.server.lock:
                        data, ready = self.server.clipboard.get(selection, (b"", 0))
                        self.server.pastes.append((selection, data if monotonic() >= ready else b""))
                elif control and command == ("key", "99", "1"):
                    with self.server.lock:
                        data, _ = self.server.clipboard.get(selection, (b"", 0))
                    sleep(self.server.clipboard_delay)
                    self.server.send_clipboard(sock, data)
        except (OSError, StopIteration):
            pass
        finally:
            with self.server.lock:
                if peer:
                    self.server.owners.pop(peer, None)
                elif selection in self.server.viewers:
                    self.server.viewers[selection].discard(sock)


def wait_for(predicate, seconds=3):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        result = predicate()
        if result:
            return result
        sleep(.02)
    raise AssertionError("Timed out waiting for test condition.")


@contextmanager
def connected_websocket(address, target_id, cookie, *, origin=None):
    authority = f"{address[0]}:{address[1]}"
    ws = WSConnection(ConnectionType.CLIENT)
    headers = [(b"origin", (origin or f"http://{authority}").encode())]
    if cookie:
        headers.append((b"cookie", cookie.encode()))
    with create_connection(address, timeout=3) as stream:
        stream.sendall(ws.send(Request(host=authority, target=f"/api/targets/{target_id}/stream",
                                       subprotocols=["guacamole"], extra_headers=headers)))
        yield stream, ws


def ws_events(stream, ws):
    while chunk := stream.recv(65536):
        ws.receive_data(chunk)
        yield from ws.events()


def wait_for_frame(events):
    for event in events:
        if isinstance(event, TextMessage) and event.data.startswith("4.sync,1.2,"):
            return
    raise AssertionError("Viewer closed before the first frame.")


class TransportTests(HttpFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        daemon = self.daemon = GuacdFixture()
        thread = Thread(target=daemon.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        self.addCleanup(daemon.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(daemon.shutdown)
        self.server.sessions.address = daemon.server_address
        self.login()

    def connect(self, item, **dimensions):
        return self.request(f"/api/targets/{item['id']}/connect",
                            {"width": 1112, "height": 713, **dimensions})

    def status(self, item):
        return next(target for target in self.request("/api/state")[1]["targets"] if target["id"] == item["id"])

    def test_fragmented_unicode_framing_and_limits(self):
        parser = Parser()
        wire = instruction("test", "aé🙂,.;", "", "second") + instruction("nop")
        result = []
        for byte in wire:
            result.extend(parser.feed(bytes([byte])))
        self.assertEqual(result, [("test", "aé🙂,.;", "", "second"), ("nop",)])
        self.assertTrue(parser.complete())
        for malformed in (b"99999.a", b"1.az", b"+1.a;"):
            with self.assertRaises(ProtocolError):
                Parser(128).feed(malformed)

    def test_invalid_and_abandoned_clipboard_streams_never_reach_guacd(self):
        target = self.add_target("Clipboard")
        self.connect(target)
        wait_for(lambda: self.status(target)["state"] == "connected")
        address = self.server.server_address
        with connected_websocket(address, target["id"], self.cookie) as (stream, ws):
            events = ws_events(stream, ws)
            self.assertIsInstance(next(events), AcceptConnection)
            wait_for_frame(events)

            def send(*command):
                stream.sendall(ws.send(TextMessage(data=instruction(*command).decode())))

            # An invalid UTF-8 surrogate must never clear the guacd clipboard.
            with self.assertLogs("rdpterminal.tunnel", level="WARNING") as logged:
                send("clipboard", 0, "text/plain", 1)
                send("blob", 0, base64.b64encode(b"\xed\xa0\xbd").decode())
                send("end", 0)
                for event in events:
                    if isinstance(event, TextMessage) and event.data.startswith("15.clipboard-ready"):
                        self.assertEqual(event.data, instruction("clipboard-ready", 1, 256).decode())
                        break
                else:
                    self.fail("Viewer closed before acknowledging the rejected clipboard.")
            self.assertIn("invalid UTF-8", logged.output[0])
            send("clipboard", 0, "text/plain", 2)
            send("blob", 0, base64.b64encode(b"incomplete").decode())
            send("", "ping", 1)
            for event in events:
                if isinstance(event, TextMessage) and event.data == instruction("", "ping", 1).decode():
                    break
            else:
                self.fail("Viewer closed before processing the unfinished clipboard.")
        self.assertFalse(any(command[0] == "clipboard" for _, command in self.daemon.history))

    def test_clipboard_backpressure_keeps_display_sync_and_owner_live(self):
        daemon = self.daemon
        daemon.socket.setsockopt(SOL_SOCKET, SO_RCVBUF, 4096)
        target = self.add_target("Clipboard backpressure")
        self.connect(target)
        wait_for(lambda: self.status(target)["state"] == "connected")
        owner_id, owner_socket = next(iter(daemon.owners.items()))
        handshake = GuacdStream.handshake

        def small_viewer_buffer(stream, selection, dimensions, options):
            stream.socket.setsockopt(SOL_SOCKET, SO_SNDBUF, 4096)
            return handshake(stream, selection, dimensions, options)

        address = self.server.server_address
        with (
            patch.object(GuacdStream, "handshake", small_viewer_buffer),
            patch("rdpterminal.tunnel.KEEPALIVE", .15),
            connected_websocket(address, target["id"], self.cookie) as (stream, ws),
        ):
            events = ws_events(stream, ws)
            self.assertIsInstance(next(events), AcceptConnection)
            wait_for_frame(events)

            def send(*command):
                stream.sendall(ws.send(TextMessage(data=instruction(*command).decode())))

            daemon.clipboard_reads.clear()
            self.addCleanup(daemon.clipboard_reads.set)
            payload = "🙂".encode() * (60 * 1024)
            send("clipboard", 0, "text/plain", 1)
            for offset in range(0, len(payload), 6048):
                send("blob", 0, base64.b64encode(payload[offset:offset + 6048]).decode())
            send("end", 0)
            self.assertTrue(daemon.clipboard_blocked.wait(2))
            # The client must see the frame while the peer is still refusing
            # to read the paste. A blocking sendall timed out on this path.
            stream.settimeout(1)
            for event in events:
                if isinstance(event, TextMessage) and event.data == instruction("sync", 17, 1).decode():
                    break
            else:
                self.fail("Viewer closed before forwarding the sync during clipboard backpressure.")
            send("sync", 17)
            owner_socket.sendall(instruction("sync", 18, 1))
            wait_for(lambda: (owner_id, ("sync", "18")) in daemon.history)
            self.assertEqual(self.status(target)["state"], "connected")
            # Allow a viewer keepalive to become due while the clipboard is queued.
            sleep(.2)
            daemon.clipboard_reads.set()
            stream.settimeout(5)
            self.assertEqual(next(event.data for event in events if isinstance(event, TextMessage)
                                  and event.data.startswith("15.clipboard-ready")),
                             instruction("clipboard-ready", 1, 0).decode())
            wait_for(lambda: (owner_id, ("end", "0")) in daemon.history)
            history = [command for selection, command in daemon.history if selection == owner_id]
            start = history.index(("clipboard", "0", "text/plain"))
            end = history.index(("end", "0"))
            transfer = history[start:end]
            self.assertIn(("sync", "17"), transfer)
            self.assertIn(("nop",), transfer)
            self.assertEqual(b"".join(base64.b64decode(command[2]) for command in transfer
                                     if command[0] == "blob"), payload)
        self.assertEqual(set(daemon.owners), {owner_id})

    def test_keeper_waits_for_bitmap_acknowledges_sync_and_supports_seven_owners(self):
        self.daemon.frames_allowed.clear()
        targets = [self.add_target(f"Target {number}") for number in range(7)]
        try:
            with ThreadPoolExecutor(max_workers=8) as pool:
                statuses = list(pool.map(lambda item: self.connect(item)[0], targets + [targets[0]] * 3))
            self.assertEqual(statuses, [200] * len(statuses))
            wait_for(lambda: len(self.daemon.owners) == 7)
            wait_for(lambda: sum(event == ("sync", "1") for _, event in self.daemon.history) == 7)
            self.assertTrue(all(self.status(item)["state"] == "connecting" for item in targets))
        finally:
            self.daemon.frames_allowed.set()
        wait_for(lambda: all(self.status(item)["state"] == "connected" for item in targets))
        self.assertEqual(sum(event == ("owner",) for _, event in self.daemon.history), 7)
        self.assertEqual(sum(event == ("size", "1112", "713", "96") for _, event in self.daemon.history), 7)
        wait_for(lambda: {peer for peer, event in self.daemon.history if event == ("nop",)}
                 == set(self.daemon.owners), seconds=5)

    def test_stalled_owner_resize_does_not_block_another_target(self):
        first, second = (self.add_target(name) for name in ("First", "Second"))
        for target in (first, second):
            self.connect(target)
            wait_for(lambda: self.status(target)["state"] == "connected")
        second_owner = list(self.daemon.owners)[1]
        entered, release = Event(), Event()
        send = GuacdStream.send

        def slow_resize(stream, *elements):
            if elements == ("size", 1200, 900):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError
            send(stream, *elements)

        address = self.server.server_address
        with patch.object(GuacdStream, "send", slow_resize), connected_websocket(
                address, first["id"], self.cookie) as (browser, ws):
            wait_for_frame(ws_events(browser, ws))
            browser.sendall(ws.send(TextMessage(data=instruction("size", 1200, 900).decode())))
            try:
                self.assertTrue(entered.wait(2))
                with connected_websocket(address, second["id"], self.cookie) as (other, other_ws):
                    other.settimeout(1.5)
                    wait_for_frame(ws_events(other, other_ws))
                    self.assertEqual(self.status(second)["state"], "connected")
                    self.daemon.owners[second_owner].sendall(instruction("sync", 18, 1))
                    wait_for(lambda: (second_owner, ("sync", "18")) in self.daemon.history, seconds=1)
            finally:
                release.set()

    def test_handshake_and_windows_errors_are_sanitized_and_clear_green(self):
        for name in ("bad-handshake", "rejected"):
            self.storage.save_target({"name": name, "host": "desktop", "username": name}, None)
            target = next(item for item in self.storage.inventory()["targets"] if item["name"] == name)
            self.connect(target)
            wait_for(lambda: self.status(target)["state"] == "failed")
            self.assertNotIn("private diagnostic", self.status(target)["error"])
        target = self.add_target("Healthy")
        self.connect(target)
        wait_for(lambda: self.status(target)["state"] == "connected")
        owner = next(iter(self.daemon.owners.values()))
        owner.shutdown(2)
        wait_for(lambda: self.status(target)["state"] == "failed")
        self.assertNotIn("private diagnostic", repr(self.request("/api/activity")[1]))

    def test_reconnect_waits_for_retirement_and_recovers_after_failure(self):
        first, second = (self.add_target(name) for name in ("First", "Second"))
        self.connect(first)
        wait_for(lambda: self.status(first)["state"] == "connected")
        old_owner = next(iter(self.daemon.owners))
        self.connect(second)
        wait_for(lambda: self.status(second)["state"] == "connected")
        other_owner = next(owner for owner in self.daemon.owners if owner != old_owner)
        path = f"/api/targets/{first['id']}"
        self.storage.save_target({"name": first["name"], "host": first["host"], "username": "rejected"}, first["id"])
        retiring, finish_retirement = Event(), Event()
        log = self.storage.log

        def hold_retirement(message):
            if message == f"RDP target #{first['id']}: disconnected":
                retiring.set()
                finish_retirement.wait(5)
            log(message)

        with patch.object(self.storage, "log", side_effect=hold_retirement):
            try:
                self.assertEqual(self.request(path + "/reconnect", {"width": 1})[0], 400)
                self.assertEqual(self.status(first)["state"], "connected")
                self.assertEqual(self.request(path + "/reconnect", {})[0], 200)
                self.assertTrue(retiring.wait(3))
                wait_for(lambda: set(self.daemon.owners) == {other_owner})
                self.assertEqual(self.status(first)["state"], "connecting")
                self.assertEqual(self.request(path + "/reconnect", {})[0], 200)
                self.assertEqual(self.connect(first)[0], 200)
                self.assertEqual(set(self.daemon.owners), {other_owner})
            finally:
                finish_retirement.set()
            wait_for(lambda: self.status(first)["state"] == "failed")
        self.assertTrue(self.status(first)["error"])
        self.assertEqual(sum(command == ("owner",) for _, command in self.daemon.history), 3)
        self.assertEqual(self.status(second)["state"], "connected")
        self.storage.save_target({"name": first["name"], "host": first["host"], "username": "operator"}, first["id"])
        self.connect(first)
        wait_for(lambda: self.status(first)["state"] == "connected")
        self.assertEqual(len(self.daemon.owners), 2)
        self.assertIn(other_owner, self.daemon.owners)

    def test_guacd_user_timeout_identifies_viewer_and_owner_separately(self):
        self.storage.save_target({"name": "Desktop", "host": "private-host", "username": "private-user",
                                  "password": "private-password"}, None)
        target = self.storage.inventory()["targets"][0]
        address = self.server.server_address
        with self.assertLogs("rdpterminal.transport", "DEBUG") as logs:
            self.connect(target)
            wait_for(lambda: self.status(target)["state"] == "connected")
            owner, owner_socket = next(iter(self.daemon.owners.items()))
            with connected_websocket(address, target["id"], self.cookie) as (browser, ws):
                events = ws_events(browser, ws)
                wait_for_frame(events)
                browser.sendall(ws.send(TextMessage(data=instruction("sync", 2).decode())))
                wait_for(lambda: any("Viewer" in item and "frame sync acknowledged" in item for item in logs.output))
                viewer_socket = next(iter(self.daemon.viewers[owner]))
                viewer_socket.sendall(instruction("error", "private diagnostic", 776))
                messages = [event.data for event in events if isinstance(event, TextMessage)]
                self.assertIn(instruction("error", "The remote display has closed.", 512).decode(), messages)
            self.assertEqual(self.status(target)["state"], "connected")
            owner_socket.sendall(instruction("error", "private diagnostic", 776))
            wait_for(lambda: self.status(target)["state"] == "failed")
        viewer_end = next(message for message in logs.output if "Viewer" in message and "end reason=" in message)
        owner_end = next(message for message in logs.output if "Owner" in message and "end reason=" in message)
        correlation = owner_end.split(" owner=", 1)[1].split()[0]
        self.assertIn(f"owner={correlation} viewer=", viewer_end)
        for message in (viewer_end, owner_end):
            self.assertIn("reason=guacd_error", message)
            self.assertIn("guacd_status=776", message)
        for secret in (owner, self.cookie, "private-host", "private-user", "private-password", "private diagnostic", PIXEL):
            self.assertNotIn(secret, "\n".join(logs.output))

    def test_slow_browser_queue_limit_detaches_viewer_and_preserves_owner(self):
        target = self.add_target("Slow browser")
        self.connect(target)
        wait_for(lambda: self.status(target)["state"] == "connected")
        owner, owner_socket = next(iter(self.daemon.owners.items()))
        address = self.server.server_address
        with (patch("rdpterminal.tunnel.MAX_BROWSER_BACKLOG", 1024),
              self.assertLogs("rdpterminal.transport.viewer", "WARNING") as logs,
              connected_websocket(address, target["id"], self.cookie) as (browser, ws)):
            events = ws_events(browser, ws)
            wait_for_frame(events)
            viewer_socket = next(iter(self.daemon.viewers[owner]))
            # A burst beyond the remaining queue allowance must end only this viewer.
            viewer_socket.sendall(instruction("blob", 1, "private pixels" * 100))
            wait_for(lambda: any("reason=queue_limit phase=browser_display_queue" in item for item in logs.output))
            self.assertEqual(browser.recv(4096), b"")
        self.assertNotIn("private pixels", "\n".join(logs.output))
        owner_socket.sendall(instruction("sync", 18, 1))
        wait_for(lambda: (owner, ("sync", "18")) in self.daemon.history)
        with connected_websocket(address, target["id"], self.cookie) as (browser, ws):
            wait_for_frame(ws_events(browser, ws))
        self.assertEqual(set(self.daemon.owners), {owner})

    def test_native_owner_handshake_and_invalid_dimensions(self):
        target = self.add_target("Desktop")
        for dimensions in ({"width": 0}, {"height": 4097}, {"width": True},
                           {"dpi": 0}, {"dpi": False}, {"dpi": "144"}, {"dpi": 769}):
            with self.subTest(dimensions=dimensions):
                self.assertEqual(self.connect(target, **dimensions)[0], 400)
        self.assertEqual(self.daemon.history, [])
        self.assertEqual(self.connect(target, width=1695, height=1071, dpi=144)[0], 200)
        wait_for(lambda: self.status(target)["state"] == "connected")
        owner = next(iter(self.daemon.owners))
        self.assertIn((owner, ("size", "1695", "1071", "144")), self.daemon.history)
        connect = next(command for peer, command in self.daemon.history if peer == owner and command[0] == "connect")
        options = dict(zip(PARAMETERS, connect[2:]))
        self.assertEqual({key: options[key] for key in ("resize-method", "force-lossless", "color-depth",
                                                       "dpi", "enable-font-smoothing", "disable-gfx")},
                         {"resize-method": "display-update", "force-lossless": "true", "color-depth": "",
                          "dpi": "144", "enable-font-smoothing": "true", "disable-gfx": "false"})

    def test_graphics_edits_take_effect_only_after_owner_reconnect(self):
        target = self.add_target("Desktop")
        other = self.add_target("Other desktop")
        path = f"/api/targets/{target['id']}"
        fields = ("enable-font-smoothing", "disable-gfx", "enable-wallpaper")

        def graphics_arguments(owner):
            connect = next(command for peer, command in self.daemon.history
                           if peer == owner and command[0] == "connect")
            options = dict(zip(PARAMETERS, connect[2:]))
            return tuple(options[field] for field in fields)

        self.assertEqual(self.connect(other)[0], 200)
        wait_for(lambda: self.status(other)["state"] == "connected")
        other_owner, = self.daemon.owners
        self.assertEqual(self.connect(target)[0], 200)
        wait_for(lambda: self.status(target)["state"] == "connected")
        owner, = set(self.daemon.owners) - {other_owner}
        self.assertEqual(graphics_arguments(owner), ("true", "false", "true"))

        settings = ((False, True, True, ("false", "false", "true")),
                    (True, False, False, ("true", "true", "false")),
                    (False, False, True, ("false", "true", "true")))
        for index, (smoothing, gfx, background, expected) in enumerate(settings, start=2):
            with self.subTest(smoothing=smoothing, gfx=gfx, background=background):
                self.assertEqual(self.request(path, {"name": target["name"], "host": target["host"],
                                                     "username": target["username"], "font_smoothing": smoothing,
                                                     "gfx_enabled": gfx, "desktop_background": background})[0], 200)
                with connected_websocket(self.server.server_address, target["id"], self.cookie) as (stream, ws):
                    events = ws_events(stream, ws)
                    self.assertIsInstance(next(events), AcceptConnection)
                    wait_for_frame(events)
                self.assertEqual(self.status(target)["state"], "connected")
                self.assertEqual(self.status(other)["state"], "connected")
                self.assertEqual(set(self.daemon.owners), {owner, other_owner})
                self.assertEqual(sum(event == ("owner",) for _, event in self.daemon.history), index)

                self.assertEqual(self.request(path + "/disconnect", {})[0], 200)
                wait_for(lambda: self.status(target)["state"] == "disconnected"
                         and set(self.daemon.owners) == {other_owner})
                self.assertEqual(self.connect(target)[0], 200)
                wait_for(lambda: self.status(target)["state"] == "connected")
                new_owner, = set(self.daemon.owners) - {other_owner}
                self.assertNotEqual(new_owner, owner)
                self.assertEqual(graphics_arguments(new_owner), expected)
                owner = new_owner
        self.assertEqual(self.status(other)["state"], "connected")
        self.assertEqual(graphics_arguments(other_owner), ("true", "false", "true"))
        self.assertEqual((self.status(other)["font_smoothing"], self.status(other)["gfx_enabled"]), (1, 1))

    def test_ignored_resize_keeps_owner_and_logs_sanitized_diagnostic(self):
        target = self.add_target("Desktop")
        self.connect(target, dpi=120)
        wait_for(lambda: self.status(target)["state"] == "connected")
        owner = next(iter(self.daemon.owners))
        with patch("rdpterminal.sessions.DISPLAY_UPDATE_TIMEOUT", .1), self.assertLogs("rdpterminal", "WARNING") as logs:
            with connected_websocket(self.server.server_address, target["id"], self.cookie) as (stream, ws):
                wait_for_frame(ws_events(stream, ws))
                for width, height in ((0, 900), (1200, 0), (4097, 900), (1201, 900)):
                    stream.sendall(ws.send(TextMessage(data=instruction("size", width, height).decode())))
                wait_for(lambda: any("did not report the requested desktop size" in message
                                     for message in logs.output))
                stream.sendall(ws.send(TextMessage(data=instruction("size", 1200, 900).decode())))
                stream.sendall(ws.send(TextMessage(data=instruction("key", 65, 1).decode())))
                wait_for(lambda: (owner, ("key", "65", "1")) in self.daemon.history)
        self.assertEqual(self.daemon.resize_history, [(owner, True, ("size", "1200", "900"))])
        self.assertNotIn(owner, "\n".join(logs.output))
        self.assertEqual(self.status(target)["state"], "connected")
        self.assertEqual(set(self.daemon.owners), {owner})

    def test_disconnect_all_stops_displayed_and_persistent_owners(self):
        targets = [self.add_target(name) for name in ("Displayed", "Detached", "Background")]
        for target in targets:
            self.assertEqual(self.connect(target)[0], 200)
        wait_for(lambda: all(self.status(target)["state"] == "connected" for target in targets))
        self.assertEqual(self.request("/api/logout", {})[0], 200)
        self.assertEqual(len(self.daemon.owners), 3)
        self.login()
        with connected_websocket(self.server.server_address, targets[0]["id"], self.cookie) as (stream, ws):
            events = ws_events(stream, ws)
            self.assertIsInstance(next(events), AcceptConnection)
            wait_for_frame(events)
            status, data, _ = self.request("/api/targets/disconnect-all", {})
            self.assertEqual(status, 200)
            self.assertEqual((data["requested"], data["failed"]), (3, []))
            self.assertEqual(stream.recv(4096), b"")
        wait_for(lambda: not self.daemon.owners)
        wait_for(lambda: all(self.status(target)["state"] == "disconnected" for target in targets))
        self.assertEqual(self.request("/api/session")[0], 204)

    def test_origin_input_takeover_logout_reattach_and_disconnect(self):
        target = self.add_target("Desktop")
        self.connect(target)
        wait_for(lambda: self.status(target)["state"] == "connected")
        owner_id = next(iter(self.daemon.owners))
        address = self.server.server_address
        target_id = target["id"]
        for cookie, origin, code in (("", None, b"401"), (self.cookie, "http://foreign.test", b"403")):
            with connected_websocket(address, target_id, cookie, origin=origin) as (stream, _):
                self.assertIn(code, stream.recv(4096).split(b"\r\n", 1)[0])

        with connected_websocket(address, target_id, self.cookie) as (previous, previous_ws):
            events = ws_events(previous, previous_ws)
            self.assertIsInstance(next(events), AcceptConnection)
            wait_for_frame(events)
            unicode_text = base64.b64encode("Unicode 🙂".encode()).decode()
            for message in (instruction("clipboard", 42, "text/plain"), instruction("blob", 42, unicode_text),
                            instruction("end", 42), instruction("file", 43, "text/plain", "forbidden"),
                            instruction("blob", 43, unicode_text),
                            instruction("key", 65, 1), instruction("mouse", 4, 5, 1),
                            instruction("size", 1200, 800), instruction("select", "ssh"),
                            instruction("connect", "forbidden")):
                previous.sendall(previous_ws.send(TextMessage(data=message.decode())))
            wait_for(lambda: (owner_id, True, ("size", "1200", "800")) in self.daemon.resize_history)
            self.assertIn((owner_id, ("blob", "42", unicode_text)), self.daemon.history)
            self.assertNotIn((owner_id, ("blob", "43", unicode_text)), self.daemon.history)
            # A new independently authenticated browser takes over the existing keeper.
            prior_cookie = self.cookie
            self.cookie = ""
            self.login()
            with connected_websocket(address, target_id, self.cookie) as (stream, ws):
                events = ws_events(stream, ws)
                self.assertIsInstance(next(events), AcceptConnection)
                wait_for_frame(events)
                self.assertEqual(previous.recv(4096), b"")
                wait_for(lambda: (owner_id, ("key", "65", "0")) in self.daemon.history)
                self.assertIn((owner_id, ("mouse", "4", "5", "0")), self.daemon.history)
                self.assertFalse(any(event == ("select", "ssh") or event == ("connect", "forbidden")
                                     for _, event in self.daemon.history))
                stream.sendall(ws.send(TextMessage(data=instruction("size", 1400, 900).decode())))
                wait_for(lambda: (owner_id, True, ("size", "1400", "900")) in self.daemon.resize_history)
                self.assertEqual(self.request("/api/logout", {})[0], 200)
                self.assertEqual(stream.recv(4096), b"")
            self.assertEqual(set(self.daemon.owners), {owner_id})
            self.cookie = prior_cookie
            self.assertEqual(self.status(target)["state"], "connected")
            with connected_websocket(address, target_id, self.cookie) as (stream, ws):
                events = ws_events(stream, ws)
                self.assertIsInstance(next(events), AcceptConnection)
                wait_for_frame(events)
                stream.sendall(ws.send(TextMessage(data=instruction("size", 1024, 700).decode())))
                wait_for(lambda: (owner_id, True, ("size", "1024", "700")) in self.daemon.resize_history)
                self.assertEqual(sum(event == ("owner",) for _, event in self.daemon.history), 1)
                self.assertEqual(self.request(f"/api/targets/{target_id}/disconnect", {})[0], 200)
                self.assertEqual(stream.recv(4096), b"")
        wait_for(lambda: not self.daemon.owners)
        wait_for(lambda: self.status(target)["state"] == "disconnected")
