# Writable ledger MCP (`memory_tool.ledger_mcp`)

A local **stdio MCP** server over the writable ledger. This is the client-facing
surface for replacing Nowledge: it exposes the tools a memory MCP is expected to
have, and every write goes through the same admission/transaction path as
`mem add` (no side door, no profile-database mixing).

## Tools

| Tool | Kind | Notes |
| --- | --- | --- |
| `memory_search` | read | **Lexical only** (trigram + CJK bigrams). Strong on IDs/paths/versions/short CJK; weak on paraphrases. Not semantic until B2 is green. |
| `memory_list` | read | track / state / project / limit (≤200). |
| `memory_get` | read | Full revisions + events for one unit id. |
| `memory_status` | read | Counts by track/state and the bound DB path. |
| `memory_add` | write | Admission applies: same-slot collision may return `outranked`/`escalate`; sensitive shapes are blocked. |
| `memory_replace` | write | Appends a revision to an active unit; archived/deprecated refuse. |
| `memory_archive` | write | Reversible only through the CLI (`mem restore`). |

The server pins one database at startup (`--db`, else `MEMORY_SERVICE_DB`, else
`~/.local/share/los-memory/service.sqlite3`) and **never creates it**; a missing
ledger exits 2 instead of fabricating an empty one.

## Installed (Codex, 2026-12-05)

- `~/.codex/config.toml` now has `[mcp_servers.los-memory-ledger]` (backup:
  `~/.codex/config.toml.bak-ledger-mcp-20261205`); only that block was added.
- `[mcp_servers.nowledge-mem]` is **still present**. This is deliberate dual-track:
  keep it until a real Codex session uses the ledger tools successfully, then remove it.
- Direct handshake verified with the exact configured command: `initialize` returns
  `serverInfo.name == "los-memory-ledger"`, `tools/list` returns the seven tools.
- Codex CLI itself currently fails to load `config.toml` on an unrelated
  `model_providers.magpie` auth conflict; that is not caused by this block and is not
  touched here. The MCP config is parsed (`tomllib`) and the server is handshaken.

## Client config

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.los-memory-ledger]
command = "python3"
args = ["-m", "memory_tool.ledger_mcp", "--db", "/Users/echerlos/.local/share/los-memory/service.sqlite3"]
cwd = "/Users/echerlos/syncfolder/project/los-memory"
```

Claude (`.mcp.json` / project MCP config):

```json
{
  "mcpServers": {
    "los-memory-ledger": {
      "command": "python3",
      "args": ["-m", "memory_tool.ledger_mcp", "--db", "/Users/echerlos/.local/share/los-memory/service.sqlite3"],
      "cwd": "/Users/echerlos/syncfolder/project/los-memory"
    }
  }
}
```

It is a **local stdio** server: no network port, no auth, and access is the
process user's file permissions. Run it as the same user that owns the ledger.

## Verification

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  | python3 -m memory_tool.ledger_mcp --db ~/.local/share/los-memory/service.sqlite3
```

The reply must be one JSON line with `serverInfo.name == "los-memory-ledger"`.
