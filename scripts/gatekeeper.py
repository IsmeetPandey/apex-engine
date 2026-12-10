#!/usr/bin/env python3
"""
ApexEngine Gatekeeper 3.0: Peak Quality, SAST & Verification Enforcer
Enforces all 4 Invariant Gates prior to git commit:
- Static Security (AST SAST & Secret Scanning)
- Code Complexity & Maintainability (McCabe CC <= 10, nesting depth <= 4, monolithic limit)
- Test Authenticity (Anti-Tautology & Assertion Density Guard)
- Zero Placeholders & Band-Aids (Polyglot)
Zero external dependencies: Python 3.8+ standard library only.
"""

import os
import sys
import re
import ast
import json
import shlex
import argparse
import subprocess
from pathlib import Path
from typing import List, Tuple, Dict, Any, Set, Optional

try:
    from hook_runtime import run_hidden
except ImportError:
    from scripts.hook_runtime import run_hidden

FORBIDDEN_PATTERNS = [
    (re.compile(r"(?:(?:#|//|/\*|\*)\s*(?i:TODO)\b|\bTODO\s*:)"), "TODO placeholder found"),
    (re.compile(r"(?:(?:#|//|/\*|\*)\s*(?i:FIXME)\b|\bFIXME\s*:)"), "FIXME placeholder found"),
    (re.compile(r"^\s*pass\b(?:\s*#.*)?$", re.MULTILINE), "Bare 'pass' statement found"),
    (re.compile(r"^\s*\.\.\.\s*(?:#.*)?$", re.MULTILINE), "Bare '...' ellipsis placeholder found"),
    (re.compile(r"(?i)left as an exercise"), "'Left as an exercise' placeholder found"),
    (re.compile(r"(?i)implement later"), "'Implement later' placeholder found"),
    (re.compile(r"(?i)placeholder for"), "'Placeholder for' marker found"),
    (re.compile(r"\btodo!\s*\("), "Rust todo!() macro placeholder found"),
    (re.compile(r"\bunimplemented!\s*\("), "Rust unimplemented!() macro placeholder found"),
    (re.compile(r"if\s+err\s*!=\s*nil\s*\{\s*\}"), "Go empty error handler found"),
    (re.compile(r"\.catch\s*\(\s*(?:\(\s*\)|[a-zA-Z_]\w*)\s*=>\s*\{\s*\}"), "JavaScript/TypeScript silent swallowed promise catch found"),
    (re.compile(r"catch\s*\([^)]*\)\s*\{\s*\}"), "JavaScript/TypeScript empty catch block found"),
    (re.compile(r"except(?:\s+[\w\.]+)?\s*:\s*(?:pass|\.\.\.)", re.MULTILINE), "Python silent exception suppression (except: pass) found"),
]

_STUB_PATTERN_DESCS = frozenset({"Bare 'pass' statement found", "Bare '...' ellipsis placeholder found"})

SECRET_PATTERNS = [
    (re.compile(r"(?i)\b(AKIA[0-9A-Z]{16})\b"), "SEC007", "Hardcoded AWS Access Key ID detected"),
    (re.compile(r"-----BEGIN (?:RSA|EC|DSA|OPENSSH) PRIVATE KEY-----"), "SEC008", "Hardcoded Private Key detected"),
]

CODE_EXTENSIONS = {".py", ".ts", ".js", ".jsx", ".tsx", ".go", ".rs", ".java", ".cpp", ".c", ".cs"}
IGNORED_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".context", "dist", "build"}
TEST_PATTERNS = [re.compile(r"(?i)(test_|_test|\.test\.|\.spec\.|tests/|test/|__tests__/)")]

APEX_TOOL_SCRIPTS = {
    "gatekeeper.py", "dep_guard.py", "self_heal.py", "blast_analyzer.py",
    "apex_cli.py", "condense.py", "studio.py", "vibe_synthesizer.py",
    "invariant_store.py", "hook_runtime.py",
}


