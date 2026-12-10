#!/usr/bin/env python3
"""
Gate 2 Contract Tests for ApexEngine v4.0 Native Antigravity Plugin & Lifecycle Hooks
Verifies strict protojson schemas, non-project/Q&A bypass, compaction-horizon recovery,
PostToolUse Gate 3 incremental checks, freshness-bound gate stamps, and Stop cycle-breaker.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PLUGIN_DIR = os.path.join(ROOT_DIR, "plugins", "apex-engine")
DISPATCH_PY = os.path.join(PLUGIN_DIR, "hooks", "dispatch.py")


class TestHooksContract(unittest.TestCase):
    def setUp(self):
        self.temp_root = tempfile.mkdtemp()
        self.project_dir = os.path.join(self.temp_root, "my_app")
        os.makedirs(self.project_dir, exist_ok=True)
        Path(self.project_dir, "pyproject.toml").write_text('[project]\nname = "my_app"\n', encoding="utf-8")
        self.artifact_dir = os.path.join(self.temp_root, "artifacts")
        os.makedirs(os.path.join(self.artifact_dir, "scratch"), exist_ok=True)
        self.conv_id = "conv-test-v4"

    def tearDown(self):
        shutil.rmtree(self.temp_root, ignore_errors=True)

    def _run_hook(self, event: str, payload: dict) -> dict:
        proc = subprocess.run(
            [sys.executable, DISPATCH_PY, event],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            cwd=PLUGIN_DIR,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, f"Hook {event} failed: {proc.stderr}\n{proc.stdout}")
        return json.loads(proc.stdout.strip())

    def test_plugin_manifest_and_root_hooks_json_valid(self):
        self.assertTrue(os.path.isfile(os.path.join(PLUGIN_DIR, "plugin.json")))
        hooks_path = os.path.join(PLUGIN_DIR, "hooks.json")
        self.assertTrue(os.path.isfile(hooks_path))
        hooks_cfg = json.loads(Path(hooks_path).read_text(encoding="utf-8"))
        self.assertIn("apex-engine", hooks_cfg)
        apex_hooks = hooks_cfg["apex-engine"]
        for key in ("SessionStart", "PreInvocation", "PostToolUse", "Stop"):
            self.assertIn(key, apex_hooks)

    def test_non_project_and_qa_session_pass_silently(self):
        desktop_like = os.path.join(os.path.expanduser("~"), "Desktop")
        res_start = self._run_hook(
            "session-start",
            {
                "conversationId": self.conv_id,
                "workspacePaths": [desktop_like],
                "artifactDirectoryPath": self.artifact_dir,
            },
        )
        self.assertEqual(res_start, {})

        res_stop = self._run_hook(
            "stop-gate",
            {
                "conversationId": self.conv_id,
                "workspacePaths": [self.project_dir],
                "artifactDirectoryPath": self.artifact_dir,
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
            },
        )
        self.assertEqual(set(res_stop.keys()), {"decision"})
        self.assertEqual(res_stop["decision"], "allow")

    def test_post_tool_use_lazy_inits_context_and_flags_gate3_violation(self):
        bad_py = os.path.join(self.project_dir, "app.py")
        Path(bad_py).write_text("def run(x):\n    # TODO: fix\n    return eval(x)\n", encoding="utf-8")

        out = self._run_hook(
            "post-tool-use",
            {
                "conversationId": self.conv_id,
                "workspacePaths": [self.project_dir],
                "artifactDirectoryPath": self.artifact_dir,
                "toolCall": {
                    "id": "call-1",
                    "name": "write_to_file",
                    "args": {"TargetFile": bad_py},
                },
            },
        )
        self.assertEqual(out, {})
        self.assertTrue(os.path.isfile(os.path.join(self.project_dir, ".context", "active_state.md")))

        # Next PreInvocation surfaces the Gate 3 alert once, strictly following protojson schema
        pre = self._run_hook(
            "pre-invocation",
            {
                "conversationId": self.conv_id,
                "workspacePaths": [self.project_dir],
                "artifactDirectoryPath": self.artifact_dir,
                "invocationNum": 1,
                "initialNumSteps": 4,
            },
        )
        self.assertEqual(set(pre.keys()), {"injectSteps", "terminationBehavior"})
        injected_text = pre["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("eval", injected_text)

        # Subsequent PreInvocation without new alerts must not repeat the same alert
        pre2 = self._run_hook(
            "pre-invocation",
            {
                "conversationId": self.conv_id,
                "workspacePaths": [self.project_dir],
                "artifactDirectoryPath": self.artifact_dir,
                "invocationNum": 2,
                "initialNumSteps": 5,
            },
        )
        self.assertEqual(pre2["injectSteps"], [])

    def test_compaction_triggers_context_reinjection(self):
        sys.path.insert(0, ROOT_DIR)
        from scripts import condense, invariant_store

        condense.init_context(self.project_dir)
        condense.update_active_state(
            target_dir=self.project_dir,
            goal="Keep X=42 invariant",
            gate="pytest",
            next_action="Verify score",
        )
        InvariantStore = invariant_store.InvariantStore
        InvariantStore(os.path.join(self.project_dir, ".context")).bind_immutable("SCORE_X", 42, val_type="int")

        pre1 = self._run_hook(
            "pre-invocation",
            {
                "conversationId": "conv-compact",
                "workspacePaths": [self.project_dir],
                "artifactDirectoryPath": self.artifact_dir,
                "invocationNum": 0,
                "initialNumSteps": 30,
            },
        )
        self.assertGreaterEqual(len(pre1["injectSteps"]), 1)

        # Simulate compaction: initialNumSteps drops from 30 -> 6
        pre_after_compact = self._run_hook(
            "pre-invocation",
            {
                "conversationId": "conv-compact",
                "workspacePaths": [self.project_dir],
                "artifactDirectoryPath": self.artifact_dir,
                "invocationNum": 0,
                "initialNumSteps": 6,
            },
        )
        self.assertGreaterEqual(len(pre_after_compact["injectSteps"]), 1)
        msg = pre_after_compact["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("SCORE_X", msg)
        self.assertIn("42", msg)

    def test_stop_gate_enforces_fresh_verification_and_circuit_breaker(self):
        app_py = os.path.join(self.project_dir, "calc.py")
        test_py = os.path.join(self.project_dir, "test_calc.py")
        Path(app_py).write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
        Path(test_py).write_text("from calc import add\ndef test_add():\n    assert add(1, 2) == 3\n", encoding="utf-8")

        for fname in (app_py, test_py):
            self._run_hook(
                "post-tool-use",
                {
                    "conversationId": "conv-stop",
                    "workspacePaths": [self.project_dir],
                    "artifactDirectoryPath": self.artifact_dir,
                    "toolCall": {"id": "w1", "name": "write_file", "args": {"Path": fname}},
                },
            )

        # Before running tests, Stop MUST block with decision="continue" (strict keys: decision, reason)
        stop1 = self._run_hook(
            "stop-gate",
            {
                "conversationId": "conv-stop",
                "workspacePaths": [self.project_dir],
                "artifactDirectoryPath": self.artifact_dir,
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
            },
        )
        self.assertEqual(stop1["decision"], "continue")
        self.assertTrue(set(stop1.keys()).issubset({"decision", "reason"}))

        # Running tests stamps freshness; now Stop allows
        self._run_hook(
            "post-tool-use",
            {
                "conversationId": "conv-stop",
                "workspacePaths": [self.project_dir],
                "artifactDirectoryPath": self.artifact_dir,
                "toolCall": {"id": "c1", "name": "run_command", "args": {"CommandLine": "pytest test_calc.py"}},
            },
        )
        stop2 = self._run_hook(
            "stop-gate",
            {
                "conversationId": "conv-stop",
                "workspacePaths": [self.project_dir],
                "artifactDirectoryPath": self.artifact_dir,
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": True,
            },
        )
        self.assertEqual(stop2["decision"], "allow")

        # Subsequent edit invalidates stamp -> Stop blocks again, and after 2 continues trips circuit breaker
        Path(app_py).write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
        self._run_hook(
            "post-tool-use",
            {
                "conversationId": "conv-stop",
                "workspacePaths": [self.project_dir],
                "artifactDirectoryPath": self.artifact_dir,
                "toolCall": {"id": "w2", "name": "edit_file", "args": {"Path": app_py}},
            },
        )
        # New user turn resets stop_continue_count
        self._run_hook(
            "pre-invocation",
            {
                "conversationId": "conv-stop",
                "workspacePaths": [self.project_dir],
                "artifactDirectoryPath": self.artifact_dir,
                "invocationNum": 0,
                "initialNumSteps": 10,
            },
        )
        s_blk1 = self._run_hook("stop-gate", {"conversationId": "conv-stop", "workspacePaths": [self.project_dir], "artifactDirectoryPath": self.artifact_dir, "terminationReason": "NO_TOOL_CALL"})
        s_blk2 = self._run_hook("stop-gate", {"conversationId": "conv-stop", "workspacePaths": [self.project_dir], "artifactDirectoryPath": self.artifact_dir, "terminationReason": "NO_TOOL_CALL", "continuationActive": True})
        s_break = self._run_hook("stop-gate", {"conversationId": "conv-stop", "workspacePaths": [self.project_dir], "artifactDirectoryPath": self.artifact_dir, "terminationReason": "NO_TOOL_CALL", "continuationActive": True})
        self.assertEqual(s_blk1["decision"], "continue")
        self.assertEqual(s_blk2["decision"], "continue")
        self.assertEqual(s_break["decision"], "allow")
        self.assertEqual(set(s_break.keys()), {"decision"})

    def test_conversation_id_isolates_read_only_sibling_subagent(self):
        app_py = os.path.join(self.project_dir, "broken.py")
        Path(app_py).write_text("def f():\n    # TODO\n    pass\n", encoding="utf-8")
        self._run_hook(
            "post-tool-use",
            {
                "conversationId": "impl-subagent",
                "workspacePaths": [self.project_dir],
                "artifactDirectoryPath": self.artifact_dir,
                "toolCall": {"id": "w1", "name": "write_file", "args": {"Path": app_py}},
            },
        )
        # Read-only reviewer subagent in same workspace must NOT be blocked by sibling's edits
        stop_reviewer = self._run_hook(
            "stop-gate",
            {
                "conversationId": "reviewer-subagent",
                "workspacePaths": [self.project_dir],
                "artifactDirectoryPath": self.artifact_dir,
                "terminationReason": "NO_TOOL_CALL",
            },
        )
        self.assertEqual(stop_reviewer["decision"], "allow")


if __name__ == "__main__":
    unittest.main()
