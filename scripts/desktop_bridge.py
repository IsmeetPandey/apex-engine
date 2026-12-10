#!/usr/bin/env python3
"""
ApexEngine Desktop Bridge (desktop_bridge.py)
Safe, token-optimized wrapper over vercel-labs/agent-desktop:
- Eliminates PowerShell '@' splatting bugs by executing list-arg subprocesses (shell=False)
- Compacts verbose accessibility tree JSON into minimal '[ref] Role "Name"' lines
- Enforces headless-by-default safety (blocks physical actions unless --headed)
- Gracefully degrades with installation guidance if agent-desktop is absent
Zero external Python dependencies: Python 3.8+ standard library only.
"""

import sys
import json
import shutil
import argparse
import subprocess
from typing import Any, Dict, List, Optional

SAFE_HEADLESS_ACTIONS = {
    "click", "right-click", "type", "set-value", "clear", "focus",
    "select", "toggle", "check", "uncheck", "expand", "collapse",
    "scroll", "scroll-to", "press", "wait", "get", "is",
}

PHYSICAL_ONLY_ACTIONS = {
    "double-click", "triple-click", "hover", "drag",
    "mouse-move", "mouse-click", "mouse-wheel",
}


def _resolve_binary() -> Optional[str]:
    """Resolves full path to agent-desktop binary/shim (handles Windows .cmd shims)."""
    return shutil.which("agent-desktop")


def is_available() -> bool:
    """Returns True if agent-desktop binary is available on PATH."""
    return _resolve_binary() is not None


def _flatten_nodes(nodes: List[Dict[str, Any]], depth: int, lines: List[str]) -> None:
    """Recursively formats accessibility nodes into token-minimal lines."""
    indent = "  " * depth
    for node in nodes:
        ref = node.get("ref", "")
        role = node.get("role", "Element")
        name = node.get("name", "")
        val = node.get("value")
        label = f' "{name}"' if name else ""
        val_str = f" = {json.dumps(val)}" if val not in (None, "") else ""
        prefix = f"[{ref}] " if ref else ""
        lines.append(f"{indent}{prefix}{role}{label}{val_str}")

        children = node.get("children")
        if isinstance(children, list) and children:
            _flatten_nodes(children, depth + 1, lines)


def compact_snapshot_tree(envelope: Dict[str, Any]) -> str:
    """Converts agent-desktop JSON snapshot envelope into compact token-saving text."""
    if not envelope.get("ok"):
        err = envelope.get("error", {})
        return f"ERROR [{err.get('code', 'UNKNOWN')}]: {err.get('message', 'Command failed')}"

    data = envelope.get("data", {})
    snap_id = data.get("snapshot_id", "unknown")
    app = data.get("app", "")
    header = f"Snapshot {snap_id}" + (f" ({app})" if app else "")

    nodes = data.get("nodes") or data.get("tree") or []
    lines = [header]
    if isinstance(nodes, list):
        _flatten_nodes(nodes, 0, lines)
    elif isinstance(nodes, dict):
        _flatten_nodes([nodes], 0, lines)
    return "\n".join(lines)


def build_agent_desktop_args(
    subcommand: str,
    options: Optional[Dict[str, Any]] = None,
    extra: Optional[List[str]] = None,
) -> List[str]:
    """Builds safe list arguments for agent-desktop without shell expansion."""
    opts = options or {}
    cmd: List[str] = ["agent-desktop"]
    if opts.get("headed"):
        cmd.append("--headed")
    cmd.append(subcommand)

    if opts.get("app"):
        cmd.extend(["--app", str(opts["app"])])
    if opts.get("window_id"):
        cmd.extend(["--window-id", str(opts["window_id"])])
    if opts.get("root"):
        cmd.extend(["--root", str(opts["root"])])
    if opts.get("skeleton"):
        cmd.append("--skeleton")
    if opts.get("interactive"):
        cmd.append("-i")
    if subcommand == "snapshot":
        cmd.append("--compact")
    if extra:
        cmd.extend(extra)
    return cmd


def _missing_binary_envelope() -> Dict[str, Any]:
    """Returns structured error envelope when agent-desktop is not installed."""
    return {
        "ok": False,
        "error": {
            "code": "BINARY_NOT_FOUND",
            "message": "agent-desktop CLI not found. Install via: npm install -g --allow-scripts=agent-desktop agent-desktop",
        },
    }


def _normalize_envelope(parsed: Dict[str, Any], rc_ok: bool, stderr_text: str) -> Dict[str, Any]:
    """Enforces discriminated union contract on parsed JSON envelopes."""
    is_ok = bool(parsed["ok"]) if "ok" in parsed else rc_ok
    out = dict(parsed)
    if is_ok:
        out["ok"] = True
        out.pop("error", None)
        if "data" not in out:
            out["data"] = {}
        return out

    out["ok"] = False
    out.pop("data", None)
    err = out.get("error")
    if isinstance(err, dict):
        out["error"] = {
            "code": str(err.get("code", "COMMAND_FAILED")),
            "message": str(err.get("message", stderr_text or "Command failed")),
        }
    else:
        msg = str(err) if err else (stderr_text or "Command failed")
        out["error"] = {"code": "COMMAND_FAILED", "message": msg}
    return out


def _desktop_result(rc_ok: bool, data: Any, err_code: str, err_msg: str) -> Dict[str, Any]:
    if rc_ok:
        return {"ok": True, "data": data}
    return {"ok": False, "error": {"code": err_code, "message": err_msg}}


