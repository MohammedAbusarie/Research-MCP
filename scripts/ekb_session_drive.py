"""Drive the recorded EKB profile end-to-end: sign in, discover the Scopus entry, mint the session.

Everything happens in one browser session so nothing is lost between steps. Diagnostics are written
to ``data/ekb_session/debug/`` (form field inventory, per-step URL, body head, screenshots).

Usage:
    uv run python scripts\\ekb_session_drive.py [--headless-debug] [--keep-open]
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from mcp_servers.research_hub.ekb.session_recorder import (  # noqa: E402
    CDP_PORT,
    _build_report,
    _find_browser,
    _shorten,
    is_authenticated_scopus_url,
)

SESSION_DIR = REPO / "data" / "ekb_session"
DEBUG_DIR = SESSION_DIR / "debug"
LOGIN_URL = "https://www.ekb.eg/en/web/guest/login"
HOME_URL = "https://www.ekb.eg/home"
SOURCES_URL = "https://www.ekb.eg/web/guest/resources?sourcesLang=en"
MARKETPLACE_URL = "https://www.ekb.eg/web/guest/market-place?sourcesLang=en"


def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%H%M%S")


def load_creds() -> dict[str, str] | None:
    spec = importlib.util.spec_from_file_location(
        "ekb_creds", Path(__file__).with_name("ekb_profile_credentials.py")
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    for rec in mod.read_logins("ekb.eg"):
        if rec.get("username") and rec.get("password"):
            return {"username": rec["username"], "password": rec["password"]}
    return None


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def launch() -> subprocess.Popen:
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
    for _ in range(60):
        if port_open(CDP_PORT):
            break
        time.sleep(0.5)
    return proc


def snapshot(page, tag: str, diary: list[dict]) -> None:
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    entry = {"tag": tag, "url": page.url, "short_url": _shorten(page.url, 160)}
    try:
        entry["title"] = page.title()
    except Exception:
        pass
    try:
        body = " ".join(page.inner_text("body").split())
        entry["body_head"] = body[:600]
        (DEBUG_DIR / f"{stamp()}-{tag}.txt").write_text(body[:8000], encoding="utf-8")
    except Exception as exc:
        entry["body_error"] = f"{type(exc).__name__}: {exc}"
    try:
        page.screenshot(path=str(DEBUG_DIR / f"{stamp()}-{tag}.png"), full_page=False)
    except Exception:
        pass
    diary.append(entry)
    print(f"[snapshot] {tag}: {entry['short_url']}", flush=True)


def fill_and_submit(page, creds: dict[str, str], diary: list[dict]) -> bool:
    fields = []
    try:
        for handle in page.locator("input").all():
            fields.append(
                {
                    "name": handle.get_attribute("name"),
                    "id": handle.get_attribute("id"),
                    "type": handle.get_attribute("type"),
                    "placeholder": handle.get_attribute("placeholder"),
                    "visible": handle.is_visible(),
                }
            )
    except Exception:
        pass
    diary.append({"tag": "login_fields", "fields": fields})

    user = page.locator("input[type='text'], input[type='email'], input[autocomplete='username']").first
    pwd = page.locator("input[type='password']").first
    if not user.count() or not pwd.count():
        return False
    user.fill(creds["username"])
    pwd.fill(creds["password"])
    button = page.locator("button[type='submit'], input[type='submit'], button:has-text('Login'), button:has-text('Sign In')").first
    if button.count():
        button.click()
    else:
        pwd.press("Enter")
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep-open", action="store_true")
    args = ap.parse_args()

    creds = load_creds()
    if not creds:
        print(json.dumps({"status": "NO_CREDENTIAL"}, indent=2))
        return 2

    diary: list[dict] = []
    if not port_open(CDP_PORT):
        launch()
    if not port_open(CDP_PORT):
        print(json.dumps({"status": "ERROR", "reason": "no debug port"}, indent=2))
        return 3

    from playwright.sync_api import sync_playwright

    status = "UNKNOWN"
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
        context = browser.contexts[0]
        page = context.pages[0] if context.pages else context.new_page()

        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2500)
        snapshot(page, "01-login", diary)

        if not fill_and_submit(page, creds, diary):
            status = "LOGIN_FORM_NOT_FOUND"
        else:
            page.wait_for_timeout(6000)
            snapshot(page, "02-after-submit", diary)
            low = (page.content() or "").lower()
            if "captcha" in low or "recaptcha" in low:
                status = "CAPTCHA_OR_BOT_CHECK"
            else:
                status = "SIGNED_IN?"

        if status != "CAPTCHA_OR_BOT_CHECK":
            for tag, url in (("03-home", HOME_URL), ("04-sources", SOURCES_URL), ("05-marketplace", MARKETPLACE_URL)):
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    continue
                page.wait_for_timeout(3500)
                snapshot(page, tag, diary)
                scopus_links = []
                try:
                    for a in page.locator("a").all():
                        href = a.get_attribute("href") or ""
                        if "scopus" in href.lower():
                            scopus_links.append(href)
                except Exception:
                    pass
                if scopus_links:
                    diary.append({"tag": f"{tag}-scopus-links", "links": scopus_links[:12]})

            # Try any discovered Scopus entry first, then the generic proxy entry.
            candidates = [d["links"][0] for d in diary if d.get("tag", "").endswith("scopus-links") and d.get("links")]
            auth_url = ""
            for cand in candidates + [
                "https://mplbci.ekb.eg/EKBResearchers?groupID=1&action=source&sourceID=Scopus_IP",
            ]:
                try:
                    page.goto(cand, wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    continue
                for _ in range(25):
                    for pg in context.pages:
                        if is_authenticated_scopus_url(pg.url):
                            auth_url = pg.url
                            break
                    if auth_url:
                        break
                    time.sleep(1.0)
                if auth_url:
                    break
                snapshot(page, "06-scopus-attempt", diary)

            if auth_url:
                status = "REFRESHED"
                open_urls = [pg.url for pg in context.pages if pg.url]
                if auth_url not in open_urls:
                    open_urls.append(auth_url)
                parsed = urlparse(auth_url)
                base = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else "https://www.scopus.com"
                context.storage_state(path=str(SESSION_DIR / "storage_state.json"))
                cookies = context.cookies()
                (SESSION_DIR / "cookies.json").write_text(json.dumps(cookies, indent=2), encoding="utf-8")
                report = _build_report(open_urls, cookies, scopus_base=base)
                (SESSION_DIR / "session_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
                diary.append({"tag": "report", "report": report})
            else:
                status = status if status == "LOGIN_FORM_NOT_FOUND" else "LOGIN_REQUIRED"

        if not args.keep_open:
            browser.close()

    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    (DEBUG_DIR / f"diary-{stamp()}.json").write_text(json.dumps(diary, indent=2), encoding="utf-8")
    print(json.dumps({"status": status, "diary": diary}, indent=2)[:6000])
    return 0 if status == "REFRESHED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