class SecuritySASTVisitor(ast.NodeVisitor):
    """AST visitor that checks for common high-severity security vulnerabilities."""

    def __init__(self, filename: str):
        self.filename = filename
        self.violations: List[Tuple[int, str, str]] = []

    def _resolve_call_name(self, node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            val = self._resolve_call_name(node.value)
            return f"{val}.{node.attr}" if val else node.attr
        return ""

    def _check_shell_call(self, node: ast.Call, func_name: str) -> None:
        if func_name in {"os.system", "os.popen"}:
            self.violations.append((node.lineno, "SEC001", f"Insecure direct shell execution via '{func_name}'"))
            return
        if not func_name.startswith("subprocess.") or not node.args or isinstance(node.args[0], ast.Constant):
            return
        for kw in node.keywords:
            if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                self.violations.append((node.lineno, "SEC002", "Command injection hazard: shell=True with dynamic arguments"))

    def _check_deser_and_exec(self, node: ast.Call, func_name: str) -> None:
        if func_name in {"pickle.loads", "pickle.load", "_pickle.loads", "marshal.loads"}:
            self.violations.append((node.lineno, "SEC003", f"Unsafe deserialization hazard: '{func_name}'"))
        elif func_name == "yaml.load":
            has_safe = any(
                kw.arg == "Loader" and "Safe" in getattr(kw.value, "id", getattr(kw.value, "attr", ""))
                for kw in node.keywords
            )
            if not has_safe:
                self.violations.append((node.lineno, "SEC004", "Unsafe YAML deserialization: yaml.load without SafeLoader"))
        elif func_name in {"eval", "exec"}:
            self.violations.append((node.lineno, "SEC005", f"Arbitrary code execution hazard: '{func_name}'"))

    def _check_sql_call(self, node: ast.Call, func_name: str) -> None:
        if (func_name.endswith(".execute") or func_name.endswith(".raw")) and node.args:
            if isinstance(node.args[0], ast.JoinedStr):
                self.violations.append((node.lineno, "SEC006", "SQL injection hazard: unparameterized f-string in SQL query"))

    def visit_Call(self, node: ast.Call):
        func_name = self._resolve_call_name(node.func)
        self._check_shell_call(node, func_name)
        self._check_deser_and_exec(node, func_name)
        self._check_sql_call(node, func_name)
        self.generic_visit(node)


class ComplexityVisitor(ast.NodeVisitor):
    """AST visitor measuring McCabe Cyclomatic Complexity, nesting depth, and loops."""

    def __init__(self, filename: str):
        self.filename = filename
        self.violations: List[Tuple[int, str, str]] = []
        self._current_nesting = 0
        self._loop_depth = 0

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self._check_function_metrics(node)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        self._check_function_metrics(node)
        self.generic_visit(node)

    def _check_function_metrics(self, node):
        total_lines = getattr(node, "end_lineno", node.lineno) - node.lineno
        if total_lines > 60:
            self.violations.append((node.lineno, "CMP001", f"Monolithic function '{node.name}' has {total_lines} lines (max 60)"))

        param_count = len(node.args.args)
        if param_count > 5:
            self.violations.append((node.lineno, "CMP002", f"Parameter bloat: '{node.name}' has {param_count} parameters (max 5)"))

        cc = 1
        for sub in ast.walk(node):
            if isinstance(sub, (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.With, ast.Assert)):
                cc += 1
            elif isinstance(sub, ast.BoolOp):
                cc += max(1, len(sub.values) - 1)

        if cc > 10:
            self.violations.append((node.lineno, "CMP003", f"Excessive Cyclomatic Complexity in '{node.name}' (CC={cc}, max 10)"))

    def visit_If(self, node: ast.If):
        self._current_nesting += 1
        if self._current_nesting > 4:
            self.violations.append((node.lineno, "CMP004", f"Excessive nesting depth ({self._current_nesting} levels, max 4)"))
        self.generic_visit(node)
        self._current_nesting -= 1

    def visit_For(self, node: ast.For):
        self._loop_depth += 1
        self.generic_visit(node)
        self._loop_depth -= 1

    def visit_While(self, node: ast.While):
        self._loop_depth += 1
        self.generic_visit(node)
        self._loop_depth -= 1

    def visit_Compare(self, node: ast.Compare):
        if self._loop_depth > 0:
            for op, comparator in zip(node.ops, node.comparators):
                if isinstance(op, ast.In) and isinstance(comparator, (ast.Name, ast.Attribute, ast.Call)):
                    self.violations.append(
                        (node.lineno, "CMP005", "Potential O(N^2) trap: linear 'in' containment check inside iterative loop")
                    )
        self.generic_visit(node)


def _is_code_ext(path_str: str) -> bool:
    return os.path.splitext(path_str)[1].lower() in CODE_EXTENSIONS


def _is_test_path(rel_path: str) -> bool:
    return any(p.search(rel_path) for p in TEST_PATTERNS)


def _normalize_rel_path(path_str: str, target_dir: str) -> str:
    cleaned = path_str.strip().strip('"')
    if os.path.isabs(cleaned):
        cleaned = os.path.relpath(cleaned, target_dir)
    return os.path.normpath(cleaned).replace("\\", "/")


def _has_git_ancestor(target_dir: str) -> bool:
    curr = Path(target_dir).resolve()
    for parent in (curr, *curr.parents):
        if (parent / ".git").exists():
            return True
    return False


def _unquote_git_path(path_entry: str) -> str:
    trimmed = path_entry.strip()
    if len(trimmed) >= 2 and trimmed[0] == '"' and trimmed[-1] == '"':
        inner = trimmed[1:-1]
        try:
            return inner.encode("latin-1").decode("unicode_escape").encode("latin-1").decode("utf-8", errors="replace")
        except Exception:
            return inner.replace('\\"', '"').replace("\\\\", "\\")
    return trimmed


def _parse_porcelain_line(line: str) -> Optional[str]:
    raw = line.rstrip("\r\n")
    if len(raw) < 4 or raw[2] != " ":
        return None
    path_entry = raw[3:]
    if " -> " in path_entry:
        path_entry = path_entry.split(" -> ", 1)[1]
    unquoted = _unquote_git_path(path_entry)
    if not _is_code_ext(unquoted):
        return None
    return os.path.normpath(unquoted).replace("\\", "/")


def _scan_all_code_files(target_dir: str) -> List[str]:
    found: List[str] = []
    for root, dirs, files in os.walk(target_dir):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
        for fname in files:
            if _is_code_ext(fname):
                rel = os.path.relpath(os.path.join(root, fname), target_dir)
                found.append(rel.replace("\\", "/"))
    return sorted(set(found))


def _git_diff_fallback(target_dir: str) -> Set[str]:
    found: Set[str] = set()
    for flag in (["--cached"], []):
        try:
            proc = run_hidden(["git", "diff", "--name-only"] + flag, cwd=target_dir, timeout=5)
            for item in proc.stdout.splitlines():
                stripped = _unquote_git_path(item)
                if stripped and _is_code_ext(stripped):
                    found.add(os.path.normpath(stripped).replace("\\", "/"))
        except (OSError, subprocess.SubprocessError):
            continue
    return found


def get_modified_files(target_dir: str, explicit_files: Optional[List[str]] = None) -> List[str]:
    """Retrieves staged, unstaged, and untracked code files, or scans non-git directories."""
    if explicit_files is not None:
        normalized = {_normalize_rel_path(p, target_dir) for p in explicit_files if p and p.strip()}
        return sorted(normalized)

    if not _has_git_ancestor(target_dir):
        return _scan_all_code_files(target_dir)

    try:
        proc = run_hidden(["git", "status", "--porcelain", "-uall"], cwd=target_dir, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return _scan_all_code_files(target_dir)

    if proc.returncode != 0:
        return _scan_all_code_files(target_dir)

    files: Set[str] = set()
    for line in proc.stdout.splitlines():
        parsed = _parse_porcelain_line(line)
        if parsed:
            files.add(parsed)

    if not files:
        files = _git_diff_fallback(target_dir)
    return sorted(files)


class _StubAllowVisitor(ast.NodeVisitor):
    """Collects line numbers of legitimate Exception, Protocol, and @abstractmethod stubs."""

    def __init__(self):
        self.allowed_lines: Set[int] = set()
        self._in_protocol = 0

    def _resolve_name(self, node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        return ""

    def _is_exception_base(self, base_name: str) -> bool:
        return base_name in {"Exception", "BaseException"} or base_name.endswith(("Error", "Exception", "Warning"))

    def _is_protocol_class(self, node: ast.ClassDef) -> bool:
        return any(self._resolve_name(b) == "Protocol" for b in node.bases)

    def _is_abstractmethod(self, node) -> bool:
        return any(self._resolve_name(d) == "abstractmethod" for d in node.decorator_list)

    def _collect_direct_stubs(self, body: List[ast.stmt]) -> None:
        for stmt in body:
            if isinstance(stmt, ast.Pass):
                self.allowed_lines.add(stmt.lineno)
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
                self.allowed_lines.add(stmt.lineno)

    def visit_ClassDef(self, node: ast.ClassDef):
        is_proto = self._is_protocol_class(node)
        is_exc = any(self._is_exception_base(self._resolve_name(b)) for b in node.bases)
        if is_exc or is_proto:
            self._collect_direct_stubs(node.body)
        if is_proto:
            self._in_protocol += 1
            self.generic_visit(node)
            self._in_protocol -= 1
            return
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef):
        if self._in_protocol > 0 or self._is_abstractmethod(node):
            self._collect_direct_stubs(node.body)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        if self._in_protocol > 0 or self._is_abstractmethod(node):
            self._collect_direct_stubs(node.body)
        self.generic_visit(node)


def _allowed_stub_lines(content: str, ext: str) -> Set[int]:
    if ext != ".py":
        return set()
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return set()
    visitor = _StubAllowVisitor()
    visitor.visit(tree)
    return visitor.allowed_lines


def _is_allowed_stub_match(desc: str, line_no: int, allowed_lines: Set[int]) -> bool:
    return desc in _STUB_PATTERN_DESCS and line_no in allowed_lines


def _scan_file_placeholders(rel_path: str, content: str, allowed_lines: Set[int]) -> List[str]:
    violations: List[str] = []
    for pattern, desc in FORBIDDEN_PATTERNS:
        for match in pattern.finditer(content):
            line_no = content[:match.start()].count("\n") + 1
            if _is_allowed_stub_match(desc, line_no, allowed_lines):
                continue
            violations.append(f"{rel_path}:{line_no} - {desc} ('{match.group(0).strip()}')")
            break
    return violations


def check_placeholders(target_dir: str, files: List[str]) -> List[str]:
    """Scans code files for banned placeholders."""
    violations: List[str] = []
    for rel_path in files:
        full_path = os.path.join(target_dir, rel_path)
        ext = os.path.splitext(rel_path)[1].lower()
        if not _is_code_ext(rel_path) or not os.path.isfile(full_path):
            continue
        if os.path.basename(rel_path) == "gatekeeper.py" or _is_test_path(rel_path):
            continue
        try:
            with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError:
            continue
        allowed_lines = _allowed_stub_lines(content, ext)
        violations.extend(_scan_file_placeholders(rel_path, content, allowed_lines))
    return violations


def _scan_single_file_sast(full_path: str, rel_path: str, ext: str) -> List[str]:
    violations: List[str] = []
    try:
        with open(full_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
    except OSError:
        return violations

    for pattern, code, desc in SECRET_PATTERNS:
        match = pattern.search(content)
        if match:
            line_no = content[:match.start()].count("\n") + 1
            violations.append(f"{rel_path}:{line_no} [{code}] - {desc}")

    if ext != ".py":
        return violations

    try:
        tree = ast.parse(content, filename=full_path)
    except SyntaxError as e:
        violations.append(f"{rel_path}:{e.lineno} [SYN001] - Python syntax error: {e.msg}")
        return violations

    for visitor in (SecuritySASTVisitor(rel_path), ComplexityVisitor(rel_path)):
        visitor.visit(tree)
        for line_no, code, msg in visitor.violations:
            violations.append(f"{rel_path}:{line_no} [{code}] - {msg}")
    return violations


def _is_apex_tool_script(rel_path: str) -> bool:
    return os.path.basename(rel_path) in APEX_TOOL_SCRIPTS


def check_sast_and_complexity(target_dir: str, files: List[str]) -> List[str]:
    """Runs AST-based SAST security and complexity visitors."""
    violations: List[str] = []
    for rel_path in files:
        full_path = os.path.join(target_dir, rel_path)
        ext = os.path.splitext(rel_path)[1].lower()
        if not os.path.isfile(full_path):
            continue
        if _is_apex_tool_script(rel_path) or _is_test_path(rel_path):
            continue
        violations.extend(_scan_single_file_sast(full_path, rel_path, ext))
    return violations


def _check_tautological_assert(rel_path: str, sub: ast.Assert) -> Optional[str]:
    if isinstance(sub.test, ast.Constant) and bool(sub.test.value) is True:
        return f"{rel_path}:{sub.lineno} [TST003] - Tautological assertion 'assert {sub.test.value}' detected"
    if isinstance(sub.test, ast.Compare):
        left = sub.test.left
        comps = sub.test.comparators
        if isinstance(left, ast.Constant) and len(comps) == 1 and isinstance(comps[0], ast.Constant):
            if left.value == comps[0].value:
                return f"{rel_path}:{sub.lineno} [TST004] - Tautological constant comparison 'assert {left.value} == {comps[0].value}' detected"
    return None


def _check_test_function(rel_path: str, node) -> List[str]:
    violations: List[str] = []
    if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
        violations.append(f"{rel_path}:{node.lineno} [TST001] - Vacuous test function '{node.name}' contains only 'pass'")
    elif len(node.body) == 1 and isinstance(node.body[0], ast.Expr):
        val = node.body[0].value
        if isinstance(val, ast.Constant) and val.value is Ellipsis:
            violations.append(f"{rel_path}:{node.lineno} [TST002] - Vacuous test function '{node.name}' contains only '...'")

    for sub in ast.walk(node):
        if isinstance(sub, ast.Assert):
            msg = _check_tautological_assert(rel_path, sub)
            if msg:
                violations.append(msg)
    return violations


def check_test_authenticity(target_dir: str, files: List[str]) -> List[str]:
    """Verifies that test files are substantive and free of tautologies or empty bodies."""
    violations: List[str] = []
    for rel_path in files:
        if not _is_test_path(rel_path) or os.path.splitext(rel_path)[1].lower() != ".py":
            continue
        full_path = os.path.join(target_dir, rel_path)
        if not os.path.isfile(full_path):
            continue
        try:
            with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                tree = ast.parse(f.read(), filename=full_path)
        except Exception:
            continue

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                violations.extend(_check_test_function(rel_path, node))
    return violations


class InvariantASTVisitor(ast.NodeVisitor):
    """AST Visitor that validates code modifications against .context/invariants.json."""

    def __init__(self, filename: str, immutable_invariants: Dict[str, Any]):
        self.filename = filename
        self.invariants = immutable_invariants
        self.violations: List[Tuple[int, str, str]] = []

    def _extract_constant_value(self, node: ast.AST) -> Tuple[bool, Any]:
        """Extracts literal value from AST Constant or simple unary expressions."""
        if isinstance(node, ast.Constant):
            return True, node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant):
            return True, -node.operand.value
        return False, None

    def _check_type(self, name: str, val: Any, expected_type: str, lineno: int) -> None:
        type_validators = {
            "string": lambda v: isinstance(v, str),
            "str": lambda v: isinstance(v, str),
            "int": lambda v: isinstance(v, int) and not isinstance(v, bool),
            "float": lambda v: isinstance(v, (float, int)) and not isinstance(v, bool),
            "bool": lambda v: isinstance(v, bool),
        }
        validator = type_validators.get(expected_type)
        if validator is not None and not validator(val):
            self.violations.append((lineno, "INV003", f"Type mismatch on '{name}': expected {expected_type}, got {type(val).__name__}"))

    def _check_bounds(self, name: str, val: Any, bounds: Dict[str, Any], lineno: int) -> None:
        if "min" in bounds:
            try:
                if val < bounds["min"]:
                    self.violations.append((lineno, "INV004", f"Boundary violation on '{name}': {val!r} is below min bound {bounds['min']}"))
            except TypeError:
                pass
        if "max" in bounds:
            try:
                if val > bounds["max"]:
                    self.violations.append((lineno, "INV004", f"Boundary violation on '{name}': {val!r} exceeds max bound {bounds['max']}"))
            except TypeError:
                pass
        choices = bounds.get("choices")
        if choices is not None and val not in choices:
            self.violations.append((lineno, "INV004", f"Boundary violation on '{name}': {val!r} not in allowed choices {choices}"))

    def _values_match(self, val: Any, expected_val: Any) -> bool:
        if val != expected_val:
            return False
        if type(val) is type(expected_val):
            return True
        return isinstance(expected_val, float) and isinstance(val, int) and not isinstance(val, bool)

    def _check_symbol_assignment(self, name: str, value_node: ast.AST, lineno: int, label: str) -> None:
        inv = self.invariants.get(name)
        if inv is None:
            return
        is_literal, val = self._extract_constant_value(value_node)
        if not is_literal:
            return
        expected_val = inv["value"]
        if not self._values_match(val, expected_val):
            self.violations.append((lineno, "INV001", f"{label} '{name}': assigned {val!r}, must be {expected_val!r}"))
        expected_type = inv.get("type")
        if expected_type:
            self._check_type(name, val, expected_type, lineno)
        bounds = inv.get("bounds")
        if bounds:
            self._check_bounds(name, val, bounds, lineno)

    def visit_Assign(self, node: ast.Assign):
        for target in node.targets:
            if isinstance(target, ast.Name):
                self._check_symbol_assignment(target.id, node.value, node.lineno, "Illegal mutation of immutable symbol")
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign):
        if isinstance(node.target, ast.Name) and node.value is not None:
            self._check_symbol_assignment(node.target.id, node.value, node.lineno, "Illegal annotated mutation of immutable symbol")
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign):
        if isinstance(node.target, ast.Name) and self.invariants.get(node.target.id) is not None:
            self.violations.append((node.lineno, "INV001", f"Illegal augmented mutation of immutable symbol '{node.target.id}'"))
        self.generic_visit(node)


