"""Authenticated, single-controller Guacamole WebSocket viewer."""

import base64
from collections import deque
import logging
from select import select
from threading import Lock
from time import monotonic
from uuid import uuid4

from wsproto import WSConnection
from wsproto.connection import ConnectionType
from wsproto.events import AcceptConnection, BytesMessage, CloseConnection, Ping, Request, TextMessage
from wsproto.utilities import LocalProtocolError, RemoteProtocolError

from .guacamole import (MAX_DESKTOP_SIZE, MIN_DESKTOP_SIZE, DaemonUnavailable, GuacdStream,
                        Parser, ProtocolError, close_socket, desktop_update, guacd_status, instruction, traffic_age)
from .sessions import KEEPALIVE, ViewerUnavailable

MAX_MESSAGE = 16_384
MAX_CLIPBOARD = 256 * 1024
CLIPBOARD_BLOB_BYTES = 6048
MAX_GUACD_BACKLOG = 512 * 1024
MAX_BROWSER_BACKLOG = 8 * 1024 * 1024
WRITE_TIMEOUT = 5
PROGRESS_WARNING = 10
INTERNAL_ERROR = 512
LOG = logging.getLogger("rdpterminal.transport.viewer")
CLIPBOARD_LOG = logging.getLogger(__name__)


class QueueLimit(ProtocolError):
    pass


def numbers(args, limits):
    if len(args) != len(limits):
        return False
    return all(value.isascii() and value.isdecimal() and len(value) <= 18 and int(value) <= limit
               for value, limit in zip(args, limits))


def websocket(headers, path):
    if headers.get("Sec-WebSocket-Protocol", "").strip() != "guacamole":
        raise ProtocolError("Unsupported tunnel subprotocol.")
    ws = WSConnection(ConnectionType.SERVER)
    ws.initiate_upgrade_connection([(name.encode(), value.encode("latin-1")) for name, value in headers.raw_items()],
                                   path)
    if not any(isinstance(event, Request) for event in ws.events()):
        raise ProtocolError("Invalid WebSocket request.")
    return ws


class SocketWrites:
    """Bounded output with priority between complete protocol messages."""

    def __init__(self, limit, phase):
        self.limit = limit
        self.phase = phase
        self.normal = deque()
        self.urgent = deque()
        self.partial = None
        self.size = 0
        self.progress = None

    def append(self, packet, *, operation=(), urgent=False):
        if self.size + len(packet) > self.limit:
            raise QueueLimit(self.phase)
        if not self.size:
            self.progress = monotonic()
        self.size += len(packet)
        (self.urgent if urgent else self.normal).append((memoryview(packet), operation))

    def flush(self, sock):
        queue = self.urgent or self.normal
        packet, operation = self.partial or queue[0]
        try:
            written = sock.send(packet)
        except BlockingIOError:
            return ()
        if not written:
            raise EOFError
        if not self.partial:
            queue.popleft()
        self.size -= written
        self.progress = monotonic()
        if written < len(packet):
            self.partial = (packet[written:], operation)
            return ()
        self.partial = None
        return operation

    def stalled(self, now):
        return self.size and now - self.progress >= WRITE_TIMEOUT


