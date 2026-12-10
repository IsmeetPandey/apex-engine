#!/usr/bin/env bash
set -euo pipefail

echo "=================================================="
echo "          Installing ApexEngine v4.0.0            "
echo "=================================================="

# Check Python 3
if ! command -v python3 &>/dev/null; then
    echo "Error: python3 is required to install ApexEngine." >&2
    exit 1
fi

PYTHON_BIN=$(command -v python3)
PYTHON_EXE=$("$PYTHON_BIN" -c "import sys; print(sys.executable)")
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# 1. Install standalone skill
TARGET_DIR=""
if [ -d "$HOME/.gemini/config/skills" ]; then
    TARGET_DIR="$HOME/.gemini/config/skills/apex-engine"
    echo "Detected Google Antigravity environment: $TARGET_DIR"
elif [ -d "$HOME/.claude/skills" ]; then
    TARGET_DIR="$HOME/.claude/skills/apex-engine"
    echo "Detected Claude Code environment: $TARGET_DIR"
else
    TARGET_DIR="$HOME/.apex-engine"
    echo "Installing skill to user home: $TARGET_DIR"
fi

mkdir -p "$TARGET_DIR"
cp "$SCRIPT_DIR/SKILL.md" "$TARGET_DIR/"
cp -r "$SCRIPT_DIR/scripts" "$TARGET_DIR/"
cp -r "$SCRIPT_DIR/templates" "$TARGET_DIR/"

# 2. Install native Antigravity plugin (~/.gemini/config/plugins/apex-engine)
PLUGIN_DIR="$HOME/.gemini/config/plugins/apex-engine"
PLUGIN_SKILL_DIR="$PLUGIN_DIR/skills/apex-engine"
mkdir -p "$PLUGIN_DIR/hooks" "$PLUGIN_DIR/rules" "$PLUGIN_SKILL_DIR"

cp "$SCRIPT_DIR/plugins/apex-engine/plugin.json" "$PLUGIN_DIR/"
cp -r "$SCRIPT_DIR/plugins/apex-engine/hooks/." "$PLUGIN_DIR/hooks/"
cp -r "$SCRIPT_DIR/plugins/apex-engine/rules/." "$PLUGIN_DIR/rules/"
chmod +x "$PLUGIN_DIR/hooks/dispatch.py"

# Sync skill payload inside plugin so hooks run standalone
cp "$SCRIPT_DIR/SKILL.md" "$PLUGIN_SKILL_DIR/"
cp -r "$SCRIPT_DIR/scripts" "$PLUGIN_SKILL_DIR/"
cp -r "$SCRIPT_DIR/templates" "$PLUGIN_SKILL_DIR/"

# Stamp exact python3 sys.executable path into installed hooks.json
"$PYTHON_EXE" - "$SCRIPT_DIR/plugins/apex-engine/hooks.json" "$PLUGIN_DIR/hooks.json" << 'PYEOF'
import json
import sys

src_path, dst_path = sys.argv[1], sys.argv[2]
with open(src_path, "r", encoding="utf-8") as f:
    cfg = json.load(f)

py_prefix = f'"{sys.executable}" '


def patch_handlers(handlers):
    for handler in handlers:
        if isinstance(handler, dict):
            cmd = str(handler.get("command", ""))
            if cmd.startswith("python "):
                handler["command"] = py_prefix + cmd[7:]


for _, events in cfg.items():
    if not isinstance(events, dict):
        continue
    for event_name, entries in events.items():
        if not isinstance(entries, list):
            continue
        if event_name in ("PreToolUse", "PostToolUse"):
            for group in entries:
                if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                    patch_handlers(group["hooks"])
        else:
            patch_handlers(entries)

with open(dst_path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
PYEOF

echo "ApexEngine skill installed to $TARGET_DIR"
echo "ApexEngine native plugin installed to $PLUGIN_DIR (python: $PYTHON_EXE)"
echo "Run 'python3 $TARGET_DIR/scripts/condense.py init' in any repository to begin."
