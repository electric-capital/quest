## SEC EDGAR API (via authed_get)

Search and read public company submission/filing history, actual filing
documents and exhibits, XBRL financial data, and full-text search from the US
Securities and Exchange Commission's EDGAR system. SEC EDGAR is free, public,
and requires **NO authentication**. Access it with `authed_get` across three
hosts:

- `https://data.sec.gov` -- structured company submission/filing history and XBRL financial facts.
- `https://www.sec.gov` -- ticker->CIK map files (`/files/company_tickers*.json`) and actual filing documents, exhibits, and filing manifests (`/Archives/edgar/data/<cik>/...`).
- `https://efts.sec.gov` -- EDGAR full-text search (`/LATEST/search-index`).

**CIK (Central Index Key) formatting differs by host:**
- **`data.sec.gov` paths:** `CIK` prefix + **10-digit zero-padded** (`CIK0000320193`, Apple). `CIK320193` will be **rejected**.
- **`www.sec.gov/Archives/edgar/data/...` paths:** numeric CIK **without** `CIK` prefix and with leading zeros stripped (`320193`).
- **`efts.sec.gov/LATEST/search-index` `ciks` param:** 10-digit zero-padded without `CIK` prefix (`ciks=0000320193`).

**Resolving a ticker to a CIK (ticker->CIK workflow):** The SEC publishes two
ticker->CIK map files on `www.sec.gov`, both reachable via `authed_get`:

- `https://www.sec.gov/files/company_tickers.json` -- ticker -> CIK + company name.
- `https://www.sec.gov/files/company_tickers_exchange.json` -- same, plus exchange info.

Recommended workflow:
1. Fetch the map file with `authed_get`. It is **large** (thousands of entries),
   so pass `output_file` to stream it to the workspace, then read/search it with
   `get_workspace_file` / `run_python`.
2. The JSON is an object keyed by an arbitrary integer index; each value has
   fields `cik_str` (an integer, **not** zero-padded), `ticker`, and `title`
   (company name). `company_tickers_exchange.json` instead has a `fields` header
   plus a `data` array of rows. Find the entry whose `ticker` matches.
3. For `data.sec.gov`, **zero-pad** `cik_str` to 10 digits with a `CIK` prefix
   (`320193` -> `CIK0000320193`). For `www.sec.gov/Archives/edgar/data/...`, use
   the unpadded integer (`320193`).

If you already know the CIK from the user or prior context, skip the map fetch.

**Key API Paths (`data.sec.gov`):**

| Path | Description |
|------|-------------|
| `/submissions/CIK##########.json` | Entity filing history: `name`, `tickers`, `exchanges`, `sic`/`sicDescription`, addresses, `formerNames`, and `filings.recent` (**parallel arrays**: `accessionNumber`, `form`, `filingDate`, `reportDate`, `primaryDocument`, `primaryDocDescription`, `items`, ...). |
| `/submissions/CIK##########-submissions-NNN.json` | Older-filings spillover for large filers; the filenames to fetch are listed in `filings.files[].name` of the primary submissions file. |
| `/api/xbrl/companyconcept/CIK##########/<taxonomy>/<Concept>.json` | One concept's time series for one entity. Taxonomy is e.g. `us-gaap`, `dei`, `ifrs-full`; concept is e.g. `Revenues`, `AccountsPayableCurrent`. |
| `/api/xbrl/companyfacts/CIK##########.json` | **Every** XBRL fact for one entity (very **large** -- use `output_file`). |
| `/api/xbrl/frames/<taxonomy>/<Concept>/<Unit>/CY####Q#.json` | One concept+unit across all reporting entities for one period. Period token is `CY####`, `CY####Q#`, or `CY####Q#I` (`I` = instantaneous/point-in-time, e.g. balance-sheet items). |

**Reading Filing Documents and Exhibits (`www.sec.gov/Archives/edgar/data/...`):**

