---
name: ekb-scopus-harvest
description: Record and replay Egyptian Knowledge Bank (EKB) -> Scopus sessions to search Scopus and download publisher PDFs with explicit failure diagnostics.
---

# EKB -> Scopus Session & Publisher Harvesting

## 1. Check Session Status
Call `ekb_session_status()`.
- If `ready == false` (or any download returns `SESSION_EXPIRED`), ask the user to run:
  `scripts\record_ekb_session.cmd`
- In the opened browser:
  1. Sign in to Egyptian Knowledge Bank (`https://www.ekb.eg/`).
  2. Navigate to **Sources -> Scopus** (and optionally click **View at Publisher** on a sample paper).
  3. Return to the terminal and press **ENTER** to save `storage_state.json`, `cookies.json`, `network_trace.har`, and `session_report.json`.

## 2. Search & Download
- Run `ekb_scopus_search(query=..., max_results=20)`.
- Pass each paper's DOI or `publisher_url` to `download_and_parse_paper(...)`.

## 3. Interpret Failure Diagnostics
Every failed download returns a structured `status` and `reason`:
- `PAYWALL_NO_SUBSCRIPTION`: Publisher rejected access (HTTP 401/402/403 or "Purchase PDF") — EKB subscription does not cover that journal/article.
- `SESSION_EXPIRED`: Redirected to EKB/Shibboleth login — re-run `scripts\record_ekb_session.cmd`.
- `CAPTCHA_OR_BOT_CHECK`: Anti-bot/Turnstile/CAPTCHA detected — do not bypass; report to user.
- `PDF_NOT_FOUND`: No PDF link or HTTP 404 on publisher page.
