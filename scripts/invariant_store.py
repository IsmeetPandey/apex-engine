#!/usr/bin/env python3
"""
ApexEngine Invariant Store Engine (invariant_store.py)
Authoritative state register ensuring zero variable amnesia and zero state drift.
Maintains .context/invariants.json with SHA-256 cryptographic tamper verification.
Zero external dependencies: Python 3.8+ standard library only.
"""

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import re
import sys
import threading
from typing import Any, Dict, Iterator, List, Optional, Tuple

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import hook_runtime as _hook_runtime
from hook_runtime import atomic_write_text, file_lock

_LOCK_TLS = getattr(_hook_runtime, "_APEX_LOCK_TLS", None)
if _LOCK_TLS is None:
    _LOCK_TLS = threading.local()
    _hook_runtime._APEX_LOCK_TLS = _LOCK_TLS

_TYPE_CHECKS = {
    "int": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "float": lambda v: isinstance(v, (float, int)) and not isinstance(v, bool),
    "string": lambda v: isinstance(v, str),
    "str": lambda v: isinstance(v, str),
    "bool": lambda v: isinstance(v, bool),
    "list": lambda v: isinstance(v, list),
    "dict": lambda v: isinstance(v, dict),
}


@contextlib.contextmanager
def _apex_lock(lock_path: str) -> Iterator[None]:
    """Re-entrant per-thread wrapper around hook_runtime.file_lock."""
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


def _is_real_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _infer_val_type(value: Any) -> str:
    """Infers canonical invariant type name from a Python literal."""
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "dict"
    return type(value).__name__


def _validate_numeric_bounds(name: str, value: Any, bounds: Dict[str, Any]) -> None:
    """Validates min/max bounds while rejecting bool/non-numeric values."""
    has_min = "min" in bounds
    has_max = "max" in bounds
    if not has_min and not has_max:
        return
    if not _is_real_number(value):
        raise ValueError(
            f"INV004: BoundaryConditionViolation: Numeric bounds require int/float for '{name}', got {type(value).__name__}"
        )
    if has_min:
        min_val = bounds["min"]
        if not _is_real_number(min_val):
            raise ValueError(f"INV004: BoundaryConditionViolation: Invalid min bound {min_val!r} for '{name}'")
        if value < min_val:
            raise ValueError(
                f"INV004: BoundaryConditionViolation: Value {value!r} for '{name}' is below min bound {min_val}"
            )
    if has_max:
        max_val = bounds["max"]
        if not _is_real_number(max_val):
            raise ValueError(f"INV004: BoundaryConditionViolation: Invalid max bound {max_val!r} for '{name}'")
        if value > max_val:
            raise ValueError(
                f"INV004: BoundaryConditionViolation: Value {value!r} for '{name}' exceeds max bound {max_val}"
            )


def _validate_regex_bound(name: str, value: Any, pattern_str: str) -> None:
    if not isinstance(value, str):
        raise ValueError(f"INV004: BoundaryConditionViolation: Regex bound requires string for '{name}'")
    try:
        pattern = re.compile(pattern_str)
    except re.error as exc:
        raise ValueError(f"INV004: BoundaryConditionViolation: Invalid regex '{pattern_str}': {exc}") from exc
    if not pattern.search(value):
        raise ValueError(
            f"INV004: BoundaryConditionViolation: Value {value!r} for '{name}' does not match regex '{pattern_str}'"
        )


def _validate_bounds(name: str, value: Any, bounds: Optional[Dict[str, Any]]) -> None:
    """Validates min, max, choices, and regex constraints."""
    if not bounds:
        return
    if not isinstance(bounds, dict):
        raise ValueError(f"INV004: BoundaryConditionViolation: Bounds for '{name}' must be a dict")
    _validate_numeric_bounds(name, value, bounds)
    if "choices" in bounds:
        choices = bounds["choices"]
        if not isinstance(choices, list):
            raise ValueError(f"INV004: BoundaryConditionViolation: 'choices' for '{name}' must be a list")
        if not any(type(c) is type(value) and c == value for c in choices):
            raise ValueError(
                f"INV004: BoundaryConditionViolation: Value {value!r} for '{name}' not in allowed choices {choices}"
            )
    if "regex" in bounds:
        _validate_regex_bound(name, value, bounds["regex"])


