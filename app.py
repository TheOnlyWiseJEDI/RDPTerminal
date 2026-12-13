"""Run or initialize a standalone RDPTerminal instance."""

import argparse
from getpass import getpass
import logging
import os
from pathlib import Path
import signal
import sys

from rdpterminal import __version__
from rdpterminal.server import Server
from rdpterminal.settings import listener_address
from rdpterminal.storage import Storage, password_hash

PROJECT = Path(__file__).resolve().parent


def env(name, default=None):
    return os.getenv(f"RDPTERMINAL_{name}", os.getenv(f"RDP_MANAGER_{name}", default))


def env_flag(name):
    value = env(name, "0").strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"RDPTERMINAL_{name} must be a boolean (for example, 0 or 1).")


def main():
    parser = argparse.ArgumentParser(description="RDPTerminal")
    parser.add_argument("--version", action="version", version=f"RDPTerminal {__version__}")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--guacd-host")
    parser.add_argument("--guacd-port", type=int)
    parser.add_argument("--origin", action="append",
                        help="Trusted browser origin, including scheme and optional port. Repeat as needed.")
    parser.add_argument("--secure-cookie", action=argparse.BooleanOptionalAction,
                        help="Use secure cookies behind an HTTPS reverse proxy.")
    parser.add_argument("--transport-debug", action=argparse.BooleanOptionalAction,
                        help="Log RDP owner and viewer milestones.")
    parser.add_argument("--init", action="store_true", help="Set the initial administrator password.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    log = logging.getLogger("rdpterminal")
    os.umask(0o077)
    try:
        data_dir = args.data_dir
        if data_dir is None:
            configured = env("DATA_DIR")
            if configured is None and os.path.lexists(PROJECT / ".rdp-manager"):
                parser.error("A legacy .rdp-manager directory exists. Migrate via an encrypted backup "
                             "and choose a fresh --data-dir.")
            data_dir = Path(configured) if configured is not None else PROJECT / ".rdpterminal"
        storage = Storage(data_dir)
        if args.init:
            if storage.get_setting("admin_password"):
                parser.error("An administrator password is already configured for this data directory.")
            if not sys.stdin.isatty():
                parser.error("Initialization requires an interactive terminal.")
            password = getpass("Administrator password: ")
            if not 8 <= len(password) <= 1024 or password != getpass("Repeat password: "):
                parser.error("Passwords must match and contain 8 to 1024 characters.")
            with storage.connection() as db:
                inserted = db.execute("INSERT OR IGNORE INTO settings VALUES ('admin_password', ?)",
                                      (password_hash(password),)).rowcount
                if not inserted:
                    parser.error("An administrator password is already configured for this data directory.")
            return
        if not storage.get_setting("admin_password"):
            parser.error("Initialize the administrator password first: "
                         "docker compose run --rm --no-deps rdpterminal --init (or ./start --init for native use).")

        debug = args.transport_debug if args.transport_debug is not None else env_flag("TRANSPORT_DEBUG")
        if debug:
            logging.getLogger("rdpterminal.transport").setLevel(logging.DEBUG)
        secure_cookie = args.secure_cookie if args.secure_cookie is not None else env_flag("SECURE_COOKIE")
        origins = args.origin or env("ORIGINS", "").split()
        guacd_host = args.guacd_host if args.guacd_host is not None else env("GUACD_HOST", "127.0.0.1")
        try:
            guacd_port = args.guacd_port if args.guacd_port is not None else int(env("GUACD_PORT", "4822"))
        except ValueError:
            parser.error("RDPTERMINAL_GUACD_PORT must be an integer between 1 and 65535.")
        if not 1 <= guacd_port <= 65535:
            parser.error("guacd port must be between 1 and 65535.")

        saved_host, saved_port = storage.listener()
        host = args.host if args.host is not None else env("HOST")
        port = args.port if args.port is not None else env("PORT")
        try:
            bind_port = int(port) if port is not None else saved_port
        except ValueError:
            parser.error("RDPTERMINAL_PORT must be an integer between 1 and 65535.")
        address = listener_address(host if host is not None else saved_host, bind_port)

        def stop(_signum, _frame):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, stop)
        with Server(address, storage, secure_cookie=secure_cookie, guacd_address=(guacd_host, guacd_port),
                    origins=origins, listener_overrides=(host is not None, port is not None)) as server:
            log.info("Listening on %s:%s", *server.server_address)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
