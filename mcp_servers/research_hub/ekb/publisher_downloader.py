"""Modular publisher downloader with explicit failure diagnostics.

Supports arXiv, CVF (CVPR/ICCV/WACV), MDPI, Springer/Nature, IEEE Xplore,
Elsevier/ScienceDirect, Wiley, and generic DOI/citation_pdf_url resolution,
using saved EKB cookies (httpx fast-path + Playwright headless fallback).
"""

from __future__ import annotations

import json
import os
import random
import re
import threading
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
}

PAYWALL_MARKERS = (
    "purchase pdf",
    "buy this article",
    "buy article",
    "get access",
    "subscribe to",
    "institutional sign in",
    "sign in via your institution",
    "access through your institution",
    "rent this article",
    "subscription required",
    "you do not have access",
    # IEEE Xplore entitlement wall, reached through the EKB proxy:
    "outside your institutional subscription",
    "seamlessaccess",
    "full text access may be available",
)

SESSION_EXPIRED_MARKERS = (
    "ekb.eg/login",
    "ekb.eg/en/login",
    "shibboleth",
    "idp/profile",
    "adfs/ls",
    "login.microsoftonline.com",
)

CAPTCHA_MARKERS = (
    "cf-turnstile",
    "verify you are human",
    "just a moment...",
    "g-recaptcha",
    "hcaptcha",
    "datadome",
    "are you a robot",
    "max challenge attempts exceeded",
)

RATE_LIMIT_MARKERS = (
    "cpe00001",
    "ip+blocked",
    "there was a problem providing the content you requested",
    "too many requests",
    # IEEE Xplore serves this page (HTTP 418) when its edge flags the egress IP:
    "unusual traffic detected",
    "error 418",
    "you have reached the limit of the number of downloads",
    # EKB / F5 ASM rejects the whole host for flagged IPs, including the SAML endpoint:
    "request rejected",
    "consult with your administrator",
)

# Per-publisher randomized pause ranges (min_seconds, max_seconds) between requests.
PUBLISHER_COOLDOWN_RANGES: dict[str, tuple[float, float]] = {
    "ieee": (15.0, 40.0),
    "elsevier": (15.0, 40.0),
    "springer": (10.0, 25.0),
    "wiley": (12.0, 30.0),
    "ekb": (15.0, 40.0),
    "generic": (5.0, 15.0),
    "arxiv": (1.5, 4.0),
    "cvf": (1.5, 4.0),
    "mdpi": (2.0, 6.0),
}

DEFAULT_CIRCUIT_BREAKER_SECONDS = 1800.0  # 30 minutes
_RATE_LIMIT_LOCK = threading.Lock()