def _validate_monotonic_dag(allowed_transitions: Dict[str, List[str]]) -> None:
    """Rejects cycles in monotonic transition graphs via 3-color DFS."""
    if not isinstance(allowed_transitions, dict):
        raise ValueError("INV002: allowed_transitions must be a dictionary")
    state: Dict[str, int] = {}

    def _dfs(node: str) -> None:
        state[node] = 1
        neighbors = allowed_transitions.get(node, [])
        if not isinstance(neighbors, list):
            raise ValueError(f"INV002: Transitions for '{node}' must be a list")
        for nxt in neighbors:
            nxt_state = state.get(nxt, 0)
            if nxt_state == 1:
                raise ValueError("INV002: Cycle detected in monotonic transitions")
            if nxt_state == 0:
                _dfs(nxt)
        state[node] = 2

    for src in allowed_transitions:
        if state.get(src, 0) == 0:
            _dfs(src)


class InvariantStore:
    """Authoritative store for immutable constants, monotonic states, and ephemeral variables."""

    SCHEMA_VERSION = "1.0.0"

    def __init__(self, context_dir: str):
        self.context_dir = os.path.abspath(context_dir)
        self.store_path = os.path.join(self.context_dir, "invariants.json")
        self._lock_path = os.path.join(self.context_dir, ".apex.lock")
        self._ensure_store()

    def _ensure_store(self) -> None:
        os.makedirs(self.context_dir, exist_ok=True)
        with _apex_lock(self._lock_path):
            if not os.path.isfile(self.store_path):
                initial_data = {
                    "version": self.SCHEMA_VERSION,
                    "last_updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "checksum": "",
                    "registers": {"immutable": {}, "monotonic": {}, "ephemeral": {}},
                }
                initial_data["checksum"] = self._compute_checksum(initial_data["registers"])
                self._save_raw(initial_data)

    def _compute_checksum(self, registers: Dict[str, Any]) -> str:
        """Computes SHA-256 digest over canonical JSON serialization."""
        serialized = json.dumps(registers, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    def _load_raw(self) -> Dict[str, Any]:
        with open(self.store_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _save_raw(self, data: Dict[str, Any]) -> None:
        data["last_updated"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        data["checksum"] = self._compute_checksum(data["registers"])
        atomic_write_text(self.store_path, json.dumps(data, indent=2) + "\n")

    def verify_integrity(self) -> Tuple[bool, str]:
        """Validates that .context/invariants.json has not been tampered with out-of-band."""
        if not os.path.isfile(self.store_path):
            return False, "Store file missing (.context/invariants.json)"
        try:
            data = self._load_raw()
        except (OSError, json.JSONDecodeError) as e:
            return False, f"JSON parse failure: {e}"

        expected = self._compute_checksum(data.get("registers", {}))
        actual = data.get("checksum", "")
        if actual != expected:
            return False, f"Checksum mismatch: expected {expected[:12]}, found {actual[:12]} (INV005: TamperChecksumViolation)"
        return True, "Integrity verified"

    def bind_immutable(
        self,
        name: str,
        value: Any,
        val_type: Optional[str] = None,
        bounds: Optional[Dict[str, Any]] = None,
        desc: str = "",
        source: str = "user",
    ) -> None:
        """Binds a variable to the immutable register. Write-once, read-forever."""
        with _apex_lock(self._lock_path):
            valid, msg = self.verify_integrity()
            if not valid:
                raise ValueError(f"Cannot bind to tampered store: {msg}")
            data = self._load_raw()
            immutable = data["registers"]["immutable"]
            if name in immutable:
                existing = immutable[name]
                if type(existing["value"]) is not type(value) or existing["value"] != value:
                    raise ValueError(
                        f"INV001: ImmutableMutationViolation: Cannot mutate immutable symbol '{name}' "
                        f"from {existing['value']!r} to {value!r}"
                    )
                return
            resolved_type = val_type if val_type is not None else _infer_val_type(value)
            checker = _TYPE_CHECKS.get(resolved_type)
            if checker is not None and not checker(value):
                raise ValueError(
                    f"INV003: TypeMismatchViolation: Value {value!r} does not match declared type '{resolved_type}'"
                )
            _validate_bounds(name, value, bounds)
            immutable[name] = {
                "type": resolved_type,
                "value": value,
                "locked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "source": source,
                "description": desc,
                "bounds": bounds or {},
            }
            self._save_raw(data)

    def bind_monotonic(
        self,
        name: str,
        initial_value: str,
        allowed_transitions: Dict[str, List[str]],
        desc: str = "",
    ) -> None:
        """Binds a state variable with directed monotonic transitions (DAG)."""
        _validate_monotonic_dag(allowed_transitions)
        with _apex_lock(self._lock_path):
            valid, msg = self.verify_integrity()
            if not valid:
                raise ValueError(f"Cannot bind to tampered store: {msg}")
            data = self._load_raw()
            monotonic = data["registers"]["monotonic"]
            if name in monotonic:
                existing = monotonic[name]
                if existing["current_value"] == initial_value:
                    return
                raise ValueError(f"Monotonic variable '{name}' already declared with state '{existing['current_value']}'")

            monotonic[name] = {
                "type": "string",
                "current_value": initial_value,
                "allowed_transitions": allowed_transitions,
                "description": desc,
                "history": [
                    {"from": None, "to": initial_value, "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat()}
                ],
            }
            self._save_raw(data)

    def transition_monotonic(self, name: str, to_value: str, reason: str = "") -> None:
        """Executes a validated forward transition on a monotonic state variable."""
        with _apex_lock(self._lock_path):
            valid, msg = self.verify_integrity()
            if not valid:
                raise ValueError(f"Cannot transition in tampered store: {msg}")
            data = self._load_raw()
            monotonic = data["registers"]["monotonic"]
            if name not in monotonic:
                raise KeyError(f"Monotonic variable '{name}' not found in store")

            record = monotonic[name]
            current = record["current_value"]
            if current == to_value:
                return
            allowed = record.get("allowed_transitions", {}).get(current, [])
            if not any(cand == to_value for cand in allowed):
                raise ValueError(
                    f"INV002: MonotonicRegressionViolation: Transition for '{name}' from '{current}' to '{to_value}' "
                    f"is prohibited. Permitted transitions: {allowed}"
                )
            record["current_value"] = to_value
            entry: Dict[str, Any] = {
                "from": current,
                "to": to_value,
                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            if reason:
                entry["reason"] = reason
            record["history"].append(entry)
            self._save_raw(data)

    def bind_ephemeral(
        self,
        name: str,
        value: Any,
        val_type: Optional[str] = None,
        expires_on_checkpoint: bool = True,
    ) -> None:
        """Binds a task-scoped variable cleared on milestone checkpoint."""
        with _apex_lock(self._lock_path):
            valid, msg = self.verify_integrity()
            if not valid:
                raise ValueError(f"Cannot bind to tampered store: {msg}")
            data = self._load_raw()
            resolved_type = val_type if val_type is not None else _infer_val_type(value)
            data["registers"]["ephemeral"][name] = {
                "type": resolved_type,
                "value": value,
                "expires_on_checkpoint": expires_on_checkpoint,
                "bound_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            self._save_raw(data)

    def clear_ephemeral(self) -> None:
        """Prunes all ephemeral registers upon milestone completion after integrity check."""
        with _apex_lock(self._lock_path):
            valid, msg = self.verify_integrity()
            if not valid:
                raise ValueError(f"Cannot clear ephemeral in tampered store: {msg}")
            data = self._load_raw()
            data["registers"]["ephemeral"] = {}
            self._save_raw(data)

    def get_invariants(self) -> Dict[str, Any]:
        """Returns all registered invariants."""
        return self._load_raw().get("registers", {})

    def _format_bounds_cell(self, item: Dict[str, Any]) -> str:
        bounds = item.get("bounds") or {}
        if "min" in bounds and "max" in bounds:
            return f"[{bounds['min']}..{bounds['max']}]"
        if "choices" in bounds:
            return f"in {bounds['choices']}"
        if "regex" in bounds:
            return f"pattern: {bounds['regex']}"
        return "exact"

    def render_markdown_table(self, max_bytes: int = 600) -> str:
        """Renders active invariants as a Markdown table strictly <= max_bytes."""
        regs = self.get_invariants()
        lines = [
            "## 🔒 Pinned Invariant Register",
            "| Symbol | Type | Value | Reg | Constraint |",
            "|:-------|:-----|:------|:----|:-----------|",
        ]
        for name, item in sorted(regs.get("immutable", {}).items()):
            val = str(item.get("value"))
            val = val[:17] + "..." if len(val) > 20 else val
            lines.append(f"| `{name}` | {item.get('type')} | `{val}` | IMMUTABLE | {self._format_bounds_cell(item)} |")
        for name, item in sorted(regs.get("monotonic", {}).items()):
            lines.append(f"| `{name}` | state | `{item.get('current_value')}` | MONOTONIC | forward DAG |")

        table = "\n".join(lines)
        if len(table.encode("utf-8")) <= max_bytes:
            return table
        return _truncate_markdown_table(lines, max_bytes)


def _truncate_markdown_table(lines: List[str], max_bytes: int) -> str:
    """Truncates Markdown table rows to fit within max_bytes."""
    ellipsis = "| ... | ... | ... | ... | ... |"
    rows = lines[:3]
    for row in lines[3:]:
        candidate = "\n".join(rows + [row, ellipsis])
        if len(candidate.encode("utf-8")) <= max_bytes:
            rows.append(row)
        else:
            rows.append(ellipsis)
            break
    else:
        if rows and rows[-1] != ellipsis:
            rows.append(ellipsis)

    table = "\n".join(rows)
    while len(table.encode("utf-8")) > max_bytes and len(rows) > 3:
        rows.pop(-2 if len(rows) > 4 else -1)
        table = "\n".join(rows)
    return table


def _infer_cli_value(raw_val: str) -> Tuple[Any, str]:
    if raw_val.isdigit() or (raw_val.startswith("-") and raw_val[1:].isdigit()):
        return int(raw_val), "int"
    if "." in raw_val:
        try:
            return float(raw_val), "float"
        except ValueError:
            return raw_val, "string"
    if raw_val.lower() in {"true", "false"}:
        return raw_val.lower() == "true", "bool"
    return raw_val, "string"


def _parse_cli_value(raw_val: str, val_type: Optional[str]) -> Tuple[Any, str]:
    """Parses CLI literal value with explicit or inferred type."""
    if val_type is None:
        return _infer_cli_value(raw_val)
    if val_type == "int":
        return int(raw_val), "int"
    if val_type == "float":
        return float(raw_val), "float"
    if val_type == "bool":
        low = raw_val.lower()
        if low in {"true", "1", "yes"}:
            return True, "bool"
        if low in {"false", "0", "no"}:
            return False, "bool"
        raise ValueError(f"Invalid boolean literal: {raw_val!r}")
    if val_type in {"list", "dict"}:
        parsed = json.loads(raw_val)
        expected = list if val_type == "list" else dict
        if not isinstance(parsed, expected):
            raise ValueError(f"Expected JSON {val_type} for value {raw_val!r}")
        return parsed, val_type
    return raw_val, val_type


def _parse_range_bounds(stripped: str) -> Dict[str, Any]:
    parts = stripped.split(":")
    if len(parts) != 2:
        raise ValueError("Range bounds must have exact format 'min:max'")
    bounds: Dict[str, Any] = {}
    if parts[0]:
        bounds["min"] = float(parts[0]) if "." in parts[0] else int(parts[0])
    if parts[1]:
        bounds["max"] = float(parts[1]) if "." in parts[1] else int(parts[1])
    return bounds


def _parse_cli_bounds(raw_bounds: Optional[str]) -> Optional[Dict[str, Any]]:
    """Parses --bounds JSON or min:max range string cleanly."""
    if not raw_bounds:
        return None
    stripped = raw_bounds.strip()
    if not stripped.startswith("{") and ":" in stripped:
        return _parse_range_bounds(stripped)
    parsed = json.loads(stripped)
    if not isinstance(parsed, dict):
        raise ValueError("Bounds must be a JSON object or min:max range")
    return parsed


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ApexEngine Invariant Store Engine")
    subparsers = parser.add_subparsers(dest="command", required=True)

    bind_p = subparsers.add_parser("bind", help="Bind an invariant variable")
    bind_p.add_argument("name", help="Symbol name (e.g., PORT, BASELINE_SCORE)")
    bind_p.add_argument("value", help="Literal value to store")
    bind_p.add_argument("--dir", default=".", help="Target project directory")
    bind_p.add_argument("--type", dest="val_type", choices=["int", "float", "string", "bool", "list", "dict"], help="Explicit primitive type")
    bind_p.add_argument("--immutable", action="store_true", default=True, help="Register as immutable (default: True)")
    bind_p.add_argument("--monotonic", action="store_true", help="Register as monotonic state variable")
    bind_p.add_argument("--transitions", help="JSON map of allowed transitions for monotonic state")
    bind_p.add_argument("--bounds", help="Bounds specification (e.g. min:max or json)")
    bind_p.add_argument("--desc", default="", help="Description of invariant purpose")

    trans_p = subparsers.add_parser("transition", help="Transition a monotonic state variable")
    trans_p.add_argument("name", help="Monotonic symbol name")
    trans_p.add_argument("to_value", help="Target state value")
    trans_p.add_argument("--dir", default=".", help="Target project directory")
    trans_p.add_argument("--reason", default="", help="Reason for state transition")

    verify_p = subparsers.add_parser("verify", help="Verify integrity of .context/invariants.json")
    verify_p.add_argument("--dir", default=".", help="Target project directory")

    table_p = subparsers.add_parser("table", help="Render Markdown invariant table")
    table_p.add_argument("--dir", default=".", help="Target project directory")
    table_p.add_argument("--max-bytes", type=int, default=600, help="Maximum byte budget (default: 600)")
    return parser


def _handle_bind(store: InvariantStore, args: argparse.Namespace) -> int:
    parsed_val, val_type = _parse_cli_value(args.value, args.val_type)
    bounds_dict = _parse_cli_bounds(args.bounds)
    if args.monotonic:
        transitions = json.loads(args.transitions) if args.transitions else {}
        store.bind_monotonic(args.name, str(parsed_val), transitions, desc=args.desc)
        print(f"=== Monotonic State Registered: '{args.name}' = '{parsed_val}' ===")
        return 0
    store.bind_immutable(args.name, parsed_val, val_type=val_type, bounds=bounds_dict, desc=args.desc)
    print(f"=== Immutable Invariant Registered: '{args.name}' = {parsed_val!r} ({val_type}) ===")
    return 0


def main(argv=None) -> int:
    """CLI helper for invariant operations."""
    args = _build_cli_parser().parse_args(sys.argv[1:] if argv is None else argv)
    store = InvariantStore(os.path.join(os.path.abspath(args.dir), ".context"))

    try:
        if args.command == "verify":
            ok, msg = store.verify_integrity()
            if ok:
                print(f"=== Invariant Integrity Approved: {msg} ===")
                return 0
            print(f"❌ Invariant Integrity Violation: {msg}", file=sys.stderr)
            return 1
        if args.command == "table":
            print(store.render_markdown_table(max_bytes=args.max_bytes))
            return 0
        if args.command == "bind":
            return _handle_bind(store, args)
        if args.command == "transition":
            store.transition_monotonic(args.name, args.to_value, reason=args.reason)
            print(f"=== Monotonic State Transitioned: '{args.name}' -> '{args.to_value}' ===")
            return 0
    except (ValueError, KeyError, json.JSONDecodeError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
