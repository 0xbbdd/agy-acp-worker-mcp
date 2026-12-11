#!/usr/bin/env python3
"""Minimal, zero-dependency ACP (Agent Client Protocol) v1 stdio client.

Speaks newline-delimited JSON-RPC 2.0 over stdio to any ACP-compliant agent
adapter.  The default backends are the Agent Client Protocol project's
``codex-acp`` and ``claude-agent-acp`` adapters, but any command can be
supplied explicitly.
"""

from __future__ import annotations

import json
import os
import queue
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


CLIENT_NAME = "agy-acp-worker-mcp"
CLIENT_VERSION = "0.1.0"

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PACKAGE_DIR.parents[1] if len(PACKAGE_DIR.parents) > 1 else PACKAGE_DIR

DEFAULT_CODEX_ACP = PROJECT_DIR / "node_modules" / ".bin" / "codex-acp"
DEFAULT_CLAUDE_ACP = PROJECT_DIR / "node_modules" / ".bin" / "claude-agent-acp"
LEGACY_CLAUDE_ACP = PROJECT_DIR / "node_modules" / ".bin" / "claude-code-acp"

# Explicit adapter paths are useful for pip/pipx/uvx installs where the Python
# package no longer lives next to the checkout's node_modules directory.
READ_ONLY_TOOL_KINDS = {"read", "search", "fetch", "think"}
SUPPORTED_AGENTS = {"codex", "claude"}


def _log(msg: str) -> None:
    sys.stderr.write(f"[acp_client] {msg}\n")
    sys.stderr.flush()


class ACPError(RuntimeError):
    """Raised when an ACP JSON-RPC request fails, times out, or cannot start."""


@dataclass
class ACPTurnResult:
    session_id: str
    stop_reason: str
    text: str
    thoughts: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    permission_decisions: list[dict[str, Any]] = field(default_factory=list)
    duration_s: float = 0.0
    stderr_tail: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "stop_reason": self.stop_reason,
            "text": self.text,
            "thoughts": self.thoughts,
            "tool_calls": self.tool_calls,
            "permission_decisions": self.permission_decisions,
            "duration_s": round(self.duration_s, 3),
            "stderr_tail": self.stderr_tail,
        }


def resolve_agent_command(
    agent_cmd: str | None = None,
    config_overrides: list[str] | None = None,
    agent: str | None = None,
) -> list[str]:
    """Build the argv used to spawn the ACP agent.

    Resolution order:
      1. ``agent_cmd`` (explicit command; gated by the MCP server)
      2. ``agent`` selector: ``codex`` or ``claude``, using
         ``ACP_CODEX_CMD`` / ``ACP_CLAUDE_CMD`` when set
      3. ``ACP_AGENT_CMD`` environment variable (when no selector is given)
      4. local ``node_modules/.bin/<adapter>`` for a source checkout
      5. ``<adapter>`` on ``PATH``
    """
    if agent is not None:
        agent = str(agent).lower()
        if agent not in SUPPORTED_AGENTS:
            raise ValueError(
                f"Unsupported agent {agent!r}; expected one of {sorted(SUPPORTED_AGENTS)}"
            )

    if agent_cmd:
        argv = shlex.split(agent_cmd)
    elif agent == "claude":
        env_cmd = os.environ.get("ACP_CLAUDE_CMD", "").strip()
        if env_cmd:
            argv = shlex.split(env_cmd)
        elif DEFAULT_CLAUDE_ACP.exists():
            argv = [str(DEFAULT_CLAUDE_ACP)]
        elif LEGACY_CLAUDE_ACP.exists():
            argv = [str(LEGACY_CLAUDE_ACP)]
        elif shutil.which("claude-agent-acp"):
            argv = ["claude-agent-acp"]
        elif shutil.which("claude-code-acp"):
            argv = ["claude-code-acp"]
        else:
            argv = ["claude-agent-acp"]
    elif agent == "codex":
        env_cmd = os.environ.get("ACP_CODEX_CMD", "").strip()
        if env_cmd:
            argv = shlex.split(env_cmd)
        elif DEFAULT_CODEX_ACP.exists():
            argv = [str(DEFAULT_CODEX_ACP)]
        elif shutil.which("codex-acp"):
            argv = ["codex-acp"]
        else:
            argv = ["codex-acp"]
    else:
        env_cmd = os.environ.get("ACP_AGENT_CMD", "").strip()
        if env_cmd:
            argv = shlex.split(env_cmd)
        elif DEFAULT_CODEX_ACP.exists():
            argv = [str(DEFAULT_CODEX_ACP)]
        elif shutil.which("codex-acp"):
            argv = ["codex-acp"]
        else:
            argv = ["codex-acp"]

    extra = os.environ.get("ACP_AGENT_ARGS", "").strip()
    if extra:
        argv.extend(shlex.split(extra))

    for override in config_overrides or []:
        argv.extend(["-c", override])

    return argv


