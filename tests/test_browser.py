"""Optional Chromium coverage using Playwright and local server fixtures."""

from base64 import b64encode
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
from shutil import which
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import patch

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    expect = sync_playwright = None

from rdpterminal import __version__
from rdpterminal.server import Server
from rdpterminal.sessions import RdpSessions
from rdpterminal.storage import Storage, password_hash
from tests.test_app import ADMIN, FakeRdpSessions, HttpFixture
from tests.test_availability import IP, MAC, OTHER_MAC, TOKEN, MockNetAlertX
from tests.test_backup import PASSPHRASE, SOURCE_ADMIN
from tests.test_transport import GuacdFixture, wait_for

CHROMIUM = os.getenv("RDPTERMINAL_TEST_CHROMIUM", os.getenv("RDP_TEST_CHROMIUM"))
SCREENSHOTS = os.getenv("RDPTERMINAL_TEST_SCREENSHOTS", os.getenv("RDP_TEST_SCREENSHOTS"))


class WebsiteFixture(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/favicon.ico":
            self.send_response(404)
            self.end_headers()
            return
        type(self).loads[self.path] = self.loads.get(self.path, 0) + 1
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        if self.path == "/blocked":
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(b'<title>Website fixture</title><button onclick="this.textContent=\'Clicked\'">Fixture button</button>')

    def log_message(self, *args):
        pass


class HttpsProxyFixture(BaseHTTPRequestHandler):
    def forward(self):
        if self.path == "/api/login" and self.server.login_status:
            self.send_response(self.server.login_status)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h1>Proxy error page</h1>")
            return
        headers = dict(self.headers)
        headers["Host"] = "127.0.0.1"
        headers["X-Forwarded-Host"] = self.headers["Host"]
        headers["X-Forwarded-Proto"] = "https"
        length = int(self.headers.get("Content-Length", "0"))
        with closing(HTTPConnection(*self.server.upstream, timeout=3)) as upstream:
            upstream.request(self.command, self.path, self.rfile.read(length) if length else None, headers)
            response = upstream.getresponse()
            self.send_response_only(response.status)
            for name, value in response.getheaders():
                if name.lower() == "set-cookie" and self.server.drop_cookie:
                    continue
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(response.read())

    do_GET = do_POST = forward

    def log_message(self, *args):
        pass


class DelayedRdpSessions(FakeRdpSessions):
    def __init__(self):
        super().__init__()
        self.started = Event()
        self.continue_connect = Event()

    def connect(self, target_id, dimensions):
        self.started.set()
        if not self.continue_connect.wait(5):
            raise RuntimeError("Test did not release the pending connection.")
        super().connect(target_id, dimensions)


class BrowserServers:
    def start_server(self, server, *, scheme="http"):
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"{scheme}://127.0.0.1:{server.server_address[1]}"


@unittest.skipUnless(sync_playwright and CHROMIUM, "Set RDPTERMINAL_TEST_CHROMIUM and install Playwright")
class LoginBrandingTests(HttpFixture, unittest.TestCase):
    def test_login_logo_loads_and_fits_desktop_and_narrow_viewports(self):
        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch(executable_path=CHROMIUM, chromium_sandbox=True)
        self.addCleanup(browser.close)
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        with page.expect_response("**/rdptlogo.png") as image:
            page.goto(f"http://127.0.0.1:{self.server.server_port}/login")
        response = image.value
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["content-type"].split(";")[0], "image/png")

        logo = page.get_by_role("img", name="RDPTerminal")
        self.assertEqual(logo.evaluate("img => [img.naturalWidth, img.naturalHeight]"), [1672, 941])
        password = page.get_by_label("Password", exact=True)
        submit = page.get_by_role("button", name="Sign in")
        panel = page.get_by_role("main")
        footer = page.get_by_role("contentinfo")
        attribution = footer.locator("p")
        expect(attribution).to_have_text(["Created by TheOnlyWiseJEDI", f"RDPTerminal · v{__version__}"])
        expect(page.locator("body")).to_have_css("background-color", "rgb(0, 0, 0)")
        expect(panel).to_have_css("background-color", "rgb(0, 0, 0)")
        expect(panel).to_have_css("border-top-width", "0px")
        expect(panel).to_have_css("box-shadow", "none")
        for width, height, rise, footer_gap in ((1280, 720, 32, 192), (256, 720, 0, 24)):
            with self.subTest(width=width, height=height):
                page.set_viewport_size({"width": width, "height": height})
                expect(logo).to_be_visible()
                expect(password).to_be_in_viewport()
                expect(submit).to_be_in_viewport()
                expect(footer).to_be_in_viewport()
                form = page.locator("#login-form").bounding_box()
                bounds = logo.bounding_box()
                panel_bounds = panel.bounding_box()
                credit_bounds = attribution.first.bounding_box()
                self.assertAlmostEqual(bounds["x"], form["x"], delta=1)
                self.assertAlmostEqual(bounds["width"], form["width"], delta=1)
                self.assertAlmostEqual(bounds["height"], bounds["width"] * 941 / 1672, delta=1)
                self.assertAlmostEqual(form["y"] - (bounds["y"] + bounds["height"]), 38, delta=1)
                self.assertAlmostEqual(panel_bounds["y"] + panel_bounds["height"] / 2, height / 2 - rise, delta=1)
                self.assertAlmostEqual(credit_bounds["y"] - panel_bounds["y"] - panel_bounds["height"],
                                       footer_gap, delta=1)
                self.assertAlmostEqual(credit_bounds["x"] + credit_bounds["width"] / 2, width / 2, delta=1)
                self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                if SCREENSHOTS:
                    page.screenshot(path=str(Path(SCREENSHOTS) / f"login-{width}.png"))

        password.focus()
        page.keyboard.press("Tab")
        expect(submit).to_be_focused()
        expect(submit).to_have_css("outline-style", "solid")
        page.set_viewport_size({"width": 256, "height": 200})
        attribution.last.scroll_into_view_if_needed()
        expect(attribution.last).to_be_in_viewport()
        self.assertGreater(page.locator("body").evaluate("body => body.scrollTop"), 0)


@unittest.skipUnless(sync_playwright and CHROMIUM and which("openssl"),
                     "Set RDPTERMINAL_TEST_CHROMIUM and install Playwright and OpenSSL")
class ProxiedLoginTests(BrowserServers, unittest.TestCase):
    def test_https_proxy_login_reports_failures_and_verifies_the_cookie(self):
        project = Path(__file__).resolve().parents[1]
        directory = Path(self.enterContext(TemporaryDirectory(dir=project)))
        cert, key = directory / "cert.pem", directory / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=127.0.0.1", "-keyout", str(key), "-out", str(cert)],
                       check=True, capture_output=True, timeout=10)
        proxy = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), HttpsProxyFixture))
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        proxy.socket = tls.wrap_socket(proxy.socket, server_side=True)
        base = self.start_server(proxy, scheme="https")
        storage = Storage(directory / "data")
        storage.set_setting("admin_password", password_hash(ADMIN))
        app = Server(("127.0.0.1", 0), storage, secure_cookie=True, origins=(base,), sessions=FakeRdpSessions())
        self.start_server(app)
        proxy.upstream = app.server_address
        proxy.drop_cookie = True
        proxy.login_status = None

        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch(executable_path=CHROMIUM, chromium_sandbox=True)
        self.addCleanup(browser.close)
        page = browser.new_page(ignore_https_errors=True)
        page.goto(base)
        password = page.get_by_label("Password", exact=True)
        submit = page.get_by_role("button", name="Sign in")
        error = page.get_by_role("alert")

        password.fill(ADMIN)
        submit.click()
        expect(error).to_contain_text("session cookie")
        expect(page).to_have_url(base + "/login")

        proxy.drop_cookie = False
        for status in (502, 200):
            proxy.login_status = status
            submit.click()
            expect(error).to_contain_text(f"HTTP {status}")
            expect(page).to_have_url(base + "/login")

        proxy.login_status = None
        password.fill("wrong password")
        submit.click()
        expect(error).to_have_text("Invalid password.")

        password.fill(ADMIN)
        submit.click()
        expect(page).to_have_url(base + "/")
        expect(page.get_by_role("heading", name="Machines")).to_be_visible()
        cookie, = page.context.cookies()
        self.assertTrue(cookie["secure"] and cookie["httpOnly"])
        self.assertEqual(cookie["sameSite"], "Strict")
        page.reload()
        expect(page).to_have_url(base + "/")


