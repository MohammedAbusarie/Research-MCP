"""Tests for publisher detection and explicit download failure diagnostics."""

from pathlib import Path

from mcp_servers.research_hub.ekb.publisher_downloader import (
    _candidate_pdf_urls,
    build_paper_filename,
    check_circuit_breaker,
    classify_failure,
    detect_publisher,
    record_rate_limit_outcome,
    wait_for_publisher_cooldown,
)


def test_detect_publisher() -> None:
    assert detect_publisher("https://ieeexplore.ieee.org/document/10123456") == "ieee"
    assert detect_publisher("https://www.sciencedirect.com/science/article/pii/S0031320324001234") == "elsevier"
    assert detect_publisher("https://www.mdpi.com/1424-8220/24/5/1234") == "mdpi"
    assert detect_publisher("https://openaccess.thecvf.com/content/CVPR2024/html/Paper.html") == "cvf"
    assert detect_publisher("https://arxiv.org/abs/2401.12345") == "arxiv"
    assert detect_publisher("https://link.springer.com/article/10.1007/s10462-024-10000-0") == "springer"
    assert detect_publisher("https://08101h2mq-1106-y-https-www-sciencedirect-com.mplbci.ekb.eg/science/article/pii/S0020025526012338") == "elsevier"
    assert detect_publisher("https://08105h2ml-1106-y-https-ieeexplore-ieee-org.mplbci.ekb.eg/document/10123456") == "ieee"


def test_classify_failure_reasons() -> None:
    status, reason = classify_failure(403, "https://ieeexplore.ieee.org/document/123", "<html>Purchase PDF</html>")
    assert status == "PAYWALL_NO_SUBSCRIPTION"
    assert "403" in reason

    status2, _ = classify_failure(200, "https://www.ekb.eg/en/login?redirect=scopus", "<html>Sign in</html>")
    assert status2 == "SESSION_EXPIRED"

    status3, _ = classify_failure(403, "https://www.sciencedirect.com/article", "<html>cf-turnstile verify you are human</html>")
    assert status3 == "CAPTCHA_OR_BOT_CHECK"

    status4, _ = classify_failure(404, "https://example.com/missing.pdf", "Not Found")
    assert status4 == "PDF_NOT_FOUND"

    status5, reason5 = classify_failure(
        403,
        "https://08101h2mq-1106-y-https-www-sciencedirect-com.mplbci.ekb.eg/science/article/pii/S0378779626013556",
        "There was a problem providing the content you requested CPE00001",
    )
    assert status5 == "RATE_LIMITED_OR_IP_BLOCKED"
    assert "403" in reason5


def test_build_paper_filename() -> None:
    fname = build_paper_filename(
        title="VLM-as-a-Judge: Person Re-ID / Analysis?",
        venue="CVPR 2026",
        year=2026,
    )
    assert fname.startswith("[2026][CVPR 2026] VLM-as-a-Judge")
    assert fname.endswith(".pdf")
    assert ":" not in fname
    assert "?" not in fname


def test_classify_418_429_and_max_challenge() -> None:
    status_418, reason_418 = classify_failure(418, "https://ieeexplore.ieee.org/document/9814974", "")
    assert status_418 == "CAPTCHA_OR_BOT_CHECK"
    assert "418" in reason_418

    status_429, reason_429 = classify_failure(429, "https://ieeexplore.ieee.org/document/9814974", "")
    assert status_429 == "RATE_LIMITED_OR_IP_BLOCKED"
    assert "429" in reason_429

    status_challenge, _ = classify_failure(
        200,
        "https://08105h2ml-1106-y-https-ieeexplore-ieee-org.mplbci.ekb.eg/document/9814974",
        "Max challenge attempts exceeded. Please refresh the page to try again!",
    )
    assert status_challenge == "CAPTCHA_OR_BOT_CHECK"


def test_ieee_candidate_pdf_url_preserves_ekb_proxy_host() -> None:
    ekb_ieee_url = "https://08105h2ml-1106-y-https-ieeexplore-ieee-org.mplbci.ekb.eg/document/9814974"
    cands = _candidate_pdf_urls(ekb_ieee_url, "", "ieee")
    assert cands == [
        "https://08105h2ml-1106-y-https-ieeexplore-ieee-org.mplbci.ekb.eg/stampPDF/getPDF.jsp?tp=&arnumber=9814974&ref="
    ]


def test_cooldown_and_circuit_breaker(tmp_path: Path) -> None:
    sess_dir = tmp_path / "ekb_session"
    # First call should not sleep
    slept1 = wait_for_publisher_cooldown(["ieee"], sess_dir, cooldown_range=(0.05, 0.1))
    assert slept1 == 0.0
    # Immediate second call should sleep > 0
    slept2 = wait_for_publisher_cooldown(["ieee"], sess_dir, cooldown_range=(0.05, 0.1))
    assert slept2 > 0.0

    # Recording a bot check trips the circuit breaker
    assert check_circuit_breaker(["ieee"], sess_dir) is None
    record_rate_limit_outcome(["ieee", "ekb"], sess_dir, "CAPTCHA_OR_BOT_CHECK", "HTTP 418")
    tripped = check_circuit_breaker(["ieee"], sess_dir)
    assert tripped is not None
    assert tripped[0] == "CAPTCHA_OR_BOT_CHECK"
    assert "Cooldown active" in tripped[1]
