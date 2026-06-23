#!/usr/bin/env python3
"""
WinGo Browser Automation — Playwright headless Chromium.

Flask is multi-threaded; Playwright's sync_api is single-thread-bound.
Solution: all browser work runs on ONE dedicated BrowserThread via a Queue.
Flask routes call BrowserSession methods which submit tasks and block for results.
"""

import os
import time
import queue
import logging
import threading
from playwright.sync_api import sync_playwright

log = logging.getLogger(__name__)

GAME_URL  = "https://dkwin9.com/#/saasLottery/WinGo?gameCode=WinGo_1M&lottery=WinGo"
LOGIN_URL = "https://dkwin9.com/#/login"
HOME_URL  = "https://dkwin9.com"

# Nix-managed system Chromium (no missing shared-lib issues)
_CHROMIUM_PATH = "/nix/store/qa9cnw4v5xkxyip6mb9kxqfq1z4x2dx1-chromium-138.0.7204.100/bin/chromium"
if not os.path.isfile(_CHROMIUM_PATH):
    import shutil
    _CHROMIUM_PATH = shutil.which("chromium") or shutil.which("chromium-browser")

_CHROMIUM_ARGS = [
    "--no-sandbox", "--disable-setuid-sandbox",
    "--disable-dev-shm-usage", "--disable-gpu",
    "--disable-software-rasterizer",
    "--disable-blink-features=AutomationControlled",
]

# ── selectors ──────────────────────────────────────────────────────────────────

# dkwin9.com — confirmed selectors from live page inspection
SEL_USERNAME = [
    'input[name="userNumber"]',                        # phone login tab
    'input[placeholder="Please enter the phone number"]',
    'input[name="userEmail"]',                         # email login tab fallback
    'input[placeholder*="phone" i]',
    'input[placeholder*="email" i]',
    'input[type="text"]',
]
SEL_PASSWORD = [
    'input[type="password"]',
    'input[placeholder="Password"]',
    'input[placeholder*="pass" i]',
]
SEL_LOGIN_BTN = [
    'button:has-text("Log in")',
    'button:has-text("Login")',
    'button[type="submit"]',
    '.login-btn', '.submit-btn',
]
# dkwin9.com shows a dialog on first load with "Cancel" / "Contact customer service"
SEL_DISCLAIMER = [
    'button:has-text("Cancel")',                       # initial site dialog
    'button:has-text("Confirm")',
    'button:has-text("I Agree")', 'button:has-text("Agree")',
    'button:has-text("Accept")',  'button:has-text("OK")',
    'button:has-text("确认")',
    '.confirm-btn', '.agree-btn', '.popup-confirm', '.modal-confirm',
    '.van-dialog__confirm', '.van-button--danger',
    '.dialogBtn',
]
SEL_AMOUNT_INPUT = [
    'input[placeholder*="amount" i]', 'input[placeholder*="Amount" i]',
    '.bet-input input', '.amount-input input',
    'input[type="number"]', '.van-field__control',
]
SEL_BET_CONFIRM = [
    'button:has-text("Confirm")', 'button:has-text("Place Bet")',
    'button:has-text("Bet")', 'button:has-text("OK")',
    '.bet-confirm', '.confirm-bet', '.van-dialog__confirm', '.submit-btn',
]
SEL_BALANCE = [
    '.balance', '.wallet-balance', '[class*="balance"]',
    '[class*="wallet"]', '.user-money', '.user-balance',
]

# ── helpers ────────────────────────────────────────────────────────────────────

def _try_click(page, selectors, timeout=3000):
    for sel in selectors:
        try:
            el = page.locator(sel).first
            el.wait_for(state="visible", timeout=timeout)
            el.click()
            return True
        except Exception:
            pass
    return False

def _try_fill(page, selectors, value, timeout=5000):
    for sel in selectors:
        try:
            el = page.locator(sel).first
            el.wait_for(state="attached", timeout=timeout)
            # force=True bypasses overlay/pointer-events blocking
            el.fill(str(value), force=True, timeout=timeout)
            # trigger Vue reactivity
            el.dispatch_event("input")
            el.dispatch_event("change")
            return True
        except Exception as ex:
            log.debug(f"_try_fill {sel!r} failed: {ex}")
    return False

def _try_text(page, selectors, timeout=2000):
    for sel in selectors:
        try:
            el = page.locator(sel).first
            el.wait_for(state="visible", timeout=timeout)
            return el.inner_text().strip()
        except Exception:
            pass
    return None

