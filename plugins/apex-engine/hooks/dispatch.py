#!/usr/bin/env python3
"""
ApexEngine v4.0 Native Antigravity Hook Dispatcher (hooks/dispatch.py)
Dispatches SessionStart, PreInvocation, PostToolUse, and Stop lifecycle events
against strict Antigravity protojson schemas while failing open on errors.
Zero external dependencies: Python 3.8+ standard library only.
"""

import ast
import hashlib
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional

HOOKS_DIR = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ROOT = os.path.dirname(HOOKS_DIR)

_STANDALONE_SCRIPTS = os.path.join(PLUGIN_ROOT, "skills", "apex-engine", "scripts")
_REPO_SCRIPTS = os.path.abspath(os.path.join(PLUGIN_ROOT, "..", "..", "scripts"))
if os.path.isdir(_STANDALONE_SCRIPTS):
    sys.path.insert(0, _STANDALONE_SCRIPTS)
if os.path.isdir(_REPO_SCRIPTS):
    sys.path.insert(0, _REPO_SCRIPTS)

import condense  # noqa: E402
import dep_guard  # noqa: E402
import gatekeeper  # noqa: E402
import hook_runtime  # noqa: E402
import invariant_store  # noqa: E402
import self_heal  # noqa: E402

WRITE_TOOLS = {
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_file",
    "edit_file",
    "create_file",
}

NON_NORMAL_TERMINATIONS = {
    "USER_CANCELED",
    "MAX_INVOCATIONS",
    "MAX_FORCED_INVOCATIONS",
    "MAX_TOKEN_BUDGET_EXCEEDED",
    "ERROR",
    "TERMINAL_CUSTOM_HOOK",
}

CODE_EXTS = gatekeeper.CODE_EXTENSIONS | {".mjs", ".cjs"}
VERIFY_CMD_RE = re.compile(
    r"(?i)(?:^|\s|[/\\])(?:pytest|py\.test|unittest|apex(?:\s+|_cli\.py\s+)gate|"
    r"gatekeeper\.py|npm\s+(?:run\s+)?test|pnpm\s+test|yarn\s+test|vitest|jest|"
    r"go\s+test|cargo\s+test|mypy|ruff|tsc|flake8|eslint|mocha)(?:\s|$|\.)"
)
TARGET_PATH_KEYS = ("TargetFile", "Path", "AbsolutePath", "file_path", "path", "filePath")


def _fresh_conv_state() -> Dict[str, Any]:
    """Returns clean per-conversation runtime state."""
    return {
        "edited_code_files": [],
        "edited_test_files": [],
        "verified_digest": None,
        "verified_cmd": None,
        "last_injected_state_sha": None,
        "last_injected_steps": -100,
        "last_seen_steps": 0,
        "pending_alerts": [],
        "stop_continue_count": 0,
    }


def _read_bounded_file(file_path: str, max_bytes: int = 2200) -> str:
    """Reads UTF-8 text bounded to max_bytes."""
    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore") + "\n... (truncated)"


def _compute_state_sha(project_root: str) -> str:
    """Computes SHA-256 over .context/active_state.md and invariants.json."""
    hasher = hashlib.sha256()
    has_any = False
    for name in ("active_state.md", "invariants.json"):
        path = os.path.join(project_root, ".context", name)
        if os.path.isfile(path):
            has_any = True
            with open(path, "rb") as f:
                hasher.update(f.read())
    return hasher.hexdigest() if has_any else ""


def _load_invariant_summary(project_root: str) -> str:
    """Loads invariant table or tamper warning if .context/invariants.json exists."""
    ctx_dir = os.path.join(project_root, ".context")
    inv_file = os.path.join(ctx_dir, "invariants.json")
    if not os.path.isfile(inv_file):
        return ""
    store = invariant_store.InvariantStore(ctx_dir)
    ok, msg = store.verify_integrity()
    if not ok:
        return f"[INV005] TAMPER ALERT: {msg}"
    regs = store.get_invariants()
    if regs.get("immutable") or regs.get("monotonic"):
        return store.render_markdown_table(max_bytes=600)
    return ""


def _is_test_rel_path(rel_path: str) -> bool:
    """Returns True when rel_path matches ApexEngine test file conventions."""
    return any(p.search(rel_path) for p in gatekeeper.TEST_PATTERNS)


def _extract_target_path(args: Dict[str, Any]) -> str:
    """Extracts target file path from toolCall.args across Antigravity/IDE schemas."""
    for key in TARGET_PATH_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _is_ignored_rel(rel_path: str) -> bool:
    """Returns True for .context or .git internal paths."""
    parts = rel_path.split("/")
    return ".context" in parts or ".git" in parts


