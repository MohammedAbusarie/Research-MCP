"""Interactive session recorder for Egyptian Knowledge Bank (EKB) -> Scopus.

Launches a clean, un-instrumented Brave (or Chrome/Edge) browser with remote debugging
enabled so EKB's WAF sees a 100% normal browser. Once the user signs into EKB and
reaches Scopus and presses ENTER, connects over CDP to snapshot storage_state.json,
cookies.json, and session_report.json.
"""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


DEFAULT_SESSION_DIR = Path("data/ekb_session")
DEFAULT_START_URL = "https://www.ekb.eg/"
CDP_PORT = 9222

BROWSER_CANDIDATES = [
    r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
    r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
]


def _find_browser() -> str:
    for path in BROWSER_CANDIDATES:
        if Path(path).exists():
            return path
    raise FileNotFoundError("Could not find Brave, Chrome, or Edge executable.")


EXPIRY_MARKERS = (
    "expiredlink",
    "ssorwp",
    "saml/sso",
    "/login",
    "ekb.eg/en/login",
    "shibboleth",
    "wayf",
    "idp/sso",
)
SCOPUS_PROXY_SUFFIX = ".mplbci.ekb.eg"
DEFAULT_PROXY_ENTRY = (
    "https://mplbci.ekb.eg/EKBResearchers?groupID=1&action=source&sourceID=Scopus_IP"
)


def is_authenticated_scopus_url(url: str) -> bool:
    """True when a URL is a live Scopus page reached through the EKB proxy."""
    low = (url or "").lower()
    if not low or "scopus" not in low:
        return False
    if any(marker in low for marker in EXPIRY_MARKERS):
        return False
    return SCOPUS_PROXY_SUFFIX in low or "scopus.com" in low


def _is_expired_url(url: str) -> bool:
    low = (url or "").lower()
    return any(marker in low for marker in EXPIRY_MARKERS)


def _shorten(url: str, limit: int = 120) -> str:
    return url if len(url) <= limit else url[:limit] + "..."


def _build_report(
    visited_urls: list[str],
    cookies: list[dict[str, Any]],
    scopus_base: str | None = None,
) -> dict[str, Any]:
    cookie_domains = sorted({c.get("domain", "") for c in cookies if c.get("domain")})
    base = scopus_base or ""
    if not base:
        for u in visited_urls:
            if is_authenticated_scopus_url(u):
                p = urlparse(u)
                if p.scheme and p.netloc:
                    base = f"{p.scheme}://{p.netloc}"
                    break
    if not base:
        base = "https://www.scopus.com"

    return {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "scopus_base_url": base,
        "open_tab_urls": visited_urls,
        "cookie_domains": cookie_domains,
        "cookie_count": len(cookies),
    }


