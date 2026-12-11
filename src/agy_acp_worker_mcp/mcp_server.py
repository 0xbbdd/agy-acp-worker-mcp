#!/usr/bin/env python3
"""MCP stdio server that delegates tasks to ACP worker agents.

The server is designed for Antigravity/agy as the MCP host, but works with any
MCP client that supports stdio transport.  It exposes persistent ACP sessions
and a one-shot delegation tool.  Backends are the Agent Client Protocol
project's ``codex-acp`` and ``claude-agent-acp`` adapters by default; another
ACP agent can be selected with ``ACP_AGENT_CMD`` or an explicitly enabled
``agent_cmd`` override.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import traceback
from dataclasses import dataclass, field
from typing import Any

from .acp_client import ACPConnection, ACPError, resolve_agent_command


MCP_SERVER_NAME = "agy-acp-worker-mcp"
MCP_SERVER_VERSION = "0.1.0"
SUPPORTED_MCP_PROTOCOL = "2024-11-05"
SUPPORTED_MCP_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18"}

AGENT_ENUM = ["codex", "claude"]

# Conservative modes that do not grant blanket edit/command approval. Claude
# Code's ``acceptEdits``/``bypassPermissions`` and Codex's ``auto``/
# ``full-access`` modes are deliberately excluded.
SAFE_SESSION_MODES = {"default", "read-only", "read_only", "plan", "dontAsk"}


def _log(msg: str) -> None:
    sys.stderr.write(f"[mcp_server] {msg}\n")
    sys.stderr.flush()


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _validate_allowed_roots(cwd: str) -> str:
    """Resolve cwd and enforce AGY_ACP_WORKER_ALLOWED_ROOTS when configured."""
    abs_cwd = os.path.realpath(os.path.abspath(os.path.expanduser(cwd)))
    if not os.path.isdir(abs_cwd):
        raise ValueError(f"cwd does not exist or is not a directory: {abs_cwd}")

    raw_roots = os.environ.get("AGY_ACP_WORKER_ALLOWED_ROOTS", "").strip()
    if raw_roots:
        roots = [
            os.path.realpath(os.path.abspath(os.path.expanduser(p)))
            for p in raw_roots.split(os.pathsep)
            if p.strip()
        ]
        allowed = any(
            abs_cwd == root or abs_cwd.startswith(root.rstrip(os.sep) + os.sep)
            for root in roots
        )
        if not allowed:
            raise ValueError(
                "cwd is outside AGY_ACP_WORKER_ALLOWED_ROOTS; "
                f"got {abs_cwd!r}, allowed roots are {roots!r}"
            )
    return abs_cwd


def _validate_options(arguments: dict[str, Any], *, needs_cwd: bool = False) -> None:
    """Reject dangerous options unless the operator explicitly opted in."""
    if arguments.get("agent_cmd") and not _env_flag("AGY_ACP_WORKER_ALLOW_AGENT_CMD"):
        raise ValueError(
            "agent_cmd override is disabled. Set "
            "AGY_ACP_WORKER_ALLOW_AGENT_CMD=1 in the MCP server environment "
            "to allow arbitrary ACP agent commands."
        )
    if arguments.get("config_overrides") and not _env_flag(
        "AGY_ACP_WORKER_ALLOW_CONFIG_OVERRIDES"
    ):
        raise ValueError(
            "config_overrides is disabled. Set "
            "AGY_ACP_WORKER_ALLOW_CONFIG_OVERRIDES=1 to allow raw "
            "codex-acp '-c key=value' overrides."
        )

    policy = arguments.get("permission_policy")
    if policy is not None and policy not in {"read_only", "auto_approve", "deny"}:
        raise ValueError(
            f"Unsupported permission_policy {policy!r}; expected read_only, "
            "auto_approve, or deny"
        )
    if policy == "auto_approve" and not _env_flag(
        "AGY_ACP_WORKER_ALLOW_AUTO_APPROVE"
    ):
        raise ValueError(
            "permission_policy=auto_approve is disabled. Set "
            "AGY_ACP_WORKER_ALLOW_AUTO_APPROVE=1 only for isolated "
            "worktrees/sandboxes."
        )

    mode = arguments.get("mode")
    if mode is not None:
        if not isinstance(mode, str) or not mode.strip():
            raise ValueError("mode must be a non-empty ACP modeId string")
        if mode not in SAFE_SESSION_MODES and not _env_flag(
            "AGY_ACP_WORKER_ALLOW_UNSAFE_MODES"
        ):
            raise ValueError(
                f"ACP mode {mode!r} is potentially unsafe and is disabled. "
                "Use default, read-only, or plan; set "
                "AGY_ACP_WORKER_ALLOW_UNSAFE_MODES=1 only in an isolated "
                "worktree/sandbox to allow acceptEdits, bypassPermissions, "
                "auto, or full-access modes."
            )

    if needs_cwd:
        if not arguments.get("cwd"):
            raise ValueError("cwd is required")
        _validate_allowed_roots(str(arguments["cwd"]))


TOOLS: list[dict[str, Any]] = [
    {
        "name": "acp_agent_info",
        "description": (
            "Query the selected ACP agent's identity, protocol version, "
            "capabilities, and currently open worker sessions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "enum": AGENT_ENUM,
                    "description": "Backend adapter: codex (default) or claude.",
                },
                "agent_cmd": {
                    "type": "string",
                    "description": (
                        "Optional custom ACP agent command. Disabled unless "
                        "AGY_ACP_WORKER_ALLOW_AGENT_CMD=1."
                    ),
                },
            },
        },
    },
    {
        "name": "acp_session_create",
        "description": (
            "Start a persistent ACP worker session pinned to a working "
            "directory. Use this for multi-turn delegation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {
                    "type": "string",
                    "description": "Absolute working directory for the ACP worker.",
                },
                "agent": {
                    "type": "string",
                    "enum": AGENT_ENUM,
                    "description": "Backend adapter: codex (default) or claude.",
                },
                "agent_cmd": {
                    "type": "string",
                    "description": (
                        "Optional custom ACP agent command. Disabled unless "
                        "AGY_ACP_WORKER_ALLOW_AGENT_CMD=1."
                    ),
                },
                "mode": {
                    "type": "string",
                    "description": (
                        "Optional ACP session modeId. Safe defaults: default, "
                        "read-only, plan, dontAsk. Unsafe modes require "
                        "AGY_ACP_WORKER_ALLOW_UNSAFE_MODES=1."
                    ),
                },
                "config_overrides": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional '-c key=value' adapter overrides. Disabled unless "
                        "AGY_ACP_WORKER_ALLOW_CONFIG_OVERRIDES=1."
                    ),
                },
            },
            "required": ["cwd"],
        },
    },
    {
        "name": "acp_session_prompt",
        "description": (
            "Send a prompt turn to an existing persistent ACP session and "
            "return the final text, tool trace, and permission decisions. "
            "Only one prompt may be in flight per session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session ID returned by acp_session_create.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Self-contained subtask brief or follow-up instruction.",
                },
                "permission_policy": {
                    "type": "string",
                    "enum": ["read_only", "auto_approve", "deny"],
                    "default": "read_only",
                    "description": (
                        "How to answer ACP session/request_permission prompts. "
                        "auto_approve requires AGY_ACP_WORKER_ALLOW_AUTO_APPROVE=1."
                    ),
                },
                "timeout_s": {
                    "type": "number",
                    "default": 300,
                    "description": "Maximum seconds to wait for the turn to complete.",
                },
            },
            "required": ["session_id", "prompt"],
        },
    },
    {
        "name": "acp_session_close",
        "description": "Close an existing ACP worker session and terminate its backing process.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session ID to close.",
                }
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "acp_run_task",
        "description": (
            "One-shot Planner->Worker delegation: create an isolated ACP "
            "session in cwd, execute the prompt, close the session, and return "
            "the structured result."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {
                    "type": "string",
                    "description": "Absolute working directory (e.g. an isolated git worktree).",
                },
                "prompt": {
                    "type": "string",
                    "description": "Self-contained task brief (files, constraints, verification command).",
                },
                "agent": {
                    "type": "string",
                    "enum": AGENT_ENUM,
                    "description": "Backend adapter: codex (default) or claude.",
                },
                "agent_cmd": {
                    "type": "string",
                    "description": (
                        "Optional custom ACP agent command. Disabled unless "
                        "AGY_ACP_WORKER_ALLOW_AGENT_CMD=1."
                    ),
                },
                "permission_policy": {
                    "type": "string",
                    "enum": ["read_only", "auto_approve", "deny"],
                    "default": "read_only",
                    "description": (
                        "Permission policy for ACP tool approval requests. "
                        "auto_approve requires AGY_ACP_WORKER_ALLOW_AUTO_APPROVE=1."
                    ),
                },
                "mode": {
                    "type": "string",
                    "description": (
                        "Optional ACP session modeId. Safe defaults: default, "
                        "read-only, plan, dontAsk. Unsafe modes require "
                        "AGY_ACP_WORKER_ALLOW_UNSAFE_MODES=1."
                    ),
                },
                "config_overrides": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional '-c key=value' adapter overrides. Disabled unless "
                        "AGY_ACP_WORKER_ALLOW_CONFIG_OVERRIDES=1."
                    ),
                },
                "timeout_s": {
                    "type": "number",
                    "default": 300,
                    "description": "Maximum seconds to wait for task completion.",
                },
            },
            "required": ["cwd", "prompt"],
        },
    },
]


@dataclass
class ManagedSession:
    session_id: str
    conn: ACPConnection
    cwd: str
    mode: str | None
    available_modes: list[dict[str, Any]]
    agent: str | None
    prompt_lock: threading.Lock = field(default_factory=threading.Lock)


class MCPACPBridgeServer:
    def __init__(self) -> None:
        self.sessions: dict[str, ManagedSession] = {}
        self._sessions_lock = threading.Lock()
        self._inflight: dict[Any, str] = {}
        self._inflight_lock = threading.Lock()

    def _register_inflight(self, request_id: Any, session_id: str) -> None:
        if request_id is None:
            return
        with self._inflight_lock:
            self._inflight[request_id] = session_id

    def _unregister_inflight(self, request_id: Any) -> None:
        if request_id is None:
            return
        with self._inflight_lock:
            self._inflight.pop(request_id, None)

    def cancel_request(self, request_id: Any) -> bool:
        """Forward an MCP notifications/cancelled to the matching ACP session."""
        with self._inflight_lock:
            session_id = self._inflight.pop(request_id, None)
        if not session_id:
            return False
        with self._sessions_lock:
            ms = self.sessions.get(session_id)
        if ms is None:
            return False
        try:
            ms.conn.notify("session/cancel", {"sessionId": session_id})
            return True
        except ACPError as exc:
            _log(f"Failed to cancel session {session_id}: {exc}")
            return False

    def _create_session(
        self,
        cwd: str,
        agent_cmd: str | None = None,
        mode: str | None = None,
        config_overrides: list[str] | None = None,
        agent: str | None = None,
    ) -> ManagedSession:
        abs_cwd = _validate_allowed_roots(cwd)
        argv = resolve_agent_command(
            agent_cmd=agent_cmd,
            config_overrides=config_overrides,
            agent=agent,
        )
        conn = ACPConnection(argv=argv, cwd=abs_cwd)
        try:
            conn.initialize()
            new_res = conn.session_new(cwd=abs_cwd)
            sid = str(new_res["sessionId"])
            modes_info = new_res.get("modes") or {}
            available_modes = modes_info.get("availableModes") or []
            current_mode = modes_info.get("currentModeId")
            if mode and mode != current_mode:
                offered = {
                    str(m.get("id"))
                    for m in available_modes
                    if isinstance(m, dict) and m.get("id") is not None
                }
                if offered and mode not in offered:
                    raise ValueError(
                        f"ACP agent does not offer mode {mode!r}; "
                        f"available modes: {sorted(offered)}"
                    )
                conn.session_set_mode(sid, mode)
                current_mode = mode
            ms = ManagedSession(
                session_id=sid,
                conn=conn,
                cwd=abs_cwd,
                mode=current_mode,
                available_modes=available_modes,
                agent=agent,
            )
            with self._sessions_lock:
                self.sessions[sid] = ms
            return ms
        except Exception:
            conn.close()
            raise

    def _close_session(self, session_id: str) -> bool:
        with self._sessions_lock:
            ms = self.sessions.pop(session_id, None)
        if ms is None:
            return False
        ms.conn.session_close(session_id)
        ms.conn.close()
        return True

    def _get_session(self, session_id: str) -> ManagedSession:
        with self._sessions_lock:
            ms = self.sessions.get(session_id)
        if ms is None:
            raise ValueError(f"Unknown session_id: {session_id}")
        return ms

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        request_id: Any = None,
    ) -> dict[str, Any]:
        if name == "acp_agent_info":
            _validate_options(arguments)
            argv = resolve_agent_command(
                agent_cmd=arguments.get("agent_cmd"),
                agent=arguments.get("agent"),
            )
            conn = ACPConnection(argv=argv)
            try:
                init_res = conn.initialize()
            finally:
                conn.close()
            with self._sessions_lock:
                active_sessions = [
                    {
                        "session_id": s.session_id,
                        "cwd": s.cwd,
                        "mode": s.mode,
                        "agent": s.agent,
                    }
                    for s in list(self.sessions.values())
                ]
            return {
                "agent": arguments.get("agent"),
                "argv": argv,
                "protocolVersion": init_res.get("protocolVersion"),
                "agentInfo": init_res.get("agentInfo"),
                "agentCapabilities": init_res.get("agentCapabilities"),
                "activeSessions": active_sessions,
            }

        if name == "acp_session_create":
            _validate_options(arguments, needs_cwd=True)
            ms = self._create_session(
                cwd=arguments["cwd"],
                agent_cmd=arguments.get("agent_cmd"),
                mode=arguments.get("mode"),
                config_overrides=arguments.get("config_overrides"),
                agent=arguments.get("agent"),
            )
            return {
                "session_id": ms.session_id,
                "cwd": ms.cwd,
                "mode": ms.mode,
                "agent": ms.agent,
                "available_modes": ms.available_modes,
                "agentInfo": ms.conn.init_result.get("agentInfo"),
            }

        if name == "acp_session_prompt":
            _validate_options(arguments)
            sid = arguments["session_id"]
            ms = self._get_session(sid)
            if not ms.prompt_lock.acquire(blocking=False):
                raise ValueError(f"Session {sid} already has an in-flight prompt")
            self._register_inflight(request_id, sid)
            try:
                turn = ms.conn.session_prompt(
                    session_id=sid,
                    prompt_text=arguments["prompt"],
                    permission_policy=arguments.get("permission_policy", "read_only"),
                    timeout_s=float(arguments.get("timeout_s", 300)),
                )
                out = turn.to_dict()
                out["agentInfo"] = ms.conn.init_result.get("agentInfo")
                out["mode"] = ms.mode
                out["agent"] = ms.agent
                return out
            finally:
                self._unregister_inflight(request_id)
                ms.prompt_lock.release()

        if name == "acp_session_close":
            closed = self._close_session(arguments["session_id"])
            return {"session_id": arguments["session_id"], "closed": closed}

        if name == "acp_run_task":
            _validate_options(arguments, needs_cwd=True)
            ms = self._create_session(
                cwd=arguments["cwd"],
                agent_cmd=arguments.get("agent_cmd"),
                mode=arguments.get("mode"),
                config_overrides=arguments.get("config_overrides"),
                agent=arguments.get("agent"),
            )
            if not ms.prompt_lock.acquire(blocking=False):
                self._close_session(ms.session_id)
                raise ValueError("New session is unexpectedly busy")
            self._register_inflight(request_id, ms.session_id)
            try:
                turn = ms.conn.session_prompt(
                    session_id=ms.session_id,
                    prompt_text=arguments["prompt"],
                    permission_policy=arguments.get("permission_policy", "read_only"),
                    timeout_s=float(arguments.get("timeout_s", 300)),
                )
                out = turn.to_dict()
                out["agentInfo"] = ms.conn.init_result.get("agentInfo")
                out["mode"] = ms.mode
                out["agent"] = ms.agent
                return out
            finally:
                self._unregister_inflight(request_id)
                self._close_session(ms.session_id)
                ms.prompt_lock.release()

        raise ValueError(f"Unknown tool: {name}")

    def shutdown(self) -> None:
        with self._sessions_lock:
            sessions = list(self.sessions.values())
        for ms in sessions:
            self._close_session(ms.session_id)


_STDOUT_LOCK = threading.Lock()


def _write_mcp(msg: dict[str, Any]) -> None:
    line = json.dumps(msg, ensure_ascii=False) + "\n"
    with _STDOUT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def _handle_tool_call(
    server: MCPACPBridgeServer, req_id: Any, params: dict[str, Any]
) -> None:
    try:
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        try:
            payload = server.call_tool(tool_name, tool_args, request_id=req_id)
            result = {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(payload, ensure_ascii=False, indent=2),
                    }
                ],
                "isError": False,
            }
        except (ACPError, ValueError, KeyError, TypeError, OSError) as exc:
            result = {
                "content": [{"type": "text", "text": f"ERROR: {exc}"}],
                "isError": True,
            }
        _write_mcp({"jsonrpc": "2.0", "id": req_id, "result": result})
    except Exception as exc:
        _log(traceback.format_exc())
        _write_mcp(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": str(exc)},
            }
        )


def serve_stdio() -> int:
    server = MCPACPBridgeServer()
    workers: list[threading.Thread] = []
    try:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                _write_mcp(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                )
                continue

            req_id = req.get("id")
            method = req.get("method", "")
            params = req.get("params") or {}

            # Notifications do not receive responses.
            if req_id is None:
                if method == "notifications/cancelled":
                    server.cancel_request(params.get("requestId"))
                continue

            try:
                if method == "initialize":
                    requested = params.get("protocolVersion")
                    negotiated = (
                        requested
                        if requested in SUPPORTED_MCP_PROTOCOLS
                        else SUPPORTED_MCP_PROTOCOL
                    )
                    result = {
                        "protocolVersion": negotiated,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {
                            "name": MCP_SERVER_NAME,
                            "version": MCP_SERVER_VERSION,
                        },
                    }
                    _write_mcp({"jsonrpc": "2.0", "id": req_id, "result": result})
                elif method == "ping":
                    _write_mcp({"jsonrpc": "2.0", "id": req_id, "result": {}})
                elif method == "tools/list":
                    _write_mcp({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
                elif method == "tools/call":
                    t = threading.Thread(
                        target=_handle_tool_call,
                        args=(server, req_id, params),
                        daemon=True,
                    )
                    t.start()
                    workers.append(t)
                else:
                    _write_mcp(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32601,
                                "message": f"Method not found: {method}",
                            },
                        }
                    )
            except Exception as exc:
                _log(traceback.format_exc())
                _write_mcp(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32603, "message": str(exc)},
                    }
                )
    finally:
        for t in workers:
            t.join(timeout=5)
        server.shutdown()
    return 0


def main() -> int:
    return serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