Once you have a filing from `data.sec.gov/submissions/...` (or from an EFTS
search hit), build the archive URL using the **unpadded numeric CIK** and the
**accession number with dashes removed** (e.g. `0000320193-25-000079` ->
`000032019325000079`):

| Path | Description |
|------|-------------|
| `/Archives/edgar/data/<cik>/<accn_no_dashes>/<primaryDocument>` | The primary filing document (`.htm`, `.xml`, `.txt`, etc.). |
| `/Archives/edgar/data/<cik>/<accn_no_dashes>/index.json` | Machine-readable manifest listing **every** document and exhibit in that filing (`directory.item[].name`, `size`, `last-modified`). Use this to find exhibits (e.g. `EX-99.1`, 13F information table XML, tender offer press releases). |
| `/Archives/edgar/data/<cik>/<accn_no_dashes>/<accn_with_dashes>-index.htm` | Human-readable filing index page mapping exhibit numbers and descriptions to filenames. |
| `/Archives/edgar/data/<cik>/<accn_no_dashes>/<accn_with_dashes>.txt` | Complete submission text file combining header and documents (often very large). |

Archive notes:
- For XML forms (Form 4, 13F, etc.), `primaryDocument` in `submissions` often
  includes an XSLT stylesheet directory prefix such as
  `xslForm13F_X02/primary_doc.xml` (which returns HTML-rendered output). Strip
  the `xsl.../` prefix (e.g. `primary_doc.xml`) to fetch the raw XML, or check
  `index.json` to see all raw XML/HTML files in the accession.
- Do **not** wrap archive URLs in `/ix?doc=...` (the interactive iXBRL viewer
  on `www.sec.gov` is not proxied); request `/Archives/edgar/data/...` directly.
- Filing documents and exhibits almost always exceed the ~3 KB size gate --
  always pass `output_file` (e.g. `filing.htm`, `ex99_1.htm`, `infotable.xml`)
  and parse them in `run_python` or read them with `get_workspace_file`.

**Full-Text Search (`https://efts.sec.gov/LATEST/search-index`):**

Search across the full text of SEC filings (back to 2001) with GET query
parameters:

| Parameter | Description |
|-----------|-------------|
| `q` | Search query: keywords, exact phrases in quotes (`"tender offer"`), Boolean operators (`AND`, `OR`, `NOT`). |
| `forms` | Optional comma-separated form types (e.g. `SC 13G,SC 13G/A`, `10-K,10-Q`, `SC TO-T`, `8-K`). |
| `dateRange` | `all`, or `custom` paired with `startdt=YYYY-MM-DD` and `enddt=YYYY-MM-DD`. |
| `ciks` | Optional comma-separated 10-digit zero-padded CIKs without `CIK` prefix (e.g. `0000320193`). |
| `from` | Pagination offset (`0`, `100`, `200`, ...; deep pagination caps around 10,000 hits -- narrow `dateRange` if needed). |

EFTS response shape: Elasticsearch JSON (`hits.total.value`, `hits.hits[]`).
Each hit has `_source` (`adsh`, `ciks`, `form`, `file_date`, `period_ending`,
`display_names`, ...) and `_id` formatted as `<adsh>:<filename>`. To fetch the
exact matching document from the archive:
`https://www.sec.gov/Archives/edgar/data/<int(ciks[0])>/<adsh without dashes>/<filename after ':'>`.
EFTS responses typically exceed 3 KB, so pass `output_file`.

**Response notes:**
- Responses are JSON on `data.sec.gov`, `efts.sec.gov`, `/files/*.json`, and
  `index.json`; filing documents on `/Archives/edgar/data/...` are HTML, XML,
  or plain text (served gzip/deflate; httpx decompresses transparently).
- The `filings.recent` block uses **parallel arrays**, not an array of objects:
  index `i` across `accessionNumber[i]`, `form[i]`, `filingDate[i]`,
  `primaryDocument[i]`, ... is one filing. Filter by `form` (e.g. `10-K`,
  `10-Q`, `8-K`, `SC 13G`, `13F-HR`) using the index.

