#!/usr/bin/env python3
"""
ApexEngine Dependency & Import Guard (dep_guard.py)
Audits Python source files to detect hallucinated packages and unresolvable imports.
Zero external dependencies: Python 3.8+ standard library only.
"""

import os
import sys
import ast
import re
import argparse
from pathlib import Path
from typing import Set, List, Tuple, Dict

# Fallback stdlib module set for Python 3.8/3.9 compatibility
FALLBACK_STDLIB = {
    "abc", "argparse", "ast", "asyncio", "base64", "binascii", "bisect", "bz2",
    "calendar", "cgi", "cmath", "cmd", "code", "codecs", "collections", "colorsys",
    "compileall", "concurrent", "configparser", "contextlib", "contextvars", "copy",
    "copyreg", "crypt", "csv", "ctypes", "curses", "dataclasses", "datetime", "dbm",
    "decimal", "difflib", "dis", "distutils", "doctest", "email", "encodings", "ensurepip",
    "enum", "errno", "faulthandler", "fcntl", "filecmp", "fileinput", "fnmatch", "fractions",
    "ftplib", "functools", "gc", "getopt", "getpass", "gettext", "glob", "graphlib",
    "gzip", "hashlib", "heapq", "hmac", "html", "http", "idlelib", "imaplib", "imghdr",
    "imp", "importlib", "inspect", "io", "ipaddress", "itertools", "json", "keyword",
    "lib2to3", "linecache", "locale", "logging", "lzma", "mailbox", "mailcap", "marshal",
    "math", "mimetypes", "mmap", "modulefinder", "msilib", "msvcrt", "multiprocessing",
    "netrc", "nntplib", "numbers", "operator", "optparse", "os", "ossaudiodev", "parser",
    "pathlib", "pdb", "pickle", "pickletools", "pipes", "pkgutil", "platform", "plistlib",
    "poplib", "posix", "pprint", "profile", "pstats", "pty", "pwd", "py_compile", "pyclbr",
    "pydoc", "queue", "quopri", "random", "re", "readline", "reprlib", "resource", "rlcompleter",
    "runpy", "sched", "secrets", "select", "selectors", "shelve", "shlex", "shutil", "signal",
    "site", "smtpd", "smtplib", "sndhdr", "socket", "socketserver", "spwd", "sqlite3",
    "ssl", "stat", "statistics", "string", "stringprep", "struct", "subprocess", "sunau",
    "symbol", "symtable", "sys", "sysconfig", "syslog", "tabnanny", "tarfile", "telnetlib",
    "tempfile", "termios", "test", "textwrap", "threading", "time", "timeit", "tkinter",
    "token", "tokenize", "trace", "traceback", "tracemalloc", "tty", "turtle", "turtledemo",
    "types", "typing", "unicodedata", "unittest", "urllib", "uu", "uuid", "venv",
    "warnings", "wave", "weakref", "webbrowser", "winreg", "winsound", "wsgiref", "xdrlib",
    "xml", "xmlrpc", "zipapp", "zipfile", "zipimport", "zlib", "zoneinfo"
}


def get_stdlib_modules() -> Set[str]:
    """Returns the set of valid Python standard library module names."""
    if hasattr(sys, "stdlib_module_names"):
        return set(sys.stdlib_module_names)
    return FALLBACK_STDLIB


def get_local_modules(target_dir: str) -> Set[str]:
    """Finds all local .py module names and package directories."""
    modules = set()
    for root, dirs, files in os.walk(target_dir):
        # Exclude hidden and venv directories
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in {"venv", "env", "node_modules", "__pycache__"}]
        for f in files:
            if f.endswith(".py"):
                name = os.path.splitext(f)[0]
                modules.add(name)
        for d in dirs:
            modules.add(d)
    return modules


NODE_BUILTINS = {
    "assert", "async_hooks", "buffer", "child_process", "cluster", "console",
    "constants", "crypto", "dgram", "diagnostics_channel", "dns", "domain",
    "events", "fs", "http", "http2", "https", "inspector", "module", "net",
    "os", "path", "perf_hooks", "process", "punycode", "querystring", "readline",
    "repl", "stream", "string_decoder", "timers", "tls", "trace_events", "tty",
    "url", "util", "v8", "vm", "wasi", "worker_threads", "zlib"
}

JS_TS_EXTENSIONS = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}