@dataclass
class DownloadResult:
    status: str  # SUCCESS | PAYWALL_NO_SUBSCRIPTION | SESSION_EXPIRED | CAPTCHA_OR_BOT_CHECK | PDF_NOT_FOUND | NETWORK_OR_TIMEOUT
    publisher: str
    url: str
    final_url: str
    pdf_path: str | None
    reason: str
    http_status: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def detect_publisher(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if "arxiv.org" in host or "arxiv-org" in host:
        return "arxiv"
    if "thecvf.com" in host or "thecvf-com" in host:
        return "cvf"
    if "mdpi.com" in host or "mdpi-com" in host:
        return "mdpi"
    if "ieee" in host:
        return "ieee"
    if "sciencedirect" in host or "elsevier" in host:
        return "elsevier"
    if "springer" in host or "nature.com" in host or "nature-com" in host:
        return "springer"
    if "wiley" in host:
        return "wiley"
    return "generic"


def classify_failure(http_status: int | None, final_url: str, body_text: str) -> tuple[str, str]:
    """Determine exact failure category and human-readable reason from response."""
    lower_url = final_url.lower()
    lower_body = body_text[:40000].lower()

    if any(m in lower_url for m in SESSION_EXPIRED_MARKERS):
        return (
            "SESSION_EXPIRED",
            f"Redirected to authentication/IdP page ({final_url}). Run scripts/record_ekb_session.cmd to refresh your EKB session.",
        )

    # IEEE marks an entitlement miss by bouncing the PDF request back to the article page with
    # ``?denied=`` and rendering "This content is outside your institutional subscription".
    if "denied=" in lower_url or any(m in lower_body for m in ("outside your institutional subscription", "seamlessaccess")):
        return (
            "PAYWALL_NO_SUBSCRIPTION",
            f"Article is outside the EKB institutional subscription at {final_url}. Retrying cannot help; request it via purchase, interlibrary loan, or the authors.",
        )

    if http_status == 429 or any(m in lower_body for m in RATE_LIMIT_MARKERS):
        return (
            "RATE_LIMITED_OR_IP_BLOCKED",
            f"Publisher temporarily rate-limited or blocked the proxy IP at {final_url} (HTTP {http_status}, e.g. Elsevier CPE00001 / HTTP 429). Wait before retrying.",
        )

    if http_status == 418 or any(m in lower_body for m in CAPTCHA_MARKERS):
        return (
            "CAPTCHA_OR_BOT_CHECK",
            f"Anti-bot / CAPTCHA challenge detected at {final_url} (HTTP {http_status}). Cannot bypass automatically; open in browser if needed.",
        )

    if http_status in (401, 402, 403) or any(m in lower_body for m in PAYWALL_MARKERS):
        return (
            "PAYWALL_NO_SUBSCRIPTION",
            f"Access denied / paywall at {final_url} (HTTP {http_status}). Institutional EKB session does not cover this article or requires login.",
        )

    if http_status == 404:
        return ("PDF_NOT_FOUND", f"Target page returned HTTP 404 Not Found ({final_url}).")

    return (
        "PDF_NOT_FOUND",
        f"No downloadable PDF link found on {final_url} (HTTP {http_status}).",
    )


def _cooldown_bounds(publisher: str) -> tuple[float, float]:
    """Return (min_s, max_s) randomized pause bounds for a publisher."""
    min_s, max_s = PUBLISHER_COOLDOWN_RANGES.get(publisher, PUBLISHER_COOLDOWN_RANGES["generic"])
    env_min = os.getenv("RESEARCH_MCP_COOLDOWN_MIN")
    env_max = os.getenv("RESEARCH_MCP_COOLDOWN_MAX")
    if env_min is not None:
        try:
            min_s = max(0.0, float(env_min))
        except ValueError:
            pass
    if env_max is not None:
        try:
            max_s = max(min_s, float(env_max))
        except ValueError:
            pass
    return (min_s, max(min_s, max_s))


def _load_rate_limit_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"publishers": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("publishers"), dict):
            return data
    except Exception:
        pass
    return {"publishers": {}}


def _save_rate_limit_state(state_path: Path, state: dict[str, Any]) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        tmp.replace(state_path)
    except Exception:
        pass


def check_circuit_breaker(keys: list[str], session_dir: Path) -> tuple[str, str] | None:
    """Return (status, reason) if any publisher/proxy key is currently in a cooldown lock."""
    state_path = session_dir / "rate_limit_state.json"
    now = time.time()
    with _RATE_LIMIT_LOCK:
        state = _load_rate_limit_state(state_path)
        pubs = state["publishers"]
        for key in keys:
            entry = pubs.get(key)
            if not isinstance(entry, dict):
                continue
            until = float(entry.get("cooldown_until", 0.0) or 0.0)
            if until > now:
                remaining = int(until - now)
                status = str(entry.get("cooldown_status") or "RATE_LIMITED_OR_IP_BLOCKED")
                reason = str(entry.get("cooldown_reason") or "Previous bot check or rate limit triggered.")
                return (
                    status,
                    f"Cooldown active for '{key}' ({remaining}s remaining); skipping request to avoid account/IP lock. Last reason: {reason}",
                )
    return None


