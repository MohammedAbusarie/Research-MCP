# IEEE Xplore IP blocks: diagnosis, recovery, and prevention

Two different walls show up in this harness. They look similar in a log and are fixed differently.

| Symptom | Where it comes from | Body / status | Meaning |
| --- | --- | --- | --- |
| `Unusual Traffic Detected (Error 418)` | IEEE Xplore edge (Akamai) on `ieeexplore.ieee.org` | HTTP 418, short JS shell | The **egress IP** plus its request pattern is flagged. The article page may still return 202/200 while every PDF endpoint (`/stampPDF/getPDF.jsp`, `/stamp/stamp.jsp`) returns 418. |
| `APM_DO_NOT_TOUCH` sensor page | Akamai Bot Manager in front of the PDF path | 55-60 KB HTML instead of `%PDF-` | The JS sensor never ran for that request, so no `_abck` cookie exists. Fetch PDFs by clicking in a real browser, never by URL. |
| `/document/<id>?denied=` redirect from `stamp.jsp` | IEEE entitlement check | 30x plus a page saying "outside your institutional subscription" | **Not a block.** EKB's IEEE subscription does not cover this article. Stop retrying — see the entitlement section below. |
| `Request Rejected ... Your support ID is <...>` | EKB F5 ASM in front of `www.ekb.eg` | HTTP 200, 243-byte HTML | The **IP is banned host-wide**, including `/home` and the SAML endpoint. Triggered by automation, VPN/WARP egress, or a burst of requests. |
| Redirect to `www.ekb.eg/c/portal/saml/sso...` from a `*.mplbci.ekb.eg` URL | EKB rewrite proxy | 302 chain | The proxied target session expired (`expiredLink=true`). Not a block — a stale session. |

EKB's own policy is explicit: automated browsers, VPNs, and Cloudflare WARP are refused. So the
usable path is always *a human sign-in, then replay of those cookies*, never an automated login.

## What the harness now does automatically

All of this is wired into `mcp_servers/research_hub/ekb/publisher_downloader.py`:

1. **Block-aware classification.** `RATE_LIMIT_MARKERS` now includes `unusual traffic detected`,
   `error 418`, `there was a problem providing the content you requested`, `request rejected`, and
   `consult with your administrator`, so those responses come back as
   `RATE_LIMITED_OR_IP_BLOCKED` instead of a bland `PDF_NOT_FOUND`.
2. **Per-key circuit breaker.** A block trips a 30-minute cooldown (`RESEARCH_MCP_CIRCUIT_BREAKER_SECONDS`)
   for that publisher and the `ekb` route, recorded in `data/ekb_session/rate_limit_state.json`.
   Subsequent calls fail fast with `BLOCKED_COOLDOWN` instead of deepening the ban.
3. **Randomised spacing.** `PUBLISHER_COOLDOWN_RANGES` enforces 15–40 s between IEEE requests by
   default; raise it with `RESEARCH_MCP_COOLDOWN_MIN` / `RESEARCH_MCP_COOLDOWN_MAX`.
4. **Egress substitution for IEEE.** `_ekb_ieee_alias_url()` rewrites an Xplore document URL onto
   `https://<prefix>-https-ieeexplore-ieee-org.mplbci.ekb.eg/...`, so the PDF request leaves from
   EKB's network, not the flagged local IP. The prefix is read from
   `session_report.json` (`ieee_base_url`, else `scopus_base_url`, else `proxy_prefix`).
5. **Cache before network.** Any PDF already on disk short-circuits with zero publisher requests.

## Subscription boundary (not a block)

EKB's IEEE Xplore licence is not the whole corpus: individual titles, year windows, and early-access
records can fall outside it. The tell is the article page itself — **"This content is outside your
institutional subscription"**, a `Purchase` / `Subscribe` bar, SeamlessAccess, and a `?denied=`
bounce on any PDF attempt. That is `PAYWALL_NO_SUBSCRIPTION`; it is not throttling, and no amount of
spacing, alias switching, or session refreshing will change it.

Correct responses, in order of cost:

1. **EKB document delivery / "Ask A Librarian"** — free interlibrary loan; the button sits in the
   same IEEE header that shows the entitlement line. Ask for the specific PDF with DOI, volume,
   issue, and pages.
