#!/bin/bash
set -e

# Resolve workspace directory relative to this script
WORKSPACE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# 1. Sync Skills
SRC_SKILLS="$WORKSPACE_DIR/.gemini/antigravity-cli/skills"
DEST_SKILLS_CFG="$WORKSPACE_DIR/.gemini/config/skills"
DEST_SKILLS_AGENTS="$WORKSPACE_DIR/.agents/skills"

if [[ -d "$SRC_SKILLS" ]]; then
    mkdir -p "$DEST_SKILLS_CFG" "$DEST_SKILLS_AGENTS"
    echo "Syncing skills: $SRC_SKILLS -> $DEST_SKILLS_CFG & $DEST_SKILLS_AGENTS..."
    rm -rf "$DEST_SKILLS_CFG"/* "$DEST_SKILLS_AGENTS"/*
    cp -rf "$SRC_SKILLS/." "$DEST_SKILLS_CFG/"
    cp -rf "$SRC_SKILLS/." "$DEST_SKILLS_AGENTS/"
else
    echo "Warning: Source skills directory not found at $SRC_SKILLS"
fi

# 2. Remove stale custom agent target copies (all subagents now run via default agent + skill references)
rm -rf \
    "$WORKSPACE_DIR/.gemini/config/agents" \
    "$WORKSPACE_DIR/.agents/agents" \
    "$WORKSPACE_DIR/.agents/opencode/agents"

# 3. Sync shared instruction blocks: .gemini/GEMINI.md -> .agents/AGENTS.md
SRC_GEMINI_MD="$WORKSPACE_DIR/.gemini/GEMINI.md"
DEST_AGENTS_MD="$WORKSPACE_DIR/.agents/AGENTS.md"

if [[ -f "$SRC_GEMINI_MD" ]]; then
    echo "Syncing instructions: $SRC_GEMINI_MD -> $DEST_AGENTS_MD..."
    python3 - "$SRC_GEMINI_MD" "$DEST_AGENTS_MD" <<'PYEOF'
import re
import sys
from pathlib import Path

src_path = Path(sys.argv[1])
dst_path = Path(sys.argv[2])
text = src_path.read_text(encoding="utf-8")

TAGS = [
    "harness_injection",
    "communication_model",
    "challenge_response",
    "type_safety_policy",
    "engineering_policy",
    "security_policy",
    "runtime_policy",
    "command_execution",
]

blocks: list[str] = []
for tag in TAGS:
    m = re.search(rf"(?m)^<{tag}>[ \t]*\n.*?\n^</{tag}>[ \t]*$", text, flags=re.DOTALL)
    if m:
        blocks.append(m.group(0))

dst_path.parent.mkdir(parents=True, exist_ok=True)
dst_path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")
PYEOF
fi

# 5. Sync Plugins: .gemini/config/plugins -> .agents/plugins
SRC_PLUGINS="$WORKSPACE_DIR/.gemini/config/plugins"
DEST_PLUGINS_AGENTS="$WORKSPACE_DIR/.agents/plugins"

if [[ -d "$SRC_PLUGINS" ]]; then
    mkdir -p "$DEST_PLUGINS_AGENTS"
    echo "Syncing plugins: $SRC_PLUGINS -> $DEST_PLUGINS_AGENTS..."
    rm -rf "$DEST_PLUGINS_AGENTS"/*
    cp -rf "$SRC_PLUGINS/." "$DEST_PLUGINS_AGENTS/"
fi

echo "Done."