def _resolve_in_project(raw_path: str, project_root: str, cwd: str) -> Optional[str]:
    """Resolves edited path to project-relative POSIX path if it is a valid code/test file."""
    base = cwd if isinstance(cwd, str) and cwd else project_root
    candidate = raw_path if os.path.isabs(raw_path) else os.path.join(base, raw_path)
    abs_path = os.path.realpath(os.path.abspath(candidate))
    norm_file = os.path.normcase(abs_path)
    norm_root = os.path.normcase(project_root)
    if not hook_runtime._is_inside_dir(norm_file, norm_root):
        return None
    rel_path = os.path.relpath(abs_path, project_root).replace("\\", "/")
    if _is_ignored_rel(rel_path):
        return None
    if os.path.splitext(rel_path)[1].lower() not in CODE_EXTS:
        return None
    return rel_path


def _check_single_file_deps(project_root: str, rel_path: str) -> List[str]:
    """Runs fast single-file dep_guard import verification."""
    full_path = os.path.join(project_root, rel_path)
    if not os.path.isfile(full_path):
        return []
    extra = {"pytest"} if _is_test_rel_path(rel_path) else set()
    return dep_guard.check_file(full_path, project_root, allowed_extra=extra)


def _check_single_file_invariants(project_root: str, rel_path: str) -> List[str]:
    """Runs InvariantASTVisitor on a single non-test Python file if invariants exist."""
    if not rel_path.endswith(".py") or _is_test_rel_path(rel_path):
        return []
    ctx_dir = os.path.join(project_root, ".context")
    if not os.path.isfile(os.path.join(ctx_dir, "invariants.json")):
        return []
    store = invariant_store.InvariantStore(ctx_dir)
    ok, msg = store.verify_integrity()
    if not ok:
        return [f"{rel_path}:1 [INV005] - TamperChecksumViolation: {msg}"]
    immutable = store.get_invariants().get("immutable") or {}
    if not immutable:
        return []
    full_path = os.path.join(project_root, rel_path)
    try:
        with open(full_path, "r", encoding="utf-8", errors="replace") as f:
            tree = ast.parse(f.read(), filename=full_path)
    except (OSError, SyntaxError):
        return []
    visitor = gatekeeper.InvariantASTVisitor(rel_path, immutable)
    visitor.visit(tree)
    return [f"{rel_path}:{ln} [{code}] - {vmsg}" for ln, code, vmsg in visitor.violations]


def _run_single_file_gate3(project_root: str, rel_path: str) -> List[str]:
    """Runs incremental Gate 3 checks on a single edited file."""
    targets = [rel_path]
    violations: List[str] = []
    violations.extend(gatekeeper.check_placeholders(project_root, targets))
    violations.extend(gatekeeper.check_sast_and_complexity(project_root, targets))
    violations.extend(gatekeeper.check_test_authenticity(project_root, targets))
    violations.extend(_check_single_file_deps(project_root, rel_path))
    violations.extend(_check_single_file_invariants(project_root, rel_path))
    return violations


def _sync_active_state_on_edit(project_root: str, rel_path: str) -> None:
    """Lazy-initializes .context and syncs touched file status via condense."""
    state_path = os.path.join(project_root, ".context", "active_state.md")
    if not os.path.isfile(state_path):
        condense.init_context(project_root)
    condense.quick_step(project_root, f"Edited {rel_path}; verify with tests")


def _handle_write_tool(payload: Dict[str, Any], project_root: str, args: Dict[str, Any]) -> None:
    """Processes PostToolUse for file-writing tools."""
    if payload.get("error"):
        return
    raw_path = _extract_target_path(args)
    if not raw_path:
        return
    rel_path = _resolve_in_project(raw_path, project_root, str(payload.get("cwd") or ""))
    if not rel_path:
        return

    _sync_active_state_on_edit(project_root, rel_path)
    conv_state = hook_runtime.load_conv_state(payload)
    key = "edited_test_files" if _is_test_rel_path(rel_path) else "edited_code_files"
    conv_state[key] = list(dict.fromkeys((conv_state.get(key) or []) + [rel_path]))
    conv_state["verified_digest"] = None
    conv_state["verified_cmd"] = None

    violations = _run_single_file_gate3(project_root, rel_path)
    if violations:
        merged = (conv_state.get("pending_alerts") or []) + violations
        conv_state["pending_alerts"] = list(dict.fromkeys(merged))[:3]
    hook_runtime.save_conv_state(payload, conv_state)


