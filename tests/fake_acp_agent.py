#!/usr/bin/env python3
"""Small ACP v1 agent used by tests. It never calls a model."""

from __future__ import annotations

import json
import sys
import uuid
from typing import Any

SESSIONS: set[str] = set()


def send(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def read_response(request_id: int) -> dict[str, Any] | None:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        if msg.get("id") == request_id and "method" not in msg:
            return msg
    return None


def handle(req: dict[str, Any]) -> dict[str, Any]:
    method = req.get("method", "")
    params = req.get("params") or {}

    if method == "initialize":
        return {
            "protocolVersion": 1,
            "agentInfo": {"name": "fake-acp-agent", "version": "0.1.0"},
            "agentCapabilities": {"promptCapabilities": {"image": False}},
        }

    if method == "session/new":
        sid = "fake-" + uuid.uuid4().hex[:8]
        SESSIONS.add(sid)
        return {
            "sessionId": sid,
            "modes": {
                "currentModeId": "default",
                "availableModes": [{"id": "default", "name": "Default"}],
            },
        }

    if method == "session/set_mode":
        return {}

    if method == "session/prompt":
        sid = str(params["sessionId"])
        text = "".join(
            part.get("text", "")
            for part in params.get("prompt", [])
            if part.get("type") == "text"
        )
        reply = "FAKE_ACP_OK"
        if "REQUEST_PERMISSION" in text:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": 9000,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": sid,
                        "toolCall": {
                            "toolCallId": "tc-perm",
                            "kind": "edit",
                            "title": "Fake edit",
                        },
                        "options": [
                            {
                                "optionId": "allow-once",
                                "kind": "allow_once",
                                "name": "Allow once",
                            },
                            {
                                "optionId": "reject-once",
                                "kind": "reject_once",
                                "name": "Reject",
                            },
                        ],
                    },
                }
            )
            response = read_response(9000) or {}
            outcome = ((response.get("result") or {}).get("outcome") or {})
            selected = outcome.get("optionId")
            reply = (
                "FAKE_PERMISSION_ALLOWED"
                if selected == "allow-once"
                else "FAKE_PERMISSION_DENIED"
            )

        send(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": reply},
                    },
                },
            }
        )
        return {"stopReason": "end_turn"}

    if method == "session/close":
        SESSIONS.discard(str(params.get("sessionId")))
        return {}

    return {"error": {"code": -32601, "message": f"Unsupported method: {method}"}}


def main() -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "id" not in msg:
            continue  # notifications, including session/cancel
        try:
            result = handle(msg)
        except Exception as exc:  # pragma: no cover - defensive test helper
            result = {"error": {"code": -32000, "message": str(exc)}}
        if "error" in result and set(result) == {"error"}:
            send({"jsonrpc": "2.0", "id": msg["id"], "error": result["error"]})
        else:
            send({"jsonrpc": "2.0", "id": msg["id"], "result": result})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