def _parse_desktop_output(proc: subprocess.CompletedProcess) -> Dict[str, Any]:
    """Parses CompletedProcess stdout/stderr into discriminated union envelope."""
    rc_ok = proc.returncode == 0
    stderr_text = (proc.stderr or "").strip()
    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return _desktop_result(rc_ok, {}, "EMPTY_OUTPUT", stderr_text or "No output returned")
    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError:
        return _desktop_result(rc_ok, {"raw": raw_out}, "COMMAND_FAILED", stderr_text or raw_out)
    if isinstance(parsed, dict):
        return _normalize_envelope(parsed, rc_ok, stderr_text)
    return _desktop_result(rc_ok, {"result": parsed}, "COMMAND_FAILED", raw_out)


def run_desktop_command(cli_args: List[str], timeout_sec: int = 20) -> Dict[str, Any]:
    """Executes agent-desktop safely with shell=False and parses its JSON envelope."""
    resolved_bin = _resolve_binary()
    if not resolved_bin:
        return _missing_binary_envelope()

    full_cmd = [resolved_bin] + list(cli_args)
    try:
        proc = subprocess.run(
            full_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=timeout_sec,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": {"code": "EXEC_ERROR", "message": str(exc)}}

    return _parse_desktop_output(proc)


def _handle_snapshot(args: argparse.Namespace) -> int:
    """Executes snapshot with skeleton/interactive/root options."""
    full_cmd = build_agent_desktop_args(
        "snapshot",
        options={
            "app": args.app,
            "window_id": args.window_id,
            "root": args.root,
            "skeleton": args.skeleton,
            "interactive": args.interactive,
        },
    )
    res = run_desktop_command(full_cmd[1:])
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(compact_snapshot_tree(res))
    return 0 if res.get("ok") else 1


def _handle_act(args: argparse.Namespace) -> int:
    """Executes a semantic UI action with safety guardrails."""
    action = args.action
    is_physical = not PHYSICAL_ONLY_ACTIONS.isdisjoint({action})
    is_safe = not SAFE_HEADLESS_ACTIONS.isdisjoint({action})

    if is_physical and not args.headed:
        print(
            f"Blocked physical action '{action}': requires explicit --headed flag.",
            file=sys.stderr,
        )
        return 1
    if not is_physical and not is_safe:
        print(f"Unsupported desktop action '{action}'.", file=sys.stderr)
        return 1

    extra = [args.target]
    if args.value is not None:
        extra.append(args.value)
    cmd_args = build_agent_desktop_args(action, options={"headed": args.headed}, extra=extra)[1:]
    res = run_desktop_command(cmd_args)
    print(json.dumps(res, indent=2) if args.json else json.dumps(res))
    return 0 if res.get("ok") else 1


def _handle_windows(args: argparse.Namespace) -> int:
    """Lists open windows concisely."""
    cmd_args = ["list-windows"]
    if args.app:
        cmd_args.extend(["--app", args.app])
    res = run_desktop_command(cmd_args)
    if args.json:
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if not res.get("ok"):
        print(compact_snapshot_tree(res), file=sys.stderr)
        return 1

    windows = res.get("data", {}).get("windows", [])
    for win in windows:
        wid = win.get("window_id") or win.get("id", "?")
        app_name = win.get("app", "unknown")
        title = win.get("title", "")
        print(f"{wid} | {app_name} | {title}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    """CLI Entrypoint for apex desktop bridge."""
    if argv is None:
        argv = sys.argv[1:]

    parser = argparse.ArgumentParser(description="ApexEngine Desktop Bridge (vercel-labs/agent-desktop wrapper)")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    st_p = subparsers.add_parser("status", help="Check agent-desktop binary and OS accessibility status")
    st_p.add_argument("--json", action="store_true", help="Output raw JSON")

    win_p = subparsers.add_parser("windows", help="List visible desktop windows")
    win_p.add_argument("--app", help="Filter by application name")
    win_p.add_argument("--json", action="store_true", help="Output raw JSON")

    snap_p = subparsers.add_parser("snapshot", help="Capture compact token-saving accessibility tree")
    snap_p.add_argument("--app", help="Target application name or executable")
    snap_p.add_argument("--window-id", help="Target window ID")
    snap_p.add_argument("--root", help="Drill into specific element @ref")
    snap_p.add_argument("--skeleton", action="store_true", help="Shallow structural skeleton map first")
    snap_p.add_argument("-i", "--interactive", action="store_true", help="Show interactive elements only")
    snap_p.add_argument("--json", action="store_true", help="Output raw JSON envelope")

    act_p = subparsers.add_parser("act", help="Execute a ref-based desktop UI action")
    act_p.add_argument("action", help="Action name (click, type, set-value, wait, check, etc.)")
    act_p.add_argument("target", help="Qualified @ref ID or selector")
    act_p.add_argument("--value", help="Text/value payload for type or set-value")
    act_p.add_argument("--headed", action="store_true", help="Allow physical pointer/focus actions")
    act_p.add_argument("--json", action="store_true", help="Output raw JSON")

    args = parser.parse_args(argv)
    if args.subcommand == "status":
        res = run_desktop_command(["status"])
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if args.subcommand == "windows":
        return _handle_windows(args)
    if args.subcommand == "snapshot":
        return _handle_snapshot(args)
    if args.subcommand == "act":
        return _handle_act(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
