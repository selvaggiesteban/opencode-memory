# MCP server reference

`scripts/mcp_server.py` exposes the memory over the **Model Context Protocol**, using JSON-RPC 2.0 on `stdio`, one message per line. Logs go to `stderr` so they never contaminate the protocol channel.

- Protocol version: `2024-11-05`.
- The server is **read-only** for memory content: the only table it ever writes is `mcp_audit`.
- Every tool requires `workspace`; filtering happens in SQL.
- Every call is audited with a **hash** of the query, never with its text.
- Results are capped at 50 items per call.

## Run

```bash
python scripts/mcp_server.py --db data/memory.db
```

`--db` defaults to `data/memory.db`; the `OCMEM_DB` environment variable is also honored.

## Client configuration

Any MCP client that supports `stdio` servers can use it. Generic configuration:

```json
{
  "mcpServers": {
    "ocmem": {
      "command": "python",
      "args": ["C:/path/to/repo/scripts/mcp_server.py", "--db", "C:/path/to/repo/data/memory.db"]
    }
  }
}
```

On Linux or macOS, use the equivalent POSIX paths. No network port is opened: the server talks to the client over standard input/output only.

## Tools

### `memory_search`

Searches within **one** workspace and returns citations.

| Argument | Type | Required | Notes |
|---|---|---|---|
| `workspace` | string | yes | Tenant to search |
| `query` | string | yes | Free-text query |
| `kind` | string | no | `message`, `part`, `session` or `insight` |
| `limit` | integer | no | 1–50 |

Returns `session_id`, `message_id` and the source quote for each hit.

### `memory_session`

Returns metadata and insights for one session.

| Argument | Type | Required | Notes |
|---|---|---|---|
| `workspace` | string | yes | Tenant |
| `session_id` | string | yes | Session identifier |
| `include_messages` | boolean | no | Defaults to `false` |
| `limit` | integer | no | 1–50 |

### `memory_related`

Returns sessions related to a given one through shared entities, files, forks or temporal proximity.

| Argument | Type | Required | Notes |
|---|---|---|---|
| `workspace` | string | yes | Tenant |
| `session_id` | string | yes | Anchor session |
| `limit` | integer | no | 1–50 |

### `memory_pending`

Lists detected pending work and open tasks for the workspace.

| Argument | Type | Required | Notes |
|---|---|---|---|
| `workspace` | string | yes | Tenant |
| `limit` | integer | no | 1–50 |

### `memory_stats`

Returns workspace metrics: session counts, message counts, token totals and enrichment coverage.

| Argument | Type | Required | Notes |
|---|---|---|---|
| `workspace` | string | yes | Tenant |

## Isolation guarantees

- There is no "all workspaces" mode: a query without a valid `workspace` is rejected.
- Quarantined sessions (`revision`) are excluded from results.
- Cross-tenant references are never followed.
- The audit log records hashes only, so using the server does not itself create a new sensitive transcript.

## Failure modes

| Condition | Behavior |
|---|---|
| Missing database | Startup fails with an explicit error |
| Missing `workspace` argument | The call is rejected |
| Unknown `kind` | Rejected by schema validation |
| Empty result set | An empty list is returned, not an error |
