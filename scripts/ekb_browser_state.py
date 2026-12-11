"""Dump the live state of the recorded EKB browser profile over CDP (read-only).

Usage:
    uv run python scripts\\ekb_browser_state.py [--navigate URL]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from mcp_servers.research_hub.ekb.session_recorder import (  # noqa: E402
    CDP_PORT,
    _shorten,
    is_authenticated_scopus_url,
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--navigate", default=None)
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
        context = browser.contexts[0]
        if args.navigate:
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(args.navigate, wait_until="domcontentloaded", timeout=60000)
            except Exception as exc:
                print(json.dumps({"navigate_error": f"{type(exc).__name__}: {exc}"}))
            page.wait_for_timeout(4000)

        out = []
        for pg in context.pages:
            item = {"url": pg.url, "authenticated_scopus": is_authenticated_scopus_url(pg.url)}
            try:
                item["title"] = pg.title()
            except Exception:
                item["title"] = None
            try:
                body = pg.inner_text("body")
                item["body_head"] = " ".join(body.split())[:400]
                low = body.lower()
                item["has_login_form"] = "password" in low and ("sign in" in low or "login" in low or "log in" in low)
                item["logged_in_hint"] = any(
                    k in low for k in ("sign out", "logout", "log out", "my profile", "my account")
                )
            except Exception as exc:
                item["body_head"] = f"<error {type(exc).__name__}>"
            out.append(item)

        print(json.dumps({"pages": out, "page_count": len(out)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
