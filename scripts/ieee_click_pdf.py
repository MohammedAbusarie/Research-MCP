"""Click-driven IEEE PDF download inside the live EKB profile browser.

IEEE's SPA exposes "Download PDF" as a JS handler, not a plain URL: the handler sends the request with
the headers and Akamai cookies the edge expects. Navigating to the raw PDF URL by hand returns the
Bot Manager sensor page instead. So this script clicks the real control and captures whichever way
the browser delivers the file (download event, popup tab, or inline PDF response).

Usage:
    uv run python scripts\\ieee_click_pdf.py --arnumber 11643210 \
        --title "Diversity Occlusion-Aware Model for Occluded Person Re-Identification" \
        --venue "IEEE TCSVT" --year 2026
"""

from __future__ import annotations

import argparse
import json
import sys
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


def pdf_bytes_ok(data: bytes) -> bool:
    return data[:5] == b"%PDF-" and len(data) > 10240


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
    doc_url = f"{alias}/document/{args.arnumber}/"
    dest = PAPERS_DIR / build_paper_filename(title=args.title, venue=args.venue, year=args.year)

    captures: list[tuple[str, bytes]] = []
    result: dict = {"status": "PDF_NOT_FOUND"}

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(CDP)
        ctx = browser.contexts[0]
        page = ctx.new_page()

        def on_response(resp):
            try:
                ct = (resp.headers or {}).get("content-type", "")
                if "pdf" in ct.lower():
                    body = resp.body()
                    if pdf_bytes_ok(body):
                        captures.append((resp.url, body))
                        print(f"[response] {resp.url[:90]} {len(body)}B", flush=True)
            except Exception:
                pass

        page.on("response", on_response)
        try:
            page.goto(doc_url, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(7000)

            clicked = False
            for label in ("Download PDF", "PDF"):
                loc = page.get_by_text(label, exact=True)
                if loc.count():
                    try:
                        with page.expect_download(timeout=60000) as dl:
                            loc.first.click()
                        download = dl.value
                        tmp = Path(download.path())
                        if pdf_bytes_ok(tmp.read_bytes()):
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            download.save_as(str(dest))
                            result = {"status": "SUCCESS", "route": f"download:{label}", "pdf_path": str(dest), "bytes": dest.stat().st_size}
                            clicked = True
                            break
                    except Exception as exc:
                        print(f"[click {label}] {type(exc).__name__}: {str(exc)[:120]}", flush=True)
                        clicked = True
                        page.wait_for_timeout(6000)

            if result["status"] != "SUCCESS" and captures:
                url, body = captures[-1]
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(body)
                result = {"status": "SUCCESS", "route": "response-body", "pdf_path": str(dest), "bytes": len(body), "url": url[:120]}

            if result["status"] != "SUCCESS":
                # Last resort: an inline PDF tab the SPA may have opened.
                for pg in ctx.pages:
                    if ".pdf" in pg.url.lower():
                        try:
                            resp = ctx.request.get(pg.url, timeout=60000)
                            body = resp.body()
                            if pdf_bytes_ok(body):
                                dest.parent.mkdir(parents=True, exist_ok=True)
                                dest.write_bytes(body)
                                result = {"status": "SUCCESS", "route": "inline-tab", "pdf_path": str(dest), "bytes": len(body)}
                                break
                        except Exception:
                            pass
                if result["status"] != "SUCCESS":
                    snippet = " ".join(page.inner_text("body").split())[:200]
                    result["page_head"] = snippet
            result["clicked"] = clicked
        finally:
            try:
                page.close()
            except Exception:
                pass

    print(json.dumps(result, indent=2), flush=True)
    return 0 if result["status"] == "SUCCESS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
