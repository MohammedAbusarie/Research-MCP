# Research-MCP Agentic Harness

This workspace is an agentic research harness for discovering, downloading, parsing, and synthesizing **Q1 academic literature** across IEEE, Elsevier (ScienceDirect / Pattern Recognition / Applied Soft Computing), MDPI, Springer/Nature, CVF (CVPR/ICCV/WACV), arXiv, OpenAlex, Semantic Scholar, and Scopus (via Egyptian Knowledge Bank).

## 1. Subagent Delegation Policy (Flash-First Fan-Out)

- **Always use `Model: "flash"`** when invoking subagents via `invoke_subagent` for:
  - Parallel literature triage (filtering 20–100 search results by Q1 venue & relevance)
  - Batch downloading & parsing papers
  - Per-paper extraction (e.g., extracting methodology, dataset X/Y results, or metrics from 10–55 papers)
- **Why**: Keeps the coordinator (main model) fast and context-clean for synthesis, cross-paper tables, and architectural decisions.
- **Batching**: For 50+ papers, assign 5–10 papers per `flash` subagent or fan out per-paper queries in parallel, returning structured JSON/Markdown summaries to the coordinator.

## 2. Context-Safe Paper Reading (Mandatory)

**NEVER read full raw PDFs or load all sections of multiple papers into context.**

1. **Parse First & Deduplicate**: Always pass `title`, `venue`, and `year` to `download_and_parse_paper` so PDFs in `data/papers/` are named `[<year>][<venue>] <Title>.pdf`. `download_and_parse_paper` checks `data/parsed/*/paper.json` first and returns `CACHED_ALREADY_DOWNLOADED` without re-downloading or re-parsing if the paper already exists.
2. **Targeted Querying**: Use `query_paper(paper_id, section_query=..., keyword_query=..., include_tables=True)` to retrieve *only* the sections or paragraphs needed (e.g., `section_query="method|proposed|experiment|result"`, `keyword_query="Dataset X|CIFAR|accuracy"`).
3. **Fallback Rule**: Only fall back to reading the raw PDF (or asking the user) if `paper.json` reports `parse_quality == "low_fallback_needed"` or `parse_method == "failed"`.

## 3. Multi-Source Q1 Search Routing

Use the complementary MCP servers configured in this harness:

| Source / Need | MCP Server & Tool |
| :--- | :--- |
| **Q1 Venue & Citation Filtering** (270M+ works, ISSN/source/OA) | `openalex` (`ourresearch/openalex-mcp-server`) |
| **Multi-Source Search & Download** (arXiv, Crossref, PubMed, etc.) | `paper-search` (`openags/paper-search-mcp`) |
| **arXiv + Original LaTeX Section Reads** | `arxiv` (`blazickjp/arxiv-mcp-server`) |
| **Citation Graphs & Author Impact** | `semantic-scholar` |
| **CVPR / ICCV / WACV Open Access** | `research-hub` -> `search_cvf_open_access` |
| **MDPI Open Access (Q1 journals)** | `research-hub` -> `search_mdpi_open_access` |
| **Scopus (via EKB Session)** | `research-hub` -> `ekb_scopus_search` |
| **Smart Download + Parse + Diagnostics** | `research-hub` -> `download_and_parse_paper` |

## 4. EKB -> Scopus Session & Failure Diagnostics

- Before running `ekb_scopus_search` or downloading paywalled IEEE/Elsevier papers, check `ekb_session_status()`.
- If `ready == false` or any download returns `SESSION_EXPIRED`, instruct the user to run:
  `scripts\record_ekb_session.cmd`
  and sign into EKB -> Scopus in the opened browser, then press Enter.
- **Explicit Failure Reporting**: When `download_and_parse_paper` fails, always log and report the exact `status` (`PAYWALL_NO_SUBSCRIPTION`, `SESSION_EXPIRED`, `CAPTCHA_OR_BOT_CHECK`, `PDF_NOT_FOUND`, `NETWORK_OR_TIMEOUT`) and `reason`. Never bypass CAPTCHAs or fabricate missing paper results.

## 5. IEEE IP blocks (Error 418) and EKB WAF bans

- IEEE flags the **egress IP** on its PDF endpoints (`/stampPDF/getPDF.jsp`, `/stamp/stamp.jsp`) with
  `Unusual Traffic Detected (Error 418)` while the article page still answers. EKB's F5 ASM answers
  `Request Rejected ... Your support ID` for the whole `www.ekb.eg` host when it sees automation, a
  VPN/WARP egress, or a request burst.
- Route every IEEE request through the EKB rewrite alias
  (`https://<prefix>-https-ieeexplore-ieee-org.mplbci.ekb.eg/...`) so the publisher sees EKB's
  network. `_ekb_ieee_alias_url()` in `publisher_downloader.py` does this automatically when
  `session_report.json` carries `ieee_base_url` / `scopus_base_url` / `proxy_prefix`.
- Never log into EKB with an automated browser: EKB refuses automation, VPNs, and WARP. Use
  `scripts\record_ekb_session.cmd` (human sign-in), then replay the cookies.
- Do not retry a 418 or an F5 rejection. The retry refreshes the ban. Let the 30-minute circuit
  breaker hold (`data/ekb_session/rate_limit_state.json`), space IEEE PDFs 45-120 s apart, and
  fall back to open-access copies (`scripts\oa_lookup.py`, `scripts\oa_deep_search.py`).
- Full procedure and script index: `docs\ieee_ip_block_playbook.md`.
- **Never generalise a bot-score rejection into an account statement.** A 243-byte "Request Rejected
  … support ID" page means the *request shape* was rejected (TLS fingerprint, missing cookies, burst
  navigation, debugging-port browser), not that the user or the account is banned. Report it as
  "an automated HTTP client from this IP is being rejected at <time>", verify the scope first
  (`mplbci.ekb.eg` answering while `www.ekb.eg` rejects = host-scoped; the user's own browser
  loading the page = client-scoped), and stop probing, because each probe refreshes the score.