def _dismiss_popups(page, attempts=3):
    for _ in range(attempts):
        dismissed = False
        # First, close ALL dialogBtn elements (catches icon-only close buttons)
        try:
            btns = page.locator('.dialogBtn').all()
            for btn in btns:
                try:
                    if btn.is_visible():
                        btn.click(timeout=1500)
                        time.sleep(0.4)
                        dismissed = True
                except Exception:
                    pass
        except Exception:
            pass
        # Then try named selectors
        for sel in SEL_DISCLAIMER:
            try:
                els = page.locator(sel)
                if els.count() > 0 and els.first.is_visible():
                    els.first.click(timeout=2000)
                    log.info(f"Dismissed popup via: {sel}")
                    time.sleep(0.6)
                    dismissed = True
                    break
            except Exception:
                pass
        if not dismissed:
            break

# ── dedicated browser thread ───────────────────────────────────────────────────

class _BrowserThread(threading.Thread):
    """
    Single background thread that owns the Playwright context.
    All browser operations are sent as callables via self._q and
    results/exceptions are returned via per-call result queues.
    """

    def __init__(self):
        super().__init__(daemon=True, name="BrowserThread")
        self._q = queue.Queue()
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._logged_in = False
        self._username = None
        self.start()

    # ── internal run loop ──────────────────────────────────────────────────────

    def run(self):
        while True:
            try:
                func, result_q = self._q.get()
                if func is None:          # shutdown signal
                    self._cleanup()
                    result_q.put(("ok", None))
                    break
                try:
                    val = func()
                    result_q.put(("ok", val))
                except Exception as e:
                    log.error(f"BrowserThread task error: {e}")
                    result_q.put(("err", e))
            except Exception as e:
                log.error(f"BrowserThread loop error: {e}")

    def _submit(self, func, timeout=60):
        """Submit a callable to the browser thread and return its result (blocking)."""
        rq = queue.Queue()
        self._q.put((func, rq))
        kind, val = rq.get(timeout=timeout)
        if kind == "err":
            raise val
        return val

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def _ensure_browser(self):
        if self._browser and self._browser.is_connected():
            return
        log.info("Launching browser...")
        self._pw = sync_playwright().start()
        launch_kw = dict(headless=True, args=_CHROMIUM_ARGS)
        if _CHROMIUM_PATH and os.path.isfile(_CHROMIUM_PATH):
            launch_kw["executable_path"] = _CHROMIUM_PATH
            log.info(f"Using system Chromium: {_CHROMIUM_PATH}")
        self._browser = self._pw.chromium.launch(**launch_kw)
        self._context = self._browser.new_context(
            viewport={"width": 390, "height": 844},
            user_agent=(
                "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/127.0.0.0 Mobile Safari/537.36"
            ),
            locale="en-US",
        )
        self._page = self._context.new_page()
        log.info("Browser launched")

    def _cleanup(self):
        self._logged_in = False
        for obj, method in [
            (self._page, "close"), (self._context, "close"),
            (self._browser, "close"), (self._pw, "stop"),
        ]:
            try:
                if obj:
                    getattr(obj, method)()
            except Exception:
                pass
        self._page = self._context = self._browser = self._pw = None
        log.info("Browser closed")

    # ── public methods (called from Flask threads) ─────────────────────────────

    def login(self, username, password):
        def _do():
            self._ensure_browser()
            page = self._page

            log.info(f"Navigating to {HOME_URL}")
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=30000)
            time.sleep(2)
            _dismiss_popups(page)

            log.info("Going to login page")
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=20000)
            time.sleep(3)

            # dismiss any dialog that appears on page load (e.g. site notice popup)
            _dismiss_popups(page, attempts=4)
            time.sleep(1)

            # fill phone number
            log.info("Filling username field...")
            if not _try_fill(page, SEL_USERNAME, username, timeout=8000):
                # dump what inputs exist for debugging
                inputs = page.locator('input').all()
                debug = [(i.get_attribute('name'), i.get_attribute('placeholder'), i.get_attribute('type')) for i in inputs]
                log.error(f"Inputs found on page: {debug}")
                return False, "Could not find username field"

            # fill password
            log.info("Filling password field...")
            if not _try_fill(page, SEL_PASSWORD, password, timeout=5000):
                return False, "Could not find password field"
            time.sleep(0.5)

            # click login button
            log.info("Clicking login button...")
            if not _try_click(page, SEL_LOGIN_BTN, timeout=5000):
                page.keyboard.press("Enter")

            log.info("Login submitted, waiting for navigation...")
            time.sleep(5)

            # dismiss any post-login popup (e.g. welcome / disclaimer)
            _dismiss_popups(page, attempts=4)

            cur = page.url
            log.info(f"Post-login URL: {cur}")
            if "login" in cur.lower():
                return False, "Login failed — still on login page (wrong credentials?)"

            self._logged_in = True
            self._username = username
            log.info(f"Logged in as {username}")
            return True, None

        try:
            return self._submit(_do, timeout=90)
        except Exception as e:
            return False, str(e)

    def navigate_to_game(self):
        def _do():
            if not self._logged_in:
                return False
            self._ensure_browser()
            log.info(f"Navigating to game: {GAME_URL}")
            self._page.goto(GAME_URL, wait_until="domcontentloaded", timeout=30000)
            time.sleep(3)
            _dismiss_popups(self._page)
            log.info(f"Game page URL: {self._page.url}")
            return True

        try:
            return self._submit(_do, timeout=60)
        except Exception as e:
            log.error(f"navigate_to_game: {e}")
            return False

    def place_bet(self, color: str, amount: float):
        def _do():
            if not self._logged_in or not self._page:
                return False, "Not logged in"

            page = self._page
            color_up = color.upper()

            # re-navigate if not on game page
            if "WinGo" not in page.url and "saasLottery" not in page.url:
                page.goto(GAME_URL, wait_until="domcontentloaded", timeout=20000)
                time.sleep(3)

            _dismiss_popups(page, attempts=2)

            # click color button
            label = "Red" if color_up == "RED" else "Green"
            alt   = "红" if color_up == "RED" else "绿"
            strategies = [
                f'button:has-text("{label}")', f'button:has-text("{alt}")',
                f'div[class*="bet"]:has-text("{label}")',
                f'div[class*="color"]:has-text("{label}")',
                f'[class*="{label.lower()}"]', f'.bet-{label.lower()}',
                f'.color-{label.lower()}', f'.{label.lower()}-btn',
                f'[data-color="{label.lower()}"]',
            ]
            clicked = False
            for sel in strategies:
                try:
                    els = page.locator(sel)
                    for i in range(els.count()):
                        el = els.nth(i)
                        if el.is_visible():
                            el.click(timeout=3000)
                            clicked = True
                            break
                    if clicked:
                        break
                except Exception:
                    pass

            if not clicked:
                # save debug screenshot
                try:
                    page.screenshot(path="/tmp/wingo_debug.png")
                    log.warning("Debug screenshot saved to /tmp/wingo_debug.png")
                except Exception:
                    pass
                return False, f"Could not find {color_up} button"

            log.info(f"Clicked {color_up} button")
            time.sleep(0.8)
            _dismiss_popups(page, attempts=1)

            _try_fill(page, SEL_AMOUNT_INPUT, amount, timeout=5000)
            time.sleep(0.5)

            if not _try_click(page, SEL_BET_CONFIRM, timeout=5000):
                page.keyboard.press("Enter")

            time.sleep(1)
            _dismiss_popups(page, attempts=2)

            log.info(f"Bet placed: {color_up} {amount}")
            return True, f"{color_up} bet of {amount} placed"

        try:
            return self._submit(_do, timeout=60)
        except Exception as e:
            return False, str(e)

    def get_balance(self):
        def _do():
            if not self._logged_in or not self._page:
                return None
            txt = _try_text(self._page, SEL_BALANCE, timeout=3000)
            if txt:
                num = "".join(c for c in txt if c.isdigit() or c == ".")
                if num:
                    return float(num)
            return None

        try:
            return self._submit(_do, timeout=15)
        except Exception as e:
            log.error(f"get_balance: {e}")
            return None

    def screenshot_png(self):
        def _do():
            if not self._page:
                return None
            return self._page.screenshot()

        try:
            return self._submit(_do, timeout=15)
        except Exception as e:
            log.error(f"screenshot: {e}")
            return None

    def close(self):
        rq = queue.Queue()
        self._q.put((None, rq))          # shutdown signal
        rq.get(timeout=15)
        self._logged_in = False

    @property
    def is_logged_in(self):
        return self._logged_in

    @property
    def username(self):
        return self._username


# ── singleton ──────────────────────────────────────────────────────────────────

_thread = _BrowserThread()

def get_session() -> _BrowserThread:
    return _thread