def renew_ekb_session(session_dir: str | Path = DEFAULT_SESSION_DIR) -> dict[str, Any]:
    """Silently renew EKB -> Scopus proxy cookies via HTTPX using existing SSO cookies."""
    import httpx

    out_dir = Path(session_dir).resolve()
    cookies_file = out_dir / "cookies.json"
    report_file = out_dir / "session_report.json"

    if not cookies_file.exists():
        return {"renewed": False, "reason": "No cookies.json found. Run scripts\\record_ekb_session.cmd first."}

    raw_cookies = json.loads(cookies_file.read_text(encoding="utf-8"))
    jar = httpx.Cookies()
    for c in raw_cookies:
        if c.get("name") and c.get("value") is not None:
            jar.set(c["name"], c["value"], domain=c.get("domain", ""), path=c.get("path", "/"))

    previous_report: dict[str, Any] = {}
    if report_file.exists():
        try:
            previous_report = json.loads(report_file.read_text(encoding="utf-8"))
        except Exception:
            previous_report = {}
    scopus_base = previous_report.get("scopus_base_url") or "https://www.scopus.com"

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    try:
        with httpx.Client(headers=headers, cookies=jar, follow_redirects=True, timeout=25.0) as client:
            r1 = client.get("https://www.ekb.eg/web/guest/resources?sourcesLang=en")
            if _is_expired_url(str(r1.url)):
                return {
                    "renewed": False,
                    "reason": "Root EKB SSO session expired. Run scripts\\record_ekb_session.cmd to sign in again.",
                    "scopus_base_url": scopus_base,
                }
            r2 = client.get(scopus_base)
            if _is_expired_url(str(r2.url)) or not is_authenticated_scopus_url(str(r2.url)):
                return {
                    "renewed": False,
                    "reason": (
                        "Scopus proxy session expired (redirected to "
                        f"{_shorten(str(r2.url))}). Run scripts\\record_ekb_session.cmd to sign in again."
                    ),
                    "scopus_base_url": scopus_base,
                }

            # Merge updated cookies back into cookies.json
            by_key = {(c.get("name"), c.get("domain"), c.get("path")): c for c in raw_cookies}
            for c in client.cookies.jar:
                key = (c.name, c.domain, c.path)
                by_key[key] = {
                    "name": c.name,
                    "value": c.value,
                    "domain": c.domain,
                    "path": c.path,
                    "secure": c.secure,
                }
            merged = list(by_key.values())
            cookies_file.write_text(json.dumps(merged, indent=2), encoding="utf-8")

            report = _build_report([str(r1.url), str(r2.url)], merged, scopus_base=scopus_base)
            report_file.write_text(json.dumps(report, indent=2), encoding="utf-8")
            return {
                "renewed": True,
                "cookie_count": len(merged),
                "scopus_base_url": report["scopus_base_url"],
                "recorded_at": report["recorded_at"],
            }
    except Exception as exc:
        return {"renewed": False, "reason": f"Silent renewal failed: {exc}", "scopus_base_url": scopus_base}


