"""
breeze_login_auto.py  —  Auto-generate ICICI Direct Breeze session token
=========================================================================
Works headlessly using Selenium + TOTP (or waits for manual OTP entry).

WHAT IT DOES
  1. Opens the Breeze OAuth login URL in Chrome
  2. Fills in User ID + Password automatically
  3. Fills TOTP from BreezeTotpKey (if set) or waits for you to type OTP manually
  4. Captures the session_token from the redirect URL
  5. Saves it to breezeCred.py and a daily JSON cache

HOW TO RUN
  python breeze_login_auto.py

  Or import from another script:
      from breeze_login_auto import get_breeze
      breeze = get_breeze()   # returns an authenticated BreezeConnect instance

FIRST-TIME SETUP
  1. Fill in breezeCred.py:
       BreezeApiKey, BreezeSecretKey, BreezeUserId, BreezePassword
       (optionally BreezeTotpKey for fully-headless login)
  2. pip install selenium webdriver-manager pyotp breeze-connect

NOTES
  · The session token is valid for one trading day (expires overnight)
  · On days when the market is closed the token may not be refreshable
    until the next market open — this is an ICICI limitation
  · If Chrome fails, install ChromeDriver manually from chromedriver.chromium.org
    and set CHROMEDRIVER_PATH below
"""

import os
import re
import json
import time
import ast
from datetime import date, datetime

try:
    import pyotp
    PYOTP_AVAILABLE = True
except ImportError:
    PYOTP_AVAILABLE = False

try:
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    from selenium.webdriver.chrome.service import Service
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC
    SELENIUM_AVAILABLE = True
except ImportError:
    SELENIUM_AVAILABLE = False

try:
    from webdriver_manager.chrome import ChromeDriverManager
    WDM_AVAILABLE = True
except ImportError:
    WDM_AVAILABLE = False

from breeze_connect import BreezeConnect
import breezeCred as bc

# ── Config ────────────────────────────────────────────────────────
CACHE_FILE        = "breeze_session_cache.json"
BREEZE_CRED_FILE  = os.path.join(os.path.dirname(os.path.abspath(__file__)), "breezeCred.py")
CHROMEDRIVER_PATH = ""      # Leave blank to auto-download via webdriver-manager
LOGIN_TIMEOUT_SEC = 120     # Max seconds to wait for user to complete OTP step


# ── Cache helpers ─────────────────────────────────────────────────

def _load_cached_session() -> str | None:
    """Return today's session token from cache, or None if stale/missing."""
    try:
        with open(CACHE_FILE) as f:
            data = json.load(f)
        if data.get("date") == date.today().isoformat():
            token = data.get("session_token", "")
            if token:
                print(f"[+] Reusing today's Breeze session token (cached {data.get('time', '')})")
                return token
    except Exception:
        pass
    return None


def _save_session(session_token: str):
    """Persist session token to JSON cache AND back-write breezeCred.py."""
    now = datetime.now()

    # JSON cache
    with open(CACHE_FILE, "w") as f:
        json.dump({
            "session_token": session_token,
            "date":          now.date().isoformat(),
            "time":          now.strftime("%H:%M:%S"),
        }, f, indent=2)

    # Rewrite breezeCred.py — preserves all other variables, just updates token
    try:
        with open(BREEZE_CRED_FILE, "r") as f:
            src = f.read()

        # Replace the BreezeSessionToken line
        new_line = f'BreezeSessionToken = "{session_token}"'
        src_new  = re.sub(r'^BreezeSessionToken\s*=.*$', new_line,
                          src, flags=re.MULTILINE)
        if 'BreezeSessionToken' not in src_new:
            src_new += f'\nBreezeSessionToken = "{session_token}"\n'

        with open(BREEZE_CRED_FILE, "w") as f:
            f.write(src_new)
    except Exception as exc:
        print(f"[!] Could not update breezeCred.py: {exc}")

    print(f"[+] Session token saved  ({now.strftime('%H:%M:%S')})")


# ── Selenium login ────────────────────────────────────────────────