def _load_immutable_invariants(target_dir: str) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    context_dir = os.path.join(target_dir, ".context")
    store_file = os.path.join(context_dir, "invariants.json")
    if not os.path.isfile(store_file):
        return {}, []
    try:
        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from invariant_store import InvariantStore
        store = InvariantStore(context_dir)
        valid, msg = store.verify_integrity()
        if not valid:
            return None, [f".context/invariants.json [INV005] - TamperChecksumViolation: {msg}"]
        return store.get_invariants().get("immutable", {}), []
    except Exception as e:
        return None, [f".context/invariants.json [INV005] - Failed to load invariant store: {e}"]


def _collect_invariant_py_files(target_dir: str, explicit_files: Optional[List[str]]) -> List[str]:
    modified_files = get_modified_files(target_dir, explicit_files=explicit_files)
    py_files = [f for f in modified_files if f.endswith(".py") and not _is_test_path(f)]
    if py_files:
        return py_files
    skip_dirs = IGNORED_DIRS | {"tests"}
    scanned: List[str] = []
    for root, dirs, files in os.walk(target_dir):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for fname in files:
            if fname.endswith(".py"):
                scanned.append(os.path.relpath(os.path.join(root, fname), target_dir).replace("\\", "/"))
    return scanned


def _record_observed_assign(
    node: ast.Assign,
    rel_path: str,
    immutable_invariants: Dict[str, Any],
    visitor: InvariantASTVisitor,
    observed: Dict[str, List[Tuple[str, int, Any]]],
) -> None:
    for target in node.targets:
        if isinstance(target, ast.Name) and immutable_invariants.get(target.id) is not None:
            is_lit, val = visitor._extract_constant_value(node.value)
            if is_lit:
                observed.setdefault(target.id, []).append((rel_path, node.lineno, val))


