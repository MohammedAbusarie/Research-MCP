---
name: smart-paper-reading
description: Context-safe reading of downloaded PDFs using Hybrid JSON + Sectioned Markdown (paper.json, sections/*.md, tables/*.md) via query_paper.
---

# Smart Paper Reading (Context-Safe)

Never dump full PDFs or full parsed Markdown into the main context window.

## Workflow
1. **Parse**: Call `download_and_parse_paper` (for URLs/DOIs) or `parse_existing_pdf` (for local PDFs in `data/papers/`).
   - Output is stored at `data/parsed/<paper_id>/`:
     - `paper.json` (metadata, section TOC, detected metrics, table index, `parse_quality`)
     - `sections/01_*.md`, `sections/02_*.md`, ...
     - `tables/table_01.md`, ...
2. **Inspect TOC**: Use `list_parsed_papers` or `query_paper(paper_id)` with no filters to see the section list and detected metrics.
3. **Targeted Extraction**:
   - Methodology: `query_paper(paper_id, section_query="method|approach|architecture|proposed")`
   - Dataset X / Y results: `query_paper(paper_id, keyword_query="Dataset X|Dataset Y", include_tables=True)`
4. **Fallback**: Only inspect the raw PDF if `parse_quality == "low_fallback_needed"` or `parse_method == "failed"`.
