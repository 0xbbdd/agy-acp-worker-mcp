# Security Policy

## Supported versions

Security fixes are applied to the latest `0.1.x` release line.

## Reporting a vulnerability

Please use GitHub's **private vulnerability reporting / Security Advisory**
feature for `0xbbdd/agy-acp-worker-mcp`. Do not open a public issue containing
credentials, private repository contents, or a working exploit.

Include the affected version, MCP host, selected ACP adapter, reproduction
steps, and the smallest relevant log excerpt. Redact API keys, OAuth tokens,
session identifiers, and repository contents.

## Trust model

`agy-acp-worker-mcp` is a local stdio MCP server. It does not open a network
listener. It does, however, spawn an external ACP worker process that inherits
the MCP server's environment and can usually access the same files, network,
credentials, and tools as the user running the bridge.

The bridge is therefore a **delegation and policy layer, not an OS sandbox**.
Repository instructions, prompts, model output, and tool descriptions must be
treated as untrusted input. Use an isolated worktree, container, VM, or
dedicated Unix account when running an untrusted task.

The default configuration is intentionally conservative, but it cannot make an
untrusted worker safe on its own.

## Default security boundaries

- `permission_policy` defaults to `read_only`: ACP read/search/fetch/think
  permission requests may be approved; edit, execute, and unknown tool kinds
  are rejected.
- `agent_cmd` is disabled unless `AGY_ACP_WORKER_ALLOW_AGENT_CMD=1`.
- `config_overrides` is disabled unless
  `AGY_ACP_WORKER_ALLOW_CONFIG_OVERRIDES=1`.
- `permission_policy=auto_approve` is disabled unless
  `AGY_ACP_WORKER_ALLOW_AUTO_APPROVE=1`.
- Potentially unsafe ACP session modes, including Codex `auto` /
  `full-access` and Claude Code `acceptEdits` / `bypassPermissions`, are
  disabled unless `AGY_ACP_WORKER_ALLOW_UNSAFE_MODES=1`.
- `cwd` may be restricted with `AGY_ACP_WORKER_ALLOWED_ROOTS`, using the host
  path separator (normally `:` on Linux/macOS).
- One prompt may be in flight per persistent session. A second concurrent
  prompt is rejected. `notifications/cancelled` is forwarded as ACP
  `session/cancel`.

These controls reduce accidental approval and command injection risks. They do
not restrict what a worker can do once a requested operation is approved.

## Environment gates

| Variable | Default | Effect |
|---|---|---|
| `AGY_ACP_WORKER_ALLOWED_ROOTS` | unset | Restricts task/session `cwd` to one or more absolute roots. |
| `AGY_ACP_WORKER_ALLOW_AGENT_CMD` | off | Allows a per-call arbitrary ACP agent command. |
| `AGY_ACP_WORKER_ALLOW_CONFIG_OVERRIDES` | off | Allows raw adapter `-c key=value` arguments. |
| `AGY_ACP_WORKER_ALLOW_AUTO_APPROVE` | off | Allows `permission_policy=auto_approve`. |
| `AGY_ACP_WORKER_ALLOW_UNSAFE_MODES` | off | Allows non-conservative ACP session modes. |
| `ACP_CODEX_CMD` | auto | Explicit Codex ACP adapter command. |
| `ACP_CLAUDE_CMD` | auto | Explicit Claude Code ACP adapter command. |
| `ACP_AGENT_CMD` | auto | Generic adapter command when no `agent` selector is given. |
| `ACP_AGENT_ARGS` | empty | Extra operator-controlled adapter arguments. |

`ACP_*` adapter variables are deployment configuration. They are not a
security boundary against a malicious local operator.

## Sensitive data

ACP adapters may use API keys, OAuth state, CLI configuration, and repository
credentials from the inherited environment or home directory. The bridge does
not log them intentionally, but adapter stderr is returned in a bounded
`stderr_tail` field on each successful turn. Review logs before sharing them.

Do not run this bridge with credentials broader than the task requires.

## Known limitations

- `AGY_ACP_WORKER_ALLOWED_ROOTS` constrains the session working directory; it
  does not prevent a worker from following absolute paths or using a shell.
- `read_only` depends on correct ACP tool-kind metadata supplied by the worker
  adapter. Unknown kinds are denied.
- ACP adapters and their transitive npm dependencies are third-party code.
  Review the lockfile and run `npm audit` when updating pins.
- Windows has not been validated.
