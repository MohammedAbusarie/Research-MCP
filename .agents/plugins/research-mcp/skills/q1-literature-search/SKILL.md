---
name: q1-literature-search
description: Multi-source Q1 academic literature search and parallel Flash-subagent triage across OpenAlex, Semantic Scholar, arXiv, Crossref, MDPI, CVF (CVPR/ICCV/WACV), and Scopus.
---

# Q1 Literature Search Workflow

## 1. Decompose Complex Queries
- Split broad user queries into targeted sub-queries (method terms, target domain, datasets, and year range).
- Filter for **Q1 venues** (e.g., IEEE TPAMI, TIP, TNNLS, TMI, Pattern Recognition, Applied Soft Computing, CVPR, ICCV, ECCV, NeurIPS, ICML, MDPI Sensors/Mathematics/Remote Sensing).

## 2. Parallel Multi-Source Discovery
Run searches across complementary MCPs:
- **OpenAlex (`openalex`)**: Filter by citation count, publication year, and Q1 journal/conference source.
- **Paper Search (`paper-search`)**: Search arXiv, Crossref, PubMed, IACR, bioRxiv, and Semantic Scholar.
- **arXiv (`arxiv`)**: Search preprints and read original LaTeX sections when available.
- **CVF (`research-hub` -> `search_cvf_open_access`)**: Search CVPR/ICCV/WACV open access directly.
- **MDPI (`research-hub` -> `search_mdpi_open_access`)**: Search MDPI Q1 open-access journals with direct PDF URLs.
- **Scopus (`research-hub` -> `ekb_scopus_search`)**: Search Scopus using your saved EKB session for Elsevier/IEEE/Springer coverage.

## 3. Flash Subagent Triage & Extraction
When handling 15–55+ candidate papers:
- Invoke subagents with `Model: "flash"` (`invoke_subagent(..., Model="flash")`), assigning 5–10 papers per subagent.
- Each subagent downloads via `download_and_parse_paper`, queries only needed sections via `query_paper`, and returns a compact structured summary.