def wait_for_publisher_cooldown(
    keys: list[str],
    session_dir: Path,
    cooldown_range: tuple[float, float] | None = None,
) -> float:
    """Sleep if needed so consecutive requests to the same publisher/proxy have randomized pauses."""
    state_path = session_dir / "rate_limit_state.json"
    sleep_for = 0.0
    with _RATE_LIMIT_LOCK:
        now = time.time()
        state = _load_rate_limit_state(state_path)
        pubs = state["publishers"]
        target_at = now
        for key in keys:
            entry = pubs.get(key)
            if isinstance(entry, dict):
                next_at = float(entry.get("next_allowed_at", 0.0) or 0.0)
                if next_at > target_at:
                    target_at = next_at
        sleep_for = max(0.0, target_at - now)
        # Reserve the next slot immediately so concurrent callers/processes stagger
        reserved_at = now + sleep_for
        for key in keys:
            min_s, max_s = cooldown_range if cooldown_range is not None else _cooldown_bounds(key)
            pause = random.uniform(min_s, max(min_s, max_s))
            entry = pubs.setdefault(key, {})
            entry["last_request_at"] = reserved_at
            entry["next_allowed_at"] = reserved_at + pause
        _save_rate_limit_state(state_path, state)

    if sleep_for > 0:
        time.sleep(sleep_for)
    return sleep_for


def record_rate_limit_outcome(
    keys: list[str],
    session_dir: Path,
    status: str,
    reason: str,
    cooldown_range: tuple[float, float] | None = None,
) -> None:
    """Update next_allowed_at with a fresh jittered delay, and trip circuit breaker on bot/rate-limit."""
    state_path = session_dir / "rate_limit_state.json"
    now = time.time()
    breaker_secs = DEFAULT_CIRCUIT_BREAKER_SECONDS
    env_breaker = os.getenv("RESEARCH_MCP_CIRCUIT_BREAKER_SECONDS")
    if env_breaker is not None:
        try:
            breaker_secs = max(0.0, float(env_breaker))
        except ValueError:
            pass

    with _RATE_LIMIT_LOCK:
        state = _load_rate_limit_state(state_path)
        pubs = state["publishers"]
        for key in keys:
            min_s, max_s = cooldown_range if cooldown_range is not None else _cooldown_bounds(key)
            pause = random.uniform(min_s, max(min_s, max_s))
            entry = pubs.setdefault(key, {})
            entry["last_request_at"] = now
            entry["next_allowed_at"] = now + pause
            if status in ("CAPTCHA_OR_BOT_CHECK", "RATE_LIMITED_OR_IP_BLOCKED"):
                entry["cooldown_until"] = now + breaker_secs
                entry["cooldown_status"] = status
                entry["cooldown_reason"] = reason
        _save_rate_limit_state(state_path, state)


def _is_valid_pdf(data: bytes) -> bool:
    return len(data) > 1024 and data[:5] == b"%PDF-"


def _load_httpx_cookies(session_dir: Path) -> httpx.Cookies:
    cookies = httpx.Cookies()
    cookies_file = session_dir / "cookies.json"
    if cookies_file.exists():
        try:
            for c in json.loads(cookies_file.read_text(encoding="utf-8")):
                if c.get("name") and c.get("value") is not None:
                    cookies.set(c["name"], c["value"], domain=c.get("domain", ""), path=c.get("path", "/"))
        except Exception:
            pass
    return cookies


