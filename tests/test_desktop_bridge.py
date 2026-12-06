#!/usr/bin/env python3
"""
Unit Tests for ApexEngine Desktop Bridge (scripts/desktop_bridge.py)
Verifies safe, token-compact integration with vercel-labs/agent-desktop
without breaking pure Python zero-dependency guarantees.
"""

import os
import sys
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scripts.desktop_bridge import (
    compact_snapshot_tree,
    build_agent_desktop_args,
    run_desktop_command,
    main as bridge_main,
)


MOCK_SNAPSHOT_ENVELOPE = {
    "version": "2.7",
    "ok": True,
    "command": "snapshot",
    "data": {
        "snapshot_id": "s9a1b2c3",
        "app": "notepad.exe",
        "nodes": [
            {
                "ref": "@s9a1b2c3:e1",
                "role": "Window",
                "name": "Untitled - Notepad",
                "children": [
                    {"ref": "@s9a1b2c3:e2", "role": "MenuItem", "name": "File", "children": []},
                    {"ref": "@s9a1b2c3:e3", "role": "Edit", "name": "Text Editor", "value": "Hello"},
                    {"ref": "@s9a1b2c3:e4", "role": "Button", "name": "Save", "enabled": True},
                ],
            }
        ],
    },
}


class TestDesktopBridge(unittest.TestCase):
    def test_compact_snapshot_tree_saves_tokens_and_preserves_refs(self):
        compact_text = compact_snapshot_tree(MOCK_SNAPSHOT_ENVELOPE)
        self.assertIn("@s9a1b2c3:e1", compact_text)
        self.assertIn("@s9a1b2c3:e4", compact_text)
        self.assertIn('Button "Save"', compact_text)
        # Compact representation must be strictly shorter than raw indented JSON
        import json
        raw_len = len(json.dumps(MOCK_SNAPSHOT_ENVELOPE, indent=2))
        self.assertLess(len(compact_text), raw_len)

    def test_build_args_safe_list_without_shell_splatting(self):
        args = build_agent_desktop_args("snapshot", options={"app": "notepad.exe", "skeleton": True, "interactive": True})
        self.assertIsInstance(args, list)
        self.assertEqual(args[0], "agent-desktop")
        self.assertIn("snapshot", args)
        self.assertIn("--app", args)
        self.assertIn("notepad.exe", args)
        self.assertIn("--skeleton", args)
        self.assertIn("-i", args)
        self.assertIn("--compact", args)

    def test_graceful_fallback_when_binary_missing(self):
        with patch("scripts.desktop_bridge.shutil.which", return_value=None):
            res = run_desktop_command(["status"])
            self.assertFalse(res["ok"])
            self.assertIn("npm install -g", res["error"]["message"])

    def test_rejects_disallowed_physical_command_without_flag(self):
        with patch("scripts.desktop_bridge.shutil.which", return_value="agent-desktop"):
            rc = bridge_main(["act", "triple-click", "@s9a1b2c3:e4"])
            self.assertNotEqual(rc, 0)

    def test_successful_snapshot_command_mocked(self):
        import json
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = json.dumps(MOCK_SNAPSHOT_ENVELOPE)
        mock_proc.stderr = ""

        with patch("scripts.desktop_bridge.shutil.which", return_value="C:\\npm\\agent-desktop.cmd"), \
             patch("scripts.desktop_bridge.subprocess.run", return_value=mock_proc) as mock_run:
            res = run_desktop_command(["snapshot", "--app", "notepad.exe", "--skeleton", "-i"])
            self.assertTrue(res["ok"])
            # Verify subprocess called with resolved binary path and shell=False
            args, kwargs = mock_run.call_args
            self.assertEqual(args[0][0], "C:\\npm\\agent-desktop.cmd")
            self.assertFalse(kwargs.get("shell", False))


if __name__ == "__main__":
    unittest.main()
