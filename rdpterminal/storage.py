"""Independent SQLite storage. Public target records never contain credentials."""

import base64
from contextlib import contextmanager
import hashlib
import hmac
import ipaddress
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit

from cryptography.fernet import Fernet

from .settings import DEFAULT_LISTENER, MAX_INTERVAL, NETALERTX_INTERVAL, PING_INTERVAL, api_credentials, listener_address


_PASSWORD_DIGEST_SIZE = 64


def _password_digest(password_bytes, salt):
    return hashlib.scrypt(password_bytes, salt=salt, n=2**14, r=8, p=1, dklen=_PASSWORD_DIGEST_SIZE)


def _encode_password_verifier(salt, digest):
    return b"$".join((base64.b64encode(salt), base64.b64encode(digest))).decode("ascii")


def password_hash(password, salt=None):
    """Store the salt and scrypt digest as canonical Base64 separated by '$'."""
    salt = salt or os.urandom(16)
    return _encode_password_verifier(salt, _password_digest(password.encode("utf-8"), salt))


def _parse_password_verifier(encoded):
    salt_field, digest_field = encoded.split("$", 2)
    salt = base64.b64decode(salt_field, validate=True)
    digest = base64.b64decode(digest_field, validate=True)
    if (not salt or len(digest) != _PASSWORD_DIGEST_SIZE
            or _encode_password_verifier(salt, digest) != encoded):
        raise ValueError("Invalid administrator verifier.")
    return salt, digest


def verify_password(password, encoded):
    if not isinstance(password, str) or not isinstance(encoded, str):
        return False
    try:
        salt, expected = _parse_password_verifier(encoded)
        password_bytes = password.encode("utf-8")
    except ValueError:
        return False
    return hmac.compare_digest(_password_digest(password_bytes, salt), expected)


def text(data, key, limit=255, *, optional=False, strip=True):
    value = data.get(key, "")
    if not isinstance(value, str):
        raise ValueError(f"Invalid {key}.")
    value = value.strip() if strip else value
    if (not optional and not value) or len(value) > limit or "\0" in value:
        raise ValueError(f"Invalid {key}.")
    return value


def website_url(data):
    value = data.get("url")
    try:
        if not isinstance(value, str) or re.search(r"[\\\x00-\x1f\x7f]", value):
            raise ValueError
        url = value.strip()
        parts = urlsplit(url)
        if (len(url) > 2048 or not re.match(r"https?://", url, re.IGNORECASE)
                or re.search(r"\s", url) or not parts.hostname or parts.username is not None
                or parts.netloc.endswith(":")
                or (parts.port is not None and not 1 <= parts.port <= 65535)):
            raise ValueError
        if parts.netloc.startswith("["):
            if not re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", parts.netloc) or "%" in parts.hostname:
                raise ValueError
            ipaddress.IPv6Address(parts.hostname)
        else:
            host = parts.hostname.encode("idna").decode().removesuffix(".")
            if len(host) > 253 or not all(
                re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                for label in host.split(".")
            ):
                raise ValueError
            if re.fullmatch(r"(?:[0-9]+|0[xX][0-9a-fA-F]*)", host.rsplit(".", 1)[-1]):
                ipaddress.IPv4Address(host)
    except ValueError:
        raise ValueError("Enter an absolute HTTP or HTTPS URL without embedded credentials.") from None
    return url


def mac_address(value):
    if re.fullmatch(r"[0-9a-fA-F]{2}([:-])(?:[0-9a-fA-F]{2}\1){4}[0-9a-fA-F]{2}", value):
        value = re.sub(r"[:-]", "", value)
    elif re.fullmatch(r"[0-9a-fA-F]{4}(?:\.[0-9a-fA-F]{4}){2}", value):
        value = value.replace(".", "")
    if not re.fullmatch(r"[0-9a-fA-F]{12}", value):
        raise ValueError("Enter a valid MAC address in colon, hyphen, dotted or plain hexadecimal format.")
    return ":".join(value[index:index + 2].upper() for index in range(0, 12, 2))