def _candidate_pdf_urls(url: str, html: str, publisher: str) -> list[str]:
    """Extract candidate PDF URLs from publisher landing page HTML and URL rules."""
    candidates: list[str] = []

    if publisher == "arxiv":
        m = re.search(r"arxiv\.org/(?:abs|pdf)/([0-9]+\.[0-9]+(?:v\d+)?)", url)
        if m:
            candidates.append(f"https://arxiv.org/pdf/{m.group(1)}.pdf")

    if publisher == "ieee":
        m = re.search(r"/document/(\d+)", url)
        if m:
            arnumber = m.group(1)
            parsed = urlparse(url)
            base = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else "https://ieeexplore.ieee.org"
            candidates.append(f"{base}/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}&ref=")

    if publisher == "springer":
        m = re.search(r"link\.springer\.com/article/(10\.\d+/[^?#]+)", url)
        if m:
            candidates.append(f"https://link.springer.com/content/pdf/{m.group(1)}.pdf")

    if publisher == "mdpi":
        clean = url.split("?")[0].rstrip("/")
        if not clean.endswith("/pdf"):
            candidates.append(f"{clean}/pdf")

    if html:
        soup = BeautifulSoup(html, "lxml")
        meta = soup.find("meta", attrs={"name": "citation_pdf_url"})
        if meta and meta.get("content"):
            candidates.append(urljoin(url, str(meta["content"])))

        for a in soup.find_all("a", href=True):
            href = str(a["href"])
            text = (a.get_text() or "").lower()
            if href.lower().endswith(".pdf") or "download pdf" in text or "view pdf" in text or "/pdfft" in href.lower():
                candidates.append(urljoin(url, href))

    # Deduplicate while preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            unique.append(c)
    return unique


def _ekb_proxy_prefix(session_dir: Path) -> str | None:
    """Return the EKB rewrite-proxy prefix (e.g. ``08105hvoe-1106-y``) from the session report."""
    report_file = session_dir / "session_report.json"
    if not report_file.exists():
        return None
    try:
        data = json.loads(report_file.read_text(encoding="utf-8"))
    except Exception:
        return None
    m = re.match(r"https://([a-z0-9]+-\d+-y)-https-", data.get("scopus_base_url", "") or "")
    return m.group(1) if m else data.get("proxy_prefix")


def _ekb_ieee_alias_url(url: str, session_dir: Path) -> str | None:
    """Map an IEEE Xplore document URL onto the EKB rewrite alias for ieeexplore.

    Requests then leave from EKB's egress instead of the local IP that IEEE has flagged with its
    "Unusual Traffic Detected (Error 418)" page.
    """
    if "ieee" not in urlparse(url).netloc.lower() and "/document/" not in url:
        return None
    report_file = session_dir / "session_report.json"
    alias = None
    if report_file.exists():
        try:
            alias = json.loads(report_file.read_text(encoding="utf-8")).get("ieee_base_url")
        except Exception:
            alias = None
    if not alias:
        prefix = _ekb_proxy_prefix(session_dir)
        if not prefix:
            return None
        alias = f"https://{prefix}-https-ieeexplore-ieee-org.mplbci.ekb.eg"
    m = re.search(r"/document/(\d+)", url)
    if m:
        return f"{alias}/document/{m.group(1)}/"
    m = re.search(r"arnumber=(\d+)", url)
    if m:
        return f"{alias}/document/{m.group(1)}/"
    return f"{alias}/"


def _ekb_doi_proxy_url(doi_or_url: str, session_dir: Path) -> str | None:
    report_file = session_dir / "session_report.json"
    if not report_file.exists():
        return None
    try:
        base = json.loads(report_file.read_text(encoding="utf-8")).get("scopus_base_url", "")
        m = re.match(r"https://([a-z0-9]+-\d+-y)-https-www-scopus-com\.mplbci\.ekb\.eg", base)
        if not m:
            return None
        prefix = m.group(1)
        doi = doi_or_url.removeprefix("https://doi.org/").removeprefix("http://doi.org/").strip()
        if doi.startswith("10."):
            return f"https://{prefix}-https-doi-org.mplbci.ekb.eg/{doi}"
    except Exception:
        pass
    return None


def _sanitize_filename(name: str, max_len: int = 130) -> str:
    # Keep spaces and readable punctuation, strip Windows-forbidden chars: <>:"/\|?*
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:max_len].strip(" .") or "paper"


