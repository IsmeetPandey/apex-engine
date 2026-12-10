#!/usr/bin/env python3
"""
ApexEngine Master Unified CLI (apex_cli.py)
A single unified command-line orchestrator for vibe synthesis, context distillation,
import verification, gatekeeper pre-commit checks, error self-healing, and live studio.
Zero external dependencies: Python 3.8+ standard library only.
"""

import os
import sys
import argparse
import subprocess
from typing import Callable, Dict, List

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import condense
import gatekeeper
import vibe_synthesizer
import dep_guard
import self_heal
import studio
import blast_analyzer
import invariant_store
import ste_engine
import diagram_generator
import ast_map
import desktop_bridge


def _add_context_subparsers(subparsers) -> None:
    vibe_p = subparsers.add_parser("vibe", help="Synthesize casual vibe prompt into contract spec & active memory")
    vibe_p.add_argument("prompt", help="Natural language vibe prompt")
    vibe_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    vibe_p.add_argument("--out", help="Output file path for generated Markdown spec")
    vibe_p.add_argument("--json", action="store_true", help="Output specification as JSON")

    init_p = subparsers.add_parser("init", help="Initialize .context directory and templates")
    init_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    init_p.add_argument("--force", action="store_true", help="Force overwrite active_state.md")

    upd_p = subparsers.add_parser("update", help="Update active_state.md with live diffs (< 2,500 bytes)")
    upd_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    upd_p.add_argument("--goal", required=True, help="Current goal / objective")
    upd_p.add_argument("--gate", required=True, help="Active gate / verification command")
    upd_p.add_argument("--gate-status", default="PENDING", help="Status (PENDING, PASSED, FAILED)")
    upd_p.add_argument("--invariants", default="", help="Pinned invariants / constraints")
    upd_p.add_argument("--next", required=True, dest="next_action", help="Immediate next action")
    upd_p.add_argument("--task", default="Active Task", help="Current task identifier")
    upd_p.add_argument("--status", default="IN_PROGRESS", help="Current task status")

    cp_p = subparsers.add_parser("checkpoint", help="Append milestone epoch record to history.log")
    cp_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    cp_p.add_argument("--msg", required=True, help="Checkpoint summary message")
    cp_p.add_argument("--status", default="COMPLETED", help="Status (default: COMPLETED)")

    snap_p = subparsers.add_parser("snapshot", help="Create compressed zip archive of current epoch state")
    snap_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    snap_p.add_argument("--msg", default="", help="Snapshot description")

    qry_p = subparsers.add_parser("query", help="Query past milestones by keyword")
    qry_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    qry_p.add_argument("--keyword", required=True, help="Keyword to search")

    status_p = subparsers.add_parser("status", help="Print active_state.md buffer to stdout")
    status_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")

    step_p = subparsers.add_parser("step", help="Quick one-line active memory progress update")
    step_p.add_argument("message", help="Brief progress and immediate next step")
    step_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")

    subparsers.add_parser("jarvis-sync", help="Sync Jarvis working focus and rollover snapshot via condense")


def _add_gate_and_invariant_subparsers(subparsers) -> None:
    gate_p = subparsers.add_parser("gate", help="Run Gatekeeper invariant pre-commit checks")
    gate_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    gate_p.add_argument("--files", nargs="*", default=None, help="Explicit list of files to inspect")
    gate_p.add_argument("--install-hook", action="store_true", help="Install as git pre-commit hook")
    gate_p.add_argument("--strict-tests", dest="strict_tests", action="store_true", default=True, help="Fail if code changed without test")
    gate_p.add_argument("--no-strict-tests", dest="strict_tests", action="store_false", help="Do not fail when companion tests are missing")
    gate_p.add_argument("--allow-no-tests", action="store_true", help="Allow committing without companion tests")
    gate_p.add_argument("--strict-sast", dest="strict_sast", action="store_true", default=True, help="Treat SAST security violations as hard failures")
    gate_p.add_argument("--no-strict-sast", dest="strict_sast", action="store_false", help="Disable strict SAST security failure")
    gate_p.add_argument("--strict-complexity", dest="strict_complexity", action="store_true", default=True, help="Treat complexity violations as hard failures")
    gate_p.add_argument("--no-strict-complexity", dest="strict_complexity", action="store_false", help="Disable strict complexity failure")
    gate_p.add_argument("--check-ste", action="store_true", help="Lint specification and documentation files with 80%% ASD-STE100")
    gate_p.add_argument("--json", action="store_true", help="Output violations as JSON")

    blast_p = subparsers.add_parser("blast", help="Analyze blast radius and downstream consumers")
    blast_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    blast_p.add_argument("--files", nargs="*", help="Specific files to analyze")
    blast_p.add_argument("--json", action="store_true", help="Output results as JSON")

    deps_p = subparsers.add_parser("deps", help="Verify imports and catch hallucinated packages")
    deps_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    deps_p.add_argument("--allow", default="", help="Comma-separated allowed extra modules")

    bind_p = subparsers.add_parser("bind", help="Bind an invariant variable into .context/invariants.json")
    bind_p.add_argument("name", help="Symbol name (e.g., PORT, BASELINE_SCORE)")
    bind_p.add_argument("value", help="Literal value to store")
    bind_p.add_argument("--dir", default=".", help="Target project directory")
    bind_p.add_argument("--type", dest="val_type", choices=["int", "float", "string", "bool", "list", "dict"], help="Explicit primitive type")
    bind_p.add_argument("--immutable", action="store_true", default=True, help="Register as immutable (default: True)")
    bind_p.add_argument("--monotonic", action="store_true", help="Register as monotonic state variable")
    bind_p.add_argument("--transitions", help="JSON map of allowed transitions for monotonic state")
    bind_p.add_argument("--bounds", help="Bounds specification (e.g. min:max or json)")
    bind_p.add_argument("--desc", default="", help="Description of invariant purpose")

    subparsers.add_parser("transition", help="Execute a forward transition on a monotonic invariant state")

    cinv_p = subparsers.add_parser("check-invariants", help="Verify codebase and active state against .context/invariants.json")
    cinv_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    cinv_p.add_argument("--json", action="store_true", help="Output violations in JSON format")


