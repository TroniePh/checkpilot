"""
CheckPilot - Automation Engine
Features: Auto/Test mode, health check, error tracking, Telegram alerts, HTML dump
"""
import os
import random
import re
import subprocess
import sys
import threading
import time
import logging
from datetime import datetime
from typing import Callable, Optional, List
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from playwright.sync_api import (
    sync_playwright, Page, Browser, BrowserContext,
    TimeoutError as PWTimeout, Locator,
)

from config import (
    BROWSER_HEADLESS, BROWSER_SLOW_MO, DEFAULT_TIMEOUT,
    NAVIGATION_TIMEOUT, SC_BASE_URL, SC_INSPECTIONS_URL, SC_LOGIN_URL,
    SC_TEMPLATE_FOLDER_URL, SC_TEMPLATE_FOLDER_NAME,
    MAX_RETRIES, RETRY_DELAY, SCREENSHOT_DIR, LOG_DIR, BROWSERS_DIR,
)
from data_loader import InspectionData, InspectionItem, is_no_answer
from session_manager import (
    has_saved_session, save_session_state, get_session_state_path,
    has_saved_credentials, load_credentials, get_account_profile,
)
from notifier import send_error_alert, send_inspection_status
from app_settings import load_app_settings

logger = logging.getLogger(__name__)

STEP_DELAY = 0.8
SCROLL_DELAY = 1.0
UPLOAD_WAIT = 5.0
PAGE_LOAD_WAIT = 2.0
SECTION_SCROLL_STEP = 300
ITEM_TIMEOUT = 30  # seconds max per item before skip
RUN_RETRY_MAX = 3  # max retries for a failed inspection
BROWSER_CLOSE_TIMEOUT = 30  # seconds before a hung browser close is force-killed
POPUP_DISMISS_SELECTORS = [
    'button:has-text("Dismiss")', 'button:has-text("Close")',
    'button:has-text("Got it")', 'button:has-text("OK")',
    'button:has-text("Accept")', 'button:has-text("Later")',
    'button[aria-label="Close"]', '[data-testid="close-button"]',
    'button:has-text("Not now")', 'button:has-text("Skip")',
]


