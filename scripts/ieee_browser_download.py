"""Download an IEEE PDF inside the already-open profile browser, after Akamai's sensor has run.

IEEE's PDF endpoints are protected by Akamai Bot Manager (`APM_DO_NOT_TOUCH` sensor page), which only
mints a valid `_abck` cookie when real JS executes. httpx therefore always receives HTML. This script
drives the live browser: it warms the article page (sensor + cookies), then triggers the PDF in a tab
and captures the resulting download.

Usage:
    uv run python scripts\\ieee_browser_download.py --arnumber 11643210 \
        --title "Diversity Occlusion-Aware Model for Occluded Person Re-Identification" \
        --venue "IEEE TCSVT" --year 2026
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from mcp_servers.research_hub.ekb.publisher_downloader import build_paper_filename  # noqa: E402

SESSION_DIR = REPO / "data" / "ekb_session"
PAPERS_DIR = REPO / "data" / "papers"
CDP = "http://127.0.0.1:9222"


def is_pdf(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(5) == b"%PDF-"
    except Exception:
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--arnumber", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--venue", default="IEEE")
    ap.add_argument("--year", type=int, default=None)
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    report = json.loads((SESSION_DIR / "session_report.json").read_text(encoding="utf-8"))
    alias = report.get("ieee_base_url") or ""
    if not alias:
        print(json.dumps({"status": "NO_ALIAS"}))
        return 2
    doc_url = f"{alias}/document/{args.arnumber}/"
    dest = PAPERS_DIR / build_paper_filename(title=args.title, venue=args.venue, year=args.year)

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(CDP)
        ctx = browser.contexts[0]
        page = ctx.new_page()
        try:
            page.goto(doc_url, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(9000)
            text = " ".join(page.inner_text("body").split())[:400]
            print(f"[doc] {page.url[:100]} | {text[:180]}", flush=True)

            if "challenge attempts exceeded" in text.lower():
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(8000)
                text = " ".join(page.inner_text("body").split())[:400]
                print(f"[doc after reload] {text[:180]}", flush=True)

            pdf_url = None
            m = re.search(r'"pdfPath":"([^"]+)"', page.content())
            if m:
                pdf_url = f"{alias}{m.group(1)}"
            pdf_url = pdf_url or f"{alias}/stampPDF/getPDF.jsp?tp=&arnumber={args.arnumber}&ref="

            saved = None
            try:
                with page.expect_download(timeout=90000) as dl_info:
                    page.evaluate("(url) => { window.location.href = url; }", pdf_url)
                download = dl_info.value
                tmp = Path(download.path())
                if is_pdf(tmp):
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    download.save_as(str(dest))
                    saved = dest
            except Exception as exc:
                print(f"[download-event] {type(exc).__name__}: {exc}", flush=True)

            if not saved:
                try:
                    resp = ctx.request.get(pdf_url, headers={"Referer": doc_url, "Accept": "application/pdf,*/*"}, timeout=90000)
                    body = resp.body()
                    if body[:5] == b"%PDF-":
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(body)
                        saved = dest
                    else:
                        print(f"[request] not pdf: {resp.status} {len(body)}B", flush=True)
                except Exception as exc:
                    print(f"[request] {type(exc).__name__}: {exc}", flush=True)

            result = {
                "status": "SUCCESS" if saved else "PDF_NOT_FOUND",
                "pdf_path": str(saved) if saved else None,
                "bytes": saved.stat().st_size if saved else None,
                "doc_url": doc_url,
                "pdf_url": pdf_url,
            }
        finally:
            try:
                page.close()
            except Exception:
                pass

    print(json.dumps(result, indent=2), flush=True)
    return 0 if result["status"] == "SUCCESS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
