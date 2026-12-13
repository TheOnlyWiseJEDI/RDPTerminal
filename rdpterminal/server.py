"""HTTP application for the RDPTerminal workspace."""

from datetime import datetime, timezone
import hashlib
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import re
from secrets import token_urlsafe
import sqlite3
from socket import AF_INET, SOCK_DGRAM, SO_BROADCAST, SOL_SOCKET, socket
from threading import Lock
from time import monotonic
from urllib.parse import quote, urlsplit

from cryptography.fernet import InvalidToken
from wsproto.utilities import RemoteProtocolError

from . import __version__, backup, documentation
from .availability import Availability, AvailabilityError
from .guacamole import DEFAULT_DPI, MAX_DESKTOP_DPI, MAX_DESKTOP_SIZE, MIN_DESKTOP_SIZE, ProtocolError
from .sessions import ACTIVE, RdpSessions, ViewerUnavailable
from .storage import text, verify_password, website_url
from .tunnel import Viewer, websocket

STATIC = Path(__file__).parent / "static"
COOKIE = "rdpterminal_session"
SESSION_SECONDS = 12 * 60 * 60
BACKUP_BODY_SECONDS = 30
LOG = logging.getLogger("rdpterminal")
ASSETS = {
    "/rdpterminal.css": ("rdpterminal.css", "text/css"),
    "/rdpterminal.js": ("rdpterminal.js", "text/javascript"),
    "/login.js": ("login.js", "text/javascript"),
    "/rdptlogo.png": ("rdptlogo.png", "image/png"),
    "/desktop.js": ("desktop.js", "text/javascript"),
    "/navigator.js": ("navigator.js", "text/javascript"),
    "/documentation.js": ("documentation.js", "text/javascript"),
    "/drawer.js": ("drawer.js", "text/javascript"),
    "/backup.js": ("backup.js", "text/javascript"),
    "/vendor/guacamole.js": ("vendor/guacamole-1.6.0.min.js", "text/javascript"),
    "/vendor/LICENSE": ("vendor/LICENSE", "text/plain"),
    "/vendor/NOTICE": ("vendor/NOTICE", "text/plain"),
}
CSP = ("default-src 'self'; frame-src 'none'; frame-ancestors 'none'; "
       "img-src 'self' blob: data:; object-src 'none'; base-uri 'none'; form-action 'self'")


class RequestError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def browser_origin(value):
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
            or parsed.path or parsed.query or parsed.fragment or any(character.isspace() for character in value)):
        raise ValueError("Use an HTTP or HTTPS origin with no path or credentials.")
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port
    if port is not None and port != (443 if parsed.scheme == "https" else 80):
        host += f":{port}"
    return f"{parsed.scheme}://{host}"