def _build_driver() -> webdriver.Chrome:
    """Create a Chrome WebDriver (auto-downloads ChromeDriver if needed)."""
    options = webdriver.ChromeOptions()
    # Headless by default: the login types the user id, password and TOTP into a real page.
    # With a visible window those are rendered on screen (and captured by any screen share or
    # recording). Headless keeps the whole exchange inside the backend process — nothing is
    # displayed. Set BREEZE_LOGIN_VISIBLE=1 only when debugging the flow yourself.
    if os.getenv("BREEZE_LOGIN_VISIBLE", "").strip() not in ("1", "true", "True"):
        options.add_argument("--headless=new")
        options.add_argument("--window-size=1280,900")
    if os.name != "nt":                      # Linux cloud runners
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--ignore-certificate-errors")
    options.add_argument("--ignore-ssl-errors")
    options.add_argument("--log-level=3")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-logging", "enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)

    if CHROMEDRIVER_PATH:
        service = Service(CHROMEDRIVER_PATH)
    elif WDM_AVAILABLE and os.name == "nt":   # Linux runners ship chromedriver on PATH
        service = Service(ChromeDriverManager().install())
    else:
        service = Service()     # Assumes chromedriver is on PATH

    driver = webdriver.Chrome(service=service, options=options)
    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
        "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    })
    return driver


_DEBUG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "research", "login_debug")
_dump_n = [0]


def _dump(driver, tag: str) -> None:
    """
    Save a screenshot + sanitised DOM snapshot for each login step.

    Purpose: the login runs on your machine, so this is the only way to see
    what the page actually looks like at the point it stalls. Field values are
    stripped from the HTML so no credential is written to disk.

    OFF BY DEFAULT. The HTML is sanitised, but the .png is a picture of a filled-in login
    form — the user id and the six TOTP digits are visible in it even though the text dumps
    are clean. Writing that to disk on every login is an unnecessary standing risk, so it now
    only happens when you explicitly ask for it: set BREEZE_LOGIN_DEBUG=1 while diagnosing.
    """
    if os.getenv("BREEZE_LOGIN_DEBUG", "").strip() not in ("1", "true", "True"):
        return
    try:
        os.makedirs(_DEBUG_DIR, exist_ok=True)
        _dump_n[0] += 1
        stem = os.path.join(_DEBUG_DIR, f"{_dump_n[0]:02d}_{tag}")
        try:
            driver.save_screenshot(stem + ".png")
        except Exception:
            pass
        html = driver.page_source or ""
        # never persist typed-in values
        html = re.sub(r'(<input[^>]*?)\svalue="[^"]*"', r'\1 value="[stripped]"',
                      html, flags=re.IGNORECASE)
        with open(stem + ".html", "w", encoding="utf-8", errors="replace") as f:
            f.write(f"<!-- url: {driver.current_url} -->\n{html}")
        # a compact index of the interactive controls on this page
        with open(stem + ".controls.txt", "w", encoding="utf-8", errors="replace") as f:
            f.write(f"url: {driver.current_url}\n\n")
            for sel in ("input", "button", "a", "select", "label",
                        "div[role='tab']", "iframe"):
                try:
                    els = driver.find_elements(By.CSS_SELECTOR, sel)
                except Exception:
                    continue
                for el in els:
                    try:
                        f.write(
                            f"{sel:16s} type={el.get_attribute('type')!r:12s} "
                            f"id={el.get_attribute('id')!r:22s} "
                            f"name={el.get_attribute('name')!r:20s} "
                            f"class={(el.get_attribute('class') or '')[:40]!r:42s} "
                            f"disabled={el.get_attribute('disabled')!r:6s} "
                            f"shown={el.is_displayed()!r:6s} "
                            f"sel={el.is_selected() if el.get_attribute('type') in ('checkbox','radio') else '-'} "
                            f"text={(el.text or '')[:45]!r}\n")
                    except Exception:
                        continue
        print(f"[dbg] captured {os.path.basename(stem)}.(png|html|controls.txt)")
    except Exception as exc:
        print(f"[dbg] capture failed for {tag}: {exc}")


