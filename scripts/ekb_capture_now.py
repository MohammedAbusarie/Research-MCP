"""Capture a live EKB session from the already-open profile browser, then report the proxy bases.

The SAML handshake completes through an auto-submitted HTML form, which only a real page navigation
executes. So this connects to the running browser over CDP, walks one tab through the proxy entry,
and snapshots cookies/storage_state/session_report once the proxied page is genuinely authenticated.

Usage:
    uv run python scripts\\ekb_capture_now.py
"""

from __future__ import annotations

import json
import re
import socket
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
    is_authenticated_scopus_url,
)

SESSION_DIR = REPO / "data" / "ekb_session"


def prefix() -> str:
    report = SESSION_DIR / "session_report.json"
    if report.exists():
        data = json.loads(report.read_text(encoding="utf-8"))
        m = re.match(r"https://([a-z0-9]+-\d+-y)-https-", data.get("scopus_base_url", "") or "")
        if m:
            return m.group(1)
        if data.get("proxy_prefix"):
            return data["proxy_prefix"]
    return "08105hvoe-1106-y"


def main() -> int:
    import subprocess

    from playwright.sync_api import sync_playwright

    from mcp_servers.research_hub.ekb.session_recorder import _find_browser

    profile = SESSION_DIR / "browser_profile"
    profile.mkdir(parents=True, exist_ok=True)

    def port_open() -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            return s.connect_ex(("127.0.0.1", CDP_PORT)) == 0

    if not port_open():
        subprocess.Popen(
            [
                _find_browser(),
                f"--remote-debugging-port={CDP_PORT}",
                f"--user-data-dir={profile}",
                "--no-first-run",
                "--no-default-browser-check",
                "https://www.ekb.eg/home",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(80):
            if port_open():
                break
            time.sleep(0.5)
    if not port_open():
        print(json.dumps({"status": "BROWSER_NOT_RUNNING", "reason": "no CDP port 9222"}))
        return 2

    pfx = prefix()
    scopus_alias = f"https://{pfx}-https-www-scopus-com.mplbci.ekb.eg/"
    ieee_alias = f"https://{pfx}-https-ieeexplore-ieee-org.mplbci.ekb.eg"

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
        context = browser.contexts[0]
        page = context.pages[0] if context.pages else context.new_page()

        authenticated = ""
        for entry in (scopus_alias, f"https://{pfx}-https-doi-org.mplbci.ekb.eg/10.1109/TCSVT.2026.3720384"):
            try:
                page.goto(entry, wait_until="domcontentloaded", timeout=90000)
            except Exception as exc:
                print(f"[warn] {entry[:70]} -> {type(exc).__name__}", flush=True)
                continue
            for _ in range(25):
                cur = page.url
                if is_authenticated_scopus_url(cur):
                    authenticated = cur
                    break
                if "ieeexplore" in cur:
                    authenticated = cur
                    break
                time.sleep(1.2)
            print(f"[probe] {entry[:60]} -> {page.url[:110]}", flush=True)
            if authenticated:
                break

        cookies = context.cookies()
        open_urls = [pg.url for pg in context.pages if pg.url]
        (SESSION_DIR / "cookies.json").write_text(json.dumps(cookies, indent=2), encoding="utf-8")
        context.storage_state(path=str(SESSION_DIR / "storage_state.json"))

        report_path = SESSION_DIR / "session_report.json"
        report = {}
        if report_path.exists():
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except Exception:
                report = {}
        report.update(
            {
                "scopus_base_url": scopus_alias.rstrip("/"),
                "ieee_base_url": ieee_alias,
                "proxy_prefix": pfx,
                "recorded_at": datetime.now(timezone.utc).isoformat(),
                "open_tab_urls": open_urls,
                "cookie_count": len(cookies),
                "cookie_domains": sorted({c.get("domain", "") for c in cookies if c.get("domain")}),
            }
        )
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

        print(
            json.dumps(
                {
                    "status": "SESSION_READY" if authenticated else "NOT_AUTHENTICATED",
                    "authenticated_url": authenticated[:140],
                    "cookie_count": len(cookies),
                    "ieee_alias": ieee_alias,
                },
                indent=2,
            ),
            flush=True,
        )
        return 0 if authenticated else 1


if __name__ == "__main__":
    raise SystemExit(main())
