### EDGAR Full-Text Search (`https://efts.sec.gov/LATEST/search-index`)

EDGAR full-text search (EFTS) is enabled on this server. Search across the full
text of SEC filings (back to 2001) via `authed_get` with GET query parameters
(only `/LATEST/search-index` is proxied on `efts.sec.gov`):

| Parameter | Description |
|-----------|-------------|
| `q` | Search query: keywords, exact phrases in quotes (`"tender offer"`), Boolean operators (`AND`, `OR`, `NOT`). |
| `forms` | Optional comma-separated form types (e.g. `SC 13G,SC 13G/A`, `10-K,10-Q`, `SC TO-T`, `8-K`). |
| `dateRange` | `all`, or `custom` paired with `startdt=YYYY-MM-DD` and `enddt=YYYY-MM-DD`. |
| `ciks` | Optional comma-separated 10-digit zero-padded CIKs without `CIK` prefix (e.g. `0000320193`). |
| `from` | Pagination offset (`0`, `100`, `200`, ...; deep pagination caps around 10,000 hits -- narrow `dateRange` if needed). |

EFTS returns Elasticsearch JSON (`hits.total.value`, `hits.hits[]`). Each hit
has `_source` (`adsh`, `ciks`, `form`, `file_date`, `period_ending`,
`display_names`, ...) and `_id` formatted as `<adsh>:<filename>`. To fetch the
exact matching document from the archive:
`https://www.sec.gov/Archives/edgar/data/<int(ciks[0])>/<adsh without dashes>/<filename after ':'>`.
EFTS responses typically exceed the ~3 KB inline size gate, so pass `output_file`.

```
# Full-text search across EDGAR filings (EFTS)
tool_call(tool_name="authed_get", arguments={"url": "https://efts.sec.gov/LATEST/search-index?q=%22tender+offer%22&forms=SC+TO-T,SC+13G&dateRange=custom&startdt=2025-01-01&enddt=2025-12-31", "output_file": "efts_results.json"})
```
