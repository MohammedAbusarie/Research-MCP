"""Passive read-only CDP network tracer for reverse-engineering EKB -> Scopus & Publisher APIs.

Launches Brave with the saved EKB profile (data/ekb_session/browser_profile) and
attaches via raw WebSocket CDP (Network.enable only — no Playwright JS injection)
to capture XHR/Fetch endpoints, request headers, POST bodies, and JSON responses.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import websockets

from .session_recorder import CDP_PORT, DEFAULT_SESSION_DIR, _build_report, _find_browser

INTERESTING_KEYWORDS = (
    "scopus",
    "search",
    "gateway",
    "api",
    "sciencedirect",
    "ieee",
    "stamp",
    "pdf",
    "springer",
    "wiley",
    "entitlement",
    "token",
)


def _is_interesting(url: str, resource_type: str) -> bool:
    if resource_type in ("Image", "Font", "Stylesheet", "Media"):
        return False
    low = url.lower()
    if any(ext in low for ext in (".png", ".jpg", ".svg", ".woff", ".css", ".ico")):
        return False
    return resource_type in ("XHR", "Fetch", "Document") or any(k in low for k in INTERESTING_KEYWORDS)


async def _watch_target(
    ws_url: str,
    records: dict[str, dict[str, Any]],
    stop_event: asyncio.Event,
) -> None:
    try:
        async with websockets.connect(ws_url, max_size=10 * 1024 * 1024) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Network.enable"}))
            msg_id = 10

            while not stop_event.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                except Exception:
                    break

                data = json.loads(raw)
                method = data.get("method")
                params = data.get("params", {})

                if method == "Network.requestWillBeSent":
                    req = params.get("request", {})
                    url = req.get("url", "")
                    rtype = params.get("type", "")
                    if _is_interesting(url, rtype):
                        rid = params.get("requestId", "")
                        records[rid] = {
                            "url": url,
                            "method": req.get("method"),
                            "resource_type": rtype,
                            "headers": req.get("headers", {}),
                            "post_data": req.get("postData"),
                            "status": None,
                            "mime_type": None,
                            "body_preview": None,
                        }
                elif method == "Network.responseReceived":
                    rid = params.get("requestId", "")
                    if rid in records:
                        resp = params.get("response", {})
                        records[rid]["status"] = resp.get("status")
                        records[rid]["mime_type"] = resp.get("mimeType")
                        if "json" in (resp.get("mimeType") or "").lower():
                            msg_id += 1
                            await ws.send(
                                json.dumps(
                                    {
                                        "id": msg_id,
                                        "method": "Network.getResponseBody",
                                        "params": {"requestId": rid},
                                    }
                                )
                            )
                elif "id" in data and "result" in data and "body" in data["result"]:
                    # Best-effort capture of JSON response previews
                    body = data["result"].get("body", "")
                    if body and len(records) > 0:
                        for rec in reversed(list(records.values())):
                            if rec.get("mime_type") and "json" in rec["mime_type"].lower() and rec["body_preview"] is None:
                                rec["body_preview"] = body[:1500]
                                break
    except Exception:
        pass


async def _trace_loop(records: dict[str, dict[str, Any]], stop_event: asyncio.Event) -> None:
    watched: set[str] = set()
    tasks: list[asyncio.Task[None]] = []
    async with httpx.AsyncClient(timeout=2.0) as client:
        while not stop_event.is_set():
            try:
                resp = await client.get(f"http://127.0.0.1:{CDP_PORT}/json")
                if resp.status_code == 200:
                    for target in resp.json():
                        if target.get("type") == "page":
                            ws_url = target.get("webSocketDebuggerUrl")
                            if ws_url and ws_url not in watched:
                                watched.add(ws_url)
                                tasks.append(asyncio.create_task(_watch_target(ws_url, records, stop_event)))
            except Exception:
                pass
            await asyncio.sleep(0.8)

    for t in tasks:
        t.cancel()


def run_api_tracer(session_dir: str | Path = DEFAULT_SESSION_DIR) -> dict[str, Any]:
    """Launch Brave with saved EKB profile, passively trace XHR/Document APIs, and save api_trace.json."""
    from playwright.sync_api import sync_playwright

    out_dir = Path(session_dir).resolve()
    profile_dir = out_dir / "browser_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    trace_path = out_dir / "api_trace.json"
    state_path = out_dir / "storage_state.json"
    cookies_path = out_dir / "cookies.json"
    report_path = out_dir / "session_report.json"

    start_url = "https://www.ekb.eg/"
    if report_path.exists():
        try:
            rep = json.loads(report_path.read_text(encoding="utf-8"))
            if rep.get("scopus_base_url") and "ekb.eg" in rep["scopus_base_url"]:
                start_url = rep["scopus_base_url"]
        except Exception:
            pass

    browser_exe = _find_browser()
    print("=" * 70)
    print("  EKB -> Scopus & Publisher Passive API Tracer")
    print("=" * 70)
    print(f"Start URL: {start_url}")
    print("1. In Brave, perform ONE search in Scopus.")
    print("2. Click 'View at Publisher' on an Elsevier/ScienceDirect or IEEE paper")
    print("   and open/download its PDF.")
    print("3. Return here and press ENTER to save api_trace.json + cookies.")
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

    records: dict[str, dict[str, Any]] = {}
    stop_event = asyncio.Event()

    async def _runner() -> None:
        tracer = asyncio.create_task(_trace_loop(records, stop_event))
        await asyncio.to_thread(input, "\n>>> Press ENTER after completing 1 Scopus search + 1 publisher PDF open... ")
        stop_event.set()
        await tracer

    try:
        asyncio.run(_runner())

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

    trace_list = list(records.values())
    trace_path.write_text(json.dumps(trace_list, indent=2), encoding="utf-8")
    report = _build_report(open_urls, cookies)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    xhr_count = sum(1 for r in trace_list if r.get("resource_type") in ("XHR", "Fetch"))
    print(f"\nCaptured {len(trace_list)} network events ({xhr_count} XHR/Fetch) -> {trace_path}")
    return {"total_events": len(trace_list), "xhr_count": xhr_count, "trace_path": str(trace_path)}


if __name__ == "__main__":
    run_api_tracer()
