#!/usr/bin/env python3
"""
ApexEngine Memory Distillation Engine (condense.py)
Zero external dependencies: Python 3.8+ standard library only.
"""

import argparse
import contextlib
import datetime
import json
import os
import re
import subprocess
import sys
import threading
import zipfile
from typing import Any, Dict, Iterator, List, Optional, Tuple

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import hook_runtime as _hook_runtime
from hook_runtime import (
    atomic_write_text,
    compute_dirty_digest,
    file_lock,
    is_gate_stamp_fresh,
    run_hidden,
)

_LOCK_TLS = getattr(_hook_runtime, "_APEX_LOCK_TLS", None)
if _LOCK_TLS is None:
    _LOCK_TLS = threading.local()
    _hook_runtime._APEX_LOCK_TLS = _LOCK_TLS

BASE_DIR = os.path.dirname(_SCRIPTS_DIR)
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")

FALLBACK_ACTIVE_STATE = """# ACTIVE CONTEXT BUFFER
<!-- Target size: <= 1.5KB. Keep crisp, precise, and current. Overwrite on epoch sync. -->

## Current Objective & Milestone
- **Goal**: [Brief description of current overarching goal]
- **Active Task**: [Task identifier & name currently being executed]
- **Status**: IN_PROGRESS

## Active Hard Gate
- **Gate**: [Verification criteria that must pass before proceeding]
- **Command**: `[test command]`
- **Last Status**: PENDING

## Pinned Invariants & Key Symbols
- **Invariants**:
  - [Constraint 1]

### 🔒 Pinned Invariant Register
| Symbol | Type | Value | Reg | Constraint |
|:-------|:-----|:------|:----|:-----------|
| `(none bound)` | - | - | - | Run `apex bind` to pin |

## Modified Files & Git Diffs
- **Touched Files**:
  - (clean)
- **Uncommitted Changes Summary**:
  - Working tree clean

## Immediate Next Action
- [Next action]
"""

FALLBACK_EPOCH_LOG = """# APEX EPOCH HISTORY LOG
<!-- Append-only ledger of completed tasks, checkpoints, and epoch condensations. -->
"""

MAX_ACTIVE_STATE_BYTES = 2500
_atomic_write_text = atomic_write_text


@contextlib.contextmanager
def _apex_lock(target_dir: str) -> Iterator[None]:
    """Re-entrant per-thread wrapper around hook_runtime.file_lock for target_dir."""
    lock_path = os.path.join(target_dir, ".context", ".apex.lock")
    key = os.path.normcase(os.path.abspath(lock_path))
    held = getattr(_LOCK_TLS, "held", None)
    if held is None:
        held = {}
        _LOCK_TLS.held = held
    depth = held.get(key, 0)
    if depth > 0:
        held[key] = depth + 1
        try:
            yield
        finally:
            held[key] = depth
        return
    with file_lock(lock_path):
        held[key] = 1
        try:
            yield
        finally:
            held.pop(key, None)


def _truncate_bytes(content: str, max_bytes: int = MAX_ACTIVE_STATE_BYTES) -> str:
    """Truncates UTF-8 content strictly below max_bytes."""
    encoded = content.encode("utf-8")
    if len(encoded) >= max_bytes:
        cutoff = max(0, max_bytes - 50)
        return encoded[:cutoff].decode("utf-8", errors="ignore") + "\n... (truncated)\n"
    return content


def get_short_commit(target_dir: str) -> str:
    """Retrieve short git commit hash or return N/A."""
    try:
        proc = run_hidden(["git", "rev-parse", "--short", "HEAD"], cwd=target_dir, timeout=3)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "N/A"
    return "N/A"


