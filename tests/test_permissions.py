from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from agy_acp_worker_mcp.acp_client import (
    choose_permission_outcome,
    resolve_agent_command,
)
from agy_acp_worker_mcp.mcp_server import (
    _validate_allowed_roots,
    _validate_options,
)

OPTIONS = [
    {"kind": "allow_once", "optionId": "allow-once"},
    {"kind": "reject_once", "optionId": "reject-once"},
]
PARAMS = {"options": OPTIONS, "toolCall": {"kind": "read"}}


class PermissionPolicyTests(unittest.TestCase):
    def test_read_only_allows_read(self) -> None:
        result = choose_permission_outcome(PARAMS, policy="read_only")
        self.assertEqual(result["outcome"]["optionId"], "allow-once")

    def test_read_only_rejects_edit(self) -> None:
        params = {"options": OPTIONS, "toolCall": {"kind": "edit"}}
        result = choose_permission_outcome(params, policy="read_only")
        self.assertEqual(result["outcome"]["optionId"], "reject-once")

    def test_auto_approve_allows_edit(self) -> None:
        params = {"options": OPTIONS, "toolCall": {"kind": "edit"}}
        result = choose_permission_outcome(params, policy="auto_approve")
        self.assertEqual(result["outcome"]["optionId"], "allow-once")

    def test_deny_rejects_read(self) -> None:
        result = choose_permission_outcome(PARAMS, policy="deny")
        self.assertEqual(result["outcome"]["optionId"], "reject-once")

    def test_no_options_cancels(self) -> None:
        result = choose_permission_outcome({"options": []}, policy="read_only")
        self.assertEqual(result["outcome"]["outcome"], "cancelled")


class SecurityGateTests(unittest.TestCase):
    def test_agent_cmd_is_disabled_by_default(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_ACP_WORKER_ALLOW_AGENT_CMD", None)
            with self.assertRaises(ValueError):
                _validate_options({"agent_cmd": "python3 evil.py"})

    def test_agent_cmd_can_be_enabled(self) -> None:
        with patch.dict(
            os.environ, {"AGY_ACP_WORKER_ALLOW_AGENT_CMD": "1"}, clear=False
        ):
            _validate_options({"agent_cmd": "python3 fake.py"})

    def test_config_overrides_are_disabled_by_default(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_ACP_WORKER_ALLOW_CONFIG_OVERRIDES", None)
            with self.assertRaises(ValueError):
                _validate_options({"config_overrides": ["sandbox_mode=danger-full-access"]})

    def test_auto_approve_is_disabled_by_default(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_ACP_WORKER_ALLOW_AUTO_APPROVE", None)
            with self.assertRaises(ValueError):
                _validate_options({"permission_policy": "auto_approve"})

    def test_allowed_roots_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(
                os.environ, {"AGY_ACP_WORKER_ALLOWED_ROOTS": tmp}, clear=False
            ):
                self.assertEqual(_validate_allowed_roots(tmp), os.path.realpath(tmp))
                with self.assertRaises(ValueError):
                    _validate_allowed_roots(str(Path(tmp).parent))

    def test_safe_mode_is_allowed(self) -> None:
        _validate_options({"mode": "read-only"})

    def test_unsafe_mode_is_disabled_by_default(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_ACP_WORKER_ALLOW_UNSAFE_MODES", None)
            with self.assertRaises(ValueError):
                _validate_options({"mode": "bypassPermissions"})

    def test_unsafe_mode_can_be_explicitly_enabled(self) -> None:
        with patch.dict(
            os.environ, {"AGY_ACP_WORKER_ALLOW_UNSAFE_MODES": "1"}, clear=False
        ):
            _validate_options({"mode": "acceptEdits"})


class AgentCommandResolutionTests(unittest.TestCase):
    def test_codex_env_command_takes_precedence(self) -> None:
        with patch.dict(
            os.environ,
            {"ACP_CODEX_CMD": "/opt/bin/custom-codex-acp --flag"},
            clear=False,
        ):
            self.assertEqual(
                resolve_agent_command(agent="codex"),
                ["/opt/bin/custom-codex-acp", "--flag"],
            )

    def test_claude_env_command_takes_precedence(self) -> None:
        with patch.dict(
            os.environ,
            {"ACP_CLAUDE_CMD": "/opt/bin/custom-claude-acp"},
            clear=False,
        ):
            self.assertEqual(
                resolve_agent_command(agent="claude"),
                ["/opt/bin/custom-claude-acp"],
            )


if __name__ == "__main__":
    unittest.main()
