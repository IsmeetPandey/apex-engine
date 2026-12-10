#!/usr/bin/env python3
"""
ApexEngine Self-Healing Diagnostic Engine (self_heal.py)
Parses compiler, linter, runtime, and Gatekeeper errors, isolates root cause,
enforces the Anti-Band-Aid Protocol (Origin vs Manifestation site),
and preserves context invariants in .context/active_state.md.
Zero external dependencies: Python 3.8+ standard library only.
"""

import os
import sys
import re
import json
import argparse
import subprocess
from typing import Dict, Any, List, Optional, Tuple

MANIFESTATION_EXCEPTIONS = {
    "AttributeError", "TypeError", "KeyError", "IndexError",
    "NullPointerException", "ZeroDivisionError", "UnboundLocalError"
}

_WIN_PATH = r'(?:[a-zA-Z]:[\\/])?[a-zA-Z0-9_\-\./\\]+'


def _parse_rust_or_go_error(error_text: str) -> Optional[Dict[str, Any]]:
    """Parses Rust rustc/cargo and Go compiler errors."""
    if "-->" in error_text and ".rs:" in error_text:
        rs_loc = re.search(rf'-->\s*({_WIN_PATH}\.rs):(\d+):(\d+)', error_text)
        rs_err = re.search(r'error(?:\[(E\d+)\])?:\s*([^\n]+)', error_text)
        return {
            "failing_file": rs_loc.group(1) if rs_loc else "unknown",
            "line_number": int(rs_loc.group(2)) if rs_loc else 0,
            "function": "",
            "error_type": (rs_err.group(1) or "RustcError") if rs_err else "RuntimeError",
            "error_message": rs_err.group(2).strip() if rs_err else "",
        }
    go_match = re.search(rf'({_WIN_PATH}\.go):(\d+):(?:\d+:)?\s*(.+)', error_text)
    if go_match:
        return {
            "failing_file": go_match.group(1),
            "line_number": int(go_match.group(2)),
            "function": "",
            "error_type": "GoCompilerError",
            "error_message": go_match.group(3).strip(),
        }
    return None


def _parse_compiler_error(error_text: str) -> Optional[Dict[str, Any]]:
    """Parses Gatekeeper, TypeScript/JS, Rust, and Go error patterns."""
    gk_match = re.search(rf'({_WIN_PATH}\.(?:py|ts|tsx|js|jsx|go|rs)):(\d+)\s*(?:\[([A-Z0-9_]+)\])?\s*-\s*([^\n]+)', error_text)
    if gk_match:
        return {
            "failing_file": gk_match.group(1),
            "line_number": int(gk_match.group(2)),
            "function": "",
            "error_type": gk_match.group(3) or "GatekeeperViolation",
            "error_message": gk_match.group(4).strip(),
        }

    ts_pat = rf'({_WIN_PATH}\.(?:ts|tsx|js|jsx))(?:\((\d+),\d+\)|:(\d+):\d+)\s*(?:-\s*error\s*|:\s*error\s*)(TS\d+)?:?\s*([^\n]+)'
    ts_match = re.search(ts_pat, error_text)
    if ts_match:
        return {
            "failing_file": ts_match.group(1),
            "line_number": int(ts_match.group(2) or ts_match.group(3)),
            "function": "",
            "error_type": ts_match.group(4) or "TypeScriptError",
            "error_message": ts_match.group(5).strip(),
        }
    return _parse_rust_or_go_error(error_text)


def _parse_runtime_or_test_error(error_text: str) -> Optional[Dict[str, Any]]:
    """Parses Python traceback and Pytest failure output."""
    if re.search(r'File\s+["\']([^"\']+)["\'],\s+line\s+(\d+)', error_text):
        matches = list(re.finditer(r'File\s+["\']([^"\']+)["\'],\s+line\s+(\d+)(?:,\s+in\s+([^\n]+))?', error_text))
        last = matches[-1]
        err_match = re.search(r'([A-Za-z0-9_]+(?:Error|Exception|Failure)):\s*([^\n]+)', error_text)
        return {
            "failing_file": last.group(1),
            "line_number": int(last.group(2)),
            "function": last.group(3) or "",
            "error_type": err_match.group(1) if err_match else "RuntimeError",
            "error_message": err_match.group(2).strip() if err_match else "",
        }

    if "FAILURES" in error_text or "FAILED" in error_text:
        fail_match = re.search(r'FAILED\s+((?:[a-zA-Z]:)?[^\s:]+)(?:::([^\s]+))?\s*-\s*([^\n]+)', error_text)
        if fail_match:
            return {
                "failing_file": fail_match.group(1),
                "line_number": 0,
                "function": fail_match.group(2) or "",
                "error_type": "TestFailure",
                "error_message": fail_match.group(3).strip(),
            }
    return None