def _add_tool_subparsers(subparsers) -> None:
    heal_p = subparsers.add_parser("heal", help="Parse compiler/test error and isolate root cause")
    heal_p.add_argument("--error", help="Error text or log string (or pipe via stdin)")
    heal_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    heal_p.add_argument("--json", action="store_true", help="Output diagnostic report as JSON")
    heal_p.add_argument("--apply", action="store_true", help="Apply targeted remediation to active state")

    studio_p = subparsers.add_parser("studio", help="Launch live dark-mode web dashboard")
    studio_p.add_argument("--port", type=int, default=8765, help="Port to bind (default: 8765)")
    studio_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")

    bench_p = subparsers.add_parser("benchmark", help="Run empirical memory and head-to-head benchmarks")
    bench_p.add_argument("--memory-only", action="store_true", help="Run only memory context benchmark")

    ste_p = subparsers.add_parser("ste", help="Lint specification/prompts with 80%% ASD-STE100 precision or normalize steps")
    ste_p.add_argument("--file", help="File to lint")
    ste_p.add_argument("--text", help="Text string to lint")
    ste_p.add_argument("--step", help="Format a noisy procedural step into an active imperative command")
    ste_p.add_argument("--check", action="store_true", help="Exit code 1 if violations found")
    ste_p.add_argument("--json", action="store_true", help="Output violations as JSON")

    diag_p = subparsers.add_parser("diagram", help="Generate standalone dark-mode HTML/SVG architecture HUD")
    diag_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    diag_p.add_argument("--out", help="Output HTML file path (default: docs/architecture.html)")
    diag_p.add_argument("--open", action="store_true", help="Automatically open generated HTML in browser")
    diag_p.add_argument("--json", action="store_true", help="Output structural model as JSON")

    subparsers.add_parser("map", help="AST Skeleton -> Drill codebase mapper (saves 85-90%% read tokens)")
    subparsers.add_parser("desktop", help="Inspect and verify native desktop apps via accessibility trees")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="apex",
        description="ApexEngine Master CLI: Flagship Quality & Infinite Memory for Compact AI Models",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)
    _add_context_subparsers(subparsers)
    _add_gate_and_invariant_subparsers(subparsers)
    _add_tool_subparsers(subparsers)
    return parser


def _handle_vibe(args: argparse.Namespace, _argv: List[str]) -> int:
    target_dir = os.path.abspath(args.dir)
    condense.init_context(target_dir, force=False)
    sub_argv = [args.prompt, "--dir", args.dir, "--apply-context"]
    if args.out:
        sub_argv.extend(["--out", args.out])
    if args.json:
        sub_argv.append("--json")
    return vibe_synthesizer.main(sub_argv)


def _handle_condense(args: argparse.Namespace, argv: List[str]) -> int:
    return condense.main(argv)


def _handle_gate(args: argparse.Namespace, _argv: List[str]) -> int:
    sub_argv = ["--dir", args.dir]
    if args.install_hook:
        sub_argv.append("--install-hook")
    sub_argv.append("--strict-tests" if args.strict_tests else "--no-strict-tests")
    if args.allow_no_tests:
        sub_argv.append("--allow-no-tests")
    if not args.strict_sast:
        sub_argv.append("--no-strict-sast")
    if not args.strict_complexity:
        sub_argv.append("--no-strict-complexity")
    if args.check_ste:
        sub_argv.append("--check-ste")
    if args.files is not None:
        sub_argv.extend(["--files"] + args.files)
    if args.json:
        sub_argv.append("--json")
    return gatekeeper.main(sub_argv)


