import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import app
from rdpterminal import __version__
from rdpterminal.storage import Storage, verify_password
from tests.test_app import ADMIN

ROOT = Path(__file__).resolve().parents[1]


class StartupTests(unittest.TestCase):
    def test_display_version_matches_image_metadata(self):
        command = subprocess.run([sys.executable, "app.py", "--version"], cwd=ROOT,
                                 check=True, capture_output=True, text=True)
        self.assertEqual(command.stdout.strip(), f"RDPTerminal {__version__}")
        self.assertIn(f'org.opencontainers.image.version="{__version__}"', (ROOT / "Dockerfile").read_text())
        self.assertIn(f"RDPTerminal · v{__version__}", (ROOT / "rdpterminal/static/login.html").read_text())
        self.assertIn(f"RDPTerminal {__version__} source", (ROOT / "README.md").read_text())

    def test_first_run_requires_interactive_init_and_cannot_reset_the_password(self):
        with TemporaryDirectory() as directory:
            command = [sys.executable, "app.py", "--data-dir", directory]
            for args, message in (([], "Initialize the administrator password"),
                                  (["--init"], "requires an interactive terminal")):
                result = subprocess.run(command + args, cwd=ROOT, stdin=subprocess.DEVNULL,
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)
            storage = Storage(Path(directory))
            self.assertIsNone(storage.get_setting("admin_password"))
            old_umask = os.umask(0o077)
            self.addCleanup(os.umask, old_umask)
            with (patch.object(sys, "argv", command[1:] + ["--init"]),
                  patch.object(sys.stdin, "isatty", return_value=True),
                  patch.object(app, "getpass", side_effect=[ADMIN, ADMIN])):
                app.main()
            self.assertTrue(verify_password(ADMIN, storage.get_setting("admin_password")))
            result = subprocess.run(command + ["--init"], cwd=ROOT, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 2)
            self.assertIn("already configured", result.stderr)
            self.assertTrue(verify_password(ADMIN, storage.get_setting("admin_password")))
            self.assertEqual(storage.path.stat().st_mode & 0o077, 0)

    def test_legacy_directories_fail_before_creating_a_new_database_or_key(self):
        for filename in ("rdp-manager.sqlite3", "rdp-credentials.key"):
            with self.subTest(filename=filename), TemporaryDirectory() as directory:
                path = Path(directory)
                (path / filename).touch()
                with self.assertRaisesRegex(ValueError, "Restore an encrypted backup"):
                    Storage(path)
                self.assertEqual(list(path.iterdir()), [path / filename])