def get_npm_declared_dependencies(target_dir: str) -> Set[str]:
    """Parses package.json for dependencies and devDependencies."""
    declared: Set[str] = set()
    pkg_file = os.path.join(target_dir, "package.json")
    if not os.path.isfile(pkg_file):
        return declared
    try:
        import json
        with open(pkg_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        for section in ("dependencies", "devDependencies", "peerDependencies"):
            sec_data = data.get(section)
            if isinstance(sec_data, dict):
                declared.update(sec_data.keys())
    except Exception:
        return declared
    return declared


def _extract_js_pkg_from_line(line: str, import_regex: "re.Pattern[str]") -> str:
    """Extracts normalized top-level NPM package name from a single JS/TS line."""
    stripped = line.strip()
    if stripped.startswith(("//", "/*", "*")):
        return ""
    match = import_regex.search(line)
    if not match:
        return ""
    pkg = match.group(1).strip()
    if pkg.startswith((".", "/", "@/", "~/")):
        return ""
    if pkg.startswith("@"):
        parts = pkg.split("/")
        top_pkg = "/".join(parts[:2]) if len(parts) >= 2 else pkg
    else:
        top_pkg = pkg.split("/")[0]
    return top_pkg[5:] if top_pkg.startswith("node:") else top_pkg


def extract_js_ts_imports(file_path: str) -> List[Tuple[str, int]]:
    """Extracts non-relative imported package names from JS/TS files."""
    imports: List[Tuple[str, int]] = []
    import_regex = re.compile(r"""(?:import\s+(?:[\w*\s{},]*\s+from\s+)?|require\s*\(\s*)["']([^"']+)["']""")
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            for lineno, line in enumerate(f, 1):
                top_pkg = _extract_js_pkg_from_line(line, import_regex)
                if top_pkg:
                    imports.append((top_pkg, lineno))
    except Exception:
        return []
    return imports


def _normalize_dep_name(spec: str) -> str:
    """Normalizes a Python requirement specifier to its package name."""
    return re.split(r"[><=~;\[]", spec)[0].strip().replace("-", "_").lower()


def _parse_requirements_txt(req_file: str) -> Set[str]:
    """Parses package names from a requirements.txt file."""
    declared: Set[str] = set()
    if not os.path.isfile(req_file):
        return declared
    try:
        with open(req_file, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    pkg = _normalize_dep_name(stripped)
                    if pkg:
                        declared.add(pkg)
    except (OSError, UnicodeDecodeError):
        return declared
    return declared


def _parse_pyproject_tomllib(content: str) -> Set[str]:
    """Parses dependencies from pyproject.toml using stdlib tomllib (Python 3.11+)."""
    import tomllib
    data = tomllib.loads(content)
    declared: Set[str] = set()
    project = data.get("project", {})
    for dep in project.get("dependencies", []):
        pkg = _normalize_dep_name(dep)
        if pkg:
            declared.add(pkg)
    for group in project.get("optional-dependencies", {}).values():
        for dep in group:
            pkg = _normalize_dep_name(dep)
            if pkg:
                declared.add(pkg)
    for dep in data.get("tool", {}).get("poetry", {}).get("dependencies", {}).keys():
        if dep.lower() != "python":
            declared.add(dep.replace("-", "_").lower())
    return declared


def _extract_poetry_key(line: str) -> str:
    """Extracts package name from a [tool.poetry.dependencies] line."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return ""
    key = stripped.split("=")[0].strip().strip('"\'')
    return key.replace("-", "_").lower() if key.lower() != "python" else ""


def _parse_pyproject_regex(content: str) -> Set[str]:
    """Regex fallback parser for pyproject.toml on Python < 3.11."""
    declared: Set[str] = set()
    dep_block = re.search(r"dependencies\s*=\s*\[(.*?)\]", content, re.DOTALL)
    if dep_block:
        for item in re.findall(r'["\']([^"\']+)["\']', dep_block.group(1)):
            pkg = _normalize_dep_name(item)
            if pkg:
                declared.add(pkg)
    poetry_block = re.search(r"\[tool\.poetry\.dependencies\](.*?)(?=\n\[|\Z)", content, re.DOTALL)
    if poetry_block:
        for line in poetry_block.group(1).splitlines():
            pkg = _extract_poetry_key(line)
            if pkg:
                declared.add(pkg)
    return declared


def get_declared_dependencies(target_dir: str) -> Set[str]:
    """Parses requirements.txt or pyproject.toml if present."""
    declared = _parse_requirements_txt(os.path.join(target_dir, "requirements.txt"))
    pyproject_file = os.path.join(target_dir, "pyproject.toml")
    if not os.path.isfile(pyproject_file):
        return declared
    try:
        with open(pyproject_file, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        try:
            declared.update(_parse_pyproject_tomllib(content))
        except Exception:
            declared.update(_parse_pyproject_regex(content))
    except (OSError, UnicodeDecodeError):
        return declared
    return declared


def extract_imports_from_file(file_path: str) -> List[Tuple[str, int]]:
    """Extracts top-level imported module names and line numbers via AST."""
    imports = []
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            tree = ast.parse(f.read(), filename=file_path)
    except Exception:
        return []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_pkg = alias.name.split(".")[0]
                imports.append((top_pkg, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                top_pkg = node.module.split(".")[0]
                imports.append((top_pkg, node.lineno))
    return imports


def _is_local_py_module(mod_name: str, target_dir: str, file_dir: str) -> bool:
    """Checks in O(1) stat calls whether mod_name resolves to a local module or package."""
    for base in (target_dir, file_dir, os.path.join(target_dir, "src"), os.path.join(target_dir, "scripts")):
        if os.path.isfile(os.path.join(base, f"{mod_name}.py")) or os.path.isdir(os.path.join(base, mod_name)):
            return True
    return False


def _is_js_ts_ext(ext: str) -> bool:
    return ext in JS_TS_EXTENSIONS


def _check_py_file(
    full_path: str,
    rel_path: str,
    target_dir: str,
    valid_py_names: Set[str],
    check_local_stat: bool,
) -> List[str]:
    """Checks a single Python file for unresolvable imports."""
    violations: List[str] = []
    file_dir = os.path.dirname(full_path)
    for mod_name, lineno in extract_imports_from_file(full_path):
        if mod_name.lower() not in valid_py_names and mod_name not in valid_py_names:
            if check_local_stat and _is_local_py_module(mod_name, target_dir, file_dir):
                continue
            violations.append(f"{rel_path}:{lineno} - Unresolvable/hallucinated Python import: '{mod_name}'")
    return violations


def _check_js_file(full_path: str, rel_path: str, valid_npm_names: Set[str]) -> List[str]:
    """Checks a single JS/TS file for unresolvable NPM imports."""
    violations: List[str] = []
    for pkg_name, lineno in extract_js_ts_imports(full_path):
        if pkg_name not in valid_npm_names:
            violations.append(
                f"{rel_path}:{lineno} - Unresolvable/hallucinated NPM import: '{pkg_name}' (missing from package.json)"
            )
    return violations


def check_file(
    file_path: str,
    target_dir: str,
    allowed_extra: Set[str] = None,
    _context: Dict[str, Set[str]] = None,
) -> List[str]:
    """Fast single-file import verification (< 20ms, no full-repo walk)."""
    full_path = file_path if os.path.isabs(file_path) else os.path.join(target_dir, file_path)
    ext = os.path.splitext(full_path)[1].lower()
    if (ext != ".py" and not _is_js_ts_ext(ext)) or not os.path.isfile(full_path):
        return []

    extra = allowed_extra or set()
    rel_path = os.path.relpath(full_path, target_dir)

    if ext == ".py":
        if _context is not None:
            return _check_py_file(full_path, rel_path, target_dir, _context["py"], False)
        valid_py = get_stdlib_modules().union(get_declared_dependencies(target_dir)).union(extra)
        return _check_py_file(full_path, rel_path, target_dir, valid_py, True)

    if _context is not None:
        return _check_js_file(full_path, rel_path, _context["npm"])
    valid_npm = NODE_BUILTINS.union(get_npm_declared_dependencies(target_dir)).union(extra)
    return _check_js_file(full_path, rel_path, valid_npm)


def check_directory(target_dir: str, allowed_extra: Set[str] = None) -> List[str]:
    """Scans target_dir and returns list of violation strings for Python and JS/TS."""
    extra = allowed_extra or set()
    valid_py_names = get_stdlib_modules().union(get_local_modules(target_dir)).union(get_declared_dependencies(target_dir)).union(extra)
    valid_npm_names = NODE_BUILTINS.union(get_npm_declared_dependencies(target_dir)).union(extra)
    ctx = {"py": valid_py_names, "npm": valid_npm_names}

    ignored = {"venv", "env", "node_modules", "__pycache__", "dist", "build"}
    violations: List[str] = []
    for root, dirs, files in os.walk(target_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ignored]
        for fname in files:
            violations.extend(check_file(os.path.join(root, fname), target_dir, allowed_extra=extra, _context=ctx))
    return violations


def main(argv=None) -> int:
    """CLI Entrypoint for dep_guard.py."""
    if argv is None:
        argv = sys.argv[1:]

    parser = argparse.ArgumentParser(description="ApexEngine Dependency & Import Guard")
    parser.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    parser.add_argument("--allow", default="", help="Comma-separated allowed extra modules")

    args = parser.parse_args(argv)
    target_dir = os.path.abspath(args.dir)

    extra = set(filter(None, [m.strip() for m in args.allow.split(",")])) if args.allow else set()
    violations = check_directory(target_dir, allowed_extra=extra)

    if violations:
        print("\n=== DepGuard Alert: Hallucinated / Unresolvable Imports Detected ===", file=sys.stderr)
        for v in violations:
            print(f"  ❌ {v}", file=sys.stderr)
        print("\nFix missing imports or add them to requirements.txt before continuing.\n", file=sys.stderr)
        return 1

    print("=== DepGuard Approved: All imports verified against stdlib and project dependencies ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