@unittest.skipUnless(sync_playwright and CHROMIUM, "Set RDPTERMINAL_TEST_CHROMIUM and install Playwright")
class BrowserTests(BrowserServers, unittest.TestCase):

    def setUp(self):
        project = Path(__file__).resolve().parents[1]
        directory = self.enterContext(TemporaryDirectory(dir=project))
        self.storage = Storage(Path(directory))
        self.storage.set_setting("admin_password", password_hash(ADMIN))
        for name in ("Zulu", "alpha", "Beta"):
            self.storage.save_target({"name": name, "host": "desktop", "username": "operator"}, None)
        for index in range(36):
            self.storage.save_target({"name": f"Workstation {index + 1:02}", "host": "desktop",
                                      "username": "operator"}, None)
        self.backend = DelayedRdpSessions()
        self.application = Server(("127.0.0.1", 0), self.storage, sessions=self.backend)
        self.base = self.start_server(self.application)
        WebsiteFixture.loads = {}
        self.site = self.start_server(ThreadingHTTPServer(("127.0.0.1", 0), WebsiteFixture))
        playwright = self.enterContext(sync_playwright())
        self.browser = playwright.chromium.launch(executable_path=CHROMIUM,
                                                   chromium_sandbox=True)
        self.addCleanup(self.browser.close)
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 720})
        self.page.goto(self.base)
        self.page.get_by_label("Password", exact=True).fill(ADMIN)
        self.page.get_by_role("button", name="Sign in").click()
        expect(self.page.locator("#targets .row").first).to_have_text("alpha")

    def test_workspace_layout_connection_actions_and_machine_editor(self):
        page = self.page
        alpha = page.locator("#targets .row").filter(has_text="alpha")
        beta = page.locator("#targets .row").filter(has_text="Beta")
        self.assertEqual(page.locator("#targets .row").all_text_contents()[:2], ["alpha", "Beta"])
        self.assertEqual(page.locator("aside").count(), 1)
        machines = page.get_by_role("heading", name="Machines")
        expect(machines).to_be_visible()
        self.assertEqual(machines.evaluate("node => getComputedStyle(node).color"),
                         page.locator("#website-label").evaluate("node => getComputedStyle(node).color"))
        self.assertEqual(page.locator(".tools svg").first.bounding_box()["width"], 21)
        self.assertGreater(alpha.bounding_box()["y"] - page.locator(".tools").bounding_box()["height"], 10)
        for width, height in ((1280, 720), (1440, 900)):
            page.set_viewport_size({"width": width, "height": height})
            self.assertEqual(page.locator("aside").bounding_box(), {"x": 0, "y": 0, "width": 144, "height": height})
            self.assertEqual(page.locator("#desktop").bounding_box(),
                             {"x": 147, "y": 3, "width": width - 150, "height": height - 6})
            self.assertEqual(page.evaluate("document.documentElement.scrollHeight"), height)
            self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), width)
        screenshot_dir = SCREENSHOTS
        if screenshot_dir:
            page.screenshot(path=str(Path(screenshot_dir) / "workspace-1440.png"))
        page.set_viewport_size({"width": 1280, "height": 720})
        logout = page.get_by_role("button", name="Log out")
        at_bottom = logout.bounding_box()
        scroll_top = page.locator(".navigator-scroll").evaluate("node => { node.scrollTop = node.scrollHeight; return node.scrollTop; }")
        self.assertGreater(scroll_top, 0)
        self.assertEqual(logout.bounding_box(), at_bottom)
        alpha.click()
        expect(alpha).to_have_attribute("aria-current", "true")
        expect(alpha).to_have_attribute("data-state", "disconnected")
        self.assertFalse(self.backend.started.is_set())
        beta.click(button="right")
        expect(page.get_by_role("menuitem", name="Disconnect")).to_have_attribute("aria-disabled", "true")
        page.keyboard.press("Escape")
        expect(beta).to_be_focused()
        expect(alpha).to_have_attribute("aria-current", "true")
        requests = []
        page.on("request", lambda request: requests.append(request.url) if request.url.endswith("/connect") else None)
        alpha.dblclick()
        self.assertTrue(self.backend.started.wait(3))
        try:
            alpha.dblclick()
        finally:
            self.backend.continue_connect.set()
        expect(alpha).to_have_attribute("data-state", "connecting")
        expect(page.locator("#rdp-state")).to_have_text("Establishing connection...")
        self.assertEqual(len(requests), 1)
        alpha.dblclick()
        self.assertEqual(len(requests), 1)
        self.backend.active[int(alpha.get_attribute("data-id"))] = "connected"
        self.backend.active[int(beta.get_attribute("data-id"))] = "connected"
        expect(alpha).to_have_attribute("data-state", "connected")
        expect(page.locator("#rdp-surface")).to_have_attribute("data-target-id", alpha.get_attribute("data-id"))
        beta.click(button="right")
        page.get_by_role("menuitem", name="Disconnect").click()
        expect(beta).to_have_attribute("data-state", "disconnected")
        expect(alpha).to_have_attribute("data-state", "connected")
        expect(alpha).to_have_attribute("aria-current", "true")

        page.get_by_role("button", name="Machines", exact=True).click()
        expect(page.locator("#config-targets")).to_be_visible()
        expect(page.locator("#desktop")).not_to_have_attribute("inert", "")
        if screenshot_dir:
            page.screenshot(path=str(Path(screenshot_dir) / "drawer-1280.png"))
        page.get_by_role("button", name="Add target").click()
        editor = page.locator("#target-form")
        expect(editor.get_by_label("RDP port")).to_have_value("3389")
        smoothing = editor.get_by_role("checkbox", name="Font smoothing")
        gfx = editor.get_by_role("checkbox", name="RDP graphics pipeline (GFX)")
        background = editor.get_by_role("checkbox", name="Desktop background")
        expect(smoothing).to_be_checked()
        expect(gfx).to_be_checked()
        expect(background).to_be_checked()
        expect(editor.get_by_text("Disconnect and reconnect this target to apply changes.")).to_be_visible()
        smoothing.uncheck()
        editor.get_by_label("Display name").fill("New target")
        editor.get_by_label("Host or IP address").fill("desktop.example.test")
        editor.get_by_label("Username").fill("operator")
        editor.get_by_label("Password (optional)").fill("browser test credential")
        mac = editor.get_by_label("MAC address (optional)")
        mac.fill("wrong")
        editor.get_by_role("button", name="Save target").click()
        expect(editor.get_by_role("alert")).to_contain_text("MAC address")
        mac.fill("00-aa-bb-cc-dd-ee")
        editor.get_by_role("button", name="Save target").click()
        entry = page.locator("#manage-targets").get_by_role("button", name="New target", exact=True)
        expect(entry).to_be_visible()
        expect(entry.locator("xpath=ancestor::tr").get_by_role("cell").nth(3)).to_have_text("00:AA:BB:CC:DD:EE")
        entry.click()
        expect(entry).to_have_attribute("aria-pressed", "true")
        expect(mac).to_have_value("00:AA:BB:CC:DD:EE")
        expect(editor.get_by_label("Password (optional)")).to_have_value("")
        expect(page.locator("#password-hint")).to_be_visible()
        expect(smoothing).not_to_be_checked()
        expect(gfx).to_be_checked()
        expect(background).to_be_checked()
        smoothing.check()
        gfx.uncheck()
        background.uncheck()
        editor.get_by_label("RDP port").fill("3391")
        editor.get_by_role("button", name="Save target").click()
        expect(editor).to_be_hidden()
        entry.click()
        expect(smoothing).to_be_checked()
        expect(gfx).not_to_be_checked()
        expect(background).not_to_be_checked()
        editor.get_by_role("button", name="Cancel").click()
        entry.click()
        editor.get_by_label("Display name").fill("Unsaved target")
        other = page.locator("#manage-targets").get_by_role("button", name="alpha", exact=True)
        page.once("dialog", lambda dialog: dialog.dismiss())
        other.click()
        expect(editor.get_by_label("Display name")).to_have_value("Unsaved target")
        page.once("dialog", lambda dialog: dialog.dismiss())
        page.get_by_role("tab", name="Links").click()
        expect(editor.get_by_label("Display name")).to_have_value("Unsaved target")
        page.once("dialog", lambda dialog: dialog.accept())
        page.get_by_role("tab", name="Settings", exact=True).click()
        expect(page.locator("#settings")).to_be_visible()
        expect(editor).to_be_hidden()
        page.get_by_label("Theme").select_option("light")
        page.get_by_role("button", name="Save settings").click()
        expect(page.locator("html")).to_have_attribute("data-theme", "light")
        page.get_by_role("button", name="Log", exact=True).click()
        expect(page.locator("#activity")).to_be_visible()
        expect(page.locator("#activity-list")).to_contain_text("Theme updated.")
        page.get_by_role("button", name="Refresh").click()
        page.mouse.click(950, 300)
        expect(page.locator("#activity")).to_be_visible()
        expect(page.locator("#desktop")).not_to_have_attribute("inert", "")
        logout.click()
        expect(page.get_by_role("button", name="Sign in")).to_be_visible()
        self.assertEqual(list(self.backend.active.values()), ["connected"])
        page.get_by_label("Password", exact=True).fill(ADMIN)
        page.get_by_role("button", name="Sign in").click()
        expect(alpha).to_have_attribute("data-state", "connected")

    def test_website_shortcuts_open_locally_and_can_be_edited_or_deleted(self):
        page = self.page
        page.get_by_role("button", name="Machines", exact=True).click()
        page.get_by_role("tab", name="Links", exact=True).click()
        page.get_by_role("button", name="Add link").click()
        form = page.locator("#website-form")
        form.get_by_label("Display name").fill("Firewall")
        url = form.get_by_label("HTTP or HTTPS URL")
        url.fill("javascript:alert(1)")
        form.get_by_role("button", name="Save link").click()
        self.assertFalse(url.evaluate("node => node.validity.valid"))
        url.fill(self.site + "/blocked")
        form.get_by_role("button", name="Save link").click()
        firewall = page.locator("#websites .row").filter(has_text="Firewall")
        expect(firewall).to_be_attached()
        page.get_by_role("button", name="Close drawer").click()
        expect(firewall).to_have_attribute("rel", "noopener noreferrer")
        with page.expect_popup() as popup:
            firewall.click()
        website = popup.value
        expect(website).to_have_url(self.site + "/blocked")
        website_button = website.get_by_role("button", name="Fixture button")
        expect(website_button).to_be_visible()
        self.assertTrue(website.evaluate("window.opener === null"))
        self.assertEqual(website.evaluate("document.referrer"), "")
        website_bounds = website_button.bounding_box()
        website_viewport = website.evaluate("[innerWidth, innerHeight]")
        desktop = page.locator("#desktop")
        desktop_bounds = desktop.bounding_box()

        def expect_website_layout():
            self.assertEqual(desktop.bounding_box(), desktop_bounds)
            self.assertEqual(website_button.bounding_box(), website_bounds)
            self.assertEqual(website.evaluate("[innerWidth, innerHeight]"), website_viewport)

        page.get_by_role("button", name="Machines", exact=True).click()
        page.get_by_role("tab", name="Links", exact=True).click()
        expect_website_layout()
        page.get_by_role("button", name="Maximize drawer").click()
        expect_website_layout()
        firewall.click(trial=True)
        page.get_by_role("button", name="Restore drawer").click()
        expect_website_layout()
        page.get_by_role("button", name="Minimize drawer").click()
        expect_website_layout()
        page.get_by_role("button", name="Restore drawer").click()
        expect_website_layout()
        expect(website).to_have_url(self.site + "/blocked")
        page.get_by_role("button", name="Close drawer").click()
        expect_website_layout()
        website_button.click()
        expect(website.get_by_role("button", name="Clicked")).to_be_visible()
        website.close()
        expect(page.locator("iframe")).to_have_count(0)
        self.assertEqual(WebsiteFixture.loads, {"/blocked": 1})
        firewall.focus()
        page.keyboard.press("Shift+F10")
        expect(page.get_by_role("menuitem")).to_have_text(["Open in new tab", "Edit link"])
        with page.expect_popup() as popup:
            page.get_by_role("menuitem", name="Open in new tab").click()
        expect(popup.value).to_have_url(self.site + "/blocked")
        expect(popup.value.get_by_role("button", name="Fixture button")).to_be_visible()
        popup.value.close()

        firewall.click(button="right")
        page.get_by_role("menuitem", name="Edit link").click()
        expect(url).to_have_value(self.site + "/blocked")
        form.get_by_label("Display name").fill("Updated")
        form.get_by_role("button", name="Save link").click()
        page.locator("#manage-websites").get_by_role("button", name="Updated").click()
        page.once("dialog", lambda dialog: dialog.accept())
        page.get_by_role("button", name="Delete link").click()
        expect(page.locator("#websites .row")).to_have_count(0)

    def test_drawer_geometry_preferences_and_small_viewport(self):
        page = self.page
        drawer = page.locator("#configuration")
        desktop = page.locator("#desktop")
        desktop_bounds = desktop.bounding_box()
        grip = page.get_by_role("separator", name="Resize configuration drawer")
        shortcuts = page.get_by_role("group", name="Management").get_by_role("button")
        self.assertEqual([button.get_attribute("aria-label") for button in shortcuts.all()], ["Machines", "Settings", "Log"])
        expect(shortcuts.nth(1)).to_have_attribute("title", "Settings")
        for button in shortcuts.all():
            bounds = button.bounding_box()
            self.assertEqual((bounds["width"], bounds["height"]), (28, 26))
        page.get_by_role("button", name="Machines", exact=True).click()
        expect(page.get_by_role("tab")).to_have_text(["Machines", "Links", "Settings", "Log", "Documentation"])
        expect(drawer).to_have_attribute("data-mode", "normal")
        expect(grip).to_have_attribute("aria-valuenow", "320")
        header = page.locator(".drawer-header")
        self.assertEqual(header.bounding_box()["height"], 23)
        header_color = header.evaluate("node => getComputedStyle(node).backgroundColor")
        self.assertNotEqual(page.get_by_role("tablist").evaluate("node => getComputedStyle(node).backgroundColor"), header_color)
        self.assertNotEqual(drawer.evaluate("node => getComputedStyle(node).backgroundColor"), header_color)
        for button in page.locator(".drawer-controls button").all():
            bounds = button.bounding_box()
            self.assertEqual((bounds["width"], bounds["height"]), (22, 22))
        bounds = grip.bounding_box()
        x, y = bounds["x"] + bounds["width"] / 2, bounds["y"] + 3
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x, 0, steps=8)
        expect(grip).to_have_attribute("aria-valuenow", "714")
        self.assertEqual(drawer.bounding_box(), desktop_bounds)
        self.assertEqual(desktop.bounding_box(), desktop_bounds)
        page.mouse.move(x, y - 72, steps=8)
        page.mouse.up()
        expect(grip).to_have_attribute("aria-valuenow", "392")
        page.get_by_role("button", name="Maximize drawer").click()
        expect(drawer).to_have_attribute("data-mode", "maximized")
        self.assertEqual(drawer.bounding_box()["y"], 3)
        self.assertEqual(drawer.bounding_box()["height"], 714)
        page.get_by_role("button", name="Restore drawer").click()
        expect(grip).to_have_attribute("aria-valuenow", "392")
        page.get_by_role("button", name="Minimize drawer").click()
        expect(drawer).to_have_attribute("data-mode", "minimized")
        self.assertEqual(drawer.bounding_box()["height"], 24)
        expect(page.get_by_role("tablist")).to_be_hidden()
        page.get_by_role("button", name="Restore drawer").click()
        expect(grip).to_have_attribute("aria-valuenow", "392")
        page.get_by_role("button", name="Minimize drawer").click()
        page.get_by_role("button", name="Settings", exact=True).click()
        expect(page.get_by_role("tab", name="Settings")).to_have_attribute("aria-selected", "true")
        page.get_by_role("tab", name="Links", exact=True).click()
        expect(page.get_by_role("tab", name="Links")).to_have_attribute("aria-selected", "true")
        page.get_by_role("tab", name="Links").press("End")
        expect(page.get_by_role("tab", name="Documentation")).to_have_attribute("aria-selected", "true")
        page.get_by_role("tab", name="Documentation").press("ArrowLeft")
        expect(page.get_by_role("tab", name="Log")).to_have_attribute("aria-selected", "true")
        page.reload()
        expect(page.get_by_role("tab", name="Log")).to_have_attribute("aria-selected", "true")
        expect(grip).to_have_attribute("aria-valuenow", "392")
        page.set_viewport_size({"width": 500, "height": 320})
        expect(grip).to_have_attribute("aria-valuenow", "314")
        expect(page.locator("#targets .row").first).to_be_visible()
        page.get_by_role("button", name="Machines", exact=True).click()
        page.get_by_role("button", name="Add target").click()
        content = page.locator("#drawer-content")
        self.assertGreater(content.evaluate("node => node.scrollHeight - node.clientHeight"), 0)
        self.assertEqual(page.evaluate("[scrollY, document.documentElement.scrollHeight, document.documentElement.scrollWidth]"),
                         [0, 320, 500])
        page.set_viewport_size({"width": 1280, "height": 720})
        expect(grip).to_have_attribute("aria-valuenow", "392")
        page.get_by_role("button", name="Close drawer").click()
        expect(drawer).to_be_hidden()
        page.get_by_role("button", name="Log", exact=True).click()
        expect(page.get_by_role("tab", name="Log")).to_have_attribute("aria-selected", "true")
        expect(grip).to_have_attribute("aria-valuenow", "392")

    def test_drawer_button_colors(self):
        page = self.page
        alpha = page.locator("#targets .row").filter(has_text="alpha")
        alpha_id = int(alpha.get_attribute("data-id"))
        self.storage.save_target({"name": "alpha", "host": "desktop", "username": "operator",
                                  "mac_address": "00:11:22:33:44:55"}, alpha_id)
        self.storage.save_website({"name": "Firewall", "url": self.site}, None)
        page.reload()
        page.get_by_role("button", name="Machines", exact=True).click()

        def palette(button):
            return button.evaluate("""node => {
                const styles = getComputedStyle(node);
                return [styles.backgroundColor, styles.borderTopColor, styles.color];
            }""")

        def rgb(color):
            return tuple(map(int, color.removeprefix("rgb(").removesuffix(")").split(",")))

        def luminance(color):
            channels = (value / 255 for value in rgb(color))
            linear = [value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4
                      for value in channels]
            return sum(value * weight for value, weight in zip(linear, (.2126, .7152, .0722)))

        maximize = page.get_by_role("button", name="Maximize drawer")
        minimize = page.get_by_role("button", name="Minimize drawer")
        close = page.get_by_role("button", name="Close drawer")
        green, amber, red = map(palette, (maximize, minimize, close))
        for colors, tint in ((green, "green"), (amber, "amber"), (red, "red")):
            fill, border, ink = colors
            for color in (fill, border):
                r, g, b = rgb(color)
                self.assertTrue({"green": g > max(r, b), "amber": r > g > b, "red": r > max(g, b)}[tint])
            self.assertGreater((luminance(border) + .05) / (luminance(fill) + .05), 3)
            self.assertGreaterEqual((luminance(ink) + .05) / (luminance(fill) + .05), 4.5)

        maximize.focus()
        page.keyboard.press("Tab")
        expect(close).to_be_focused()
        expect(close).to_have_css("outline-style", "solid")
        expect(minimize).to_have_text("−")
        expect(maximize).to_have_text("□")
        expect(close).to_have_text("×")
        maximize.click()
        restore = page.get_by_role("button", name="Restore drawer")
        expect(restore).to_have_text("❐")
        page.mouse.move(0, 0)
        self.assertEqual(palette(restore), green)

        for tab, kind, add_name, record in (
            ("Machines", "targets", "Add target", "alpha"),
            ("Links", "websites", "Add link", "Firewall"),
        ):
            with self.subTest(tab=tab):
                page.get_by_role("tab", name=tab, exact=True).click()
                add = page.get_by_role("button", name=add_name)
                expect(add).to_have_text("+")
                self.assertEqual(palette(add), green)
                add.hover()
                self.assertNotEqual(palette(add)[0], green[0])
                add.click()
                cancel = page.get_by_role("button", name="Cancel")
                save = page.get_by_role("button", name="Save", exact=False)
                self.assertEqual(palette(save), green)
                self.assertEqual(palette(cancel), red)
                cancel.click()
                expect(add).to_be_focused()
                page.locator(f"#manage-{kind}").get_by_role("button", name=record, exact=True).click()
                delete = page.locator("form[data-record]:visible").get_by_role("button", name="Delete", exact=False)
                expect(delete).to_be_visible()
                self.assertEqual(palette(delete), ["rgb(13, 17, 23)", "rgb(48, 54, 61)", "rgb(253, 164, 175)"])
                delete.hover()
                self.assertEqual(palette(delete), ["rgb(33, 38, 45)", "rgb(48, 54, 61)", "rgb(253, 164, 175)"])
                cancel.click()

        page.get_by_role("tab", name="Settings").click()
        save = page.get_by_role("button", name="Save settings")
        self.assertEqual(palette(save), green)
        save.evaluate("node => node.disabled = true")
        save.hover()
        expect(save).to_be_disabled()
        expect(save).to_have_css("opacity", "0.55")
        self.assertEqual(palette(save), green)
        save.evaluate("node => node.disabled = false")
        page.get_by_label("Theme").select_option("light")
        save.click()
        expect(page.locator("html")).to_have_attribute("data-theme", "light")
        page.mouse.move(0, 0)
        self.assertEqual(palette(save), green)
        page.get_by_role("button", name="Machines", exact=True).click()
        page.locator("#manage-targets").get_by_role("button", name="alpha", exact=True).click()
        self.assertEqual(palette(page.get_by_role("button", name="Delete target")),
                         ["rgb(242, 245, 248)", "rgb(202, 210, 219)", "rgb(159, 18, 57)"])

    def test_table_resize_preferences_scrolling_and_editor_state(self):
        page = self.page
        drawer = page.locator("#configuration")
        content = page.locator("#drawer-content")
        machines = page.locator("#table-targets")
        grip = page.get_by_role("separator", name="Resize Machines table")
        add = page.get_by_role("button", name="Add target")

        def drag(separator, change):
            separator.scroll_into_view_if_needed()
            bounds = separator.bounding_box()
            x, y = bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2
            page.mouse.move(x, y)
            page.mouse.down()
            page.mouse.move(x, y + change, steps=5)
            page.mouse.up()

        page.get_by_role("button", name="Machines", exact=True).click()
        expect(machines.get_by_role("columnheader")).to_have_text(["Name", "Host/IP", "Port", "MAC address", "Ping", "NetAlertX", "Actions"])
        alpha = machines.get_by_role("row", name="alpha desktop 3389")
        expect(alpha.get_by_role("cell").nth(3)).to_be_empty()
        initial = machines.bounding_box()["height"]
        self.assertGreater(machines.evaluate("node => node.scrollHeight - node.clientHeight"), 0)
        drawer_height = drawer.bounding_box()["height"]
        drag(grip, 36)
        expect(grip).to_have_attribute("aria-valuenow", str(int(initial + 36)))
        normal_maximum = grip.get_attribute("aria-valuemax")
        self.assertEqual(drawer.bounding_box()["height"], drawer_height)
        self.assertEqual((add.bounding_box()["width"], add.bounding_box()["height"]), (23, 23))
        self.assertEqual(add.bounding_box()["y"], grip.bounding_box()["y"] + grip.bounding_box()["height"] + 4)
        machines.hover()
        page.mouse.wheel(0, 400)
        page.wait_for_function("() => document.getElementById('table-targets').scrollTop > 0", timeout=3000)
        self.assertEqual(content.evaluate("node => node.scrollTop"), 0)

        page.get_by_role("button", name="Maximize drawer").click()
        grip.press("End")
        page.wait_for_function("() => Number(document.querySelector('[data-resize-table=targets]').ariaValueNow) > 500",
                               timeout=3000)
        maximum = grip.get_attribute("aria-valuemax")
        expect(grip).to_have_attribute("aria-valuenow", maximum)
        page.get_by_role("button", name="Restore drawer").click()
        self.assertLess(machines.bounding_box()["height"], int(maximum))
        self.assertEqual(content.evaluate("node => node.scrollHeight - node.clientHeight"), 0)
        page.get_by_role("button", name="Maximize drawer").click()
        expect(grip).to_have_attribute("aria-valuenow", maximum)

        row = alpha.get_by_role("button", name="alpha", exact=True)
        row.click()
        editor = page.locator("#target-form")
        name = editor.get_by_label("Display name")
        name.fill("Unsaved alpha")
        before_drag = round(machines.bounding_box()["height"])
        drag(grip, -40)
        expect(grip).to_have_attribute("aria-valuenow", str(before_drag - 40))
        expect(row).to_have_attribute("aria-pressed", "true")
        expect(name).to_have_value("Unsaved alpha")
        page.set_viewport_size({"width": 500, "height": 280})
        expect(grip).to_have_attribute("aria-valuenow", "44")
        cancel = editor.get_by_role("button", name="Cancel")
        cancel.scroll_into_view_if_needed()
        expect(cancel).to_be_in_viewport()
        self.assertGreater(content.evaluate("node => node.scrollTop"), 0)
        self.assertEqual(page.evaluate("[scrollY, document.documentElement.scrollHeight, document.documentElement.scrollWidth]"),
                         [0, 280, 500])
        page.set_viewport_size({"width": 1280, "height": 720})
        expect(grip).to_have_attribute("aria-valuenow", str(before_drag - 40))
        expect(name).to_have_value("Unsaved alpha")
        page.once("dialog", lambda dialog: dialog.accept())
        cancel.click()
        expect(editor).to_be_hidden()
        grip.press("Shift+ArrowDown")
        machine_height = str(before_drag - 40 + 24)
        expect(grip).to_have_attribute("aria-valuenow", machine_height)

        page.get_by_role("tab", name="Links").click()
        separator = page.get_by_role("separator", name="Resize Links table")
        separator.press("Home")
        drag(separator, 60)
        expect(separator).to_have_attribute("aria-valuenow", "104")
        page.reload()
        page.get_by_role("tab", name="Links").click()
        expect(page.get_by_role("separator", name="Resize Links table")).to_have_attribute("aria-valuenow", "104")
        page.get_by_role("button", name="Machines", exact=True).click()
        expect(grip).to_have_attribute("aria-valuenow", str(min(int(normal_maximum), int(machine_height))))
        page.get_by_role("button", name="Maximize drawer").click()
        expect(grip).to_have_attribute("aria-valuenow", machine_height)

    def test_machine_wake_actions_and_disconnect_all_control(self):
        page = self.page
        alpha = page.locator("#targets .row").filter(has_text="alpha")
        beta = page.locator("#targets .row").filter(has_text="Beta")
        alpha_id, beta_id = [int(target.get_attribute("data-id")) for target in (alpha, beta)]
        self.storage.save_target({"name": "alpha", "host": "desktop", "username": "operator",
                                  "mac_address": "00:11:22:33:44:55"}, alpha_id)
        self.storage.save_website({"name": "Firewall", "url": self.site + "/blocked"}, None)
        self.backend.active.update({alpha_id: "connected", beta_id: "connecting"})
        disconnect = page.get_by_role("button", name="Disconnect all")
        expect(disconnect).to_be_enabled()
        self.assertLess(disconnect.bounding_box()["y"], page.locator(".sign-out").bounding_box()["y"])
        alpha.click()
        page.once("dialog", lambda dialog: dialog.dismiss())
        disconnect.click()
        expect(alpha).to_have_attribute("data-state", "connected")
        page.once("dialog", lambda dialog: dialog.accept())
        disconnect.click()
        for target in (alpha, beta):
            expect(target).to_have_attribute("data-state", "disconnected")
        expect(disconnect).to_be_disabled()
        expect(page.locator("#rdp-surface")).to_have_attribute("data-target-id", "")
        expect(page.get_by_role("link", name="Firewall")).to_be_visible()
        page.get_by_role("button", name="Machines", exact=True).click()
        expect(page.get_by_role("button", name="Wake destinations", exact=True)).to_have_count(0)
        row = page.locator("#manage-targets tr").filter(has_text="alpha")
        wake = row.get_by_role("button", name="Wake on LAN alpha")
        expect(wake).to_have_attribute("aria-disabled", "true")
        row.get_by_role("button", name="Edit alpha").click()
        form = page.locator("#target-form")
        expect(form.get_by_label("UDP port")).to_have_value("9")
        form.get_by_label("Broadcast IPv4 address").fill("10.1.2.255")
        form.get_by_label("UDP port").fill("7")
        form.get_by_role("button", name="Save target").click()
        expect(form).to_be_hidden()
        expect(wake).to_have_attribute("aria-disabled", "false")
        wake_url = f"**/api/targets/{alpha_id}/wake"
        with patch("rdpterminal.server.socket") as factory:
            sender = factory.return_value.__enter__.return_value
            sender.sendto.return_value = 102
            with page.expect_response(wake_url) as table_response:
                wake.click()
            self.assertEqual(table_response.value.status, 200)
            expect(page.get_by_text("Wake packet sent.")).to_be_visible()
            row.get_by_role("button", name="Edit alpha").click()
            expect(form.get_by_label("Broadcast IPv4 address")).to_have_value("10.1.2.255")
            expect(form.get_by_label("UDP port")).to_have_value("7")
            form.get_by_role("button", name="Cancel").click()
            page.get_by_role("button", name="Close drawer").click()
            alpha.click(button="right")
            with page.expect_response(wake_url) as navigator_response:
                page.get_by_role("menuitem", name="Wake on LAN").click()
            self.assertEqual(navigator_response.value.status, 200)
            self.assertEqual(sender.sendto.call_count, 2)
            for sent in sender.sendto.call_args_list:
                self.assertEqual(sent.args, (b"\xff" * 6 + bytes.fromhex("001122334455") * 16, ("10.1.2.255", 7)))

        self.storage.save_target({"name": "alpha", "host": "desktop", "username": "operator", "mac_address": ""}, alpha_id)
        page.get_by_role("button", name="Machines", exact=True).click()
        expect(wake).to_have_attribute("aria-disabled", "true")

    def test_drawer_placement_and_settings_across_themes_and_widths(self):
        page = self.page
        self.storage.save_website({"name": "Example", "url": "https://example.net/"}, None)
        self.storage.save_target({
            "name": "A" * 100, "host": "2001:0db8:85a3:0000:0000:8a2e:0370:7334",
            "username": "operator", "mac_address": "00:11:22:33:44:55",
        }, None)
        self.storage.save_target({
            "name": "Long hostname", "host": ".".join(["a" * 63, "b" * 63, "example.test"]),
            "username": "operator",
        }, None)
        page.reload()
        page.get_by_role("button", name="Machines", exact=True).click()
        page.get_by_role("button", name="Maximize drawer").click()
        content = page.locator("#drawer-content")
        machines = page.locator("#config-targets")
        expect(page.locator("#manage-targets")).to_contain_text("00:11:22:33:44:55")
        screenshot_dir = SCREENSHOTS
        for theme in ("dark", "light"):
            page.get_by_role("tab", name="Settings").click()
            page.get_by_label("Theme").select_option(theme)
            page.get_by_role("button", name="Save settings").click()
            expect(page.get_by_role("button", name="Save settings")).to_be_enabled()
            expect(page.locator("html")).to_have_attribute("data-theme", theme)
            for width, factor in ((1280, .8), (500, 1)):
                with self.subTest(theme=theme, width=width):
                    page.set_viewport_size({"width": width, "height": 720})
                    page.get_by_role("tab", name="Machines").click()
                    box = content.bounding_box()
                    panel = machines.bounding_box()
                    self.assertAlmostEqual(panel["width"], (box["width"] - 16) * factor, delta=1)
                    self.assertAlmostEqual(panel["x"] + panel["width"] / 2, box["x"] + box["width"] / 2, delta=1)
                    palette = page.evaluate("""() => {
                        const color = (selector, key) => getComputedStyle(document.querySelector(selector))[key];
                        return {
                            header: color(".drawer-header", "backgroundColor"),
                            body: color(".drawer", "backgroundColor"),
                            tab: color("#tab-targets", "color"),
                            icons: Array.from(document.querySelectorAll(".tools button"), node => getComputedStyle(node).color),
                            odd: color("#manage-targets tr:nth-child(1)", "backgroundColor"),
                            even: color("#manage-targets tr:nth-child(2)", "backgroundColor"),
                        };
                    }""")
                    self.assertNotEqual(palette["header"], palette["body"])
                    self.assertNotEqual(palette["odd"], palette["even"])
                    self.assertEqual(palette["icons"], [palette["tab"]] * 3)
                    for selector in ("#disconnect-all svg", "#logout svg", ".tools svg"):
                        self.assertEqual(page.locator(selector).first.bounding_box()["width"], 21)
                    first = page.locator("#manage-targets tr").first
                    cells = first.get_by_role("cell")
                    expect(cells.first).to_have_css("padding-top", "4px")
                    expect(cells.last).to_have_css("padding-bottom", "4px")
                    expect(cells.first).to_have_css("text-align", "left")
                    self.assertGreater(cells.nth(3).bounding_box()["width"], 100)
                    self.assertLess(cells.nth(2).bounding_box()["width"], 65)
                    self.assertEqual(first.get_by_role("button").count(), 5)
                    actions = first.locator(".machine-actions")
                    self.assertLessEqual(actions.last.bounding_box()["x"] + actions.last.bounding_box()["width"],
                                         panel["x"] + panel["width"])
                    mac = page.get_by_role("cell", name="00:11:22:33:44:55").bounding_box()
                    self.assertGreaterEqual(mac["width"], 132)
                    for button in actions.get_by_role("button").all():
                        hit = button.bounding_box()
                        self.assertGreaterEqual(hit["width"], 30)
                        self.assertGreaterEqual(hit["height"], 26)
                    table_scrolls = page.locator("#table-targets").evaluate("node => node.scrollWidth > node.clientWidth")
                    self.assertEqual(table_scrolls, width == 500)
                    self.assertEqual(page.evaluate("[scrollY, document.documentElement.scrollWidth]"), [0, width])
                    if screenshot_dir:
                        page.screenshot(path=str(Path(screenshot_dir) / f"machines-{theme}-{width}.png"))
                    icon = page.get_by_role("button", name="Documentation", exact=True)
                    disconnect = page.locator("#disconnect-all")
                    logout = page.locator("#logout")
                    bounds = [button.bounding_box() for button in (icon, disconnect, logout)]
                    self.assertEqual(len({box["x"] for box in bounds}), 1)
                    self.assertEqual(len({(box["width"], box["height"]) for box in bounds}), 1)
                    self.assertLess(bounds[0]["y"], bounds[1]["y"])
                    self.assertLess(bounds[1]["y"], bounds[2]["y"])
                    expect(page.get_by_role("heading", name="Links")).to_be_visible()
                    expect(page.locator("#websites .row svg")).to_have_css(
                        "color", "rgb(196, 123, 50)" if theme == "dark" else "rgb(155, 81, 22)")
                    icon.click()
                    expect(page.get_by_role("tab", name="Documentation")).to_have_attribute("aria-selected", "true")
                    menu = page.get_by_role("navigation", name="Documentation contents")
                    reader = page.get_by_role("region", name="Documentation reader")
                    menu.get_by_role("link", name="Getting started").click()
                    reader.get_by_role("link", name="what happens to your connections").click()
                    expect(menu.get_by_role("link", name="Using RDPTerminal")).to_have_attribute("aria-current", "page")
                    expect(reader.get_by_role("heading", name="Connection lifetime")).to_be_focused()
                    self.assertGreater(reader.evaluate("node => node.scrollTop"), 0)
                    reader.get_by_role("link", name="Availability monitoring").click()
                    expect(reader.get_by_role("heading", name="Machine availability")).to_be_focused()
                    expect(reader.get_by_role("table").first).to_be_visible()
                    self.assertEqual(page.evaluate("[scrollY, document.documentElement.scrollWidth]"), [0, width])
                    if screenshot_dir:
                        page.screenshot(path=str(Path(screenshot_dir) / f"documentation-{theme}-{width}.png"))
                    page.get_by_role("tab", name="Settings").click()
                    settings = page.locator("#settings")
                    expect(settings.get_by_role("group").locator("legend")).to_have_text([
                        "Appearance", "Application listener", "Availability monitoring",
                        "NetAlertX integration", "Backup and restore",
                    ])
                    listener = settings.get_by_role("group", name="Application listener").bounding_box()
                    monitoring = settings.get_by_role("group", name="Availability monitoring").bounding_box()
                    ping = settings.get_by_label("Ping interval (seconds)")
                    netalertx = settings.get_by_label("NetAlertX interval (seconds)")
                    ping, netalertx = ping.bounding_box(), netalertx.bounding_box()
                    self.assertEqual(ping["height"], netalertx["height"])
                    if factor == .8:
                        self.assertEqual(ping["y"], netalertx["y"])
                        captions = settings.locator(".intervals label span")
                        self.assertEqual(captions.nth(0).bounding_box()["y"], captions.nth(1).bounding_box()["y"])
                        self.assertEqual(captions.nth(0).bounding_box()["height"], captions.nth(1).bounding_box()["height"])
                        self.assertEqual(listener["y"], monitoring["y"])
                        self.assertGreater(monitoring["x"], listener["x"] + listener["width"])
                    else:
                        self.assertEqual((ping["x"], ping["width"]), (netalertx["x"], netalertx["width"]))
                        self.assertGreater(netalertx["y"], ping["y"] + ping["height"])
                        self.assertEqual(listener["x"], monitoring["x"])
                        self.assertGreater(monitoring["y"], listener["y"] + listener["height"])
                    if screenshot_dir:
                        page.screenshot(path=str(Path(screenshot_dir) / f"settings-{theme}-{width}.png"))

            page.set_viewport_size({"width": 330, "height": 720})
            ping = page.get_by_label("Ping interval (seconds)").bounding_box()
            netalertx = page.get_by_label("NetAlertX interval (seconds)").bounding_box()
            self.assertEqual((ping["x"], ping["width"], ping["height"]),
                             (netalertx["x"], netalertx["width"], netalertx["height"]))
            self.assertGreater(netalertx["y"], ping["y"] + ping["height"])
            self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 330)
            page.get_by_role("tab", name="Machines").click()
            self.assertTrue(page.locator("#table-targets").evaluate("node => node.scrollWidth > node.clientWidth"))
            self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 330)

    def test_machine_actions_and_keyboard_menu_share_the_target_and_wake_path(self):
        page = self.page
        alpha = page.locator("#targets .row").filter(has_text="alpha")
        beta = page.locator("#targets .row").filter(has_text="Beta")
        alpha_id, beta_id = [int(row.get_attribute("data-id")) for row in (alpha, beta)]
        self.storage.save_target({"name": "alpha", "host": "desktop", "username": "operator",
                                  "mac_address": "00:11:22:33:44:55"}, alpha_id)
        page.get_by_role("button", name="Machines", exact=True).click()
        wake = page.get_by_role("button", name="Wake on LAN alpha", exact=True)
        expect(page.get_by_role("tab", name="WOL")).to_have_count(0)
        expect(wake).to_be_disabled()
        expect(wake).to_have_attribute("title", "Save a broadcast address in the machine editor first.")
        no_mac = page.get_by_role("button", name="Wake on LAN Beta")
        expect(no_mac).to_have_attribute("title", "Save a MAC address for this machine first.")
        self.storage.save_target({"name": "alpha", "host": "desktop", "username": "operator",
                                  "wake_broadcast": "192.0.2.255"}, alpha_id)
        expect(wake).to_be_enabled()
        with patch("rdpterminal.server.socket") as sender:
            udp = sender.return_value.__enter__.return_value
            udp.sendto.return_value = 102
            wake.click()
            expect(page.get_by_role("status").filter(has_text="Wake packet sent.")).to_be_visible()
            udp.sendto.assert_called_once_with(b"\xff" * 6 + bytes.fromhex("001122334455") * 16, ("192.0.2.255", 9))

            page.reload()
            expect(wake).to_be_enabled()
            alpha.press("Shift+F10")
            menu = page.get_by_role("menu")
            expect(menu.get_by_role("menuitem")).to_have_text(["Connect", "Disconnect", "Full Screen", "Edit", "Wake on LAN"])
            expect(menu.get_by_role("separator")).to_have_count(1)
            expect(menu.get_by_role("menuitem", name="Connect", exact=True)).to_be_focused()
            expect(menu.get_by_role("menuitem", name="Disconnect")).to_be_disabled()
            expect(menu.get_by_role("menuitem", name="Full Screen")).to_be_disabled()
            page.keyboard.press("End")
            expect(menu.get_by_role("menuitem", name="Wake on LAN")).to_be_focused()
            page.keyboard.press("Enter")
            expect(menu).to_be_hidden()
            wait_for(lambda: udp.sendto.call_count == 2)
            self.assertEqual(udp.sendto.call_args.args[1], ("192.0.2.255", 9))
            self.assertEqual(self.backend.operations, [])

        beta.press("Shift+F10")
        page.keyboard.press("End")
        page.keyboard.press("ArrowUp")
        expect(menu.get_by_role("menuitem", name="Edit")).to_be_focused()
        page.keyboard.press("Enter")
        form = page.locator("#target-form")
        expect(form.get_by_label("Display name")).to_have_value("Beta")
        form.get_by_role("button", name="Cancel").click()
        self.backend.continue_connect.set()
        page.get_by_role("button", name="Connect alpha").click()
        expect(page.locator("#configuration")).to_be_hidden()
        expect(alpha).to_have_attribute("aria-current", "true")
        expect(alpha).to_have_attribute("data-state", "connecting")
        expect(page.locator("#rdp-state")).to_have_text("Establishing connection...")
        self.backend.active.update({alpha_id: "connected", beta_id: "connected"})
        expect(beta).to_have_attribute("data-state", "connected")
        page.get_by_role("button", name="Machines", exact=True).click()
        page.get_by_role("button", name="Connect Beta").click()
        expect(beta).to_have_attribute("aria-current", "true")
        self.assertEqual(self.backend.operations, [("connect", alpha_id)])
        beta.press("Shift+F10")
        menu.get_by_role("menuitem", name="Disconnect").click()
        expect(beta).to_have_attribute("data-state", "disconnected")
        expect(alpha).to_have_attribute("data-state", "connected")
        page.get_by_role("button", name="Machines", exact=True).click()
        delete = page.get_by_role("button", name="Delete Beta", exact=True)
        page.once("dialog", lambda dialog: dialog.dismiss())
        delete.click()
        expect(beta).to_be_visible()
        page.once("dialog", lambda dialog: dialog.accept())
        delete.click()
        expect(beta).to_have_count(0)

    def test_documentation_guide_navigation_renders_each_page(self):
        page = self.page
        page.get_by_role("button", name="Settings", exact=True).click()
        documentation = page.get_by_role("tab", name="Documentation")
        documentation.click()
        menu = page.get_by_role("navigation", name="Documentation contents")
        reader = page.get_by_role("region", name="Documentation reader")
        guides = (
            ("Getting started", "Sign in and add a machine"),
            ("Using RDPTerminal", "Resize the workspace"),
            ("Machine configuration and Wake-on-LAN", "Connection settings"),
            ("Controls", "Application listener"),
            ("Backup and restore", "Download a backup"),
            ("HTTPS, security and troubleshooting", "Certificate verification"),
        )
        expect(menu.get_by_role("link")).to_have_text([title for title, _ in guides])
        for title, section in (*guides, guides[1], guides[3], guides[1]):
            with self.subTest(guide=title):
                link = menu.get_by_role("link", name=title, exact=True)
                link.click()
                expect(reader.get_by_role("heading", level=1)).to_have_text(title)
                expect(reader.get_by_role("heading", name=section, exact=True)).to_be_visible()
                expect(link).to_have_attribute("aria-current", "page")

        reader.get_by_role("link", name="Availability monitoring", exact=True).click()
        expect(reader.get_by_role("heading", level=1)).to_have_text("Controls")
        expect(reader.get_by_role("heading", name="Machine availability")).to_be_focused()
        reader.get_by_role("link", name="Machine configuration and Wake-on-LAN", exact=True).click()
        expect(reader.get_by_role("heading", level=1)).to_have_text(guides[2][0])
        reader.get_by_role("link", name="NetAlertX setup", exact=True).click()
        expect(reader.get_by_role("heading", name="Connect NetAlertX")).to_be_focused()
        menu.get_by_role("link", name=guides[5][0], exact=True).click()
        reader.get_by_role("link", name="clipboard shortcuts", exact=True).click()
        expect(reader.get_by_role("heading", level=1)).to_have_text("Using RDPTerminal")
        expect(reader.get_by_role("heading", name="Display and clipboard")).to_be_focused()

        page.get_by_role("tab", name="Settings", exact=True).click()
        expect(page.get_by_role("group", name="Application listener")).to_be_visible()
        page.get_by_role("button", name="Documentation", exact=True).click()
        expect(documentation).to_have_attribute("aria-selected", "true")
        expect(reader.get_by_role("heading", level=1)).to_have_text("Using RDPTerminal")

    def test_browser_backup_dialog_download_cancel_restore_and_sign_in(self):
        page = self.page
        page.get_by_role("button", name="Settings", exact=True).click()
        page.get_by_label("Theme").select_option("light")
        page.get_by_role("button", name="Download backup").click()
        dialog = page.get_by_role("dialog", name="Download backup")
        dialog.get_by_label("Backup passphrase", exact=True).fill(PASSPHRASE)
        dialog.get_by_label("Confirm backup passphrase").fill("a different passphrase")
        dialog.get_by_role("button", name="Download backup").click()
        expect(dialog.get_by_role("alert")).to_contain_text("do not match")
        dialog.get_by_label("Backup passphrase", exact=True).fill(PASSPHRASE)
        dialog.get_by_label("Confirm backup passphrase").fill(PASSPHRASE)
        with page.expect_download() as download:
            dialog.get_by_role("button", name="Download backup").click()
        file = download.value.path()
        self.assertTrue(download.value.suggested_filename.endswith(".rdpbackup"))
        expect(page.get_by_label("Theme")).to_have_value("light")
        self.assertEqual(self.storage.get_setting("theme", "dark"), "dark")
        self.storage.save_website({"name": "Added after backup", "url": "https://example.test"}, None)
        self.storage.set_setting("admin_password", password_hash(SOURCE_ADMIN))
        page.get_by_role("button", name="Restore backup").click()
        dialog = page.get_by_role("dialog", name="Restore backup")
        dialog.get_by_label("Backup file").set_input_files(file)
        dialog.get_by_role("button", name="Cancel").click()
        self.assertEqual(len(self.storage.inventory()["websites"]), 1)
        page.get_by_role("button", name="Restore backup").click()
        dialog.get_by_label("Backup file").set_input_files(file)
        dialog.get_by_label("Backup passphrase", exact=True).fill(PASSPHRASE)
        dialog.get_by_label("Current administrator password").fill(SOURCE_ADMIN)
        dialog.get_by_role("checkbox", name="I confirm complete configuration replacement.").check()
        dialog.get_by_role("button", name="Restore backup").click()
        success = page.get_by_role("dialog", name="Configuration restored")
        expect(success.get_by_role("link", name="Sign in")).to_be_focused()
        success.get_by_role("link", name="Sign in").click()
        page.get_by_label("Password", exact=True).fill(ADMIN)
        page.get_by_role("button", name="Sign in").click()
        expect(page.locator("#targets .row").first).to_have_text("alpha")
        self.assertEqual(self.storage.inventory()["websites"], [])

    def test_double_click_replaces_only_the_selected_owner_and_single_click_reattaches(self):
        daemon = GuacdFixture()
        self.start_server(daemon)
        sessions = self.application.sessions = RdpSessions(self.storage, daemon.server_address)
        self.addCleanup(sessions.close)
        page = self.page
        alpha, beta = (page.locator("#targets .row").filter(has_text=name) for name in ("alpha", "Beta"))
        requests = []
        page.on("request", lambda request: requests.append(request.url)
                if request.url.endswith(("/connect", "/reconnect", "/disconnect")) else None)
        alpha.dblclick()
        expect(alpha).to_have_attribute("data-state", "connected")
        expect(page.locator(".remote-display")).to_be_visible()
        original = next(iter(daemon.owners))
        beta.dblclick()
        expect(beta).to_have_attribute("data-state", "connected")
        other = next(owner for owner in daemon.owners if owner != original)
        alpha.click()
        expect(page.locator(".remote-display")).to_be_visible()
        wait_for(lambda: daemon.viewers.get(original) and not daemon.viewers.get(other))
        viewers = tuple(daemon.viewers[original])
        display = page.locator(".remote-display").element_handle()
        page.get_by_role("button", name="Documentation", exact=True).click()
        page.get_by_role("link", name="Using RDPTerminal", exact=True).click()
        reader = page.get_by_role("region", name="Documentation reader")
        expect(reader.get_by_role("heading", level=1)).to_have_text("Using RDPTerminal")
        reader.get_by_role("link", name="Availability monitoring", exact=True).click()
        expect(reader.get_by_role("heading", level=1)).to_have_text("Controls")
        page.get_by_role("button", name="Close drawer").click()
        self.assertTrue(display.evaluate("node => node === document.querySelector('.remote-display')"))
        expect(alpha).to_have_attribute("data-state", "connected")
        self.assertEqual(set(daemon.owners), {original, other})
        self.assertEqual(tuple(daemon.viewers[original]), viewers)
        self.assertEqual(len(requests), 2)

        daemon.frames_allowed.clear()
        try:
            alpha.dblclick()
            expect(alpha).to_have_attribute("data-state", "connecting")
            expect(page.locator("#rdp-state")).to_have_text("Establishing connection...")
            alpha.dblclick()
            wait_for(lambda: original not in daemon.owners and len(daemon.owners) == 2)
            replacement = next(owner for owner in daemon.owners if owner != other)
            self.assertEqual(len(requests), 3)
            self.assertTrue(requests[-1].endswith("/reconnect"))
            self.assertFalse(daemon.viewers.get(original))
        finally:
            daemon.frames_allowed.set()
        expect(alpha).to_have_attribute("data-state", "connected")
        expect(beta).to_have_attribute("data-state", "connected")
        expect(page.locator(".remote-display")).to_be_visible()
        page.reload()
        expect(page.locator(".remote-display")).to_be_visible()
        self.assertEqual(set(daemon.owners), {replacement, other})
        self.assertEqual(len(requests), 3)

    def test_machine_monitoring_columns_follow_saved_configuration(self):
        page = self.page
        for index, (ping, netalertx) in enumerate(((False, False), (True, False), (False, True), (True, True))):
            self.storage.save_target({"name": f"Monitor {index}", "host": "127.0.0.1", "username": "operator",
                                      "monitor_ping": ping, "monitor_netalertx": netalertx}, None)
        page.reload()
        page.get_by_role("button", name="Machines", exact=True).click()
        table = page.locator("#manage-targets")
        for index, markers in enumerate((["—", "—"], ["✓", "—"], ["—", "✓"], ["✓", "✓"])):
            row = table.get_by_role("row").filter(has_text=f"Monitor {index}")
            expect(row.locator(".monitoring-config")).to_have_text(markers)
        row = table.get_by_role("row").filter(has_text="Monitor 0")
        row.get_by_role("button", name="Monitor 0", exact=True).click()
        page.get_by_role("checkbox", name="Ping", exact=True).check()
        page.get_by_role("button", name="Save target").click()
        expect(row.locator(".monitoring-config")).to_have_text(["✓", "—"])

    def test_navigator_resize_and_real_browser_tunnel_against_fixture(self):
        daemon = GuacdFixture(dynamic_resize=True)
        self.start_server(daemon)
        self.application.sessions = RdpSessions(self.storage, daemon.server_address)
        self.addCleanup(self.application.sessions.close)
        page = self.page
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(error))
        sockets, frames = [], []

        def record_socket(socket):
            sockets.append(socket)
            socket.on("framesent", lambda frame: frames.append(frame))

        page.on("websocket", record_socket)
        self.storage.save_website({"name": "Firewall", "url": self.site + "/blocked"}, None)
        alpha = page.locator("#targets .row").filter(has_text="alpha")
        alpha.dblclick()
        expect(alpha).to_have_attribute("data-state", "connected")
        canvas = page.locator("#rdp-surface canvas").first
        expect(canvas).to_be_attached()
        expect(page.locator(".remote-display")).to_be_visible()
        self.assertEqual(canvas.evaluate("canvas => [...canvas.getContext('2d').getImageData(0, 0, 1, 1).data]"),
                         [255, 0, 0, 255])
        owner = next(iter(daemon.owners))
        wait_for(lambda: sum(event == ("sync", "2") for _, event in daemon.history) >= 2)
        display = page.locator(".remote-display").element_handle()
        with page.expect_popup() as popup:
            page.get_by_role("link", name="Firewall").press("Enter")
        expect(popup.value).to_have_url(self.site + "/blocked")
        popup.value.close()
        expect(alpha).to_have_attribute("aria-current", "true")
        self.assertTrue(display.evaluate("node => node === document.querySelector('.remote-display')"))
        self.assertEqual(set(daemon.owners), {owner})
        self.expect_native_geometry(page, 1130, 714)
        grip = page.get_by_role("separator", name="Resize navigator")
        expect(grip).to_have_attribute("aria-valuenow", "144")
        grip.focus()
        page.keyboard.press("ArrowRight")
        expect(grip).to_have_attribute("aria-valuenow", "152")
        bounds = grip.bounding_box()
        page.mouse.move(bounds["x"] + 2, 350)
        page.mouse.down()
        sizes_before_drag = sum(command[0] == "size" for _, command in daemon.history)
        page.mouse.move(bounds["x"] + 102, 355, steps=6)
        expect(page.locator("#desktop")).to_have_attribute("inert", "")
        expect(grip).to_have_attribute("aria-valuenow", "252")
        self.assertEqual(sum(command[0] == "size" for _, command in daemon.history), sizes_before_drag)
        page.mouse.up()
        expect(page.locator("#desktop")).not_to_have_attribute("inert", "")
        wait_for(lambda: (owner, ("size", "1022", "714")) in daemon.history)
        sizes = [command for _, command in daemon.history if command[0] == "size"]
        self.assertEqual(sizes[:2], [("size", "1130", "714", "96"), ("size", "1024", "768", "96")])
        self.assertEqual(sizes[sizes_before_drag:], [("size", "1022", "714")])
        self.expect_native_geometry(page, 1022, 714)
        page.mouse.click(555, 243)
        wait_for(lambda: (owner, ("mouse", "300", "240", "1")) in daemon.history)
        page.keyboard.press("a")
        wait_for(lambda: (owner, ("key", "97", "0")) in daemon.history)

        def geometry():
            return page.evaluate("""() => {
                const nodes = ['#desktop', '#rdp-surface', '.remote-display', '.remote-display > div']
                    .map(selector => document.querySelector(selector));
                return {
                    bounds: nodes.map(node => node.getBoundingClientRect().toJSON()),
                    scroll: nodes.map(node => [node.scrollLeft, node.scrollTop]),
                    viewport: workspaceDimensions(),
                    scale: remoteViewer.client.getDisplay().getScale(),
                };
            }""")

        def size_frames():
            return [frame for frame in frames if frame.startswith("4.size,")]

        def input_frames():
            return [frame for frame in frames if frame.startswith(("3.key,", "5.mouse,"))]

        drawer = page.locator("#configuration")
        machines = page.get_by_role("button", name="Machines", exact=True)
        before = geometry()
        sizes = size_frames()
        resize_history = daemon.resize_history[:]

        def expect_overlay(mode):
            expect(drawer).to_have_attribute("data-mode", mode)
            # Let any unintended viewer resize pass the 350 ms debounce.
            page.wait_for_timeout(425)
            self.assertEqual(geometry(), before)
            self.assertEqual(size_frames(), sizes)
            self.assertEqual(daemon.resize_history, resize_history)
            self.assertTrue(display.evaluate("node => node === document.querySelector('.remote-display')"))
            self.assertEqual(len(sockets), 1)
            self.assertFalse(sockets[0].is_closed())
            self.assertEqual(set(daemon.owners), {owner})
            expect(alpha).to_have_attribute("data-state", "connected")
            if mode == "closed":
                expect(drawer).to_be_hidden()
                return
            box = drawer.bounding_box()
            desktop, _, _, rendered = before["bounds"]
            self.assertEqual((box["x"], box["width"]), (desktop["x"], desktop["width"]))
            self.assertEqual(box["y"] + box["height"], desktop["bottom"])
            self.assertLess(box["y"], rendered["bottom"])
            self.assertGreater(box["y"] + box["height"], rendered["top"])
            self.assertTrue(page.get_by_role("button", name="Log out").evaluate("""node => {
                const {x, y, width, height} = node.getBoundingClientRect();
                return node.contains(document.elementFromPoint(x + width / 2, y + height / 2));
            }"""))

        machines.click()
        expect(page.get_by_role("tab", name="Machines")).to_be_focused()
        expect_overlay("normal")
        table_grip = page.get_by_role("separator", name="Resize Machines table")
        table_grip.press("Home")
        expect(table_grip).to_have_attribute("aria-valuenow", "44")
        table_grip.press("End")
        expect_overlay("normal")

        # Pointer and keyboard input in the covered area stays local.
        click = [555, drawer.bounding_box()["y"] + 16]
        self.assertTrue(page.evaluate("([x, y]) => drawer.contains(document.elementFromPoint(x, y))", click))
        inputs = input_frames()
        page.mouse.click(*click)
        page.mouse.wheel(0, 50)
        page.keyboard.press("b")
        expect_overlay("normal")
        self.assertEqual(input_frames(), inputs)
        page.mouse.click(555, 243)
        page.keyboard.press("c")
        wait_for(lambda: (owner, ("key", "99", "1")) in daemon.history)
        expect(page.locator(".remote-display")).to_be_focused()

        drawer_grip = page.get_by_role("separator", name="Resize configuration drawer")
        bounds = drawer_grip.bounding_box()
        x, y = bounds["x"] + bounds["width"] / 2, bounds["y"] + 3
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x, y - 56, steps=5)
        expect(drawer_grip).to_have_attribute("aria-valuenow", "376")
        expect(drawer_grip).to_be_focused()
        expect_overlay("normal")
        page.mouse.up()
        expect_overlay("normal")
        page.get_by_role("button", name="Maximize drawer").click()
        expect_overlay("maximized")
        rect = before["bounds"][0]
        self.assertEqual(drawer.bounding_box(), {axis: rect[axis] for axis in ("x", "y", "width", "height")})

        # Real viewport changes still resize the owner even behind the maximized drawer.
        page.set_viewport_size({"width": 1200, "height": 680})
        self.expect_native_geometry(page, 942, 674)
        self.assertEqual(daemon.resize_history[len(resize_history):], [(owner, True, ("size", "942", "674"))])
        self.assertEqual(len(size_frames()), len(sizes) + 1)
        before, sizes, resize_history = geometry(), size_frames(), daemon.resize_history[:]
        expect_overlay("maximized")

        page.get_by_role("button", name="Restore drawer").click()
        expect(drawer_grip).to_have_attribute("aria-valuenow", "376")
        expect_overlay("normal")
        page.get_by_role("button", name="Minimize drawer").click()
        expect_overlay("minimized")
        page.get_by_role("button", name="Restore drawer").click()
        expect(drawer_grip).to_have_attribute("aria-valuenow", "376")
        expect_overlay("normal")
        page.get_by_role("button", name="Close drawer").click()
        expect(machines).to_be_focused()
        expect_overlay("closed")
        page.reload()
        expect(grip).to_have_attribute("aria-valuenow", "252")
        expect(canvas).to_be_attached()
        wait_for(lambda: sum(event == ("sync", "2") for _, event in daemon.history) >= 3)
        self.assertEqual(set(daemon.owners), {owner})
        page.set_viewport_size({"width": 500, "height": 720})
        expect(grip).to_have_attribute("aria-valuenow", "225")
        page.set_viewport_size({"width": 1280, "height": 720})
        expect(grip).to_have_attribute("aria-valuenow", "252")
        page.evaluate("localStorage.setItem('rdpterminal.navigator-width', 'bogus')")
        page.reload()
        expect(grip).to_have_attribute("aria-valuenow", "144")
        self.assertEqual(set(daemon.owners), {owner})
        self.assertEqual(page_errors, [])

    def test_first_desktop_frame_is_presented_on_attach_and_target_switch(self):
        # The daemon sends a single desktop snapshot to each viewer.
        daemon = GuacdFixture()
        self.start_server(daemon)
        self.application.sessions = RdpSessions(self.storage, daemon.server_address)
        self.addCleanup(self.application.sessions.close)
        page = self.page
        # Hold the first snapshot decode after the viewer receives its sync.
        page.evaluate("""() => {
            const decode = ImageDecoder.prototype.decode;
            const gate = new Promise(resolve => { window.releaseSnapshot = resolve; });
            ImageDecoder.prototype.decode = async function (...args) {
                ImageDecoder.prototype.decode = decode;
                window.snapshotPending = true;
                await gate;
                return decode.apply(this, args);
            };
        }""")
        alpha = page.locator("#targets .row").filter(has_text="alpha")
        alpha.dblclick()
        page.wait_for_function("() => window.snapshotPending === true", timeout=5000)
        # Give the 350 ms resize debounce and the owner loop time to run.
        page.wait_for_timeout(950)
        self.assertEqual(daemon.resize_history, [])
        page.evaluate("window.releaseSnapshot()")

        def expect_snapshot(target):
            expect(target).to_have_attribute("aria-current", "true")
            self.expect_native_geometry(page, 800, 600)
            display = page.locator(f'#rdp-surface[data-target-id="{target.get_attribute("data-id")}"] .remote-display > div')
            expect(display).to_be_visible()
            rect = display.bounding_box()
            pixel = page.screenshot(clip={"x": rect["x"], "y": rect["y"], "width": 1, "height": 1})
            self.assertEqual(page.evaluate("""async png => {
                const image = new Image();
                image.src = 'data:image/png;base64,' + png;
                await image.decode();
                const canvas = document.createElement('canvas');
                const context = canvas.getContext('2d');
                context.drawImage(image, 0, 0);
                return [...context.getImageData(0, 0, 1, 1).data];
            }""", b64encode(pixel).decode()), [255, 0, 0, 255])

        expect_snapshot(alpha)
        beta = page.locator("#targets .row").filter(has_text="Beta")
        beta.dblclick()
        expect_snapshot(beta)
        owners = set(daemon.owners)
        net = MockNetAlertX()
        self.addCleanup(net.close)
        net.delay = Event()
        self.addCleanup(net.delay.set)
        zulu = page.locator("#targets .row").filter(has_text="Zulu")
        with self.application.availability.change():
            self.storage.save_target({"name": "Zulu", "host": IP, "username": "operator",
                                      "mac_address": MAC, "monitor_netalertx": True}, int(zulu.get_attribute("data-id")))
            self.storage.save_preferences({"netalertx_url": net.url, "netalertx_token": TOKEN})
        wait_for(lambda: net.requests)
        try:
            for target in (alpha, beta, alpha):
                target.click()
                expect_snapshot(target)
        finally:
            net.delay.set()
        expect(zulu).to_have_attribute("data-availability", "online")
        page.reload()
        expect_snapshot(alpha)
        self.assertEqual(set(daemon.owners), owners)
        self.assertEqual(sum(event == ("owner",) for _, event in daemon.history), 2)

    def test_fullscreen_switch_resize_input_and_exit_preserve_owners(self):
        daemon = GuacdFixture(dynamic_resize=True, clipboard_delay=.15)
        self.start_server(daemon)
        self.application.sessions = RdpSessions(self.storage, daemon.server_address)
        page = self.page
        alpha = page.locator("#targets .row").filter(has_text="alpha")
        beta = page.locator("#targets .row").filter(has_text="Beta")
        beta.dblclick()
        expect(beta).to_have_attribute("data-state", "connected")
        self.expect_native_geometry(page, 1130, 714)
        beta_owner = next(iter(daemon.owners))
        alpha.dblclick()
        expect(alpha).to_have_attribute("data-state", "connected")
        self.expect_native_geometry(page, 1130, 714)
        owners = set(daemon.owners)
        self.assertEqual(len(owners), 2)
        page.get_by_role("button", name="Machines", exact=True).click()
        page.get_by_role("button", name="Maximize drawer").click()
        drawer = page.locator("#configuration")
        desktop = page.locator("#desktop")
        page.context.grant_permissions(["clipboard-read", "clipboard-write"])
        page.evaluate("navigator.clipboard.writeText('Full Screen fixture paste')")

        beta.press("Shift+F10")
        screen = page.get_by_role("menuitem", name="Full Screen")
        expect(screen).to_be_enabled()
        screen.click()
        page.wait_for_function("() => document.fullscreenElement?.id === 'desktop'")
        expect(drawer).to_be_hidden()
        expect(page.locator("#navigator")).to_be_hidden()
        expect(page.locator("#rdp-surface")).to_have_attribute("data-target-id", beta.get_attribute("data-id"))
        expect(page.locator(".remote-display")).to_be_visible()
        size = page.evaluate("workspaceDimensions()")
        width, height = size["width"] & ~1, size["height"]
        self.assertNotEqual((width, height), (1130, 714))
        self.expect_native_geometry(page, width, height)
        self.assertIn((beta_owner, True, ("size", str(width), str(height))), daemon.resize_history)
        display = page.locator(".remote-display")
        expect(display).to_be_focused()
        desktop.click(position={"x": 4, "y": 6})
        page.keyboard.press("a")
        page.keyboard.press("Control+v")
        wait_for(lambda: daemon.pastes == [(beta_owner, b"Full Screen fixture paste")])
        self.assertIn((beta_owner, ("key", "97", "1")), daemon.history)
        self.assertIn((beta_owner, ("mouse", "4", "6", "1")), daemon.history)

        # Headless input does not exercise browser chrome shortcuts. Exit via the native API.
        page.evaluate("document.exitFullscreen()")
        page.wait_for_function("() => document.fullscreenElement === null")
        expect(drawer).to_have_attribute("data-mode", "maximized")
        expect(drawer).to_be_visible()
        expect(beta).to_be_focused()
        self.expect_native_geometry(page, 1130, 714)
        self.assertIn((beta_owner, True, ("size", "1130", "714")), daemon.resize_history)
        self.assertEqual(set(daemon.owners), owners)
        self.assertEqual(sum(event == ("owner",) for _, event in daemon.history), 2)

        desktop.evaluate("node => { node.requestFullscreen = () => Promise.reject(new Error('fixture denial')); }")
        alpha.press("Shift+F10")
        screen.click()
        expect(page.get_by_role("status").filter(has_text="The browser could not enter Full Screen.")).to_be_visible()
        expect(beta).to_have_attribute("aria-current", "true")
        expect(drawer).to_be_visible()
        self.assertEqual(set(daemon.owners), owners)

    def test_availability_updates_and_retrieve_mac_preserve_the_attached_desktop(self):
        daemon = GuacdFixture()
        self.start_server(daemon)
        self.application.sessions = RdpSessions(self.storage, daemon.server_address)
        self.addCleanup(self.application.sessions.close)
        net = MockNetAlertX()
        self.addCleanup(net.close)
        ids = {record["name"]: record["id"] for record in self.storage.inventory()["targets"]}
        with self.application.availability.change():
            for name, mac in (("alpha", OTHER_MAC), ("Beta", OTHER_MAC), ("Zulu", MAC)):
                self.storage.save_target({
                    "name": name, "host": IP, "username": "op", "mac_address": mac, "monitor_netalertx": True,
                }, ids[name])
        page = self.page
        tunnels = []
        page.on("websocket", lambda stream: tunnels.append(stream.url))
        alpha = page.locator("#targets .row").filter(has_text="alpha")
        beta = page.locator("#targets .row").filter(has_text="Beta")
        zulu = page.locator("#targets .row").filter(has_text="Zulu")
        expect(beta).to_have_attribute("data-availability", "unknown")
        alpha.dblclick()
        expect(alpha).to_have_attribute("data-availability", "connected")
        display = page.locator(".remote-display")
        expect(display).to_be_visible()
        original = display.element_handle()
        original_beta = beta.element_handle()
        initial_owner = next(iter(daemon.owners))

        page.get_by_role("button", name="Machines", exact=True).click()
        page.get_by_role("tab", name="Settings").click()
        settings = page.locator("#settings")
        endpoint = settings.get_by_label("NetAlertX API base URL")
        endpoint.fill(net.url)
        expect(settings.get_by_text("HTTP sends the bearer token unencrypted.", exact=False)).to_be_visible()
        token = settings.get_by_label("NetAlertX bearer token")
        token.fill(TOKEN)
        settings.get_by_role("button", name="Test Connection").click()
        expect(settings.get_by_role("status")).to_have_text("Connected. 2 devices returned.")
        self.assertIsNone(self.storage.get_setting("netalertx_url"))
        net.delay = Event()
        self.addCleanup(net.delay.set)
        settings.get_by_role("button", name="Save settings").click()
        expect(token).to_have_value("")
        expect(settings.get_by_text("A token is stored.", exact=False)).to_be_visible()
        bind_address = settings.get_by_label("Bind address")
        bind_address.focus()
        net.delay.set()
        expect(beta).to_have_attribute("data-availability", "offline")
        expect(zulu).to_have_attribute("data-availability", "online")
        expect(alpha).to_have_attribute("data-availability", "connected")
        self.assertIn("NetAlertX offline", alpha.get_attribute("aria-label"))
        self.assertIn("Last observation", beta.get_attribute("title"))
        expect(bind_address).to_be_focused()
        expect(alpha).to_have_attribute("aria-current", "true")
        self.assertTrue(original_beta.evaluate("node => node.isConnected"))

        page.get_by_role("tab", name="Machines", exact=True).click()
        page.locator("#manage-targets").get_by_role("button", name="Beta", exact=True).click()
        editor = page.locator("#target-form")
        mac = editor.get_by_label("MAC address (optional)")
        retrieve = editor.get_by_role("button", name="Retrieve MAC")
        page.once("dialog", lambda dialog: dialog.dismiss())
        retrieve.click()
        expect(editor.get_by_role("status")).to_contain_text(f"Proposed MAC {MAC}")
        expect(mac).to_have_value(OTHER_MAC)
        page.once("dialog", lambda dialog: dialog.accept())
        retrieve.click()
        expect(mac).to_have_value(MAC)
        self.assertEqual(self.storage.connection_target(ids["Beta"])["mac_address"], OTHER_MAC)
        self.assertTrue(original.evaluate("node => node === document.querySelector('.remote-display')"))
        self.assertEqual(set(daemon.owners), {initial_owner})
        self.assertEqual(len(tunnels), 1)

    def test_clipboard_payloads_and_failed_reads_across_connected_desktops(self):
        daemon = GuacdFixture(clipboard_delay=.15)
        self.start_server(daemon)
        self.application.sessions = RdpSessions(self.storage, daemon.server_address)
        self.addCleanup(self.application.sessions.close)
        page = self.page
        page.set_default_timeout(7000)
        page.context.grant_permissions(["clipboard-read", "clipboard-write"])
        display = page.locator(".remote-display")
        alpha = page.locator("#targets .row").filter(has_text="alpha")
        beta = page.locator("#targets .row").filter(has_text="Beta")

        def focus(target, connect=False):
            (target.dblclick if connect else target.click)()
            target_id = target.get_attribute("data-id")
            expect(page.locator(f'#rdp-surface[data-target-id="{target_id}"] .remote-display')).to_be_visible()
            display.focus()

        focus(alpha, connect=True)
        alpha_owner = next(iter(daemon.owners))
        # Use the browser's real paste event, with enough Unicode text for multiple blobs.
        local = "🙂 Café\n東京\n" * 1400
        page.evaluate("text => navigator.clipboard.writeText(text)", local)
        page.keyboard.press("Control+v")
        wait_for(lambda: daemon.pastes)
        self.assertEqual(daemon.pastes, [(alpha_owner, local.encode())])

        remote = "Ω copied in Windows 🙂\nsecond line"
        with daemon.lock:
            daemon.clipboard[alpha_owner] = (remote.encode(), 0)
        page.keyboard.press("Control+c")
        self.assertTrue(page.evaluate("""async text => {
            const deadline = performance.now() + 5000;
            while (performance.now() < deadline) {
                if (await navigator.clipboard.readText() === text) return true;
                await new Promise(resolve => setTimeout(resolve, 25));
            }
            return false;
        }""", remote), "Windows copy did not update the browser clipboard.")

        # A denied read and a read with no plain text must send neither a
        # clipboard stream nor the paste keystroke.
        page.evaluate("""() => {
            window.originalReadText = navigator.clipboard.readText.bind(navigator.clipboard);
            navigator.clipboard.readText = () => Promise.reject(new DOMException("Fixture", "NotAllowedError"));
        }""")
        with page.expect_console_message(predicate=lambda msg: "could not read" in msg.text):
            page.keyboard.press("Control+Shift+v")
        page.evaluate('() => { navigator.clipboard.readText = async () => ""; }')
        with page.expect_console_message(predicate=lambda msg: "nonempty plain text" in msg.text):
            page.keyboard.press("Control+Shift+v")
        self.assertEqual(daemon.clipboard[alpha_owner][0], remote.encode())
        self.assertEqual(len(daemon.pastes), 1)
        self.assertEqual(sum(event[0] == "clipboard" for _, event in daemon.history), 1)

        # A read already in progress when switching must stay with its original viewer.
        page.evaluate("""() => {
            navigator.clipboard.readText = () =>
                new Promise(resolve => { window.completeClipboardRead = resolve; });
        }""")
        page.keyboard.press("Control+Shift+v")
        page.wait_for_function("typeof window.completeClipboardRead === 'function'")
        focus(beta, connect=True)
        beta_owner = next(owner for owner in daemon.owners if owner != alpha_owner)
        page.evaluate("""() => {
            window.completeClipboardRead("stale read");
            navigator.clipboard.readText = window.originalReadText;
        }""")
        page.keyboard.press("Control+v")
        wait_for(lambda: len(daemon.pastes) == 2)
        self.assertEqual(daemon.pastes[-1], (beta_owner, remote.encode()))
        focus(alpha)
        page.keyboard.press("Control+v")
        wait_for(lambda: len(daemon.pastes) == 3)
        self.assertEqual(daemon.pastes[-1], (alpha_owner, remote.encode()))
        self.assertEqual(sum(event[0] == "clipboard" for _, event in daemon.history), 3)
        self.assertEqual(set(daemon.owners), {alpha_owner, beta_owner})

    def expect_native_geometry(self, page, width, height):
        page.wait_for_function("""([width, height]) => {
            const display = remoteViewer?.client.getDisplay();
            return display?.getWidth() === width && display.getHeight() === height
                && Math.abs(display.getScale() * devicePixelRatio - 1) < 0.0001;
        }""", arg=[width, height], timeout=7000)
        rect = page.locator(".remote-display > div").bounding_box()
        dpr = page.evaluate("devicePixelRatio")
        for axis, size in (("width", width), ("height", height)):
            self.assertAlmostEqual(rect[axis] * dpr, size, delta=.05)
        for axis in ("x", "y"):
            pixel = rect[axis] * dpr
            self.assertAlmostEqual(pixel, round(pixel), delta=.05)

    def test_hidpi_initial_geometry_dpr_change_hidden_surface_and_takeover(self):
        daemon = GuacdFixture(dynamic_resize=True)
        self.start_server(daemon)
        self.application.sessions = RdpSessions(self.storage, daemon.server_address)
        page = self.browser.new_page(viewport={"width": 1000, "height": 700}, device_scale_factor=1.5)
        self.addCleanup(page.close)
        page.goto(self.base)
        page.get_by_label("Password", exact=True).fill(ADMIN)
        page.get_by_role("button", name="Sign in").click()
        page.locator("#targets .row").filter(has_text="alpha").dblclick()
        self.expect_native_geometry(page, 1274, 1040)
        owner = next(iter(daemon.owners))
        self.assertIn((owner, ("size", "1274", "1040", "144")), daemon.history)
        page.mouse.click(309, 125)
        wait_for(lambda: (owner, ("mouse", "242", "182", "1")) in daemon.history)

        # Change only DPR with the same CSS viewport, as when moving between monitors.
        cdp = page.context.new_cdp_session(page)
        cdp.send("Emulation.setDeviceMetricsOverride", {
            "width": 1000, "height": 700, "deviceScaleFactor": 1.25, "mobile": False,
        })
        self.expect_native_geometry(page, 1062, 867)
        page.mouse.click(349, 149)
        wait_for(lambda: (owner, ("mouse", "252", "182", "1")) in daemon.history)

        surface = page.locator("#rdp-surface")
        previous = list(daemon.resize_history)
        surface.evaluate("node => node.style.display = 'none'")
        cdp.send("Emulation.setDeviceMetricsOverride", {
            "width": 1050, "height": 700, "deviceScaleFactor": 1.25, "mobile": False,
        })
        page.wait_for_timeout(950)
        self.assertEqual(daemon.resize_history, previous)
        surface.evaluate("node => node.style.display = ''")
        self.expect_native_geometry(page, 1124, 867)

        # A different browser workspace takes over the same owner with its original DPI.
        self.page.set_viewport_size({"width": 1100, "height": 800})
        self.page.locator("#targets .row").filter(has_text="alpha").click()
        self.expect_native_geometry(self.page, 950, 794)
        expect(page.locator(".remote-display")).to_have_count(0)
        self.assertEqual(daemon.resize_history[-1], (owner, True, ("size", "950", "794")))
        self.assertEqual(sum(event == ("owner",) for _, event in daemon.history), 1)
        self.assertEqual(set(daemon.owners), {owner})


if __name__ == "__main__":
    unittest.main()