def get_git_diff_summary(target_dir: str) -> str:
    """Gathers git status -s and git diff --stat from target_dir."""
    clean_fallback = (
        "- **Touched Files**:\n  - (clean / not a git repo)\n"
        "- **Uncommitted Changes Summary**:\n  - Clean or untracked directory"
    )
    try:
        status_proc = run_hidden(["git", "status", "-s"], cwd=target_dir, timeout=5)
        if status_proc.returncode != 0:
            return clean_fallback
        status_out = status_proc.stdout.strip()
        if not status_out:
            return (
                "- **Touched Files**:\n  - (clean)\n"
                "- **Uncommitted Changes Summary**:\n  - Clean working tree (no uncommitted changes)"
            )
        diff_proc = run_hidden(["git", "diff", "--stat"], cwd=target_dir, timeout=5)
        diff_out = diff_proc.stdout.strip() if diff_proc.returncode == 0 else ""
        parts = ["- **Status**:\n```\n" + status_out + "\n```"]
        if diff_out:
            parts.append("- **Diff Stat**:\n```\n" + diff_out + "\n```")
        return "\n".join(parts)
    except (OSError, subprocess.SubprocessError):
        return clean_fallback


def build_active_state_content(
    goal: str,
    gate: str,
    next_action: str,
    invariants: str = "",
    task: str = "Active Task",
    status: str = "IN_PROGRESS",
    gate_status: str = "PENDING",
    git_summary: str = "",
    invariant_table: str = "",
) -> str:
    """Builds active state markdown content strictly bounded < 2,500 bytes."""
    if invariants:
        inv_lines = "\n".join(f"  - {line.strip()}" for line in invariants.splitlines() if line.strip())
    else:
        inv_lines = "  - (none)"

    inv_block = f"- **Invariants**:\n{inv_lines}"
    if invariant_table:
        inv_block = f"{inv_block}\n\n{invariant_table}"

    template = (
        "# ACTIVE CONTEXT BUFFER\n"
        "<!-- Target size: <= 1.5KB. Keep crisp, precise, and current. Overwrite on epoch sync. -->\n\n"
        "## Current Objective & Milestone\n"
        f"- **Goal**: {goal}\n"
        f"- **Active Task**: {task}\n"
        f"- **Status**: {status}\n\n"
        "## Active Hard Gate\n"
        f"- **Gate**: {gate}\n"
        f"- **Command**: `{gate}`\n"
        f"- **Last Status**: {gate_status}\n\n"
        "## Pinned Invariants & Key Symbols\n"
        f"{inv_block}\n\n"
        "## Immediate Next Action\n"
        f"- {next_action}\n\n"
        "## Modified Files & Git Diffs\n"
        "{GIT_PLACEHOLDER}\n"
    )

    base_bytes = len(template.replace("{GIT_PLACEHOLDER}", "").encode("utf-8"))
    target_max = MAX_ACTIVE_STATE_BYTES - 100
    if not git_summary:
        git_summary = "- **Touched Files**:\n  - (clean)\n- **Uncommitted Changes Summary**:\n  - Clean working tree"

    if base_bytes + len(git_summary.encode("utf-8")) > target_max:
        allowed_git = max(50, target_max - base_bytes - len(b"\n... (truncated)"))
        git_summary = git_summary.encode("utf-8")[:allowed_git].decode("utf-8", errors="ignore") + "\n... (truncated)"

    return _truncate_bytes(template.replace("{GIT_PLACEHOLDER}", git_summary))


def _read_template_or_fallback(filename: str, fallback: str) -> str:
    src = os.path.join(TEMPLATES_DIR, filename)
    if os.path.isfile(src):
        with open(src, "r", encoding="utf-8") as f:
            return f.read()
    return fallback