def target_fields(data):
    name = text(data, "name", 100)
    host = text(data, "host")
    # Host is used as a hostname/address, never as a URL or command.
    if not re.fullmatch(r"[\w.:%-]+", host):
        raise ValueError("Enter a host name or IP address.")
    port = data.get("port", 3389)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Enter an RDP port between 1 and 65535.")
    username = text(data, "username")
    domain = text(data, "domain", optional=True)
    password = text(data, "password", 1024, optional=True, strip=False)
    clear = data.get("clear_password", False)
    if type(clear) is not bool or (password and clear):
        raise ValueError("Choose either a new password or removal of the stored password.")
    ignore_certificate = data.get("ignore_certificate")
    if ignore_certificate is not None and type(ignore_certificate) is not bool:
        raise ValueError("Invalid certificate preference.")
    font_smoothing = data.get("font_smoothing")
    if "font_smoothing" in data and type(font_smoothing) is not bool:
        raise ValueError("Invalid font smoothing preference.")
    gfx_enabled = data.get("gfx_enabled")
    if "gfx_enabled" in data and type(gfx_enabled) is not bool:
        raise ValueError("Invalid RDP graphics pipeline preference.")
    desktop_background = data.get("desktop_background")
    if "desktop_background" in data and type(desktop_background) is not bool:
        raise ValueError("Invalid desktop background preference.")
    mac = None
    if "mac_address" in data:
        mac = text(data, "mac_address", optional=True)
        mac = mac_address(mac) if mac else ""
    ping = data.get("monitor_ping")
    netalertx = data.get("monitor_netalertx")
    for key in ("monitor_ping", "monitor_netalertx"):
        if key in data and type(data[key]) is not bool:
            raise ValueError("Invalid monitoring preference.")
    return (name, host, port, username, domain, password, clear, ignore_certificate,
            font_smoothing, gfx_enabled, desktop_background, mac, ping, netalertx)


def wake_fields(data):
    target_id = data.get("target_id")
    if type(target_id) is not int or not 1 <= target_id < 10**18:
        raise ValueError("Choose a machine with a saved MAC address.")
    broadcast, port = machine_wake_fields(data.get("broadcast"), data.get("port", 9))
    if not broadcast:
        raise ValueError("Enter an IPv4 broadcast address.")
    return target_id, broadcast, port


def machine_wake_fields(address, port):
    try:
        address = text({"broadcast": address}, "broadcast", 15, optional=True)
        broadcast = ipaddress.IPv4Address(address) if address else None
    except ValueError:
        raise ValueError("Enter an IPv4 broadcast address.") from None
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Enter a UDP port between 1 and 65535.")
    if broadcast is None:
        return "", port
    # A directed broadcast on a subnet with at least two host bits ends in binary 11.
    if (broadcast.is_multicast or broadcast.is_loopback or broadcast.packed[0] == 0
            or (broadcast.packed[-1] & 3) != 3
            or (broadcast.is_reserved and int(broadcast) != 0xffffffff)):
        raise ValueError("Enter an IPv4 subnet broadcast address or 255.255.255.255.")
    return str(broadcast), port


def legacy_wake_settings(destinations):
    settings = {}
    for _, target_id, broadcast, port in destinations:
        settings.setdefault(target_id, set()).add((broadcast, port))
    return settings


TARGET_COLUMNS = (
    "id", "name", "host", "port", "username", "domain", "password",
    "ignore_certificate", "font_smoothing", "gfx_enabled", "desktop_background",
    "mac_address", "monitor_ping", "monitor_netalertx",
)
TARGET_FLAGS = ("ignore_certificate", "font_smoothing", "gfx_enabled", "desktop_background",
                "monitor_ping", "monitor_netalertx")
MACHINE_WAKE_COLUMNS = ("wake_broadcast", "wake_port")
TARGET_DB_COLUMNS = tuple("password_cipher" if column == "password" else column
                          for column in (*TARGET_COLUMNS, *MACHINE_WAKE_COLUMNS))
WEBSITE_COLUMNS = ("id", "name", "url", "external")
WAKE_COLUMNS = ("id", "target_id", "broadcast", "port")
BACKUP_SETTINGS = ("admin_password", "theme", "bind_host", "bind_port", "ping_interval",
                   "netalertx_interval", "netalertx_url", "netalertx_token")


