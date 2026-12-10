# ApexEngine Windows PowerShell Installer
$ErrorActionPreference = "Stop"

Write-Host "==================================================" -ForegroundColor Cyan
Write-Host "          Installing ApexEngine v4.0.0            " -ForegroundColor Cyan
Write-Host "==================================================" -ForegroundColor Cyan

# Check Python
$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pythonCmd) {
    Write-Error "Python 3 is required to install ApexEngine."
    exit 1
}

$pythonExe = (& python -c "import sys; print(sys.executable)").Trim()
$scriptDir = $PSScriptRoot

# 1. Install standalone skill
$antigravitySkills = "$env:USERPROFILE\.gemini\config\skills"
if (Test-Path "$antigravitySkills") {
    $targetDir = "$antigravitySkills\apex-engine"
    Write-Host "Detected Google Antigravity skills directory: $targetDir" -ForegroundColor Green
} else {
    $targetDir = "$env:USERPROFILE\.apex-engine"
    Write-Host "Installing skill to user home: $targetDir" -ForegroundColor Green
}

New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
Copy-Item -Path "$scriptDir\SKILL.md" -Destination "$targetDir\" -Force
Copy-Item -Path "$scriptDir\scripts" -Destination "$targetDir\" -Recurse -Force
Copy-Item -Path "$scriptDir\templates" -Destination "$targetDir\" -Recurse -Force

# 2. Install native Antigravity plugin (~/.gemini/config/plugins/apex-engine)
$pluginDir = "$env:USERPROFILE\.gemini\config\plugins\apex-engine"
$pluginSkillDir = "$pluginDir\skills\apex-engine"
New-Item -ItemType Directory -Force -Path "$pluginDir\hooks" | Out-Null
New-Item -ItemType Directory -Force -Path "$pluginDir\rules" | Out-Null
New-Item -ItemType Directory -Force -Path $pluginSkillDir | Out-Null

Copy-Item -Path "$scriptDir\plugins\apex-engine\plugin.json" -Destination "$pluginDir\" -Force
Copy-Item -Path "$scriptDir\plugins\apex-engine\hooks\*" -Destination "$pluginDir\hooks\" -Recurse -Force
Copy-Item -Path "$scriptDir\plugins\apex-engine\rules\*" -Destination "$pluginDir\rules\" -Recurse -Force

# Sync skill payload inside plugin so hooks run standalone
Copy-Item -Path "$scriptDir\SKILL.md" -Destination "$pluginSkillDir\" -Force
Copy-Item -Path "$scriptDir\scripts" -Destination "$pluginSkillDir\" -Recurse -Force
Copy-Item -Path "$scriptDir\templates" -Destination "$pluginSkillDir\" -Recurse -Force

# Stamp exact sys.executable path into installed hooks.json
$srcHooks = "$scriptDir\plugins\apex-engine\hooks.json"
$dstHooks = "$pluginDir\hooks.json"
@'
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
'@ | & $pythonExe - $srcHooks $dstHooks

Write-Host "ApexEngine skill installed to $targetDir" -ForegroundColor Green
Write-Host "ApexEngine native plugin installed to $pluginDir (python: $pythonExe)" -ForegroundColor Green
Write-Host "Run 'python `"$targetDir\scripts\condense.py`" init' in any repository to begin." -ForegroundColor Yellow