class ACPConnection:
    """Manages one ACP agent subprocess and its JSON-RPC 2.0 stdio transport."""

    def __init__(
        self,
        argv: list[str],
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.argv = argv
        self.cwd = cwd or os.getcwd()
        merged_env = os.environ.copy()
        if env:
            merged_env.update(env)

        try:
            self.proc = subprocess.Popen(
                argv,
                cwd=self.cwd,
                env=merged_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except FileNotFoundError as exc:
            raise ACPError(
                f"ACP agent command not found: {argv[0]!r}. Install it or set "
                "ACP_AGENT_CMD / agent_cmd to an executable."
            ) from exc
        except OSError as exc:
            raise ACPError(f"Failed to start ACP agent {argv[0]!r}: {exc}") from exc

        self._write_lock = threading.Lock()
        self._id_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[Any, queue.Queue[dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self._update_listeners: dict[str, list[Callable[[dict[str, Any]], None]]] = {}
        self._listeners_lock = threading.Lock()
        self._permission_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None
        self._stderr_lines: list[str] = []
        self._stderr_lock = threading.Lock()
        self._closed = False
        self.init_result: dict[str, Any] = {}

        self._stdout_thread = threading.Thread(
            target=self._read_stdout_loop, name="acp-stdout", daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr_loop, name="acp-stderr", daemon=True
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _alloc_id(self) -> int:
        with self._id_lock:
            req_id = self._next_id
            self._next_id += 1
            return req_id

    def _send(self, payload: dict[str, Any]) -> None:
        if self._closed or self.proc.stdin is None:
            raise ACPError("ACP connection is closed")
        line = json.dumps(payload, ensure_ascii=False)
        with self._write_lock:
            try:
                self.proc.stdin.write(line + "\n")
                self.proc.stdin.flush()
            except BrokenPipeError as exc:
                raise ACPError("ACP agent closed its stdin") from exc

    def _read_stderr_loop(self) -> None:
        assert self.proc.stderr is not None
        for raw in self.proc.stderr:
            line = raw.rstrip("\r\n")
            if line:
                with self._stderr_lock:
                    self._stderr_lines.append(line)
                    if len(self._stderr_lines) > 200:
                        self._stderr_lines = self._stderr_lines[-200:]

    def _read_stdout_loop(self) -> None:
        assert self.proc.stdout is not None
        for raw in self.proc.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                _log(f"Ignoring non-JSON line from ACP agent: {line[:120]}")
                continue

            # Response to an outbound request.
            if "id" in msg and "method" not in msg:
                req_id = msg["id"]
                with self._pending_lock:
                    q = self._pending.pop(req_id, None)
                if q is not None:
                    q.put(msg)
                continue

            # Inbound request from the agent (e.g. session/request_permission).
            if "id" in msg and "method" in msg:
                threading.Thread(
                    target=self._handle_inbound_request,
                    args=(msg,),
                    daemon=True,
                ).start()
                continue

            # Notification (e.g. session/update).
            if "method" in msg:
                self._dispatch_notification(msg)

        # EOF: unblock every waiting request.
        with self._pending_lock:
            pending = list(self._pending.items())
            self._pending.clear()
        for _, q in pending:
            q.put(
                {
                    "error": {
                        "code": -32000,
                        "message": f"ACP agent exited unexpectedly (rc={self.proc.poll()})",
                    }
                }
            )

    def _dispatch_notification(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "session/update":
            sid = params.get("sessionId")
            with self._listeners_lock:
                listeners = list(self._update_listeners.get(sid, []))
                listeners.extend(self._update_listeners.get("*", []))
            for fn in listeners:
                try:
                    fn(params)
                except Exception as exc:
                    _log(f"Listener error: {exc}")

    def _handle_inbound_request(self, msg: dict[str, Any]) -> None:
        req_id = msg["id"]
        method = msg.get("method", "")
        params = msg.get("params") or {}
        try:
            if method == "session/request_permission":
                if self._permission_handler is not None:
                    result = self._permission_handler(params)
                else:
                    result = choose_permission_outcome(params, policy="deny")
                self._send({"jsonrpc": "2.0", "id": req_id, "result": result})
            else:
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32601,
                            "message": f"Unsupported client method: {method}",
                        },
                    }
                )
        except Exception as exc:
            try:
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": str(exc)},
                    }
                )
            except Exception:
                pass

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout_s: float = 120.0,
    ) -> dict[str, Any]:
        req_id = self._alloc_id()
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        with self._pending_lock:
            self._pending[req_id] = q
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            self._send(payload)
        except Exception:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise
        try:
            resp = q.get(timeout=timeout_s)
        except queue.Empty as exc:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise ACPError(f"ACP request '{method}' timed out after {timeout_s}s") from exc

        if "error" in resp:
            err = resp["error"]
            raise ACPError(
                f"ACP error on '{method}': code={err.get('code')} "
                f"msg={err.get('message')} data={err.get('data')}"
            )
        return resp.get("result", {})

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._send(payload)

    def initialize(self, timeout_s: float = 30.0) -> dict[str, Any]:
        self.init_result = self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
                "clientInfo": {
                    "name": CLIENT_NAME,
                    "version": CLIENT_VERSION,
                },
            },
            timeout_s=timeout_s,
        )
        version = self.init_result.get("protocolVersion")
        if version != 1:
            raise ACPError(
                f"Unsupported ACP protocol version {version!r}; this bridge requires ACP v1"
            )
        return self.init_result

    def session_new(
        self,
        cwd: str,
        mcp_servers: list[dict[str, Any]] | None = None,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        return self.request(
            "session/new",
            {
                "cwd": os.path.abspath(cwd),
                "mcpServers": mcp_servers or [],
            },
            timeout_s=timeout_s,
        )

    def session_set_mode(
        self, session_id: str, mode_id: str, timeout_s: float = 15.0
    ) -> dict[str, Any]:
        return self.request(
            "session/set_mode",
            {"sessionId": session_id, "modeId": mode_id},
            timeout_s=timeout_s,
        )

    def session_prompt(
        self,
        session_id: str,
        prompt_text: str,
        permission_policy: str = "read_only",
        timeout_s: float = 300.0,
    ) -> ACPTurnResult:
        t0 = time.monotonic()
        text_chunks: list[str] = []
        thought_chunks: list[str] = []
        tool_calls: dict[str, dict[str, Any]] = {}
        tool_order: list[str] = []
        permission_decisions: list[dict[str, Any]] = []

        def on_update(params: dict[str, Any]) -> None:
            upd = params.get("update") or {}
            kind = upd.get("sessionUpdate", "")
            if kind == "agent_message_chunk":
                content = upd.get("content") or {}
                if content.get("type") == "text":
                    text_chunks.append(content.get("text", ""))
            elif kind == "agent_thought_chunk":
                content = upd.get("content") or {}
                if content.get("type") == "text":
                    thought_chunks.append(content.get("text", ""))
            elif kind in ("tool_call", "tool_call_update"):
                tc_id = str(upd.get("toolCallId", f"tc-{len(tool_order)}"))
                entry = tool_calls.get(tc_id)
                if entry is None:
                    entry = {
                        "toolCallId": tc_id,
                        "title": upd.get("title", ""),
                        "kind": upd.get("kind", ""),
                        "status": upd.get("status", ""),
                    }
                    tool_calls[tc_id] = entry
                    tool_order.append(tc_id)
                else:
                    if upd.get("title"):
                        entry["title"] = upd["title"]
                    if upd.get("kind"):
                        entry["kind"] = upd["kind"]
                    if upd.get("status"):
                        entry["status"] = upd["status"]

        def on_permission(params: dict[str, Any]) -> dict[str, Any]:
            decision = choose_permission_outcome(params, policy=permission_policy)
            tc = params.get("toolCall") or {}
            permission_decisions.append(
                {
                    "toolCallId": tc.get("toolCallId"),
                    "title": tc.get("title"),
                    "kind": tc.get("kind"),
                    "policy": permission_policy,
                    "outcome": decision.get("outcome"),
                }
            )
            return decision

        self._permission_handler = on_permission
        with self._listeners_lock:
            self._update_listeners.setdefault(session_id, []).append(on_update)

        try:
            res = self.request(
                "session/prompt",
                {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": prompt_text}],
                },
                timeout_s=timeout_s,
            )
        except ACPError:
            try:
                self.notify("session/cancel", {"sessionId": session_id})
            except Exception:
                pass
            raise
        finally:
            with self._listeners_lock:
                lst = self._update_listeners.get(session_id, [])
                if on_update in lst:
                    lst.remove(on_update)
            self._permission_handler = None

        return ACPTurnResult(
            session_id=session_id,
            stop_reason=str(res.get("stopReason", "unknown")),
            text="".join(text_chunks).strip(),
            thoughts="".join(thought_chunks).strip(),
            tool_calls=[tool_calls[k] for k in tool_order],
            permission_decisions=permission_decisions,
            duration_s=time.monotonic() - t0,
            stderr_tail=self._stderr_tail(),
        )

    def _stderr_tail(self, limit: int = 20) -> list[str]:
        with self._stderr_lock:
            return self._stderr_lines[-limit:]

    def session_close(self, session_id: str) -> None:
        try:
            self.request("session/close", {"sessionId": session_id}, timeout_s=10.0)
        except Exception:
            pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self._stdout_thread.join(timeout=1)
        self._stderr_thread.join(timeout=1)


def choose_permission_outcome(
    params: dict[str, Any], policy: str = "read_only"
) -> dict[str, Any]:
    """Select an ACP permission option according to the configured policy.

    Supported policies:
      - ``auto_approve``: picks ``allow_once`` (fallback ``allow_always``).
      - ``read_only``: approves read/search/fetch/think tools; rejects writes/exec.
      - ``deny``: picks ``reject_once`` (fallback ``cancelled``).
    """
    options: list[dict[str, Any]] = params.get("options") or []
    tool_call: dict[str, Any] = params.get("toolCall") or {}
    tool_kind = str(tool_call.get("kind") or "").lower()

    def find_option(*kinds: str) -> str | None:
        for k in kinds:
            for opt in options:
                if opt.get("kind") == k and opt.get("optionId"):
                    return str(opt["optionId"])
        return None

    allow = False
    if policy == "auto_approve":
        allow = True
    elif policy == "read_only":
        allow = tool_kind in READ_ONLY_TOOL_KINDS

    if allow:
        opt_id = find_option("allow_once", "allow_always")
        if opt_id:
            return {"outcome": {"outcome": "selected", "optionId": opt_id}}

    opt_id = find_option("reject_once", "reject_always")
    if opt_id:
        return {"outcome": {"outcome": "selected", "optionId": opt_id}}
    return {"outcome": {"outcome": "cancelled"}}
