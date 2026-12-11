"""Watch for the EKB WAF ban to lift, then automatically run the IEEE fetch pipeline.

Background-safe: writes one line per probe to data/ekb_session/debug/waf_watch.log and, once
www.ekb.eg serves real pages again, runs the EKB -> IEEE pipeline for the requested jobs.

Usage:
    uv run python scripts\\ekb_waf_watch.py --interval 300 --max-minutes 240 --jobs data\\ieee_jobs.json
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]
LOG = REPO / "data" / "ekb_session" / "debug" / "waf_watch.log"
PROBE_URL = "https://www.ekb.eg/home"
WAF_MARKERS = ("request rejected", "support id", "consult with your administrator")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    line = f"{datetime.now().isoformat(timespec='seconds')} {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def waf_state() -> tuple[str, int | None, int]:
    try:
        with httpx.Client(headers={"User-Agent": UA, "Accept": "text/html,*/*"}, follow_redirects=True, timeout=30.0) as c:
            r = c.get(PROBE_URL)
        low = r.text[:2000].lower()
        if any(m in low for m in WAF_MARKERS):
            return "WAF_BLOCKED", r.status_code, len(r.content)
        return "CLEAR", r.status_code, len(r.content)
    except Exception as exc:
        return f"ERROR:{type(exc).__name__}", None, 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=int, default=300)
    ap.add_argument("--max-minutes", type=int, default=240)
    ap.add_argument("--jobs", default=None)
    args = ap.parse_args()

    deadline = time.time() + args.max_minutes * 60
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        state, code, size = waf_state()
        log(f"probe#{attempt} {state} http={code} bytes={size}")
        if state == "CLEAR":
            log("EKB WAF clear; starting pipeline")
            if args.jobs:
                cmd = [sys.executable, str(REPO / "scripts" / "ekb_ieee_pipeline.py"), "--jobs", args.jobs]
                proc = subprocess.run(cmd, cwd=str(REPO), capture_output=True, text=True, timeout=1800)
                log(f"pipeline exit={proc.returncode}")
                tail = (proc.stdout or "")[-3000:]
                log(f"pipeline stdout tail: {tail}")
                return 0 if proc.returncode == 0 else 1
            return 0
        time.sleep(args.interval)
    log("watcher timed out without a clear EKB response")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
