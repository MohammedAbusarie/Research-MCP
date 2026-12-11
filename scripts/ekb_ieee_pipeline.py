"""One-session EKB -> IEEE pipeline: verify/sign in, mint the IEEE rewrite alias, fetch PDFs.

The persistent browser profile keeps EKB's SSO cookies, so the session survives between runs. The
IEEE rewrite alias (``<prefix>-https-ieeexplore-ieee-org.mplbci.ekb.eg``) is minted by EKB itself
when the IEEE resource is opened, and every Xplore request then leaves from EKB's egress instead of
the local IP that IEEE has flagged with error 418.

Usage:
    uv run python scripts\\ekb_ieee_pipeline.py --verify-only
    uv run python scripts\\ekb_ieee_pipeline.py --jobs data\\ieee_jobs.json
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from mcp_servers.research_hub.ekb.publisher_downloader import (  # noqa: E402
    _is_valid_pdf,
    build_paper_filename,
)

SESSION_DIR = REPO / "data" / "ekb_session"
PROFILE_DIR = SESSION_DIR / "browser_profile"
DEBUG_DIR = SESSION_DIR / "debug"
PAPERS_DIR = REPO / "data" / "papers"

LOGIN_URL = "https://www.ekb.eg/en/web/guest/login"
HOME_URL = "https://www.ekb.eg/home"
RESOURCES_URL = "https://www.ekb.eg/resources?sourcesLang=en"
IEEE_ENTRY_TEMPLATE = "https://mplbci.ekb.eg/EKBResearchers?groupID=1&action=source&sourceID={sid}"
IEEE_SOURCE_IDS = ("IEEE_IP", "IEEE", "IEL_IP", "IEEE_Xplore", "IEEEXplore_IP")

BLOCK_MARKERS = (
    "unusual traffic detected",
    "error 418",
    "there was a problem providing the content you requested",
    "you have reached the limit",
)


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


def dump(page, tag: str) -> dict:
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    info = {"tag": tag, "url": page.url}
    try:
        info["title"] = page.title()
    except Exception:
        pass
    try:
        body = " ".join(page.inner_text("body").split())
        info["body_head"] = body[:500]
        (DEBUG_DIR / f"{stamp()}-{tag}.txt").write_text(body[:10000], encoding="utf-8")
    except Exception:
        pass
    try:
        page.screenshot(path=str(DEBUG_DIR / f"{stamp()}-{tag}.png"))
    except Exception:
        pass
    print(f"[{tag}] {info['url'][:120]} | {(info.get('body_head') or '')[:130]}", flush=True)
    return info


def is_logged_in(page) -> bool:
    try:
        body = page.inner_text("body").lower()
    except Exception:
        return False
    return ("sign out" in body or "logout" in body or "log out" in body) and "password" not in body


def sign_in(page, creds: dict[str, str]) -> bool:
    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(2500)
    dump(page, "01-login-page")
    pwd = page.locator("input[type='password']").first
    user = page.locator("input[type='text'], input[type='email'], input[autocomplete='username']").first
    if not pwd.count() or not user.count():
        return False
    user.fill(creds["username"])
    pwd.fill(creds["password"])
    button = page.locator(
        "button[type='submit'], input[type='submit'], button:has-text('Login'), button:has-text('Sign In')"
    ).first
    if button.count():
        button.click()
    else:
        pwd.press("Enter")
    page.wait_for_timeout(7000)
    dump(page, "02-after-login")
    page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3000)
    dump(page, "03-home")
    return is_logged_in(page)


def find_ieee_alias(page, context) -> str | None:
    """Visit EKB's IEEE entry until the rewrite alias for Xplore appears in a URL."""
    for sid in IEEE_SOURCE_IDS:
        entry = IEEE_ENTRY_TEMPLATE.format(sid=sid)
        try:
            page.goto(entry, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            continue
        for _ in range(30):
            for pg in context.pages:
                host = urlparse(pg.url).netloc.lower()
                if host.endswith(".mplbci.ekb.eg") and "ieeexplore" in host:
                    return f"https://{host}"
            time.sleep(1.0)
        dump(page, f"04-ieee-entry-{sid}")

    # Fall back to scraping the EKB resources page for the IEEE link.
    try:
        page.goto(RESOURCES_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(4000)
        links = []
        for a in page.locator("a").all():
            href = a.get_attribute("href") or ""
            if "ieee" in href.lower():
                links.append(href)
        if links:
            page.goto(links[0] if links[0].startswith("http") else f"https://www.ekb.eg{links[0]}",
                      wait_until="domcontentloaded", timeout=60000)
            for _ in range(30):
                for pg in context.pages:
                    host = urlparse(pg.url).netloc.lower()
                    if host.endswith(".mplbci.ekb.eg") and "ieeexplore" in host:
                        return f"https://{host}"
                time.sleep(1.0)
    except Exception:
        pass
    return None


def fetch_pdf_via_alias(context, alias: str, doi: str, dest: Path, page) -> dict:
    url = f"{alias}/document/x"
    try:
        page.goto(f"https://doi.org/{doi}", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        landed = page.url
        if "ieeexplore" not in landed:
            # Force the alias: map the DOI landing through the proxy host.
            page.goto(f"{alias}/", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2500)
        html = page.content()
        arnumber = (re.search(r"/document/(\d+)", page.url) or re.search(r'"articleNumber":"(\d+)"', html) or [None, ""])[1]
        pdf_path = (re.search(r'"pdfPath":"([^"]+)"', html) or [None, ""])[1]
        candidates = []
        if pdf_path:
            candidates.append(pdf_path if pdf_path.startswith("http") else f"{alias}{pdf_path}")
        if arnumber:
            candidates.append(f"{alias}/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}&ref=")
            candidates.append(f"{alias}/stamp/stamp.jsp?tp=&arnumber={arnumber}")
        for cand in candidates:
            try:
                r = context.request.get(cand, headers={"Referer": page.url, "Accept": "application/pdf,*/*"}, timeout=90000)
                body = r.body()
                if _is_valid_pdf(body):
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(body)
                    return {"status": "SUCCESS", "bytes": len(body), "url": cand, "arnumber": arnumber}
                text = body.decode("utf-8", "replace")[:4000].lower()
                if any(m in text for m in BLOCK_MARKERS):
                    return {"status": "RATE_LIMITED_OR_IP_BLOCKED", "url": cand, "http_status": r.status, "body": text[:200]}
            except Exception as exc:
                print(f"   [warn] {cand[:80]} -> {type(exc).__name__}", flush=True)
        return {"status": "PDF_NOT_FOUND", "url": page.url, "arnumber": arnumber,
                "body": " ".join(page.inner_text("body").split())[:200]}
    except Exception as exc:
        return {"status": "NETWORK_OR_TIMEOUT", "reason": f"{type(exc).__name__}: {exc}"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jobs", default=None, help="JSON file: [{doi,title,venue,year}, ...]")
    ap.add_argument("--verify-only", action="store_true")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--keep-open", action="store_true")
    args = ap.parse_args()

    import socket
    import subprocess

    from playwright.sync_api import sync_playwright

    from mcp_servers.research_hub.ekb.session_recorder import CDP_PORT, _find_browser

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    creds = load_creds()
    report: dict = {"started_at": datetime.now(timezone.utc).isoformat(), "steps": []}

    def port_open(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            return s.connect_ex(("127.0.0.1", port)) == 0

    proc = None
    if not port_open(CDP_PORT):
        proc = subprocess.Popen(
            [
                _find_browser(),
                f"--remote-debugging-port={CDP_PORT}",
                f"--user-data-dir={PROFILE_DIR}",
                "--no-first-run",
                "--no-default-browser-check",
                HOME_URL,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(60):
            if port_open(CDP_PORT):
                break
            time.sleep(0.5)

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
        context = browser.contexts[0]
        page = context.pages[0] if context.pages else context.new_page()

        def teardown() -> None:
            if args.keep_open:
                return
            try:
                context.storage_state(path=str(SESSION_DIR / "storage_state.json"))
                (SESSION_DIR / "cookies.json").write_text(
                    json.dumps(context.cookies(), indent=2), encoding="utf-8"
                )
            except Exception:
                pass
            try:
                browser.close()
            except Exception:
                pass

        page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        info = dump(page, "00-home")
        report["steps"].append(info)

        if not is_logged_in(page):
            if not creds:
                print(json.dumps({"status": "NO_CREDENTIAL"}, indent=2))
                teardown()
                return 2
            ok = sign_in(page, creds)
            report["steps"].append({"tag": "sign-in", "ok": ok})
            if not ok:
                print(json.dumps({"status": "LOGIN_FAILED", "report": report}, indent=2)[:4000])
                teardown()
                return 3

        alias = find_ieee_alias(page, context)
        report["ieee_alias"] = alias
        print(f"[alias] {alias}", flush=True)

        if alias:
            cookies = context.cookies()
            (SESSION_DIR / "cookies.json").write_text(json.dumps(cookies, indent=2), encoding="utf-8")
            context.storage_state(path=str(SESSION_DIR / "storage_state.json"))
            rep_path = SESSION_DIR / "session_report.json"
            existing = {}
            if rep_path.exists():
                try:
                    existing = json.loads(rep_path.read_text(encoding="utf-8"))
                except Exception:
                    existing = {}
            existing["ieee_base_url"] = alias
            existing["ieee_alias_recorded_at"] = datetime.now(timezone.utc).isoformat()
            rep_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")

        if args.verify_only or not args.jobs:
            teardown()
            print(json.dumps({"status": "OK" if alias else "IEEE_ALIAS_NOT_FOUND", "report": report}, indent=2)[:3000])
            return 0 if alias else 4

        jobs = json.loads(Path(args.jobs).read_text(encoding="utf-8"))
        results = []
        for job in jobs:
            dest = PAPERS_DIR / build_paper_filename(
                title=job.get("title"), venue=job.get("venue"), year=job.get("year")
            )
            if dest.exists() and dest.stat().st_size > 1024:
                results.append({"doi": job["doi"], "status": "SUCCESS", "pdf_path": str(dest), "cached": True})
                continue
            if not alias:
                results.append({"doi": job["doi"], "status": "IEEE_ALIAS_NOT_FOUND"})
                continue
            res = fetch_pdf_via_alias(context, alias, job["doi"], dest, page)
            res.update({"doi": job["doi"], "pdf_path": str(dest) if res.get("status") == "SUCCESS" else None})
            results.append(res)
            print(f"[fetch] {job['doi']} -> {res.get('status')}", flush=True)
            time.sleep(12)

        context.storage_state(path=str(SESSION_DIR / "storage_state.json"))
        cookies = context.cookies()
        (SESSION_DIR / "cookies.json").write_text(json.dumps(cookies, indent=2), encoding="utf-8")
        teardown()

    report["results"] = results
    (DEBUG_DIR / f"pipeline-{stamp()}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({"results": results}, indent=2)[:4000])
    return 0 if all(r.get("status") == "SUCCESS" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
