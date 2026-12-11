"""Scopus search & 'View at Publisher' resolver using the recorded EKB session."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import httpx
import websockets
from bs4 import BeautifulSoup

from .publisher_downloader import DEFAULT_HEADERS, _load_httpx_cookies
from .session_recorder import _find_browser, renew_ekb_session


def check_ekb_session_status(session_dir: str | Path = "data/ekb_session") -> dict[str, Any]:
    """Check whether an EKB -> Scopus session has been recorded and summarize it."""
    sdir = Path(session_dir).resolve()
    state_file = sdir / "storage_state.json"
    report_file = sdir / "session_report.json"

    if not state_file.exists():
        return {
            "ready": False,
            "message": "No EKB session recorded yet. Ask the user to run scripts\\record_ekb_session.cmd.",
        }

    report: dict[str, Any] = {}
    if report_file.exists():
        try:
            report = json.loads(report_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    return {
        "ready": True,
        "session_dir": str(sdir),
        "scopus_base_url": report.get("scopus_base_url", "https://www.scopus.com"),
        "recorded_at": report.get("recorded_at"),
        "cookie_count": report.get("cookie_count", 0),
        "cookie_domains": report.get("cookie_domains", []),
    }


async def _cdp_extract_scopus_results(search_url: str, max_results: int, port: int = 9223) -> dict[str, Any]:
    await asyncio.sleep(7.5)
    async with httpx.AsyncClient(timeout=5.0) as c:
        targets = (await c.get(f"http://127.0.0.1:{port}/json")).json()

    for t in targets:
        if t.get("type") == "page" and "scopus" in t.get("url", "").lower():
            async with websockets.connect(t["webSocketDebuggerUrl"], max_size=10 * 1024 * 1024) as ws:
                js = f"""(() => {{
                    const url = location.href;
                    const title = document.title;
                    const totalEl = document.querySelector('[data-testid="results-count"], h2, .results-count');
                    const items = Array.from(document.querySelectorAll('table tbody tr, li.results-list-item, [data-testid="results-list-item"]'));
                    const parsed = [];
                    for (const el of items) {{
                        const titleLink = el.querySelector('a[href*="record/display"], h3 a, h4 a, .doc-title a, a[class*="Title"]');
                        if (!titleLink) continue;
                        const text = el.innerText.replace(/\\s+/g, ' ').trim();
                        const pubLink = el.querySelector('a[href*="doi.org"], a[title*="publisher" i]');
                        parsed.push({{
                            title: titleLink.innerText.trim(),
                            scopus_url: titleLink.href,
                            publisher_url: pubLink ? pubLink.href : '',
                            summary: text.slice(0, 280)
                        }});
                        if (parsed.length >= {max_results}) break;
                    }}
                    return JSON.stringify({{
                        url,
                        title,
                        body_head: document.body.innerText.slice(0, 300),
                        results: parsed
                    }});
                }})()"""
                await ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {"expression": js}}))
                msg = json.loads(await ws.recv())
                raw = msg.get("result", {}).get("result", {}).get("value", "{}")
                return json.loads(raw)
    return {"url": search_url, "title": "", "body_head": "", "results": []}


def _brave_scopus_search(search_url: str, max_results: int, sdir: Path) -> dict[str, Any]:
    """Use the saved Brave EKB profile via passive CDP to render Scopus SPA results."""
    profile_dir = sdir / "browser_profile"
    if not profile_dir.exists():
        return {
            "status": "SESSION_MISSING",
            "reason": "No Brave browser_profile found. Run scripts\\record_ekb_session.cmd.",
            "results": [],
        }

    browser_exe = _find_browser()
    port = 9223
    proc = subprocess.Popen(
        [
            browser_exe,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            search_url,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        data = asyncio.run(_cdp_extract_scopus_results(search_url, max_results, port=port))
    finally:
        proc.terminate()

    final_url = data.get("url", search_url)
    lower_url = final_url.lower()
    if "ekb.eg/login" in lower_url or "ekb.eg/en/login" in lower_url or "shibboleth" in lower_url:
        return {
            "status": "SESSION_EXPIRED",
            "reason": f"Redirected to {final_url}. Run scripts\\record_ekb_session.cmd.",
            "results": [],
        }

    results = data.get("results", [])
    return {
        "status": "SUCCESS" if results else "NO_RESULTS",
        "search_url": final_url,
        "page_title": data.get("title", ""),
        "count": len(results),
        "results": results,
    }


def ekb_scopus_search(
    query: str,
    max_results: int = 15,
    sort: str = "cp-f",
    session_dir: str | Path = "data/ekb_session",
) -> dict[str, Any]:
    """Search Scopus using saved EKB session (HTTPX fast-path + Brave EKB profile SPA fallback)."""
    sdir = Path(session_dir).resolve()
    cookies_file = sdir / "cookies.json"
    if not cookies_file.exists():
        return {
            "status": "SESSION_MISSING",
            "reason": "No EKB session found. Run scripts\\record_ekb_session.cmd to sign into EKB -> Scopus.",
            "results": [],
        }

    report_file = sdir / "session_report.json"
    scopus_base = "https://www.scopus.com"
    if report_file.exists():
        try:
            scopus_base = json.loads(report_file.read_text(encoding="utf-8")).get("scopus_base_url", scopus_base)
        except Exception:
            pass

    cookies = _load_httpx_cookies(sdir)
    scopus_query = query if "(" in query else f"TITLE-ABS-KEY({query})"
    search_url = f"{scopus_base.rstrip('/')}/results/results.uri?sort={sort}&src=s&s={quote_plus(scopus_query)}"

    try:
        with httpx.Client(headers=DEFAULT_HEADERS, cookies=cookies, follow_redirects=True, timeout=30.0) as client:
            resp = client.get(search_url)
            final_url = str(resp.url)
            lower_url = final_url.lower()
            body = resp.text

            if "ekb.eg/login" in lower_url or "ekb.eg/en/login" in lower_url or "shibboleth" in lower_url:
                renewal = renew_ekb_session(sdir)
                if renewal.get("renewed"):
                    cookies = _load_httpx_cookies(sdir)
                    resp = client.get(search_url)
                    final_url = str(resp.url)
                    lower_url = final_url.lower()
                    body = resp.text
                if "ekb.eg/login" in lower_url or "ekb.eg/en/login" in lower_url or "shibboleth" in lower_url:
                    return {
                        "status": "SESSION_EXPIRED",
                        "reason": f"Redirected to {final_url}. Silent renewal failed; run scripts\\record_ekb_session.cmd.",
                        "results": [],
                    }

            if "attention required! | cloudflare" in body.lower() or "sorry, you have been blocked" in body.lower():
                return {"status": "CAPTCHA_OR_BOT_CHECK", "reason": f"Cloudflare blocked {final_url}.", "results": []}

            soup = BeautifulSoup(body, "lxml")
            results: list[dict[str, Any]] = []
            for row in soup.select("tr.searchArea, li.results-list-item, [data-testid='results-list-item']"):
                title_el = row.select_one("a.ddmDocTitle, a[href*='record/display'], h4 a, .doc-title a")
                if not title_el:
                    continue
                doi_el = row.select_one("[data-doi], a[href*='doi.org']")
                pub_el = row.select_one("a[href*='publisher'], a[title*='publisher' i]")
                source_el = row.select_one(".ddmSourceTitle, [data-testid='source-title']")
                results.append(
                    {
                        "title": title_el.get_text(strip=True),
                        "scopus_url": str(title_el.get("href", "")),
                        "doi": (doi_el.get("data-doi") or doi_el.get("href") or "") if doi_el else "",
                        "publisher_url": str(pub_el.get("href", "")) if pub_el else "",
                        "venue": source_el.get_text(strip=True) if source_el else "",
                    }
                )
                if len(results) >= max_results:
                    break

            if results:
                return {"status": "SUCCESS", "search_url": final_url, "count": len(results), "results": results}
    except Exception:
        pass

    # Scopus 2026 uses a client-side Next.js SPA; fall back to the saved Brave EKB profile
    return _brave_scopus_search(search_url, max_results, sdir)