def _handle_blast(args: argparse.Namespace, _argv: List[str]) -> int:
    sub_argv = ["--dir", args.dir]
    if args.files:
        sub_argv.extend(["--files"] + args.files)
    if args.json:
        sub_argv.append("--json")
    return blast_analyzer.main(sub_argv)


def _handle_deps(args: argparse.Namespace, _argv: List[str]) -> int:
    sub_argv = ["--dir", args.dir]
    if args.allow:
        sub_argv.extend(["--allow", args.allow])
    return dep_guard.main(sub_argv)


def _handle_heal(args: argparse.Namespace, _argv: List[str]) -> int:
    sub_argv = ["--dir", args.dir]
    if args.error:
        sub_argv.extend(["--error", args.error])
    if args.json:
        sub_argv.append("--json")
    if args.apply:
        sub_argv.append("--apply")
    return self_heal.main(sub_argv)


def _handle_studio(args: argparse.Namespace, _argv: List[str]) -> int:
    return studio.main(["--port", str(args.port), "--dir", args.dir])


def _handle_benchmark(args: argparse.Namespace, _argv: List[str]) -> int:
    benchmarks_dir = os.path.abspath(os.path.join(SCRIPTS_DIR, "..", "benchmarks"))
    script_name = "benchmark_memory.py" if args.memory_only else "run_all.py"
    return subprocess.run([sys.executable, os.path.join(benchmarks_dir, script_name)]).returncode


def _handle_bind(args: argparse.Namespace, _argv: List[str]) -> int:
    sub_argv = ["bind", args.name, args.value, "--dir", args.dir]
    if args.val_type:
        sub_argv.extend(["--type", args.val_type])
    if args.monotonic:
        sub_argv.append("--monotonic")
    if args.transitions:
        sub_argv.extend(["--transitions", args.transitions])
    if args.bounds:
        sub_argv.extend(["--bounds", args.bounds])
    if args.desc:
        sub_argv.extend(["--desc", args.desc])
    return invariant_store.main(sub_argv)


def _handle_check_invariants(args: argparse.Namespace, _argv: List[str]) -> int:
    sub_argv = ["--dir", args.dir, "--check-invariants"]
    if args.json:
        sub_argv.append("--json")
    return gatekeeper.main(sub_argv)


def _handle_ste(args: argparse.Namespace, _argv: List[str]) -> int:
    sub_argv: List[str] = []
    if args.file:
        sub_argv.extend(["--file", args.file])
    if args.text:
        sub_argv.extend(["--text", args.text])
    if args.step:
        sub_argv.extend(["--step", args.step])
    if args.check:
        sub_argv.append("--check")
    if args.json:
        sub_argv.append("--json")
    return ste_engine.main(sub_argv)


def _handle_diagram(args: argparse.Namespace, _argv: List[str]) -> int:
    sub_argv = ["--dir", args.dir]
    if args.out:
        sub_argv.extend(["--out", args.out])
    if args.open:
        sub_argv.append("--open")
    if args.json:
        sub_argv.append("--json")
    return diagram_generator.main(sub_argv)


_CMD_HANDLERS: Dict[str, Callable[[argparse.Namespace, List[str]], int]] = {
    "vibe": _handle_vibe,
    "init": _handle_condense,
    "update": _handle_condense,
    "checkpoint": _handle_condense,
    "snapshot": _handle_condense,
    "query": _handle_condense,
    "status": _handle_condense,
    "step": _handle_condense,
    "gate": _handle_gate,
    "blast": _handle_blast,
    "deps": _handle_deps,
    "heal": _handle_heal,
    "studio": _handle_studio,
    "benchmark": _handle_benchmark,
    "bind": _handle_bind,
    "check-invariants": _handle_check_invariants,
    "ste": _handle_ste,
    "diagram": _handle_diagram,
}


def main(argv=None) -> int:
    """Master CLI Entrypoint."""
    if argv is None:
        argv = sys.argv[1:]

    if argv:
        cmd = argv[0]
        if cmd == "map":
            return ast_map.main(argv[1:])
        if cmd == "desktop":
            return desktop_bridge.main(argv[1:])
        if cmd == "jarvis-sync":
            return condense.main(argv)
        if cmd == "transition":
            return invariant_store.main(["transition"] + argv[1:])

    args = _build_parser().parse_args(argv)
    handler = _CMD_HANDLERS.get(args.subcommand)
    return handler(args, argv) if handler else 0


if __name__ == "__main__":
    sys.exit(main())