def preference_changes(data, *, saved_url="", saved_token="", saved_listener=DEFAULT_LISTENER):
    changes = {}
    if "theme" in data:
        theme = text(data, "theme")
        if theme not in {"dark", "light"}:
            raise ValueError("Choose a supported theme.")
        changes["theme"] = theme
    for source, label, minimum in (("ping", "Ping", 5), ("netalertx", "NetAlertX", 15)):
        key = f"{source}_interval"
        if key in data:
            value = data[key]
            if type(value) is not int or not minimum <= value <= MAX_INTERVAL:
                raise ValueError(f"Enter a {label} interval between {minimum} and {MAX_INTERVAL} seconds.")
            changes[key] = str(value)
    if {"netalertx_url", "netalertx_token", "clear_netalertx_token"} & data.keys():
        url, token = api_credentials(data, saved_url, saved_token)
        if url != saved_url:
            changes["netalertx_url"] = url
        if token != saved_token:
            changes["netalertx_token"] = token
    if {"bind_host", "bind_port"} & data.keys():
        host, port = listener_address(data.get("bind_host", saved_listener[0]),
                                      data.get("bind_port", saved_listener[1]))
        changes.update(bind_host=host, bind_port=str(port))
    return changes


def validate_configuration(data):
    """Validate and normalize backup data before opening the replacement transaction."""
    if not isinstance(data, dict) or data.keys() != {"settings", "targets", "websites", "wake_destinations"}:
        raise ValueError("Invalid backup configuration.")
    settings = data["settings"]
    if not isinstance(settings, dict) or settings.keys() - set(BACKUP_SETTINGS):
        raise ValueError("Invalid backup settings.")
    verifier = settings.get("admin_password")
    try:
        if not isinstance(verifier, str) or len(verifier) > 177:
            raise ValueError("Invalid administrator verifier.")
        salt, _ = _parse_password_verifier(verifier)
        if len(salt) > 64:
            raise ValueError("Invalid administrator verifier.")
    except ValueError:
        raise ValueError("Invalid administrator verifier.") from None
    preferences = {key: value for key, value in settings.items() if key != "admin_password"}
    for key in ("bind_port", "ping_interval", "netalertx_interval"):
        if key in preferences:
            value = preferences[key]
            if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,5}", value):
                raise ValueError("Invalid backup settings.")
            preferences[key] = int(value)
    changes = preference_changes(preferences)
    if any(settings[key] != changes.get(key, "") for key in preferences):
        raise ValueError("Invalid backup settings.")

    def records(table, *column_sets):
        rows = data[table]
        if not isinstance(rows, list):
            raise ValueError("Invalid backup records.")
        identifiers = set()
        for row in rows:
            if not isinstance(row, dict) or row.keys() not in column_sets:
                raise ValueError("Invalid backup record.")
            record_id = row["id"]
            if type(record_id) is not int or not 1 <= record_id < 10**18 or record_id in identifiers:
                raise ValueError("Invalid backup record identifier.")
            identifiers.add(record_id)
            yield record_id, row

    targets = {}
    for record_id, row in records("targets", set(TARGET_COLUMNS), set(TARGET_COLUMNS + MACHINE_WAKE_COLUMNS)):
        if any(type(row[key]) is not bool for key in TARGET_FLAGS):
            raise ValueError("Invalid backup target preferences.")
        target = {**row, "password": "" if row["password"] is None else row["password"]}
        name, host, port, username, domain, password, _, cert, smoothing, gfx, background, mac, ping, net = (
            target_fields(target)
        )
        targets[record_id] = (record_id, name, host, port, username, domain, password, cert,
                              smoothing, gfx, background, mac, ping, net)
        if "wake_broadcast" in row:
            targets[record_id] += machine_wake_fields(row["wake_broadcast"], row["wake_port"])

    websites = []
    for record_id, row in records("websites", set(WEBSITE_COLUMNS)):
        name = text(row, "name", 100)
        if type(row["external"]) is not int or row["external"] not in (0, 1):
            raise ValueError("Invalid backup website preference.")
        try:
            url = website_url(row)
        except ValueError:
            # Former embedded shortcuts can remain editable even if they cannot be opened.
            url = text(row, "url", 2048, strip=False)
            if row["external"] or re.search(r"[\x00-\x1f\x7f]", url):
                raise
        websites.append((record_id, name, url, row["external"]))

    destinations = []
    for record_id, row in records("wake_destinations", set(WAKE_COLUMNS)):
        target_id, broadcast, port = wake_fields(row)
        if target_id not in targets:
            raise ValueError("A wake destination refers to a missing machine.")
        # A saved destination may outlive the machine's MAC address.
        destinations.append((record_id, target_id, broadcast, port))
    legacy = legacy_wake_settings(destinations)
    for record_id, fields in targets.items():
        if len(fields) == len(TARGET_COLUMNS):
            choices = legacy.get(record_id, ())
            targets[record_id] += next(iter(choices)) if len(choices) == 1 else ("", 9)
    return settings, list(targets.values()), websites, destinations