def _robust_click(driver, el) -> bool:
    """
    Click an element that may be hidden under a styled overlay.

    The ICICI Breeze login page renders its terms checkbox as a real
    <input type="checkbox"> covered by a styled <label>/<span>, so a plain
    element.click() raises ElementClickInterceptedException and the login
    silently stalls with the Login button still disabled. We escalate through
    five strategies and stop at the first that works.
    """
    from selenium.webdriver.common.action_chains import ActionChains

    try:
        driver.execute_script(
            "arguments[0].scrollIntoView({block:'center',inline:'center'});", el)
        time.sleep(0.2)
    except Exception:
        pass

    # 1. native click
    try:
        el.click()
        return True
    except Exception:
        pass
    # 2. move-then-click (handles some overlay cases)
    try:
        ActionChains(driver).move_to_element(el).pause(0.1).click().perform()
        return True
    except Exception:
        pass
    # 3. JS click on the input itself — defeats the overlay
    try:
        driver.execute_script("arguments[0].click();", el)
        return True
    except Exception:
        pass
    # 4. click the associated <label for=...>, which is what a human hits
    try:
        eid = el.get_attribute("id")
        if eid:
            lab = driver.find_element(By.CSS_SELECTOR, f"label[for='{eid}']")
            driver.execute_script("arguments[0].click();", lab)
            return True
    except Exception:
        pass
    # 5. last resort: set .checked and fire the events the page listens for
    try:
        driver.execute_script(
            "arguments[0].checked = true;"
            "arguments[0].dispatchEvent(new Event('input',{bubbles:true}));"
            "arguments[0].dispatchEvent(new Event('change',{bubbles:true}));", el)
        return True
    except Exception:
        return False


def _tick_terms_checkboxes(driver, verbose: bool = True) -> int:
    """
    Tick every visible unchecked checkbox, in the main document and inside any
    iframes. Returns how many ended up selected.

    This is the fix for the login hanging: without it the Login/Submit button
    stays disabled and the script waits out its timeout.
    """
    def _sweep() -> int:
        n = 0
        for b in driver.find_elements(By.CSS_SELECTOR, "input[type='checkbox']"):
            try:
                if b.is_selected():
                    n += 1
                    continue
                _robust_click(driver, b)
                time.sleep(0.15)
                if b.is_selected():
                    n += 1
                    if verbose:
                        cid = b.get_attribute("id") or b.get_attribute("name") or "?"
                        print(f"[*] Ticked checkbox: {cid}")
            except Exception:
                continue
        return n

    total = _sweep()
    if total == 0:
        # checkbox might live in an iframe
        frames = driver.find_elements(By.CSS_SELECTOR, "iframe")
        for i, fr in enumerate(frames):
            try:
                driver.switch_to.frame(fr)
                got = _sweep()
                driver.switch_to.default_content()
                if got:
                    if verbose:
                        print(f"[*] Ticked {got} checkbox(es) inside iframe {i}")
                    total += got
                    break
            except Exception:
                try:
                    driver.switch_to.default_content()
                except Exception:
                    pass
    if verbose and total == 0:
        print("[*] No checkboxes found on this step (may not be required here)")
    return total


def _click_submit(driver, selectors) -> bool:
    """Wait for an enabled submit control, then click it robustly."""
    deadline = time.time() + 15
    while time.time() < deadline:
        for sel in selectors:
            try:
                for el in driver.find_elements(By.CSS_SELECTOR, sel):
                    if not el.is_displayed():
                        continue
                    disabled = (el.get_attribute("disabled")
                                or "disabled" in (el.get_attribute("class") or ""))
                    if disabled:
                        continue
                    if _robust_click(driver, el):
                        return True
            except Exception:
                continue
        time.sleep(0.5)
    return False