def parse_error_log(error_text: str) -> Dict[str, Any]:
    """Extracts failing file, line, exception type, and message from error logs."""
    parsed = _parse_compiler_error(error_text) or _parse_runtime_or_test_error(error_text)
    if parsed is None:
        parsed = {
            "failing_file": "unknown",
            "line_number": 0,
            "function": "",
            "error_type": "RuntimeError",
            "error_message": "",
        }

    failing_file = parsed["failing_file"]
    line_no = parsed["line_number"]
    error_type = parsed["error_type"]
    error_msg = parsed["error_message"]
    is_manifestation = error_type in MANIFESTATION_EXCEPTIONS

    if is_manifestation:
        remediation = (
            f"ANTI-BAND-AID PROTOCOL: {error_type} at {failing_file}:{line_no} is a manifestation site. "
            "DO NOT slap a null guard (e.g., 'if obj is None: return' or 'obj?.x'). "
            "Trace upstream producer/factory where invalid state originated and fix at source."
        )
    else:
        remediation = (
            f"Inspect {failing_file}:{line_no} and resolve {error_type}: '{error_msg}'. "
            "Apply minimal targeted fix without altering unaffected contracts."
        )

    parsed["is_manifestation_site"] = is_manifestation
    parsed["remediation"] = remediation
    return parsed


def _merge_diagnostic_invariants(existing: str, remediation: str) -> str:
    """Preserves pinned invariants line-by-line and caps Diagnostic Invariants at 3 FIFO."""
    inv_match = re.search(
        r"## Pinned Invariants & Key Symbols\s*\n-\s*\*\*Invariants\*\*:\s*\n((?:[ \t]+-[^\n]*\n?)*)",
        existing,
    )
    pinned: List[str] = []
    diag: List[str] = []
    seen_pinned: Dict[str, bool] = {}
    seen_diag: Dict[str, bool] = {}

    if inv_match and inv_match.group(1).strip():
        for raw_ln in inv_match.group(1).splitlines():
            clean_ln = re.sub(r"^\s*(?:-\s*)+", "", raw_ln).strip()
            if not clean_ln:
                continue
            if clean_ln.startswith("Diagnostic Invariant:"):
                if seen_diag.get(clean_ln) is None:
                    seen_diag[clean_ln] = True
                    diag.append(clean_ln)
            elif seen_pinned.get(clean_ln) is None:
                seen_pinned[clean_ln] = True
                pinned.append(clean_ln)

    new_diag = f"Diagnostic Invariant: {remediation}"
    if seen_diag.get(new_diag) is not None:
        diag = [d for d in diag if d != new_diag]
    diag.append(new_diag)
    diag = diag[-3:]
    return "\n".join(pinned + diag)


def _apply_diagnostic_to_context(target_dir: str, diagnostic: Dict[str, Any]) -> None:
    """Applies diagnostic remediation into .context/active_state.md cleanly."""
    condense_script = os.path.join(os.path.dirname(__file__), "condense.py")
    if not os.path.isfile(condense_script):
        return

    state_file = os.path.join(target_dir, ".context", "active_state.md")
    current_goal = "Resolve Diagnostic Failure"
    current_invariants = f"Diagnostic Invariant: {diagnostic['remediation']}"
    current_gate = "VERIFY"

    if os.path.isfile(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                existing = f.read()
            g_match = re.search(r"\*\*Goal\*\*:\s*([^\n]+)", existing)
            if g_match:
                current_goal = g_match.group(1).strip()
            current_invariants = _merge_diagnostic_invariants(existing, diagnostic["remediation"])
            gate_match = re.search(r"\*\*Gate\*\*:\s*([^\n]+)", existing)
            if gate_match:
                current_gate = gate_match.group(1).strip()
        except (OSError, UnicodeDecodeError):
            current_invariants = f"Diagnostic Invariant: {diagnostic['remediation']}"

    next_action = f"Fix {diagnostic['failing_file']}:{diagnostic['line_number']} ({diagnostic['error_type']})"
    cmd = [
        sys.executable,
        condense_script,
        "update",
        "--dir", target_dir,
        "--goal", current_goal,
        "--gate", current_gate,
        "--gate-status", "FAILED",
        "--invariants", current_invariants,
        "--next", next_action,
        "--task", f"Debug {diagnostic['error_type']}",
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    print("Updated .context/active_state.md with diagnostic remediation (invariants preserved).")


def main(argv=None) -> int:
    """CLI Entrypoint for self_heal.py."""
    if argv is None:
        argv = sys.argv[1:]

    parser = argparse.ArgumentParser(description="ApexEngine Self-Healing Diagnostic Engine")
    parser.add_argument("--error", help="Error text or log string (or read from stdin)")
    parser.add_argument("--dir", default=".", help="Target workspace directory (default: current dir)")
    parser.add_argument("--json", action="store_true", help="Output diagnostic report as JSON")
    parser.add_argument("--apply", action="store_true", help="Update .context/active_state.md with remediation")

    args = parser.parse_args(argv)
    target_dir = os.path.abspath(args.dir)

    error_text = args.error
    if not error_text and not sys.stdin.isatty():
        error_text = sys.stdin.read()

    if not error_text:
        print("Error: No error log provided via --error or stdin.", file=sys.stderr)
        return 2

    diagnostic = parse_error_log(error_text)

    if args.json:
        sys.stdout.write(json.dumps(diagnostic, indent=2) + "\n")
    else:
        print("=== ApexEngine Diagnostic Report ===")
        print(f"  Culprit: {diagnostic['failing_file']}:{diagnostic['line_number']}")
        print(f"  Error:   {diagnostic['error_type']} - {diagnostic['error_message']}")
        print(f"  Site:    {'Manifestation (Upstream Check Required)' if diagnostic['is_manifestation_site'] else 'Direct Site'}")
        print(f"  Action:  {diagnostic['remediation']}")

    if args.apply:
        _apply_diagnostic_to_context(target_dir, diagnostic)

    return 0


if __name__ == "__main__":
    sys.exit(main())
