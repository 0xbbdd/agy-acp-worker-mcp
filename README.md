# agy-acp-worker-mcp

**MCP-to-ACP task-delegation bridge for Antigravity/agy, with Codex and Claude
Code workers behind one permission-controlled interface.**

`agy-acp-worker-mcp` is a local **MCP stdio server**. It lets an MCP host such
as Antigravity/`agy` create persistent or one-shot ACP worker sessions, send a
prompt, observe streaming tool activity, answer permission requests according
to a declared policy, and return a structured result.

The default worker can be either:

- **Codex** through `@agentclientprotocol/codex-acp`
- **Claude Code** through `@agentclientprotocol/claude-agent-acp`

The bridge speaks ACP v1 directly and has no Python runtime dependencies.

> This is an independent community project. It is not affiliated with or
> endorsed by Google, OpenAI, Anthropic, Zed, or the Antigravity team.

## Why this bridge

Many MCP integrations expose a single coding CLI, or treat ACP as an opaque
subprocess. This project focuses on the **delegation boundary**:

- one MCP surface for both Codex ACP and Claude Code ACP;
- persistent multi-turn sessions plus a one-shot `acp_run_task` tool;
- explicit permission policies rather than implicit shell approval;
- conservative defaults for modes, arbitrary commands, and config overrides;
- a fake ACP agent so CI exercises MCP -> ACP prompt -> permission round-trips
  without calling any model;
- a small, readable Python client that can be audited or embedded.

## Architecture

```text
Antigravity / agy / any MCP stdio host
   │
   │ MCP JSON-RPC 2.0 over stdio
   ▼
agy-acp-worker-mcp
   │
   │ ACP v1 JSON-RPC 2.0 over stdio
   ├──────────────► codex-acp       ─► Codex worker
   └──────────────► claude-agent-acp ─► Claude Code worker
```

The MCP host is the planner. The selected ACP adapter is the worker. The
bridge does not call model APIs itself and does not require MCP SDK packages.

## MCP tools

| Tool | Purpose |
|---|---|
| `acp_agent_info` | Query adapter identity, ACP protocol version, capabilities, and active sessions. Performs an ACP handshake, not a model prompt. |
| `acp_session_create` | Create a persistent ACP session pinned to a working directory. |
| `acp_session_prompt` | Send one prompt turn to a persistent session and return text, thoughts, tool calls, permission decisions, and stderr tail. |
| `acp_session_close` | Close a session and terminate its adapter process. |
| `acp_run_task` | One-shot delegation: create -> prompt -> close -> return a structured result. |

Only one prompt may be in flight per persistent session. A second concurrent
prompt for that session is rejected. MCP `notifications/cancelled` is forwarded
as ACP `session/cancel`.

## Installation

### Source checkout (recommended for development)

```bash
git clone git@github.com:0xbbdd/agy-acp-worker-mcp.git
cd agy-acp-worker-mcp

npm ci

python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
```

An editable install keeps the package next to `node_modules`, so both pinned
adapters are discovered automatically.

Run the MCP server directly:

```bash
agy-acp-worker-mcp
```

or:

```bash
PYTHONPATH=src python -m agy_acp_worker_mcp.mcp_server
```

### `uvx` / `pipx` / wheel install

The Python distribution contains the bridge only. The ACP adapters remain Node
packages and must be available separately.

```bash
# From a local checkout
uvx --from /absolute/path/to/agy-acp-worker-mcp agy-acp-worker-mcp

# Or from the private GitHub repository, when the adapters are already installed
uvx --from 'git+ssh://git@github.com/0xbbdd/agy-acp-worker-mcp.git' agy-acp-worker-mcp

# pipx equivalent
pipx install 'git+ssh://git@github.com/0xbbdd/agy-acp-worker-mcp.git'
```

Install the adapters globally:

```bash
npm install -g \
  @agentclientprotocol/codex-acp@2.13.0 \
  @agentclientprotocol/claude-agent-acp@0.117.0
```

Or point the bridge at an existing checkout:

```bash
export ACP_CODEX_CMD=/absolute/path/node_modules/.bin/codex-acp
export ACP_CLAUDE_CMD=/absolute/path/node_modules/.bin/claude-agent-acp
```

For a generic custom ACP agent, set `ACP_AGENT_CMD`.

> The distribution is locally buildable. It has **not** been uploaded to PyPI.
> `pipx` and `uvx` work with the local path or Git URL forms shown above.

## Register with Antigravity/agy

Merge this entry into `~/.gemini/config/mcp_config.json`; do not remove other
servers:

```json
{
  "mcpServers": {
    "agy-acp-worker-mcp": {
      "type": "stdio",
      "command": "/absolute/path/to/agy-acp-worker-mcp/.venv/bin/agy-acp-worker-mcp",
      "env": {
        "ACP_CODEX_CMD": "/absolute/path/to/agy-acp-worker-mcp/node_modules/.bin/codex-acp",
        "ACP_CLAUDE_CMD": "/absolute/path/to/agy-acp-worker-mcp/node_modules/.bin/claude-agent-acp",
        "AGY_ACP_WORKER_ALLOWED_ROOTS": "/absolute/path/to/isolated-worktrees"
      }
    }
  }
}
```

If using `PYTHONPATH=src` instead of an editable install:

```json
{
  "mcpServers": {
    "agy-acp-worker-mcp": {
      "type": "stdio",
      "command": "python3",
      "args": ["-m", "agy_acp_worker_mcp.mcp_server"],
      "env": {
        "PYTHONPATH": "/absolute/path/to/agy-acp-worker-mcp/src",
        "ACP_CODEX_CMD": "/absolute/path/to/agy-acp-worker-mcp/node_modules/.bin/codex-acp",
        "ACP_CLAUDE_CMD": "/absolute/path/to/agy-acp-worker-mcp/node_modules/.bin/claude-agent-acp"
      }
    }
  }
}
```

