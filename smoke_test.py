#!/usr/bin/env python3
"""End-to-end smoke test: MCP client -> MCP server -> ACP adapter.

By default this test is offline when --fake is used: it talks to
tests/fake_acp_agent.py and never invokes a real model.  --live performs a
real read-only Codex or Claude Code turn and should only be run manually.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path


BRIDGE_DIR = Path(__file__).resolve().parent
SRC_DIR = BRIDGE_DIR / "src"
SERVER_MODULE = "agy_acp_worker_mcp.mcp_server"
FAKE_AGENT = BRIDGE_DIR / "tests" / "fake_acp_agent.py"
WORKSPACE_DIR = BRIDGE_DIR


def rpc(proc: subprocess.Popen[str], req_id: int, method: str, params: dict | None = None) -> dict:
    payload: dict = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(json.dumps(payload) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    if not line:
        stderr = proc.stderr.read() if proc.stderr else ""
        raise RuntimeError(f"MCP server exited before answering '{method}'. stderr:\n{stderr}")
    return json.loads(line)


def notify(proc: subprocess.Popen[str], method: str, params: dict | None = None) -> None:
    payload: dict = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        payload["params"] = params
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(payload) + "\n")
    proc.stdin.flush()


def main() -> int:
    run_live = "--live" in sys.argv
    run_fake = "--fake" in sys.argv
    if run_live and run_fake:
        raise SystemExit("--live and --fake are mutually exclusive")

    agent: str | None = None
    if "--agent" in sys.argv:
        idx = sys.argv.index("--agent")
        try:
            agent = sys.argv[idx + 1]
        except IndexError:
            raise SystemExit("--agent requires a value: codex or claude")
    if run_live and agent is None:
        agent = "codex"

    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC_DIR) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    if run_fake:
        env["ACP_AGENT_CMD"] = shlex.join([sys.executable, str(FAKE_AGENT)])

    proc = subprocess.Popen(
        [sys.executable, "-m", SERVER_MODULE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=env,
        cwd=str(BRIDGE_DIR),
    )
    try:
        init = rpc(
            proc,
            1,
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "smoke-test", "version": "0.1.0"},
            },
        )
        assert "result" in init, f"initialize failed: {init}"
        print("[PASS] MCP initialize:", init["result"]["serverInfo"])

        notify(proc, "notifications/initialized", {})

        tools_resp = rpc(proc, 2, "tools/list", {})
        tools = tools_resp["result"]["tools"]
        tool_names = [t["name"] for t in tools]
        assert "acp_run_task" in tool_names and "acp_agent_info" in tool_names
        run_task_schema = next(t for t in tools if t["name"] == "acp_run_task")
        assert "agent" in run_task_schema["inputSchema"]["properties"]
        print("[PASS] MCP tools/list:", tool_names)

        info_args = {"agent": agent} if agent else {}
        info_resp = rpc(
            proc,
            3,
            "tools/call",
            {"name": "acp_agent_info", "arguments": info_args},
        )
        assert not info_resp["result"]["isError"], f"acp_agent_info error: {info_resp}"
        info_data = json.loads(info_resp["result"]["content"][0]["text"])
        assert info_data["protocolVersion"] == 1
        print("[PASS] ACP agent_info:", info_data["agentInfo"])

        if run_fake:
            print("[INFO] Running offline MCP -> ACP prompt and permission round-trip...")
            perm_args = {
                "cwd": str(WORKSPACE_DIR),
                "prompt": "REQUEST_PERMISSION: try a fake edit.",
                "permission_policy": "deny",
                "timeout_s": 15,
            }
            perm_resp = rpc(
                proc,
                4,
                "tools/call",
                {"name": "acp_run_task", "arguments": perm_args},
            )
            assert not perm_resp["result"]["isError"], f"acp_run_task error: {perm_resp}"
            perm_data = json.loads(perm_resp["result"]["content"][0]["text"])
            assert perm_data["text"] == "FAKE_PERMISSION_DENIED", perm_data
            assert any(
                d.get("policy") == "deny" and d.get("outcome", {}).get("optionId")
                for d in perm_data.get("permission_decisions", [])
            ), perm_data
            print("[PASS] ACP prompt + permission denial:", perm_data["text"])

            task_args = {
                "cwd": str(WORKSPACE_DIR),
                "prompt": "Return the fake completion token.",
                "permission_policy": "deny",
                "timeout_s": 15,
            }
            task_resp = rpc(
                proc,
                5,
                "tools/call",
                {"name": "acp_run_task", "arguments": task_args},
            )
            assert not task_resp["result"]["isError"], f"acp_run_task error: {task_resp}"
            task_data = json.loads(task_resp["result"]["content"][0]["text"])
            assert task_data["text"] == "FAKE_ACP_OK", task_data
            print("[PASS] Offline ACP task:", task_data["text"])

        if run_live:
            token = "CLAUDE_ACP_OK" if agent == "claude" else "ACP_BRIDGE_OK"
            print(f"[INFO] Running live {agent} ACP task via MCP acp_run_task...")
            task_args = {
                "cwd": str(WORKSPACE_DIR),
                "prompt": (
                    "Do not run any shell commands or edit any files. "
                    f"Reply with exactly the single token: {token}"
                ),
                "permission_policy": "deny",
                "timeout_s": 90,
            }
            if agent:
                task_args["agent"] = agent
            task_resp = rpc(
                proc,
                4,
                "tools/call",
                {"name": "acp_run_task", "arguments": task_args},
            )
            assert not task_resp["result"]["isError"], f"acp_run_task error: {task_resp}"
            task_data = json.loads(task_resp["result"]["content"][0]["text"])
            print(
                f"[PASS] Live ACP task completed in {task_data['duration_s']}s "
                f"(stop_reason={task_data['stop_reason']}): {task_data['text']!r}"
            )
            assert token in task_data["text"], f"Unexpected reply: {task_data}"

        print("SMOKE_TEST=PASS")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