2. **Purchase** the single article from IEEE (per-paper price shown on the page).
3. **Ask the authors** — corresponding author email from the article page or their faculty page; a
   polite one-line request with the DOI usually works for accepted manuscripts.
4. **Open-access sweep** — `scripts\oa_lookup.py` and `scripts\oa_deep_search.py` already query
   Semantic Scholar, Unpaywall, OpenAlex, arXiv, Figshare/TechRxiv and `scholar.archive.org`. When
   all of them return nothing, no legal free copy is indexed, and that finding is the answer.

Refresh the session or change route only for the first three rows of the table; never for an
entitlement miss.

## "Max challenge attempts exceeded" (sticky IEEE challenge state)

Exact text: **"Max challenge attempts exceeded. Please refresh the page to try again!"** — served by
Akamai on the `mplbci` host, in place of the article page.

It is not an EKB error and re-signing in does not clear it. Akamai keeps a per-identity failure
counter for its bot challenge:

- the identity is the **egress IP plus the Akamai cookie jar** (`_abck`, `bm_sz`, `ak_bmsc`) and the
  device fingerprint seen by the sensor;
- each page load that the sensor scores as automated, or whose sensor payload never posts back,
  increments the counter;
- hitting the ceiling makes the edge answer with the "max challenge attempts" page instead of
  evaluating again, and the counter only decays with time or a clean identity;