@unittest.skipUnless(shutil.which("docker"), "Docker CLI is unavailable")
class ComposeTests(unittest.TestCase):
    def test_compose_bridge_and_linux_host_network_settings(self):
        if subprocess.run(["docker", "compose", "version"], capture_output=True).returncode != 0:
            self.skipTest("Docker Compose is unavailable")

        def config(*files, env_file="/dev/null", **overrides):
            flags = [flag for file in files for flag in ("-f", file)]
            command = ["docker", "compose", "--env-file", env_file, *flags, "config", "--format", "json"]
            environment = {key: value for key, value in os.environ.items() if not key.startswith("RDPTERMINAL_")}
            environment.update(overrides)
            return json.loads(subprocess.check_output(command, cwd=ROOT, env=environment))["services"]

        bridge = config("docker-compose.yaml")
        web = bridge["rdpterminal"]
        guacd = bridge["guacd"]
        self.assertEqual(web["image"], f"rdpterminal:{__version__}")
        self.assertEqual((web["ports"][0]["host_ip"], web["ports"][0]["published"], web["ports"][0]["target"]),
                         ("0.0.0.0", "3320", 3320))
        self.assertEqual(web["environment"]["RDPTERMINAL_HOST"], "0.0.0.0")
        self.assertEqual(web["environment"]["RDPTERMINAL_PORT"], "3320")
        self.assertEqual(web["environment"]["RDPTERMINAL_GUACD_HOST"], "guacd")
        self.assertEqual(web["environment"]["RDPTERMINAL_SECURE_COOKIE"], "0")
        self.assertEqual(web["volumes"][0]["type"], "bind")
        self.assertEqual(Path(web["volumes"][0]["source"]), ROOT / "data")
        self.assertEqual(web["volumes"][0]["target"], "/data")
        self.assertIs(web["volumes"][0]["bind"]["create_host_path"], False)
        self.assertEqual(guacd["image"], "guacamole/guacd:1.6.0")
        self.assertFalse(guacd.get("ports"))
        self.assertEqual(config("docker-compose.yaml", env_file=".env.example"), bridge)

        overrides = dict(RDPTERMINAL_PUBLISH_ADDRESS="127.0.0.2", RDPTERMINAL_PUBLISH_PORT="3321")
        bridge_custom = config("docker-compose.yaml", **overrides)
        published = bridge_custom["rdpterminal"]["ports"][0]
        self.assertEqual((published["host_ip"], published["published"], published["target"]),
                         ("127.0.0.2", "3321", 3320))
        self.assertEqual(bridge_custom["rdpterminal"]["environment"], web["environment"])
        self.assertFalse(bridge_custom["guacd"].get("ports"))

        host_default = config("docker-compose.yaml", "compose.host.yaml")
        self.assertEqual(host_default["rdpterminal"]["environment"]["RDPTERMINAL_HOST"], "127.0.0.1")
        self.assertEqual(host_default["rdpterminal"]["environment"]["RDPTERMINAL_PORT"], "3320")
        self.assertEqual(host_default["guacd"]["ports"][0]["host_ip"], "127.0.0.1")
        self.assertEqual(host_default["guacd"]["ports"][0]["published"], "4823")

        host = config("docker-compose.yaml", "compose.host.yaml", RDPTERMINAL_GUACD_LOOPBACK_PORT="14823",
                      **overrides)
        self.assertEqual(host["rdpterminal"]["network_mode"], "host")
        self.assertFalse(host["rdpterminal"].get("ports"))
        self.assertFalse(host["rdpterminal"].get("sysctls"))
        self.assertEqual(host["rdpterminal"]["environment"]["RDPTERMINAL_HOST"], "127.0.0.2")
        self.assertEqual(host["rdpterminal"]["environment"]["RDPTERMINAL_PORT"], "3321")
        self.assertEqual(host["rdpterminal"]["environment"]["RDPTERMINAL_GUACD_HOST"], "127.0.0.1")
        self.assertEqual(host["rdpterminal"]["environment"]["RDPTERMINAL_GUACD_PORT"], "14823")
        self.assertEqual(host["guacd"]["ports"][0]["host_ip"], "127.0.0.1")
        self.assertEqual(host["guacd"]["ports"][0]["published"], "14823")

        for source, extra_files, env_file, settings in (
            (bridge, (), "/dev/null", {}),
            (bridge, (), ".env.example", {}),
            (bridge_custom, (), "/dev/null", overrides),
            (host_default, ("compose.host.yaml",), "/dev/null", {}),
            (host, ("compose.host.yaml",), "/dev/null", {**overrides, "RDPTERMINAL_GUACD_LOOPBACK_PORT": "14823"}),
        ):
            with self.subTest(extra_files=extra_files, env_file=env_file, settings=settings):
                registry = config("compose.release.yaml", *extra_files, env_file=env_file, **settings)
                expected = dict(source["rdpterminal"])
                del expected["build"]
                del expected["pull_policy"]
                expected["image"] = f"theonlywisejedi/rdpterminal:{__version__}"
                self.assertEqual(registry, {**source, "rdpterminal": expected})

        release_custom_data = config("compose.release.yaml", RDPTERMINAL_DATA_DIR="./other-data")
        self.assertEqual(Path(release_custom_data["rdpterminal"]["volumes"][0]["source"]), ROOT / "other-data")