**Size gate + `output_file` (IMPORTANT):** The `authed_get` size gate is ~3 KB.
Filing documents, `companyfacts`, busy-filer `submissions`, `company_tickers`,
and EFTS `search-index` responses vastly exceed it and will return
`response_too_large` if fetched inline. Pass `output_file` so the body is
streamed to the workspace, then read/parse it with `get_workspace_file` /
`run_python`. EDGAR endpoints do **not** support a `fields[]`-style trimmer, so
`output_file` is the primary tool here. When you need only one XBRL metric,
prefer `companyconcept` (one concept) over `companyfacts` (everything).

**Rate limit:** SEC's fair-access policy caps usage at **10 requests/second**.
Do not loop requests aggressively.

**Example tool calls:**

```
# Resolve a ticker to a CIK: fetch the (large) ticker->CIK map to the workspace
tool_call(tool_name="authed_get", arguments={"url": "https://www.sec.gov/files/company_tickers.json", "output_file": "company_tickers.json"})

# Submissions / filing history for one CIK (big filers likely need output_file)
tool_call(tool_name="authed_get", arguments={"url": "https://data.sec.gov/submissions/CIK0000320193.json", "output_file": "aapl_submissions.json"})

# List all files & exhibits in a specific filing
tool_call(tool_name="authed_get", arguments={"url": "https://www.sec.gov/Archives/edgar/data/320193/000032019325000079/index.json", "output_file": "filing_index.json"})

# Fetch a filing document or exhibit (HTML/XML/TXT -- stream to workspace)
tool_call(tool_name="authed_get", arguments={"url": "https://www.sec.gov/Archives/edgar/data/320193/000032019325000079/aapl-20250927.htm", "output_file": "aapl_10k.htm"})

# Full-text search across EDGAR filings (EFTS)
tool_call(tool_name="authed_get", arguments={"url": "https://efts.sec.gov/LATEST/search-index?q=%22tender+offer%22&forms=SC+TO-T,SC+13G&dateRange=custom&startdt=2025-01-01&enddt=2025-12-31", "output_file": "efts_results.json"})

# A single company concept (one metric's time series)
tool_call(tool_name="authed_get", arguments={"url": "https://data.sec.gov/api/xbrl/companyconcept/CIK0000320193/us-gaap/Revenues.json"})

# All XBRL facts for one entity -- large, so stream it to the workspace
tool_call(tool_name="authed_get", arguments={"url": "https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json", "output_file": "aapl_facts.json"})

# A frames query: one concept+unit across all entities for a period (I = instantaneous)
tool_call(tool_name="authed_get", arguments={"url": "https://data.sec.gov/api/xbrl/frames/us-gaap/AccountsPayableCurrent/USD/CY2023Q1I.json", "output_file": "frame.json"})
```

**Important Notes:**
- No authentication is required -- credentials are not needed for this API.
- CIK format: `CIK` + 10-digit zero-padded on `data.sec.gov` (`CIK0000320193`),
  unpadded numeric on `www.sec.gov/Archives/edgar/data/` (`320193`), 10-digit
  zero-padded without `CIK` in EFTS `ciks=` (`0000320193`).
- On `www.sec.gov`, only `/files/company_tickers.json`,
  `/files/company_tickers_exchange.json`, and `/Archives/edgar/data/<cik>/...`
  are proxied; the rest of `www.sec.gov` (e.g. `/cgi-bin/browse-edgar`, `/ix`)
  is not proxied.
- On `efts.sec.gov`, only `/LATEST/search-index` is proxied.
- Frames period token format: `CY####`, `CY####Q#`, or `CY####Q#I` (`I` = instantaneous).
- SEC requires a descriptive `User-Agent` on every request; the server injects
  one automatically, so you do **not** set it.
- Developer reference: `https://www.sec.gov/search-filings/edgar-application-programming-interfaces`