def _handle_run_command(payload: Dict[str, Any], project_root: str, args: Dict[str, Any]) -> None:
    """Processes PostToolUse for run_command (verification stamping & self_heal alerts)."""
    cmd = str(args.get("CommandLine") or args.get("command") or args.get("Command") or "").strip()
    tool_error = payload.get("error")
    if tool_error:
        diag = self_heal.parse_error_log(str(tool_error))
        alert = f"Command failed ({cmd[:40]}): {diag['remediation']}"[:220]
        conv_state = hook_runtime.load_conv_state(payload)
        merged = (conv_state.get("pending_alerts") or []) + [alert]
        conv_state["pending_alerts"] = list(dict.fromkeys(merged))[:3]
        hook_runtime.save_conv_state(payload, conv_state)
        return

    if not cmd or not VERIFY_CMD_RE.search(cmd):
        return
    conv_state = hook_runtime.load_conv_state(payload)
    tracked = (conv_state.get("edited_code_files") or []) + (conv_state.get("edited_test_files") or [])
    digest = hook_runtime.compute_dirty_digest(project_root, tracked)
    hook_runtime.write_gate_stamp(project_root, digest, cmd=cmd)
    conv_state["verified_digest"] = digest
    conv_state["verified_cmd"] = cmd[:160]
    hook_runtime.save_conv_state(payload, conv_state)


def handle_session_start(payload: Dict[str, Any]) -> Dict[str, Any]:
    """SessionStart handler: injects initial .context state when present."""
    project_root = hook_runtime.resolve_project_root(payload, plugin_root=PLUGIN_ROOT)
    if project_root is None:
        return {}
    state_path = os.path.join(project_root, ".context", "active_state.md")
    if not os.path.isfile(state_path):
        return {}

    conv_state = _fresh_conv_state()
    state_text = _read_bounded_file(state_path, 2200).strip()
    inv_text = _load_invariant_summary(project_root)
    conv_state["last_injected_state_sha"] = _compute_state_sha(project_root)
    conv_state["last_injected_steps"] = 0
    hook_runtime.save_conv_state(payload, conv_state)

    inv_block = f"\n\n{inv_text}" if inv_text else ""
    msg = f"<APEX_SESSION_STATE>\n{state_text}{inv_block}\n</APEX_SESSION_STATE>"
    return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}


def _should_inject_suffix(conv_state: Dict[str, Any], steps: int, cur_sha: str) -> bool:
    """Detects compaction, horizon drift (>=25 steps), or active_state hash change."""
    if steps < int(conv_state.get("last_seen_steps", 0) or 0):
        return True
    if (steps - int(conv_state.get("last_injected_steps", -100))) >= 25:
        return True
    return bool(cur_sha) and cur_sha != conv_state.get("last_injected_state_sha")


def _maybe_build_suffix_state(project_root: str, conv_state: Dict[str, Any], steps: int) -> str:
    """Builds <APEX_SUFFIX_STATE> on compaction, horizon drift (>=25), or state change."""
    state_path = os.path.join(project_root, ".context", "active_state.md")
    has_state = os.path.isfile(state_path)
    code_files = conv_state.get("edited_code_files") or []
    if not has_state and not code_files:
        return ""

    cur_sha = _compute_state_sha(project_root)
    if not _should_inject_suffix(conv_state, steps, cur_sha):
        return ""

    body = (
        _read_bounded_file(state_path, 2200).strip()
        if has_state
        else f"Touched code files: {', '.join(code_files[:5])}"
    )
    inv_text = _load_invariant_summary(project_root)
    conv_state["last_injected_state_sha"] = cur_sha
    conv_state["last_injected_steps"] = steps
    inv_block = f"\n\n{inv_text}" if inv_text else ""
    return f"<APEX_SUFFIX_STATE>\n{body}{inv_block}\n</APEX_SUFFIX_STATE>"


def handle_pre_invocation(payload: Dict[str, Any]) -> Dict[str, Any]:
    """PreInvocation handler: recovers from compaction/drift and surfaces pending alerts once."""
    project_root = hook_runtime.resolve_project_root(payload, plugin_root=PLUGIN_ROOT)
    if project_root is None:
        return {"injectSteps": [], "terminationBehavior": ""}

    conv_state = hook_runtime.load_conv_state(payload)
    inv_num = int(payload.get("invocationNum", 0) or 0)
    steps = int(payload.get("initialNumSteps", 0) or 0)
    if inv_num == 0:
        conv_state["stop_continue_count"] = 0

    suffix_msg = _maybe_build_suffix_state(project_root, conv_state, steps)
    alerts = list(dict.fromkeys(conv_state.get("pending_alerts") or []))[:3]
    conv_state["pending_alerts"] = []
    conv_state["last_seen_steps"] = steps
    hook_runtime.save_conv_state(payload, conv_state)

    parts: List[str] = []
    if alerts:
        bullets = "\n".join(f"- {item}" for item in alerts)
        parts.append(f"<APEX_HOOK_ALERTS>\n{bullets}\n</APEX_HOOK_ALERTS>")
    if suffix_msg:
        parts.append(suffix_msg)

    inject_steps = [{"systemMessage": {"systemMessage": "\n\n".join(parts)}}] if parts else []
    return {"injectSteps": inject_steps, "terminationBehavior": ""}


