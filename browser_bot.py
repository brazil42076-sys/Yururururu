#!/usr/bin/env python3
"""
WinGo Browser Automation — Playwright headless Chromium.

Flask is multi-threaded; Playwright's sync_api is single-thread-bound.
Solution: all browser work runs on ONE dedicated BrowserThread via a Queue.
Flask routes call BrowserSession methods which submit tasks and block for results.

Confirmed navigation flow (from live page inspection):
  1. Login at dkwin9.com/#/login
  2. Dismiss popups (.dialogBtn, button:has-text("Confirm"))
  3. Click Lottery tab  → .fun-tab-item__label:has-text("Lottery")
  4. Click WinGo card   → img[src*="lotterycategory"]:first
  5. Click 1 Min tab   → .timer-card:has-text("WinGo 1 Min")
  6. Place bet         → .Betting__C-head-green / .Betting__C-head-red
  7. Confirm dialog    → button.bet-amount (text: "Total amount ৳X.XX")
"""

import os
import time
import queue
import logging
import threading
from playwright.sync_api import sync_playwright

log = logging.getLogger(__name__)

LOGIN_URL = "https://dkwin9.com/#/login"

# Nix-managed system Chromium (avoids missing shared-lib issues with Playwright's bundled one)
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


# ── helpers ────────────────────────────────────────────────────────────────────

def _dismiss_popups(page, attempts=3):
    """Close all floating dialogs/overlays on dkwin9.com."""
    for _ in range(attempts):
        dismissed = False
        try:
            for btn in page.locator('.dialogBtn').all():
                try:
                    if btn.is_visible():
                        btn.click(timeout=1500)
                        time.sleep(0.4)
                        dismissed = True
                except Exception:
                    pass
        except Exception:
            pass
        for sel in ['button:has-text("Confirm")', 'button:has-text("Cancel")',
                    'button:has-text("I Agree")', 'button:has-text("OK")']:
            try:
                el = page.locator(sel)
                if el.count() > 0 and el.first.is_visible():
                    el.first.click(timeout=1500)
                    time.sleep(0.5)
                    dismissed = True
                    break
            except Exception:
                pass
        if not dismissed:
            break


def _navigate_to_wingo_1min(page):
    """
    From the dkwin9.com home page (post-login), navigate to WinGo 1 Min game.
    Steps confirmed by live page inspection:
      1. Click "Lottery" category tab
      2. Click first lotterycategory game card image (WinGo)
      3. Click "WinGo 1 Min" time-period tab
    Returns True on success.
    """
    # Step 1 — click Lottery category tab
    log.info("Step 1: clicking Lottery tab")
    lottery_clicked = False
    try:
        tabs = page.locator('.fun-tab-item__label').all()
        for t in tabs:
            try:
                if 'Lottery' in t.inner_text():
                    t.click(timeout=3000)
                    lottery_clicked = True
                    break
            except Exception:
                pass
    except Exception:
        pass
    if not lottery_clicked:
        log.warning("Lottery tab not found, trying fallback selectors")
        for sel in ['.tab_item:has-text("Lottery")', 'text=Lottery']:
            try:
                page.locator(sel).first.click(timeout=3000)
                lottery_clicked = True
                break
            except Exception:
                pass
    time.sleep(3)

    # Step 2 — click WinGo game card (first lotterycategory image)
    log.info("Step 2: clicking WinGo game card")
    wingo_clicked = False
    try:
        imgs = page.locator('img[src*="lotterycategory"]').all()
        if imgs:
            imgs[0].click(timeout=5000)
            wingo_clicked = True
            log.info(f"Clicked lotterycategory image (found {len(imgs)} cards)")
    except Exception as e:
        log.warning(f"WinGo image click failed: {e}")
    if not wingo_clicked:
        log.error("Could not find WinGo game card")
        return False
    time.sleep(4)

    # Step 3 — click "WinGo 1 Min" time-period tab
    log.info("Step 3: clicking WinGo 1 Min tab")
    min1_clicked = False
    for sel in ['.timer-card:has-text("WinGo 1 Min")', 'text=WinGo 1 Min', '.card-title:has-text("WinGo 1 Min")']:
        try:
            el = page.locator(sel).first
            if el.is_visible():
                el.click(timeout=3000)
                min1_clicked = True
                log.info(f"Clicked 1 Min tab via: {sel}")
                break
        except Exception:
            pass
    time.sleep(3)
    log.info(f"WinGo navigation complete — 1Min clicked={min1_clicked}, URL: {page.url}")
    return True


# ── dedicated browser thread ───────────────────────────────────────────────────

