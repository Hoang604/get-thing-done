#!/bin/bash
set -euo pipefail

EVENT="${1:-post_invocation}"
PAYLOAD=$(cat)

CONV_ID=$(echo "$PAYLOAD" | jq -r '.conversationId // empty')
INV_NUM=$(echo "$PAYLOAD" | jq -r '.initialNumSteps // empty')

if [ -n "$CONV_ID" ] && [ -n "$INV_NUM" ]; then
    echo "$INV_NUM" > "/tmp/agy_turn_${CONV_ID}"
fi

if [ -n "$CONV_ID" ]; then
    ASK_FILE="/tmp/agy_ask_${CONV_ID}"

    case "$EVENT" in
        pre_invocation)
            echo "0" > "$ASK_FILE" 2>/dev/null || true
            ;;
        post_ask)
            echo "0" > "$ASK_FILE" 2>/dev/null || true
            ;;
        pre_ask)
            echo "1" > "$ASK_FILE" 2>/dev/null || true
            ;;
        stop)
            FULLY_IDLE=$(echo "$PAYLOAD" | jq -r '.fullyIdle // false')
            if [ "$FULLY_IDLE" = "true" ]; then
                echo "0" > "$ASK_FILE" 2>/dev/null || true
            fi
            ;;
    esac

    if [ "$EVENT" = "pre_ask" ] || [ "$EVENT" = "stop" ]; then
        echo '{"decision": "allow"}'
        exit 0
    fi
fi

echo "{}"
