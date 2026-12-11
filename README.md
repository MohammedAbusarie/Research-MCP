# Research-MCP

An agentic Q1 academic literature harness for Antigravity, combining multi-source MCP discovery, Egyptian Knowledge Bank (EKB) → Scopus session harvesting, explicit publisher failure diagnostics, and context-safe PDF-to-Hybrid-JSON/Markdown parsing.

## Architecture

- **[AGENTS.md](AGENTS.md)**: Master harness rules — enforces `Model: "flash"` subagent fan-out for 20–55+ papers, context-safe `query_paper` reading, and explicit download failure reporting.
- **MCP Servers** (configured in `.agents/plugins/research-mcp/mcp_config.json` and `~/.gemini/config/mcp_config.json`):
  - `research-hub`: Custom FastMCP server ([server.py](mcp_servers/research_hub/server.py)) for CVF Open Access (CVPR/ICCV/WACV), MDPI Q1 search, smart PDF parsing, `query_paper`, and EKB→Scopus tools.
  - `paper-search`: `openags/paper-search-mcp` (arXiv, Crossref, PubMed, Semantic Scholar, IACR, bioRxiv).
  - `arxiv`: `blazickjp/arxiv-mcp-server` (arXiv search, local PDF storage, Original-LaTeX section reads).
  - `openalex`: `ourresearch/openalex-mcp-server` (270M+ works, Q1 venue/ISSN filtering, citation graphs).

## Smart PDF-to-Agentic-Format Parser

Every downloaded PDF is converted into `data/parsed/<paper_id>/`:
- `paper.json`: Metadata, section TOC, detected metrics (`accuracy`, `f1`, `mIoU`, `AUC`, etc.), table index, and `parse_quality`.
- `sections/*.md`: Clean, sanitized per-section Markdown (ligatures & hidden Unicode stripped, multi-stage fallback `pymupdf4llm` → `fitz_blocks` → `pypdf`).
- `tables/*.md`: Extracted Markdown tables via `pdfplumber`.

Agents query papers via `query_paper(paper_id, section_query=..., keyword_query=..., include_tables=True)` instead of loading full PDFs into context.

## EKB → Scopus Session Scripts

- `scripts\record_ekb_session.cmd`: Launches clean Brave (`data/ekb_session/browser_profile`) to bypass WAF, lets you sign into EKB → Scopus, and snapshots `storage_state.json`, `cookies.json`, and `session_report.json`.
- `scripts\trace_ekb_apis.cmd`: Passive CDP network tracer that captures XHR/Fetch endpoints and publisher redirect flows into `data/ekb_session/api_trace.json`.

## Testing

```cmd
uv run pytest -v
```