def _find_digit_boxes(driver):
    """
    Locate ICICI's per-digit authenticator inputs.

    Observed on api.icicidirect.com/apiuser/tradelogin: six visible
    <input type="text"> with NO id, NO name and NO maxlength, distinguishable
    only by class 'form-control-2 ... text-center'. Ordered left-to-right by
    their on-screen x position so digits land in the right cells.
    """
    out = []
    try:
        for el in driver.find_elements(By.CSS_SELECTOR, "input[type='text']"):
            try:
                if not el.is_displayed() or not el.is_enabled():
                    continue
                cls = el.get_attribute("class") or ""
                if "form-control-2" not in cls and "text-center" not in cls:
                    continue
                if (el.get_attribute("id") or "") in ("txtuid", "txtPass"):
                    continue
                out.append(el)
            except Exception:
                continue
    except Exception:
        return []
    try:
        out.sort(key=lambda e: (e.location.get("y", 0) // 20, e.location.get("x", 0)))
    except Exception:
        pass
    return out


def _fill_digit_boxes(driver, boxes, code: str) -> bool:
    """
    Type one character per box, firing the input/change events the page's JS
    uses to assemble its hidden `hiotp` field and enable the submit button.
    """
    filled = 0
    for el, ch in zip(boxes, code):
        try:
            try:
                el.clear()
            except Exception:
                pass
            el.click()
            el.send_keys(ch)
            time.sleep(0.08)
            if (el.get_attribute("value") or "") != ch:
                # some builds re-render the cell; force it and fire events
                driver.execute_script(
                    "arguments[0].value = arguments[1];"
                    "arguments[0].dispatchEvent(new Event('input',{bubbles:true}));"
                    "arguments[0].dispatchEvent(new Event('change',{bubbles:true}));"
                    "arguments[0].dispatchEvent(new KeyboardEvent('keyup',{bubbles:true}));",
                    el, ch)
            filled += 1
        except Exception:
            continue
    return filled == len(code)


def _select_totp_method(driver) -> bool:
    """
    Switch the 2FA step from SMS-OTP to authenticator/TOTP.

    ICICI renders this as a radio, tab or anchor depending on the build, so we
    match on value/id/name/visible-text rather than a single fixed selector.
    """
    pats = ("totp", "authenticat", "external")
    # radios and buttons first
    for sel in ["input[type='radio']", "button", "a", "label", "span", "div[role='tab']"]:
        try:
            els = driver.find_elements(By.CSS_SELECTOR, sel)
        except Exception:
            continue
        for el in els:
            try:
                if not el.is_displayed():
                    continue
                blob = " ".join(filter(None, [
                    (el.get_attribute("value") or ""),
                    (el.get_attribute("id") or ""),
                    (el.get_attribute("name") or ""),
                    (el.text or ""),
                ])).lower()
                if any(p in blob for p in pats) and "otp" not in blob.replace("totp", ""):
                    if _robust_click(driver, el):
                        print(f"[*] Selected TOTP/authenticator 2FA method ({sel})")
                        time.sleep(1.0)
                        return True
            except Exception:
                continue
    print("[*] No explicit TOTP method selector found (page may already default to it)")
    return False


def _extract_session_token(driver) -> str | None:
    """
    Pull the Breeze session token from the redirect.

    ICICI returns it as `apisession` (and older builds as `API_Session`), NOT
    as `session_token`. The original regex only looked for `session_token=`, so
    it never matched and the login always fell through to its timeout - the
    main reason it appeared to need manual help.
    """
    keys = ("apisession", "session_token", "api_session", "API_Session", "sessionToken")
    # 1. query string of the current URL
    try:
        url = driver.current_url or ""
    except Exception:
        url = ""
    for k in keys:
        m = re.search(rf'[?&]{k}=([^&#\s]+)', url, re.IGNORECASE)
        if m:
            return m.group(1)
    # 2. a hidden/visible form input holding the token
    for k in keys:
        for sel in (f"input[name='{k}']", f"#{k}"):
            try:
                for el in driver.find_elements(By.CSS_SELECTOR, sel):
                    v = el.get_attribute("value")
                    if v and len(v) >= 4:
                        return v
            except Exception:
                pass
    # 3. anywhere in the page source
    try:
        src = driver.page_source or ""
        for k in keys:
            m = re.search(rf'{k}["\'\s:=]+([A-Za-z0-9_\-]{{4,}})', src, re.IGNORECASE)
            if m:
                return m.group(1)
    except Exception:
        pass
    return None


def _selenium_login(api_key: str, user_id: str, password: str,
                    totp_key: str) -> str:
    """
    Drives Chrome to complete the ICICI Breeze OAuth login.
    Returns the session_token string.
    """
    if not SELENIUM_AVAILABLE:
        raise ImportError("Install selenium:  pip install selenium webdriver-manager")

    login_url = f"https://api.icicidirect.com/apiuser/login?api_key={api_key}"
    # never log the URL verbatim: it carries the api_key as a query parameter
    print("[*] Opening Breeze login page (api_key redacted)")
    driver = _build_driver()
    wait   = WebDriverWait(driver, 30)

    try:
        driver.get(login_url)
        time.sleep(2)
        _dump(driver, "loaded")

        # ── Step 1: User ID ───────────────────────────────────────
        uid_selectors = ["#txtuid", "#userid", "[name='userId']",
                         "input[placeholder*='User']", "input[type='text']"]
        uid_field = None
        for sel in uid_selectors:
            try:
                uid_field = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, sel)))
                break
            except Exception:
                continue
        if uid_field is None:
            raise RuntimeError("Could not locate User ID field on login page")

        uid_field.clear()
        uid_field.send_keys(user_id)
        print(f"[*] Entered User ID: {'*' * max(0, len(user_id) - 4)}{user_id[-4:]}")

        # ── Step 2: Password ──────────────────────────────────────
        pwd_selectors = ["#txtPass", "#password", "[name='password']",
                         "input[type='password']"]
        pwd_field = None
        for sel in pwd_selectors:
            try:
                pwd_field = driver.find_element(By.CSS_SELECTOR, sel)
                break
            except Exception:
                continue
        if pwd_field is None:
            raise RuntimeError("Could not locate Password field")

        pwd_field.clear()
        pwd_field.send_keys(password)
        print("[*] Entered Password")

        # ── Step 2b: tick the terms checkbox ──────────────────────
        # MUST happen before submitting: ICICI keeps the Login button
        # disabled until the agree-to-terms box is checked, which is why the
        # login used to hang here.
        _tick_terms_checkboxes(driver)
        _dump(driver, "filled_ticked")

        # ── Step 3: Submit login form ─────────────────────────────
        submit_selectors = ["button[type='submit']", "#btnlogin", ".login-btn",
                            "button.btn-primary", "input[type='submit']"]
        submitted = _click_submit(driver, submit_selectors)
        if not submitted:
            # Try pressing Enter on password field
            from selenium.webdriver.common.keys import Keys
            pwd_field.send_keys(Keys.RETURN)
            submitted = True
        print("[*] Submitted login form")
        time.sleep(3)

        # Some ICICI flows show the terms checkbox only on the page that
        # follows the credential POST — sweep again, harmlessly if absent.
        _tick_terms_checkboxes(driver, verbose=False)
        _dump(driver, "after_login_post")

        # ── Step 3b: choose the AUTHENTICATOR/TOTP 2FA method ─────
        # The 2FA page defaults to OTP-by-SMS. If we leave it there, the TOTP
        # code we generate is validated against an SMS OTP and rejected, which
        # is the second reason the login could not complete unattended.
        _dump(driver, "twofa_page")
        # Only hunt for a method switcher if the authenticator input is NOT
        # already on screen. ICICI defaults to TOTP and offers a 'Verify with
        # OTP' link that switches AWAY to SMS - we must not touch it.
        if totp_key and len(_find_digit_boxes(driver)) < 4:
            _select_totp_method(driver)

        # ── Step 4: OTP / TOTP ────────────────────────────────────
        # ICICI may show an OTP or TOTP input
        otp_selectors = ["#mfaData", "#otp", "[name='otp']", "[name='mfa']",
                         "input[placeholder*='OTP']", "input[placeholder*='TOTP']",
                         "input[maxlength='6']", "input[maxlength='8']"]
        # Wait for EITHER a single OTP field or the 6-box digit layout.
        otp_field, digit_boxes = None, []
        for _ in range(20):
            digit_boxes = _find_digit_boxes(driver)
            if len(digit_boxes) >= 4:
                break
            for sel in otp_selectors:
                try:
                    candidate = driver.find_element(By.CSS_SELECTOR, sel)
                    if candidate.is_displayed() and candidate.is_enabled():
                        otp_field = candidate
                        break
                except Exception:
                    pass
            if otp_field:
                break
            time.sleep(1)

        if digit_boxes or otp_field:
            if totp_key and PYOTP_AVAILABLE:
                totp_code = pyotp.TOTP(totp_key).now()
                if digit_boxes:
                    # ICICI's authenticator step is 6 separate single-char
                    # inputs with no id/name/maxlength, so one digit goes into
                    # each box; typing all 6 into the first box does nothing.
                    ok = _fill_digit_boxes(driver, digit_boxes, totp_code)
                    print(f"[*] Entered TOTP across {len(digit_boxes)} digit boxes"
                          f"{'' if ok else ' (PARTIAL)'}")
                else:
                    otp_field.clear()
                    otp_field.send_keys(totp_code)
                    print(f"[*] Entered TOTP automatically: {totp_code}")

                time.sleep(1)
                _tick_terms_checkboxes(driver, verbose=False)
                # '#Button1' is the real submit on the authenticator page;
                # keep the generic list as a fallback for other builds.
                _click_submit(driver, ["#Button1", "#btnSubmit"]
                              + submit_selectors + [".submit-btn"])
                time.sleep(2)
                _dump(driver, "after_totp")
            else:
                print("[!] OTP field detected but no BreezeTotpKey set.")
                print(f"    Please enter OTP manually in the browser window.")
                print(f"    Waiting up to {LOGIN_TIMEOUT_SEC}s...")
        else:
            print("[*] No OTP field found — may proceed directly to redirect")

        # ── Step 5: Wait for session_token in URL or page ─────────
        print("[*] Waiting for session_token in redirect URL...")
        session_token = None
        deadline = time.time() + LOGIN_TIMEOUT_SEC

        last_url = ""
        while time.time() < deadline:
            time.sleep(1)
            session_token = _extract_session_token(driver)
            if session_token:
                print(f"[+] Captured session token ({len(session_token)} chars)")
                break
            # keep nudging: some builds park on an interstitial with a Continue
            # button, or re-show the terms box after 2FA
            try:
                cur = driver.current_url or ""
                if cur != last_url:
                    last_url = cur
                    print(f"[*] at: {cur[:110]}")
                _tick_terms_checkboxes(driver, verbose=False)
                _click_submit(driver, ["button[type='submit']", "#btnSubmit",
                                       ".submit-btn", "button.btn-primary"])
            except Exception:
                pass

        if not session_token:
            _dump(driver, "no_token")
            raise RuntimeError(
                "Could not capture session_token within the timeout.\n"
                "  • Check that your Breeze app's redirect URL is configured\n"
                "  • Try completing the OTP step manually and rerunning\n"
                "  • Ensure BreezeUserId / BreezePassword in breezeCred.py are correct"
            )

        return session_token

    finally:
        driver.quit()


