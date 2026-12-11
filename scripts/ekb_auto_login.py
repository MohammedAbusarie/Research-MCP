"""Re-mint the EKB -> Scopus session by signing in through the recorded Chromium profile.

The profile already holds the browser's saved EKB credential (Chromium password store, DPAPI
wrapped for this Windows user), so the refresh runs unattended: launch the recorded profile,
submit the EKB sign-in form, follow Sources -> Scopus, then snapshot cookies.json /
storage_state.json / session_report.json exactly like the interactive recorder does.

Usage:
    uv run python scripts\ekb_auto_login.py            # refresh, reusing an open debug browser
    uv run python scripts\ekb_auto_login.py --fresh    # always relaunch the profile browser

Statuses: REFRESHED | LOGIN_REQUIRED | CAPTCHA_OR_BOT_CHECK | NO_CREDENTIAL | ERROR
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from mcp_servers.research_hub.ekb.session_recorder import (  # noqa: E402
    CDP_PORT,
    DEFAULT_PROXY_ENTRY,
    _find_browser,
    _is_expired_url,
    _shorten,
    is_authenticated_scopus_url,
)

SESSION_DIR = REPO / "data" / "ekb_session"
LOGIN_URL = "https://www.ekb.eg/en/web/guest/login"
EKB_SOURCES_URL = "https://www.ekb.eg/web/guest/resources?sourcesLang=en"
USER_SELECTORS = (
    "input[name='_58_login']",
    "#_58_login",
    "input[name='login']",
    "input[autocomplete='username']",
    "input[type='email']",
    "form input[type='text']",
)
PASS_SELECTORS = (
    "input[name='_58_password']",
    "#_58_password",
    "input[name='password']",
    "input[autocomplete='current-password']",
    "input[type='password']",
)
SUBMIT_SELECTORS = (
    "button[type='submit']",
    "input[type='submit']",
    "form button.btn-primary",
    "button:has-text('Sign In')",
    "button:has-text('Login')",
)
BOT_MARKERS = ("captcha", "recaptcha", "cf-challenge", "just a moment", "are you a robot")


def load_credentials() -> dict[str, str] | None:
    spec = importlib.util.spec_from_file_location(
        "ekb_creds", Path(__file__).with_name("ekb_profile_credentials.py")
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    for rec in module.read_logins("ekb.eg"):
        if rec.get("username") and rec.get("password"):
            return {"username": rec["username"], "password": rec["password"]}
    return None


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        return sock.connect_ex(("127.0.0.1", port)) == 0


def launch_profile_browser() -> subprocess.Popen | None:
    exe = _find_browser()
    profile = SESSION_DIR / "browser_profile"
    profile.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            exe,
            f"--remote-debugging-port={CDP_PORT}",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            LOGIN_URL,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 25
    while time.time() < deadline and not port_open(CDP_PORT):
        time.sleep(0.4)
    return proc


def first_match(page, selectors: tuple[str, ...]):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                return loc
        except Exception:
            continue
    return None


def page_text(page) -> str:
    try:
        return (page.inner_text("body") or "")[:4000].lower()
    except Exception:
        return ""


def sign_in(page, creds: dict[str, str]) -> str:
    """Return 'ok' | 'bot' | 'form_not_found'."""
    try:
        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
    except Exception:
        pass
    time.sleep(2.0)

    user_input = first_match(page, USER_SELECTORS)
    pass_input = first_match(page, PASS_SELECTORS)
    if not user_input or not pass_input:
        if any(marker in page_text(page) for marker in BOT_MARKERS):
            return "bot"
        return "form_not_found"

    user_input.fill(creds["username"])
    pass_input.fill(creds["password"])
    submit = first_match(page, SUBMIT_SELECTORS)
    if submit is not None:
        submit.click()
    else:
        pass_input.press("Enter")

    deadline = time.time() + 45
    while time.time() < deadline:
        if _is_expired_url(page.url) and "login" not in page.url.lower():
            break
        body = page_text(page)
        if any(marker in body for marker in ("captcha", "recaptcha")):
            return "bot"
        if "sign out" in body or "logout" in body or "my account" in body:
            break
        time.sleep(1.0)
    time.sleep(1.5)

    if any(marker in page_text(page) for marker in ("captcha", "recaptcha")):
        return "bot"
    if "login" in page.url.lower() and first_match(page, PASS_SELECTORS) is not None:
        return "form_not_found"
    return "ok"


def reach_scopus(page, context) -> str:
    for entry in (DEFAULT_PROXY_ENTRY, EKB_SOURCES_URL):
        try:
            page.goto(entry, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            continue
        for _ in range(30):
            for pg in context.pages:
                if is_authenticated_scopus_url(pg.url):
                    return pg.url
            time.sleep(1.0)
    for pg in context.pages:
        if is_authenticated_scopus_url(pg.url):
            return pg.url
    return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fresh", action="store_true", help="always relaunch the profile browser")
    ap.add_argument("--session-dir", default=str(SESSION_DIR))
    args = ap.parse_args()

    sdir = Path(args.session_dir)
    creds = load_credentials()
    if not creds:
        print(json.dumps({"status": "NO_CREDENTIAL", "reason": "No saved EKB login in the profile store."}, indent=2))
        return 2

    from playwright.sync_api import sync_playwright

    proc = None
    if args.fresh or not port_open(CDP_PORT):
        proc = launch_profile_browser()
    if not port_open(CDP_PORT):
        print(json.dumps({"status": "ERROR", "reason": "Browser did not expose a debugging port."}, indent=2))
        return 3

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
        context = browser.contexts[0]
        page = context.pages[0] if context.pages else context.new_page()

        sign = sign_in(page, creds)
        if sign == "bot":
            print(json.dumps({"status": "CAPTCHA_OR_BOT_CHECK", "final_url": _shorten(page.url)}, indent=2))
            return 4
        if sign == "form_not_found":
            print(
                json.dumps(
                    {
                        "status": "LOGIN_REQUIRED",
                        "reason": "EKB login form not found; sign in manually in the opened browser.",
                        "final_url": _shorten(page.url),
                    },
                    indent=2,
                )
            )
            return 1

        auth_url = reach_scopus(page, context)
        if not auth_url:
            print(
                json.dumps(
                    {"status": "LOGIN_REQUIRED", "reason": "Signed in but Scopus still redirects to SSO."},
                    indent=2,
                )
            )
            return 1

        open_urls = [pg.url for pg in context.pages if pg.url]
        if auth_url not in open_urls:
            open_urls.append(auth_url)
        parsed = urlparse(auth_url)
        base = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else "https://www.scopus.com"

        context.storage_state(path=str(sdir / "storage_state.json"))
        cookies = context.cookies()
        (sdir / "cookies.json").write_text(json.dumps(cookies, indent=2), encoding="utf-8")
        browser.close()

    from mcp_servers.research_hub.ekb.session_recorder import _build_report

    report = _build_report(open_urls, cookies, scopus_base=base)
    (sdir / "session_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "REFRESHED",
                "scopus_base_url": report["scopus_base_url"],
                "cookie_count": report["cookie_count"],
                "recorded_at": report["recorded_at"],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
