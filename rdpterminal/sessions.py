"""Owner connections belong to the application, independently of browser viewers."""

from dataclasses import dataclass, field
import logging
from select import select
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic
from uuid import uuid4

from .guacamole import (DEFAULT_DPI, DaemonUnavailable, GuacdStream, HandshakeTimeout, ProtocolError,
                        desktop_update, guacd_status, traffic_age)

ACTIVE = {"connecting", "connected", "disconnecting"}
KEEPALIVE = 3
OWNER_READY_TIMEOUT = 45
DISPLAY_UPDATE_TIMEOUT = 5
DISPLAY_UPDATE_INTERVAL = 0.2
LOG = logging.getLogger("rdpterminal.transport.owner")


class ViewerUnavailable(Exception):
    pass


@dataclass
class Session:
    trace_id: str = field(default_factory=lambda: uuid4().hex)
    state: str = "connecting"
    error: str = ""
    stream: GuacdStream | None = None
    connection_id: str = ""
    viewer: object | None = None
    pending_size: tuple[int, int] | None = None
    reconnect_dimensions: tuple[int, int, int] | None = None
    stopped: Event = field(default_factory=Event)
    worker: Thread | None = None
    phase: str = "configuration"
    last_sync_ack: float | None = None
    last_keepalive: float | None = None

    @property
    def public_state(self):
        return "connecting" if self.reconnect_dimensions is not None else self.state


