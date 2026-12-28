#!/bin/bash
set -e

# GTD Framework Clean Install Script
# 1. Removes rendered target directories for the selected harness(es) (plus legacy copies for antigravity-cli)
# 2. Runs install.sh to validate, render, and install cleanly from src/ and harnesses/

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RENDERER="$SCRIPT_DIR/scripts/render_harness.py"
SRC_DIR="$SCRIPT_DIR/src"
HARNESSES_DIR="$SCRIPT_DIR/harnesses"
TARGET_HOME="$HOME"
SELECTED_HARNESSES=()
FORWARD_ARGS=()

while [ $# -gt 0 ]; do
    case "$1" in
        --harness)
            [ $# -ge 2 ] || { echo "Error: --harness requires an ID" >&2; exit 1; }
            SELECTED_HARNESSES+=("$2")
            FORWARD_ARGS+=(--harness "$2")
            shift 2
            ;;
        --home)
            [ $# -ge 2 ] || { echo "Error: --home requires a directory" >&2; exit 1; }
            TARGET_HOME="$2"
            FORWARD_ARGS+=(--home "$2")
            shift 2
            ;;
        *)
            echo "Error: Unknown argument '$1'" >&2
            echo "Usage: $0 [--harness <id>]... [--home <dir>]" >&2
            exit 1
            ;;
    esac
done

if [ ${#SELECTED_HARNESSES[@]} -eq 0 ]; then
    while IFS= read -r hid; do
        [ -n "$hid" ] && SELECTED_HARNESSES+=("$hid")
    done < <(python3 "$RENDERER" --harnesses-dir "$HARNESSES_DIR" --list-harnesses)
fi

RENDER_HARNESS_FLAGS=()
for hid in "${SELECTED_HARNESSES[@]}"; do
    RENDER_HARNESS_FLAGS+=(--harness "$hid")
done

echo "=== Step 1: Cleaning existing installed targets (home: $TARGET_HOME) ==="
while IFS= read -r dir; do
    if [ -n "$dir" ] && [ -e "$dir" ]; then
        echo "  Removing: $dir"
        rm -rf "$dir"
    fi
done < <(
    python3 "$RENDERER" \
        --src-dir "$SRC_DIR" \
        --harnesses-dir "$HARNESSES_DIR" \
        --home "$TARGET_HOME" \
        --clean-targets "${RENDER_HARNESS_FLAGS[@]}"
)

has_harness() {
    local target="$1"
    for hid in "${SELECTED_HARNESSES[@]}"; do
        if [ "$hid" = "$target" ]; then
            return 0
        fi
    done
    return 1
}

if has_harness "antigravity-cli"; then
    LEGACY_PATHS=(
        "$SCRIPT_DIR/.gemini/config/scripts/__pycache__"
        "$TARGET_HOME/.gemini/antigravity-cli/agents"
        "$TARGET_HOME/.gemini/antigravity-cli/skills"
        "$TARGET_HOME/.gemini/config/agents"
        "$TARGET_HOME/.gemini/config/scripts"
    )
    for dir in "${LEGACY_PATHS[@]}"; do
        if [ -d "$dir" ]; then
            echo "  Removing legacy: $dir"
            rm -rf "$dir"
        fi
    done
fi

if has_harness "pi"; then
    LEGACY_PATHS=(
        "$TARGET_HOME/.agents/skills"
        "$TARGET_HOME/.pi/agent/extensions/subagent"
        "$TARGET_HOME/.pi/agent/extensions/ask-question"
        "$TARGET_HOME/.pi/agent/extensions/compaction"
        "$TARGET_HOME/.pi/agent/extensions/timer"
        "$TARGET_HOME/.pi/agent/extensions/gtd-hooks"
        "$TARGET_HOME/.pi/agent/extensions/footer"
        "$TARGET_HOME/.pi/agent/extensions/pi-notify-agent"
        "$TARGET_HOME/.pi/agent/agents/self.md"
    )
    for path in "${LEGACY_PATHS[@]}"; do
        if [ -e "$path" ] || [ -L "$path" ]; then
            echo "  Removing legacy: $path"
            rm -rf "$path"
        fi
    done
fi

echo ""
echo "=== Step 2: Rendering and installing current repository ==="
"$SCRIPT_DIR/install.sh" "${FORWARD_ARGS[@]}"