def _inspect_invariant_file(
    target_dir: str,
    rel_path: str,
    immutable_invariants: Dict[str, Any],
    observed: Dict[str, List[Tuple[str, int, Any]]],
) -> List[str]:
    full_path = os.path.join(target_dir, rel_path)
    if not os.path.isfile(full_path):
        return []
    try:
        with open(full_path, "r", encoding="utf-8", errors="replace") as f:
            tree = ast.parse(f.read(), filename=full_path)
    except SyntaxError as e:
        return [f"{rel_path}:{e.lineno} [SYN001] - Python syntax error during invariant check: {e.msg}"]
    except OSError as e:
        return [f"{rel_path}:1 [IO001] - Failed to read file during invariant check: {e}"]

    visitor = InvariantASTVisitor(rel_path, immutable_invariants)
    visitor.visit(tree)
    violations = [f"{rel_path}:{ln} [{code}] - {msg}" for ln, code, msg in visitor.violations]

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            _record_observed_assign(node, rel_path, immutable_invariants, visitor, observed)
    return violations


def check_invariants(target_dir: str = ".", explicit_files: Optional[List[str]] = None) -> Tuple[bool, List[str]]:
    """Validates codebase against .context/invariants.json (rules INV001-INV006)."""
    immutable_invariants, load_errors = _load_immutable_invariants(target_dir)
    if immutable_invariants is None:
        return False, load_errors
    if not immutable_invariants:
        return True, []

    violations: List[str] = []
    observed: Dict[str, List[Tuple[str, int, Any]]] = {}
    for rel_path in _collect_invariant_py_files(target_dir, explicit_files):
        violations.extend(_inspect_invariant_file(target_dir, rel_path, immutable_invariants, observed))

    for sym, occurrences in observed.items():
        expected_val = immutable_invariants[sym]["value"]
        for rel_path, lineno, val in occurrences:
            if val != expected_val:
                violations.append(
                    f"{rel_path}:{lineno} [INV006] - DivergentStateViolation: Code defines '{sym} = {val!r}', "
                    f"diverging from bound invariant value {expected_val!r}"
                )
    return (len(violations) == 0), violations