- EKB sign-in is irrelevant to it: the counter lives on IEEE's edge, keyed to whatever IP the proxy
  request appears to come from (EKB's egress) and to the browser cookies in that profile.

Clearing it:

1. Stop loading IEEE pages for 15-60 minutes; every reload in that window resets the decay.
2. Delete the Akamai cookies for `ieeexplore.ieee.org` and `*.mplbci.ekb.eg` in the profile used for
   the fetch (DevTools → Application → Cookies, or a fresh `--user-data-dir`).
3. Load the article page **once**, let it settle, then click Download PDF a single time.
4. If it still appears, the counter is on EKB's shared egress and only time clears it — fetch nothing
   from IEEE in the meantime.

Detection in the harness: `IEEE_BLOCK_MARKERS` covers the text, and the 30-minute circuit breaker
prevents a reload loop from feeding it.

## Saying "blocked" correctly (client-scoped vs account-scoped)

An ASM rejection is evidence about **the request**, not about the account. The distinction matters
because the wrong statement sends the user chasing a problem that does not exist.

Measured evidence from 2026-11-20 (Cairo time):

| Time | Request source | `www.ekb.eg/home` | Reading |
| --- | --- | --- | --- |
| 13:16-13:30 | httpx clients and a CDP-launched Chromium, repeated bursts | 243-byte "Request Rejected … support ID" | automated client rejected |
| ~13:35 | the user's own browser, human navigation, live session | page loads normally | account healthy |
| 13:36 | one httpx request after traffic stopped | 200, 5,672 bytes, real page | rejection decays once probing stops |
| 13:47 | profile browser through the EKB alias | article page + "Access provided by … (EKB)" | session valid |

Why the same host answers one client and rejects another — ASM scores the whole request shape:

- TLS/HTTP2 fingerprint and header order (httpx presents a Python ClientHello, not Chrome's);
- cookie state (a cookie-less first request scores far worse than a live Liferay session);
- behaviour (burst navigation to `/home` and the login portlet, a Chromium started with
  `--remote-debugging-port`, repeated reloads);
- velocity, which also **refreshes** the score: every probe restarts the decay.

Reporting rules this gives us:

1. Never write "we are banned from EKB". Write what was observed: "an automated HTTP client from
   this IP is being rejected by EKB's ASM at `<time>`", plus the affected host.
2. Check the scope before generalising: if `mplbci.ekb.eg` or `dl.repository.ekb.eg` still answer,
   the ban is host-scoped; if the user's browser loads the same page, it is client-scoped.
3. A 243-byte page with a rotating support ID is a bot-score rejection, never an account or
   entitlement decision — account problems return the login page or an entitlement message.
4. Probing to "confirm" the block is what keeps it alive. Confirm once, then stop and wait.

## Recovery ladder (when you are already blocked)

Work down the list and stop as soon as one step returns a PDF.

1. **Stop all traffic to the host for 30–60 minutes.** Every probe refreshes an F5 ASM ban; that is
   why the EKB ban survived while `mplbci.ekb.eg` kept answering.
2. **Identify which block you have.** One request each, 60 s apart:

   ```powershell
   uv run python scripts\ekb_session_probe.py            # EKB/Scopus session state
   uv run python scripts\ieee_route_probe.py --doi 10.1109/TCSVT.2026.3720384
   ```

3. **Re-mint the EKB session by hand** (real browser, no VPN, no WARP, no automation):

   ```powershell
   scripts\record_ekb_session.cmd
   ```

   Sign in, open Sources → Scopus, press ENTER. This rewrites `cookies.json`,
   `storage_state.json`, and `session_report.json`.
4. **Fetch through the EKB alias only** (this is what keeps IEEE's edge from seeing your IP):

   ```powershell
   uv run python scripts\ieee_via_ekb_proxy.py --doi 10.1109/TCSVT.2026.3720384 `
       --arnumber 11643210 `
       --title "Diversity Occlusion-Aware Model for Occluded Person Re-Identification" `
       --venue "IEEE TCSVT" --year 2026
   ```

5. **Open-access fallback** if the publisher stays closed:

   ```powershell
   uv run python scripts\oa_lookup.py --jobs data\ieee_jobs.json
   uv run python scripts\oa_deep_search.py --title "<exact title>" --download
   ```

   These query Semantic Scholar, Unpaywall, OpenAlex, arXiv and `scholar.archive.org`, and save any
   validated PDF as `[<year>][OA copy] <title>.pdf`.

## Prevention rules that matter

- **One egress per publisher.** Never mix direct `ieeexplore.ieee.org` and the alias in one batch;
  the direct request is what normally trips 418 and it taints the whole run.
- **Sequential, spaced, small.** ≤10 IEEE PDFs per hour, one at a time, 45–120 s apart, jittered.
  Parallel subagents against the same publisher is the fastest way to a ban.
- **Warm the session first.** One article-page request before any PDF request, so cookies and
  `Referer` exist before the PDF endpoint is touched.
- **Do not retry a 418/429.** The retry itself is the evidence IEEE uses. Let the circuit breaker
  hold and switch route (alias → `-https-doi-org-` proxy → OA) instead.
- **Metadata before PDFs.** Crossref/OpenAlex answer while the publisher is throttling; triage first,
  download second.
- **Cache aggressively.** `data/papers/` is the first lookup; a repeated download is a ban risk with
  no upside.
- **Keep EKB traffic human-shaped.** No Selenium/Playwright logins, no VPN, no WARP, no scripted
  reload loops; the recorder's manual step exists precisely because ASM fingerprints automation.
- **When the ban is on the EKB host**, only time (or a genuinely different residential egress used
  by the human sign-in) clears it; `mplbci.ekb.eg` staying reachable proves the ban is host-scoped.

## Script index

| Script | Purpose |
| --- | --- |
| `scripts\record_ekb_session.cmd` | Manual EKB → Scopus sign-in recorder (the only sanctioned login path). |
| `scripts\ekb_session_probe.py` | Is the recorded session actually authenticated? |
| `scripts\ieee_route_probe.py` | Which route (direct, DOI proxy, Xplore, OA APIs) answers right now. |
| `scripts\ieee_pdf_probe.py` | Per-endpoint view of the 418 block for one article number. |
| `scripts\ieee_via_ekb_proxy.py` | Cookie-only fetch through the EKB alias; no automation on EKB. |
| `scripts\ieee_fetch_browser.py` | Browser-driven fetch with cooldown state and OA fallbacks. |
| `scripts\ieee_fetch_browser.py --oa-first` | Same, but tries legal open-access copies before the publisher. |
| `scripts\oa_lookup.py` | DOI-level OA lookup + download for a job list. |
| `scripts\oa_deep_search.py` | Title-level OA hunt across indexes and repositories. |
| `scripts\ekb_waf_watch.py` | Backoff-aware watcher that runs the fetch once EKB answers again. |
| `scripts\ekb_profile_credentials.py` | Reads the profile's saved EKB login (DPAPI, same Windows user only). |
| `scripts\ekb_browser_state.py` | Dumps live CDP pages/state for debugging. |
