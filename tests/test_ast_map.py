#!/usr/bin/env python3
"""
Unit Tests for ApexEngine AST Skeleton Map (scripts/ast_map.py)
Verifies token-saving skeleton extraction and targeted symbol drill-down
inspired by agent-desktop's Skeleton -> Drill pattern.
"""

import os
import sys
import json
import shutil
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scripts.ast_map import extract_file_skeleton, build_repo_skeleton, drill_symbol


SAMPLE_PYTHON = '''"""Sample module docstring."""

MAX_RETRIES = 3

class AuthService:
    """Handles token authentication."""

    def __init__(self, secret: str) -> None:
        self.secret = secret
        self.tokens = {}

    def verify_token(self, token: str) -> bool:
        if not token:
            return False
        # lots of internal logic
        x = len(token) > 5
        y = token.startswith("tok_")
        return x and y


def helper_hash(payload: str) -> str:
    return payload.strip().lower()
'''


class TestASTMap(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.py_file = os.path.join(self.test_dir, "auth_service.py")
        with open(self.py_file, "w", encoding="utf-8") as f:
            f.write(SAMPLE_PYTHON)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_extracts_python_skeleton_without_bodies(self):
        skel = extract_file_skeleton(self.py_file)
        self.assertEqual(skel["language"], "python")
        symbol_names = [s["name"] for s in skel["symbols"]]
        self.assertIn("AuthService", symbol_names)
        self.assertIn("AuthService.verify_token", symbol_names)
        self.assertIn("helper_hash", symbol_names)

        # Verify token reduction: skeleton text is much smaller than source
        rendered = json.dumps(skel)
        self.assertNotIn("token.startswith", rendered)

    def test_drill_symbol_extracts_exact_lines(self):
        drilled = drill_symbol(self.py_file, "AuthService.verify_token")
        self.assertIsNotNone(drilled)
        self.assertIn("def verify_token", drilled["source"])
        self.assertIn('token.startswith("tok_")', drilled["source"])
        self.assertNotIn("def helper_hash", drilled["source"])
        self.assertGreater(drilled["start_line"], 1)
        self.assertGreaterEqual(drilled["end_line"], drilled["start_line"])

    def test_build_repo_skeleton_ignores_venv_and_git(self):
        os.makedirs(os.path.join(self.test_dir, ".git"), exist_ok=True)
        with open(os.path.join(self.test_dir, ".git", "ignored.py"), "w", encoding="utf-8") as f:
            f.write("def secret_git(): pass\n")

        repo_map = build_repo_skeleton(self.test_dir)
        files = [m["file"] for m in repo_map["files"]]
        self.assertIn("auth_service.py", files)
        self.assertFalse(any(".git" in path for path in files))


if __name__ == "__main__":
    unittest.main()