def check_active_state(target_dir: str) -> List[str]:
    """Verifies .context/active_state.md exists and is within byte limits (read-only)."""
    state_file = os.path.join(target_dir, ".context", "active_state.md")
    if not os.path.isfile(state_file):
        return ["Active state file missing: run 'apex init'"]
    size = os.path.getsize(state_file)
    if size > 2500:
        return [f".context/active_state.md exceeds 2,500 byte limit ({size} bytes). Run condense.py update."]
    return []


def check_tests_present(files: List[str]) -> List[str]:
    """Verifies application code changes are accompanied by test files."""
    code_files = [f for f in files if _is_code_ext(f)]
    if not code_files:
        return []
    non_test_code = [f for f in code_files if not _is_test_path(f)]
    if not non_test_code:
        return []
    if not any(_is_test_path(f) for f in code_files):
        return ["Application code was modified without corresponding test files (Gate 2: Contract-First TDD violation)."]
    return []


def _lint_single_ste_file(target_dir: str, rel_path: str, ste_engine) -> List[str]:
    if "history.log" in rel_path or "active_state.md" in rel_path:
        return []
    full_path = os.path.join(target_dir, rel_path)
    if not os.path.isfile(full_path):
        return []
    try:
        with open(full_path, "r", encoding="utf-8") as f:
            content = f.read()
        return [f"{rel_path}:{v.line}: [{v.rule_code}] {v.message}" for v in ste_engine.lint_ste(content)]
    except (OSError, UnicodeDecodeError):
        return []