def build_paper_filename(
    title: str | None = None,
    venue: str | None = None,
    year: int | None = None,
    fallback_name: str = "paper",
) -> str:
    """Build a readable PDF filename like '[2026][CVPR 2026] Paper Title.pdf'."""
    parts: list[str] = []
    if year:
        parts.append(f"[{year}]")
    if venue:
        parts.append(f"[{_sanitize_filename(venue, max_len=32)}]")
    prefix = "".join(parts)
    core = _sanitize_filename(title or fallback_name, max_len=120)
    full = f"{prefix} {core}".strip() if prefix else core
    if not full.lower().endswith(".pdf"):
        full += ".pdf"
    return full


def _playwright_fallback_download(
    url: str,
    dest_path: Path,
    publisher: str,
    session_dir: Path,
) -> DownloadResult:
    """Use Playwright with saved storage_state.json for JS-heavy publishers (IEEE/Elsevier)."""
    state_file = session_dir / "storage_state.json"
    if not state_file.exists():
        return DownloadResult(
            status="SESSION_EXPIRED",
            publisher=publisher,
            url=url,
            final_url=url,
            pdf_path=None,
            reason="No EKB storage_state.json found. Run scripts/record_ekb_session.cmd first.",
        )

    from playwright.sync_api import sync_playwright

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
        context = browser.new_context(storage_state=str(state_file), accept_downloads=True)
        page = context.new_page()
        page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=35000)
            page.wait_for_timeout(2000)
            final_url = page.url
            http_status = resp.status if resp else None
            html = page.content()

            for cand in _candidate_pdf_urls(final_url, html, publisher):
                try:
                    api_resp = context.request.get(cand, timeout=30000)
                    body = api_resp.body()
                    if _is_valid_pdf(body):
                        dest_path.parent.mkdir(parents=True, exist_ok=True)
                        dest_path.write_bytes(body)
                        return DownloadResult(
                            status="SUCCESS",
                            publisher=publisher,
                            url=url,
                            final_url=cand,
                            pdf_path=str(dest_path),
                            reason=f"Downloaded valid PDF via Playwright EKB session ({len(body)} bytes).",
                            http_status=api_resp.status,
                        )
                except Exception:
                    continue

            status, reason = classify_failure(http_status, final_url, html)
            return DownloadResult(
                status=status,
                publisher=publisher,
                url=url,
                final_url=final_url,
                pdf_path=None,
                reason=reason,
                http_status=http_status,
            )
        except Exception as exc:
            return DownloadResult(
                status="NETWORK_OR_TIMEOUT",
                publisher=publisher,
                url=url,
                final_url=url,
                pdf_path=None,
                reason=f"Playwright navigation failed: {exc}",
            )
        finally:
            context.close()
            browser.close()