class Storage:
    def __init__(self, directory: Path):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.stat().st_mode & 0o077:
            raise ValueError("The RDPTerminal data directory must be private (mode 0700).")
        legacy_files = ("rdp-manager.sqlite3", "rdp-manager.sqlite3-wal", "rdp-manager.sqlite3-shm",
                        "rdp-manager.sqlite3-journal", "rdp-credentials.key", "rdp-credentials.key.new")
        if any(os.path.lexists(directory / name) for name in legacy_files):
            raise ValueError("Legacy RDP Manager data found. Restore an encrypted backup into a fresh data directory.")
        self.path = directory / "rdpterminal.sqlite3"
        # SQLite serializes first-run initialization even with simultaneous processes.
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS targets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, host TEXT NOT NULL,
                    port INTEGER NOT NULL CHECK (port BETWEEN 1 AND 65535),
                    username TEXT NOT NULL, domain TEXT NOT NULL, password_cipher TEXT
                );
                CREATE TABLE IF NOT EXISTS websites (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                    url TEXT NOT NULL, external INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS wake_destinations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    target_id INTEGER NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
                    broadcast TEXT NOT NULL,
                    port INTEGER NOT NULL CHECK (port BETWEEN 1 AND 65535)
                );
                CREATE TABLE IF NOT EXISTS activity (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT DEFAULT CURRENT_TIMESTAMP,
                    message TEXT NOT NULL
                );
            """)
            key_path = directory / "rdpterminal-credentials.key"
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(targets)")}
            if "ignore_certificate" not in columns:
                db.execute("ALTER TABLE targets ADD COLUMN ignore_certificate INTEGER NOT NULL DEFAULT 0")
            if "font_smoothing" not in columns:
                db.execute("ALTER TABLE targets ADD COLUMN font_smoothing INTEGER NOT NULL DEFAULT 1 "
                           "CHECK (font_smoothing IN (0, 1))")
            if "gfx_enabled" not in columns:
                db.execute("ALTER TABLE targets ADD COLUMN gfx_enabled INTEGER NOT NULL DEFAULT 1 "
                           "CHECK (gfx_enabled IN (0, 1))")
            if self.setting(db, "desktop_background_enabled_migration") is None:
                # Re-add this column once to enable existing rows and replace the SQLite default.
                if "desktop_background" in columns:
                    db.execute("ALTER TABLE targets DROP COLUMN desktop_background")
                    columns.remove("desktop_background")
                db.execute("INSERT INTO settings VALUES ('desktop_background_enabled_migration', '1')")
            if "desktop_background" not in columns:
                db.execute("ALTER TABLE targets ADD COLUMN desktop_background INTEGER NOT NULL DEFAULT 1 "
                           "CHECK (desktop_background IN (0, 1))")
            if "mac_address" not in columns:
                db.execute("ALTER TABLE targets ADD COLUMN mac_address TEXT NOT NULL DEFAULT ''")
            for name in ("monitor_ping", "monitor_netalertx"):
                if name not in columns:
                    db.execute(f"ALTER TABLE targets ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0 "
                               f"CHECK ({name} IN (0, 1))")
            if "wake_broadcast" not in columns:
                db.execute("ALTER TABLE targets ADD COLUMN wake_broadcast TEXT NOT NULL DEFAULT ''")
                db.execute("ALTER TABLE targets ADD COLUMN wake_port INTEGER NOT NULL DEFAULT 9 "
                           "CHECK (wake_port BETWEEN 1 AND 65535)")
                legacy = legacy_wake_settings(db.execute("SELECT id, target_id, broadcast, port FROM wake_destinations"))
                db.executemany("UPDATE targets SET wake_broadcast = ?, wake_port = ? WHERE id = ?",
                               ((*next(iter(choices)), target_id)
                                for target_id, choices in legacy.items() if len(choices) == 1))
            if not key_path.exists():
                if self.setting(db, "credential_key_id"):
                    raise ValueError("Restore the RDPTerminal credential key alongside the database.")
                pending = key_path.with_suffix(".key.new")
                pending.unlink(missing_ok=True)
                with os.fdopen(os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as key_file:
                    key_file.write(Fernet.generate_key())
                    key_file.flush()
                    os.fsync(key_file.fileno())
                pending.replace(key_path)
            if key_path.stat().st_mode & 0o077:
                raise ValueError("The RDPTerminal credential key must be private (mode 0600).")
            key = key_path.read_bytes().strip()
            self.cipher = Fernet(key)
            key_id = hashlib.sha256(key).hexdigest()
            db.execute("INSERT OR IGNORE INTO settings VALUES ('credential_key_id', ?)", (key_id,))
            if self.setting(db, "credential_key_id") != key_id:
                raise ValueError("The credential key does not match the RDPTerminal database.")

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def setting(db, key, default=None):
        row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def get_setting(self, key, default=None):
        with self.connection() as db:
            return self.setting(db, key, default)

    def set_setting(self, key, value):
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, value))

    def listener(self):
        with self.connection() as db:
            return (self.setting(db, "bind_host", DEFAULT_LISTENER[0]),
                    int(self.setting(db, "bind_port", DEFAULT_LISTENER[1])))

    def availability_preferences(self, *, include_token=False):
        with self.connection() as db:
            return self._availability_preferences(db, include_token=include_token)

    def _availability_preferences(self, db, *, include_token):
        cipher = self.setting(db, "netalertx_token", "")
        settings = {
            "ping_interval": int(self.setting(db, "ping_interval", PING_INTERVAL)),
            "netalertx_interval": int(self.setting(db, "netalertx_interval", NETALERTX_INTERVAL)),
            "netalertx_url": self.setting(db, "netalertx_url", ""),
            "has_netalertx_token": bool(cipher),
        }
        if include_token:
            settings["netalertx_token"] = self.cipher.decrypt(cipher).decode() if cipher else ""
        return settings

    def save_preferences(self, data):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            saved_url = self.setting(db, "netalertx_url", "")
            saved_token = ""
            if {"netalertx_url", "netalertx_token", "clear_netalertx_token"} & data.keys():
                cipher = self.setting(db, "netalertx_token", "")
                saved_token = self.cipher.decrypt(cipher).decode() if cipher else ""
            changes = preference_changes(
                data, saved_url=saved_url, saved_token=saved_token,
                saved_listener=(self.setting(db, "bind_host", DEFAULT_LISTENER[0]),
                                int(self.setting(db, "bind_port", DEFAULT_LISTENER[1]))),
            )
            if changes.get("netalertx_token"):
                changes["netalertx_token"] = self.cipher.encrypt(changes["netalertx_token"].encode()).decode()
            updated = {key: value for key, value in changes.items() if self.setting(db, key) != value}
            db.executemany("INSERT OR REPLACE INTO settings VALUES (?, ?)", updated.items())
            return updated.keys()

    def monitoring_configuration(self):
        with self.connection() as db:
            db.execute("BEGIN")
            return self._monitoring_configuration(db)

    def _monitoring_configuration(self, db):
        targets = list(map(dict, db.execute("""
            SELECT id, host, mac_address, monitor_ping, monitor_netalertx
            FROM targets WHERE monitor_ping OR monitor_netalertx
        """)))
        return self._availability_preferences(db, include_token=True), targets

    def populate_mac(self, target_id, host, mac):
        with self.connection() as db:
            return db.execute("""
                UPDATE targets SET mac_address = ?
                WHERE id = ? AND host = ? AND mac_address = '' AND monitor_netalertx = 1
            """, (mac, target_id, host)).rowcount == 1

    def inventory(self):
        with self.connection() as db:
            targets = db.execute("""
                WITH legacy_conflicts AS (
                    SELECT target_id FROM (SELECT DISTINCT target_id, broadcast, port FROM wake_destinations)
                    GROUP BY target_id HAVING count(*) > 1
                )
                SELECT id, name, host, port, username, domain, ignore_certificate, font_smoothing, gfx_enabled,
                    desktop_background, mac_address, monitor_ping, monitor_netalertx, wake_broadcast, wake_port,
                    legacy_conflicts.target_id IS NOT NULL AS legacy_wake_conflict,
                    password_cipher IS NOT NULL AS has_password
                FROM targets LEFT JOIN legacy_conflicts ON legacy_conflicts.target_id = targets.id
            """)
            websites = db.execute("SELECT id, name FROM websites")
            return {
                "targets": sorted(map(dict, targets), key=lambda item: (item["name"].casefold(), item["id"])),
                "websites": sorted(map(dict, websites), key=lambda item: (item["name"].casefold(), item["id"])),
                "theme": self.setting(db, "theme", "dark"),
            }

    def configuration_snapshot(self):
        """Read a consistent configuration snapshot for in-process backup encryption."""
        with self.connection() as db:
            db.execute("BEGIN")
            settings = {row["key"]: row["value"] for row in db.execute("SELECT key, value FROM settings")
                        if row["key"] in BACKUP_SETTINGS}
            token = settings.get("netalertx_token")
            if token:
                settings["netalertx_token"] = self.cipher.decrypt(token).decode()
            targets = []
            for row in db.execute(f"SELECT {', '.join(TARGET_DB_COLUMNS)} FROM targets ORDER BY id"):
                target = dict(row)
                cipher = target.pop("password_cipher")
                target["password"] = self.cipher.decrypt(cipher).decode() if cipher else None
                for key in TARGET_FLAGS:
                    target[key] = bool(target[key])
                targets.append(target)
            return {
                "settings": settings, "targets": targets,
                "websites": list(map(dict, db.execute(f"SELECT {', '.join(WEBSITE_COLUMNS)} FROM websites ORDER BY id"))),
                "wake_destinations": list(map(dict, db.execute(
                    f"SELECT {', '.join(WAKE_COLUMNS)} FROM wake_destinations ORDER BY id"))),
            }

    def replace_configuration(self, configuration):
        """Commit validated rows together, keeping local key metadata and operational history."""
        settings, targets, websites, destinations = configuration
        settings = settings.copy()
        token = settings.get("netalertx_token")
        if token:
            settings["netalertx_token"] = self.cipher.encrypt(token.encode()).decode()
        targets = [
            (*fields[:6], self.cipher.encrypt(fields[6].encode()).decode() if fields[6] else None, *fields[7:])
            for fields in targets
        ]
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM targets")  # Also removes the old wake destinations.
            db.execute("DELETE FROM websites")
            db.execute("DELETE FROM settings WHERE key NOT IN ('credential_key_id', 'desktop_background_enabled_migration')")
            db.executemany("INSERT INTO settings VALUES (?, ?)", settings.items())
            for table, columns, rows in (
                ("targets", TARGET_DB_COLUMNS, targets), ("websites", WEBSITE_COLUMNS, websites),
                ("wake_destinations", WAKE_COLUMNS, destinations),
            ):
                parameters = ", ".join("?" for _ in columns)
                db.executemany(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({parameters})", rows)
            db.execute("INSERT INTO activity (message) VALUES ('Configuration restored.')")
            # Read and verify the monitoring input before committing, while rollback is still possible.
            return self._monitoring_configuration(db)

    def saved_website_url(self, record_id):
        with self.connection() as db:
            row = db.execute("SELECT url FROM websites WHERE id = ?", (record_id,)).fetchone()
        return row["url"] if row is not None else None

    def connection_target(self, target_id):
        """For trusted transport code only."""
        with self.connection() as db:
            row = db.execute("SELECT * FROM targets WHERE id = ?", (target_id,)).fetchone()
        if row is None:
            raise KeyError(target_id)
        target = dict(row)
        ciphertext = target.pop("password_cipher")
        target["password"] = self.cipher.decrypt(ciphertext).decode() if ciphertext else None
        return target

    def exists(self, table, record_id):
        with self.connection() as db:
            return db.execute(f"SELECT 1 FROM {table} WHERE id = ?", (record_id,)).fetchone() is not None

    def save_target(self, data, record_id):
        (name, host, port, username, domain, password, clear, ignore_certificate, font_smoothing,
         gfx_enabled, desktop_background, mac, ping, netalertx) = target_fields(data)
        wake_broadcast, wake_port = machine_wake_fields(data.get("wake_broadcast", ""), data.get("wake_port", 9))
        wake_broadcast = wake_broadcast if "wake_broadcast" in data else None
        wake_port = wake_port if "wake_port" in data else None
        cipher = self.cipher.encrypt(password.encode()).decode() if password else None
        with self.connection() as db:
            if record_id is None:
                db.execute("""
                    INSERT INTO targets (name, host, port, username, domain, password_cipher, ignore_certificate,
                        font_smoothing, gfx_enabled, desktop_background, mac_address, monitor_ping, monitor_netalertx,
                        wake_broadcast, wake_port)
                    VALUES (?, ?, ?, ?, ?, ?, ?, coalesce(?, 1), coalesce(?, 1), coalesce(?, 1), coalesce(?, ''),
                            coalesce(?, 0), coalesce(?, 0), coalesce(?, ''), coalesce(?, 9))
                """, (name, host, port, username, domain, cipher, bool(ignore_certificate),
                      font_smoothing, gfx_enabled, desktop_background, mac, ping, netalertx, wake_broadcast, wake_port))
            else:
                db.execute("""
                    UPDATE targets SET name = ?, host = ?, port = ?, username = ?, domain = ?,
                        ignore_certificate = coalesce(?, ignore_certificate),
                        font_smoothing = coalesce(?, font_smoothing),
                        gfx_enabled = coalesce(?, gfx_enabled),
                        desktop_background = coalesce(?, desktop_background),
                        mac_address = coalesce(?, mac_address),
                        monitor_ping = coalesce(?, monitor_ping),
                        monitor_netalertx = coalesce(?, monitor_netalertx),
                        wake_broadcast = coalesce(?, wake_broadcast),
                        wake_port = coalesce(?, wake_port),
                        password_cipher = CASE WHEN ? THEN NULL ELSE coalesce(?, password_cipher) END
                    WHERE id = ?
                """, (name, host, port, username, domain, ignore_certificate, font_smoothing, gfx_enabled,
                      desktop_background, mac, ping, netalertx, wake_broadcast, wake_port, clear, cipher, record_id))

    def machine_wake_destination(self, record_id):
        with self.connection() as db:
            return db.execute("""
                SELECT mac_address, wake_broadcast AS broadcast, wake_port AS port
                FROM targets WHERE id = ?
            """, (record_id,)).fetchone()

    def save_website(self, data, record_id):
        name = text(data, "name", 100)
        url = website_url(data)
        with self.connection() as db:
            if record_id is None:
                # The legacy column is required by existing databases.
                db.execute("INSERT INTO websites (name, url, external) VALUES (?, ?, 1)", (name, url))
            else:
                db.execute("UPDATE websites SET name = ?, url = ? WHERE id = ?", (name, url, record_id))

    def delete(self, table, record_id):
        with self.connection() as db:
            db.execute(f"DELETE FROM {table} WHERE id = ?", (record_id,))

    def log(self, message):
        with self.connection() as db:
            db.execute("INSERT INTO activity (message) VALUES (?)", (message,))
            db.execute("DELETE FROM activity WHERE id <= (SELECT max(id) - 200 FROM activity)")

    def activity(self):
        with self.connection() as db:
            return list(map(dict, db.execute("SELECT time, message FROM activity ORDER BY id DESC")))
