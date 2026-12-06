#!/usr/bin/env python3
"""
ApexEngine AST Skeleton Map (ast_map.py)
Implements Skeleton -> Drill codebase navigation inspired by agent-desktop:
- `extract_file_skeleton`: Maps classes, methods, functions & line ranges (85-90% token reduction)
- `drill_symbol`: Extracts only the target symbol's exact source lines
- `build_repo_skeleton`: Summarizes an entire repo without reading full file bodies
Zero external dependencies: Python 3.8+ standard library only.
"""

import os
import sys
import re
import ast
import json
import argparse
from pathlib import Path
from typing import Any, Dict, List, Optional

IGNORED_DIRS = {
    ".git", ".venv", "venv", "__pycache__", "node_modules",
    ".pytest_cache", "dist", "build", ".egg-info",
}

CODE_EXT_MAP = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".go": "go",
    ".rs": "rust",
}


def _format_fn_signature(node: ast.AST) -> str:
    """Builds a compact signature string for FunctionDef or AsyncFunctionDef."""
    args_list = [a.arg for a in getattr(node.args, "args", [])]
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    return f"{prefix}{node.name}({', '.join(args_list)})"


def _collect_class_members(cls_node: ast.ClassDef) -> List[Dict[str, Any]]:
    """Extracts method symbols inside a Python class."""
    members: List[Dict[str, Any]] = []
    for item in cls_node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            members.append({
                "name": f"{cls_node.name}.{item.name}",
                "kind": "method",
                "signature": _format_fn_signature(item),
                "start_line": item.lineno,
                "end_line": getattr(item, "end_lineno", item.lineno),
            })
    return members


def _parse_python_skeleton(content: str) -> List[Dict[str, Any]]:
    """Extracts classes, methods, and top-level functions from Python AST."""
    symbols: List[Dict[str, Any]] = []
    tree = ast.parse(content)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            symbols.append({
                "name": node.name,
                "kind": "class",
                "signature": f"class {node.name}",
                "start_line": node.lineno,
                "end_line": getattr(node, "end_lineno", node.lineno),
            })
            symbols.extend(_collect_class_members(node))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append({
                "name": node.name,
                "kind": "function",
                "signature": _format_fn_signature(node),
                "start_line": node.lineno,
                "end_line": getattr(node, "end_lineno", node.lineno),
            })
    return symbols


def _parse_regex_skeleton(lines: List[str]) -> List[Dict[str, Any]]:
    """Lightweight signature extractor for TS/JS/Go/Rust files."""
    symbols: List[Dict[str, Any]] = []
    patterns = (
        ("class", re.compile(r"^\s*(?:export\s+)?class\s+([A-Za-z0-9_]+)")),
        ("function", re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z0-9_]+)")),
        ("function", re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z0-9_]+)")),
        ("function", re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z0-9_]+)")),
    )
    for idx, line in enumerate(lines, start=1):
        for kind, pat in patterns:
            m = pat.match(line)
            if m:
                symbols.append({
                    "name": m.group(1),
                    "kind": kind,
                    "signature": line.strip()[:90],
                    "start_line": idx,
                    "end_line": idx,
                })
                break
    return symbols


def extract_file_skeleton(file_path: str) -> Dict[str, Any]:
    """Extracts structural symbol skeleton and line ranges from a source file."""
    path_obj = Path(file_path)
    lang = CODE_EXT_MAP.get(path_obj.suffix.lower(), "text")
    try:
        with open(path_obj, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
    except OSError as exc:
        return {"file": str(path_obj), "language": lang, "lines": 0, "symbols": [], "error": str(exc)}

    lines = content.splitlines()
    symbols: List[Dict[str, Any]] = []
    if lang == "python":
        try:
            symbols = _parse_python_skeleton(content)
        except SyntaxError:
            symbols = _parse_regex_skeleton(lines)
    else:
        symbols = _parse_regex_skeleton(lines)

    return {
        "file": str(path_obj),
        "language": lang,
        "lines": len(lines),
        "symbols": symbols,
    }


def drill_symbol(file_path: str, symbol_name: str) -> Optional[Dict[str, Any]]:
    """Drills into a single symbol and returns only its exact source block."""
    skel = extract_file_skeleton(file_path)
    target_sym = None
    for sym in skel["symbols"]:
        if sym["name"] == symbol_name:
            target_sym = sym
            break

    if target_sym is None:
        return None

    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            all_lines = f.read().splitlines()
    except OSError:
        return None

    start = max(1, target_sym["start_line"])
    end = min(len(all_lines), max(start, target_sym["end_line"]))
    numbered = [f"L{idx}: {all_lines[idx - 1]}" for idx in range(start, end + 1)]

    return {
        "file": file_path,
        "symbol": symbol_name,
        "start_line": start,
        "end_line": end,
        "source": "\n".join(numbered),
    }


def _collect_repo_files(root_path: Path) -> List[Path]:
    """Discovers supported code files while skipping ignored directories."""
    found: List[Path] = []
    for root, dirs, files in os.walk(root_path):
        dirs[:] = sorted([d for d in dirs if IGNORED_DIRS.isdisjoint({d}) and not d.startswith(".")])
        for filename in sorted(files):
            ext = Path(filename).suffix.lower()
            if CODE_EXT_MAP.get(ext) is not None:
                found.append(Path(root) / filename)
    return found


def build_repo_skeleton(target_dir: str) -> Dict[str, Any]:
    """Builds a compact AST skeleton index for an entire repository."""
    root_path = Path(target_dir).resolve()
    entries: List[Dict[str, Any]] = []
    for full_path in _collect_repo_files(root_path):
        skel = extract_file_skeleton(str(full_path))
        skel["file"] = os.path.relpath(full_path, root_path).replace("\\", "/")
        entries.append(skel)
    return {"workspace": str(root_path), "files": entries}


def _format_skeleton_text(repo_data: Dict[str, Any]) -> str:
    """Formats skeleton map into ultra-compact plain text for minimal token load."""
    out: List[str] = []
    for entry in repo_data.get("files", []):
        out.append(f"{entry['file']} ({entry['lines']} lines)")
        for sym in entry.get("symbols", []):
            out.append(f"  L{sym['start_line']}-{sym['end_line']} [{sym['kind']}] {sym['signature']}")
    return "\n".join(out)


def main(argv: Optional[List[str]] = None) -> int:
    """CLI Entrypoint for apex map."""
    if argv is None:
        argv = sys.argv[1:]

    parser = argparse.ArgumentParser(description="ApexEngine AST Skeleton Map (Skeleton -> Drill token saver)")
    parser.add_argument("--dir", default=".", help="Target repository directory (default: current dir)")
    parser.add_argument("--file", help="Inspect a specific file instead of full repository")
    parser.add_argument("--symbol", help="Drill into exact source lines of a symbol (requires --file)")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")

    args = parser.parse_args(argv)

    if args.file and args.symbol:
        drilled = drill_symbol(args.file, args.symbol)
        if drilled is None:
            print(f"Symbol '{args.symbol}' not found in '{args.file}'.", file=sys.stderr)
            return 1
        print(json.dumps(drilled, indent=2) if args.json else drilled["source"])
        return 0

    if args.file:
        skel = extract_file_skeleton(args.file)
        data = {"workspace": os.path.dirname(os.path.abspath(args.file)), "files": [skel]}
    else:
        data = build_repo_skeleton(args.dir)

    print(json.dumps(data, indent=2) if args.json else _format_skeleton_text(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