def _execute_download(
    target_url: str,
    dest_path: Path,
    initial_publisher: str,
    sess_dir: Path,
    use_playwright_fallback: bool,
) -> DownloadResult:
    """Perform the HTTPX (+ optional EKB proxy / Playwright) download attempt."""
    cookies = _load_httpx_cookies(sess_dir)
    publisher = initial_publisher
    final_url = target_url
    playwright_url = target_url
    status = "PDF_NOT_FOUND"
    reason = ""

    try:
        with httpx.Client(headers=DEFAULT_HEADERS, cookies=cookies, follow_redirects=True, timeout=30.0) as client:
            resp = client.get(target_url)
            final_url = str(resp.url)
            publisher = detect_publisher(final_url)

            # Direct PDF response
            if _is_valid_pdf(resp.content):
                dest_path.write_bytes(resp.content)
                return DownloadResult(
                    status="SUCCESS",
                    publisher=publisher,
                    url=target_url,
                    final_url=final_url,
                    pdf_path=str(dest_path),
                    reason=f"Downloaded valid PDF directly ({len(resp.content)} bytes).",
                    http_status=resp.status_code,
                )

            html = resp.text if "text" in resp.headers.get("content-type", "") or "html" in resp.headers.get("content-type", "") else ""
            for cand in _candidate_pdf_urls(final_url, html, publisher):
                try:
                    pdf_resp = client.get(cand)
                    if _is_valid_pdf(pdf_resp.content):
                        dest_path.write_bytes(pdf_resp.content)
                        return DownloadResult(
                            status="SUCCESS",
                            publisher=publisher,
                            url=target_url,
                            final_url=str(pdf_resp.url),
                            pdf_path=str(dest_path),
                            reason=f"Downloaded valid PDF from {cand} ({len(pdf_resp.content)} bytes).",
                            http_status=pdf_resp.status_code,
                        )
                except Exception:
                    continue

            status, reason = classify_failure(resp.status_code, final_url, html)
    except httpx.HTTPError as exc:
        status, reason = "NETWORK_OR_TIMEOUT", f"HTTP error: {exc}"
        final_url = target_url

    # For gated/JS-heavy publishers (IEEE, Elsevier, Wiley, Springer), retry via EKB DOI proxy or Playwright
    if status in ("PAYWALL_NO_SUBSCRIPTION", "PDF_NOT_FOUND") and target_url.startswith("https://doi.org/"):
        ekb_url = _ekb_doi_proxy_url(target_url, sess_dir)
        if ekb_url:
            playwright_url = ekb_url
            try:
                with httpx.Client(headers=DEFAULT_HEADERS, cookies=cookies, follow_redirects=True, timeout=30.0) as client:
                    er = client.get(ekb_url)
                    efinal = str(er.url)
                    epub = detect_publisher(efinal)
                    if _is_valid_pdf(er.content):
                        dest_path.write_bytes(er.content)
                        return DownloadResult(
                            status="SUCCESS",
                            publisher=epub,
                            url=target_url,
                            final_url=efinal,
                            pdf_path=str(dest_path),
                            reason=f"Downloaded valid PDF via EKB DOI proxy ({len(er.content)} bytes).",
                            http_status=er.status_code,
                        )
                    ehtml = er.text if "html" in er.headers.get("content-type", "") else ""
                    for cand in _candidate_pdf_urls(efinal, ehtml, epub):
                        pr = client.get(cand)
                        if _is_valid_pdf(pr.content):
                            dest_path.write_bytes(pr.content)
                            return DownloadResult(
                                status="SUCCESS",
                                publisher=epub,
                                url=target_url,
                                final_url=str(pr.url),
                                pdf_path=str(dest_path),
                                reason=f"Downloaded valid PDF via EKB DOI proxy ({len(pr.content)} bytes).",
                                http_status=pr.status_code,
                            )
                    status, reason = classify_failure(er.status_code, efinal, ehtml)
                    final_url = efinal
                    publisher = epub
            except httpx.HTTPError:
                pass

    # IEEE: replay through the EKB rewrite alias, so the request leaves from EKB's egress instead of
    # the local IP that Xplore has flagged ("Unusual Traffic Detected (Error 418)").
    if status != "SUCCESS" and ("ieee" in final_url.lower() or "ieee" in target_url.lower()):
        alias_url = _ekb_ieee_alias_url(final_url if "ieee" in final_url.lower() else target_url, sess_dir)
        if alias_url:
            try:
                with httpx.Client(headers=DEFAULT_HEADERS, cookies=cookies, follow_redirects=True, timeout=45.0) as client:
                    ar = client.get(alias_url)
                    ahtml = "" if _is_valid_pdf(ar.content) else ar.text
                    if _is_valid_pdf(ar.content):
                        dest_path.write_bytes(ar.content)
                        return DownloadResult(
                            status="SUCCESS",
                            publisher="ieee",
                            url=target_url,
                            final_url=alias_url,
                            pdf_path=str(dest_path),
                            reason=f"Downloaded valid PDF through the EKB IEEE alias ({len(ar.content)} bytes).",
                            http_status=ar.status_code,
                        )
                    for cand in _candidate_pdf_urls(str(ar.url), ahtml, "ieee"):
                        proxied = cand if "mplbci.ekb.eg" in cand else re.sub(
                            r"^https://ieeexplore\.ieee\.org", alias_url.rsplit("/document/", 1)[0], cand
                        )
                        pr = client.get(proxied, headers={**DEFAULT_HEADERS, "Referer": str(ar.url)})
                        if _is_valid_pdf(pr.content):
                            dest_path.write_bytes(pr.content)
                            return DownloadResult(
                                status="SUCCESS",
                                publisher="ieee",
                                url=target_url,
                                final_url=str(pr.url),
                                pdf_path=str(dest_path),
                                reason=f"Downloaded valid PDF through the EKB IEEE alias ({len(pr.content)} bytes).",
                                http_status=pr.status_code,
                            )
                    alias_status, alias_reason = classify_failure(ar.status_code, str(ar.url), ahtml)
                    if alias_status == "SUCCESS" or alias_status not in ("SESSION_EXPIRED",):
                        status, reason = alias_status, alias_reason
                        final_url = str(ar.url)
            except httpx.HTTPError:
                pass

    if (
        use_playwright_fallback
        and status not in ("CAPTCHA_OR_BOT_CHECK", "RATE_LIMITED_OR_IP_BLOCKED", "SESSION_EXPIRED")
        and (sess_dir / "storage_state.json").exists()
    ):
        return _playwright_fallback_download(playwright_url, dest_path, publisher, sess_dir)

    return DownloadResult(
        status=status,
        publisher=publisher,
        url=target_url,
        final_url=final_url,
        pdf_path=None,
        reason=reason,
    )