class Viewer:
    def __init__(self, browser, ws, token, authenticated):
        self.browser = browser
        self.ws = ws
        self.token = token
        self.authenticated = authenticated
        self.trace_id = uuid4().hex
        self.lock = Lock()
        self.stream = None
        self.stopped = False
        self.stop_reason = None
        self.keys = set()
        self.requested_keys = set()
        self.mouse = None
        self.clipboard = None
        self.latest_sync = -1
        self.acknowledged_sync = -1
        self.first_desktop_sync = None
        self.sync_pending_since = None
        self.last_browser_rx = None
        self.last_sync_ack = None
        self.last_keepalive = None
        self.message = ""
        self.guacd_writes = SocketWrites(MAX_GUACD_BACKLOG, "guacd_input_queue")
        self.browser_writes = SocketWrites(MAX_BROWSER_BACKLOG, "browser_display_queue")
        self.relaying = False
        self.phase = "claim"

    def stop(self, reason):
        with self.lock:
            if self.stopped:
                return
            self.stop_reason = reason
            self.stopped = True
            close_socket(self.browser)
            if self.stream:
                try:
                    # Finish any partial instruction before releasing forwarded input.
                    prefix = b""
                    if self.guacd_writes.partial:
                        remainder, operation = self.guacd_writes.partial
                        prefix = remainder.tobytes()
                        self.input_sent(operation)
                    releases = [instruction("key", key, 0) for key in self.keys]
                    if self.mouse and int(self.mouse[2]) & 7:
                        releases.append(instruction("mouse", *self.mouse[:2], 0))
                    if prefix or releases:
                        self.stream.socket.send(prefix + b"".join(releases))
                except OSError:
                    pass
                self.stream.close()

    def send_browser(self, *elements):
        packet = TextMessage(data=instruction(*elements).decode())
        if self.relaying:
            self.browser_writes.append(self.ws.send(packet))
            return
        with self.lock:
            if not self.stopped and self.authenticated():
                self.browser.sendall(self.ws.send(packet))

    def send_guacd(self, *elements):
        opcode = elements[0]
        self.guacd_writes.append(instruction(*elements),
                                 operation=elements if opcode in {"key", "mouse", "sync", "nop"} else (),
                                 urgent=opcode in {"sync", "nop"})

    def input_sent(self, operation):
        if not operation:
            return
        opcode, *args = operation
        if opcode == "key":
            if args[1] == "1":
                self.keys.add(args[0])
            else:
                self.keys.discard(args[0])
        elif opcode == "mouse":
            self.mouse = args

    def run(self, sessions, target_id):
        accepted = False
        claimed = False
        started = monotonic()
        reason = "viewer_ended"
        try:
            connection_id, owner_id = sessions.claim(target_id, self)
            claimed = True
            context = (target_id, owner_id, self.trace_id)
            LOG.debug("Viewer target=%d owner=%s viewer=%s claimed", *context)
            self.phase = "browser_upgrade_write"
            with self.lock:
                if self.stopped or not self.authenticated():
                    reason = "authentication_ended"
                    return
                self.browser.settimeout(2)
                self.browser.sendall(self.ws.send(AcceptConnection(subprotocol="guacamole")))
                accepted = True
            self.send_browser("", uuid4().hex)
            self.phase = "guacd_tcp_connect"
            stream = GuacdStream(sessions.address)
            with self.lock:
                if self.stopped:
                    stream.close()
                    return
                self.stream = stream
            self.phase = "guacd_handshake"
            if stream.handshake(connection_id, (1024, 768, 96), {"read-only": "false"}) != connection_id:
                raise ProtocolError("Unexpected guacd connection.")
            LOG.debug("Viewer target=%d owner=%s viewer=%s handshake ready elapsed_s=%.1f",
                      *context, monotonic() - started)
            reason = self.relay(sessions, target_id, context)
        except ViewerUnavailable:
            raise
        except QueueLimit as failure:
            self.phase = failure.args[0]
            reason = "queue_limit"
        except (DaemonUnavailable, EOFError, OSError, ProtocolError, LocalProtocolError,
                RemoteProtocolError, UnicodeError, ValueError) as failure:
            reason = ("browser_closed" if self.phase.startswith("browser_")
                      and isinstance(failure, (EOFError, BrokenPipeError, ConnectionResetError))
                      else type(failure).__name__)
            if accepted and not self.relaying:
                try:
                    self.send_browser("error", "Desktop attachment ended.", INTERNAL_ERROR)
                except (OSError, LocalProtocolError):
                    pass
        finally:
            if claimed:
                sessions.detach(target_id, self)
                if self.stop_reason != "viewer_cleanup":
                    reason = self.stop_reason
                now = monotonic()
                normal = {"controller_takeover", "authentication_revoked", "authentication_ended", "browser_closed",
                          "owner_stop_requested", "owner_ended"}
                stream = self.stream
                LOG.log(logging.DEBUG if reason in normal else logging.WARNING,
                        "Viewer target=%d owner=%s viewer=%s end reason=%s phase=%s handshake=%s guacd_status=%s "
                        "elapsed_s=%.1f last_guacd_rx_s=%s last_browser_rx_s=%s last_sync_ack_s=%s "
                        "last_keepalive_s=%s queued_browser_bytes=%d queued_guacd_bytes=%d",
                        *context, reason, self.phase, stream.handshake_phase if stream else "-",
                        stream.peer_status if stream else None, now - started,
                        traffic_age(now, stream.last_received if stream else None), traffic_age(now, self.last_browser_rx),
                        traffic_age(now, self.last_sync_ack), traffic_age(now, self.last_keepalive),
                        self.browser_writes.size, self.guacd_writes.size)

    def relay(self, sessions, target_id, context):
        guacd = self.stream.socket
        with self.lock:
            if self.stopped:
                return self.stop_reason
            guacd.setblocking(False)
            self.browser.setblocking(False)
            self.relaying = True
        first_frame_deadline = monotonic() + PROGRESS_WARNING
        next_keepalive = monotonic() + KEEPALIVE
        daemon_end = None
        has_desktop_update = False
        sync_warned = False
        while not self.stopped and self.authenticated():
            while not daemon_end and self.stream.pending:
                opcode, *args = self.stream.pending.popleft()
                self.phase = "browser_display_queue"
                if opcode == "error":
                    self.stream.peer_status = guacd_status(args)
                    self.send_browser("error", "The remote display has closed.", INTERNAL_ERROR)
                if opcode in {"error", "disconnect"}:
                    daemon_end = "guacd_error" if opcode == "error" else "guacd_disconnect"
                    break
                if desktop_update(opcode, args):
                    has_desktop_update = True
                if opcode == "sync" and args and numbers(args[:1], (10**17,)):
                    self.latest_sync = int(args[0])
                    if self.latest_sync > self.acknowledged_sync and self.sync_pending_since is None:
                        self.sync_pending_since = monotonic()
                    if has_desktop_update and self.first_desktop_sync is None:
                        self.first_desktop_sync = self.latest_sync
                        LOG.debug("Viewer target=%d owner=%s viewer=%s first desktop frame queued", *context)
                if opcode not in {"log", "ready", "args", "required", "clipboard-ready"}:
                    self.send_browser(opcode, *args)
            now = monotonic()
            if self.browser_writes.stalled(now):
                self.phase = "browser_display_write"
                return "browser_write_stalled"
            if not daemon_end and self.guacd_writes.stalled(now):
                self.phase = "guacd_input_write"
                return "guacd_write_stalled"
            if (not daemon_end and self.first_desktop_sync is None and first_frame_deadline is not None
                    and now >= first_frame_deadline):
                LOG.warning("Viewer target=%d owner=%s viewer=%s no desktop frame yet last_guacd_rx_s=%s",
                            *context, traffic_age(now, self.stream.last_received))
                first_frame_deadline = None
            if (not daemon_end and not sync_warned and self.sync_pending_since is not None
                    and now - self.sync_pending_since >= PROGRESS_WARNING):
                LOG.warning("Viewer target=%d owner=%s viewer=%s sync acknowledgment stalled "
                            "last_browser_rx_s=%s queued_browser_bytes=%d queued_guacd_bytes=%d",
                            *context, traffic_age(now, self.last_browser_rx),
                            self.browser_writes.size, self.guacd_writes.size)
                sync_warned = True
            if not daemon_end and now >= next_keepalive:
                self.phase = "guacd_keepalive_queue"
                self.send_guacd("nop")
                next_keepalive = now + KEEPALIVE
            read_sockets = [] if daemon_end else [guacd, self.browser]
            write_sockets = [self.browser] if self.browser_writes.size else []
            if not daemon_end and self.guacd_writes.size:
                write_sockets.append(guacd)
            if daemon_end and not write_sockets:
                self.phase = "guacd_receive_end"
                return daemon_end
            self.phase = "relay_wait"
            readable, writable, _ = select(read_sockets, write_sockets, [], .5)
            if guacd in readable:
                self.phase = "guacd_display_read"
                self.stream.receive()
            if self.browser in readable:
                self.phase = "browser_read"
                reason = self.receive_browser(sessions, target_id)
                if reason:
                    return reason
            operation = ()
            with self.lock:
                if self.stopped or not self.authenticated():
                    break
                if guacd in writable:
                    self.phase = "guacd_input_write"
                    operation = self.guacd_writes.flush(guacd)
                    self.input_sent(operation)
                if self.browser in writable:
                    self.phase = "browser_display_write"
                    self.browser_writes.flush(self.browser)
            if operation:
                self.protocol_sent(operation, context)
        return self.stop_reason or "authentication_ended"

    def protocol_sent(self, operation, context):
        opcode = operation[0]
        if opcode == "sync":
            sync = int(operation[1])
            now = monotonic()
            self.last_sync_ack = now
            if sync > self.acknowledged_sync:
                if self.first_desktop_sync is not None and self.acknowledged_sync < self.first_desktop_sync <= sync:
                    LOG.debug("Viewer target=%d owner=%s viewer=%s first desktop frame sync acknowledged", *context)
                self.acknowledged_sync = sync
                self.sync_pending_since = now if sync < self.latest_sync else None
        elif opcode == "nop":
            self.last_keepalive = monotonic()
        elif opcode == "clipboard-ready":
            self.phase = "browser_clipboard_completion_queue"
            self.send_browser(*operation)

    def receive_browser(self, sessions, target_id):
        data = self.browser.recv(16384)
        if not data:
            return "browser_closed"
        self.last_browser_rx = monotonic()
        self.ws.receive_data(data)
        for event in self.ws.events():
            if isinstance(event, CloseConnection):
                return "browser_closed"
            if isinstance(event, BytesMessage):
                return "unexpected_browser_binary"
            if isinstance(event, Ping):
                self.browser_writes.append(self.ws.send(event.response()))
            if isinstance(event, TextMessage):
                self.message += event.data
                if len(self.message) > MAX_MESSAGE:
                    return "browser_message_limit"
                if event.message_finished:
                    parser = Parser(MAX_MESSAGE)
                    commands = parser.feed(self.message.encode())
                    self.message = ""
                    if len(commands) != 1 or not parser.complete():
                        return "invalid_browser_instruction"
                    self.browser_instruction(sessions, target_id, *commands[0])
        return None

    def browser_instruction(self, sessions, target_id, opcode, *args):
        if opcode == "" and len(args) == 2 and args[0] == "ping" and numbers(args[1:], (10**17,)):
            self.send_browser("", *args)
        elif opcode == "sync" and numbers(args, (10**17,)) and int(args[0]) <= self.latest_sync:
            self.send_guacd(opcode, *args)
        elif opcode == "key" and numbers(args, (0x11FFFFF, 1)):
            key, pressed = (str(int(value)) for value in args)
            if pressed == "0":
                self.requested_keys.discard(key)
                self.send_guacd(opcode, key, pressed)
            elif len(self.requested_keys) < 64:
                self.requested_keys.add(key)
                self.send_guacd(opcode, key, pressed)
        elif opcode == "mouse" and numbers(args, (8192, 8192, 31)):
            self.send_guacd(opcode, *args)
        elif opcode == "size" and numbers(args, (MAX_DESKTOP_SIZE, MAX_DESKTOP_SIZE)):
            width, height = map(int, args)
            if min(width, height) >= MIN_DESKTOP_SIZE:
                sessions.request_size(target_id, self, width, height)
        elif opcode == "ack" and len(args) == 3 and numbers((args[0], args[2]), (65535, 1024)):
            self.send_guacd(opcode, args[0], "", args[2])
        elif opcode in {"clipboard", "blob", "end"}:
            self.clipboard_instruction(opcode, args)

    def clipboard_instruction(self, opcode, args):
        if not args or not numbers(args[:1], (65535,)):
            return
        index = args[0]
        if (opcode == "clipboard" and len(args) in {2, 3} and args[1] == "text/plain"
                and (len(args) == 2 or numbers(args[2:], (10**17,)))):
            self.clipboard = (index, args[2] if len(args) == 3 else None, bytearray())
        elif self.clipboard and index == self.clipboard[0]:
            _, request_id, payload = self.clipboard
            if opcode == "blob" and len(args) == 2:
                try:
                    chunk = base64.b64decode(args[1], validate=True)
                except ValueError:
                    self.reject_clipboard(request_id, "invalid base64")
                    return
                if len(payload) + len(chunk) >= MAX_CLIPBOARD:
                    self.reject_clipboard(request_id, "size limit exceeded")
                    return
                payload.extend(chunk)
            elif opcode == "end" and len(args) == 1:
                self.clipboard = None
                try:
                    text = payload.decode("utf-8")
                except UnicodeError:
                    self.reject_clipboard(request_id, "invalid UTF-8")
                    return
                if not text or "\0" in text:
                    self.reject_clipboard(request_id, "empty text or embedded NUL")
                    return
                if len(text.encode("utf-16-le")) + 2 > MAX_CLIPBOARD:
                    self.reject_clipboard(request_id, "RDP Unicode clipboard size limit exceeded")
                    return
                # guacd clears its current clipboard as soon as a stream opens.
                # Queue complete, validated text and let the relay send it in
                # bounded writes, with sync and keepalives between instructions.
                self.send_guacd("clipboard", index, "text/plain")
                for offset in range(0, len(payload), CLIPBOARD_BLOB_BYTES):
                    self.send_guacd("blob", index, base64.b64encode(
                        payload[offset:offset + CLIPBOARD_BLOB_BYTES]).decode("ascii"))
                # This confirms forwarding. Guacamole exposes no CLIPRDR
                # readiness acknowledgment to the viewer.
                completion = ("clipboard-ready", request_id, 0) if request_id is not None else ()
                self.guacd_writes.append(instruction("end", index), operation=completion)

    def reject_clipboard(self, request_id, reason):
        self.clipboard = None
        CLIPBOARD_LOG.warning("Clipboard transfer rejected: %s.", reason)
        if request_id is not None:
            self.send_browser("clipboard-ready", request_id, 256)