def refresh_ekb_session(
    session_dir: str | Path = DEFAULT_SESSION_DIR,
    entry_urls: list[str] | None = None,
    wait_seconds: float = 75.0,
    keep_open_on_failure: bool = True,
) -> dict[str, Any]:
    """Non-interactive refresh: relaunch the recorded browser profile and re-mint the Scopus session.

    The Chromium profile keeps EKB's SSO cookies, so most refresh attempts succeed without any
    typing. If the profile is no longer signed in, the browser is left open on the EKB page so the
    user can sign in, and ``LOGIN_REQUIRED`` is reported instead of a false success.
    """
    import socket

    from playwright.sync_api import sync_playwright

    out_dir = Path(session_dir).resolve()
    if not out_dir.exists():
        return {"status": "NO_SESSION", "reason": f"{out_dir} missing. Run scripts\\record_ekb_session.cmd first."}

    profile_dir = out_dir / "browser_profile"
    state_path = out_dir / "storage_state.json"
    cookies_path = out_dir / "cookies.json"
    report_path = out_dir / "session_report.json"

    previous: dict[str, Any] = {}
    if report_path.exists():
        try:
            previous = json.loads(report_path.read_text(encoding="utf-8"))
        except Exception:
            previous = {}

    candidates: list[str] = []
    for candidate in (entry_urls or []):
        candidates.append(candidate)
    prior_base = previous.get("scopus_base_url") or ""
    if prior_base and "mplbci.ekb.eg" in prior_base:
        candidates.append(prior_base)
    candidates.append(DEFAULT_PROXY_ENTRY)
    candidates.append("https://www.ekb.eg/resources?sourcesLang=en")

    launched = False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        port_open = sock.connect_ex(("127.0.0.1", CDP_PORT)) == 0

    proc = None
    if not port_open:
        browser_exe = _find_browser()
        profile_dir.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(
            [
                browser_exe,
                f"--remote-debugging-port={CDP_PORT}",
                f"--user-data-dir={profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                candidates[0],
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        launched = True
        deadline = time.time() + 20
        while time.time() < deadline:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                if sock.connect_ex(("127.0.0.1", CDP_PORT)) == 0:
                    break
            time.sleep(0.4)

    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
            context = browser.contexts[0]
            page = context.pages[0] if context.pages else context.new_page()

            auth_url = ""
            for entry in candidates:
                try:
                    page.goto(entry, wait_until="domcontentloaded", timeout=45000)
                except Exception:
                    continue
                deadline = time.time() + wait_seconds / max(len(candidates), 1)
                while time.time() < deadline:
                    current = page.url
                    if is_authenticated_scopus_url(current):
                        auth_url = current
                        break
                    time.sleep(1.0)
                if auth_url:
                    break

            if not auth_url:
                final_url = page.url
                result = {
                    "status": "LOGIN_REQUIRED",
                    "reason": "Profile is not signed in to EKB; Scopus still redirects to the SSO endpoint.",
                    "final_url": _shorten(final_url),
                    "browser_left_open": bool(keep_open_on_failure and launched),
                    "next_step": (
                        "Sign in to EKB in the opened browser, open Sources -> Scopus, then rerun "
                        "the refresh command."
                    ),
                }
                if not (keep_open_on_failure and launched):
                    browser.close()
                return result

            open_urls = [pg.url for pg in context.pages if pg.url]
            if auth_url not in open_urls:
                open_urls.append(auth_url)
            base = "https://www.scopus.com"
            parsed = urlparse(auth_url)
            if parsed.scheme and parsed.netloc:
                base = f"{parsed.scheme}://{parsed.netloc}"

            context.storage_state(path=str(state_path))
            cookies = context.cookies()
            cookies_path.write_text(json.dumps(cookies, indent=2), encoding="utf-8")
            browser.close()

        report = _build_report(open_urls, cookies, scopus_base=base)
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        return {
            "status": "REFRESHED",
            "cookie_count": report["cookie_count"],
            "scopus_base_url": report["scopus_base_url"],
            "recorded_at": report["recorded_at"],
            "reused_running_browser": not launched,
        }
    finally:
        if launched and proc is not None and proc.poll() is None and not keep_open_on_failure:
            proc.terminate()


def record_session(
    session_dir: str | Path = DEFAULT_SESSION_DIR,
    start_url: str = DEFAULT_START_URL,
) -> dict[str, Any]:
    """Launch normal Brave/Chrome browser for login, then snapshot cookies & storage via CDP."""
    from playwright.sync_api import sync_playwright

    out_dir = Path(session_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    profile_dir = out_dir / "browser_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    state_path = out_dir / "storage_state.json"
    cookies_path = out_dir / "cookies.json"
    report_path = out_dir / "session_report.json"

    browser_exe = _find_browser()

    print("=" * 70)
    print("  EKB -> Scopus Session Recorder (Clean Browser Mode)")
    print("=" * 70)
    print(f"Browser : {browser_exe}")
    print(f"Start   : {start_url}")
    print("1. Sign in to Egyptian Knowledge Bank (EKB) in the opened browser.")
    print("2. Navigate to Sources -> Scopus (and optionally click 'View at Publisher').")
    print("3. When Scopus is loaded and ready, return here and press ENTER.")
    print("=" * 70)

    proc = subprocess.Popen(
        [
            browser_exe,
            f"--remote-debugging-port={CDP_PORT}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            start_url,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        input("\n>>> Press ENTER here after you have reached Scopus in the browser... ")
        time.sleep(0.5)

        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
            context = browser.contexts[0]
            open_urls = [page.url for page in context.pages if page.url]

            context.storage_state(path=str(state_path))
            cookies = context.cookies()
            cookies_path.write_text(json.dumps(cookies, indent=2), encoding="utf-8")
            browser.close()
    finally:
        proc.terminate()

    report = _build_report(open_urls, cookies)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print("\nSession saved successfully!")
    print(f"  - Storage state : {state_path}")
    print(f"  - Cookies       : {cookies_path} ({report['cookie_count']} cookies)")
    print(f"  - Session report: {report_path}")
    print(f"  - Scopus base   : {report['scopus_base_url']}")
    return report


def _main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="EKB -> Scopus session recorder / refresher")
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Non-interactive refresh using the recorded browser profile (no typing unless login is needed).",
    )
    parser.add_argument("--session-dir", default=str(DEFAULT_SESSION_DIR))
    parser.add_argument("--keep-open-on-failure", action="store_true", default=True)
    parser.add_argument("--start-url", default=DEFAULT_START_URL)
    args = parser.parse_args()

    if args.refresh:
        result = refresh_ekb_session(
            session_dir=args.session_dir,
            keep_open_on_failure=args.keep_open_on_failure,
        )
        print(json.dumps(result, indent=2))
        return 0 if result.get("status") == "REFRESHED" else 1

    record_session(session_dir=args.session_dir, start_url=args.start_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