# ── Public API ────────────────────────────────────────────────────

def get_session_token(force_refresh: bool = False) -> str:
    """
    Return a valid Breeze session token.
    Uses today's cached token if available, otherwise performs Selenium login.
    Set force_refresh=True to bypass cache and always do a fresh login.
    """
    if not force_refresh:
        cached = _load_cached_session()
        if cached:
            return cached

    # Validate credentials
    api_key   = bc.BreezeApiKey.strip()
    secret    = bc.BreezeSecretKey.strip()
    user_id   = bc.BreezeUserId.strip()
    password  = bc.BreezePassword.strip()
    totp_key  = bc.BreezeTotpKey.strip()

    missing = [k for k, v in [("BreezeApiKey", api_key), ("BreezeSecretKey", secret),
                                ("BreezeUserId", user_id), ("BreezePassword", password)]
               if not v]
    if missing:
        raise ValueError(
            f"Missing Breeze credentials in breezeCred.py: {missing}\n"
            "Please fill in all required fields and rerun."
        )

    print("[*] No valid cached session — starting Breeze login via browser...")
    token = _selenium_login(api_key, user_id, password, totp_key)
    _save_session(token)
    return token


def get_breeze(force_refresh: bool = False) -> BreezeConnect:
    """
    Return an authenticated BreezeConnect instance (auto-login if needed).

    Usage:
        from breeze_login_auto import get_breeze
        breeze = get_breeze()
        data   = breeze.get_historical_data_v2(...)
    """
    api_key = bc.BreezeApiKey.strip()
    secret  = bc.BreezeSecretKey.strip()
    token   = get_session_token(force_refresh=force_refresh)

    b = BreezeConnect(api_key=api_key)
    b.generate_session(api_secret=secret, session_token=token)
    print("[+] BreezeConnect session active.")
    return b


# ── Test connection ───────────────────────────────────────────────

if __name__ == "__main__":
    print("=" * 55)
    print("  Breeze Auto-Login Test")
    print("=" * 55)
    b = get_breeze()

    # Quick test: fetch last 5 days of Nifty data
    from datetime import date, timedelta
    from backtest_weekly_straddle_breeze import fmt_breeze

    today = date.today()
    five_ago = today - timedelta(days=7)
    resp = b.get_historical_data_v2(
        interval="1day",
        from_date=fmt_breeze(five_ago),
        to_date=fmt_breeze(today),
        stock_code="NIFTY",
        exchange_code="NSE",
        product_type="cash",
    )
    rows = resp.get("Success", [])
    if rows:
        print(f"\n[+] Connection verified — received {len(rows)} Nifty candles:")
        for r in rows[-3:]:
            print(f"    {r.get('datetime','?'):25s}  Close={r.get('close','?')}")
    else:
        print("[!] No data returned — check credentials and try again.")
    print("\nDone.")
