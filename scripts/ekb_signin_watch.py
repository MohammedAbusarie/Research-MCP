"""Open the recorded EKB browser profile, wait for a human sign-in, then snapshot the session.

EKB refuses automated sign-in (and VPN/WARP egress), so the human step is unavoidable: this script
only opens the browser, detects when the sign-in actually produced a live proxy session, and then
writes cookies.json / storage_state.json / session_report.json without any typing on the console.

Usage:
    uv run python scripts\\ekb_signin_watch.py [--minutes 15]
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from mcp_servers.research_hub.ekb.session_recorder import (  # noqa: E402
    CDP_PORT,
    _build_report,
    _find_browser,
    is_authenticated_scopus_url,
)

SESSION_DIR = REPO / "data" / "ekb_session"
PROFILE = SESSION_DIR / "browser_profile"
LOGIN_URL = "https://www.ekb.eg/en/web/guest/login"


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def proxy_prefix() -> str | None:
    report = SESSION_DIR / "session_report.json"
    if not report.exists():
        return None
    data = json.loads(report.read_text(encoding="utf-8"))
    m = re.match(r"https://([a-z0-9]+-\d+-y)-https-", data.get("scopus_base_url", "") or "")
    return m.group(1) if m else data.get("proxy_prefix")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=15.0)
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    PROFILE.mkdir(parents=True, exist_ok=True)
    launched = False
    if not port_open(CDP_PORT):
        subprocess.Popen(
            [
                _find_browser(),
                f"--remote-debugging-port={CDP_PORT}",
                f"--user-data-dir={PROFILE}",
                "--no-first-run",
                "--no-default-browser-check",
                LOGIN_URL,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        launched = True
        for _ in range(80):
            if port_open(CDP_PORT):
                break
            time.sleep(0.5)

    prefix = proxy_prefix() or "08105hvoe-1106-y"
    probe_url = f"https://{prefix}-https-www-scopus-com.mplbci.ekb.eg/"
    deadline = time.time() + args.minutes * 60
    last_note = 0.0

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
        context = browser.contexts[0]
        page = context.pages[0] if context.pages else context.new_page()
        if "ekb.eg" not in page.url:
            try:
                page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
            except Exception:
                pass

        print(f"[watch] sign in at {LOGIN_URL} — detecting automatically, up to {args.minutes:.0f} min", flush=True)
        authed = False
        while time.time() < deadline:
            cookies = context.cookies()
            ekb_sessions = [
                c for c in cookies
                if "ekb.eg" in (c.get("domain") or "") and c.get("name", "").upper() in ("JSESSIONID", "LFR_SESSION_STATE_20154")
            ]
            try:
                r = context.request.get(probe_url, max_redirects=5, timeout=30000)
                final = str(r.url)
                if is_authenticated_scopus_url(final):
                    authed = True
                    print(f"[watch] live proxy session: {final[:120]}", flush=True)
                    break
            except Exception:
                pass
            if time.time() - last_note > 30:
                last_note = time.time()
                print(f"[watch] waiting… ({len(ekb_sessions)} ekb session cookies, {len(cookies)} total)", flush=True)
            time.sleep(20)

        if not authed:
            print("[watch] timed out without a live proxy session", flush=True)
            if launched:
                pass
            return 2

        open_urls = [pg.url for pg in context.pages if pg.url] + [probe_url]
        cookies = context.cookies()
        context.storage_state(path=str(SESSION_DIR / "storage_state.json"))
        (SESSION_DIR / "cookies.json").write_text(json.dumps(cookies, indent=2), encoding="utf-8")
        report = _build_report(open_urls, cookies, scopus_base="https://" + re.sub(r"^https://", "", probe_url).rstrip("/"))
        report["recorded_at"] = datetime.now(timezone.utc).isoformat()
        (SESSION_DIR / "session_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps({"status": "SESSION_READY", "cookie_count": report["cookie_count"]}, indent=2), flush=True)
        if launched:
            try:
                browser.close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