def download_paper_with_diagnostics(
    url_or_doi: str,
    output_dir: str | Path = "data/papers",
    paper_id: str | None = None,
    title: str | None = None,
    venue: str | None = None,
    year: int | None = None,
    session_dir: str | Path = "data/ekb_session",
    use_playwright_fallback: bool = True,
    respect_cooldown: bool = True,
    cooldown_range: tuple[float, float] | None = None,
) -> DownloadResult:
    """Download a paper PDF from a URL or DOI, returning explicit diagnostics on failure."""
    target_url = url_or_doi.strip()
    if target_url.startswith("10."):
        target_url = f"https://doi.org/{target_url}"

    publisher = detect_publisher(target_url)
    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = build_paper_filename(
        title=title,
        venue=venue,
        year=year,
        fallback_name=paper_id or urlparse(target_url).path.split("/")[-1] or "paper",
    )
    dest_path = out_dir / fname

    # Skip network download if exact target PDF already exists on disk (no cooldown needed)
    if dest_path.exists() and dest_path.stat().st_size > 1024:
        return DownloadResult(
            status="SUCCESS",
            publisher=publisher,
            url=target_url,
            final_url=target_url,
            pdf_path=str(dest_path),
            reason=f"Already downloaded locally ({dest_path.name}); skipped re-download.",
            http_status=200,
        )

    sess_dir = Path(session_dir).resolve()
    rate_keys = [publisher]
    if "mplbci.ekb.eg" in target_url.lower() or (sess_dir / "session_report.json").exists():
        rate_keys.append("ekb")

    if respect_cooldown:
        blocked = check_circuit_breaker(rate_keys, sess_dir)
        if blocked is not None:
            b_status, b_reason = blocked
            return DownloadResult(
                status=b_status,
                publisher=publisher,
                url=target_url,
                final_url=target_url,
                pdf_path=None,
                reason=b_reason,
            )
        wait_for_publisher_cooldown(rate_keys, sess_dir, cooldown_range=cooldown_range)

    result = _execute_download(
        target_url=target_url,
        dest_path=dest_path,
        initial_publisher=publisher,
        sess_dir=sess_dir,
        use_playwright_fallback=use_playwright_fallback,
    )

    if respect_cooldown:
        final_keys = list(dict.fromkeys([*rate_keys, result.publisher]))
        if "mplbci.ekb.eg" in result.final_url.lower() and "ekb" not in final_keys:
            final_keys.append("ekb")
        record_rate_limit_outcome(
            final_keys,
            sess_dir,
            result.status,
            result.reason,
            cooldown_range=cooldown_range,
        )

    return result
