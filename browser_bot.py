#!/usr/bin/env python3
"""
WinGo Browser Automation — uses Playwright headless Chromium.
Logs in to dkwin9.com, confirms disclaimer, navigates to WinGo game,
and places bets by clicking the Red/Green buttons directly.
"""

import time
import logging
import threading
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

log = logging.getLogger(__name__)

GAME_URL = "https://dkwin9.com/#/saasLottery/WinGo?gameCode=WinGo_1M&lottery=WinGo"
LOGIN_URL = "https://dkwin9.com/#/login"
HOME_URL  = "https://dkwin9.com"

# System Chromium installed via Nix (avoids missing-library issues with
# Playwright's bundled headless-shell)
import shutil as _shutil
_SYSTEM_CHROMIUM = (
    "/nix/store/qa9cnw4v5xkxyip6mb9kxqfq1z4x2dx1-chromium-138.0.7204.100/bin/chromium"
    or _shutil.which("chromium")
    or _shutil.which("chromium-browser")
    or _shutil.which("google-chrome")
)

# ── selectors (ordered by likelihood) ─────────────────────────────────────────

# Login form
SEL_USERNAME = [
    'input[placeholder*="user" i]',
    'input[placeholder*="phone" i]',
    'input[type="text"]',
    'input[name="username"]',
    'input[name="phone"]',
]
SEL_PASSWORD = [
    'input[type="password"]',
    'input[placeholder*="pass" i]',
    'input[name="password"]',
]
SEL_LOGIN_BTN = [
    'button[type="submit"]',
    'button:has-text("Login")',
    'button:has-text("Log in")',
    'button:has-text("Sign in")',
    '.login-btn',
    '.submit-btn',
]

# Disclaimer / popup confirm
SEL_DISCLAIMER = [
    'button:has-text("Confirm")',
    'button:has-text("I Agree")',
    'button:has-text("Agree")',
    'button:has-text("Accept")',
    'button:has-text("OK")',
    'button:has-text("确认")',
    '.confirm-btn',
    '.agree-btn',
    '.popup-confirm',
    '.modal-confirm',
    '.van-dialog__confirm',
    '.van-button--danger',
]

# Game period display
SEL_PERIOD = [
    '.period-number',
    '.issue-number',
    '.game-issue',
    '[class*="period"]',
    '[class*="issue"]',
    'span:has-text("Period")',
]

# Countdown timer
SEL_COUNTDOWN = [
    '.countdown',
    '[class*="count"]',
    '.time-left',
    '.timer',
]

# Amount input in bet panel
SEL_AMOUNT_INPUT = [
    'input[placeholder*="amount" i]',
    'input[placeholder*="Amount" i]',
    '.bet-input input',
    '.amount-input input',
    'input[type="number"]',
    '.van-field__control',
]

# Confirm bet button (after choosing color)
SEL_BET_CONFIRM = [
    'button:has-text("Confirm")',
    'button:has-text("Place Bet")',
    'button:has-text("Bet")',
    'button:has-text("OK")',
    '.bet-confirm',
    '.confirm-bet',
    '.van-dialog__confirm',
    '.submit-btn',
]

# Balance display
SEL_BALANCE = [
    '.balance',
    '.wallet-balance',
    '[class*="balance"]',
    '[class*="wallet"]',
    '.user-money',
    '.user-balance',
]


def _try_click(page, selectors, timeout=3000):
    """Try clicking the first selector that exists."""
    for sel in selectors:
        try:
            el = page.locator(sel).first
            el.wait_for(state="visible", timeout=timeout)
            el.click()
            return True
        except Exception:
            pass
    return False


def _try_fill(page, selectors, value, timeout=3000):
    """Try filling the first input that exists."""
    for sel in selectors:
        try:
            el = page.locator(sel).first
            el.wait_for(state="visible", timeout=timeout)
            el.triple_click()
            el.fill(str(value))
            return True
        except Exception:
            pass
    return False