class AutomationEngine:
    def __init__(
        self,
        log_callback: Optional[Callable[[str], None]] = None,
        force_headless: Optional[bool] = None,
        allow_manual_login: bool = True,
        account_name: str = "",
        template_folder_url: str = "",
        template_folder_name: str = "",
    ):
        self.playwright = None
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self.log_callback = log_callback or (lambda msg: None)
        self.force_headless = force_headless
        self.allow_manual_login = allow_manual_login
        self.account_name = str(account_name or "").strip()
        profile = get_account_profile(self.account_name)
        self.template_folder_url = (template_folder_url or profile.get("template_folder_url", "") or "").strip()
        self.template_folder_name = (template_folder_name or profile.get("template_folder_name", "") or "").strip()
        self._browser_headless = BROWSER_HEADLESS
        self._paused = False
        self._stopped = False
        self._resume_path = ""
        self._assigned_ace = False
        self.item_errors: List[str] = []
        self.current_template = ""
        self.current_site = ""
        self.current_section = ""
        self.current_next_section = ""
        self.current_question = ""
        self._items_ok = 0
        self._images_uploaded = 0
        self._images_failed = 0

    # ── Lifecycle ──
    def start_browser(self):
        headless = self.force_headless if self.force_headless is not None else BROWSER_HEADLESS
        self._browser_headless = bool(headless)
        self._log(f"Launching browser... headless={self._browser_headless}")
        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(
            headless=headless, slow_mo=BROWSER_SLOW_MO,
            args=["--start-maximized", "--force-device-scale-factor=1", "--disable-extensions"],
        )
        session_path = get_session_state_path(self.account_name)
        ctx_args = {"viewport": {"width": 1366, "height": 900}, "locale": "en-US"}
        if session_path:
            self._log("Restoring saved session...")
            ctx_args["storage_state"] = session_path
        self.context = self.browser.new_context(**ctx_args)
        self.context.set_default_timeout(DEFAULT_TIMEOUT)
        # Grant permissions to avoid popups blocking automation
        self.context.grant_permissions(["geolocation"])
        self.page = self.context.new_page()
        self.page.set_default_navigation_timeout(NAVIGATION_TIMEOUT)
        self._log("Browser ready")

    def close_browser(self):
        try:
            if self.page and self._is_logged_in():
                save_session_state(self.page, self.account_name)
        except: pass
        # On Windows an orphaned Chromium renderer can keep Playwright's pipe
        # open, so close() never returns and every later schedule is skipped.
        guard = threading.Timer(BROWSER_CLOSE_TIMEOUT, self._kill_browser_processes)
        guard.daemon = True
        guard.start()
        try:
            if self.context: self.context.close()
            if self.browser: self.browser.close()
            if self.playwright: self.playwright.stop()
        except: pass
        finally:
            guard.cancel()
        self._log("Browser closed")

    def _kill_browser_processes(self):
        """Force-kill this app's bundled Chromium and Playwright driver after a hung close."""
        self._log(f"  Browser did not close in {BROWSER_CLOSE_TIMEOUT}s - force killing it")
        if sys.platform != "win32":
            return
        browsers = os.path.abspath(BROWSERS_DIR).replace("'", "''")
        script = (
            "Get-CimInstance Win32_Process | Where-Object { "
            f"$_.ExecutablePath -like '{browsers}\\*' -or "
            f"($_.ParentProcessId -eq {os.getpid()} -and $_.Name -eq 'node.exe') "
            "} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as e:
            logger.warning("Force kill browser failed: %s", e)

    def _browser_alive(self) -> bool:
        try:
            if self.page and self.page.is_closed():
                return False
            if self.browser and not self.browser.is_connected():
                return False
        except Exception:
            return False
        return True

    @staticmethod
    def _is_browser_closed_error(e: Exception) -> bool:
        return type(e).__name__ == "TargetClosedError" or "has been closed" in str(e)

    def _restart_browser(self):
        """Relaunch Chromium after it was closed or crashed mid-run."""
        self._log("Browser was closed - relaunching...")
        self.close_browser()
        self.page = self.context = self.browser = self.playwright = None
        self.start_browser()
        self.wait_for_login()

    def pause(self): self._paused = True; self._log("Paused")
    def resume(self): self._paused = False; self._log("Resumed")
    def stop(self): self._stopped = True; self._log("Stop requested")

    # ── Health Check ──
    def health_check(self) -> tuple:
        """Pre-run health check. Returns (ok, message)."""
        current_url = self.page.url

        # Check if on login page (session expired on initial load)
        if "auth." in current_url or "/login" in current_url:
            self._log("  Session expired on load - need login")
            return False, "Not logged in"

        # Verify we're on SafetyCulture
        if "safetyculture" not in current_url:
            try:
                self.page.goto(SC_BASE_URL, wait_until="domcontentloaded", timeout=30000)
                time.sleep(3)
            except:
                return False, "Cannot access SafetyCulture"

        # Verify we're logged in
        if not self._is_logged_in():
            return False, "Not logged in"

        return True, "OK"

    # ── Login ──
    def wait_for_login(self):
        if self.account_name:
            self._log(f"Opening SafetyCulture login for account: {self.account_name}")
        else:
            self._log("Opening SafetyCulture login...")

        # Always go to login page directly - don't rely on saved session
        self.page.goto(SC_LOGIN_URL, wait_until="domcontentloaded")
        time.sleep(5)

        current_url = self.page.url
        self._log(f"  URL: {current_url}")

        # If redirected to app (already logged in), we're done
        if "safetyculture.com" in current_url and "auth." not in current_url and "/login" not in current_url and "/logout" not in current_url:
            self._log("Already logged in")
            return

        # We're on login page - login with credentials
        self._log("Logging in to SafetyCulture...")

        if has_saved_credentials(self.account_name):
            creds = load_credentials(self.account_name)
            if creds:
                self._log(f"  Using saved credentials: {creds[0][:3]}***")
                if self._auto_fill_login(creds[0], creds[1]):
                    try:
                        self.page.wait_for_url(
                            lambda url: "safetyculture.com" in url and "auth." not in url and "/login" not in url and "/logout" not in url,
                            timeout=30000)
                        time.sleep(3)
                        self._log("Login OK!")
                        save_session_state(self.page, self.account_name)
                        return
                    except PWTimeout:
                        current = self.page.url
                        if "safetyculture.com" in current and "auth." not in current and "/login" not in current:
                            self._log("Login OK (delayed)")
                            save_session_state(self.page, self.account_name)
                            return
                        self._log("Auto-login failed.")

        if not self.allow_manual_login or self._browser_headless:
            raise RuntimeError(
                "Auto-login failed and manual login is disabled/headless. "
                "Open CheckPilot once, save SafetyCulture credentials/session, then retry."
            )

        # Manual login fallback
        self._log("Please login manually in the browser (5 min timeout)...")
        try:
            self.page.wait_for_url(
                lambda url: "safetyculture.com" in url and "auth." not in url and "/login" not in url and "/logout" not in url,
                timeout=300000)
            time.sleep(3)
            self._log("Login OK")
            save_session_state(self.page, self.account_name)
        except PWTimeout:
            raise RuntimeError("Login timeout")

    def _is_logged_in(self) -> bool:
        url = self.page.url
        # Not logged in if on auth page or login page
        if "auth.safetyculture" in url:
            return False
        if "/login" in url:
            return False
        # Logged in if on any safetyculture app domain (app.safetyculture, app.au.safetyculture, etc.)
        if "safetyculture.com" in url and "auth." not in url and "/login" not in url:
            return True
        return False

    def _is_on_login_page(self) -> bool:
        """Check if the current page is actually a login page by looking at content."""
        url = self.page.url
        if "auth.safetyculture" in url or "/login" in url:
            return True
        # Sometimes URL doesn't update but page shows login form
        try:
            login_form = self.page.locator('input[name="email"], input[type="email"], input[id="email"]').first
            if login_form.count() > 0 and login_form.is_visible():
                # Check there's also a Continue/Login button
                btn = self.page.locator('button:has-text("Continue"), button:has-text("Log in")').first
                if btn.count() > 0:
                    return True
        except:
            pass
        return False

    def _auto_fill_login(self, email: str, password: str) -> bool:
        try:
            time.sleep(2)  # Wait for auth page to fully load
            self._log(f"  Login page URL: {self.page.url}")

            # SafetyCulture uses auth.safetyculture.com (Auth0-style)
            # Step 1: Find and fill email
            e_sel = [
                'input[name="email"]', 'input[type="email"]',
                'input[id="email"]', 'input[id="username"]',
                'input[name="username"]', 'input[placeholder*="email" i]',
                'input[placeholder*="Email"]', 'input[autocomplete="email"]',
                'input[autocomplete="username"]',
            ]
            ei = self._find_first(e_sel, timeout=8000)
            if not ei:
                self._log("  Email field not found")
                return False

            ei.click()
            time.sleep(0.3)
            ei.fill("")
            ei.type(email, delay=30)
            time.sleep(0.5)
            self._log(f"  Email filled: {email[:3]}***")

            # Step 2: Check if password field is visible or need to click Continue/Next
            p_sel = [
                'input[name="password"]', 'input[type="password"]',
                'input[id="password"]', 'input[placeholder*="password" i]',
                'input[placeholder*="Password"]',
            ]
            pi = self._find_first(p_sel, timeout=3000)

            if not pi:
                # Click Continue/Next/Submit to go to password step
                next_sel = [
                    'button[type="submit"]',
                    'button:has-text("Continue")',
                    'button:has-text("Next")',
                    'button:has-text("Log in")',
                    'button:has-text("Sign in")',
                    'input[type="submit"]',
                    'button[name="action"]',
                ]
                next_btn = self._find_first(next_sel, timeout=5000)
                if next_btn:
                    next_btn.click()
                    self._log("  Clicked Continue/Next")
                    time.sleep(2.5)
                else:
                    self.page.keyboard.press("Enter")
                    time.sleep(2.5)

                # Now find password field
                pi = self._find_first(p_sel, timeout=8000)

            if not pi:
                self._log("  Password field not found")
                return False

            # Step 3: Fill password
            pi.click()
            time.sleep(0.3)
            pi.fill("")
            pi.type(password, delay=30)
            time.sleep(0.5)
            self._log("  Password filled")

            # Step 4: Click login button
            login_sel = [
                'button[type="submit"]',
                'button:has-text("Log in")',
                'button:has-text("Log In")',
                'button:has-text("Login")',
                'button:has-text("Sign in")',
                'button:has-text("Continue")',
                'button[name="action"]',
                'input[type="submit"]',
            ]
            login_btn = self._find_first(login_sel, timeout=5000)
            if login_btn:
                login_btn.click()
                self._log("  Clicked Login button")
            else:
                self.page.keyboard.press("Enter")
                self._log("  Pressed Enter to submit")

            time.sleep(3.0)
            return True

        except Exception as e:
            self._log(f"  Auto-fill error: {str(e)[:60]}")
            return False

    # ── Main Run ──
    def _uses_assigned_schedule(self, data: InspectionData) -> bool:
        return data.template_name == "ACE Daily Food Safety Log" and (
            self.account_name.casefold(), data.site_location.casefold()
        ) in {
            ("von02041", "vons 02041 (main)"),
            ("ace_vons_02090", "vons 02090 (main)"),
            ("von02090", "vons 02090 (main)"),
        }

    def run_inspection(self, data: InspectionData, auto_submit: bool = True) -> bool:
        """
        Run full inspection. SafetyCulture sometimes shows a transient
        "An error has occurred" dialog after an answer click; when that happens
        abandon the draft and rerun the same template from the beginning.
        """
        # An uncertain start must not start the same scheduled assignment again.
        max_attempts = 1 if self._uses_assigned_schedule(data) else RUN_RETRY_MAX
        for attempt in range(1, max_attempts + 1):
            if not self._stopped and not self._browser_alive():
                try:
                    self._restart_browser()
                except Exception as e:
                    self.item_errors = [f"Browser relaunch failed: {str(e)[:80]}"]
                    self._log(f"FATAL: {self.item_errors[0]}")
                    return False
            self._verified_audit = None
            self._resume_path = ""
            self.item_errors = []
            self.current_template = data.template_name
            self.current_site = data.site_location
            self.current_question = ""
            self._items_ok = 0
            self._images_uploaded = 0
            self._images_failed = 0

            try:
                if attempt > 1:
                    self._log(
                        f"Retrying same template from beginning "
                        f"({attempt}/{max_attempts}): {data.template_name}"
                    )
                return self._run_inspection_once(data, auto_submit)
            except SafetyCultureTransientError as e:
                self._log(f"SafetyCulture error popup detected ({attempt}/{max_attempts})")
                if attempt >= max_attempts:
                    self.item_errors.append(str(e))
                    stamp = datetime.now().strftime("%H%M%S")
                    ss = self._screenshot_error(f"fatal_{stamp}")
                    self._save_html_dump(f"fatal_{stamp}")
                    self._log(f"FATAL: {str(e)}")
                    send_error_alert(
                        str(e), ss, data.template_name, data.site_location,
                        question=self.current_question,
                        url=self.page.url if self.page else "",
                        details=self.item_errors[:8],
                        account=self.account_name or "default",
                    )
                    logger.exception("Inspection failed after SafetyCulture retries")
                    return False
                self._recover_after_safetyculture_error()
                continue
            except BrowserClosedError as e:
                self._log(f"Browser closed during inspection ({attempt}/{max_attempts})")
                if attempt >= max_attempts or self._stopped:
                    self.item_errors.append(str(e))
                    self._log(f"FATAL: {str(e)}")
                    send_error_alert(
                        str(e), None, data.template_name, data.site_location,
                        question=self.current_question,
                        details=self.item_errors[:8],
                        account=self.account_name or "default",
                    )
                    return False
                # Next loop iteration relaunches the browser and restarts the template.
                continue

        return False

    def _run_inspection_once(self, data: InspectionData, auto_submit: bool = True) -> bool:
        """
        Run full inspection with retry on network errors.
        auto_submit=True: Complete/Submit if no errors (Auto Mode)
        auto_submit=False: Fill only, don't submit (Test Mode)
        """
        self.item_errors = []
        self._items_ok = 0
        self._images_uploaded = 0
        self._images_failed = 0
        submit_started = False
        prev_folder_url = self.template_folder_url
        prev_folder_name = self.template_folder_name
        if getattr(data, "template_folder_url", ""):
            self.template_folder_url = data.template_folder_url.strip()
        if getattr(data, "template_folder_name", ""):
            self.template_folder_name = data.template_folder_name.strip()

        try:
            self._check_state()
            self._dismiss_popups()

            self._with_retry("go_to_inspections", self._go_to_inspections)
            self._check_state()
            self._assigned_ace = self._uses_assigned_schedule(data)
            if self._assigned_ace:
                self._start_new_inspection(data.template_name, use_assigned_schedule=True)
            else:
                self._with_retry("start_inspection", lambda: self._start_new_inspection(data.template_name))
            self._check_state()
            self._require_inspection_page()

            if self._resume_path:
                self._prepare_ace_resume(data)
            else:
                self._fill_header(data)
            self._check_state()

            self._fill_all_items(data.items)
            self._check_state()
            self._dismiss_popups()
            self._require_inspection_page()

            if not auto_submit:
                self._scroll_to_bottom()
                if self.item_errors:
                    self._log(f"Test mode: {len(self.item_errors)} error(s). Check the draft; do not submit.")
                else:
                    self._log("Đã nhập xong. Vui lòng kiểm tra rồi submit thủ công.")
                self._log("  Test mode: không bấm Complete/Submit. Bấm Stop sau khi kiểm tra xong.")
                self._notify_test_done(data)
                # Keep browser open; wait for user to stop.
                while not self._stopped:
                    time.sleep(1)
                return not self.item_errors

            # Auto submit: check errors first
            if self.item_errors:
                err_msg = f"{len(self.item_errors)} error(s) - NOT submitting"
                self._log(f"BLOCKED: {err_msg}")
                for e in self.item_errors[:5]:
                    self._log(f"  - {e}")
                ss = self._screenshot_error("blocked_submit")
                self._save_html_dump("blocked_submit")
                send_error_alert(
                    err_msg, ss, data.template_name, data.site_location,
                    question=self.current_question,
                    url=self.page.url if self.page else "",
                    details=self.item_errors[:8],
                    account=self.account_name or "default",
                )
                if not self._resume_path:
                    self._abandon_current_inspection("blocked_submit")
                return False

            # Safe to submit
            submit_started = True
            self._complete_inspection()
            self._log("Submitted OK")
            return True

        except SafetyCultureTransientError:
            raise
        except StopRequested:
            self._log("Stopped by user")
            return False
        except InspectionPageLost as e:
            self.item_errors.append(str(e))
            self._log(f"BLOCKED: {e}")
            ss = self._screenshot_error("inspection_page_lost")
            self._save_html_dump("inspection_page_lost")
            send_error_alert(
                str(e), ss, data.template_name, data.site_location,
                url=self.page.url, account=self.account_name or "default",
            )
            return False
        except Exception as e:
            # A closed browser before Submit is safe to rerun on a fresh browser.
            # After Submit was clicked it may already be saved, so never rerun then.
            if self._is_browser_closed_error(e) and not submit_started and not self._resume_path:
                self._log(f"  Browser closed: {str(e)[:80]}")
                raise BrowserClosedError(f"Browser closed mid-inspection: {str(e)[:120]}") from e
            ss = self._screenshot_error(f"fatal_{datetime.now().strftime('%H%M%S')}")
            self._save_html_dump(f"fatal_{datetime.now().strftime('%H%M%S')}")
            self._log(f"FATAL: {str(e)}")
            send_error_alert(
                str(e), ss, data.template_name, data.site_location,
                question=self.current_question,
                url=self.page.url if self.page else "",
                details=self.item_errors[:8],
                account=self.account_name or "default",
            )
            logger.exception("Inspection failed")
            if not self._resume_path:
                self._abandon_current_inspection("fatal")
            return False
        finally:
            self.template_folder_url = prev_folder_url
            self.template_folder_name = prev_folder_name

    def verify_inspection_saved(self, template_name: str, data: Optional[InspectionData] = None) -> bool:
        if self._assigned_ace:
            receipt = getattr(self, "_verified_audit", None)
            return bool(receipt and receipt[:2] == (template_name, data.site_location if data else self.current_site))
        self._log("Verifying saved...")
        prev_folder_url = self.template_folder_url
        prev_folder_name = self.template_folder_name
        if data is not None:
            if getattr(data, "template_folder_url", ""):
                self.template_folder_url = data.template_folder_url.strip()
            if getattr(data, "template_folder_name", ""):
                self.template_folder_name = data.template_folder_name.strip()
        try:
            time.sleep(2.0)
            self._go_to_inspections()
            time.sleep(PAGE_LOAD_WAIT)
            found = self.page.locator(f'text="{template_name}"').first
            if found.count() > 0:
                self._log("Verified in list")
                return True
            self._log("Not found in list (may sync later)")
            return False
        finally:
            self.template_folder_url = prev_folder_url
            self.template_folder_name = prev_folder_name

    # ── Navigation ──
    def capture_success_screenshot(self, template_name: str = "") -> Optional[str]:
        """Capture evidence after submit/verify so Telegram can show proof."""
        try:
            os.makedirs(SCREENSHOT_DIR, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_template = re.sub(r"[^A-Za-z0-9_-]+", "_", template_name or "inspection").strip("_")
            safe_template = safe_template[:60] or "inspection"
            path = os.path.join(SCREENSHOT_DIR, f"success_{stamp}_{safe_template}.png")
            self.page.screenshot(path=path)
            self._log(f"    Success screenshot: {path}")
            return path
        except Exception as e:
            self._log(f"    Success screenshot failed: {str(e)[:80]}")
            return None

    def _go_to_inspections(self):
        """Navigate to Templates page and open the correct folder."""
        from config import SC_TEMPLATES_URL
        from autostart import load_autostart_config

        acfg = load_autostart_config()
        # Named account profiles should not inherit the default account's
        # saved template folder. If the profile/CSV does not specify a folder,
        # open the generic Templates page and search there.
        use_global_folder = not self.account_name
        folder_name = self.template_folder_name
        folder_url = self.template_folder_url
        if use_global_folder:
            folder_name = folder_name or acfg.get("template_folder_name", "") or SC_TEMPLATE_FOLDER_NAME
            folder_url = folder_url or acfg.get("template_folder_url", "").strip() or SC_TEMPLATE_FOLDER_URL

        # If a direct folder URL is saved, use it
        target_url = folder_url if folder_url and "safetyculture.com" in folder_url else SC_TEMPLATES_URL
        if folder_url and "safetyculture.com" in folder_url:
            self._log(f"Navigating to saved folder URL...")
            self.page.goto(target_url, timeout=30000)
        else:
            self._log("Navigating to Templates...")
            self.page.goto(target_url, timeout=30000)

        try:
            # Templates list rendered, or bounced to the login page.
            self.page.wait_for_function(
                """() => location.hostname.startsWith('auth.') || location.pathname.includes('/login') ||
                    Array.from(document.querySelectorAll('button'))
                        .some(b => b.offsetParent && /start inspection/i.test(b.innerText))""",
                timeout=20000,
            )
            time.sleep(1)
        except Exception:
            time.sleep(PAGE_LOAD_WAIT + 1)

        # Check login redirect
        if "auth." in self.page.url or "/login" in self.page.url:
            self._log("  Session expired - re-logging in...")
            self.wait_for_login()
            self.page.goto(target_url, timeout=30000)
            time.sleep(PAGE_LOAD_WAIT + 1)

        # If we need to click into a folder
        if folder_name and "/templates" in self.page.url:
            self._log(f"  Opening folder: {folder_name}")
            folder_el = self.page.locator(f'text="{folder_name}"').first
            if folder_el.count() == 0:
                # Try partial match
                folder_el = self.page.locator(f'//*[contains(text(), "{folder_name[:20]}")]').first
            if folder_el.count() > 0:
                folder_el.click()
                time.sleep(PAGE_LOAD_WAIT + 1)
                try:
                    self.page.wait_for_load_state("networkidle", timeout=10000)
                except:
                    pass
                self._log(f"  Folder opened")
            else:
                self._log(f"  ERROR: Template folder not found: '{folder_name}'")
                self._log(f"  URL: {self.page.url}")
                ss = self._screenshot_error("template_folder_not_found")
                self._save_html_dump("template_folder_not_found")
                raise RuntimeError(
                    f"Template folder not found: '{folder_name}'. url='{self.page.url}', screenshot='{ss}'"
                )

        self._log(f"  URL: {self.page.url}")

    def _start_assigned_inspection(self, template_name: str):
        """Select the assigned inspection from the Templates start screen."""
        self._log(f"Opening the scheduled inspection: {template_name}")
        title = re.compile(
            rf"^\s*{re.escape(template_name)}\s*[-\u2010-\u2015\u2212\ufe58\ufe63\uff0d]\s*Complete Daily\s*$", re.I
        )
        matches = self.page.get_by_text(title).filter(visible=True)
        stage = "find assigned card"
        try:
            matches.first.wait_for(state="visible", timeout=10000)
            if matches.count() != 1:
                raise InspectionPageLost("More than one matching ACE assignment; nothing started.")
            stage = "open assigned card"
            matches.click(timeout=5000)
            stage = "find Start or Continue on assignment"
            # The details drawer has no stable container: accept a Start/Continue button
            # whose nearest ancestor holding the assignment title holds no other such button.
            self.page.wait_for_function(
                """(src) => {
                    const act = /^\\s*(Start|Continue) inspection\\s*$/i, title = new RegExp(src, 'i');
                    const vis = e => e.getClientRects().length > 0;
                    document.querySelectorAll('[data-cp-ace-action]')
                        .forEach(e => e.removeAttribute('data-cp-ace-action'));
                    const btns = [...document.querySelectorAll('button, [role="button"]')]
                        .filter(b => vis(b) && act.test(b.innerText));
                    const titles = [...document.body.querySelectorAll('*')].filter(e => vis(e) &&
                        title.test(e.innerText) && ![...e.children].some(c => title.test(c.innerText)));
                    const hits = btns.filter(b => {
                        for (let p = b.parentElement; p; p = p.parentElement)
                            if (titles.some(t => p.contains(t)))
                                return btns.filter(o => p.contains(o)).length === 1;
                        return false;
                    });
                    hits.forEach(b => b.setAttribute('data-cp-ace-action', ''));
                    return hits.length > 0;
                }""",
                arg=title.pattern,
                timeout=10000,
            )
            actions = self.page.locator("[data-cp-ace-action]")
            if actions.count() != 1:
                raise InspectionPageLost("Ambiguous ACE assignment actions; nothing started.")
            existing = actions.inner_text().strip().lower().startswith("continue")
            actions.click(timeout=5000)
            stage = "wait for inspection editor"
            self.page.wait_for_url("**/inspection/audit_*", timeout=NAVIGATION_TIMEOUT,
                                   wait_until="domcontentloaded")
            if existing:
                self._resume_path = urlsplit(self.page.url).path
                self._log("ACE: resuming assigned inspection; preserving existing answers.")
        except PWTimeout as e:
            raise InspectionPageLost(
                f"Could not open the assigned ACE inspection for {self.current_site} ({stage}). "
                "Check the assignment for an existing draft before retrying. Nothing was submitted."
            ) from e

    def _start_new_inspection(self, template_name: str, use_assigned_schedule: bool = False):
        """
        On Templates page (inside folder): find template -> click Start inspection
        """
        self._log(f"Starting: {template_name}")
        self._log(f"  URL: {self.page.url}")

        # Wait for template list to load
        time.sleep(2)

        # Find the template by name
        tmpl = None
        for attempt in range(5):
            tmpl = self.page.locator(f'text="{template_name}"').first
            if tmpl.count() > 0:
                break
            # Try partial
            short = template_name[:25]
            tmpl = self.page.locator(f'//*[contains(text(), "{short}")]').first
            if tmpl.count() > 0:
                break
            time.sleep(2)

        if not tmpl or tmpl.count() == 0:
            self._log(f"  ERROR: Template not found: '{template_name}'")
            self._log(f"  URL: {self.page.url}")
            ss = self._screenshot_error("template_not_found")
            self._save_html_dump("template_not_found")
            raise RuntimeError(f"Template not found: '{template_name}'. url='{self.page.url}', screenshot='{ss}'")

        # Scroll template into view
        tmpl.scroll_into_view_if_needed()
        time.sleep(0.5)

        clicked = False
        start_btn = self._find_template_start_button(template_name)
        if start_btn and start_btn.count() > 0:
            try:
                start_btn.click()
                clicked = True
                self._log("  Clicked Start inspection (matched template row)")
            except Exception as e:
                self._log(f"  WARN: Matched Start click failed: {str(e)[:60]}")

        if not clicked:
            # Try clicking template name first (may open detail/start dialog)
            tmpl.click()
            time.sleep(2)
            # Look for Start button in popup/dialog or page
            start_sels = [
                'button:has-text("Start inspection")',
                'a:has-text("Start inspection")',
                'button:has-text("New inspection")',
                'a:has-text("New inspection")',
                'button:has-text("Start")',
                'button:has-text("Begin")',
            ]
            if not self._click_first_found(start_sels, timeout=8000):
                self._log(f"  ERROR: Start/New inspection button not found for '{template_name}'")
                self._log(f"  URL: {self.page.url}")
                ss = self._screenshot_error("no_start_button")
                self._save_html_dump("no_start_button")
                raise RuntimeError(f"Cannot find Start/New inspection button for '{template_name}'. url='{self.page.url}', screenshot='{ss}'")
            self._log("  Clicked Start inspection (after template click)")

        self._wait_for_inspection_form(template_name, use_assigned_schedule)

    def _notify_test_done(self, data: InspectionData):
        """Telegram ping when a test-mode fill finishes (the browser stays open)."""
        try:
            errors = self.item_errors
            send_inspection_status(
                f"TEST - có {len(errors)} lỗi, chưa submit" if errors else "TEST - đã điền xong, chưa submit",
                data.template_name, data.site_location, account=self.account_name,
                details="; ".join(errors[:3]),
            )
        except Exception as exc:
            self._log(f"  WARN: Telegram test notice failed: {type(exc).__name__}")

    def _wait_for_inspection_form(self, template_name: str, use_assigned_schedule: bool = False):
        # Wait for the editor (or the scheduled-inspection choice) to render.
        # SafetyCulture keeps polling, so networkidle alone always hits its timeout.
        try:
            self.page.wait_for_function(
                """() => /^\\/inspection\\/(new|audit_)/.test(location.pathname) && (
                    !!document.querySelector('[data-anchor$="-item"]') ||
                    /you have \\d+ scheduled inspections? due for this template/i.test(document.body.innerText))""",
                timeout=25000,
            )
            time.sleep(1.5)  # settle redirects from /inspection/new to the audit
        except Exception:
            time.sleep(PAGE_LOAD_WAIT + 3)
            try:
                self.page.wait_for_load_state("networkidle", timeout=15000)
            except:
                pass

        if use_assigned_schedule and self._showing_schedule_choice():
            self._start_assigned_inspection(template_name)
            self._wait_for_inspection_form(template_name)
            return

        self._log(f"  Form URL: {self.page.url}")
        self._require_inspection_page()
        if not self._is_inspection_form_open(template_name):
            self._log(f"  ERROR: Inspection form did not open for '{template_name}'")
            self._log(f"  URL: {self.page.url}")
            self._log(f"  Visible titles: {self._visible_title_debug_texts()}")
            ss = self._screenshot_error("inspection_form_not_open")
            self._save_html_dump("inspection_form_not_open")
            raise RuntimeError(
                f"Inspection form did not open for '{template_name}'. url='{self.page.url}', screenshot='{ss}'"
            )
        self._log("Form opened")

    def _on_inspection_page(self) -> bool:
        path = urlsplit(self.page.url).path if self.page else ""
        return bool(re.fullmatch(r"/inspection/(?:new|audit_[^/]+)/?", path))

    def _require_inspection_page(self):
        if self._resume_path and urlsplit(self.page.url).path != self._resume_path:
            raise InspectionPageLost("ACE draft changed during resume. Nothing submitted.")
        if self._showing_schedule_choice():
            raise InspectionPageLost(
                "SafetyCulture is showing a scheduled inspection choice, not the editor. Nothing was submitted."
            )
        if self._on_inspection_page():
            return
        path = urlsplit(self.page.url).path if self.page else ""
        raise InspectionPageLost(
            f"SafetyCulture left the inspection editor ({path or '/'}). Nothing was submitted."
        )

    def _showing_schedule_choice(self) -> bool:
        path = urlsplit(self.page.url).path if self.page else ""
        return (path.rstrip("/") == "/inspection/new" or path.startswith("/templates")) and self.page.get_by_text(
            re.compile(r"you have \d+ scheduled inspections? due for this template", re.I)
        ).first.is_visible()

    def _is_inspection_form_open(self, template_name: str) -> bool:
        """Best-effort guard to prevent filling on the template list or wrong page."""
        if not self._on_inspection_page():
            return False
        form_indicators = [
            'button:has-text("Complete inspection")',
            'button:has-text("Complete")',
            'button:has-text("Submit")',
            'button:has-text("Add note")',
            'text="Conducted on"',
            'text="Site conducted"',
            'text="Select Your Store"',
        ]
        for selector in form_indicators:
            try:
                loc = self.page.locator(selector).first
                if loc.count() > 0 and loc.is_visible():
                    return self._opened_template_matches(template_name)
            except:
                continue
        return False

    def _find_template_start_button(self, template_name: str) -> Optional[Locator]:
        """
        Find the Start/New inspection button scoped to the smallest visible
        template row/card that contains the requested template name.
        """
        try:
            marker = self.page.evaluate(
                """
                (templateName) => {
                    const normalize = (s) => (s || "")
                        .replace(/\\s+/g, " ")
                        .trim()
                        .toLowerCase();
                    const compact = (s) => normalize(s).replace(/[^a-z0-9]+/g, "");
                    const wanted = normalize(templateName);
                    const wantedCompact = compact(templateName);
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0;
                    };
                    const textOf = (el) => normalize([
                        el.innerText,
                        el.textContent,
                        el.getAttribute("aria-label"),
                        el.getAttribute("title")
                    ].filter(Boolean).join(" "));
                    const isStart = (el) => {
                        const text = textOf(el);
                        return text.includes("start inspection") ||
                            text.includes("new inspection") ||
                            text === "start" ||
                            text === "begin";
                    };
                    const matchesTemplate = (el) => {
                        const text = textOf(el);
                        const textCompact = compact(text);
                        return text === wanted ||
                            text.includes(wanted) ||
                            (wantedCompact.length >= 10 && textCompact.includes(wantedCompact));
                    };
                    const titleNodes = Array.from(document.querySelectorAll(
                        "a,span,p,div,h1,h2,h3,h4,[data-testid],[role='heading']"
                    )).filter((el) => visible(el) && matchesTemplate(el));
                    let bestButton = null;
                    let bestArea = Number.MAX_SAFE_INTEGER;
                    for (const node of titleNodes) {
                        let row = node;
                        for (let depth = 0; depth < 10 && row; depth += 1, row = row.parentElement) {
                            if (!visible(row) || !matchesTemplate(row)) continue;
                            const rect = row.getBoundingClientRect();
                            const area = rect.width * rect.height;
                            if (area <= 0 || area > 450000) continue;
                            const buttons = Array.from(row.querySelectorAll(
                                "button,a,[role='button']"
                            )).filter((btn) => visible(btn) && isStart(btn));
                            if (!buttons.length) continue;
                            if (area < bestArea) {
                                bestButton = buttons[0];
                                bestArea = area;
                            }
                            break;
                        }
                    }
                    if (!bestButton) return "";
                    const id = "cp-template-start-" + Date.now().toString(36) + "-" +
                        Math.random().toString(36).slice(2);
                    bestButton.setAttribute("data-checkpilot-template-start", id);
                    return id;
                }
                """,
                template_name,
            )
            if not marker:
                return None
            loc = self.page.locator(f'[data-checkpilot-template-start="{marker}"]').first
            if loc.count() > 0:
                loc.scroll_into_view_if_needed()
                time.sleep(0.2)
                return loc
        except Exception as e:
            self._log(f"  DEBUG: Template row match failed: {str(e)[:60]}")
        return None

    def _opened_template_matches(self, template_name: str) -> bool:
        try:
            return bool(self.page.evaluate(
                """
                (templateName) => {
                    const normalize = (s) => (s || "")
                        .replace(/\\s+/g, " ")
                        .trim()
                        .toLowerCase();
                    const compact = (s) => normalize(s).replace(/[^a-z0-9]+/g, "");
                    const wantedCompact = compact(templateName);
                    if (!wantedCompact) return true;
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0;
                    };
                    const candidates = Array.from(document.querySelectorAll(
                        "h1,h2,h3,h4,[role='heading'],[data-testid*='title'],header"
                    )).filter(visible);
                    for (const el of candidates) {
                        const textCompact = compact(el.innerText || el.textContent || "");
                        if (textCompact.length >= 8 &&
                            (textCompact.includes(wantedCompact) || wantedCompact.includes(textCompact))) {
                            return true;
                        }
                    }
                    return false;
                }
                """,
                template_name,
            ))
        except:
            return False

    def _visible_title_debug_texts(self) -> str:
        try:
            values = self.page.evaluate(
                """
                () => {
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0;
                    };
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim();
                    return Array.from(document.querySelectorAll(
                        "h1,h2,h3,h4,[role='heading'],[data-testid*='title'],header"
                    ))
                        .filter(visible)
                        .map((el) => normalize(el.innerText || el.textContent || ""))
                        .filter(Boolean)
                        .slice(0, 8);
                }
                """
            )
            return " | ".join(values)
        except:
            return ""

    # ── Fill Header ──
    def _prepare_ace_resume(self, data: InspectionData):
        # Continue can land on the last edited page. Replay navigation on the same audit.
        url = urlsplit(self.page.url)
        params = parse_qsl(url.query, keep_blank_values=True)
        if any(k == "page" and v.isdigit() and int(v) > 1 for k, v in params):
            query = urlencode([(k, "1" if k == "page" else v) for k, v in params])
            self.page.goto(urlunsplit(url._replace(query=query)), wait_until="domcontentloaded")
        self._require_inspection_page()
        date_card = self._find_question_container("Conducted on")
        store = self._find_question_container("Select Your Store")
        if not store or not date_card:
            raise InspectionPageLost("ACE resume: could not identify store/date on the title page.")
        date_text = date_card.evaluate("(e) => [e.innerText,...Array.from(e.querySelectorAll('input'), i=>i.value)].join(' ')")
        def dates(text):
            found = set()
            for raw in re.findall(r"\b(?:\d{4}-\d\d-\d\d|\d{1,2}/\d{1,2}/\d{4}|\d{1,2} [A-Za-z]{3,9} \d{4}|[A-Za-z]{3,9} \d{1,2}, \d{4})(?!\d)", text):
                for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y"):
                    try:
                        found.add(datetime.strptime(raw, fmt).date())
                        break
                    except ValueError:
                        pass
            return found
        draft_dates = dates(date_text)
        if len(draft_dates) != 1 or draft_dates != dates(data.inspection_date):
            raise InspectionPageLost("ACE resume: draft date does not match this run; draft preserved.")
        store_labels = store.evaluate("""e => {
            const picker = e.querySelector('select,input:not([type=hidden]),[role=combobox],[aria-haspopup=listbox]');
            if (picker?.tagName === 'SELECT') return picker.selectedOptions[0]?.text || '';
            if (picker) return picker.value || picker.innerText || '';
            return e.innerText;
        }""")
        ids = set(re.findall(r"\bVONS?\s+(\d{5})\b", store_labels, re.I))
        expected = re.search(r"\d{5}", data.site_location).group()
        if not ids and re.fullmatch(r"(?:select(?: your)? store|select(?: an? option)?|choose a store)?[. …]*", store_labels.strip(), re.I):
            picker = store.get_by_role("combobox").filter(visible=True)
            if picker.count() == 1:
                if picker.evaluate("e => e.tagName") == "SELECT":
                    picker.select_option(label=data.site_location, timeout=3000)
                    selected = picker.locator("option:checked").inner_text()
                else:
                    picker.click()
                    opt = self.page.get_by_role("option", name=data.site_location, exact=True).filter(visible=True)
                    opt.click(timeout=3000)
                    selected = picker.evaluate("e => e.value || e.innerText")
                ids = set(re.findall(r"\bVONS?\s+(\d{5})\b", selected, re.I))
        if ids != {expected}:
            raise InspectionPageLost("ACE resume: draft store is missing or different; draft preserved.")

    def _ace_operation_picker(self, item: InspectionItem) -> Optional[bool]:
        card = self.page.locator(".QuestionCard").filter(has=self.page.get_by_text(item.question, exact=True))
        trigger = card.locator(".select-selected-container").filter(visible=True)
        if not trigger.count():
            return None  # Older versions of the form use a native control.
        if trigger.count() != 1:
            return False
        value = trigger.locator(".select-value")
        label = item.answer.strip()
        menu = card.locator(".select-menu").filter(visible=True)
        if value.get_by_text(label, exact=True).count() and not menu.count():
            return True
        if not value.locator(".Placeholder").count():
            return False
        try:
            if not menu.count():
                trigger.click(timeout=4000)
            search = menu.get_by_placeholder("Search", exact=True)
            search.fill(label, timeout=4000)
            option = menu.locator(".option").filter(has=self.page.get_by_text(label, exact=True))
            option.click(timeout=4000)
            # SafetyCulture renders desktop and mobile copies of the same menu action.
            done = menu.get_by_test_id("select-menu-primary-button").and_(
                menu.get_by_role("button", name="Done", exact=True)
            ).filter(visible=True)
            done.first.click(timeout=4000)
            card.locator(".select-menu").wait_for(state="hidden", timeout=4000)
            value.get_by_text(label, exact=True).first.wait_for(state="visible", timeout=4000)
            return True
        except PWTimeout:
            return False

    def _ace_list_select(self, card: Locator, label: str) -> Optional[bool]:
        """Single-choice response list (ACE times etc.); None when the card has no such list."""
        trigger = card.locator(".select-selected-container").filter(visible=True)
        if trigger.count() != 1:
            return None
        menu = card.locator(".select-menu")
        try:
            trigger.click(timeout=4000)
            search = menu.get_by_placeholder("Search", exact=True)
            if search.count():
                search.fill(label, timeout=4000)
            option = menu.locator(".select-option").filter(has=self.page.get_by_text(label, exact=True))
            option.first.wait_for(state="visible", timeout=4000)
            if option.count() != 1:
                raise PWTimeout("ambiguous option")
            option.click(timeout=4000)
            menu.wait_for(state="hidden", timeout=4000)
            trigger.locator(".select-value").get_by_text(label, exact=True).wait_for(state="visible", timeout=4000)
            return True
        except PWTimeout:
            if menu.filter(visible=True).count():
                self.page.keyboard.press("Escape")
            return False

    def _resume_ace_item(self, item: InspectionItem):
        if item.notes or item.image_paths:
            raise ValueError("cannot reconcile existing media/notes without duplicating evidence")
        key = self._compact_text(item.question)
        if "signature" not in key and (is_no_answer(item.answer) or not item.answer.strip()):
            return
        if key in {"selectyourstore", "conductedon"}:
            return  # Already checked against this audit; never rewrite its identity.
        scope = self._section_scope_for_item(item)
        card = self._find_question_container(item.question, scope, self.current_next_section)
        if not card and item.question_alias:
            card = self._find_question_container(item.question_alias, scope, self.current_next_section)
        if not card:
            raise ValueError("question not found in this section")
        if card.locator('[data-anchor^="calculation-value"]').count():
            return  # Linked answer computed by SafetyCulture; there is nothing to fill.
        state = card.evaluate(self._ACE_ANSWER_STATE_JS)
        if state == "invalid":
            raise ValueError("existing answer is invalid; not overwritten")
        if state == "set":
            return  # Keep whatever is already saved on the draft.
        if "signature" in key and (is_no_answer(item.answer) or not item.answer.strip()):
            raise ValueError("missing signed verification; no signature generated")
        if self._answer_question(item):
            return
        self._log("    Answer not confirmed; retrying once")
        if not self._answer_question(item):
            raise ValueError("answer not verified; draft preserved")

    # "set" when the question card already holds an answer, "invalid" when a
    # typed value fails validation, "" when it is still empty.
    _ACE_ANSWER_STATE_JS = """c => {
        const shown = e => e.offsetParent !== null;
        for (const e of c.querySelectorAll('input:not([type=hidden]):not([type=file]),textarea,select')) {
            if (!shown(e)) continue;
            if (['checkbox', 'radio'].includes(e.type)) { if (e.checked) return 'set'; continue; }
            if (e.tagName === 'SELECT') { if (e.selectedIndex > 0) return 'set'; continue; }
            if (e.value.trim()) return e.validity.valid ? 'set' : 'invalid';
        }
        if (c.querySelector('[aria-checked=true],[aria-pressed=true],[aria-selected=true]')) return 'set';
        if (c.querySelector('img[alt*="signature" i],[data-testid="saved-signature"]')) return 'set';
        const listValue = c.querySelector('.select-selected-container .select-value');
        if (listValue && !listValue.querySelector('.Placeholder') && listValue.innerText.trim()) return 'set';
        // Yes/No style responses only expose selection through a filled inline background.
        for (const b of c.querySelectorAll('button[style]')) {
            const bg = b.style.backgroundColor;
            if (b.innerText.trim() && bg && !/^(rgb\\(255, 255, 255\\)|white|transparent|rgba\\(0, 0, 0, 0\\))$/.test(bg)
                && b.style.color === 'rgb(255, 255, 255)') return 'set';
        }
        for (const e of c.querySelectorAll('[role=combobox]:not(select),button[aria-haspopup=listbox]')) {
            if (!shown(e)) continue;
            const v = (e.value || e.innerText || '').trim();
            if (v && !/^(select|choose)( an?)?( option| answer| response)?[. …]*$/i.test(v)) return 'set';
        }
        return '';
    }"""

    def _fill_header(self, data: InspectionData):
        self._log(f"Header: {data.site_location} | {data.inspection_date}")
        if data.inspection_date:
            self._fill_date(data.inspection_date)
            self._require_inspection_page()
        if data.site_location:
            self._fill_site(data.site_location)
        time.sleep(STEP_DELAY)

    def _fill_date(self, date_str: str):
        di = self._find_first(['input[type="date"]', 'input[aria-label*="date" i]',
                               'input[placeholder*="date" i]'], timeout=3000)
        if di:
            try: di.click(); time.sleep(0.2); di.fill(date_str)
            except: pass

    def _fill_site(self, site: str):
        si = self._find_first(['input[aria-label*="site" i]', 'input[aria-label*="location" i]',
                               'input[placeholder*="site" i]', 'input[placeholder*="location" i]'], timeout=3000)
        if si:
            si.click(); time.sleep(0.2); si.fill(site); time.sleep(0.5)
            opt = self.page.locator(f'[role="option"]:has-text("{site}")').first
            if opt.count() > 0: opt.click()
            else: self.page.keyboard.press("Enter")
            time.sleep(0.3)

    # ── Fill Items ──
    def _fill_all_items(self, items: List[InspectionItem]):
        current_section = ""
        total = len(items)
        self._items_ok = 0
        self._images_uploaded = 0
        self._images_failed = 0
        # Per-page count of CSV rows per question text, so the nth row with a
        # repeated label uploads to the nth matching card on the page.
        page_question_seen = {}

        for idx, item in enumerate(items):
            self._check_state()
            self._require_inspection_page()
            self._dismiss_popups()
            self._require_inspection_page()
            self.current_question = item.question

            # Special command: navigate to next page
            if item.answer.strip().upper() == "NEXTPAGE" or item.question.strip().upper() == "NEXTPAGE":
                self.current_question = "NEXTPAGE"
                self._log(f"  [{idx+1}/{total}] >>> Next Page")
                before = dict(parse_qsl(urlsplit(self.page.url).query)).get("page", "") if self._resume_path else ""
                moved = self._go_next_page()
                page_question_seen = {}
                if self._resume_path and moved:
                    self._require_inspection_page()
                    after = dict(parse_qsl(urlsplit(self.page.url).query)).get("page", "")
                    if before.isdigit() and (not after.isdigit() or int(after) != int(before) + 1):
                        raise InspectionPageLost("ACE resume: next page not confirmed on this draft; no submit.")
                if moved:
                    self._items_ok += 1
                else:
                    self.item_errors.append("Next page button not found")
                    if self._resume_path:
                        break
                continue

            if item.section and item.section != current_section:
                current_section = item.section
                self.current_next_section = self._next_content_section(items, idx, current_section)
                self._log(f"  Section: {current_section}")
                self._scroll_to_section(current_section)
                time.sleep(SCROLL_DELAY)
            self.current_section = current_section or item.section
            question_key = self._compact_text(item.question)
            question_occurrence = page_question_seen.get(question_key, 0)
            page_question_seen[question_key] = question_occurrence + 1

            if self._assigned_ace and item.question.casefold().startswith("what type of operation will occur today"):
                result = self._ace_operation_picker(item)
                if result is False:
                    self.item_errors.append(f"Operation type not confirmed: {item.question}")
                    break  # The following pages depend on this selection.
                if result is True:
                    self._items_ok += 1
                    continue

            if self._resume_path:
                try:
                    self._resume_ace_item(item)
                    self._items_ok += 1
                except ValueError as exc:
                    self.item_errors.append(f"{item.question}: {exc}")
                except PWTimeout:
                    self.item_errors.append(f"{item.question}: control timed out on existing draft")
                continue

            if (
                self._compact_text(self.current_template) == "yummisushisushiricephtesting"
                and self._compact_text(item.question) == "whatisthephofthericeslurry"
            ):
                item.answer = f"{random.randint(393, 400) / 100:.2f}"

            self._log(f"  [{idx+1}/{total}] {item.question[:40]}... -> {item.answer}")

            # Per-item timeout wrapper
            item_start = time.time()
            item_ok = True

            try:
                if not self._answer_question(item):
                    self.item_errors.append(f"Answer failed: {item.question[:50]}")
                    item_ok = False
            except SafetyCultureTransientError:
                raise
            except Exception as e:
                if self._is_browser_closed_error(e):
                    raise
                elapsed = time.time() - item_start
                if elapsed > ITEM_TIMEOUT:
                    self._log(f"    TIMEOUT ({ITEM_TIMEOUT}s) - skipping item")
                else:
                    self._log(f"    Error: {str(e)[:50]}")
                self.item_errors.append(f"Error: {item.question[:40]}: {str(e)[:30]}")
                item_ok = False

            self._require_inspection_page()
            if item.notes:
                try:
                    self._add_note(item)
                except:
                    pass

            if item.image_paths:
                for img in item.image_paths:
                    try:
                        upload_question = self._resolve_image_upload_question(item.question, img)
                        if upload_question != item.question:
                            self._log(f"    Image target: {upload_question[:60]}")
                        self.current_question = upload_question
                        hidden = 0
                        if upload_question == item.question:
                            hidden = self._hide_other_duplicate_cards(upload_question, question_occurrence)
                        try:
                            ok = self._upload_image_for_question(img, upload_question)
                        finally:
                            if hidden:
                                self._restore_hidden_duplicate_cards()
                        if ok:
                            self._images_uploaded += 1
                        elif item.image_required:
                            self.item_errors.append(f"Required image failed: {os.path.basename(img)}")
                            self._images_failed += 1
                            item_ok = False
                        else:
                            self._log(f"    WARN: Optional image skipped")
                            self._images_failed += 1
                    except SafetyCultureTransientError:
                        raise
                    except Exception as e:
                        if self._is_browser_closed_error(e):
                            raise
                        self._log(f"    Upload exception: {str(e)[:40]}")
                        self._images_failed += 1
                        if item.image_required:
                            self.item_errors.append(f"Image error: {os.path.basename(img)}")
                            item_ok = False

            if item_ok:
                self._items_ok += 1

            # Check if item took too long
            if time.time() - item_start > ITEM_TIMEOUT:
                self._log(f"    Item took {time.time()-item_start:.0f}s (slow)")

            time.sleep(STEP_DELAY)

    def _next_content_section(self, items: List[InspectionItem], index: int, current_section: str) -> str:
        for next_item in items[index + 1:]:
            next_section = str(next_item.section or "").strip()
            next_question = str(next_item.question or "").strip().upper()
            next_answer = str(next_item.answer or "").strip().upper()
            if not next_section or next_section == current_section:
                continue
            if next_section.lower() == "navigation" or next_question == "NEXTPAGE" or next_answer == "NEXTPAGE":
                continue
            return next_section
        return ""

    def _section_scope_for_item(self, item: InspectionItem) -> str:
        section = str(item.section or "").strip()
        if not section:
            return ""

        # SafetyCulture title/header fields are often rendered under the page
        # heading instead of a literal "Title Page" section. Keep strict
        # section bounds for numbered/repeated sections, but do not block these
        # unique metadata questions when their CSV section name is synthetic.
        compact = self._compact_text(section)
        synthetic_sections = {
            "titlepage",
            "coverpage",
            "header",
            "general",
            "generalinformation",
            "information",
            "details",
        }
        if compact in synthetic_sections:
            return ""
        return section

    def _answer_question(self, item: InspectionItem) -> bool:
        """
        Find question and answer it. Supports multiple field types:
        - Button (Yes/No/N/A/Safe/etc.): click
        - Text input / number input: type value
        - Dropdown/select: choose option
        - Textarea: fill text
        - Checkbox: tick
        - Datetime picker: set time
        Returns True if successful.
        """
        if not item.answer.strip() or is_no_answer(item.answer):
            if is_no_answer(item.answer):
                self._log("    Skip answer by config")
            return True  # No answer needed

        question_key = self._compact_text(item.question)
        section_scope = self._section_scope_for_item(item)

        # Special handling for SafetyCulture site/store pickers.
        if "siteconducted" in question_key or (
            question_key.startswith("selectyourstore") and "region" not in question_key
        ):
            return self._select_site(item.answer, item.question, item.question_alias)

        # Special handling for "Conducted on" datetime picker.
        if "conducted on" in item.question.lower():
            return self._set_conducted_time(item.answer)

        # Special handling for signature pads.
        if "signature" in question_key:
            return self._answer_signature(
                item.question, item.answer, item.question_alias,
                section_scope, self.current_next_section,
            )

        # Special handling for checkbox items (answer = TRUE means tick the checkbox)
        if item.answer.strip().upper() == "TRUE":
            return self._tick_checkbox(
                item.question, section_scope, item.question_alias,
                self.current_next_section,
            )

        container = self._find_question_container(item.question, section_scope, self.current_next_section)
        # Fallback: try alias
        if not container and item.question_alias:
            container = self._find_question_container(
                item.question_alias, section_scope, self.current_next_section,
            )

        if not container:
            self._log(f"    WARN: Question not found on page")
            return False

        if self._assigned_ace:
            picked = self._ace_list_select(container, item.answer.strip())
            if picked is not None:
                self._log(f"    {'Selected' if picked else 'WARN: List option not confirmed'}: {item.answer}")
                return picked

        # Strategy 1: Try clicking a button answer (Yes/No/N/A etc.)
        if self._try_click_answer(container, item.answer):
            return True

        # Strategy 2: If answer is a number, fill input directly (skip dropdown)
        answer_stripped = item.answer.strip()
        is_numeric = False
        try:
            float(answer_stripped)
            is_numeric = True
        except ValueError:
            pass

        time_input = self._assigned_ace and container.locator(
            'input[placeholder="Enter time"]').filter(visible=True).count() == 1
        if is_numeric or time_input:
            if self._try_fill_input(container, item.answer):
                return True

        # Strategy 3: Try selecting from dropdown
        if not is_numeric and self._try_select_dropdown(container, item.answer):
            return True

        # Strategy 4: Try filling an input field (text)
        if not is_numeric and self._try_fill_input(container, item.answer):
            return True

        # Strategy 5: Try filling a textarea
        if self._try_fill_textarea(container, item.answer):
            return True

        self._log(f"    WARN: Could not answer '{item.question[:40]}' with '{item.answer}'")
        return False

    def _set_conducted_time(self, time_value: str) -> bool:
        """
        Handle SafetyCulture's 'Conducted on' datetime field.
        Click the field to open calendar+time picker, then click the time value.
        time_value format: "6:00 AM" or "1:00 PM" etc.
        """
        try:
            # Find and click the Conducted on input to open picker
            conducted = self.page.locator('text="Conducted on"').first
            if conducted.count() == 0:
                self._log("    Conducted on not visible; using SafetyCulture default")
                return True

            conducted.scroll_into_view_if_needed()
            time.sleep(0.3)

            # Click the input field to open the date/time picker
            dt_input = conducted.locator("xpath=following::input[1]").first
            if dt_input.count() == 0:
                dt_input = self.page.locator('input[placeholder*="date"], input[placeholder*="Enter date"]').first

            if dt_input.count() > 0:
                dt_input.click()
                time.sleep(1)

                # Time picker is a list on the right side; find and click the time.
                # Format in picker: "6:00 AM" or "6:00 PM"
                time_option = self.page.locator(f'text="{time_value}"').first
                if time_option.count() == 0:
                    # Try without space: "6:00AM"
                    time_option = self.page.locator(f'text=/{time_value.replace(" ", "")}/i').first

                if time_option.count() > 0:
                    time_option.click()
                    time.sleep(0.5)
                    # Click somewhere else to close picker
                    self.page.keyboard.press("Escape")
                    time.sleep(0.3)
                    self._log(f"    Set time: {time_value}")
                    return True
                else:
                    # Close picker without selecting
                    self.page.keyboard.press("Escape")
                    self._log(f"    WARN: Time '{time_value}' not found in picker; using default")
                    return True

            self._log("    WARN: Conducted on input not found; using default")
            return True
        except Exception as e:
            self._log(f"    WARN: Conducted on skipped: {str(e)[:40]}")
            try:
                self.page.keyboard.press("Escape")
            except:
                pass
            return True

    def _tick_checkbox(self, question: str, section: str = "", alias: str = "", next_section: str = "") -> bool:
        """Tick a checkbox next to a question text."""
        try:
            container = self._find_question_container(question, section, next_section)
            if not container and alias:
                container = self._find_question_container(alias, section, next_section)
            if container and self._click_checkbox_in_container(container):
                self._log(f"    Checkbox ticked (section)")
                return True

            q_el = self.page.locator(f'text="{question[:50]}"').first
            if q_el.count() == 0:
                short = question[:30]
                q_el = self.page.locator(f'text=/{short}/i').first
            if q_el.count() == 0:
                self._log(f"    WARN: Checkbox question not found")
                return False

            q_el.scroll_into_view_if_needed()
            time.sleep(0.3)

            # Look for checkbox near the question
            # Try: checkbox before the text (common pattern)
            checkbox = q_el.locator("xpath=preceding-sibling::input[@type='checkbox']").first
            if checkbox.count() == 0:
                checkbox = q_el.locator("xpath=../input[@type='checkbox']").first
            if checkbox.count() == 0:
                checkbox = q_el.locator("xpath=ancestor::label//input[@type='checkbox']").first
            if checkbox.count() == 0:
                # SafetyCulture uses custom checkboxes; look for clickable container.
                checkbox = q_el.locator("xpath=preceding-sibling::*[contains(@class,'check') or @role='checkbox']").first
            if checkbox.count() == 0:
                checkbox = q_el.locator("xpath=../*[contains(@class,'check') or @role='checkbox']").first
            if checkbox.count() == 0:
                # Try clicking the label/text itself (some checkboxes toggle on label click)
                parent = q_el.locator("xpath=ancestor::*[contains(@class,'check') or @role='checkbox']").first
                if parent.count() > 0:
                    parent.click()
                    time.sleep(0.3)
                    self._log(f"    Checkbox ticked (parent)")
                    return True
                # Last resort: click the text element itself
                q_el.click()
                time.sleep(0.3)
                self._log(f"    Checkbox ticked (text click)")
                return True

            if checkbox.count() > 0:
                checkbox.click()
                time.sleep(0.3)
                self._log(f"    Checkbox ticked")
                return True

            return False
        except Exception as e:
            self._log(f"    Checkbox error: {str(e)[:40]}")
            return False

    def _click_checkbox_in_container(self, container: Locator) -> bool:
        try:
            handle = container.evaluate_handle(
                """
                (root) => {
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0;
                    };
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim().toLowerCase();
                    const candidates = Array.from(root.querySelectorAll(
                        "input[type='checkbox'], [role='checkbox'], label, button, " +
                        "[class*='checkbox' i], [class*='check' i], [aria-checked]"
                    ))
                        .filter(visible)
                        .filter((el) => {
                            const text = normalize(el.innerText || el.textContent || "");
                            if (/add note|attach media|create action|next page|previous page/.test(text)) return false;
                            const rect = el.getBoundingClientRect();
                            if (rect.width > 260 || rect.height > 120) return false;
                            return true;
                        })
                        .map((el) => {
                            const rect = el.getBoundingClientRect();
                            const tag = el.tagName.toLowerCase();
                            const role = normalize(el.getAttribute("role") || "");
                            const cls = normalize(el.getAttribute("class") || "");
                            const checked = el.checked === true ||
                                normalize(el.getAttribute("aria-checked") || "") === "true" ||
                                /checked|selected|active/.test(cls);
                            const priority =
                                checked ? 0 :
                                tag === "input" ? 1 :
                                role === "checkbox" ? 2 :
                                /checkbox|check/.test(cls) ? 3 :
                                4;
                            return { el, priority, left: rect.left, top: rect.top, area: rect.width * rect.height };
                        })
                        .sort((a, b) => (a.priority - b.priority) || (a.left - b.left) || (a.top - b.top) || (a.area - b.area));
                    return candidates.length ? candidates[0].el : null;
                }
                """
            )
            checkbox = handle.as_element()
            if checkbox:
                return self._click_element(checkbox)
        except:
            pass
        return False

    def _select_site(self, site_name: str, question: str = "Site conducted", alias: str = "") -> bool:
        """Handle SafetyCulture's site/store picker dropdown."""
        try:
            label = "Store" if "store" in (question or "").lower() else "Site"
            container = self._find_question_container(question) if question else None
            if not container and alias:
                container = self._find_question_container(alias)

            if container and self._try_select_dropdown(container, site_name):
                self._log(f"    {label} selected: {site_name}")
                return True

            # Fallback for older SafetyCulture site fields outside the question
            # container. Search by the label, open the nearest combobox, then
            # select an option from the global dropdown portal.
            label_text = question or "Site conducted"
            q_el = self.page.get_by_text(label_text[:60], exact=False).first
            if q_el.count() > 0:
                q_el.scroll_into_view_if_needed()
                time.sleep(0.3)
                control = q_el.locator(
                    "xpath=following::*[@role='combobox' or contains(@class,'select') or "
                    "contains(@aria-label,'Site') or contains(@aria-label,'Store') or "
                    "contains(text(),'Select')][1]"
                ).first
                if control.count() > 0 and control.is_visible():
                    control.click()
                    time.sleep(0.6)

            for term in self._dropdown_search_terms(site_name):
                search = self.page.locator(
                    'input[placeholder*="Search"], input[placeholder*="search"], '
                    'input[type="search"], input[role="combobox"]'
                ).first
                if search.count() > 0 and search.is_visible():
                    try:
                        search.fill("")
                        search.type(term, delay=30)
                        time.sleep(0.8)
                    except:
                        pass
                if self._select_open_dropdown_option(site_name, timeout=2.5):
                    self._log(f"    {label} selected: {site_name}")
                    return True
                try:
                    self.page.keyboard.press("Enter")
                    time.sleep(0.5)
                    if container and self._verify_container_has_answer(container, site_name):
                        self._log(f"    {label} selected: {site_name}")
                        return True
                except:
                    pass

            self._log(f"    WARN: {label} option not found: {site_name}")
            return False
        except Exception as e:
            self._log(f"    Site select error: {str(e)[:40]}")
            return False

    def _answer_signature(self, question: str, value: str, alias: str = "", section: str = "", next_section: str = "") -> bool:
        """Fill a signature question by typing the name and drawing on the pad."""
        container = self._find_question_container(question, section, next_section)
        if not container and alias:
            container = self._find_question_container(alias, section, next_section)

        filled_name = False
        if container and str(value or "").strip():
            filled_name = self._try_fill_signature_text(container, value)

        target = self._find_signature_target(question, alias, section, next_section)
        if not target:
            opened = self._open_signature_control(question, alias, container)
            time.sleep(0.6)
            if opened and self._click_draw_signature_option():
                self._log("    Clicked Draw signature")
                time.sleep(1.0)
            target = self._find_signature_target(question, alias, section, next_section)

        if target and self._draw_signature_on_target(target):
            self._confirm_signature_dialog()
            if filled_name:
                self._log(f"    Signature name filled: {value}")
            self._log("    Signature drawn")
            return True

        if filled_name:
            self._log(f"    Signature name filled: {value}")
            self._log("    WARN: Signature pad not found")
            return True

        self._log("    WARN: Signature field not found")
        return False

    def _try_fill_signature_text(self, container: Locator, value: str) -> bool:
        selectors = [
            'input[aria-label*="name" i]',
            'input[placeholder*="name" i]',
            'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="file"])',
            'textarea',
        ]
        for sel in selectors:
            fields = container.locator(sel)
            for i in range(min(fields.count(), 3)):
                field = fields.nth(i)
                try:
                    if not field.is_visible():
                        continue
                    role = (field.get_attribute("role") or "").lower()
                    input_type = (field.get_attribute("type") or "").lower()
                    if role == "combobox" or input_type in ("search", "button", "submit"):
                        continue
                    field.scroll_into_view_if_needed()
                    field.click()
                    time.sleep(0.2)
                    field.fill("")
                    field.type(value, delay=30)
                    self.page.keyboard.press("Tab")
                    time.sleep(0.2)
                    return self._verify_input_value(field, value)
                except:
                    continue
        return False

    def _find_signature_target(self, question: str, alias: str = "", section: str = "", next_section: str = ""):
        try:
            handle = self.page.evaluate_handle(
                """
                ({question, alias, section, nextSection}) => {
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim().toLowerCase();
                    const compact = (s) => normalize(s).replace(/[^a-z0-9]+/g, "");
                    const wanted = compact(question);
                    const wantedAlias = compact(alias);
                    const wantedSection = compact(section);
                    const wantedNextSection = compact(nextSection);
                    const partial = normalize(question).split(" ").filter(Boolean).slice(0, 7).join(" ");
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width >= 40 &&
                            rect.height >= 30 &&
                            rect.bottom >= 0 &&
                            rect.top <= window.innerHeight &&
                            rect.right >= 0 &&
                            rect.left <= window.innerWidth;
                    };
                    const textOf = (el) => normalize([
                        el.innerText,
                        el.textContent,
                        el.getAttribute("aria-label"),
                        el.getAttribute("title"),
                        el.getAttribute("data-testid"),
                    ].filter(Boolean).join(" "));
                    const matchesQuestion = (el) => {
                        const text = textOf(el);
                        const cmp = compact(text);
                        return (wanted && cmp.includes(wanted)) ||
                            (wantedAlias && cmp.includes(wantedAlias)) ||
                            (partial && text.includes(partial));
                    };
                    const matchesSection = (el) => {
                        if (!wantedSection) return true;
                        let node = el;
                        for (let depth = 0; node && node !== document.body && depth < 10; depth += 1, node = node.parentElement) {
                            if (compact(node.innerText || node.textContent || "").includes(wantedSection)) return true;
                        }
                        return false;
                    };
                    const belowNextSection = (el) => {
                        if (!wantedNextSection) return false;
                        const rect = el.getBoundingClientRect();
                        const heads = Array.from(document.querySelectorAll("h1,h2,h3,h4,[role='heading'],label,span,p,div,[data-testid]"))
                            .filter(visible)
                            .map((node) => ({ node, rect: node.getBoundingClientRect(), cmp: compact(node.innerText || node.textContent || "") }))
                            .filter((c) => c.cmp.includes(wantedNextSection) && c.rect.top > -100)
                            .sort((a, b) => a.rect.top - b.rect.top);
                        if (!heads.length) return false;
                        return rect.top >= heads[0].rect.top - 10;
                    };
                    const targetSelector = [
                        "canvas",
                        "[data-testid*='signature-pad' i]",
                        "[data-testid*='signature_canvas' i]",
                        "[data-testid*='signature-canvas' i]",
                        "[class*='signature-pad' i]",
                        "[class*='signature_canvas' i]",
                        "[class*='signature-canvas' i]",
                        "[aria-label*='signature pad' i]",
                        "[title*='signature pad' i]"
                    ].join(",");
                    const signatureTargetsIn = (root) => [root, ...Array.from(root.querySelectorAll(targetSelector))]
                        .filter(visible)
                        .map((el) => {
                            const rect = el.getBoundingClientRect();
                            const tag = el.tagName.toLowerCase();
                            const text = textOf(el);
                            const meta = `${el.className || ""} ${el.getAttribute("data-testid") || ""} ${el.getAttribute("aria-label") || ""}`;
                            const hasCanvas = !!el.querySelector("canvas");
                            const menuText = /\\b(add signature|draw signature|upload signature)\\b/i.test(text);
                            const looksSignature = tag === "canvas" ||
                                hasCanvas ||
                                /signature[-_ ]?(pad|canvas)|signing[-_ ]?(pad|canvas)|draw[-_ ]?area/i.test(meta);
                            return { el, rect, tag, hasCanvas, menuText, looksSignature };
                        })
                        .filter((c) => c.looksSignature && !c.menuText && c.rect.width >= 180 && c.rect.height >= 90)
                        .sort((a, b) => {
                            if (a.tag === "canvas" && b.tag !== "canvas") return -1;
                            if (a.tag !== "canvas" && b.tag === "canvas") return 1;
                            if (a.hasCanvas && !b.hasCanvas) return -1;
                            if (!a.hasCanvas && b.hasCanvas) return 1;
                            return (a.rect.width * a.rect.height) - (b.rect.width * b.rect.height);
                        })
                        .map((c) => c.el);

                    const dialogs = Array.from(document.querySelectorAll("[role='dialog'], [class*='modal']"))
                        .filter(visible);
                    for (const dialog of dialogs) {
                        const targets = signatureTargetsIn(dialog);
                        if (targets.length) return targets[0];
                    }

                    const matches = Array.from(document.querySelectorAll("body *"))
                        .filter((el) => visible(el) && matchesQuestion(el))
                        .map((el) => {
                            const rect = el.getBoundingClientRect();
                            return { el, len: textOf(el).length, area: rect.width * rect.height };
                        })
                        .sort((a, b) => (a.len - b.len) || (a.area - b.area));

                    for (const match of matches) {
                        let node = match.el;
                        for (let depth = 0; node && node !== document.body && depth < 9; depth += 1, node = node.parentElement) {
                            if (!visible(node)) continue;
                            if (!matchesSection(node)) continue;
                            if (belowNextSection(node)) continue;
                            const rect = node.getBoundingClientRect();
                            if (rect.height > 900 || rect.width > 1300) break;
                            const targets = signatureTargetsIn(node);
                            if (targets.length) return targets[0];
                        }
                    }

                    const fallback = signatureTargetsIn(document.body)
                        .filter((el) => {
                            const rect = el.getBoundingClientRect();
                            return rect.top >= 0 && rect.top <= window.innerHeight;
                        });
                    return fallback.length ? fallback[0] : null;
                }
                """,
                {"question": question, "alias": alias, "section": section, "nextSection": next_section},
            )
            return handle.as_element()
        except:
            return None

    def _click_draw_signature_option(self) -> bool:
        try:
            handle = self.page.evaluate_handle(
                """
                () => {
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim();
                    const lower = (s) => normalize(s).toLowerCase();
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0 &&
                            rect.bottom >= 0 &&
                            rect.top <= window.innerHeight &&
                            rect.right >= 0 &&
                            rect.left <= window.innerWidth;
                    };
                    const textOf = (el) => normalize([
                        el.innerText,
                        el.textContent,
                        el.getAttribute("aria-label"),
                        el.getAttribute("title"),
                        el.getAttribute("data-testid"),
                    ].filter(Boolean).join(" "));
                    const scopes = Array.from(document.querySelectorAll("[role='dialog'], [class*='modal']"))
                        .filter(visible);
                    scopes.push(document.body);
                    for (const scope of scopes) {
                        const candidates = Array.from(scope.querySelectorAll(
                            "button,a,[role='button'],[role='menuitem'],[tabindex],[aria-label],[data-testid],div,span"
                        ))
                            .filter(visible)
                            .map((el) => {
                                const rect = el.getBoundingClientRect();
                                const text = lower(textOf(el));
                                const exact = text === "draw signature";
                                const draw = /\\bdraw signature\\b/.test(text);
                                const upload = /\\bupload signature\\b/.test(text);
                                return { el, rect, text, exact, draw, upload };
                            })
                            .filter((c) => c.draw && !c.upload)
                            .filter((c) => c.rect.width <= 500 && c.rect.height <= 180)
                            .sort((a, b) => {
                                if (a.exact && !b.exact) return -1;
                                if (!a.exact && b.exact) return 1;
                                return (a.rect.width * a.rect.height) - (b.rect.width * b.rect.height);
                            });
                        if (candidates.length) return candidates[0].el;
                    }
                    return null;
                }
                """
            )
            option = handle.as_element()
            if option:
                return self._click_element(option)
        except:
            pass
        return False

    def _open_signature_control(self, question: str, alias: str = "", container: Optional[Locator] = None) -> bool:
        try:
            root = container.evaluate_handle("(el) => el") if container else None
            handle = self.page.evaluate_handle(
                """
                ({question, alias, root}) => {
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim().toLowerCase();
                    const compact = (s) => normalize(s).replace(/[^a-z0-9]+/g, "");
                    const wanted = compact(question);
                    const wantedAlias = compact(alias);
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0 &&
                            rect.bottom >= 0 &&
                            rect.top <= window.innerHeight;
                    };
                    const textOf = (el) => normalize([
                        el.innerText,
                        el.textContent,
                        el.getAttribute("aria-label"),
                        el.getAttribute("title"),
                        el.getAttribute("data-testid"),
                    ].filter(Boolean).join(" "));
                    const roots = [];
                    if (root) roots.push(root);
                    roots.push(document.body);
                    for (const scope of roots) {
                        const candidates = Array.from(scope.querySelectorAll(
                            "button,[role='button'],[tabindex],[data-testid],[aria-label],canvas,[class*='signature' i]"
                        ))
                            .filter(visible)
                            .map((el) => {
                                const rect = el.getBoundingClientRect();
                                const text = textOf(el);
                                const cmp = compact(text);
                                const isSignature = /signature|sign here|tap to sign|add signature|draw/i.test(text) ||
                                    /signature/i.test(`${el.className || ""} ${el.getAttribute("data-testid") || ""}`);
                                const nearQuestion = (wanted && compact(scope.innerText || "").includes(wanted)) ||
                                    (wantedAlias && compact(scope.innerText || "").includes(wantedAlias));
                                return { el, rect, text, cmp, isSignature, nearQuestion };
                            })
                            .filter((c) => c.isSignature || c.nearQuestion)
                            .filter((c) => !/complete inspection|submit|next page|previous page|add note|attach media/i.test(c.text))
                            .filter((c) => c.rect.width <= 900 && c.rect.height <= 260)
                            .sort((a, b) => {
                                if (a.isSignature && !b.isSignature) return -1;
                                if (!a.isSignature && b.isSignature) return 1;
                                return (a.rect.width * a.rect.height) - (b.rect.width * b.rect.height);
                            });
                        if (candidates.length) return candidates[0].el;
                    }
                    return null;
                }
                """,
                {"question": question, "alias": alias, "root": root},
            )
            element = handle.as_element()
            if element and self._click_element(element):
                self._log("    Opened signature pad")
                return True
        except:
            pass
        return False

    def _draw_signature_on_target(self, target) -> bool:
        try:
            handle = target.evaluate_handle(
                """
                (el) => {
                    if (el.tagName && el.tagName.toLowerCase() === "canvas") return el;
                    const canvas = el.querySelector && el.querySelector("canvas");
                    return canvas || el;
                }
                """
            )
            draw_target = handle.as_element() or target
        except:
            draw_target = target

        try:
            draw_target.scroll_into_view_if_needed(timeout=3000)
        except:
            pass
        try:
            drawable = draw_target.evaluate(
                """
                (el) => {
                    const tag = el.tagName ? el.tagName.toLowerCase() : "";
                    const rect = el.getBoundingClientRect();
                    const text = (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim().toLowerCase();
                    const meta = `${el.className || ""} ${el.getAttribute("data-testid") || ""} ${el.getAttribute("aria-label") || ""}`.toLowerCase();
                    if (/\\b(add signature|draw signature|upload signature)\\b/.test(text)) return false;
                    if (tag === "canvas") return rect.width >= 120 && rect.height >= 70;
                    return rect.width >= 220 &&
                        rect.height >= 100 &&
                        /signature[-_ ]?(pad|canvas)|signing[-_ ]?(pad|canvas)|draw[-_ ]?area/.test(meta);
                }
                """
            )
            if not drawable:
                return False
        except:
            return False

        try:
            before = draw_target.evaluate(
                "(el) => el.tagName && el.tagName.toLowerCase() === 'canvas' ? el.toDataURL() : ''"
            )
        except:
            before = ""
        box = draw_target.bounding_box()
        if not box or box["width"] < 80 or box["height"] < 45:
            return False

        left = box["x"] + max(18, box["width"] * 0.12)
        right = box["x"] + min(box["width"] - 18, box["width"] * 0.88)
        mid_y = box["y"] + min(max(box["height"] * 0.58, 28), box["height"] - 18)
        points = []
        for i in range(10):
            t = i / 9
            x = left + (right - left) * t
            y = mid_y + ([0, -5, 4, -3, 5, -4, 3, -2, 2, 0][i])
            points.append((x, y))

        self.page.mouse.move(points[0][0], points[0][1])
        self.page.mouse.down()
        for x, y in points[1:]:
            self.page.mouse.move(x, y)
            time.sleep(0.03)
        self.page.mouse.up()
        time.sleep(0.5)

        try:
            after = draw_target.evaluate(
                "(el) => el.tagName && el.tagName.toLowerCase() === 'canvas' ? el.toDataURL() : ''"
            )
            if before and after:
                return before != after
        except:
            pass
        return not before

    def _confirm_signature_dialog(self) -> bool:
        return self._click_dialog_button([
            'button:has-text("Done")',
            'button:has-text("Save")',
            'button:has-text("Apply")',
            'button:has-text("Confirm")',
            'button:has-text("OK")',
        ])

    def _try_click_answer(self, container: Locator, answer: str) -> bool:
        """Try to click a button/radio answer in the container."""
        al = answer.lower().strip()
        label_map = {
            "yes": ["Yes", "YES"], "no": ["No", "NO"],
            "n/a": ["N/A", "NA", "Not Applicable"], "not applicable": ["N/A", "NA"],
            "safe": ["Safe", "SAFE"], "unsafe": ["Unsafe", "UNSAFE", "At Risk", "Fail"],
            "at risk": ["At Risk", "Unsafe", "Fail"],
            "compliant": ["Compliant", "COMPLIANT", "Pass"],
            "non-compliant": ["Non-Compliant", "Non-compliant", "Fail"],
            "pass": ["Pass", "PASS", "Yes"], "fail": ["Fail", "FAIL", "No"],
            "good": ["Good", "Satisfactory"], "satisfactory": ["Satisfactory", "Good"],
            "unsatisfactory": ["Unsatisfactory", "Fail"],
            "acceptable": ["Acceptable", "Pass"], "not acceptable": ["Not Acceptable", "Fail"],
        }
        labels = label_map.get(al, [answer])
        for label in labels:
            btn = container.locator(
                f'button:has-text("{label}"), [role="button"]:has-text("{label}"), '
                f'[role="radio"]:has-text("{label}"), label:has-text("{label}")').first
            if btn.count() > 0:
                for attempt in range(2):
                    try:
                        btn.scroll_into_view_if_needed()
                        btn.click()
                        time.sleep(0.5)
                        state = self._verify_button_answer(btn, label)
                        if state is False and attempt == 0:
                            self._log(f"    Verify retry: {label}")
                            continue
                        if state is False:
                            self._log(f"    WARN: Click verify failed: {label}")
                            return False
                        suffix = " (verified)" if state is True else ""
                        self._log(f"    Clicked: {label}{suffix}")
                        return True
                    except SafetyCultureTransientError:
                        raise
                    except:
                        continue
        return False

    def _try_fill_input(self, container: Locator, value: str) -> bool:
        """Try to fill a text/number input field in the container."""
        input_sels = [
            'input[type="number"]',
            'input[type="text"]',
            'input[type="tel"]',
            'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="file"])',
        ]
        for sel in input_sels:
            inp = container.locator(sel).first
            if inp.count() > 0:
                try:
                    if not inp.is_visible():
                        continue
                    inp.scroll_into_view_if_needed()
                    inp.click()
                    time.sleep(0.2)
                    inp.fill("")
                    inp.type(value, delay=30)
                    time.sleep(0.3)
                    # Press Tab to trigger validation/blur
                    self.page.keyboard.press("Tab")
                    time.sleep(0.2)
                    if not self._verify_input_value(inp, value):
                        self._log(f"    WARN: Input verify failed: {value}")
                        return False
                    self._log(f"    Filled input: {value}")
                    return True
                except SafetyCultureTransientError:
                    raise
                except:
                    continue
        return False

    def _try_select_dropdown(self, container: Locator, value: str) -> bool:
        """Try to select a value from a dropdown/select in the container."""
        # Native select
        sel = container.locator('select').first
        if sel.count() > 0:
            try:
                sel.select_option(label=value)
                if not self._verify_select_value(sel, value):
                    self._log(f"    WARN: Select verify failed: {value}")
                    return False
                self._log(f"    Selected: {value}")
                return True
            except:
                pass

        # Custom dropdown: look for input with search/select behavior.
        # SafetyCulture uses inputs that open dropdown on click
        dropdown_inputs = container.locator(
            'input[role="combobox"], input[aria-autocomplete], '
            'input[placeholder*="Select"], input[placeholder*="Search"], input[type="search"]'
        )
        for i in range(min(dropdown_inputs.count(), 4)):
            inp = dropdown_inputs.nth(i)
            try:
                if not inp.is_visible():
                    continue
                inp.scroll_into_view_if_needed()
                inp.click()
                time.sleep(0.5)
                for term in self._dropdown_search_terms(value):
                    try:
                        inp.fill("")
                        inp.type(term, delay=30)
                    except:
                        try:
                            self.page.keyboard.press("Control+A")
                            self.page.keyboard.type(term, delay=30)
                        except:
                            pass
                    time.sleep(0.8)
                    if self._select_open_dropdown_option(value, timeout=2.5):
                        time.sleep(0.3)
                        suffix = " (verified)" if self._verify_container_has_answer(container, value) else ""
                        self._log(f"    Dropdown selected: {value}{suffix}")
                        return True
                    try:
                        self.page.keyboard.press("Enter")
                        time.sleep(0.4)
                        if self._verify_container_has_answer(container, value):
                            self._log(f"    Dropdown selected: {value} (verified)")
                            return True
                    except:
                        pass
            except:
                continue
        if dropdown_inputs.count() > 0:
            self._log(f"    WARN: Dropdown option not found: {value}")

        # Custom dropdown (click trigger to open)
        dropdown_triggers = [
            '[role="combobox"]',
            '[class*="dropdown"]',
            '[class*="select"]',
            'button[aria-haspopup]',
        ]
        for trigger_sel in dropdown_triggers:
            triggers = container.locator(trigger_sel)
            for i in range(min(triggers.count(), 4)):
                trigger = triggers.nth(i)
                try:
                    if not trigger.is_visible():
                        continue
                    trigger.scroll_into_view_if_needed()
                    trigger.click()
                    time.sleep(0.5)
                    if self._select_open_dropdown_option(value, timeout=2.0):
                        time.sleep(0.3)
                        suffix = " (verified)" if self._verify_container_has_answer(container, value) else ""
                        self._log(f"    Dropdown trigger selected: {value}{suffix}")
                        return True
                    for term in self._dropdown_search_terms(value):
                        self.page.keyboard.press("Control+A")
                        self.page.keyboard.type(term, delay=30)
                        time.sleep(0.8)
                        if self._select_open_dropdown_option(value, timeout=2.5):
                            time.sleep(0.3)
                            suffix = " (verified)" if self._verify_container_has_answer(container, value) else ""
                            self._log(f"    Dropdown trigger selected: {value}{suffix}")
                            return True
                        self.page.keyboard.press("Enter")
                        time.sleep(0.4)
                        if self._verify_container_has_answer(container, value):
                            self._log(f"    Dropdown trigger selected: {value} (verified)")
                            return True
                except:
                    continue
        self._log(f"    WARN: Dropdown option not found after typing: {value}")
        return False

    def _dropdown_search_terms(self, value: str) -> List[str]:
        raw = str(value or "").strip()
        terms = [raw]
        no_paren = re.sub(r"\s*\([^)]*\)\s*", " ", raw).strip()
        if no_paren and no_paren != raw:
            terms.append(no_paren)
        tokens = re.findall(r"[A-Za-z0-9]+", no_paren or raw)
        for size in (3, 2):
            if len(tokens) >= size:
                terms.append(" ".join(tokens[:size]))
        for digits in re.findall(r"\b\d{3,6}\b", raw):
            terms.append(digits)
        deduped = []
        seen = set()
        for term in terms:
            key = term.lower()
            if term and key not in seen:
                deduped.append(term)
                seen.add(key)
        return deduped

    def _select_open_dropdown_option(self, value: str, timeout: float = 3.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                handle = self.page.evaluate_handle(
                    """
                    (value) => {
                        const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim();
                        const lower = (s) => normalize(s).toLowerCase();
                        const compact = (s) => lower(s).replace(/[^a-z0-9]+/g, "");
                        const wanted = lower(value);
                        const wantedCompact = compact(value);
                        const wantedDigits = (value.match(/\\d{3,6}/g) || []);
                        const visible = (el) => {
                            const style = window.getComputedStyle(el);
                            const rect = el.getBoundingClientRect();
                            return style.display !== "none" &&
                                style.visibility !== "hidden" &&
                                rect.width > 0 &&
                                rect.height > 0 &&
                                rect.bottom >= 0 &&
                                rect.top <= window.innerHeight &&
                                rect.right >= 0 &&
                                rect.left <= window.innerWidth;
                        };
                        const textOf = (el) => normalize([
                            el.innerText,
                            el.textContent,
                            el.getAttribute("aria-label"),
                            el.getAttribute("title"),
                            el.getAttribute("data-testid"),
                        ].filter(Boolean).join(" "));
                        const isOptionish = (el) => {
                            const tag = el.tagName.toLowerCase();
                            const role = lower(el.getAttribute("role") || "");
                            const cls = lower(el.getAttribute("class") || "");
                            const testid = lower(el.getAttribute("data-testid") || "");
                            return tag === "li" ||
                                tag === "button" ||
                                ["option", "menuitem", "listitem", "radio"].includes(role) ||
                                /option|menuitem|listitem|select.*option|dropdown.*item/.test(`${cls} ${testid}`) ||
                                el.getAttribute("aria-selected") !== null;
                        };
                        const scoreText = (text) => {
                            const low = lower(text);
                            const cmp = compact(text);
                            if (!low || low.length > 180) return null;
                            if (low === wanted) return 0;
                            if (cmp === wantedCompact) return 1;
                            if (low.includes(wanted)) return 10 + Math.abs(low.length - wanted.length);
                            if (wanted.includes(low) && low.length >= 4) return 20 + Math.abs(low.length - wanted.length);
                            if (wantedCompact.length >= 4 && cmp.includes(wantedCompact)) return 30 + Math.abs(cmp.length - wantedCompact.length);
                            if (wantedCompact.length >= 4 && wantedCompact.includes(cmp) && cmp.length >= 4) return 40 + Math.abs(cmp.length - wantedCompact.length);
                            for (const digits of wantedDigits) {
                                if (digits && low.includes(digits)) return 60 + Math.abs(low.length - wanted.length);
                            }
                            return null;
                        };
                        const selector = [
                            "[role='option']", "[role='menuitem']", "[role='listitem']",
                            "li", "button", "[role='button']", "[aria-selected]",
                            "[data-testid*='option' i]", "[data-testid*='menu' i]",
                            "[class*='option' i]", "[class*='menuitem' i]", "[class*='listitem' i]"
                        ].join(",");
                        const candidates = Array.from(document.querySelectorAll(selector))
                            .filter((el) => visible(el) && !el.disabled && el.getAttribute("aria-disabled") !== "true")
                            .map((el) => {
                                const rect = el.getBoundingClientRect();
                                const text = textOf(el);
                                const optionish = isOptionish(el);
                                const score = scoreText(text);
                                return { el, rect, text, optionish, score };
                            })
                            .filter((c) => c.score !== null)
                            .filter((c) => {
                                if (c.rect.width > 900 || c.rect.height > 140) return false;
                                if (!c.optionish && c.rect.height > 80) return false;
                                const low = lower(c.text);
                                if (/add note|attach media|create action|complete inspection|previous page|next page/.test(low)) return false;
                                return true;
                            })
                            .sort((a, b) => (a.score - b.score) || (a.rect.top - b.rect.top) || (a.rect.height - b.rect.height));
                        return candidates.length ? candidates[0].el : null;
                    }
                    """,
                    value,
                )
                option = handle.as_element()
                if option and self._click_element(option):
                    time.sleep(0.4)
                    return True
            except:
                pass
            time.sleep(0.25)
        return False

    def _click_element(self, element, timeout: int = 3000) -> bool:
        try:
            element.scroll_into_view_if_needed(timeout=timeout)
        except:
            pass
        try:
            element.click(timeout=timeout)
            return True
        except:
            try:
                box = element.bounding_box()
                if not box:
                    return False
                self.page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                return True
            except:
                return False

    def _try_fill_textarea(self, container: Locator, value: str) -> bool:
        """Try to fill a textarea in the container."""
        ta = container.locator('textarea').first
        if ta.count() > 0:
            try:
                if not ta.is_visible():
                    return False
                ta.scroll_into_view_if_needed()
                ta.click()
                time.sleep(0.2)
                ta.fill(value)
                time.sleep(0.2)
                if not self._verify_input_value(ta, value):
                    self._log(f"    WARN: Textarea verify failed: {value[:30]}")
                    return False
                self._log(f"    Filled textarea: {value[:30]}")
                return True
            except:
                pass
        return False

    def _verify_button_answer(self, btn: Locator, label: str):
        """
        Return True when the clicked answer exposes selected state, False when
        it explicitly exposes an unselected state, None when the UI has no
        machine-readable selected state.
        """
        try:
            return btn.evaluate(
                """
                (el) => {
                    const norm = (s) => (s || "").replace(/\\s+/g, " ").trim().toLowerCase();
                    const nodes = [el, ...Array.from(el.querySelectorAll("*"))];
                    const checkedAttrs = ["aria-checked", "aria-pressed", "aria-selected"];
                    // SafetyCulture response buttons fill their inline background when selected.
                    const bg = el.style ? el.style.backgroundColor : "";
                    if (bg && el.style.color === "rgb(255, 255, 255)" &&
                        !/^(rgb\\(255, 255, 255\\)|white|transparent|rgba\\(0, 0, 0, 0\\))$/.test(bg)) return true;
                    for (const node of nodes) {
                        if (node.checked === true) return true;
                        const state = norm(node.getAttribute("data-state") || "");
                        if (["checked", "selected", "active", "on"].includes(state)) return true;
                        for (const attr of checkedAttrs) {
                            const value = norm(node.getAttribute(attr) || "");
                            if (value === "true") return true;
                        }
                        const cls = norm(node.getAttribute("class") || "");
                        if (/\\b(selected|active|checked)\\b/.test(cls)) return true;
                    }
                    let sawExplicitFalse = false;
                    for (const node of nodes) {
                        if (node.checked === false && ["radio", "checkbox"].includes(norm(node.type))) {
                            sawExplicitFalse = true;
                        }
                        const role = norm(node.getAttribute("role") || "");
                        for (const attr of checkedAttrs) {
                            const value = norm(node.getAttribute(attr) || "");
                            if (value === "false" && ["radio", "checkbox", "option"].includes(role)) {
                                sawExplicitFalse = true;
                            }
                        }
                    }
                    return sawExplicitFalse ? false : null;
                }
                """
            )
        except:
            return None

    def _verify_input_value(self, loc: Locator, expected: str) -> bool:
        try:
            actual = loc.input_value(timeout=2000)
        except:
            try:
                actual = loc.evaluate("(el) => el.value || el.textContent || ''")
            except:
                return False
        actual_norm = self._normalize_answer_value(actual)
        expected_norm = self._normalize_answer_value(expected)
        if actual_norm == expected_norm:
            return True
        try:
            return abs(float(actual_norm) - float(expected_norm)) < 0.0001
        except:
            return expected_norm in actual_norm or actual_norm in expected_norm

    def _verify_select_value(self, loc: Locator, expected: str) -> bool:
        try:
            actual = loc.evaluate(
                """
                (el) => {
                    const opt = el.selectedOptions && el.selectedOptions[0];
                    return opt ? `${opt.label || ""} ${opt.value || ""}` : (el.value || "");
                }
                """
            )
            actual_norm = self._normalize_answer_value(actual)
            expected_norm = self._normalize_answer_value(expected)
            return expected_norm in actual_norm or actual_norm in expected_norm
        except:
            return False

    def _verify_container_has_answer(self, container: Locator, expected: str) -> bool:
        try:
            data = container.evaluate(
                """
                (el) => {
                    const values = [];
                    for (const input of el.querySelectorAll("input, textarea, select")) {
                        values.push(input.value || "");
                    }
                    values.push(el.innerText || el.textContent || "");
                    return values.join(" ");
                }
                """
            )
            actual_norm = self._normalize_answer_value(data)
            expected_norm = self._normalize_answer_value(expected)
            return bool(expected_norm and expected_norm in actual_norm)
        except:
            return False

    def _normalize_answer_value(self, value: str) -> str:
        return re.sub(r"\s+", " ", str(value or "")).strip().lower()

    def _try_fill_nearby_input(self, question: str, value: str) -> bool:
        """
        Last resort: find the question text, then look for the nearest
        input/textarea that follows it in the DOM.
        """
        try:
            q_el = self.page.locator(f'text="{question}"').first
            if q_el.count() == 0:
                short = question[:35].replace('"', '\\"')
                q_el = self.page.locator(f'text=/{short}/i').first
            if q_el.count() == 0:
                return False

            q_el.scroll_into_view_if_needed()
            time.sleep(0.3)

            # Look for input/textarea following the question text
            # Try sibling, parent's next sibling, etc.
            for xpath in [
                'xpath=following::input[1]',
                'xpath=following::textarea[1]',
                'xpath=../following-sibling::*//input[1]',
                'xpath=../..//input[not(@type="hidden")][1]',
                'xpath=../..//textarea[1]',
            ]:
                inp = q_el.locator(xpath).first
                if inp.count() > 0:
                    try:
                        if not inp.is_visible():
                            continue
                        tag = inp.evaluate("el => el.tagName.toLowerCase()")
                        input_type = inp.get_attribute("type") or "text"
                        # Skip buttons, checkboxes, radios, hidden, file
                        if input_type in ("hidden", "checkbox", "radio", "file", "submit"):
                            continue
                        inp.scroll_into_view_if_needed()
                        inp.click()
                        time.sleep(0.2)
                        inp.fill("")
                        inp.type(value, delay=30)
                        self.page.keyboard.press("Tab")
                        time.sleep(0.3)
                        self._log(f"    Filled nearby input: {value}")
                        return True
                    except:
                        continue
        except:
            pass
        return False

    def _find_question_container(self, question: str, section: str = "", next_section: str = "") -> Optional[Locator]:
        """Find the container element that wraps a question and its answer controls."""
        deadline = time.time() + 10
        while time.time() < deadline:
            container = self._find_question_container_js(question, section, next_section)
            if container:
                return container

            # With duplicate question labels, an unscoped fallback can answer
            # the same label in the next section. Prefer a visible failure over
            # filling the wrong SafetyCulture card.
            if section:
                try:
                    self._scroll_to_section(section)
                except:
                    pass
                time.sleep(0.5)
                continue

            q_el = None
            # Try exact match first
            try:
                q_el = self.page.get_by_text(question, exact=True).first
                if q_el.count() == 0:
                    q_el = None
            except:
                q_el = None

            if not q_el:
                try:
                    short = re.escape(question[:45])
                    q_el = self.page.locator(f'text=/{short}/i').first
                    if q_el.count() == 0:
                        q_el = None
                except:
                    q_el = None

            if not q_el:
                try:
                    words = question.split()[:5]
                    partial = " ".join(words).replace('"', '\\"')
                    q_el = self.page.locator(f'//*[contains(normalize-space(.), "{partial}")]').first
                    if q_el.count() == 0:
                        q_el = None
                except:
                    q_el = None

            if q_el:
                try:
                    q_el.scroll_into_view_if_needed()
                    time.sleep(0.3)
                    container_selectors = [
                        'xpath=ancestor::*[contains(@class,"question")]',
                        'xpath=ancestor::*[contains(@class,"item")]',
                        'xpath=ancestor::*[contains(@class,"field")]',
                        'xpath=ancestor::*[contains(@class,"response")]',
                        'xpath=ancestor::*[@role="group"]',
                        'xpath=ancestor::*[.//button or .//*[@role="button"] or .//input or .//textarea or .//select][1]',
                        'xpath=../../../..',
                        'xpath=../../..',
                        'xpath=../..',
                    ]
                    for sel in container_selectors:
                        c = q_el.locator(sel).first
                        if c.count() > 0:
                            return c
                except:
                    pass

            time.sleep(0.5)
        self._log(f"    DEBUG: visible questions: {self._visible_question_debug_texts()}")
        return None

    def _find_question_container_js(self, question: str, section: str = "", next_section: str = "") -> Optional[Locator]:
        """
        SafetyCulture often renders required questions as split text nodes,
        for example "* Did you Produce Hot Food Today?". Text selectors can miss
        those right after page navigation, so this browser-side matcher uses
        normalized visible text and returns the smallest ancestor with controls.
        """
        try:
            marker = self.page.evaluate(
                """
                ({question, section, nextSection}) => {
                    const normalize = (s) => (s || "")
                        .replace(/\\s+/g, " ")
                        .replace(/^\\*\\s*/, "")
                        .trim()
                        .toLowerCase();
                    const compact = (s) => normalize(s).replace(/[^a-z0-9]+/g, "");
                    const wanted = normalize(question);
                    const wantedCompact = compact(question);
                    const wantedSection = normalize(section);
                    const wantedSectionCompact = compact(section);
                    const wantedNextSectionCompact = compact(nextSection);
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0 &&
                            rect.bottom >= 0 &&
                            rect.top <= window.innerHeight;
                    };
                    const rendered = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0;
                    };
                    const textOf = (el) => normalize(el.innerText || el.textContent || "");
                    const directTextOf = (el) => normalize(Array.from(el.childNodes)
                        .filter((node) => node.nodeType === Node.TEXT_NODE)
                        .map((node) => node.textContent)
                        .join(" "));
                    const hasControls = (el) => !!el.querySelector(
                        "button,[role='button'],[role='radio'],input,textarea,select"
                    );
                    const matchesQuestion = (el) => {
                        const values = [directTextOf(el), textOf(el)].filter(Boolean);
                        return values.some((text) => {
                            const textCompact = compact(text);
                            return text === wanted ||
                                text.includes(wanted) ||
                                (wantedCompact.length >= 10 && textCompact.includes(wantedCompact));
                        });
                    };
                    // The sticky "Page N of M" header repeats the page title wherever the
                    // page is scrolled, so it cannot mark where a section starts.
                    const pageSelector = "[data-anchor='page-selector']";
                    const inPageSelector = (el) => !!(el.closest(pageSelector) || el.querySelector(pageSelector));
                    const findSectionAnchor = (wantedCmp) => {
                        if (!wantedCmp) return null;
                        const sectionSelector = [
                            "h1", "h2", "h3", "h4", "[role='heading']",
                            "label", "span", "p", "div", "[data-testid]"
                        ].join(",");
                        const matches = Array.from(document.querySelectorAll(sectionSelector))
                            .filter(rendered)
                            .filter((el) => !inPageSelector(el))
                            .map((el) => {
                                const text = textOf(el);
                                const cmp = compact(text);
                                const rect = el.getBoundingClientRect();
                                const exact = cmp === wantedCmp;
                                const starts = cmp.startsWith(wantedCmp);
                                const contains = cmp.includes(wantedCmp);
                                return { el, text, cmp, rect, exact, starts, contains };
                            })
                            .filter((c) => c.contains && c.cmp.length >= Math.min(8, wantedCmp.length))
                            .filter((c) => !/add note|attach media|create action|previous page|next page/i.test(c.text))
                            .sort((a, b) => {
                                if (a.exact && !b.exact) return -1;
                                if (!a.exact && b.exact) return 1;
                                if (a.starts && !b.starts) return -1;
                                if (!a.starts && b.starts) return 1;
                                // Partial matches: the closest heading wording wins, so the
                                // choice does not flip with the scroll position.
                                if (!a.exact && !a.starts && !b.starts && a.cmp.length !== b.cmp.length) {
                                    return a.cmp.length - b.cmp.length;
                                }
                                return (Math.abs(a.rect.top) - Math.abs(b.rect.top)) ||
                                    (a.text.length - b.text.length);
                            });
                        return matches.length ? matches[0] : null;
                    };
                    const sectionAnchor = findSectionAnchor(wantedSectionCompact);
                    // A section named after the open page spans the whole page.
                    const pageScope = !!wantedSectionCompact && Array.from(document.querySelectorAll(pageSelector))
                        .some((el) => rendered(el) && compact(el.innerText).includes(wantedSectionCompact));
                    const missingSectionScope = !!(wantedSectionCompact && !sectionAnchor && !pageScope);
                    const nextSectionAnchor = (() => {
                        if (!sectionAnchor) return null;
                        const anchor = findSectionAnchor(wantedNextSectionCompact);
                        if (!anchor) return null;
                        return anchor.rect.top > sectionAnchor.rect.top + 10 ? anchor : null;
                    })();
                    const selector = [
                        "label", "span", "p", "div", "h1", "h2", "h3", "h4",
                        "[data-testid]", "[role='heading']"
                    ].join(",");
                    let candidates = [];
                    for (const node of Array.from(document.querySelectorAll(selector))) {
                        if (!rendered(node) || !matchesQuestion(node)) continue;
                        if (missingSectionScope && !visible(node)) continue;
                        const nodeRect = node.getBoundingClientRect();
                        if (sectionAnchor && nodeRect.top < sectionAnchor.rect.top - 20) continue;
                        if (nextSectionAnchor && nodeRect.top >= nextSectionAnchor.rect.top - 10) continue;
                        let el = node;
                        for (let depth = 0; depth < 8 && el; depth += 1, el = el.parentElement) {
                            if (!rendered(el) || !hasControls(el)) continue;
                            if (missingSectionScope && !visible(el)) continue;
                            const rect = el.getBoundingClientRect();
                            const area = rect.width * rect.height;
                            if (area <= 0 || area > 700000) continue;
                            if (sectionAnchor && rect.top < sectionAnchor.rect.top - 20) continue;
                            if (nextSectionAnchor && rect.top >= nextSectionAnchor.rect.top - 10) continue;
                            const text = textOf(el);
                            if (!compact(text).includes(wantedCompact)) continue;

                            let score = area;
                            if (sectionAnchor) {
                                const distance = Math.max(0, rect.top - sectionAnchor.rect.top);
                                score = distance * 10000 + area;
                                const scopeText = compact(el.innerText || el.textContent || "");
                                if (scopeText.includes(wantedSectionCompact)) score -= 5000000;
                            }
                            if (!candidates.some((c) => c.el === el)) {
                                candidates.push({ el, score });
                            }
                            break;
                        }
                    }
                    if (missingSectionScope) {
                        candidates = candidates
                            .filter((candidate) => !candidates.some((other) =>
                                other.el !== candidate.el && candidate.el.contains(other.el)
                            ));
                        if (candidates.length !== 1) return "";
                    }
                    candidates.sort((a, b) => a.score - b.score);
                    const best = candidates.length ? candidates[0].el : null;
                    if (!best) return "";
                    const id = "cp-q-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
                    best.setAttribute("data-checkpilot-question-container", id);
                    return id;
                }
                """,
                {"question": question, "section": section, "nextSection": next_section},
            )
            if not marker:
                return None
            loc = self.page.locator(f'[data-checkpilot-question-container="{marker}"]').first
            if loc.count() > 0:
                loc.scroll_into_view_if_needed()
                time.sleep(0.2)
                return loc
        except Exception as e:
            self._log(f"    DEBUG: JS question match failed: {str(e)[:50]}")
        return None

    def _visible_question_debug_texts(self) -> str:
        try:
            values = self.page.evaluate(
                """
                () => {
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0 &&
                            rect.bottom >= 0 &&
                            rect.top <= window.innerHeight;
                    };
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim();
                    return Array.from(document.querySelectorAll("label,span,p,div,h1,h2,h3,h4"))
                        .filter(visible)
                        .map((el) => normalize(el.innerText || el.textContent || ""))
                        .filter((text) => text && text.length >= 8 && text.length <= 140)
                        .filter((text) => /\\?|today|temp|calibration|produce|sanitize|check/i.test(text))
                        .filter((text, index, arr) => arr.indexOf(text) === index)
                        .slice(0, 8);
                }
                """
            )
            return " | ".join(values)
        except:
            return ""

    def _wait_page_header_change(self, before: str, timeout: float = 12) -> bool:
        """True once the sticky 'Page N of M' header shows a different page."""
        try:
            self.page.wait_for_function(
                """before => {
                    const el = document.querySelector('[data-anchor="page-selector"]');
                    return !!el && el.offsetParent !== null && el.innerText !== before
                        && document.querySelector('[data-anchor$="-item"]');
                }""",
                arg=before, timeout=timeout * 1000,
            )
            return True
        except Exception:
            return False

    def _go_next_page(self) -> bool:
        """Click Next/Continue button to go to next page of the inspection form."""
        next_sels = [
            'button:has-text("Next")',
            'button:has-text("Next page")',
            'button:has-text("Continue")',
            'button[aria-label*="Next"]',
            'button[aria-label*="next"]',
            '[data-testid="next-page"]',
            'a:has-text("Next")',
        ]
        header = self.page.locator('[data-anchor="page-selector"]').filter(visible=True)
        try:
            before = header.first.inner_text(timeout=1000) if header.count() == 1 else ""
        except Exception:
            before = ""
        clicked = self._click_first_found(next_sels, timeout=5000)
        if clicked:
            if before and self._wait_page_header_change(before):
                time.sleep(0.8)  # let the new page's questions render
            else:
                time.sleep(PAGE_LOAD_WAIT)
                try:
                    self.page.wait_for_load_state("networkidle", timeout=10000)
                except:
                    pass
            self._log("    Page navigated")
            return True
        else:
            self._log("    WARN: Next page button not found")
            return False

    def _add_note(self, item: InspectionItem):
        nb = self._find_first(['button:has-text("Add note")', 'button:has-text("Note")',
                               '[aria-label*="note" i]'], timeout=2000)
        if nb:
            try: nb.click(); time.sleep(0.4)
            except: pass
        ni = self._find_first(['textarea[placeholder*="note" i]', 'textarea[placeholder*="comment" i]',
                               'textarea:visible'], timeout=2000)
        if ni: ni.fill(item.notes); time.sleep(0.2)

    def _resolve_image_upload_question(self, question: str, img_path: str) -> str:
        """
        Some customer CSV rows attach the image filename to the previous text
        field, while the SafetyCulture form has a separate photo question right
        above it. Resolve that visible photo question before uploading.
        """
        try:
            if re.search(r"\b(photo|picture|image|upload|camera)\b", question or "", re.I) and self._visible_question_text_matches(question):
                return question

            candidate = self._find_visible_photo_question_text(question, img_path)
            if not candidate:
                return question

            q_norm = self._compact_text(question)
            c_norm = self._compact_text(candidate)
            if c_norm and c_norm != q_norm:
                media_words = re.search(r"\b(photo|picture|image|upload|camera)\b", candidate, re.I)
                current_media = re.search(r"(photo|picture|image|upload|camera)", question, re.I)
                if media_words and (not current_media or not c_norm.startswith(q_norm[:18])):
                    return candidate
        except Exception as e:
            self._log(f"    DEBUG: image target resolve failed: {str(e)[:50]}")
        return question

    def _visible_question_text_matches(self, question: str) -> bool:
        try:
            return bool(self.page.evaluate(
                """
                (question) => {
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim().toLowerCase();
                    const wanted = normalize(question);
                    if (!wanted) return false;
                    const partial = wanted.split(" ").filter(Boolean).slice(0, 7).join(" ");
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0 &&
                            rect.bottom >= 0 &&
                            rect.top <= window.innerHeight;
                    };
                    const elements = Array.from(document.querySelectorAll("label,span,p,div,h1,h2,h3,h4,[role='heading'],[data-testid]"));
                    return elements.some((el) => {
                        if (!visible(el)) return false;
                        const text = normalize(el.innerText || el.textContent || "");
                        return text === wanted || text.includes(wanted) || (partial && text.includes(partial));
                    });
                }
                """,
                question,
            ))
        except:
            return False

    def _find_visible_photo_question_text(self, question: str, img_path: str) -> str:
        try:
            filename = os.path.splitext(os.path.basename(img_path))[0]
            return self.page.evaluate(
                """
                ({question, filename}) => {
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim();
                    const lower = (s) => normalize(s).toLowerCase();
                    const tokensOf = (s) => lower(s)
                        .replace(/[^a-z0-9]+/g, " ")
                        .split(" ")
                        .filter((t) => t.length >= 3)
                        .filter((t) => ![
                            "the", "and", "you", "your", "this", "that",
                            "with", "case", "photo", "picture", "image", "jpeg",
                            "jpg", "png"
                        ].includes(t));
                    const seed = lower(`${question} ${filename}`);
                    const seedTokens = Array.from(new Set(tokensOf(seed)));
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0 &&
                            rect.bottom >= 0 &&
                            rect.top <= window.innerHeight;
                    };
                    const mediaLike = (text) => /\\b(photo|picture|image|upload|camera)\\b/i.test(text);
                    const badText = (text) => /\\b(add note|attach media|create action|previous page|complete inspection)\\b/i.test(text);
                    const candidates = Array.from(document.querySelectorAll(
                        "label,span,p,div,h1,h2,h3,h4,[role='heading'],[data-testid]"
                    ))
                        .filter(visible)
                        .map((el) => {
                            const text = normalize(el.innerText || el.textContent || "");
                            const rect = el.getBoundingClientRect();
                            return { el, text, low: lower(text), area: rect.width * rect.height };
                        })
                        .filter((c) => c.text.length >= 8 && c.text.length <= 180)
                        .filter((c) => mediaLike(c.text) && !badText(c.text))
                        .map((c) => {
                            const textTokens = new Set(tokensOf(c.text));
                            let overlap = 0;
                            for (const token of seedTokens) {
                                if (textTokens.has(token) || c.low.includes(token)) overlap += 1;
                            }
                            let score = overlap * 10;
                            if (/take.*photo|photo.*sushi|display case|temperature/i.test(c.text)) score += 8;
                            if (filename && lower(filename).split(/[^a-z0-9]+/).some((t) => t && c.low.includes(t))) score += 6;
                            if (c.low.includes(lower(question))) score += 4;
                            return { ...c, score, overlap };
                        })
                        .filter((c) => c.overlap > 0 && c.score >= 8)
                        .sort((a, b) => (b.score - a.score) || (a.text.length - b.text.length) || (a.area - b.area));
                    return candidates.length ? candidates[0].text.replace(/^\\*\\s*/, "") : "";
                }
                """,
                {"question": question, "filename": filename},
            ) or ""
        except:
            return ""

    def _compact_text(self, value: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", (value or "").lower())

    def _upload_image_for_question(self, img_path: str, question: str) -> bool:
        """Upload image to the media control that belongs to the given question."""
        if not os.path.exists(img_path):
            img_path = self._find_image_file(img_path)
            if not img_path:
                return False

        self._log(f"    Upload: {os.path.basename(img_path)}")
        self._scroll_question_into_view(question)

        max_attempts = 5
        for attempt in range(max_attempts):
            try:
                media_btn = self._find_media_button_for_question(question)
                if not media_btn:
                    media_before = self._count_question_media(question)
                    if self._upload_via_active_file_input(img_path, question, media_before):
                        return True
                    if self._upload_via_question_dropzone(img_path, question, media_before):
                        return True
                    self._log(f"    No media button for this question")
                    return False

                media_btn.scroll_into_view_if_needed()
                time.sleep(0.6)
                btn_text = self._media_button_debug_text(media_btn)
                media_before = self._count_question_media(question)

                if "add media" in (btn_text or "").lower():
                    try:
                        with self.page.expect_file_chooser(timeout=12000) as fc_info:
                            self._click_media_button(media_btn)
                            self._log(f"    Clicked media button: {btn_text or '(no label)'}")
                            time.sleep(0.8)

                            if self._click_upload_source_option():
                                self._log(f"    Clicked Upload option in popup")
                            else:
                                self._log(f"    No upload source option after Add media ({self._upload_source_debug_texts()})")

                        file_chooser = fc_info.value
                        file_chooser.set_files(img_path)
                        time.sleep(5)
                        self._wait_upload()
                        if self._wait_question_media_added(question, media_before, timeout=30):
                            self._log(f"    Upload OK (Add media -> Attach files): {os.path.basename(img_path)}")
                            return True
                        raise RuntimeError("Add media file chooser did not attach to this question")
                    except PWTimeout:
                        self._log("    Add media file chooser not triggered; trying input fallback")

                    if self._upload_via_media_button_input(media_btn, img_path, question, media_before):
                        return True
                    if self._upload_via_active_file_input(img_path, question, media_before):
                        return True
                    raise RuntimeError("Add media input did not attach to this question")

                # Wrap the entire SafetyCulture source menu flow. The shared file
                # input must only be set after the question-specific media button
                # has opened the chooser, otherwise uploads attach to Signature.
                try:
                    with self.page.expect_file_chooser(timeout=10000) as fc_info:
                        self._click_media_button(media_btn)
                        self._log(f"    Clicked media button: {btn_text or '(no label)'}")
                        time.sleep(0.8)

                        if self._click_upload_source_option():
                            self._log(f"    Clicked Upload option in popup")

                    file_chooser = fc_info.value
                    file_chooser.set_files(img_path)
                    time.sleep(5)
                    self._wait_upload()
                    self._log(f"    Upload OK: {os.path.basename(img_path)}")
                    return True
                except PWTimeout:
                    raise

            except Exception as e:
                self._log(f"    Attempt {attempt+1}/{max_attempts}: {str(e)[:60]}")
                try:
                    self.page.keyboard.press("Escape")
                    time.sleep(0.5)
                except:
                    pass

        self._log(f"    Upload FAILED")
        return False

    def _click_media_button(self, media_btn):
        try:
            media_btn.click(timeout=5000)
        except Exception:
            box = media_btn.bounding_box()
            if not box:
                raise
            self.page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

    def _upload_via_media_button_input(self, media_btn, img_path: str, question: str, media_before: int) -> bool:
        """
        Some SafetyCulture Add media controls keep the file input as a sibling
        of the clicked button and do not emit a Playwright file chooser event.
        Prefer that nearest input over a page-wide input lookup so the upload
        attaches to the intended question instead of a nearby media/signature row.
        """
        try:
            handle = media_btn.evaluate_handle(
                """
                (button) => {
                    let node = button;
                    for (let depth = 0; node && node !== document.body && depth < 8; depth += 1) {
                        const inputs = Array.from(node.querySelectorAll('input[type="file"]'))
                            .filter((input) => !input.disabled);
                        if (inputs.length) return inputs[0];
                        node = node.parentElement;
                    }
                    return null;
                }
                """
            )
            file_input = handle.as_element()
            if not file_input:
                self._log("    No file input near clicked media button")
                return False
            file_input.set_input_files(img_path)
            self._wait_upload()
            if self._wait_question_media_added(question, media_before, timeout=30):
                self._log(f"    Upload OK (near media input): {os.path.basename(img_path)}")
                return True
            self._log(
                f"    Near media input did not attach to this question "
                f"(media {media_before}->{self._count_question_media(question)})"
            )
        except Exception as e:
            self._log(f"    Near media input upload failed: {str(e)[:50]}")
        return False

    def _upload_via_active_file_input(self, img_path: str, question: str, media_before: int) -> bool:
        """
        SafetyCulture's dedicated Add media rows may not emit Playwright's file
        chooser event. After clicking Add media, set the shared input only if
        the resulting thumbnail appears in the same question card.
        """
        file_input = None
        input_deadline = time.time() + 8
        while time.time() < input_deadline and not file_input:
            file_input = self._find_file_input_for_question(question)
            if file_input:
                break
            time.sleep(0.5)
        if not file_input:
            self._log(f"    No question-scoped Add media input ({self._file_input_debug_text(question)})")
            return False

        try:
            file_input.set_input_files(img_path)
            self._wait_upload()
            deadline = time.time() + 30
            while time.time() < deadline:
                media_after = self._count_question_media(question)
                if media_after > media_before:
                    self._log(f"    Upload OK (Add media input): {os.path.basename(img_path)}")
                    return True
                time.sleep(1)
            self._log(f"    Question-scoped file input did not attach to this question (media {media_before}->{self._count_question_media(question)})")
        except Exception as e:
            self._log(f"    File input attempt failed: {str(e)[:40]}")
        return False

    def _upload_via_question_dropzone(self, img_path: str, question: str, media_before: int) -> bool:
        """
        Photo-only SafetyCulture questions can render without an Attach media
        button. In that case the question card/blank dropzone itself opens the
        file chooser.
        """
        target = self._find_photo_dropzone_for_question(question)
        if not target:
            return False
        try:
            with self.page.expect_file_chooser(timeout=10000) as fc_info:
                target.scroll_into_view_if_needed()
                time.sleep(0.3)
                self._click_media_button(target)
                self._log("    Clicked photo upload area")
            file_chooser = fc_info.value
            file_chooser.set_files(img_path)
            time.sleep(5)
            self._wait_upload()
            if self._wait_question_media_added(question, media_before, timeout=30):
                self._log(f"    Upload OK (photo area): {os.path.basename(img_path)}")
                return True
            self._log(f"    Photo area upload did not attach to this question (media {media_before}->{self._count_question_media(question)})")
        except PWTimeout:
            self._log("    Photo upload area did not open file chooser")
        except Exception as e:
            self._log(f"    Photo area upload failed: {str(e)[:50]}")
        return False

    def _hide_other_duplicate_cards(self, question: str, occurrence: int) -> int:
        """
        When several cards on the page share this exact label (e.g. two
        "Attach a photo of the expiration date here"), the text-based media
        helpers always land on the first one. Temporarily hide every other
        same-label card so they resolve to the occurrence-th card instead.
        Returns how many cards were hidden; undo with _restore_hidden_duplicate_cards.
        """
        try:
            hidden = int(self.page.evaluate(
                """
                ([question, occurrence]) => {
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim().toLowerCase();
                    const wanted = normalize(question).replace(/^\\*\\s*/, "");
                    const shown = (el) => {
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    };
                    const labels = Array.from(document.querySelectorAll("body *")).filter((el) =>
                        shown(el) &&
                        normalize(el.innerText).replace(/^\\*\\s*/, "") === wanted &&
                        !Array.from(el.children).some((c) => normalize(c.innerText).replace(/^\\*\\s*/, "") === wanted)
                    );
                    if (labels.length < 2 || occurrence >= labels.length) return 0;
                    let count = 0;
                    labels.forEach((label, i) => {
                        if (i === occurrence) return;
                        // Largest ancestor that holds this label and no other same-label card.
                        let card = label;
                        while (card.parentElement && card.parentElement !== document.body &&
                               labels.every((other) => other === label || !card.parentElement.contains(other))) {
                            card = card.parentElement;
                        }
                        card.dataset.cpDupHidden = card.style.getPropertyValue("display") || "-";
                        card.style.setProperty("display", "none", "important");
                        count += 1;
                    });
                    return count;
                }
                """,
                [question, occurrence],
            ))
        except Exception as e:
            self._log(f"    DEBUG: duplicate isolate failed: {str(e)[:50]}")
            return 0
        if hidden:
            self._log(f"    Duplicate label: using occurrence {occurrence + 1}")
        return hidden

    def _restore_hidden_duplicate_cards(self):
        try:
            self.page.evaluate(
                """
                () => document.querySelectorAll("[data-cp-dup-hidden]").forEach((el) => {
                    const prev = el.dataset.cpDupHidden;
                    if (prev === "-") el.style.removeProperty("display");
                    else el.style.setProperty("display", prev);
                    delete el.dataset.cpDupHidden;
                })
                """
            )
        except Exception as e:
            self._log(f"    DEBUG: duplicate restore failed: {str(e)[:50]}")

    def _wait_question_media_added(self, question: str, media_before: int, timeout: int = 30) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._count_question_media(question) > media_before:
                return True
            time.sleep(1)
        return False

    def _scroll_question_into_view(self, question: str):
        try:
            q_el = self.page.get_by_text(question[:60], exact=False).first
            if q_el.count() == 0:
                short = re.escape(question[:35])
                q_el = self.page.locator(f'text=/{short}/i').first
            if q_el.count() > 0:
                q_el.scroll_into_view_if_needed()
                time.sleep(1.0)
        except:
            pass

    def _find_media_button_for_question(self, question: str):
        """
        Return the Add/Attach media control scoped to a question.

        SafetyCulture keeps one shared file input on the page. Searching for the
        last visible media button or setting that input directly can attach the
        file to the Signature section. This uses browser-side geometry and the
        smallest useful ancestor containing the question to pick the nearby
        media control instead.
        """
        handle = self.page.evaluate_handle(
            """
            (question) => {
                const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim().toLowerCase();
                const wanted = normalize(question);
                const words = wanted.split(" ").filter(Boolean);
                const partial = words.slice(0, Math.min(6, words.length)).join(" ");
                const isVisible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.visibility !== "hidden" &&
                        style.display !== "none" &&
                        rect.width > 0 &&
                        rect.height > 0;
                };
                const textOf = (el) => normalize([
                    el.innerText,
                    el.textContent,
                    el.getAttribute("aria-label"),
                    el.getAttribute("title"),
                    el.getAttribute("data-testid"),
                    el.getAttribute("name"),
                ].filter(Boolean).join(" "));
                const mediaSelector = [
                    "button", "a", "[role='button']", "[role='menuitem']",
                    "[aria-label]", "[data-testid]", "[tabindex]"
                ].join(",");
                const isMediaControl = (el) => {
                    const tag = el.tagName.toLowerCase();
                    const role = normalize(el.getAttribute("role"));
                    const interactive = tag === "button" ||
                        tag === "a" ||
                        role === "button" ||
                        role === "menuitem" ||
                        el.hasAttribute("tabindex") ||
                        el.onclick ||
                        normalize(el.getAttribute("aria-label")) ||
                        normalize(el.getAttribute("data-testid"));
                    if (!interactive) return false;
                    const text = textOf(el);
                    if (!text || text === wanted || text.includes(wanted)) return false;
                    if (/\\b(add note|create action)\\b/.test(text)) return false;
                    return /\\b(add|attach|upload)\\b/.test(text) &&
                        /\\b(media|photo|picture|image|file|attachment|upload)\\b/.test(text);
                };

                const qMatches = Array.from(document.querySelectorAll("body *"))
                    .filter((el) => {
                        if (!isVisible(el)) return false;
                        const text = textOf(el);
                        return text && (text.includes(wanted) || (partial && text.includes(partial)));
                    })
                    .map((el) => {
                        const rect = el.getBoundingClientRect();
                        return { el, len: textOf(el).length, area: rect.width * rect.height };
                    })
                    .sort((a, b) => (a.len - b.len) || (a.area - b.area));

                for (const match of qMatches) {
                    const qRect = match.el.getBoundingClientRect();
                    let node = match.el;
                    while (node && node !== document.body) {
                        const rootRect = node.getBoundingClientRect();
                        const candidates = Array.from(node.querySelectorAll(mediaSelector))
                            .filter((el) => isVisible(el) && isMediaControl(el))
                            .map((el) => {
                                const rect = el.getBoundingClientRect();
                                const text = textOf(el);
                                const priority =
                                    /\\badd media\\b/.test(text) ? 0 :
                                    /\\b(upload media|upload photo|upload image|add photo|add image)\\b/.test(text) ? 1 :
                                    /\\battach media\\b/.test(text) ? 2 :
                                    3;
                                const vertical = Math.abs((rect.top + rect.bottom) / 2 - (qRect.top + qRect.bottom) / 2);
                                const distance = vertical + Math.max(0, rect.left - qRect.right) / 3;
                                return { el, rect, priority, distance };
                            })
                            .filter((c) => c.rect.bottom >= qRect.top - 20)
                            .sort((a, b) => (a.priority - b.priority) || (a.distance - b.distance));

                        if (candidates.length) return candidates[0].el;

                        if (rootRect.height > 900) break;
                        node = node.parentElement;
                    }
                }
                return null;
            }
            """,
            question,
        )
        return handle.as_element()

    def _find_photo_dropzone_for_question(self, question: str):
        try:
            handle = self.page.evaluate_handle(
                """
                (question) => {
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim().toLowerCase();
                    const wanted = normalize(question);
                    const partial = wanted.split(" ").filter(Boolean).slice(0, 7).join(" ");
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0 &&
                            rect.bottom >= 0 &&
                            rect.top <= window.innerHeight;
                    };
                    const textOf = (el) => normalize(el.innerText || el.textContent || "");
                    const hasQuestion = (el) => {
                        const text = textOf(el);
                        return text && (text.includes(wanted) || (partial && text.includes(partial)));
                    };
                    const isBadClick = (el) => /\\b(add note|create action|previous page|complete inspection)\\b/i
                        .test(el.innerText || el.getAttribute("aria-label") || "");
                    const roots = Array.from(document.querySelectorAll("body *"))
                        .filter((el) => visible(el) && hasQuestion(el))
                        .map((el) => {
                            const rect = el.getBoundingClientRect();
                            return { el, len: textOf(el).length, area: rect.width * rect.height };
                        })
                        .sort((a, b) => (a.len - b.len) || (a.area - b.area));

                    for (const match of roots) {
                        let node = match.el;
                        for (let depth = 0; node && node !== document.body && depth < 8; depth += 1, node = node.parentElement) {
                            if (!visible(node) || !hasQuestion(node)) continue;
                            const rect = node.getBoundingClientRect();
                            if (rect.height < 60 || rect.height > 520 || rect.width < 180 || rect.width > 1100) continue;

                            const inputs = Array.from(node.querySelectorAll('input[type="file"]'))
                                .filter((el) => !el.disabled);
                            if (inputs.length) return inputs[0];

                            const clickables = Array.from(node.querySelectorAll(
                                "button,a,[role='button'],[tabindex],[data-testid],[aria-label]"
                            ))
                                .filter((el) => visible(el) && !isBadClick(el))
                                .filter((el) => {
                                    const label = normalize([
                                        el.innerText,
                                        el.getAttribute("aria-label"),
                                        el.getAttribute("title"),
                                        el.getAttribute("data-testid")
                                    ].filter(Boolean).join(" "));
                                    if (!label) return false;
                                    return /\\b(photo|picture|image|camera|upload|file|media|attachment|add)\\b/.test(label);
                                })
                                .sort((a, b) => {
                                    const ar = a.getBoundingClientRect();
                                    const br = b.getBoundingClientRect();
                                    return (Math.abs(ar.top - rect.top) - Math.abs(br.top - rect.top));
                                });
                            if (clickables.length) return clickables[0];

                            // Fallback: click the card itself, away from Add note.
                            node.setAttribute("data-checkpilot-photo-dropzone", "1");
                            return node;
                        }
                    }
                    return null;
                }
                """,
                question,
            )
            return handle.as_element()
        except:
            return None

    def _count_question_media(self, question: str) -> int:
        try:
            return int(self.page.evaluate(
                """
                (question) => {
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim().toLowerCase();
                    const wanted = normalize(question);
                    const partial = wanted.split(" ").filter(Boolean).slice(0, 6).join(" ");
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0;
                    };
                    const textOf = (el) => normalize(el.innerText || el.textContent || "");
                    const hasQuestion = (el) => {
                        const text = textOf(el);
                        return text && (text.includes(wanted) || (partial && text.includes(partial)));
                    };
                    const hasMediaButton = (el) => /\\b(add media|attach media)\\b/i.test(el.innerText || "");
                    const mediaCountIn = (root) => Array.from(root.querySelectorAll(
                        "img, video, canvas, [data-testid*='media'], [data-testid*='attachment'], " +
                        "[class*='thumbnail'], [class*='attachment'], [class*='preview'], [class*='uploaded']"
                    ))
                        .filter((el) => {
                            const rect = el.getBoundingClientRect();
                            const style = window.getComputedStyle(el);
                            if (style.display === "none" || style.visibility === "hidden") return false;
                            if (rect.width <= 8 || rect.height <= 8) return false;
                            const tag = el.tagName.toLowerCase();
                            const text = textOf(el);
                            if (/\\b(add media|attach media|add note|create action)\\b/.test(text)) return false;
                            if (tag === "img" && !el.getAttribute("src") && !el.getAttribute("srcset")) return false;
                            if (tag === "img" || tag === "video" || tag === "canvas") return true;
                            if (style.backgroundImage && style.backgroundImage !== "none") return true;
                            const cls = normalize(el.className || "");
                            const testid = normalize(el.getAttribute("data-testid") || "");
                            return /thumbnail|preview|uploaded|attachment/.test(`${cls} ${testid}`);
                        }).length;
                    const matches = Array.from(document.querySelectorAll("body *"))
                        .filter((el) => visible(el))
                        .filter(hasQuestion)
                        .map((el) => {
                            const rect = el.getBoundingClientRect();
                            return { el, len: textOf(el).length, area: rect.width * rect.height };
                        })
                        .sort((a, b) => (a.len - b.len) || (a.area - b.area));
                    if (!matches.length) return 0;

                    for (const match of matches) {
                        let node = match.el;
                        while (node && node !== document.body) {
                            const rect = node.getBoundingClientRect();
                            if (hasQuestion(node) && rect.height <= 620) {
                                const text = textOf(node);
                                const looksLikePhotoQuestion = /\\b(photo|picture|image|upload|camera)\\b/i.test(text);
                                const count = mediaCountIn(node);
                                if (count > 0) {
                                    return count;
                                }
                                if (hasMediaButton(node) && rect.height >= 70) return 0;
                            }
                            if (rect.height > 700) break;
                            node = node.parentElement;
                        }
                    }
                    return 0;
                }
                """,
                question,
            ))
        except:
            return 0

    def _find_file_input_for_question(self, question: str):
        try:
            handle = self.page.evaluate_handle(
                """
                (question) => {
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim().toLowerCase();
                    const wanted = normalize(question);
                    const partial = wanted.split(" ").filter(Boolean).slice(0, 6).join(" ");
                    const inputMatchesQuestion = (input) => {
                        let node = input.parentElement;
                        for (let depth = 0; node && node !== document.body && depth < 8; depth++, node = node.parentElement) {
                            const text = normalize(node.innerText || node.textContent || "");
                            if (text && (text.includes(wanted) || (partial && text.includes(partial)))) {
                                return true;
                            }
                        }
                        return false;
                    };
                    const scoreInput = (input) => {
                        const anchor = normalize(input.getAttribute("data-anchor"));
                        const cls = normalize(input.className || "");
                        const parentText = normalize(input.parentElement ? input.parentElement.innerText : "");
                        let score = 0;
                        if (anchor === "inline-file-ipt") score += 100;
                        if (anchor === "add-media-input") score -= 20;
                        if (parentText.includes("add media")) score += 50;
                        if (parentText.includes("attach media")) score -= 30;
                        if (cls.includes("hiddenfileinput")) score += 5;
                        const rect = input.getBoundingClientRect();
                        if (rect.top >= -50 && rect.top <= window.innerHeight + 50) score += 10;
                        return score;
                    };
                    const inputs = Array.from(document.querySelectorAll('input[type="file"]'))
                        .filter(inputMatchesQuestion)
                        .map((input) => ({ input, score: scoreInput(input) }))
                        .sort((a, b) => b.score - a.score);
                    return inputs.length ? inputs[0].input : null;
                }
                """,
                question,
            )
            return handle.as_element()
        except:
            return None

    def _file_input_debug_text(self, question: str) -> str:
        try:
            return self.page.evaluate(
                """
                (question) => {
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim().toLowerCase();
                    const wanted = normalize(question);
                    const partial = wanted.split(" ").filter(Boolean).slice(0, 6).join(" ");
                    const inputs = Array.from(document.querySelectorAll('input[type="file"]'));
                    const scoped = inputs.filter((input) => {
                        let node = input.parentElement;
                        for (let depth = 0; node && node !== document.body && depth < 8; depth++, node = node.parentElement) {
                            const text = normalize(node.innerText || node.textContent || "");
                            if (text && (text.includes(wanted) || (partial && text.includes(partial)))) {
                                return true;
                            }
                        }
                        return false;
                    });
                    return `file inputs: ${inputs.length}, question scoped: ${scoped.length}`;
                }
                """,
                question,
            )
        except:
            return "file input debug unavailable"

    def _media_button_debug_text(self, media_btn) -> str:
        try:
            return media_btn.evaluate(
                """el => [
                    el.innerText,
                    el.getAttribute('aria-label'),
                    el.getAttribute('title'),
                    el.getAttribute('data-testid')
                ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim().slice(0, 80)"""
            )
        except:
            return ""

    def _click_upload_source_option(self) -> bool:
        handle = self.page.evaluate_handle(
            """
            () => {
                const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim();
                const lower = (s) => normalize(s).toLowerCase();
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.display !== "none" &&
                        style.visibility !== "hidden" &&
                        rect.width > 0 &&
                        rect.height > 0 &&
                        rect.bottom >= 0 &&
                        rect.top <= window.innerHeight &&
                        rect.right >= 0 &&
                        rect.left <= window.innerWidth;
                };
                const textOf = (el) => normalize([
                    el.getAttribute("aria-label"),
                    el.getAttribute("title"),
                    el.getAttribute("data-testid"),
                    el.getAttribute("name"),
                    el.innerText,
                ].filter(Boolean).join(" "));
                const directTextOf = (el) => normalize([
                    el.getAttribute("aria-label"),
                    el.getAttribute("title"),
                    el.getAttribute("data-testid"),
                    el.getAttribute("name"),
                    Array.from(el.childNodes)
                        .filter((node) => node.nodeType === Node.TEXT_NODE)
                        .map((node) => node.textContent)
                        .join(" "),
                    el.matches("button,a,li,[role='button'],[role='menuitem'],[role='option']")
                        ? el.innerText
                        : "",
                ].filter(Boolean).join(" "));
                const selector = [
                    "button", "a", "li", "div", "span", "[role='button']", "[role='menuitem']",
                    "[role='option']", "[aria-label]", "[data-testid]", "[tabindex]"
                ].join(",");
                const candidates = Array.from(document.querySelectorAll(selector))
                    .filter((el) => {
                        if (!visible(el)) return false;
                        if (el.hasAttribute("disabled") || el.getAttribute("aria-disabled") === "true") return false;
                        const rect = el.getBoundingClientRect();
                        if (rect.width > 360 || rect.height > 140 || rect.width * rect.height > 45000) return false;
                        const text = lower(directTextOf(el));
                        if (!text) return false;
                        if (text.length > 120) return false;
                        if (/upload a picture of the chemicals|sanitizer bucket within range|signature to complete|yummi sushi opening checklist/.test(text)) return false;
                        if (/\\b(add media|attach media|add note|create action|take photo|camera)\\b/.test(text)) return false;
                        return /\\b(upload|browse|choose|select|from device|from computer|computer|device|file|files)\\b/.test(text) &&
                            /\\b(upload|browse|choose|select|device|computer|file|files|photo|image|media)\\b/.test(text);
                    })
                    .map((el) => {
                        const rect = el.getBoundingClientRect();
                        const text = lower(directTextOf(el));
                        const priority =
                            /upload.*(device|computer|file|files|media|photo|image)/.test(text) ? 0 :
                            /(from device|from computer|computer|device)/.test(text) ? 1 :
                            /(browse|choose|select).*(file|files|photo|image|media)/.test(text) ? 2 :
                            /\\bupload\\b/.test(text) ? 3 :
                            4;
                        const z = Number(window.getComputedStyle(el).zIndex) || 0;
                        return { el, priority, z, top: rect.top };
                    })
                    .sort((a, b) => (a.priority - b.priority) || (b.z - a.z) || (a.top - b.top));
                return candidates.length ? candidates[0].el : null;
            }
            """
        )
        opt = handle.as_element()
        if opt:
            try:
                label = self._media_button_debug_text(opt)
                try:
                    opt.click(timeout=3000)
                except Exception:
                    box = opt.bounding_box()
                    if not box:
                        raise
                    self.page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                self._log(f"    Clicked upload source: {label or '(no label)'}")
                return True
            except:
                pass
        return False

    def _upload_source_debug_texts(self) -> str:
        try:
            values = self.page.evaluate(
                """
                () => {
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim();
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0 &&
                            rect.bottom >= 0 &&
                            rect.top <= window.innerHeight &&
                            rect.right >= 0 &&
                            rect.left <= window.innerWidth;
                    };
                    return Array.from(document.querySelectorAll("button,a,li,div,span,[role='button'],[role='menuitem'],[role='option']"))
                        .filter(visible)
                        .map((el) => normalize([el.innerText, el.getAttribute("aria-label"), el.getAttribute("title")].filter(Boolean).join(" ")))
                        .filter((text) => /upload|browse|choose|device|computer|file|photo|image|media/i.test(text))
                        .filter((text, index, arr) => text && arr.indexOf(text) === index)
                        .slice(0, 8);
                }
                """
            )
            return " | ".join(values)
        except:
            return ""

    def _upload_image(self, img_path: str) -> bool:
        self._log("    Upload skipped: question context is required")
        return False

    def _find_image_file(self, img_path: str) -> str:
        """Find image file regardless of extension. Handles cases like
        'chemical.jpeg' matching 'chemical.jpeg.png' or 'chemical.jpg'."""
        if os.path.exists(img_path):
            return img_path

        folder = os.path.dirname(img_path)
        filename = os.path.basename(img_path)
        name_no_ext = os.path.splitext(filename)[0]

        if not os.path.isdir(folder):
            self._log(f"    File missing: {img_path}")
            return ""

        # Search folder for matching file
        for f in os.listdir(folder):
            f_lower = f.lower()
            filename_lower = filename.lower()

            # Exact match (case insensitive)
            if f_lower == filename_lower:
                found = os.path.join(folder, f)
                return found

            # File starts with our filename (handles chemical.jpeg -> chemical.jpeg.png)
            if f_lower.startswith(filename_lower):
                found = os.path.join(folder, f)
                self._log(f"    Found image: {f}")
                return found

            # File starts with name without extension (handles chemical.jpeg -> chemical.png)
            if f_lower.startswith(name_no_ext.lower()) and f_lower != filename_lower:
                # Make sure it's an image file
                if any(f_lower.endswith(ext) for ext in ['.png', '.jpg', '.jpeg', '.heic', '.gif', '.bmp']):
                    found = os.path.join(folder, f)
                    self._log(f"    Found image: {f}")
                    return found

        self._log(f"    File missing: {img_path}")
        return ""

    def _wait_upload(self):
        for sel in ['[class*="progress"]', '[role="progressbar"]', '[class*="uploading"]']:
            ind = self.page.locator(sel)
            if ind.count() > 0:
                try: ind.first.wait_for(state="hidden", timeout=30000)
                except: pass
        time.sleep(0.5)

    # ── Complete/Submit ──
    def _complete_inspection(self):
        audit_path = urlsplit(self.page.url).path.rstrip("/")
        if self._assigned_ace and not re.fullmatch(r"/inspection/audit_[^/]+", audit_path):
            raise InspectionPageLost("Cannot identify this inspection. Nothing was submitted.")
        self._log("Submitting...")
        self._scroll_to_bottom()
        time.sleep(SCROLL_DELAY)
        clicked_complete = self._click_first_found([
            'button:has-text("Complete inspection")', 'button:has-text("Complete")',
            'button:has-text("Submit")', 'button:has-text("Finish")',
        ])
        if not clicked_complete:
            ss = self._screenshot_error("complete_button_not_found")
            self._save_html_dump("complete_button_not_found")
            raise RuntimeError(f"Complete/Submit button not found. url='{self.page.url}', screenshot='{ss}'")
        time.sleep(2.0)
        if self._detect_safetyculture_error():
            if self._assigned_ace:
                raise InspectionPageLost("Submission not confirmed after server error. Check this inspection before retrying.")
            self._raise_safetyculture_error_popup("safetyculture_error_submit")

        state = self._visible_dialog_state()
        if state["attention"]:
            self._log(f"  SafetyCulture requires attention: {state['buttons']}")
            ss = self._screenshot_error("submit_requires_attention")
            self._save_html_dump("submit_requires_attention")
            raise RuntimeError(f"SafetyCulture still has required items. url='{self.page.url}', screenshot='{ss}'")
        if state["submitted"] and (not self._assigned_ace or urlsplit(self.page.url).path.rstrip("/") == audit_path):
            self._verified_audit = (self.current_template, self.current_site, audit_path)
            self._log("  Submit complete dialog detected")
            self._click_dialog_button(['button:has-text("Save and close")', 'button:has-text("Close")'])
            time.sleep(PAGE_LOAD_WAIT)
            return

        dialogs = self.page.locator('[role="dialog"]:visible, [class*="modal"]:visible')
        confirmed = False
        confirm_sels = [
            'button:has-text("Complete inspection")',
            'button:has-text("Complete")',
            'button:has-text("Confirm")',
            'button:has-text("Submit")',
            'button:has-text("Done")',
            'button:has-text("OK")',
            'button:has-text("Yes")',
        ]
        if dialogs.count() > 0:
            for i in range(dialogs.count()):
                dialog = dialogs.nth(i)
                try:
                    if not dialog.is_visible():
                        continue
                except:
                    continue
                for sel in confirm_sels:
                    btn = dialog.locator(sel).first
                    if btn.count() > 0:
                        try:
                            btn.scroll_into_view_if_needed()
                            btn.click(timeout=5000)
                            confirmed = True
                            break
                        except:
                            continue
                if confirmed:
                    break
        elif not self._assigned_ace:
            confirmed = self._click_first_found(confirm_sels, timeout=3000)

        if self._assigned_ace:
            # The completion receipt can appear after the confirmation dialog closes.
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                state = self._visible_dialog_state()
                if state["submitted"] or state["attention"]:
                    break
                time.sleep(0.25)
        else:
            time.sleep(1.0)
        if self._detect_safetyculture_error():
            if self._assigned_ace:
                raise InspectionPageLost("Submission not confirmed after server error. Check this inspection before retrying.")
            self._raise_safetyculture_error_popup("safetyculture_error_submit")
        state = self._visible_dialog_state()
        if state["attention"]:
            self._log(f"  SafetyCulture requires attention: {state['buttons']}")
            ss = self._screenshot_error("submit_requires_attention")
            self._save_html_dump("submit_requires_attention")
            raise RuntimeError(f"SafetyCulture still has required items. url='{self.page.url}', screenshot='{ss}'")
        if state["submitted"] and (not self._assigned_ace or urlsplit(self.page.url).path.rstrip("/") == audit_path):
            self._verified_audit = (self.current_template, self.current_site, audit_path)
            self._log("  Submit complete dialog detected")
            self._click_dialog_button(['button:has-text("Save and close")', 'button:has-text("Close")'])
            time.sleep(PAGE_LOAD_WAIT)
            return

        if self._assigned_ace:
            raise InspectionPageLost(
                "Submission not confirmed for this inspection. Check its status before retrying."
            )
        if dialogs.count() > 0 and not confirmed:
            self._log(f"  DEBUG: visible dialog buttons: {self._visible_dialog_button_texts()}")
            ss = self._screenshot_error("confirm_submit_button_not_found")
            self._save_html_dump("confirm_submit_button_not_found")
            raise RuntimeError(f"Confirm submit button not found. url='{self.page.url}', screenshot='{ss}'")
        time.sleep(PAGE_LOAD_WAIT)
        try:
            self.page.wait_for_load_state("networkidle", timeout=15000)
        except PWTimeout:
            pass

    def _visible_dialog_state(self) -> dict:
        state = {"text": "", "buttons": "", "submitted": False, "attention": False}
        try:
            data = self.page.evaluate(
                """
                () => {
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0;
                    };
                    const normalize = (s) => (s || "").replace(/\\s+/g, " ").trim();
                    const dialogs = Array.from(document.querySelectorAll("[role='dialog'], [class*='modal']"))
                        .filter(visible);
                    const text = dialogs.map((d) => normalize(d.innerText || d.textContent || "")).join(" | ");
                    const buttons = dialogs.flatMap((d) => Array.from(d.querySelectorAll("button,[role='button']")))
                        .filter(visible)
                        .map((b) => normalize(b.innerText || b.getAttribute("aria-label") || ""))
                        .filter(Boolean);
                    return { text, buttons };
                }
                """
            )
            text = data.get("text", "")
            buttons = " | ".join(data.get("buttons", []))
            low = f"{text} | {buttons}".lower()
            state.update({"text": text, "buttons": buttons})
            state["submitted"] = (
                any(b.strip().lower() == "view & export report" for b in data.get("buttons", []))
                if self._assigned_ace else "view & export report" in low or "save and close" in low
            )
            state["attention"] = (
                "requires attention" in low or
                "pending item" in low or
                "review inspection" in low or
                "save as in progress" in low
            )
        except:
            pass
        return state

    def _click_dialog_button(self, selectors: list) -> bool:
        for sel in selectors:
            try:
                dialogs = self.page.locator('[role="dialog"]:visible, [class*="modal"]:visible')
                for i in range(dialogs.count()):
                    btn = dialogs.nth(i).locator(sel).first
                    if btn.count() > 0 and btn.is_visible():
                        btn.click(timeout=3000)
                        return True
            except:
                continue
        return False

    def _visible_dialog_button_texts(self) -> str:
        try:
            values = self.page.evaluate(
                """
                () => {
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0;
                    };
                    const dialogs = Array.from(document.querySelectorAll("[role='dialog'], [class*='modal']"))
                        .filter(visible);
                    const buttons = dialogs.flatMap((d) => Array.from(d.querySelectorAll("button,[role='button']")));
                    return buttons
                        .filter(visible)
                        .map((b) => (b.innerText || b.getAttribute("aria-label") || "").replace(/\\s+/g, " ").trim())
                        .filter(Boolean)
                        .slice(0, 12);
                }
                """
            )
            return " | ".join(values)
        except:
            return ""

    def _scroll_to_section(self, name: str):
        el = self.page.locator(f'text="{name}"').first
        if el.count() > 0:
            el.scroll_into_view_if_needed(); time.sleep(SCROLL_DELAY)
        else:
            self._slow_scroll(3)

    def _slow_scroll(self, steps=3):
        for _ in range(steps):
            self.page.evaluate(f"window.scrollBy(0, {SECTION_SCROLL_STEP})")
            time.sleep(0.3)

    def _scroll_to_bottom(self):
        prev = 0
        for _ in range(50):
            self.page.evaluate(f"window.scrollBy(0, {SECTION_SCROLL_STEP})")
            time.sleep(0.2)
            cur = self.page.evaluate("window.scrollY")
            if cur == prev: break
            prev = cur

    # ── Utilities ──
    def _safe_click(self, loc: Locator, retries=MAX_RETRIES):
        for i in range(retries):
            try:
                loc.wait_for(state="visible", timeout=DEFAULT_TIMEOUT)
                loc.scroll_into_view_if_needed(); time.sleep(0.2)
                loc.click(); return
            except PWTimeout:
                if i < retries - 1: time.sleep(RETRY_DELAY)
                else: raise RuntimeError("Element not clickable")

    def _find_first(self, sels: list, timeout=3000) -> Optional[Locator]:
        for s in sels:
            try:
                el = self.page.locator(s).first
                el.wait_for(state="visible", timeout=timeout)
                return el
            except: continue
        return None

    def _click_first_found(self, sels: list, timeout=None) -> bool:
        t = timeout or DEFAULT_TIMEOUT
        for s in sels:
            try:
                el = self.page.locator(s).first
                el.wait_for(state="visible", timeout=t)
                el.scroll_into_view_if_needed(); el.click()
                return True
            except: continue
        return False

    def _check_state(self):
        if self._stopped: raise StopRequested()
        while self._paused:
            time.sleep(0.5)
            if self._stopped: raise StopRequested()
        if self.page and self._detect_safetyculture_error():
            self._raise_safetyculture_error_popup("safetyculture_error_popup")

    def _screenshot_error(self, name: str) -> Optional[str]:
        try:
            os.makedirs(SCREENSHOT_DIR, exist_ok=True)
            path = os.path.join(SCREENSHOT_DIR, f"{name}.png")
            self.page.screenshot(path=path)
            self._log(f"    Screenshot: {path}")
            return path
        except: return None

    def _save_html_dump(self, name: str):
        try:
            os.makedirs(SCREENSHOT_DIR, exist_ok=True)
            path = os.path.join(SCREENSHOT_DIR, f"{name}.html")
            html = self.page.content()
            with open(path, "w", encoding="utf-8") as f:
                f.write(html)
        except: pass

    # ── Popup Dismiss ──
    def _dismiss_popups(self):
        """Detect and close unexpected popups/dialogs."""
        if self._detect_safetyculture_error():
            self._raise_safetyculture_error_popup("safetyculture_error_popup")
        try:
            for sel in POPUP_DISMISS_SELECTORS:
                btn = self.page.locator(sel)
                if btn.count() > 0 and btn.first.is_visible():
                    btn.first.click(timeout=2000)
                    self._log("    Dismissed popup")
                    time.sleep(0.5)
                    return True
        except:
            pass
        # Check session expired
        if self._detect_session_expired():
            self._handle_session_expired()
            return True
        return False

    def _raise_safetyculture_error_popup(self, name: str):
        ss = self._screenshot_error(name)
        self._save_html_dump(name)
        raise SafetyCultureTransientError(
            f"SafetyCulture error popup appeared. url='{self.page.url}', screenshot='{ss}'"
        )

    def _recover_after_safetyculture_error(self):
        """Leave the broken draft so the next attempt starts a fresh inspection."""
        self._log("  Recovering from SafetyCulture popup before retry...")
        self._abandon_current_inspection("safetyculture_error")

    def _abandon_current_inspection(self, reason: str = ""):
        """Leave a failed draft so the next template starts from a clean page."""
        if not self.page:
            return
        self._log(f"  Leaving failed draft{f' ({reason})' if reason else ''}...")
        try:
            self.page.keyboard.press("Escape")
            time.sleep(0.5)
        except:
            pass

        try:
            self.page.once("dialog", lambda dialog: dialog.accept())
        except:
            pass

        for sel in [
            'button:has-text("Close")',
            'button[aria-label="Close"]',
            'button:has-text("Cancel")',
        ]:
            try:
                btn = self.page.locator(sel).first
                if btn.count() > 0 and btn.is_visible():
                    btn.click(timeout=2000)
                    time.sleep(0.5)
                    break
            except:
                continue

        try:
            self.page.goto(SC_INSPECTIONS_URL, timeout=30000)
            time.sleep(PAGE_LOAD_WAIT)
        except Exception as e:
            self._log(f"  Recovery navigation warning: {str(e)[:80]}")

        for sel in [
            'button:has-text("Discard")',
            'button:has-text("Leave")',
            'button:has-text("Leave page")',
            'button:has-text("Don\'t save")',
        ]:
            try:
                btn = self.page.locator(sel).first
                if btn.count() > 0 and btn.is_visible():
                    btn.click(timeout=3000)
                    time.sleep(1)
                    break
            except:
                continue

    def _detect_safetyculture_error(self) -> bool:
        try:
            return bool(self.page.evaluate(
                """
                () => {
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 &&
                            rect.height > 0;
                    };
                    const text = Array.from(document.querySelectorAll(
                        "[role='dialog'], [class*='modal'], body"
                    ))
                        .filter(visible)
                        .map((el) => (el.innerText || el.textContent || "").replace(/\\s+/g, " "))
                        .join(" | ");
                    return (
                        /an error has occurred/i.test(text) &&
                        (/please refresh this page/i.test(text) ||
                         /try answering this question again/i.test(text))
                    ) || (
                        /something went wrong/i.test(text) &&
                        /please check your connection and refresh this page/i.test(text)
                    );
                }
                """
            ))
        except:
            return False

    def _detect_session_expired(self) -> bool:
        """Check if session expired dialog appeared."""
        try:
            expired = self.page.locator('text=/session.*expired/i, text=/logged.*out/i, text=/sign.*in.*again/i')
            return expired.count() > 0 and expired.first.is_visible()
        except:
            return False

    def _handle_session_expired(self):
        """Re-login when session expires mid-run."""
        self._log("  Session expired - re-logging in...")
        try:
            self.page.goto(SC_LOGIN_URL)
            time.sleep(PAGE_LOAD_WAIT)
            if has_saved_credentials(self.account_name):
                creds = load_credentials(self.account_name)
                if creds and self._auto_fill_login(creds[0], creds[1]):
                    self.page.wait_for_url(
                        lambda url: "/login" not in url and "safetyculture" in url, timeout=30000)
                    time.sleep(PAGE_LOAD_WAIT)
                    save_session_state(self.page, self.account_name)
                    self._log("  Re-login OK")
                    return
            self._log("  Re-login failed - manual intervention needed")
        except Exception as e:
            self._log(f"  Re-login error: {e}")

    # ── Network Retry Wrapper ──
    def _with_retry(self, action_name: str, fn, max_retries=RUN_RETRY_MAX):
        """Execute fn with retry on network/page errors."""
        for attempt in range(max_retries):
            try:
                return fn()
            except PWTimeout:
                if attempt < max_retries - 1:
                    self._log(f"    Retry {action_name} ({attempt+1}/{max_retries})...")
                    self._dismiss_popups()
                    time.sleep(RETRY_DELAY)
                else:
                    raise
            except Exception as e:
                err_str = str(e).lower()
                if any(k in err_str for k in ["net::", "navigation", "target closed", "crashed"]):
                    if attempt < max_retries - 1:
                        self._log(f"    Network error in {action_name}, retry ({attempt+1})...")
                        time.sleep(RETRY_DELAY * 2)
                        # Try to recover page
                        try:
                            self.page.reload()
                            time.sleep(PAGE_LOAD_WAIT)
                        except:
                            pass
                    else:
                        raise
                else:
                    raise

    # ── Dry Run (validate template on SC) ──
    def dry_run_validate(self, data: InspectionData) -> dict:
        """
        Open SC and check template + questions exist without submitting.
        Returns: {ok: bool, missing_questions: [], template_found: bool}
        """
        result = {"ok": True, "template_found": False, "missing_questions": []}
        try:
            self._go_to_inspections()
            # Check template exists
            start_sels = ['button:has-text("Start inspection")', 'button:has-text("New inspection")']
            self._click_first_found(start_sels)
            time.sleep(PAGE_LOAD_WAIT)

            search = self._find_first(['input[placeholder*="Search"]', 'input[type="search"]'], timeout=5000)
            if search:
                search.fill(""); time.sleep(0.2)
                search.type(data.template_name, delay=50)
                time.sleep(PAGE_LOAD_WAIT)

            tmpl = self.page.locator(f'text="{data.template_name}"').first
            if tmpl.count() == 0:
                result["ok"] = False
                result["template_found"] = False
                self._log(f"  DRY RUN: Template NOT found: {data.template_name}")
                # Close the dialog
                self.page.keyboard.press("Escape")
                return result

            result["template_found"] = True
            tmpl.click()
            time.sleep(STEP_DELAY)
            self._click_first_found(['button:has-text("Start")', 'button:has-text("Begin")'], timeout=5000)
            time.sleep(PAGE_LOAD_WAIT)
            self.page.wait_for_load_state("networkidle")

            # Check questions
            for item in data.items[:10]:  # Check first 10 questions
                q_el = self.page.locator(f'text="{item.question}"').first
                if q_el.count() == 0:
                    short = item.question[:35]
                    q_el = self.page.locator(f'text=/{short}/i').first
                if q_el.count() == 0:
                    result["missing_questions"].append(item.question[:50])

            if result["missing_questions"]:
                result["ok"] = False

            # Discard the inspection (don't submit)
            self.page.goto(SC_INSPECTIONS_URL)
            time.sleep(PAGE_LOAD_WAIT)
            # Handle "discard" popup if any
            discard = self.page.locator('button:has-text("Discard"), button:has-text("Leave")')
            if discard.count() > 0:
                discard.first.click()
                time.sleep(1)

        except Exception as e:
            result["ok"] = False
            self._log(f"  DRY RUN error: {e}")

        return result

    # ── Heartbeat ──
    def _heartbeat(self):
        """Update watchdog heartbeat."""
        try:
            from watchdog import beat
            beat()
        except:
            pass

    def _log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        full = f"[{ts}] {msg}"
        logger.info(msg)
        self.log_callback(full)
        self._heartbeat()


class StopRequested(Exception):
    pass


class InspectionPageLost(RuntimeError):
    pass


class SafetyCultureTransientError(Exception):
    pass


class BrowserClosedError(Exception):
    pass