Restart `agy` or open a new session, then verify the MCP registration:

```bash
agy mcp list
```

The tools are loaded lazily. `acp_agent_info` verifies the adapter handshake
without asking the model to generate anything.

## Usage examples

### Codex one-shot task

```json
{
  "name": "acp_run_task",
  "arguments": {
    "agent": "codex",
    "cwd": "/home/me/worktrees/task-123",
    "prompt": "Inspect the failing test, make the smallest fix, and run the targeted test command. Report every changed file.",
    "permission_policy": "read_only",
    "timeout_s": 300
  }
}
```

### Claude Code one-shot task

```json
{
  "name": "acp_run_task",
  "arguments": {
    "agent": "claude",
    "cwd": "/home/me/worktrees/task-456",
    "prompt": "Review this patch for correctness and return findings only. Do not edit files.",
    "permission_policy": "read_only",
    "mode": "plan",
    "timeout_s": 300
  }
}
```

### Persistent session

```text
acp_session_create  -> session_id
acp_session_prompt  -> turn result
acp_session_prompt  -> follow-up turn
acp_session_close   -> process termination
```

## Permission policies

| Policy | Behavior |
|---|---|
| `read_only` (default) | Approves `read`, `search`, `fetch`, and `think`; rejects edits, commands, and unknown tool kinds. |
| `deny` | Rejects every permission request. |
| `auto_approve` | Approves every request. Disabled unless `AGY_ACP_WORKER_ALLOW_AUTO_APPROVE=1`. Use only in an isolated worktree, container, or VM. |

`read_only` is a policy decision based on the ACP adapter's tool metadata. It
is not a filesystem sandbox.

## Session modes

Conservative modes accepted by default:

- `default`
- `read-only` / `read_only`
- `plan`
- `dontAsk`

Potentially unsafe modes are rejected unless
`AGY_ACP_WORKER_ALLOW_UNSAFE_MODES=1`:

- Codex: `auto`, `full-access`
- Claude Code: `acceptEdits`, `bypassPermissions`

Prefer `read-only` or `plan` for review tasks. `acceptEdits` permits file edits;
`bypassPermissions` bypasses Claude Code's permission flow entirely.

## Security gates

| Variable | Default | Purpose |
|---|---|---|
| `AGY_ACP_WORKER_ALLOWED_ROOTS` | unset | Restrict `cwd` to one or more absolute roots, separated by the host path separator. |
| `AGY_ACP_WORKER_ALLOW_AGENT_CMD` | off | Allow per-call arbitrary `agent_cmd`. |
| `AGY_ACP_WORKER_ALLOW_CONFIG_OVERRIDES` | off | Allow raw adapter `-c key=value` overrides. |
| `AGY_ACP_WORKER_ALLOW_AUTO_APPROVE` | off | Allow `permission_policy=auto_approve`. |
| `AGY_ACP_WORKER_ALLOW_UNSAFE_MODES` | off | Allow non-conservative session modes. |
| `ACP_CODEX_CMD` | auto | Explicit Codex ACP command. |
| `ACP_CLAUDE_CMD` | auto | Explicit Claude Code ACP command. |
| `ACP_AGENT_CMD` | auto | Generic adapter when no selector is supplied. |
| `ACP_AGENT_ARGS` | empty | Extra operator-controlled adapter arguments. |

See [SECURITY.md](SECURITY.md) for the trust model and limitations. In short:
the bridge is local, but the worker inherits your files, network, CLI
credentials, and environment. Use a disposable worktree or stronger isolation
for untrusted repositories.

## Testing

All default tests are offline and never call a model:

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
python smoke_test.py --fake
```

The fake-agent smoke test covers:

```text
MCP initialize
  -> tools/list
  -> ACP initialize
  -> session/new
  -> session/prompt
  -> session/request_permission
  -> permission denial
  -> session/close
```

Manual live checks (real credits/API usage; never run in CI):

```bash
python smoke_test.py --live --agent codex
python smoke_test.py --live --agent claude
```

Build the Python distribution:

```bash
python -m build
```

CI runs Python 3.10/3.12/3.13, `npm ci`, unit tests, the fake-agent smoke test,
a critical-only npm audit, and a wheel build. CI contains no model credentials
and never uses `--live`.

## Compatibility

Validated in this release line:

| Component | Version |
|---|---|
| Antigravity/agy MCP host | 1.5.28 |
| `@agentclientprotocol/codex-acp` | 2.13.0 |
| `@agentclientprotocol/claude-agent-acp` | 0.117.0 |
| ACP | v1 |
| Python | 3.10+ |
| Node.js | 22+ |
| MCP protocol | 2024-11-05, 2025-03-26, 2025-06-18 |

## Known limitations

- The project is a policy layer, not an OS-level sandbox.
- `AGY_ACP_WORKER_ALLOWED_ROOTS` constrains the session `cwd`, not every path a
  worker may access.
- `read_only` relies on accurate tool-kind metadata from the adapter.
- Provider authentication and model access are delegated to the selected
  adapter.
- ACP adapters are third-party npm dependencies. Re-run `npm audit` for the
  current lockfile before every release. Blind
  `npm audit fix --force` is intentionally avoided; reassess each adapter update explicitly.
- Windows is not validated.
- No PyPI release has been published.

## License

Apache License 2.0. See [LICENSE](LICENSE).