def init_context(target_dir: str, force: bool = False) -> None:
    """Initializes .context directory and template files."""
    context_dir = os.path.join(target_dir, ".context")
    os.makedirs(context_dir, exist_ok=True)
    with _apex_lock(target_dir):
        active_path = os.path.join(context_dir, "active_state.md")
        history_path = os.path.join(context_dir, "history.log")
        try:
            from invariant_store import InvariantStore
            InvariantStore(context_dir)
        except (ImportError, OSError, ValueError) as err:
            sys.stderr.write(f"Notice: Invariant store init bypassed: {err}\n")

        if not os.path.isfile(active_path) or force:
            atomic_write_text(active_path, _read_template_or_fallback("active_state_template.md", FALLBACK_ACTIVE_STATE))
        if not os.path.isfile(history_path) or force:
            atomic_write_text(history_path, _read_template_or_fallback("epoch_log_template.md", FALLBACK_EPOCH_LOG))


def _render_invariant_table(context_dir: str) -> str:
    try:
        from invariant_store import InvariantStore
        store = InvariantStore(context_dir)
        regs = store.get_invariants()
        if regs.get("immutable") or regs.get("monotonic"):
            return store.render_markdown_table(max_bytes=600)
    except (ImportError, OSError, ValueError) as err:
        sys.stderr.write(f"Notice: Invariant table render bypassed: {err}\n")
    return ""


def update_active_state(
    target_dir: str,
    goal: str,
    gate: str,
    next_action: str,
    invariants: str = "",
    task: str = "Active Task",
    status: str = "IN_PROGRESS",
    gate_status: str = "PENDING",
) -> str:
    """Atomically updates active_state.md with git status and diffs."""
    context_dir = os.path.join(target_dir, ".context")
    os.makedirs(context_dir, exist_ok=True)
    state_file = os.path.join(context_dir, "active_state.md")
    with _apex_lock(target_dir):
        inv_table = _render_invariant_table(context_dir)
        git_summary = get_git_diff_summary(target_dir)
        content = build_active_state_content(
            goal=goal,
            gate=gate,
            next_action=next_action,
            invariants=invariants,
            task=task,
            status=status,
            gate_status=gate_status,
            git_summary=git_summary,
            invariant_table=inv_table,
        )
        atomic_write_text(state_file, content)
        return content