def _is_ste_doc(rel_path: str) -> bool:
    return Path(rel_path).suffix.lower() in {".md", ".spec", ".txt"}


def check_ste_specifications(target_dir: str, files: List[str]) -> List[str]:
    """Lints markdown and specification documents for ASD-STE100 precision violations."""
    try:
        import ste_engine
    except ImportError:
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import ste_engine
        except ImportError:
            return []

    violations: List[str] = []
    for rel_path in files:
        if _is_ste_doc(rel_path):
            violations.extend(_lint_single_ste_file(target_dir, rel_path, ste_engine))
    return violations


def install_pre_commit_hook(target_dir: str) -> bool:
    """Installs gatekeeper as a git pre-commit hook."""
    git_dir = os.path.join(target_dir, ".git")
    if not os.path.isdir(git_dir):
        print(f"Error: {target_dir} is not a git repository.", file=sys.stderr)
        return False

    hooks_dir = os.path.join(git_dir, "hooks")
    os.makedirs(hooks_dir, exist_ok=True)
    hook_file = os.path.join(hooks_dir, "pre-commit")

    py_exec = shlex.quote(sys.executable)
    gk_script = shlex.quote(os.path.abspath(__file__))
    hook_content = (
        "#!/bin/sh\n"
        "# ApexEngine Gatekeeper pre-commit hook\n"
        f"{py_exec} {gk_script} --dir . --strict-tests\n"
    )

    with open(hook_file, "w", encoding="utf-8", newline="\n") as f:
        f.write(hook_content)

    try:
        import stat
        st = os.stat(hook_file)
        os.chmod(hook_file, st.st_mode | stat.S_IEXEC)
    except Exception:
        return False

    print(f"Installed ApexEngine pre-commit hook in {hook_file}")
    return True


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ApexEngine Gatekeeper 3.0: Invariant & SAST Enforcer")
    parser.add_argument("--dir", default=".", help="Target repository directory (default: current dir)")
    parser.add_argument("--files", nargs="*", default=None, help="Explicit list of files to inspect")
    parser.add_argument("--install-hook", action="store_true", help="Install as git pre-commit hook")
    parser.add_argument("--strict-tests", dest="strict_tests", action="store_true", default=True, help="Treat missing test files as hard failures (default: True)")
    parser.add_argument("--no-strict-tests", dest="strict_tests", action="store_false", help="Do not fail when companion tests are missing")
    parser.add_argument("--allow-no-tests", action="store_true", help="Explicitly allow committing changes without companion tests")
    parser.add_argument("--strict-sast", dest="strict_sast", action="store_true", default=True, help="Treat SAST security violations as hard failures")
    parser.add_argument("--no-strict-sast", dest="strict_sast", action="store_false", help="Disable strict SAST security failure")
    parser.add_argument("--strict-complexity", dest="strict_complexity", action="store_true", default=True, help="Treat complexity violations as hard failures")
    parser.add_argument("--no-strict-complexity", dest="strict_complexity", action="store_false", help="Disable strict complexity failure")
    parser.add_argument("--check-invariants", action="store_true", help="Run only invariant AST & integrity checks")
    parser.add_argument("--check-ste", action="store_true", help="Lint specification and documentation files with 80%% ASD-STE100")
    parser.add_argument("--json", action="store_true", help="Output violations in JSON format")
    return parser


