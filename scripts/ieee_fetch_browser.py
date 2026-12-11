"""Browser-driven IEEE Xplore PDF fetcher with IP-block mitigation and open-access fallbacks.

Why a browser: IEEE serves the article shell from a static edge (so it answers 200 even while the
PDF path is blocked), and the real PDF URL only exists inside the rendered SPA metadata. Driving a
real Chromium context with the saved EKB storage state keeps cookies, TLS fingerprint, Referer
chain and jitter inside a normal session instead of a cold httpx client, which is what IEEE's
edge protection reacts to.

Mitigations applied per request:
  * one request at a time, randomized pause between papers (default 45-120 s for IEEE);
  * persistent cooldown state per route key, tripped by block markers or 418/429/403 (30 min default);
  * route order: browser SPA metadata -> direct stampPDF -> DOI landing; first success wins;
  * open-access fallback chain (Semantic Scholar, Unpaywall, OpenAlex, arXiv search) so a blocked
    publisher never forces repeated retries against the same blocked egress;
  * every downloaded PDF is cached on disk, so a rerun costs zero publisher requests.

Usage:
    uv run python scripts\\ieee_fetch_browser.py --doi 10.1109/TCSVT.2026.3720384 \\
        --title "Diversity Occlusion-Aware Model for Occluded Person Re-Identification" \\
        --venue "IEEE TCSVT" --year 2026

Statuses: SUCCESS | BLOCKED_COOLDOWN | RATE_LIMITED_OR_IP_BLOCKED | CAPTCHA_OR_BOT_CHECK |
          SESSION_EXPIRED | PAYWALL_NO_SUBSCRIPTION | PDF_NOT_FOUND | NETWORK_OR_TIMEOUT
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from mcp_servers.research_hub.ekb.publisher_downloader import (  # noqa: E402
    DEFAULT_HEADERS,
    _is_valid_pdf,
    build_paper_filename,
    check_circuit_breaker,
    record_rate_limit_outcome,
    wait_for_publisher_cooldown,
)

SESSION_DIR = REPO / "data" / "ekb_session"
PAPERS_DIR = REPO / "data" / "papers"
DEBUG_DIR = SESSION_DIR / "debug"

IEEE_BLOCK_MARKERS = (
    "there was a problem providing the content you requested",
    "you have reached the limit of the number of downloads",
    "request blocked",
    "unusual traffic",
    "access denied",
    "cpe00001",
    "max challenge attempts exceeded",
)
IEEE_CAPTCHA_MARKERS = ("captcha", "are you a robot", "verify you are human", "just a moment")
IEEE_PAYWALL_MARKERS = ("purchase pdf", "buy this article", "sign in to continue", "get access")


def log(msg: str) -> None:
    print(msg, flush=True)


def classify(status_code: int | None, body: str) -> str:
    low = (body or "")[:80000].lower()
    if any(m in low for m in IEEE_CAPTCHA_MARKERS):
        return "CAPTCHA_OR_BOT_CHECK"
    if any(m in low for m in IEEE_BLOCK_MARKERS):
        return "RATE_LIMITED_OR_IP_BLOCKED"
    if status_code in (418, 429):
        return "RATE_LIMITED_OR_IP_BLOCKED"
    if status_code in (401, 402, 403):
        return "PAYWALL_NO_SUBSCRIPTION"
    if any(m in low for m in IEEE_PAYWALL_MARKERS):
        return "PAYWALL_NO_SUBSCRIPTION"
    return "PDF_NOT_FOUND"


def extract_metadata(html: str) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    for key in ("pdfPath", "articleNumber", "title", "publicationTitle", "doi", "isOpenAccess"):
        m = re.search(rf'"{key}"\s*:\s*"([^"]*)"', html)
        if m:
            meta[key] = m.group(1)
    m = re.search(r"xplGlobal\.document\.metadata\s*=\s*(\{.*?\});", html, re.S)
    if m:
        try:
            meta["_parsed"] = json.loads(m.group(1))
        except Exception:
            pass
    return meta


def browser_attempt(doi: str, dest: Path, debug_tag: str) -> dict[str, Any]:
    """Open the Xplore SPA with the saved session and pull the PDF through the browser context."""
    from playwright.sync_api import sync_playwright

    state = SESSION_DIR / "storage_state.json"
    if not state.exists():
        return {"status": "SESSION_EXPIRED", "reason": "storage_state.json missing"}

    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(
                channel="chrome",
                headless=True,
                ignore_default_args=["--enable-automation"],
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception:
            browser = p.chromium.launch(headless=True)
        context = browser.new_context(storage_state=str(state), accept_downloads=True)
        page = context.new_page()
        page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        try:
            resp = page.goto(f"https://doi.org/{doi}", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(3500)
            final_url = page.url
            html = page.content()
            meta = extract_metadata(html)
            (DEBUG_DIR / f"ieee-{debug_tag}.html").write_text(html[:200000], encoding="utf-8")

            if "ieeexplore.ieee.org" not in final_url:
                # doi.org bounced somewhere unexpected (SSO / EKB login).
                snippet = " ".join(page.inner_text("body").split())[:400]
                return {"status": "SESSION_EXPIRED", "final_url": final_url, "body_head": snippet}

            pdf_path = meta.get("pdfPath") or ""
            candidates: list[str] = []
            if pdf_path:
                candidates.append(pdf_path if pdf_path.startswith("http") else f"https://ieeexplore.ieee.org{pdf_path}")
            arnumber = meta.get("articleNumber") or (re.search(r"/document/(\d+)", final_url) or [None, ""])[1]
            if arnumber:
                candidates.append(f"https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}&ref=")

            for cand in candidates:
                try:
                    r = context.request.get(
                        cand,
                        headers={"Referer": final_url, "Accept": "application/pdf,*/*"},
                        timeout=60000,
                    )
                    body = r.body()
                    if _is_valid_pdf(body):
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(body)
                        return {
                            "status": "SUCCESS",
                            "final_url": cand,
                            "bytes": len(body),
                            "arnumber": arnumber,
                            "pdf_route": "browser-spa",
                        }
                    text = body.decode("utf-8", "replace")
                    status = classify(r.status, text)
                    if status != "PDF_NOT_FOUND":
                        return {"status": status, "final_url": cand, "http_status": r.status, "body_head": text[:300]}
                except Exception as exc:
                    log(f"  [warn] {cand} -> {type(exc).__name__}: {exc}")

            body_text = " ".join(page.inner_text("body").split())[:600]
            return {
                "status": classify(resp.status if resp else None, html),
                "final_url": final_url,
                "arnumber": arnumber,
                "body_head": body_text,
            }
        finally:
            context.close()
            browser.close()


def httpx_stamp_attempt(doi: str, dest: Path) -> dict[str, Any]:
    """Fallback: plain HTTP resolve through doi.org, then the stamp PDF endpoint."""
    from mcp_servers.research_hub.ekb.publisher_downloader import _load_httpx_cookies

    cookies = _load_httpx_cookies(SESSION_DIR)
    headers = dict(DEFAULT_HEADERS)
    try:
        with httpx.Client(headers=headers, cookies=cookies, follow_redirects=True, timeout=45.0) as c:
            r = c.get(f"https://doi.org/{doi}")
            arnumber = (re.search(r"/document/(\d+)", str(r.url)) or [None, ""])[1]
            if not arnumber:
                return {"status": "PDF_NOT_FOUND", "final_url": str(r.url)}
            cand = f"https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}&ref="
            pr = c.get(cand, headers={**headers, "Referer": str(r.url)})
            if _is_valid_pdf(pr.content):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(pr.content)
                return {"status": "SUCCESS", "final_url": cand, "bytes": len(pr.content), "arnumber": arnumber, "pdf_route": "http-stamp"}
            return {"status": classify(pr.status_code, pr.text), "final_url": cand, "http_status": pr.status_code}
    except Exception as exc:
        return {"status": "NETWORK_OR_TIMEOUT", "reason": f"{type(exc).__name__}: {exc}"}


def open_access_fallbacks(doi: str) -> list[dict[str, Any]]:
    """Ask the OA indexes for a legal copy; empty list means no OA location exists."""
    out: list[dict[str, Any]] = []
    queries = [
        ("semanticscholar", f"https://api.semanticscholar.org/graph/v1/paper/DOI:{doi}?fields=title,openAccessPdf,externalIds"),
        ("unpaywall", f"https://api.unpaywall.org/v2/{doi}?email=research-mcp@example.org"),
        ("openalex", f"https://api.openalex.org/works/https://doi.org/{doi}"),
    ]
    for name, url in queries:
        try:
            with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=25.0) as c:
                r = c.get(url)
            if r.status_code != 200:
                continue
            data = r.json()
            if name == "semanticscholar":
                pdf = (data.get("openAccessPdf") or {}).get("url")
                if pdf:
                    out.append({"source": name, "pdf": pdf})
                arx = (data.get("externalIds") or {}).get("ArXiv")
                if arx:
                    out.append({"source": "arxiv", "pdf": f"https://arxiv.org/pdf/{arx}"})
            elif name == "unpaywall":
                for loc in data.get("oa_locations") or []:
                    if loc.get("url_for_pdf"):
                        out.append({"source": f"unpaywall:{loc.get('host_type')}", "pdf": loc["url_for_pdf"]})
            elif name == "openalex":
                for loc in (data.get("locations") or []):
                    if loc.get("is_oa") and loc.get("pdf_url"):
                        out.append({"source": "openalex", "pdf": loc["pdf_url"]})
        except Exception:
            continue
        time.sleep(1.5)
    seen, unique = set(), []
    for item in out:
        if item["pdf"] not in seen:
            seen.add(item["pdf"])
            unique.append(item)
    return unique


def fetch_oa(pdf_url: str, dest: Path) -> bool:
    try:
        with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=60.0) as c:
            r = c.get(pdf_url)
        if _is_valid_pdf(r.content):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(r.content)
            return True
    except Exception:
        pass
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--doi", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--venue", default="IEEE")
    ap.add_argument("--year", type=int, default=None)
    ap.add_argument("--out-dir", default=str(PAPERS_DIR))
    ap.add_argument("--pause-min", type=float, default=45.0)
    ap.add_argument("--pause-max", type=float, default=120.0)
    ap.add_argument("--skip-cooldown", action="store_true")
    ap.add_argument("--oa-first", action="store_true", help="try legal OA mirrors before the publisher")
    args = ap.parse_args()

    doi = args.doi.removeprefix("https://doi.org/").strip()
    out_dir = Path(args.out_dir)
    dest = out_dir / build_paper_filename(title=args.title, venue=args.venue, year=args.year)
    debug_tag = re.sub(r"[^A-Za-z0-9]+", "-", args.title)[:40]

    if dest.exists() and dest.stat().st_size > 1024:
        print(json.dumps({"status": "SUCCESS", "pdf_path": str(dest), "reason": "already on disk"}, indent=2))
        return 0

    keys = ["ieee"]
    if not args.skip_cooldown:
        blocked = check_circuit_breaker(keys, SESSION_DIR)
        if blocked:
            print(json.dumps({"status": "BLOCKED_COOLDOWN", "reason": blocked[1], "pdf_path": None}, indent=2))
            return 5
        wait_for_publisher_cooldown(keys, SESSION_DIR, cooldown_range=(args.pause_min, args.pause_max))

    attempts: list[dict[str, Any]] = []

    if args.oa_first:
        for item in open_access_fallbacks(doi):
            if fetch_oa(item["pdf"], dest):
                print(json.dumps({"status": "SUCCESS", "pdf_path": str(dest), "route": item["source"]}, indent=2))
                return 0

    result = browser_attempt(doi, dest, debug_tag)
    attempts.append({"route": "browser-spa", **result})
    print(f"[browser] {result.get('status')} {result.get('final_url', '')}", flush=True)

    if result.get("status") != "SUCCESS" and result.get("status") not in (
        "CAPTCHA_OR_BOT_CHECK",
        "RATE_LIMITED_OR_IP_BLOCKED",
        "SESSION_EXPIRED",
    ):
        time.sleep(random.uniform(8, 20))
        alt = httpx_stamp_attempt(doi, dest)
        attempts.append({"route": "http-stamp", **alt})
        print(f"[http-stamp] {alt.get('status')} {alt.get('final_url', '')}", flush=True)
        if alt.get("status") == "SUCCESS":
            result = alt

    if result.get("status") != "SUCCESS":
        for item in open_access_fallbacks(doi):
            if fetch_oa(item["pdf"], dest):
                result = {"status": "SUCCESS", "pdf_path": str(dest), "route": item["source"]}
                print(f"[oa] {item['source']} -> {dest.name}", flush=True)
                break
            time.sleep(random.uniform(3, 7))

    status = result.get("status", "PDF_NOT_FOUND")
    if not args.skip_cooldown:
        record_rate_limit_outcome(
            keys,
            SESSION_DIR,
            status,
            str(result.get("body_head") or result.get("reason") or "")[:300],
            cooldown_range=(args.pause_min, args.pause_max),
        )

    if status == "SUCCESS":
        print(json.dumps({"status": "SUCCESS", "pdf_path": str(dest), "bytes": result.get("bytes"), "route": result.get("pdf_route") or result.get("route")}, indent=2))
        return 0

    print(json.dumps({"status": status, "pdf_path": None, "attempts": attempts, "oa_candidates": len(open_access_fallbacks(doi))}, indent=2)[:3000])
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