def _load_jarvis_preferences_unlocked(prefs_path: str) -> Dict[str, Any]:
    prefs: Dict[str, Any] = {"settings": {}, "learned_rules": [], "last_rollover_bytes": 0}
    if not os.path.isfile(prefs_path):
        return prefs
    try:
        with open(prefs_path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            prefs["settings"] = dict(loaded.get("settings", {}))
            prefs["learned_rules"] = list(loaded.get("learned_rules", []))
            prefs["last_rollover_bytes"] = int(loaded.get("last_rollover_bytes", 0) or 0)
    except (OSError, ValueError):
        return {"settings": {}, "learned_rules": [], "last_rollover_bytes": 0}
    return prefs


def _update_jarvis_preferences(
    context_dir: str,
    pref_kv: Optional[Dict[str, str]] = None,
    learned_rule: str = "",
    last_rollover_bytes: Optional[int] = None,
) -> Dict[str, Any]:
    """Loads, merges, and atomically persists assistant preferences and learned rules."""
    target_dir = os.path.dirname(os.path.abspath(context_dir))
    prefs_path = os.path.join(context_dir, "preferences.json")
    with _apex_lock(target_dir):
        prefs = _load_jarvis_preferences_unlocked(prefs_path)
        settings_map: Dict[str, str] = prefs["settings"]
        rules_list: List[str] = prefs["learned_rules"]
        if pref_kv:
            for k, v in pref_kv.items():
                key = str(k).strip()
                if key:
                    settings_map[key] = str(v).strip()
        rule = (learned_rule or "").strip()
        if rule and not any(existing == rule for existing in rules_list):
            rules_list.append(rule)
            if len(rules_list) > 25:
                rules_list[:] = rules_list[-25:]
        if last_rollover_bytes is not None:
            prefs["last_rollover_bytes"] = int(last_rollover_bytes)
        atomic_write_text(prefs_path, json.dumps(prefs, indent=2) + "\n")
        return prefs


def _prune_snaps(snaps_dir: str, keep_snaps: int) -> int:
    """Deletes oldest .jpg/.png capture artifacts beyond keep_snaps."""
    if not snaps_dir or not os.path.isdir(snaps_dir) or keep_snaps < 0:
        return 0
    files: List[Tuple[float, str]] = []
    for name in os.listdir(snaps_dir):
        if name.lower().endswith((".jpg", ".jpeg", ".png")):
            full = os.path.join(snaps_dir, name)
            if os.path.isfile(full):
                files.append((os.path.getmtime(full), full))
    files.sort(key=lambda item: item[0])
    to_remove = max(0, len(files) - keep_snaps)
    removed = 0
    for _, path in files[:to_remove]:
        with contextlib.suppress(OSError):
            os.unlink(path)
            removed += 1
    return removed


def _format_jarvis_buffer(
    focus: str,
    screen_summary: str,
    transcript_bytes: int,
    rollover_recommended: bool,
    prefs: Dict[str, Any],
    next_action: str,
) -> str:
    """Formats bounded <=2.5KB Jarvis working context buffer."""
    settings_items = [f"{k}={v}" for k, v in sorted(prefs["settings"].items())]
    recent_rules = list(prefs["learned_rules"])[-6:]
    prefs_line = ", ".join(settings_items) if settings_items else "(default)"
    rules_block = "\n".join(f"  - {r}" for r in recent_rules) if recent_rules else "  - (none yet)"
    screen_line = screen_summary.strip() or "(no screen capture attached)"
    content = (
        "# JARVIS ACTIVE CONTEXT BUFFER\n"
        "<!-- Target size: <= 1.5KB. Assistant memory mode (no TDD gate overhead). -->\n\n"
        "## Active Desktop Focus\n"
        f"- **Focus**: {focus.strip()}\n"
        f"- **Screen**: {screen_line}\n"
        f"- **Transcript Bytes**: {transcript_bytes}\n"
        f"- **Rollover Recommended**: {str(rollover_recommended).lower()}\n\n"
        "## User Preferences & Learned Rules\n"
        f"- **Settings**: {prefs_line}\n"
        "- **Learned Rules**:\n"
        f"{rules_block}\n\n"
        "## Immediate Next Action\n"
        f"- {next_action.strip()}\n"
    )
    return _truncate_bytes(content)


def jarvis_sync(
    target_dir: str,
    focus: str,
    screen_summary: str = "",
    learned_rule: str = "",
    next_action: str = "Await next Win+J prompt",
    pref_kv: Optional[Dict[str, str]] = None,
    snaps_dir: str = "",
    keep_snaps: int = 3,
    transcript_path: str = "",
    max_transcript_bytes: int = 2_097_152,
) -> Dict[str, Any]:
    """Updates bounded <=2.5KB Jarvis working state with debounced rollover snapshots."""
    context_dir = os.path.join(target_dir, ".context")
    with _apex_lock(target_dir):
        init_context(target_dir, force=False)
        prefs = _update_jarvis_preferences(context_dir, pref_kv=pref_kv, learned_rule=learned_rule)
        pruned_snaps = _prune_snaps(snaps_dir, keep_snaps=keep_snaps)

        transcript_bytes = os.path.getsize(transcript_path) if transcript_path and os.path.isfile(transcript_path) else 0
        rollover_recommended = transcript_bytes > max_transcript_bytes
        last_rollover = int(prefs.get("last_rollover_bytes", 0) or 0)
        if rollover_recommended and transcript_bytes > last_rollover:
            checkpoint(
                target_dir,
                msg=f"Jarvis transcript reached {transcript_bytes} bytes; compacted epoch for '{focus}'",
                status="ARCHIVED",
            )
            create_snapshot(target_dir, msg=f"Jarvis epoch rollover at {transcript_bytes} bytes")
            prefs = _update_jarvis_preferences(context_dir, last_rollover_bytes=transcript_bytes)

        content = _format_jarvis_buffer(
            focus=focus,
            screen_summary=screen_summary,
            transcript_bytes=transcript_bytes,
            rollover_recommended=rollover_recommended,
            prefs=prefs,
            next_action=next_action,
        )
        atomic_write_text(os.path.join(context_dir, "active_state.md"), content)
        return {
            "active_state_bytes": len(content.encode("utf-8")),
            "pruned_snaps": pruned_snaps,
            "transcript_bytes": transcript_bytes,
            "rollover_recommended": rollover_recommended,
            "preferences_count": len(prefs["settings"]),
            "rules_count": len(prefs["learned_rules"]),
        }


def _extract_step_fields(existing: str) -> Dict[str, str]:
    """Extracts Goal, Task, Gate, Last Status, and line-stripped Invariants."""
    fields = {
        "goal": "Active Feature Development",
        "task": "Progress Step",
        "invariants": "Production quality invariants locked",
        "gate": "VERIFY",
        "gate_status": "IN_PROGRESS",
    }
    patterns = (
        ("goal", r"\*\*Goal\*\*:\s*([^\n]+)"),
        ("task", r"\*\*Active Task\*\*:\s*([^\n]+)"),
        ("gate", r"\*\*Gate\*\*:\s*([^\n]+)"),
        ("gate_status", r"\*\*Last Status\*\*:\s*([^\n]+)"),
    )
    for key, pat in patterns:
        match = re.search(pat, existing)
        if match:
            fields[key] = match.group(1).strip()

    inv_match = re.search(
        r"## Pinned Invariants & Key Symbols\s*\n-\s*\*\*Invariants\*\*:\s*\n((?:[ \t]+-[^\n]*\n?)*)",
        existing,
    )
    if inv_match and inv_match.group(1).strip():
        cleaned = [re.sub(r"^\s*(?:-\s*)+", "", ln).strip() for ln in inv_match.group(1).splitlines()]
        cleaned = [ln for ln in cleaned if ln]
        if cleaned:
            fields["invariants"] = "\n".join(cleaned)
    return fields


def _update_jarvis_next_action(state_file: str, existing: str, message: str) -> str:
    updated = re.sub(
        r"(## Immediate Next Action\s*\n)(?:- [^\n]*\n?)?",
        rf"\1- {message.strip()}\n",
        existing,
        count=1,
    )
    if "## Immediate Next Action" not in updated:
        updated = updated.rstrip() + f"\n\n## Immediate Next Action\n- {message.strip()}\n"
    updated = _truncate_bytes(updated)
    atomic_write_text(state_file, updated)
    return updated


def quick_step(target_dir: str, message: str) -> str:
    """Convenience helper to record a rapid progress step into active_state.md."""
    state_file = os.path.join(target_dir, ".context", "active_state.md")
    with _apex_lock(target_dir):
        fields = {
            "goal": "Active Feature Development",
            "task": "Progress Step",
            "invariants": "Production quality invariants locked",
            "gate": "VERIFY",
            "gate_status": "IN_PROGRESS",
        }
        if os.path.isfile(state_file):
            with open(state_file, "r", encoding="utf-8") as f:
                existing = f.read()
            if existing.lstrip().startswith("# JARVIS ACTIVE CONTEXT BUFFER"):
                return _update_jarvis_next_action(state_file, existing, message)
            fields = _extract_step_fields(existing)

        if fields["gate_status"].upper() == "PASSED":
            digest = compute_dirty_digest(target_dir)
            if not is_gate_stamp_fresh(target_dir, digest):
                fields["gate_status"] = "PENDING"

        return update_active_state(
            target_dir=target_dir,
            goal=fields["goal"],
            gate=fields["gate"],
            next_action=message,
            invariants=fields["invariants"],
            task=fields["task"],
            status="IN_PROGRESS",
            gate_status=fields["gate_status"],
        )


def get_next_epoch_number(history_file: str) -> int:
    """Calculates next monotonic epoch number from history.log."""
    if not os.path.isfile(history_file):
        return 1
    try:
        with open(history_file, "r", encoding="utf-8") as f:
            content = f.read()
        matches = re.findall(r"^## Epoch \[(\d+)\]", content, flags=re.MULTILINE)
        if matches:
            return max(int(m) for m in matches) + 1
    except OSError:
        return 1
    return 1


def checkpoint(target_dir: str, msg: str, status: str = "COMPLETED") -> str:
    """Appends an epoch checkpoint record to history.log and prunes ephemeral invariants."""
    context_dir = os.path.join(target_dir, ".context")
    os.makedirs(context_dir, exist_ok=True)
    history_file = os.path.join(context_dir, "history.log")
    inv_file = os.path.join(context_dir, "invariants.json")

    with _apex_lock(target_dir):
        if os.path.isfile(inv_file):
            from invariant_store import InvariantStore
            store = InvariantStore(context_dir)
            valid, err_msg = store.verify_integrity()
            if not valid:
                raise ValueError(f"Cannot checkpoint with tampered invariant store: {err_msg}")
            store.clear_ephemeral()

        epoch_idx = get_next_epoch_number(history_file)
        timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        commit_hash = get_short_commit(target_dir)
        entry = (
            f"\n## Epoch [{epoch_idx:03d}]: {msg}\n"
            f"- **Timestamp**: {timestamp}\n"
            f"- **Commit**: `{commit_hash}`\n"
            f"- **Status**: {status}\n"
            f"- **Summary**:\n"
            f"  - {msg}\n"
            "---\n"
        )
        existing = ""
        if os.path.isfile(history_file):
            with open(history_file, "r", encoding="utf-8") as f:
                existing = f.read()
        atomic_write_text(history_file, existing + entry)
        return entry


def get_status(target_dir: str) -> Tuple[str, bool]:
    """Reads active_state.md or returns an error tuple."""
    state_file = os.path.join(target_dir, ".context", "active_state.md")
    if not os.path.isfile(state_file):
        return (f"Error: active_state.md not found in {os.path.join(target_dir, '.context')}", False)
    with open(state_file, "r", encoding="utf-8") as f:
        return (f.read(), True)


def _capture_git_diff_head(target_dir: str) -> str:
    """Safely captures git diff HEAD, returning empty string for non-git or unborn HEAD."""
    try:
        proc = run_hidden(["git", "diff", "HEAD"], cwd=target_dir, timeout=5)
        if proc.returncode == 0:
            return proc.stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    return ""


def create_snapshot(target_dir: str, msg: str = "") -> str:
    """Creates a compressed zip archive of active state, diffs, invariants, and metadata."""
    context_dir = os.path.join(target_dir, ".context")
    snapshots_dir = os.path.join(context_dir, "snapshots")
    os.makedirs(snapshots_dir, exist_ok=True)

    with _apex_lock(target_dir):
        history_file = os.path.join(context_dir, "history.log")
        next_epoch = get_next_epoch_number(history_file)
        now = datetime.datetime.now(datetime.timezone.utc)
        zip_path = os.path.join(snapshots_dir, f"snapshot_epoch_{next_epoch:03d}_{now.strftime('%Y%m%dT%H%M%SZ')}.zip")

        active_state_path = os.path.join(context_dir, "active_state.md")
        active_content = ""
        if os.path.isfile(active_state_path):
            with open(active_state_path, "r", encoding="utf-8") as f:
                active_content = f.read()

        diff_patch = _capture_git_diff_head(target_dir)
        invariants_path = os.path.join(context_dir, "invariants.json")
        meta = {
            "epoch": next_epoch,
            "timestamp": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "commit": get_short_commit(target_dir),
            "message": msg or "Epoch milestone snapshot",
            "has_active_state": bool(active_content),
            "has_invariants": os.path.isfile(invariants_path),
            "patch_bytes": len(diff_patch.encode("utf-8")),
        }

        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            if active_content:
                zf.writestr("active_state.md", active_content)
            if diff_patch:
                zf.writestr("git_diff.patch", diff_patch)
            zf.writestr("snapshot_meta.json", json.dumps(meta, indent=2))
            if os.path.isfile(history_file):
                zf.write(history_file, arcname="history.log")
            if os.path.isfile(invariants_path):
                zf.write(invariants_path, arcname="invariants.json")

        return zip_path


def query_history(target_dir: str, keyword: str) -> Tuple[str, bool]:
    """Searches history.log and snapshots for epoch milestones matching keyword."""
    context_dir = os.path.join(target_dir, ".context")
    history_file = os.path.join(context_dir, "history.log")
    if not os.path.isfile(history_file):
        return ("No history.log found in context.", False)

    with open(history_file, "r", encoding="utf-8") as f:
        content = f.read()

    epochs = re.split(r"(?m)^(?=## Epoch \[)", content)
    kw_low = keyword.lower()
    matches = [ep.strip() for ep in epochs if ep.lstrip().startswith("## Epoch [") and kw_low in ep.lower()]
    if not matches:
        return (f"No milestones found matching '{keyword}'.", False)

    snapshots_dir = os.path.join(context_dir, "snapshots")
    available_zips = [f for f in os.listdir(snapshots_dir) if f.endswith(".zip")] if os.path.isdir(snapshots_dir) else []
    out = [f"=== Found {len(matches)} matching milestone(s) for '{keyword}' ===\n"]
    for m in matches:
        out.extend([m, ""])
    if available_zips:
        out.append(f"Available Compressed Snapshots ({len(available_zips)}):")
        out.extend(f"  - .context/snapshots/{z}" for z in available_zips[:5])
        if len(available_zips) > 5:
            out.append(f"  ... and {len(available_zips) - 5} more.")
    return ("\n".join(out), True)


def _add_jarvis_subparser(subparsers: Any) -> None:
    js_parser = subparsers.add_parser("jarvis-sync", help="Update bounded Jarvis assistant context")
    js_parser.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    js_parser.add_argument("--focus", required=True, help="Current user focus or task")
    js_parser.add_argument("--screen", default="", help="Compact active window / OCR summary")
    js_parser.add_argument("--learn", default="", help="Learned preference or self-improvement rule")
    js_parser.add_argument("--next", default="Await next Win+J prompt", dest="next_action", help="Immediate next action")
    js_parser.add_argument("--pref", action="append", default=[], help="Preference key=value (repeatable)")
    js_parser.add_argument("--snaps-dir", default="", help="Directory of temporary screen captures to prune")
    js_parser.add_argument("--keep-snaps", type=int, default=3, help="Number of newest captures to keep")
    js_parser.add_argument("--transcript", default="", help="Path to transcript.jsonl for bloat monitoring")
    js_parser.add_argument("--max-transcript-bytes", type=int, default=2097152, help="Rollover threshold in bytes")
    js_parser.add_argument("--json", action="store_true", help="Output result summary as JSON")


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ApexEngine Memory Distillation Engine")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_p = subparsers.add_parser("init", help="Initialize .context directory and templates")
    init_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    init_p.add_argument("--force", action="store_true", help="Force overwrite existing active_state.md and history.log")

    upd_p = subparsers.add_parser("update", help="Update active_state.md with bounded context")
    upd_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    upd_p.add_argument("--goal", required=True, help="Current goal / objective")
    upd_p.add_argument("--gate", required=True, help="Verification gate / command")
    upd_p.add_argument("--gate-status", default="PENDING", help="Status of the gate (PENDING, PASSED, FAILED)")
    upd_p.add_argument("--invariants", default="", help="Pinned invariants / key symbols")
    upd_p.add_argument("--next", required=True, dest="next_action", help="Immediate next action")
    upd_p.add_argument("--task", default="Active Task", help="Current active task name or ID")
    upd_p.add_argument("--status", default="IN_PROGRESS", help="Current task status")

    cp_p = subparsers.add_parser("checkpoint", help="Append an epoch record to history.log")
    cp_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    cp_p.add_argument("--msg", required=True, help="Checkpoint summary message")
    cp_p.add_argument("--status", default="COMPLETED", help="Epoch status (default: COMPLETED)")

    snap_p = subparsers.add_parser("snapshot", help="Create a compressed zip snapshot of current epoch")
    snap_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    snap_p.add_argument("--msg", default="", help="Snapshot description or milestone summary")

    q_p = subparsers.add_parser("query", help="Query past milestones and snapshots by keyword")
    q_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")
    q_p.add_argument("--keyword", required=True, help="Keyword to search in past epochs")

    st_p = subparsers.add_parser("status", help="Print active_state.md to stdout")
    st_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")

    step_p = subparsers.add_parser("step", help="Quick one-line active memory progress update")
    step_p.add_argument("message", help="Brief progress and immediate next step")
    step_p.add_argument("--dir", default=".", help="Target directory (default: current dir)")

    _add_jarvis_subparser(subparsers)
    return parser


def _dispatch_jarvis_sync(args: argparse.Namespace, target_dir: str) -> int:
    pref_map: Dict[str, str] = {}
    for item in args.pref:
        if item.find("=") != -1:
            k, v = item.split("=", 1)
            pref_map[k.strip()] = v.strip()
    summary = jarvis_sync(
        target_dir=target_dir,
        focus=args.focus,
        screen_summary=args.screen,
        learned_rule=args.learn,
        next_action=args.next_action,
        pref_kv=pref_map,
        snaps_dir=args.snaps_dir,
        keep_snaps=args.keep_snaps,
        transcript_path=args.transcript,
        max_transcript_bytes=args.max_transcript_bytes,
    )
    print(json.dumps(summary) if args.json else f"Jarvis synced in {target_dir} ({summary['active_state_bytes']} bytes)")
    return 0


def _dispatch_update(args: argparse.Namespace, target_dir: str) -> int:
    update_active_state(
        target_dir=target_dir, goal=args.goal, gate=args.gate, next_action=args.next_action,
        invariants=args.invariants, task=args.task, status=args.status, gate_status=args.gate_status,
    )
    print(f"Updated active_state.md in {target_dir}")
    return 0


def _dispatch_query_or_status(args: argparse.Namespace, target_dir: str) -> int:
    if args.command == "query":
        res, ok = query_history(target_dir, args.keyword)
        print(res, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    output, ok = get_status(target_dir)
    sys.stdout.write(output) if ok else sys.stderr.write(output + "\n")
    return 0 if ok else 1


def _dispatch_cli(args: argparse.Namespace, target_dir: str) -> int:
    if args.command == "init":
        init_context(target_dir, force=args.force)
        print(f"Initialized .context in {target_dir}")
        return 0
    if args.command == "update":
        return _dispatch_update(args, target_dir)
    if args.command == "checkpoint":
        checkpoint(target_dir, msg=args.msg, status=args.status)
        print(f"Logged checkpoint in {target_dir}")
        return 0
    if args.command == "snapshot":
        print(f"Created snapshot: {create_snapshot(target_dir, msg=args.msg)}")
        return 0
    if args.command in {"query", "status"}:
        return _dispatch_query_or_status(args, target_dir)
    if args.command == "step":
        quick_step(target_dir, args.message)
        print(f"Recorded step in {target_dir}")
        return 0
    if args.command == "jarvis-sync":
        return _dispatch_jarvis_sync(args, target_dir)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    """CLI Entrypoint for condense.py."""
    args = _build_cli_parser().parse_args(sys.argv[1:] if argv is None else argv)
    return _dispatch_cli(args, os.path.abspath(args.dir))


if __name__ == "__main__":
    sys.exit(main())