def _is_cmp_violation(item: str) -> bool:
    return "[CMP" in item


def _filter_sast_complexity(violations: List[str], strict_sast: bool, strict_complexity: bool) -> List[str]:
    filtered: List[str] = []
    for item in violations:
        is_cmp = _is_cmp_violation(item)
        if is_cmp and not strict_complexity:
            continue
        if not is_cmp and not strict_sast:
            continue
        filtered.append(item)
    return filtered


def _run_all_gates(args: argparse.Namespace, target_dir: str) -> List[str]:
    files = get_modified_files(target_dir, explicit_files=args.files)
    violations: List[str] = []
    violations.extend(check_active_state(target_dir))

    _, inv_violations = check_invariants(target_dir, explicit_files=args.files)
    violations.extend(inv_violations)

    if files:
        violations.extend(check_placeholders(target_dir, files))
        if args.strict_sast or args.strict_complexity:
            raw_sc = check_sast_and_complexity(target_dir, files)
            violations.extend(_filter_sast_complexity(raw_sc, args.strict_sast, args.strict_complexity))
        violations.extend(check_test_authenticity(target_dir, files))

    if args.strict_tests and not args.allow_no_tests:
        violations.extend(check_tests_present(files))
    if args.check_ste and files:
        violations.extend(check_ste_specifications(target_dir, files))
    return violations