class RdpSessions:
    def __init__(self, storage, address=("127.0.0.1", 4822)):
        self.storage = storage
        self.address = address
        self.lock = Lock()
        self.sessions = {}
        self.closed = False

    def states(self):
        with self.lock:
            return {key: session.public_state for key, session in self.sessions.items()}

    def snapshot(self):
        with self.lock:
            return {key: (session.public_state, session.error) for key, session in self.sessions.items()}

    def connect(self, target_id, dimensions=(1024, 768, DEFAULT_DPI)):
        with self.lock:
            old = self.sessions.get(target_id)
            if self.closed or (old and old.state in ACTIVE):
                return
            self.start_owner(target_id, dimensions)

    def start_owner(self, target_id, dimensions):
        # Caller holds the registry lock.
        session = Session()
        self.sessions[target_id] = session
        session.worker = Thread(target=self.keep, args=(target_id, session, dimensions), daemon=True)
        session.worker.start()

    def reconnect(self, target_id, dimensions):
        with self.lock:
            session = self.sessions.get(target_id)
            if self.closed or not session or session.state != "connected":
                return False
            self.stop_owner(session)
            session.reconnect_dimensions = dimensions
            return True

    def disconnect(self, target_id):
        with self.lock:
            session = self.sessions.get(target_id)
            if not session or session.state not in ACTIVE:
                return
            self.stop_owner(session)

    def stop_owner(self, session):
        session.reconnect_dimensions = None
        session.state = "disconnecting"
        session.stopped.set()
        if session.viewer:
            session.viewer.stop("owner_stop_requested")
        if session.stream:
            session.stream.close()

    def close(self):
        with self.lock:
            self.closed = True
            workers = []
            for session in self.sessions.values():
                if session.state in ACTIVE:
                    self.stop_owner(session)
                if session.worker:
                    workers.append(session.worker)
        for worker in workers:
            worker.join(timeout=4)

    def forget(self, target_id):
        with self.lock:
            self.sessions.pop(target_id, None)

    def claim(self, target_id, viewer):
        with self.lock:
            session = self.sessions.get(target_id)
            if not session or session.state != "connected" or not viewer.authenticated():
                raise ViewerUnavailable
            if session.viewer:
                session.viewer.stop("controller_takeover")
            session.viewer = viewer
            session.pending_size = None
            return session.connection_id, session.trace_id

    def detach(self, target_id, viewer):
        with self.lock:
            session = self.sessions.get(target_id)
            viewer.stop("viewer_cleanup")
            if session and session.viewer is viewer:
                session.viewer = None
                session.pending_size = None

    def revoke(self, token):
        with self.lock:
            for session in self.sessions.values():
                if session.viewer and session.viewer.token == token:
                    session.viewer.stop("authentication_revoked")
                    session.viewer = None
                    session.pending_size = None

    def request_size(self, target_id, viewer, width, height):
        with self.lock:
            session = self.sessions.get(target_id)
            if session and session.state == "connected" and session.viewer is viewer and viewer.authenticated():
                # Guacamole's RDP Display Update channel requires an even width.
                session.pending_size = (width & ~1, height)

    def keep(self, target_id, session, dimensions):
        stream = None
        error = ""
        reason = "stopped"
        started = monotonic()
        LOG.debug("Owner target=%d owner=%s starting", target_id, session.trace_id)
        try:
            target = self.storage.connection_target(target_id)
            session.phase = "guacd_tcp_connect"
            stream = GuacdStream(self.address)
            with self.lock:
                if session.stopped.is_set():
                    return
                session.stream = stream
            options = {
                "hostname": target["host"], "port": target["port"], "username": target["username"],
                "password": target["password"] or "", "domain": target["domain"], "security": "any",
                "ignore-cert": "true" if target["ignore_certificate"] else "false",
                # Match the handshake DPI so guacd's resize conversion is 1:1.
                "dpi": dimensions[2], "resize-method": "display-update", "force-lossless": "true",
                "enable-font-smoothing": "true" if target["font_smoothing"] else "false",
                "disable-gfx": "false" if target["gfx_enabled"] else "true",
                "enable-wallpaper": "true" if target["desktop_background"] else "false",
                "disable-audio": "true",
                "disable-upload": "true", "disable-download": "true",
            }
            session.phase = "guacd_handshake"
            connection_id = stream.handshake("rdp", dimensions, options)
            del target, options
            LOG.debug("Owner target=%d owner=%s handshake ready elapsed_s=%.1f",
                      target_id, session.trace_id, monotonic() - started)
            self.drain_owner(target_id, session, stream, connection_id)
        except DaemonUnavailable as failure:
            error = str(failure)
            reason = "guacd_unavailable"
        except RdpFailure as failure:
            error = str(failure)
            reason = failure.reason
        except (EOFError, OSError) as failure:
            error = "The RDP transport closed. Double-click to reconnect."
            reason = type(failure).__name__
        except (ProtocolError, UnicodeError, ValueError) as failure:
            error = "guacd did not complete the RDP protocol exchange."
            reason = "handshake_timeout" if isinstance(failure, HandshakeTimeout) else "protocol_error"
        except Exception as failure:
            error = "RDP setup failed. Check the target configuration and guacd service."
            reason = type(failure).__name__
        finally:
            if stream:
                stream.close()
            with self.lock:
                if session.viewer:
                    session.viewer.stop("owner_ended")
                    session.viewer = None
                session.stream = None
                session.connection_id = ""
                session.pending_size = None
                stopped = session.stopped.is_set()
                session.state = "disconnecting"
            now = monotonic()
            LOG.log(logging.DEBUG if stopped else logging.WARNING,
                    "Owner target=%d owner=%s end reason=%s phase=%s handshake=%s guacd_status=%s "
                    "elapsed_s=%.1f last_guacd_rx_s=%s last_guacd_tx_s=%s last_sync_ack_s=%s last_keepalive_s=%s",
                    target_id, session.trace_id, "stop_requested" if stopped else reason, session.phase,
                    stream.handshake_phase if stream else "-", stream.peer_status if stream else None,
                    now - started, traffic_age(now, stream.last_received if stream else None),
                    traffic_age(now, stream.last_sent if stream else None), traffic_age(now, session.last_sync_ack),
                    traffic_age(now, session.last_keepalive))
            try:
                self.storage.log(f"RDP target #{target_id}: {'disconnected' if stopped else error}")
            except sqlite3.Error:
                LOG.error("Could not record an RDP activity event.")
            with self.lock:
                session.error = "" if session.stopped.is_set() else error
                session.state = "failed" if session.error else "disconnected"
                # Transport and viewer cleanup has finished. Publish the replacement
                # atomically, with no interval where another connect can take its slot.
                if not self.closed and session.reconnect_dimensions is not None:
                    self.start_owner(target_id, session.reconnect_dimensions)

    def drain_owner(self, target_id, session, stream, connection_id):
        deadline = monotonic() + OWNER_READY_TIMEOUT
        next_keepalive = monotonic() + KEEPALIVE
        last_received = monotonic()
        has_desktop_update = False
        desktop_size = requested_size = resize_deadline = None
        next_resize = 0
        resize_warned = False
        while not session.stopped.is_set():
            while stream.pending:
                opcode, *args = stream.pending.popleft()
                if opcode == "sync" and args:
                    session.phase = "guacd_sync_write"
                    stream.send("sync", args[0])
                    session.last_sync_ack = stream.last_sent
                    # RDP's snapshot and frame barriers can include early blank syncs.
                    # Require an actual bitmap update to the default desktop layer.
                    if has_desktop_update and session.state == "connecting":
                        with self.lock:
                            if session.stopped.is_set():
                                return
                            session.connection_id = connection_id
                            session.state = "connected"
                        LOG.debug("Owner target=%d owner=%s first desktop frame sync acknowledged",
                                  target_id, session.trace_id)
                elif opcode == "size" and len(args) == 3 and args[0] == "0":
                    desktop_size = tuple(map(int, args[1:]))
                    if desktop_size == requested_size:
                        requested_size = resize_deadline = None
                        resize_warned = False
                elif desktop_update(opcode, args):
                    has_desktop_update = True
                elif opcode == "error":
                    session.phase = "guacd_receive_error"
                    stream.peer_status = guacd_status(args)
                    raise RdpFailure.from_status(stream.peer_status)
                elif opcode == "disconnect":
                    raise RdpFailure("The RDP transport closed. Double-click to reconnect.", "guacd_disconnect")
                elif opcode == "required":
                    raise RdpFailure("Windows requires additional credentials. Check the saved RDP credentials.",
                                     "credentials_required")
                elif opcode in {"clipboard", "audio", "video", "file", "pipe"} and args:
                    session.phase = "guacd_stream_ack_write"
                    stream.send("ack", args[0], "Stream unavailable to owner", 256)
            session.phase = "awaiting_first_frame" if session.state == "connecting" else "guacd_read"
            now = monotonic()
            if session.state == "connecting" and now >= deadline:
                raise RdpFailure("No desktop frame arrived. Check Windows reachability, credentials, and certificate trust.",
                                 "first_frame_timeout")
            if now - last_received >= 30:
                raise RdpFailure("guacd stopped responding. Check the transport service.", "guacd_read_idle")
            if now >= next_keepalive:
                session.phase = "guacd_keepalive_write"
                stream.send("nop")
                session.last_keepalive = stream.last_sent
                next_keepalive = now + KEEPALIVE
            if now >= next_resize:
                with self.lock:
                    pending = session.pending_size
                    session.pending_size = None
                    authorized = (pending and session.state == "connected" and session.viewer
                                  and session.viewer.authenticated())
                if authorized and pending != (requested_size or desktop_size):
                    # The authorized request is now in flight. Only this owner writes to its socket.
                    session.phase = "guacd_resize_write"
                    stream.send("size", *pending)
                    requested_size = pending
                    resize_deadline = stream.last_sent + DISPLAY_UPDATE_TIMEOUT
                    next_resize = stream.last_sent + DISPLAY_UPDATE_INTERVAL
            if resize_deadline is not None and now >= resize_deadline:
                if not resize_warned:
                    LOG.warning("Owner target=%d owner=%s did not report the requested desktop size. "
                                "Display Update may be unavailable or rejected.", target_id, session.trace_id)
                    resize_warned = True
                resize_deadline = None
            session.phase = "awaiting_first_frame" if session.state == "connecting" else "guacd_read"
            if select([stream.socket], [], [], 0.5)[0]:
                stream.receive()
                last_received = monotonic()


class RdpFailure(Exception):
    def __init__(self, message, reason):
        super().__init__(message)
        self.reason = reason

    @classmethod
    def from_status(cls, status):
        if status in {769, 771}:
            return cls("Windows rejected the RDP connection. Check credentials and certificate trust.", "guacd_error")
        if status in {514, 519, 520}:
            return cls("Windows is unavailable or refused the connection. Check network access and RDP settings.",
                       "guacd_error")
        return cls("The RDP connection failed. Check Windows, certificate trust, and guacd logs.", "guacd_error")
