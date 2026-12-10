# ApexEngine v4.0 Enforcement Rules

1. **Authoritative `.context/` Memory**: When `<APEX_SESSION_STATE>` or `<APEX_SUFFIX_STATE>` is injected, treat `.context/active_state.md` and `.context/invariants.json` as authoritative over conversational recall. Never edit `.context/invariants.json` or `.context/.gate_stamp.json` by hand; use `condense.py` / `invariant_store.py`.
2. **Gate 3 Hook Alerts (`<APEX_HOOK_ALERTS>`)**: `PostToolUse` runs incremental SAST, complexity, placeholder, dependency, invariant, and diagnostic checks on every edited file or failed command. Fix every flagged violation at its origin before continuing.
3. **Gate 4 Fresh Verification (`Stop` Gate)**: Before concluding after code edits, execute a real terminal verification command (`pytest`, `unittest`, `npm test`, `vitest`, `jest`, `go test`, `cargo test`, `mypy`, `ruff`, `tsc`, or `gatekeeper.py`) so `.context/.gate_stamp.json` matches the current workspace digest.
