#!/bin/bash
set -e

# GTD Framework Install Script (Harness-Rendered Global Install)
# Renders skills, plugins, and rules from src/ using harnesses/<id>.json manifests,
# then installs harness-specific runtime assets (hooks, scripts, statusline).

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
RENDERER="$SCRIPT_DIR/scripts/render_harness.py"
SRC_DIR="$SCRIPT_DIR/src"
HARNESSES_DIR="$SCRIPT_DIR/harnesses"
TARGET_HOME="$HOME"
SELECTED_HARNESSES=()

usage() {
    echo "Usage: $0 [--harness <id>]... [--home <dir>]"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --harness)
            [ $# -ge 2 ] || { echo "Error: --harness requires an ID" >&2; exit 1; }
            SELECTED_HARNESSES+=("$2")
            shift 2
            ;;
        --home)
            [ $# -ge 2 ] || { echo "Error: --home requires a directory" >&2; exit 1; }
            TARGET_HOME="$2"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Error: Unknown argument '$1'" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if [ ! -f "$RENDERER" ]; then
    echo "Error: Renderer not found at $RENDERER" >&2
    exit 1
fi

if [ ${#SELECTED_HARNESSES[@]} -eq 0 ]; then
    while IFS= read -r hid; do
        [ -n "$hid" ] && SELECTED_HARNESSES+=("$hid")
    done < <(python3 "$RENDERER" --harnesses-dir "$HARNESSES_DIR" --list-harnesses)
fi

if [ ${#SELECTED_HARNESSES[@]} -eq 0 ]; then
    echo "Error: No harness manifests found in $HARNESSES_DIR" >&2
    exit 1
fi

echo "Installing GTD Framework (Target home: $TARGET_HOME)..."
echo "  Harnesses: ${SELECTED_HARNESSES[*]}"

# 1. Fail-fast validation before touching any target file.
VALIDATE_ARGS=()
for hid in "${SELECTED_HARNESSES[@]}"; do
    VALIDATE_ARGS+=("$HARNESSES_DIR/$hid.json")
done
python3 "$RENDERER" \
    --src-dir "$SRC_DIR" \
    --harnesses-dir "$HARNESSES_DIR" \
    --validate "${VALIDATE_ARGS[@]}"

# 2. Render skills, plugins, and global rules for each selected harness.
RENDER_HARNESS_FLAGS=()
for hid in "${SELECTED_HARNESSES[@]}"; do
    RENDER_HARNESS_FLAGS+=(--harness "$hid")
done
python3 "$RENDERER" \
    --src-dir "$SRC_DIR" \
    --harnesses-dir "$HARNESSES_DIR" \
    --home "$TARGET_HOME" \
    --render "${RENDER_HARNESS_FLAGS[@]}"

has_harness() {
    local target="$1"
    for hid in "${SELECTED_HARNESSES[@]}"; do
        if [ "$hid" = "$target" ]; then
            return 0
        fi
    done
    return 1
}

# 3. Install Antigravity CLI runtime hooks, scripts, statusline, and settings.
if has_harness "antigravity-cli"; then
    TARGET_GEMINI="$TARGET_HOME/.gemini"
    mkdir -p "$TARGET_GEMINI/antigravity-cli" "$TARGET_GEMINI/config/scripts"

    if [ -f "$SCRIPT_DIR/.gemini/antigravity-cli/statusline.sh" ]; then
        cp "$SCRIPT_DIR/.gemini/antigravity-cli/statusline.sh" "$TARGET_GEMINI/antigravity-cli/statusline.sh"
        chmod +x "$TARGET_GEMINI/antigravity-cli/statusline.sh"
    fi

    if [ -f "$SCRIPT_DIR/.gemini/config/hooks.json" ]; then
        cp "$SCRIPT_DIR/.gemini/config/hooks.json" "$TARGET_GEMINI/config/hooks.json"
    fi

    if [ -d "$SCRIPT_DIR/.gemini/config/scripts" ]; then
        cp -r "$SCRIPT_DIR/.gemini/config/scripts/." "$TARGET_GEMINI/config/scripts/"
        for script in "$TARGET_GEMINI/config/scripts"/*.sh "$TARGET_GEMINI/config/scripts"/*.py; do
            [ -e "$script" ] || continue
            chmod +x "$script"
        done
    fi

    rm -f "$TARGET_GEMINI/config/scripts/init-python-agent.sh" "$TARGET_HOME/.local/bin/init-python-agent"
    mkdir -p "$TARGET_HOME/.local/bin"
    ln -sf "$TARGET_GEMINI/config/scripts/init-gtd-agent.sh" "$TARGET_HOME/.local/bin/init-gtd-agent"
    ln -sf "$TARGET_GEMINI/config/scripts/quota_tracer.py" "$TARGET_HOME/.local/bin/quota-trace"

    # Configure statusLine in settings.json if not present.
    SETTINGS_FILE="$TARGET_GEMINI/antigravity-cli/settings.json"
    python3 - "$SETTINGS_FILE" <<'PYEOF'
import os
import re
import sys

settings_file = os.path.expanduser(sys.argv[1])
os.makedirs(os.path.dirname(settings_file), exist_ok=True)

status_block_comma = '''  "statusLine": {
    "type": "command",
    "command": "~/.gemini/antigravity-cli/statusline.sh"
  },
'''

status_block_single = '''  "statusLine": {
    "type": "command",
    "command": "~/.gemini/antigravity-cli/statusline.sh"
  }
'''

if not os.path.exists(settings_file):
    with open(settings_file, "w", encoding="utf-8") as f:
        f.write("{\n" + status_block_single + "}\n")
else:
    with open(settings_file, "r", encoding="utf-8") as f:
        content = f.read()

    if not re.search(r'"statusLine"\s*:', content):
        first_brace = content.find("{")
        if first_brace == -1:
            new_content = "{\n" + status_block_single + "}\n"
        else:
            rest = content[first_brace + 1:].strip()
            if rest == "" or rest == "}":
                new_content = content[:first_brace + 1] + "\n" + status_block_single + "}\n"
            else:
                new_content = content[:first_brace + 1] + "\n" + status_block_comma + content[first_brace + 1:]
        with open(settings_file, "w", encoding="utf-8") as f:
            f.write(new_content)
PYEOF
fi

# 4. Install Codex hooks when the codex harness is selected.
if has_harness "codex" && [ -d "$SCRIPT_DIR/.codex/hooks" ]; then
    TARGET_CODEX_DIR="${CODEX_HOME:-$TARGET_HOME/.codex}"
    echo "  Installing Codex hooks -> $TARGET_CODEX_DIR/hooks"
    mkdir -p "$TARGET_CODEX_DIR/hooks"
    cp -r "$SCRIPT_DIR/.codex/hooks/." "$TARGET_CODEX_DIR/hooks/"
    chmod +x "$TARGET_CODEX_DIR/hooks/critical_instructions.sh"

    CODEX_HOOKS_SRC="$SCRIPT_DIR/.codex/hooks.json.template"
    CODEX_HOOKS_DST="$TARGET_CODEX_DIR/hooks.json"
    python3 - "$CODEX_HOOKS_SRC" "$CODEX_HOOKS_DST" <<'PYEOF'
import json
import os
import shutil
import sys

src, dst = sys.argv[1], sys.argv[2]

with open(src, encoding="utf-8") as f:
    incoming = json.load(f)

existing = {}
if os.path.exists(dst):
    try:
        with open(dst, encoding="utf-8") as f:
            existing = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError):
        backup = dst + ".bak"
        shutil.copy2(dst, backup)
        print(f"    Existing Codex hooks not valid JSON, backed up to {backup}")

def merge(base, override):
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        elif isinstance(value, list) and isinstance(result.get(key), list):
            result[key] = result[key] + [item for item in value if item not in result[key]]
        else:
            result[key] = value
    return result

merged = merge(existing, incoming)
with open(dst, "w", encoding="utf-8") as f:
    json.dump(merged, f, indent=2, ensure_ascii=False)
    f.write("\n")
PYEOF
fi

# 5. Install OpenCode config & plugins when the opencode harness is selected.
OPENCODE_ASSETS_DIR="$SCRIPT_DIR/harnesses/assets/opencode"
if has_harness "opencode" && [ -d "$OPENCODE_ASSETS_DIR" ]; then
    OPENCODE_CFG_SRC="$OPENCODE_ASSETS_DIR/opencode.json"
    OPENCODE_CFG_DIR="$TARGET_HOME/.config/opencode"
    OPENCODE_CFG_DST="$OPENCODE_CFG_DIR/opencode.json"

    if [ -f "$OPENCODE_CFG_SRC" ]; then
        echo "  Merging OpenCode config -> $OPENCODE_CFG_DST"
        mkdir -p "$OPENCODE_CFG_DIR"
        python3 - "$OPENCODE_CFG_SRC" "$OPENCODE_CFG_DST" <<'PYEOF'
import json
import os
import shutil
import sys

src, dst = sys.argv[1], sys.argv[2]

with open(src, encoding="utf-8") as f:
    incoming = json.load(f)

existing = {}
if os.path.exists(dst):
    try:
        with open(dst, encoding="utf-8") as f:
            existing = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError):
        backup = dst + ".bak"
        shutil.copy2(dst, backup)
        print(f"    Existing config not valid JSON, backed up to {backup}")

def deep_merge(base, override):
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result

merged = deep_merge(existing, incoming)
with open(dst, "w", encoding="utf-8") as f:
    json.dump(merged, f, indent=2, ensure_ascii=False)
    f.write("\n")
PYEOF
    fi

    OPENCODE_PLUGINS_SRC="$OPENCODE_ASSETS_DIR/plugins"
    OPENCODE_PLUGINS_DST="$OPENCODE_CFG_DIR/plugins"
    if [ -d "$OPENCODE_PLUGINS_SRC" ]; then
        echo "  Installing OpenCode plugins -> $OPENCODE_PLUGINS_DST"
        mkdir -p "$OPENCODE_PLUGINS_DST"
        for f in "$OPENCODE_PLUGINS_SRC"/*.ts; do
            [ -e "$f" ] || continue
            cp "$f" "$OPENCODE_PLUGINS_DST/"
        done
    fi
fi

# 6. Install Pi extensions and agents when the pi harness is selected.
PI_ASSETS_DIR="$SCRIPT_DIR/harnesses/assets/pi"
if has_harness "pi" && [ -d "$PI_ASSETS_DIR" ]; then
    PI_AGENT_DIR="$TARGET_HOME/.pi/agent"

    if [ -d "$PI_ASSETS_DIR/extensions" ]; then
        echo "  Installing Pi extensions -> $PI_AGENT_DIR/extensions"
        mkdir -p "$PI_AGENT_DIR/extensions"
        for ext_dir in "$PI_ASSETS_DIR/extensions"/*; do
            [ -d "$ext_dir" ] || continue
            ext_name="$(basename "$ext_dir")"
            rm -rf "$PI_AGENT_DIR/extensions/$ext_name"
            cp -r "$ext_dir" "$PI_AGENT_DIR/extensions/$ext_name"
        done
    fi

    if [ -d "$PI_ASSETS_DIR/agents" ]; then
        echo "  Installing Pi agents -> $PI_AGENT_DIR/agents"
        mkdir -p "$PI_AGENT_DIR/agents"
        for agent_file in "$PI_ASSETS_DIR/agents"/*.md; do
            [ -e "$agent_file" ] || continue
            cp "$agent_file" "$PI_AGENT_DIR/agents/$(basename "$agent_file")"
        done
    fi

    USAGE_METRICS_CLI="$PI_AGENT_DIR/extensions/usage-metrics/cli.ts"
    if [ -f "$USAGE_METRICS_CLI" ]; then
        chmod +x "$USAGE_METRICS_CLI"
        mkdir -p "$TARGET_HOME/.local/bin"
        ln -sf "$USAGE_METRICS_CLI" "$TARGET_HOME/.local/bin/pi-usage-report"
        node "$USAGE_METRICS_CLI" --import >/dev/null 2>&1 || true
    fi
fi

echo ""
echo "✓ Installation complete! (Harnesses: ${SELECTED_HARNESSES[*]})"