class _BrowserThread(threading.Thread):
    """
    Single background thread that owns the Playwright context.
    All browser operations are sent as callables via self._q and
    results/exceptions are returned via per-call result queues.
    """

    AUTO_RELOGIN_INTERVAL = 120   # seconds between session checks
    AUTO_RELOGIN_RETRIES  = 3     # how many times to retry a failed re-login

    def __init__(self):
        super().__init__(daemon=True, name="BrowserThread")
        self._q = queue.Queue()
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._logged_in = False
        self._username = None
        self._password = None          # stored for auto-relogin
        self._on_game_page = False
        self._relogin_monitor = None   # background monitor thread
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
        self._on_game_page = False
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

    # ── auto-relogin ───────────────────────────────────────────────────────────

    def _is_session_alive(self):
        """Return True if the browser page still shows an active logged-in session."""
        try:
            if not self._page:
                return False
            url = self._page.url
            # If we've been redirected to the login page, session expired
            if "login" in url.lower():
                log.info("[AutoRelogin] Detected login page redirect — session expired")
                return False
            # Check for a logged-in indicator: wallet balance element
            alive = self._page.evaluate("""() => {
                // wallet balance visible → session active
                if (document.querySelector('.Wallet__C-balance-l1')) return true;
                // top bar user info
                if (document.querySelector('.Wallet__C')) return true;
                // check we're not on the login page itself
                if (document.querySelector('input[name="userNumber"]')) return false;
                // default to alive if unsure (avoid false-positive re-logins)
                return true;
            }""")
            return bool(alive)
        except Exception as e:
            log.debug(f"[AutoRelogin] Session check error: {e}")
            return False

    def auto_relogin(self):
        """
        Public: immediately check whether the session is alive and,
        if not, re-login with the stored credentials.
        Returns (True, None) on success / already-alive,
                (False, reason) if re-login failed or no creds saved.
        """
        if not self._username or not self._password:
            return False, "No stored credentials — login manually first"

        def _do():
            if self._is_session_alive():
                log.info("[AutoRelogin] Session still alive, no action needed")
                return True, "Session alive"
            log.warning("[AutoRelogin] Session expired — attempting re-login")
            self._logged_in = False
            self._on_game_page = False
            # Re-use the existing login flow
            return self._do_login(self._username, self._password)

        try:
            return self._submit(_do, timeout=120)
        except Exception as e:
            log.error(f"[AutoRelogin] auto_relogin error: {e}")
            return False, str(e)

    def _do_login(self, username, password):
        """
        Core login logic (runs inside the browser thread).
        Extracted so it can be called both from login() and auto_relogin().
        """
        self._ensure_browser()
        page = self._page

        log.info("[AutoRelogin] Navigating to login page")
        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
        time.sleep(3)
        _dismiss_popups(page, attempts=4)
        time.sleep(1)

        # Fill phone number
        un_filled = False
        for sel in ['input[name="userNumber"]',
                    'input[placeholder*="phone" i]',
                    'input[type="text"]']:
            try:
                el = page.locator(sel).first
                el.wait_for(state="attached", timeout=5000)
                el.fill(str(username), force=True)
                el.dispatch_event("input")
                el.dispatch_event("change")
                un_filled = True
                break
            except Exception:
                pass
        if not un_filled:
            return False, "Could not find username field"

        # Fill password
        pw_filled = False
        for sel in ['input[type="password"]', 'input[placeholder*="pass" i]']:
            try:
                el = page.locator(sel).first
                el.wait_for(state="attached", timeout=5000)
                el.fill(str(password), force=True)
                el.dispatch_event("input")
                el.dispatch_event("change")
                pw_filled = True
                break
            except Exception:
                pass
        if not pw_filled:
            return False, "Could not find password field"
        time.sleep(0.5)

        # Click login button
        login_clicked = False
        for sel in ['button:has-text("Log in")', 'button:has-text("Login")',
                    'button[type="submit"]']:
            try:
                page.locator(sel).first.click(timeout=5000)
                login_clicked = True
                break
            except Exception:
                pass
        if not login_clicked:
            page.keyboard.press("Enter")

        time.sleep(6)
        _dismiss_popups(page, attempts=4)

        cur = page.url
        if "login" in cur.lower():
            return False, "Re-login failed — still on login page"

        self._logged_in = True
        self._on_game_page = False
        log.info(f"[AutoRelogin] Re-logged in as {username}")

        # Navigate back to WinGo game
        try:
            page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:
            pass
        time.sleep(2)
        self._on_game_page = _navigate_to_wingo_1min(page)
        return True, None

    def _start_relogin_monitor(self):
        """Start the background thread that periodically checks session health."""
        if self._relogin_monitor and self._relogin_monitor.is_alive():
            return  # already running

        def _monitor():
            log.info("[AutoRelogin] Monitor thread started — checking every "
                     f"{self.AUTO_RELOGIN_INTERVAL}s")
            while self._logged_in or self._username:
                time.sleep(self.AUTO_RELOGIN_INTERVAL)
                if not self._username or not self._password:
                    continue
                if not self._logged_in:
                    continue
                try:
                    def _check():
                        return self._is_session_alive()

                    rq = queue.Queue()
                    self._q.put((_check, rq))
                    kind, alive = rq.get(timeout=20)
                    if kind == "ok" and not alive:
                        log.warning("[AutoRelogin] Monitor detected expired session — re-logging in")
                        for attempt in range(1, self.AUTO_RELOGIN_RETRIES + 1):
                            ok, err = self.auto_relogin()
                            if ok:
                                log.info(f"[AutoRelogin] Re-login succeeded on attempt {attempt}")
                                break
                            log.error(f"[AutoRelogin] Re-login attempt {attempt} failed: {err}")
                            time.sleep(10)
                except Exception as e:
                    log.error(f"[AutoRelogin] Monitor error: {e}")
            log.info("[AutoRelogin] Monitor thread exiting")

        self._relogin_monitor = threading.Thread(
            target=_monitor, daemon=True, name="ReloginMonitor"
        )
        self._relogin_monitor.start()

    # ── public methods (called from Flask threads) ─────────────────────────────

    def login(self, username, password):
        def _do():
            ok, err = self._do_login(username, password)
            if ok:
                self._username = username
                self._password = password   # store for auto-relogin
                log.info(f"Logged in as {username}")
            return ok, err

        try:
            result = self._submit(_do, timeout=120)
            if result[0]:
                # Start session monitor after successful login
                self._start_relogin_monitor()
            return result
        except Exception as e:
            return False, str(e)

    def navigate_to_game(self):
        """Navigate (or re-navigate) to WinGo 1 Min from wherever we are."""
        def _do():
            if not self._logged_in:
                return False
            self._ensure_browser()
            page = self._page

            # Go back to home first so the Lottery tab is accessible
            page.goto("https://dkwin9.com/#/", wait_until="domcontentloaded", timeout=20000)
            time.sleep(3)
            _dismiss_popups(page, attempts=2)

            self._on_game_page = _navigate_to_wingo_1min(page)
            return self._on_game_page

        try:
            return self._submit(_do, timeout=90)
        except Exception as e:
            log.error(f"navigate_to_game: {e}")
            return False

    def place_bet(self, color: str, amount: float):
        def _do():
            if not self._logged_in or not self._page:
                return False, "Not logged in"

            page = self._page
            color_up = color.upper()

            # Ensure we're on the game page
            if not self._on_game_page:
                log.info("Not on game page, navigating...")
                self._on_game_page = _navigate_to_wingo_1min(page)
                if not self._on_game_page:
                    return False, "Could not navigate to WinGo game"

            _dismiss_popups(page, attempts=1)

            # Map bet type to selector (only for color bets)
            if color_up == "GREEN":
                candidates = [".Betting__C-head-green"]
            elif color_up == "RED":
                candidates = [".Betting__C-head-red"]
            elif color_up == "VIOLET":
                candidates = [".Betting__C-head-violet"]
            elif color_up not in ("BIG", "SMALL"):
                return False, f"Unknown bet type: {color}"
            else:
                candidates = []

            # --- For GREEN/RED/VIOLET: CSS class click (proven working) ---
            if color_up in ("GREEN", "RED", "VIOLET"):
                btn_sel = candidates[0]
                log.info(f"Clicking {color_up} button: {btn_sel}")
                try:
                    btn = page.locator(btn_sel).first
                    btn.wait_for(state="visible", timeout=8000)
                    btn.click(timeout=5000)
                except Exception as e:
                    try:
                        page.screenshot(path="/tmp/wingo_debug.png")
                    except Exception:
                        pass
                    log.error(f"Button click failed: {e}")
                    log.info("Re-navigating and retrying...")
                    page.goto("https://dkwin9.com/#/", wait_until="domcontentloaded", timeout=20000)
                    time.sleep(2)
                    self._on_game_page = _navigate_to_wingo_1min(page)
                    try:
                        page.locator(btn_sel).first.click(timeout=5000)
                    except Exception as e2:
                        return False, f"Could not click {color_up} button: {e2}"

            # --- For BIG/SMALL: JavaScript text-search click (works regardless of tag/class) ---
            else:
                target_text = "Big" if color_up == "BIG" else "Small"
                log.info(f"Looking for {color_up} button by text '{target_text}' via JavaScript...")

                # Scroll down so the Big/Small buttons come into view
                try:
                    page.evaluate("window.scrollBy(0, 300)")
                    time.sleep(0.5)
                except Exception:
                    pass

                # JavaScript: walk ALL elements, find one whose trimmed text equals target, click it
                js_result = page.evaluate("""(targetText) => {
                    const walker = document.createTreeWalker(
                        document.body, NodeFilter.SHOW_ELEMENT
                    );
                    while (walker.nextNode()) {
                        const el = walker.currentNode;
                        const t = (el.textContent || '').trim();
                        if (t === targetText) {
                            const r = el.getBoundingClientRect();
                            if (r.width > 10 && r.height > 10) {
                                el.scrollIntoView({block:'center'});
                                el.click();
                                return {found: true, tag: el.tagName, cls: el.className};
                            }
                        }
                    }
                    // Dump first 3000 chars of body text for debug
                    return {found: false, bodySnippet: document.body.innerText.slice(0, 3000)};
                }""", target_text)

                log.info(f"JS click result for {color_up}: {js_result}")

                if not js_result.get("found"):
                    # Log what the page actually contains to help debug
                    snippet = js_result.get("bodySnippet", "")
                    log.error(f"Big/Small JS click failed — page text snippet: {snippet[:500]}")
                    try:
                        page.screenshot(path="/tmp/wingo_debug.png")
                    except Exception:
                        pass
                    return False, f"Could not find '{target_text}' button on page"

            log.info(f"Clicked {color_up} button, waiting for bet dialog...")
            time.sleep(1.5)

            # The bet dialog (van-popup--bottom) should now be open.
            # Set the quantity input to our desired amount
            # The dialog uses input[type="number"] for quantity
            try:
                qty_input = page.locator('.van-popup--bottom input[type="number"]').first
                qty_input.wait_for(state="visible", timeout=5000)
                qty_input.fill(str(int(amount)), force=True)
                qty_input.dispatch_event("input")
                qty_input.dispatch_event("change")
                log.info(f"Set quantity to {int(amount)}")
            except Exception as e:
                log.warning(f"Could not set amount input: {e}")
                # Try generic input
                try:
                    inp = page.locator('input[type="number"]').first
                    inp.fill(str(int(amount)), force=True)
                    inp.dispatch_event("input")
                except Exception:
                    pass

            time.sleep(0.5)

            # Check and click the "I agree Pre-sale rules" checkbox if not already checked
            try:
                checkbox = page.locator('.van-popup--bottom .van-checkbox').first
                if checkbox.is_visible():
                    # Check if already checked by looking for checked state class
                    checked = page.evaluate("""() => {
                        let cb = document.querySelector('.van-popup--bottom .van-checkbox__icon');
                        return cb ? cb.classList.contains('van-checkbox__icon--checked') : false;
                    }""")
                    if not checked:
                        checkbox.click(timeout=3000)
                        log.info("Checked pre-sale rules agreement")
                        time.sleep(0.5)
            except Exception as e:
                log.debug(f"Checkbox handling: {e}")

            # Click confirm button — "button.bet-amount" contains "Total amount ৳X.XX"
            log.info("Clicking confirm/Total amount button...")
            confirmed = False
            for sel in ['button.bet-amount', '.van-popup--bottom button.bet-amount',
                        '.bet-amount', 'button:has-text("Total amount")']:
                try:
                    btn = page.locator(sel).first
                    if btn.is_visible():
                        btn.click(timeout=5000)
                        confirmed = True
                        log.info(f"Confirmed bet via: {sel}")
                        break
                except Exception:
                    pass

            if not confirmed:
                log.warning("Could not find confirm button, trying keyboard Enter")
                page.keyboard.press("Enter")

            time.sleep(1.5)
            _dismiss_popups(page, attempts=2)

            log.info(f"Bet placed: {color_up} amount={amount}")
            return True, f"{color_up} bet of {amount} placed"

        try:
            return self._submit(_do, timeout=60)
        except Exception as e:
            return False, str(e)

    def get_balance(self):
        def _do():
            if not self._logged_in or not self._page:
                return None
            page = self._page
            # Confirmed selector from live inspection: .Wallet__C-balance-l1 child DIV
            try:
                # The balance is a child div (no class) inside .Wallet__C-balance-l1
                el = page.locator('.Wallet__C-balance-l1').first
                txt = el.inner_text().strip()
                # Extract ৳X.XX or just X.XX
                for line in txt.split('\n'):
                    line = line.strip()
                    if line.startswith('৳') or line.replace('.', '').replace(',', '').isdigit():
                        num = line.replace('৳', '').replace(',', '').strip()
                        if num:
                            return float(num)
            except Exception:
                pass
            # Fallback: look for any element with ৳ prefix and small text
            try:
                txt = page.evaluate("""() => {
                    let els = document.querySelectorAll('.Wallet__C *');
                    for (let el of els) {
                        let txt = (el.innerText||'').trim();
                        if (txt.startsWith('৳') && el.children.length === 0)
                            return txt;
                    }
                    return null;
                }""")
                if txt:
                    num = txt.replace('৳', '').replace(',', '').strip()
                    return float(num)
            except Exception:
                pass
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
        self._q.put((None, rq))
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