class Server(ThreadingHTTPServer):
    def __init__(self, address, storage, *, secure_cookie=False, sessions=None,
                 guacd_address=("127.0.0.1", 4822), origins=(), listener_overrides=(False, False)):
        self.origins = frozenset(browser_origin(origin) for origin in origins)
        self.sessions = None
        self.availability = None
        super().__init__(address, Handler)
        self.storage = storage
        self.secure_cookie = secure_cookie
        self.sessions = sessions if sessions is not None else RdpSessions(storage, guacd_address)
        self.connection_lock = Lock()
        self.backup_lock = Lock()
        self.auth = {}
        self.auth_lock = Lock()
        self.listener_address = address
        self.listener_overrides = listener_overrides
        self.availability = Availability(storage)

    def browser_session(self, token, *, create=False, revoke=False):
        key = hashlib.sha256(token.encode()).digest()
        with self.auth_lock:
            now = monotonic()
            self.auth = {key: expiry for key, expiry in self.auth.items() if expiry > now}
            if create:
                self.auth[key] = now + SESSION_SECONDS
            elif revoke:
                self.auth.pop(key, None)
            return key in self.auth

    def state(self):
        states = self.sessions.snapshot()
        with self.availability.condition:
            data = self.storage.inventory()
            for target in data["targets"]:
                target["state"], target["error"] = states.get(target["id"], ("disconnected", ""))
                target["availability"] = self.availability.status(target)
            data["settings"] = self.storage.availability_preferences()
            host, port = self.storage.listener()
        active_host, active_port = self.server_address
        startup_host, startup_port = self.listener_address
        host_override, port_override = self.listener_overrides
        data["settings"].update({
            "bind_host": host, "bind_port": port,
            "effective_host": active_host, "effective_port": active_port,
            "bind_host_overridden": host_override, "bind_port_overridden": port_override,
            "restart_required": ((not host_override and host != startup_host)
                                 or (not port_override and port != startup_port)),
        })
        return data

    def server_close(self):
        if self.availability is not None:
            self.availability.close()
        if self.sessions is not None:
            self.sessions.close()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    server_version = f"RDPTerminal/{__version__}"

    def log_message(self, format, *args):
        # Never log raw paths, HTTP headers or submitted bodies.
        pass

    def send(self, status, body=b"", mime="application/json", **headers):
        self.send_response(status)
        self.send_header("Content-Type", f"{mime}; charset=utf-8")
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        for header, value in headers.items():
            self.send_header(header.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def json(self, status, data, **headers):
        self.send(status, json.dumps(data).encode(), **headers)

    def token(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
            return cookie.value if cookie else ""
        except CookieError:
            return ""

    def authenticated(self):
        return self.server.browser_session(self.token())

    def session_cookie(self, token="", *, age=SESSION_SECONDS):
        secure = "; Secure" if self.server.secure_cookie else ""
        return f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={age}{secure}"

    def body(self, *, backup_request=False, restore=False):
        # A cross-origin page cannot set this header without a CORS preflight.
        if self.headers.get("X-RDP-Request") != "1" or self.headers.get_content_type() != "application/json":
            raise RequestError(403, "Request rejected.")
        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin"):
            raise RequestError(403, "Request rejected.")
        limit = backup.MAX_REQUEST if restore else 16_384
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > limit:
                if restore:
                    raise RequestError(413, "The backup upload is too large.")
                raise ValueError
            if length <= 0:
                raise ValueError
            raw = self.read_backup_body(length) if backup_request else self.rfile.read(length)
            if len(raw) != length:
                raise ValueError
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError
            return data
        except (ValueError, RecursionError):
            raise RequestError(400, "Invalid request body.") from None

    def read_backup_body(self, length):
        deadline = monotonic() + BACKUP_BODY_SECONDS
        data = bytearray()
        timeout = self.connection.gettimeout()
        try:
            while len(data) < length:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(min(65_536, length - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            return data
        except TimeoutError:
            raise RequestError(408, "The backup request timed out.") from None
        finally:
            self.connection.settimeout(timeout)

    def dispatch(self, method):
        try:
            self.route(method, self.path.partition("?")[0])
        except RequestError as error:
            self.json(error.status, {"error": str(error)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            LOG.error("Request failed.")
            self.json(500, {"error": "The request could not be completed."})

    def route(self, method, path):
        if method == "GET" and path in ASSETS:
            file, mime = ASSETS[path]
            self.send(200, (STATIC / file).read_bytes(), mime)
            return
        if method == "GET" and path in {"/", "/login"}:
            if path == "/login" and self.authenticated():
                self.send(303, Location="/")
            elif path == "/" and not self.authenticated():
                self.send(303, Location="/login")
            else:
                file = "login.html" if path == "/login" else "workspace.html"
                self.send(200, (STATIC / file).read_bytes(), "text/html")
            return
        if method == "POST" and path == "/api/login":
            data = self.body()
            with self.server.connection_lock:
                self.login(data)
            return
        self.require_session()
        if method == "GET" and path == "/api/session":
            self.send(204)
            return
        if method == "GET" and path == "/api/documentation":
            self.json(200, documentation.load_guides())
            return
        tunnel = re.fullmatch(r"/api/targets/([1-9][0-9]{0,17})/stream", path)
        if method == "GET" and tunnel and self.headers.get("Upgrade", "").lower() == "websocket":
            self.attach(int(tunnel[1]))
            return
        external = re.fullmatch(r"/api/websites/([1-9][0-9]{0,17})/open", path)
        if method == "GET" and external:
            with self.server.connection_lock:
                self.require_session()
                stored = self.server.storage.saved_website_url(int(external[1]))
            if stored is None:
                raise RequestError(404, "Link not found.")
            try:
                url = website_url({"url": stored})
            except ValueError as error:
                raise RequestError(400, str(error)) from None
            self.send(303, Location=quote(url, safe=":/?#[]@!$&'()*+,;=%"))
            return
        if method == "GET" and path == "/api/state":
            with self.server.connection_lock:
                self.require_session()
                self.json(200, self.server.state())
            return
        if method == "GET" and path == "/api/activity":
            self.json(200, self.server.storage.activity())
            return
        if method == "POST":
            if path in {"/api/backup/download", "/api/backup/restore"}:
                self.backup_action(path.endswith("/restore"))
                return
            data = self.body()
            if path in {"/api/settings/test-netalertx", "/api/targets/retrieve-mac"}:
                self.availability_action(path, data)
                return
            with self.server.connection_lock:
                self.require_session()
                if path == "/api/logout":
                    self.server.browser_session(self.token(), revoke=True)
                    self.revoke_viewers()
                    self.server.storage.log("Signed out.")
                    self.json(200, {}, Set_Cookie=self.session_cookie(age=0))
                    return
                try:
                    self.mutate(path, data)
                except ValueError as error:
                    raise RequestError(400, str(error)) from None
            return
        raise RequestError(404, "Page unavailable.")

    def require_session(self):
        if not self.authenticated():
            raise RequestError(401, "Sign in to continue.")

    def check_origin(self, message, *, optional=False):
        origin = self.headers.get("Origin")
        if optional and origin is None:
            return
        allowed = self.server.origins
        if not allowed:
            scheme = "https" if self.server.secure_cookie else "http"
            try:
                allowed = {browser_origin(f"{scheme}://{self.headers.get('Host', '')}")}
            except ValueError:
                raise RequestError(403, message) from None
        if origin not in allowed:
            raise RequestError(403, message)

    def backup_action(self, restore):
        self.check_origin("Invalid backup request origin.")
        # Only one authenticated backup operation may buffer an upload or run scrypt at a time.
        if not self.server.backup_lock.acquire(blocking=False):
            raise RequestError(409, "A backup operation is already in progress. Try again shortly.")
        try:
            data = self.body(backup_request=True, restore=restore)
            if restore:
                self.restore_backup(data)
            else:
                self.download_backup(data)
        except ValueError as error:
            raise RequestError(400, str(error)) from None
        except InvalidToken:
            raise RequestError(409, "A saved credential could not be recovered.") from None
        finally:
            self.server.backup_lock.release()

    def download_backup(self, data):
        passphrase = backup.passphrase_bytes(data.get("passphrase"), 12)
        if data.get("confirmation") != data["passphrase"]:
            raise ValueError("The backup passphrases do not match.")
        with self.server.connection_lock:
            self.require_session()
            snapshot = self.server.storage.configuration_snapshot()
        content = backup.encode(snapshot, passphrase)
        self.require_session()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.send(200, content, "application/octet-stream",
                  Content_Disposition=f'attachment; filename="rdpterminal-{stamp}.rdpbackup"')

    def restore_backup(self, data):
        if data.get("replace") is not True:
            raise ValueError("Confirm that the backup will replace the entire configuration.")
        passphrase = backup.passphrase_bytes(data.get("passphrase"), 1)
        with self.server.connection_lock:
            self.require_session()
            if not self.admin_password_matches(data.get("admin_password")):
                raise RequestError(403, "The current administrator password is incorrect.")
            self.require_no_owners()
        configuration = backup.decode(data.get("backup"), passphrase)
        with self.server.connection_lock:
            # Check again after decryption. A session can start while validation is running.
            self.require_session()
            self.require_no_owners()
            self.server.availability.replace_configuration(configuration)
            for target_id in self.server.sessions.states():
                self.server.sessions.forget(target_id)
            with self.server.auth_lock:
                self.server.auth.clear()
        self.json(200, {"restored": True}, Set_Cookie=self.session_cookie(age=0))

    def require_no_owners(self):
        if ACTIVE.intersection(self.server.sessions.states().values()):
            raise RequestError(409, "Disconnect all RDP sessions and wait for them to close before restoring.")

    def availability_action(self, path, data):
        try:
            if path == "/api/settings/test-netalertx":
                result = self.server.availability.manual_inventory(data)
                response = {"devices": len(result.devices)}
            else:
                host = text(data, "host")
                if not re.fullmatch(r"[\w.:%-]+", host) or host.startswith("-"):
                    raise ValueError("Enter a host name or IP address.")
                response = {"mac_address": self.server.availability.retrieve_mac(host)}
            self.require_session()
            self.json(200, response)
        except AvailabilityError as error:
            raise RequestError(422, str(error)) from None
        except ValueError as error:
            raise RequestError(400, str(error)) from None

    def admin_password_matches(self, password):
        encoded = self.server.storage.get_setting("admin_password")
        if not isinstance(password, str) or len(password) > 1024 or not encoded:
            return False
        try:
            return verify_password(password, encoded)
        except UnicodeError:
            return False

    def login(self, data):
        self.check_origin("Invalid sign-in origin.", optional=True)
        if not self.admin_password_matches(data.get("password")):
            raise RequestError(401, "Invalid password.")
        self.server.storage.log("Signed in.")
        self.server.browser_session(self.token(), revoke=True)
        self.revoke_viewers()
        token = token_urlsafe(32)
        self.server.browser_session(token, create=True)
        self.json(200, {"signed_in": True}, Set_Cookie=self.session_cookie(token))

    def revoke_viewers(self):
        self.server.sessions.revoke(self.token())

    def attach(self, target_id):
        self.check_origin("Invalid tunnel origin.")
        if not self.server.storage.exists("targets", target_id):
            raise RequestError(404, "Record not found.")
        try:
            ws = websocket(self.headers, self.path.partition("?")[0])
        except (ProtocolError, RemoteProtocolError, ValueError):
            raise RequestError(400, "Invalid WebSocket request.") from None
        viewer = Viewer(self.connection, ws, self.token(), self.authenticated)
        try:
            viewer.run(self.server.sessions, target_id)
        except ViewerUnavailable:
            raise RequestError(409, "The selected record has no connected session.") from None

    def mutate(self, path, data):
        storage = self.server.storage
        if path == "/api/targets/disconnect-all":
            self.disconnect_all()
            return
        if path == "/api/settings":
            with self.server.availability.change():
                updated = storage.save_preferences(data)
            if "theme" in updated:
                storage.log("Theme updated.")
            if any(key.startswith(("ping_", "netalertx_")) for key in updated):
                storage.log("Availability settings updated.")
            if {"bind_host", "bind_port"} & updated:
                storage.log("Application listener settings saved.")
        else:
            match = re.fullmatch(
                r"/api/(targets|websites)"
                r"(?:/([1-9][0-9]{0,17})(?:/(delete|connect|reconnect|disconnect|edit|wake))?)?", path)
            if not match:
                raise RequestError(404, "Action unavailable.")
            table, identifier, action = match.groups()
            record_id = int(identifier) if identifier else None
            if record_id is not None and not storage.exists(table, record_id):
                raise RequestError(404, "Record not found.")
            if action == "wake":
                if table != "targets":
                    raise RequestError(404, "Action unavailable.")
                self.wake(record_id)
                return
            if action == "edit":
                if table != "websites":
                    raise RequestError(404, "Action unavailable.")
                self.json(200, {"url": storage.saved_website_url(record_id)})
                return
            if action in {"connect", "reconnect", "disconnect"}:
                if table != "targets":
                    raise RequestError(404, "Action unavailable.")
                self.connection_action(record_id, action, data)
            elif action == "delete":
                if table == "targets" and self.server.sessions.states().get(record_id) in ACTIVE:
                    raise RequestError(409, "Disconnect this target before deleting it.")
                if table == "targets":
                    with self.server.availability.change():
                        storage.delete(table, record_id)
                    self.server.sessions.forget(record_id)
                else:
                    storage.delete(table, record_id)
                storage.log(f"Deleted {table[:-1]} #{record_id}.")
            else:
                saves = {
                    "targets": storage.save_target, "websites": storage.save_website,
                }
                if table == "targets":
                    with self.server.availability.change():
                        saves[table](data, record_id)
                else:
                    saves[table](data, record_id)
                label = f"#{record_id}" if record_id else "record"
                storage.log(f"Saved {table[:-1]} {label}.")
        self.json(200, self.server.state())

    def record_action(self, message):
        try:
            self.server.storage.log(message)
        except sqlite3.Error:
            LOG.warning("Could not record an activity event.")

    def disconnect_all(self):
        sessions = self.server.sessions
        requested = 0
        failed = []
        # There is one administrator. Browser sign-ins share this owner registry.
        # The caller holds connection_lock, including across the snapshot and stops.
        for target_id, state in sessions.states().items():
            if state not in {"connecting", "connected"}:
                continue
            try:
                sessions.disconnect(target_id)
            except Exception:
                failed.append(target_id)
                self.record_action(f"Could not request disconnect for target #{target_id}.")
            else:
                requested += 1
        if requested:
            self.record_action(f"Disconnect requested for {requested} RDP session(s).")
        self.json(200, {**self.server.state(), "requested": requested, "failed": failed})

    def wake(self, record_id):
        destination = self.server.storage.machine_wake_destination(record_id)
        if destination is None:
            raise RequestError(404, "Record not found.")
        if not destination["mac_address"]:
            raise RequestError(409, "Save a MAC address for this machine before waking it.")
        if not destination["broadcast"]:
            raise RequestError(409, "Save a broadcast address for this machine before waking it.")
        try:
            mac = bytes.fromhex(destination["mac_address"].replace(":", ""))
            if len(mac) != 6:
                raise ValueError
        except ValueError:
            raise RequestError(409, "Save a valid MAC address for this machine before waking it.") from None
        packet = b"\xff" * 6 + mac * 16
        address = (destination["broadcast"], destination["port"])
        label = f"Wake on LAN (target #{record_id}, {address[0]}:{address[1]})"
        try:
            with socket(AF_INET, SOCK_DGRAM) as sender:
                sender.settimeout(1)
                sender.setsockopt(SOL_SOCKET, SO_BROADCAST, 1)
                if sender.sendto(packet, address) != len(packet):
                    raise OSError("Incomplete datagram")
        except OSError:
            self.record_action(f"{label}: packet send failed.")
            raise RequestError(502, "The server could not send the wake packet.") from None
        self.record_action(f"{label}: packet sent.")
        self.json(200, {"sent": True})

    def connection_action(self, target_id, action, data):
        sessions = self.server.sessions
        state = sessions.states().get(target_id)
        if (action == "connect" and state not in ACTIVE) or (action == "reconnect" and state == "connected"):
            width, height = data.get("width", 1024), data.get("height", 768)
            dpi = data.get("dpi", DEFAULT_DPI)
            if any(type(value) is not int or not MIN_DESKTOP_SIZE <= value <= MAX_DESKTOP_SIZE
                   for value in (width, height)):
                raise ValueError("Invalid desktop dimensions.")
            if type(dpi) is not int or not 1 <= dpi <= MAX_DESKTOP_DPI:
                raise ValueError("Invalid desktop DPI.")
            dimensions = (width, height, dpi)
            if action == "connect":
                sessions.connect(target_id, dimensions)
                self.server.storage.log(f"Connection requested for target #{target_id}.")
            elif sessions.reconnect(target_id, dimensions):
                self.server.storage.log(f"Reconnection requested for target #{target_id}.")
        elif action == "disconnect" and state in {"connecting", "connected"}:
            sessions.disconnect(target_id)
            self.server.storage.log(f"Disconnect requested for target #{target_id}.")

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")
