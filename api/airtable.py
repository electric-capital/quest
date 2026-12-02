"""Airtable API instructions for the system prompt.

Airtable read operations are handled via the ``authed_get`` tool, which
makes authenticated GET requests directly to the Airtable API at
``https://api.airtable.com/v0/...``.
"""

AIRTABLE_API_BASE = "https://api.airtable.com/v0"


# ---------------------------------------------------------------------------
# Instruction text for the Airtable API
# ---------------------------------------------------------------------------

def get_instructions(base_url: str) -> str:
    """Airtable API documentation section (accessed via authed_get)."""
    return f"""## Airtable API (via authed_get)

Access the Airtable API using `authed_get` with the full Airtable API URL. Authentication is handled automatically using the user's Personal Access Token (PAT). All access is read-only (GET).

**Base URL:** `{AIRTABLE_API_BASE}`

### Core Data & Metadata Paths

| Path | Description |
|------|-------------|
| `/v0/meta/whoami` | Get authenticated user ID, email (if scoped), and token scopes |
| `/v0/meta/bases` | List all accessible bases |
| `/v0/meta/bases/{{baseId}}` | Get base collaborators and metadata |
| `/v0/meta/bases/{{baseId}}/tables` | Get base schema (tables, fields, and views) |
| `/v0/{{baseId}}/{{tableIdOrName}}` | List records from a table |
| `/v0/{{baseId}}/{{tableIdOrName}}/{{recordId}}` | Get a single record |
| `/v0/{{baseId}}/{{tableIdOrName}}/{{recordId}}/comments` | List comments on a record |
| `/v0/bases/{{baseId}}/webhooks` | List webhooks configured on a base |
| `/v0/bases/{{baseId}}/webhooks/{{webhookId}}/payloads` | List webhook change payloads (`cursor`, `limit`) |

### Enterprise Management & Governance Paths (Enterprise Scale + Admin PAT)

Require an Enterprise Scale plan and an Enterprise Admin PAT with the corresponding scopes (e.g., `enterprise.account:read`, `enterprise.user:read`, `enterprise.groups:read`, `enterprise.auditLogs:read`, `workspacesAndBases:read`). Call `/v0/meta/whoami` first if you need to check which scopes the connected token carries.

| Path | Description |
|------|-------------|
| `/v0/meta/bases/{{baseId}}/views` | List views in a base |
| `/v0/meta/bases/{{baseId}}/views/{{viewId}}` | Get view metadata (visible fields, filters, etc.) |
| `/v0/meta/bases/{{baseId}}/shares` | List share links configured on a base |
| `/v0/meta/bases/{{baseId}}/blockInstallations` | List extensions/blocks installed on a base |
| `/v0/meta/workspaces/{{workspaceId}}` | Get workspace collaborators, invite links, and restrictions |
| `/v0/meta/groups/{{userGroupId}}` | Get user group details, members, and collaborations |
| `/v0/meta/enterpriseAccounts/{{enterpriseAccountId}}` | Get enterprise account info (`include%5B%5D=aggregated`, `include%5B%5D=descendants`) |
| `/v0/meta/enterpriseAccounts/{{enterpriseAccountId}}/users` | Look up enterprise users (`id%5B%5D=...`, `email%5B%5D=...`, `include=collaborations`) |
| `/v0/meta/enterpriseAccounts/{{enterpriseAccountId}}/users/{{userId}}` | Get a single enterprise user (`include=collaborations`) |
| `/v0/meta/enterpriseAccounts/{{enterpriseAccountId}}/auditLogEvents` | List enterprise audit log events (`startTime`, `endTime`, `next`, `previous`, `pageSize`, `sortOrder`, `eventType`, `actorId`, `modelId`) |
| `/v0/meta/enterpriseAccounts/{{enterpriseAccountId}}/auditLogs` | List asynchronous audit log export requests |
| `/v0/meta/enterpriseAccounts/{{enterpriseAccountId}}/auditLogs/{{taskId}}` | Get a single audit log export request |
| `/v0/meta/enterpriseAccounts/{{enterpriseAccountId}}/changeEvents` | List enterprise DLP change events |
| `/v0/meta/enterpriseAccounts/{{enterpriseAccountId}}/exports` | List eDiscovery exports |
| `/v0/meta/enterpriseAccounts/{{enterpriseAccountId}}/exports/{{exportId}}` | Get an eDiscovery export |
| `/v0/meta/enterpriseAccounts/{{enterpriseAccountId}}/packages` | List enterprise packages |
| `/v0/meta/enterpriseAccounts/{{enterpriseAccountId}}/personalAccessTokens` | List enterprise PAT metadata (no token secrets) |
| `/v0/meta/enterpriseAccounts/{{enterpriseAccountId}}/oauthIntegrations` | List enterprise OAuth integrations |
| `/v0/meta/enterpriseAccounts/{{enterpriseAccountId}}/descendants` | List descendant enterprise accounts |
| `/v0/meta/enterpriseAccounts/{{enterpriseAccountId}}/workspaceAiAllowlist` | Get workspace AI allowlist configuration |

**List Records Parameters:**
- `view`: View ID or name to filter records
- `fields%5B%5D`: Field names to return (repeat for multiple fields, e.g., `fields%5B%5D=Name&fields%5B%5D=Status`). Note: Airtable uses `fields[]` array syntax, not comma-separated. URL-encode the brackets as `%5B%5D` for reliability.
- `filterByFormula`: Airtable formula to filter records (e.g., `{{{{Status}}}}='Active'`)
- `maxRecords`: Maximum total records to return
- `pageSize`: Records per page (max 100, default 100)
- `sort%5B0%5D%5Bfield%5D`: Sort field name (e.g., `sort%5B0%5D%5Bfield%5D=Name&sort%5B0%5D%5Bdirection%5D=asc`)
- `offset`: Pagination offset from previous response
- `cellFormat`: 'json' (default) or 'string'
- `timeZone`: IANA time zone string (e.g., 'America/Los_Angeles')
- `userLocale`: User locale string (e.g., 'en-us')

**List Comments Parameters:**
- `pageSize`: Comments per page (max 100)
- `offset`: Pagination offset from previous response

**Example tool calls:**

```
# Check token identity and granted scopes
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/meta/whoami"}})

# List all bases
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/meta/bases"}})

# Get base schema (tables and fields)
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/meta/bases/appXXXXXXXXXXXXXX/tables"}})

# Get base collaborators and share links
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/meta/bases/appXXXXXXXXXXXXXX"}})
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/meta/bases/appXXXXXXXXXXXXXX/shares"}})

# List all records from a table
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/appXXXXXXXXXXXXXX/tblYYYYYYYYYYYYYY"}})

# List records with specific fields (use fields%5B%5D= for each field)
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/appXXXXXXXXXXXXXX/tblYYYYYYYYYYYYYY?fields%5B%5D=Name&fields%5B%5D=Status"}})

# List records with filtering
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/appXXXXXXXXXXXXXX/Table%201?filterByFormula={{{{Status}}}}%3D'Active'"}})

# List records from a specific view
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/appXXXXXXXXXXXXXX/Table%201?view=Grid%20view"}})

# List records with sorting
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/appXXXXXXXXXXXXXX/tblYYYYYYYYYYYYYY?sort%5B0%5D%5Bfield%5D=Name&sort%5B0%5D%5Bdirection%5D=asc"}})

# Pagination (use offset from previous response)
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/appXXXXXXXXXXXXXX/tblYYYYYYYYYYYYYY?pageSize=50&offset=itrXXXXXXXXXXXXXX"}})

# Get a single record and its comments
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/appXXXXXXXXXXXXXX/tblYYYYYYYYYYYYYY/recZZZZZZZZZZZZZZ"}})
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/appXXXXXXXXXXXXXX/tblYYYYYYYYYYYYYY/recZZZZZZZZZZZZZZ/comments"}})

# List webhooks on a base
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/bases/appXXXXXXXXXXXXXX/webhooks"}})

# Enterprise: get account info, look up a user, inspect workspace & audit logs
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/meta/enterpriseAccounts/entXXXXXXXXXXXXXX?include%5B%5D=aggregated"}})
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/meta/enterpriseAccounts/entXXXXXXXXXXXXXX/users?email%5B%5D=alice@example.com&include=collaborations"}})
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/meta/workspaces/wspXXXXXXXXXXXXXX"}})
tool_call(tool_name="authed_get", arguments={{"url": "{AIRTABLE_API_BASE}/meta/enterpriseAccounts/entXXXXXXXXXXXXXX/auditLogEvents?pageSize=50"}})
```

**Important Notes:**
- ID prefixes: bases `app`, tables `tbl` (or URL-encoded table name), records `rec`, views `viw`, workspaces `wsp`, enterprise accounts `ent`, users `usr`, user groups `ugp`, webhooks `ach`
- Rate limit: 5 requests per second, per base
- Maximum page size: 100 records
- Use `offset` (or `next`/`cursor` on enterprise/webhook endpoints) from response for pagination
- Airtable formula syntax: https://support.airtable.com/docs/formula-field-reference
- Table names with spaces must be URL-encoded (e.g., 'My Table' becomes 'My%20Table')
- Array query params use bracket syntax URL-encoded as `%5B%5D` (e.g., `fields%5B%5D=Name`, `email%5B%5D=a@b.com`, `include%5B%5D=aggregated`)
- Sort uses indexed array syntax: `sort%5B0%5D%5Bfield%5D=Name&sort%5B0%5D%5Bdirection%5D=asc`
- All parameter names use Airtable's native camelCase: `filterByFormula`, `maxRecords`, `pageSize`, `cellFormat`, `timeZone`, `userLocale`
- Personal Access Tokens require specific scopes -- if an endpoint returns 403, call `/v0/meta/whoami` to inspect the token's scopes"""
