#!/usr/bin/env python3
"""
Gate 2 Contract Tests for State-Audit Fixes Across ApexEngine Core (v4.0)
Verifies concurrency locking, staleness invalidation, monotonic DAG cycle rejection,
non-git / untracked-dir Gatekeeper detection, diagram invariant sync, and Jarvis rollover guard.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scripts import condense, desktop_bridge, diagram_generator, gatekeeper, invariant_store, vibe_synthesizer


class TestStateAuditFixes(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_vibe_initializes_gate_status_pending_not_passed(self):
        cli_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts", "apex_cli.py"))
        res = subprocess.run(
            [sys.executable, cli_path, "vibe", "Build token bucket rate limiter", "--dir", self.test_dir],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        state = Path(self.test_dir, ".context", "active_state.md").read_text(encoding="utf-8")
        self.assertIn("**Last Status**: PENDING", state)
        self.assertNotIn("**Last Status**: PASSED", state)

    def test_quick_step_preserves_task_and_prevents_bullet_explosion(self):
        condense.init_context(self.test_dir)
        condense.update_active_state(
            target_dir=self.test_dir,
            goal="Harden auth middleware",
            gate="pytest tests/test_auth.py",
            next_action="Step 0",
            invariants="Constant-time compare\nMax TTL 3600s",
            task="Task 4: Token Guard",
            status="IN_PROGRESS",
            gate_status="PASSED",
        )
        # Modify a file so working tree dirties after PASSED
        Path(self.test_dir, "auth.py").write_text("def check(): return True\n", encoding="utf-8")

        for i in range(4):
            condense.quick_step(self.test_dir, f"Finished sub-step {i}")

        content = Path(self.test_dir, ".context", "active_state.md").read_text(encoding="utf-8")
        self.assertIn("Task 4: Token Guard", content)
        self.assertNotIn("- - ", content)
        self.assertNotIn("\r\n", content)
        # Gate status must not remain stale PASSED when files exist/changed without gate stamp
        self.assertNotIn("**Last Status**: PASSED\n", content)

    def test_snapshot_archives_invariants_json(self):
        condense.init_context(self.test_dir)
        store = invariant_store.InvariantStore(os.path.join(self.test_dir, ".context"))
        store.bind_immutable("PORT", 8443, val_type="int")
        zip_path = condense.create_snapshot(self.test_dir, msg="Snapshot with invariants")
        with zipfile.ZipFile(zip_path, "r") as zf:
            self.assertIn("invariants.json", zf.namelist())

    def test_diagram_loads_real_invariant_registers(self):
        condense.init_context(self.test_dir)
        store = invariant_store.InvariantStore(os.path.join(self.test_dir, ".context"))
        store.bind_immutable("API_PORT", 9001, val_type="int")
        store.bind_monotonic("STAGE", "GATE_1", {"GATE_1": ["GATE_2"], "GATE_2": []})
        model = diagram_generator.build_diagram_model(self.test_dir)
        names = {inv["name"]: inv for inv in model["invariants"]}
        self.assertIn("API_PORT", names)
        self.assertEqual(names["API_PORT"]["value"], 9001)
        self.assertIn("STAGE", names)
        self.assertTrue(names["STAGE"]["monotonic"])

    def test_invariant_store_blocks_cycles_bool_confusion_and_tamper_laundering(self):
        ctx = os.path.join(self.test_dir, ".context")
        store = invariant_store.InvariantStore(ctx)
        store.bind_immutable("RETRY_LIMIT", 1, val_type="int")
        with self.assertRaises(ValueError):
            store.bind_immutable("RETRY_LIMIT", True, val_type="bool")
        with self.assertRaises(ValueError):
            store.bind_monotonic("LOOP_STATE", "A", {"A": ["B"], "B": ["A"]})

        # Tamper on disk; clear_ephemeral must reject instead of re-signing checksum
        raw_path = Path(ctx, "invariants.json")
        data = json.loads(raw_path.read_text(encoding="utf-8"))
        data["registers"]["immutable"]["RETRY_LIMIT"]["value"] = 999
        raw_path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ValueError):
            store.clear_ephemeral()

    def test_concurrent_condense_and_invariant_writes_stay_valid(self):
        ctx = os.path.join(self.test_dir, ".context")
        condense.init_context(self.test_dir)
        store = invariant_store.InvariantStore(ctx)

        def bind_worker(idx: int):
            s = invariant_store.InvariantStore(ctx)
            s.bind_immutable(f"CONST_{idx}", idx, val_type="int")
            condense.quick_step(self.test_dir, f"Worker {idx} step")

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(bind_worker, range(10)))

        valid, msg = store.verify_integrity()
        self.assertTrue(valid, msg)
        loaded = json.loads(Path(ctx, "invariants.json").read_text(encoding="utf-8"))
        self.assertEqual(len(loaded["registers"]["immutable"]), 10)

    def test_jarvis_sync_present_and_rollover_debounced(self):
        transcript = Path(self.test_dir, "transcript.jsonl")
        transcript.write_text("x" * 4096, encoding="utf-8")
        res1 = condense.jarvis_sync(
            target_dir=self.test_dir,
            focus="Build APK",
            transcript_path=str(transcript),
            max_transcript_bytes=2048,
        )
        self.assertTrue(res1["rollover_recommended"])
        snaps_dir = Path(self.test_dir, ".context", "snapshots")
        snap_count_1 = len(list(snaps_dir.glob("*.zip")))
        self.assertEqual(snap_count_1, 1)

        # Second call at same/smaller growth should NOT emit duplicate rollover snapshot
        res2 = condense.jarvis_sync(
            target_dir=self.test_dir,
            focus="Build APK step 2",
            transcript_path=str(transcript),
            max_transcript_bytes=2048,
        )
        snap_count_2 = len(list(snaps_dir.glob("*.zip")))
        self.assertEqual(snap_count_2, 1, f"Expected debounced snapshots, got {res2}")

    def test_gatekeeper_catches_non_git_and_untracked_subdir_and_avoids_false_positives(self):
        # 1. Non-git directory with broken file must FAIL (not silently approve)
        non_git = Path(self.test_dir, "nongit")
        non_git.mkdir()
        condense.init_context(str(non_git))
        Path(non_git, "bad.py").write_text("def broken():\n    # TODO: fix\n    eval('1+1')\n", encoding="utf-8")
        rc_nongit = gatekeeper.main(["--dir", str(non_git), "--json"])
        self.assertNotEqual(rc_nongit, 0)

        # 2. Git repo with untracked nested folder
        git_repo = Path(self.test_dir, "gitrepo")
        git_repo.mkdir()
        subprocess.run(["git", "init"], cwd=git_repo, check=True, capture_output=True)
        pkg = git_repo / "new_pkg"
        pkg.mkdir()
        (pkg / "bad_mod.py").write_text("def danger(x):\n    return eval(x)\n", encoding="utf-8")
        condense.init_context(str(git_repo))
        rc_untracked = gatekeeper.main(["--dir", str(git_repo), "--json"])
        self.assertNotEqual(rc_untracked, 0)

        # 3. False-positive check: empty exception subclass & legitimate "todo" app identifier
        clean_repo = Path(self.test_dir, "clean_fp")
        clean_repo.mkdir()
        subprocess.run(["git", "init"], cwd=clean_repo, check=True, capture_output=True)
        condense.init_context(str(clean_repo))
        (clean_repo / "todo_app.py").write_text(
            'class TodoError(Exception):\n    pass\n\ndef add_todo(title: str) -> str:\n    return title.strip()\n',
            encoding="utf-8",
        )
        (clean_repo / "test_todo_app.py").write_text(
            'from todo_app import add_todo\ndef test_add():\n    assert add_todo("a") == "a"\n',
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=clean_repo, check=True, capture_output=True)
        rc_clean = gatekeeper.main(["--dir", str(clean_repo)])
        self.assertEqual(rc_clean, 0)

    def test_desktop_bridge_discriminated_union_envelope(self):
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = ""
        mock_proc.stderr = ""
        with patch("scripts.desktop_bridge.shutil.which", return_value="agent-desktop"), \
             patch("scripts.desktop_bridge.subprocess.run", return_value=mock_proc):
            res = desktop_bridge.run_desktop_command(["status"])
            self.assertFalse(res["ok"] and "error" in res)

        mock_proc2 = MagicMock()
        mock_proc2.returncode = 1
        mock_proc2.stdout = "raw error text"
        mock_proc2.stderr = ""
        with patch("scripts.desktop_bridge.shutil.which", return_value="agent-desktop"), \
             patch("scripts.desktop_bridge.subprocess.run", return_value=mock_proc2):
            res2 = desktop_bridge.run_desktop_command(["status"])
            self.assertFalse(res2["ok"])
            self.assertIn("error", res2)
            self.assertIn("raw error text", res2["error"]["message"])


if __name__ == "__main__":
    unittest.main()