def handle_post_tool_use(payload: Dict[str, Any]) -> Dict[str, Any]:
    """PostToolUse handler: incremental Gate 3 checks on writes and stamp/diagnose on commands."""
    project_root = hook_runtime.resolve_project_root(payload, plugin_root=PLUGIN_ROOT)
    if project_root is None:
        return {}
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "").strip().lower()
    args = tool_call.get("args") or {}

    if tool_name in WRITE_TOOLS:
        _handle_write_tool(payload, project_root, args)
    elif tool_name == "run_command":
        _handle_run_command(payload, project_root, args)
    return {}


def _collect_stop_violations(project_root: str, target_files: List[str], current_digest: str) -> List[str]:
    """Collects freshness and Gatekeeper violations across conversation-edited files."""
    violations: List[str] = []
    if not hook_runtime.is_gate_stamp_fresh(project_root, current_digest):
        violations.append("Fresh terminal verification required after latest edits (run tests/gate).")
    violations.extend(gatekeeper.check_placeholders(project_root, target_files))
    violations.extend(gatekeeper.check_sast_and_complexity(project_root, target_files))
    violations.extend(gatekeeper.check_test_authenticity(project_root, target_files))
    if os.path.isfile(os.path.join(project_root, ".context", "invariants.json")):
        _, inv_violations = gatekeeper.check_invariants(project_root)
        violations.extend(inv_violations)
    dep_violations = [v for rel in target_files for v in _check_single_file_deps(project_root, rel)]
    violations.extend(dep_violations)
    return violations


def handle_stop_gate(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Stop handler: enforces fresh verification & Gate 3 with a 2-continue circuit breaker."""
    if str(payload.get("terminationReason") or "") in NON_NORMAL_TERMINATIONS:
        return {"decision": "allow"}
    project_root = hook_runtime.resolve_project_root(payload, plugin_root=PLUGIN_ROOT)
    if project_root is None:
        return {"decision": "allow"}

    conv_state = hook_runtime.load_conv_state(payload)
    code_files = conv_state.get("edited_code_files") or []
    if not code_files:
        return {"decision": "allow"}

    stop_count = int(conv_state.get("stop_continue_count", 0) or 0)
    if stop_count >= 2:
        conv_state["stop_continue_count"] = 0
        hook_runtime.save_conv_state(payload, conv_state)
        condense.checkpoint(
            project_root,
            "[STOP_CIRCUIT_BREAKER: UNVERIFIED] Released stop gate after 2 continuations.",
            status="UNVERIFIED",
        )
        return {"decision": "allow"}

    target_files = list(dict.fromkeys(code_files + (conv_state.get("edited_test_files") or [])))
    digest = hook_runtime.compute_dirty_digest(project_root, target_files)
    violations = _collect_stop_violations(project_root, target_files, digest)
    if not violations:
        return {"decision": "allow"}

    conv_state["stop_continue_count"] = stop_count + 1
    hook_runtime.save_conv_state(payload, conv_state)
    summary = "; ".join(violations[:3])
    return {
        "decision": "continue",
        "reason": f"ApexEngine Gate 3/4 verification incomplete ({len(violations)} issue(s)): {summary}",
    }


def _fail_open_output(event: str) -> Dict[str, Any]:
    """Returns strict fail-open protojson payload for unexpected hook failures."""
    if event == "stop-gate":
        return {"decision": "allow"}
    if event == "pre-invocation":
        return {"injectSteps": [], "terminationBehavior": ""}
    return {}


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint parsing stdin JSON payload and dispatching hook event."""
    args = sys.argv[1:] if argv is None else argv
    event = args[0] if args else ""
    handlers = {
        "session-start": handle_session_start,
        "pre-invocation": handle_pre_invocation,
        "post-tool-use": handle_post_tool_use,
        "stop-gate": handle_stop_gate,
    }
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
        handler = handlers.get(event)
        result = handler(payload) if handler else _fail_open_output(event)
    except Exception as exc:
        sys.stderr.write(f"[apex-engine hook warning] {event}: {exc}\n")
        result = _fail_open_output(event)

    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