def _try_text(page, selectors, timeout=3000):
    """Return inner text from first matching selector, or None."""
    for sel in selectors:
        try:
            el = page.locator(sel).first
            el.wait_for(state="visible", timeout=timeout)
            return el.inner_text().strip()
        except Exception:
            pass
    return None


# ── BrowserSession ─────────────────────────────────────────────────────────────

class BrowserSession:
    """
    Manages a single persistent Playwright/Chromium browser session.
    Thread-safe via internal lock.
    """

    def __init__(self):
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._lock = threading.Lock()
        self._logged_in = False
        self._username = None
        self._last_bet_time = 0

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def _launch(self):
        """Launch Playwright + system Chromium (Nix-managed binary)."""
        if self._browser and self._browser.is_connected():
            return
        self._pw = sync_playwright().start()
        launch_kwargs = dict(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-blink-features=AutomationControlled",
                "--disable-software-rasterizer",
            ],
        )
        if _SYSTEM_CHROMIUM:
            import os as _os
            if _os.path.isfile(_SYSTEM_CHROMIUM):
                launch_kwargs["executable_path"] = _SYSTEM_CHROMIUM
                log.info(f"Using system Chromium: {_SYSTEM_CHROMIUM}")
        self._browser = self._pw.chromium.launch(**launch_kwargs)
        self._context = self._browser.new_context(
            viewport={"width": 390, "height": 844},
            user_agent=(
                "Mozilla/5.0 (Linux; Android 10; K) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/127.0.0.0 Mobile Safari/537.36"
            ),
            locale="en-US",
        )
        self._page = self._context.new_page()
        log.info("Browser launched")

    def close(self):
        with self._lock:
            self._logged_in = False
            try:
                if self._page:
                    self._page.close()
            except Exception:
                pass
            try:
                if self._context:
                    self._context.close()
            except Exception:
                pass
            try:
                if self._browser:
                    self._browser.close()
            except Exception:
                pass
            try:
                if self._pw:
                    self._pw.stop()
            except Exception:
                pass
            self._page = self._context = self._browser = self._pw = None
            log.info("Browser closed")

    # ── login ──────────────────────────────────────────────────────────────────

    def login(self, username, password):
        """
        Open the site, fill credentials, submit, handle disclaimer.
        Returns (ok: bool, error: str|None).
        """
        with self._lock:
            try:
                self._launch()
                page = self._page

                log.info(f"Navigating to {HOME_URL}")
                page.goto(HOME_URL, wait_until="domcontentloaded", timeout=30000)
                time.sleep(2)

                # dismiss any immediate popup before login
                self._dismiss_popups(page)

                # navigate to login page
                log.info("Going to login page")
                page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=20000)
                time.sleep(2)

                # fill username
                if not _try_fill(page, SEL_USERNAME, username, timeout=8000):
                    return False, "Could not find username field"

                # fill password
                if not _try_fill(page, SEL_PASSWORD, password, timeout=5000):
                    return False, "Could not find password field"

                time.sleep(0.5)

                # submit
                if not _try_click(page, SEL_LOGIN_BTN, timeout=5000):
                    # try pressing Enter
                    page.keyboard.press("Enter")

                log.info("Login form submitted, waiting for navigation...")
                time.sleep(4)

                # handle any disclaimer / popup after login
                self._dismiss_popups(page)

                # verify we're logged in by checking URL or avatar
                current = page.url
                log.info(f"After login, URL: {current}")

                if "login" in current.lower():
                    # still on login page — check for error message
                    err_text = page.locator(
                        '.error, .err-msg, [class*="error"], [class*="warning"]'
                    ).first.inner_text() if page.locator(
                        '.error, .err-msg, [class*="error"]'
                    ).count() > 0 else "Login failed — still on login page"
                    return False, err_text

                self._logged_in = True
                self._username = username
                log.info(f"Logged in successfully as {username}")
                return True, None

            except Exception as e:
                log.error(f"Login exception: {e}")
                return False, str(e)

    # ── popups / disclaimers ───────────────────────────────────────────────────

    def _dismiss_popups(self, page, attempts=3):
        """Try to close any popup/disclaimer dialogs that appear."""
        for _ in range(attempts):
            dismissed = False
            for sel in SEL_DISCLAIMER:
                try:
                    els = page.locator(sel)
                    if els.count() > 0:
                        els.first.click(timeout=2000)
                        log.info(f"Dismissed popup via: {sel}")
                        time.sleep(0.8)
                        dismissed = True
                        break
                except Exception:
                    pass
            if not dismissed:
                break
        # also try clicking overlay if present
        try:
            overlay = page.locator('.van-overlay, .popup-overlay, .modal-overlay')
            if overlay.count() > 0:
                overlay.first.click(timeout=1500)
        except Exception:
            pass

    # ── navigate to game ───────────────────────────────────────────────────────

    def navigate_to_game(self):
        """Navigate to the WinGo game page."""
        with self._lock:
            if not self._logged_in:
                return False
            try:
                page = self._page
                log.info(f"Navigating to game: {GAME_URL}")
                page.goto(GAME_URL, wait_until="domcontentloaded", timeout=30000)
                time.sleep(3)
                self._dismiss_popups(page)
                log.info(f"On game page: {page.url}")
                return True
            except Exception as e:
                log.error(f"navigate_to_game error: {e}")
                return False

    # ── read game state ────────────────────────────────────────────────────────

    def get_game_state(self):
        """
        Read current period and countdown from the game page.
        Returns dict: {period, countdown, on_game_page}
        """
        with self._lock:
            if not self._logged_in or not self._page:
                return {"on_game_page": False}
            try:
                page = self._page
                url = page.url

                # ensure we're on the game page
                if "WinGo" not in url and "saasLottery" not in url:
                    return {"on_game_page": False, "period": None, "countdown": 60}

                period = _try_text(page, SEL_PERIOD, timeout=2000)
                countdown_txt = _try_text(page, SEL_COUNTDOWN, timeout=2000)
                countdown = 60
                if countdown_txt:
                    # parse digits from text like "00:45" or "45"
                    digits = "".join(c for c in countdown_txt if c.isdigit())
                    if digits:
                        countdown = int(digits[-2:]) if len(digits) >= 2 else int(digits)

                return {
                    "on_game_page": True,
                    "period": period,
                    "countdown": countdown,
                }
            except Exception as e:
                log.error(f"get_game_state error: {e}")
                return {"on_game_page": False}

    # ── read balance ───────────────────────────────────────────────────────────

    def get_balance(self):
        """Read balance from the page. Returns float or None."""
        with self._lock:
            if not self._logged_in or not self._page:
                return None
            try:
                page = self._page
                txt = _try_text(page, SEL_BALANCE, timeout=3000)
                if txt:
                    # extract numeric part
                    num = "".join(c for c in txt if c.isdigit() or c == ".")
                    if num:
                        return float(num)
            except Exception as e:
                log.error(f"get_balance error: {e}")
            return None

    # ── place bet ─────────────────────────────────────────────────────────────

    def place_bet(self, color: str, amount: float):
        """
        Click the Red or Green button, enter the amount, and confirm.
        Returns (ok: bool, message: str).
        """
        with self._lock:
            if not self._logged_in or not self._page:
                return False, "Not logged in"

            page = self._page
            color = color.upper()

            try:
                # ensure we're on game page
                url = page.url
                if "WinGo" not in url and "saasLottery" not in url:
                    log.info("Not on game page, navigating...")
                    page.goto(GAME_URL, wait_until="domcontentloaded", timeout=20000)
                    time.sleep(3)
                    self._dismiss_popups(page)

                # dismiss any popups first
                self._dismiss_popups(page, attempts=2)

                # ── click color button ──────────────────────────────────────
                clicked = self._click_color_button(page, color)
                if not clicked:
                    return False, f"Could not find {color} button"

                log.info(f"Clicked {color} button")
                time.sleep(0.8)

                # ── a modal/panel usually appears to enter amount ───────────
                self._dismiss_popups(page, attempts=1)

                # enter amount
                filled = _try_fill(page, SEL_AMOUNT_INPUT, amount, timeout=5000)
                if not filled:
                    log.warning("Could not find amount input — trying to confirm without it")

                time.sleep(0.5)

                # confirm the bet
                confirmed = _try_click(page, SEL_BET_CONFIRM, timeout=5000)
                if not confirmed:
                    # last resort: press Enter
                    page.keyboard.press("Enter")

                time.sleep(1)

                # dismiss any success/result popup
                self._dismiss_popups(page, attempts=2)

                self._last_bet_time = time.time()
                log.info(f"Bet placed: {color} {amount}")
                return True, f"{color} bet of {amount} placed"

            except Exception as e:
                log.error(f"place_bet error: {e}")
                return False, str(e)

    def _click_color_button(self, page, color: str):
        """
        Find and click the Red or Green bet button on the game page.
        Tries multiple selector strategies.
        """
        label = "Red" if color == "RED" else "Green"
        alt   = "红" if color == "RED" else "绿"  # Chinese labels

        strategies = [
            # text-based
            f'button:has-text("{label}")',
            f'button:has-text("{alt}")',
            f'div[class*="bet"]:has-text("{label}")',
            f'div[class*="color"]:has-text("{label}")',
            f'span:has-text("{label}")',
            # class-based
            f'[class*="{label.lower()}"]',
            f'.bet-{label.lower()}',
            f'.color-{label.lower()}',
            f'.{label.lower()}-btn',
            f'button.{label.lower()}',
            # data attribute
            f'[data-color="{label.lower()}"]',
            f'[data-type="{label.lower()}"]',
        ]

        for sel in strategies:
            try:
                els = page.locator(sel)
                cnt = els.count()
                if cnt > 0:
                    # prefer visible
                    for i in range(cnt):
                        el = els.nth(i)
                        if el.is_visible():
                            el.click(timeout=3000)
                            return True
            except Exception:
                pass

        # screenshot for debugging if nothing worked
        try:
            page.screenshot(path="/tmp/wingo_debug.png")
            log.warning("Saved debug screenshot to /tmp/wingo_debug.png")
        except Exception:
            pass

        return False

    # ── history from page ──────────────────────────────────────────────────────

    def get_recent_history(self):
        """
        Parse recent result history from the game page.
        Returns list of dicts: [{number, color, period}, ...]
        """
        with self._lock:
            if not self._logged_in or not self._page:
                return []
            try:
                page = self._page
                results = []

                # common result row selectors
                row_selectors = [
                    '.history-list .item',
                    '.result-list .item',
                    '.record-item',
                    '.lottery-record li',
                    '[class*="record"] li',
                    '[class*="history"] li',
                    '.game-record-item',
                ]

                for sel in row_selectors:
                    els = page.locator(sel)
                    if els.count() > 0:
                        for i in range(min(els.count(), 20)):
                            try:
                                el = els.nth(i)
                                txt = el.inner_text().strip()
                                # try to determine color from class or text
                                cls = el.get_attribute("class") or ""
                                color = None
                                if "red" in cls.lower() or "red" in txt.lower():
                                    color = "red"
                                elif "green" in cls.lower() or "green" in txt.lower():
                                    color = "green"
                                elif "violet" in cls.lower():
                                    color = "violet"
                                if color:
                                    results.append({"color": color, "text": txt})
                            except Exception:
                                pass
                        if results:
                            break

                return results
            except Exception as e:
                log.error(f"get_recent_history error: {e}")
                return []

    # ── properties ────────────────────────────────────────────────────────────

    @property
    def is_logged_in(self):
        return self._logged_in

    @property
    def username(self):
        return self._username


# ── singleton ──────────────────────────────────────────────────────────────────

_session = BrowserSession()


def get_session() -> BrowserSession:
    return _session