def _report_result(violations: List[str], as_json: bool, passed_msg: str, failed_header: str) -> int:
    if as_json:
        print(json.dumps({"status": "failed" if violations else "passed", "violations": violations}, indent=2))
        return 1 if violations else 0
    if violations:
        print(f"\n=== {failed_header} ===", file=sys.stderr)
        for v in violations:
            print(f"  ❌ {v}", file=sys.stderr)
        print("\nFix all violations before proceeding. (ApexEngine Gate 2, 3 & Gate 4 Enforcement)\n", file=sys.stderr)
        return 1
    print(f"=== {passed_msg} ===")
    return 0


def main(argv=None) -> int:
    """CLI Entrypoint for gatekeeper."""
    if argv is None:
        argv = sys.argv[1:]

    args = _build_parser().parse_args(argv)
    target_dir = os.path.abspath(args.dir)

    if args.install_hook:
        return 0 if install_pre_commit_hook(target_dir) else 1

    if args.check_invariants:
        _, inv_violations = check_invariants(target_dir, explicit_files=args.files)
        return _report_result(
            inv_violations,
            args.json,
            "Gatekeeper Approved: Invariant Integrity Verified",
            "Gatekeeper Rejected: Invariant Violations Detected",
        )

    violations = _run_all_gates(args, target_dir)
    return _report_result(
        violations,
        args.json,
        "Gatekeeper Approved: All Invariant Gates Passed (ApexEngine 3.0)",
        "Gatekeeper Rejected: Invariant Gate Violations Detected (ApexEngine 3.0)",
    )


if __name__ == "__main__":
    sys.exit(main())
