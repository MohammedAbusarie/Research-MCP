"""Probe the recorded EKB -> Scopus session and report its true auth state.

Usage:
    uv run python -m scripts.ekb_session_probe            # uses proxy URL from session_report.json
    uv run python -m scripts.ekb_session_probe --base URL  # force a base URL

Exit codes: 0 = live authenticated Scopus, 1 = expired / redirected to SSO,
2 = no session artifacts.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx

SESSION_DIR = Path("data/ekb_session")
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
SSO_MARKERS = ("/login", "saml/sso", "idp", "shibboleth", "ssoRWP", "wayf")


def load_jar(cookies_path: Path) -> httpx.Cookies:
    jar = httpx.Cookies()
    for c in json.loads(cookies_path.read_text(encoding="utf-8")):
        if c.get("name") and c.get("value") is not None:
            jar.set(c["name"], c["value"], domain=c.get("domain", ""), path=c.get("path", "/"))
    return jar


def probe(base: str, cookies_path: Path) -> dict:
    jar = load_jar(cookies_path)
    with httpx.Client(headers=DEFAULT_HEADERS, cookies=jar, follow_redirects=True, timeout=30.0) as client:
        resp = client.get(base)
        chain = [str(r.url) for r in resp.history] + [str(resp.url)]
        final = str(resp.url).lower()
        body = resp.text or ""
        redirected_to_sso = any(m in final for m in SSO_MARKERS)
        has_scopus_shell = "scopus" in body.lower() and (
            "scopus-ui" in body.lower() or "results" in body.lower() or "search" in body.lower()
        )
        return {
            "base": base,
            "status_code": resp.status_code,
            "final_url": str(resp.url),
            "redirect_chain": chain,
            "redirected_to_sso": redirected_to_sso,
            "has_scopus_shell": has_scopus_shell,
            "body_head": body[:300].replace("\n", " "),
            "authenticated": resp.status_code == 200 and not redirected_to_sso and has_scopus_shell,
        }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=None)
    ap.add_argument("--session-dir", default=str(SESSION_DIR))
    args = ap.parse_args()

    sdir = Path(args.session_dir)
    cookies_path = sdir / "cookies.json"
    report_path = sdir / "session_report.json"
    if not cookies_path.exists():
        print(json.dumps({"status": "NO_SESSION", "reason": f"{cookies_path} missing"}, indent=2))
        return 2

    base = args.base
    if base is None:
        base = "https://www.scopus.com"
        if report_path.exists():
            base = json.loads(report_path.read_text(encoding="utf-8")).get("scopus_base_url", base)

    result = probe(base, cookies_path)
    print(json.dumps(result, indent=2))
    return 0 if result["authenticated"] else 1


if __name__ == "__main__":
    sys.exit(main())
