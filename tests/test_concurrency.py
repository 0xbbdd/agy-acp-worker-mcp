from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from agy_acp_worker_mcp.acp_client import ACPTurnResult
from agy_acp_worker_mcp.mcp_server import ManagedSession, MCPACPBridgeServer


class BlockingConnection:
    def __init__(self) -> None:
        self.init_result = {"agentInfo": {"name": "blocking-fake"}}
        self.started = threading.Event()
        self.release = threading.Event()
        self.notifications: list[tuple[str, dict]] = []

    def session_prompt(self, **kwargs) -> ACPTurnResult:
        self.started.set()
        if not self.release.wait(timeout=5):
            raise TimeoutError("test prompt was not released")
        return ACPTurnResult(
            session_id=kwargs["session_id"],
            stop_reason="end_turn",
            text="OK",
            thoughts="",
        )

    def notify(self, method: str, params: dict | None = None) -> None:
        self.notifications.append((method, params or {}))

    def session_close(self, session_id: str) -> None:
        return None

    def close(self) -> None:
        return None


class ConcurrencyTests(unittest.TestCase):
    def test_second_prompt_for_same_session_is_rejected(self) -> None:
        server = MCPACPBridgeServer()
        conn = BlockingConnection()
        session = ManagedSession(
            session_id="s1",
            conn=conn,
            cwd="/tmp",
            mode="read-only",
            available_modes=[],
            agent="codex",
        )
        server.sessions[session.session_id] = session
        errors: list[BaseException] = []

        def first_prompt() -> None:
            try:
                server.call_tool(
                    "acp_session_prompt",
                    {"session_id": "s1", "prompt": "first"},
                    request_id=11,
                )
            except BaseException as exc:  # pragma: no cover - diagnostic
                errors.append(exc)

        thread = threading.Thread(target=first_prompt)
        thread.start()
        self.assertTrue(conn.started.wait(timeout=2))

        with self.assertRaisesRegex(ValueError, "in-flight prompt"):
            server.call_tool(
                "acp_session_prompt",
                {"session_id": "s1", "prompt": "second"},
                request_id=12,
            )

        conn.release.set()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def test_cancel_forwards_session_cancel(self) -> None:
        server = MCPACPBridgeServer()
        conn = BlockingConnection()
        session = ManagedSession(
            session_id="s2",
            conn=conn,
            cwd="/tmp",
            mode="read-only",
            available_modes=[],
            agent="claude",
        )
        server.sessions[session.session_id] = session
        server._register_inflight(99, "s2")

        self.assertTrue(server.cancel_request(99))
        self.assertEqual(conn.notifications, [("session/cancel", {"sessionId": "s2"})])
        self.assertFalse(server.cancel_request(99))


if __name__ == "__main__":
    unittest.main()
