#!/bin/bash
set -euo pipefail

# ─── ANSI Helpers (TrueColor 24-bit palette) ──────────────────────────────────
R="\033[0m"         # Reset
B="\033[1m"         # Bold

FG_RED="\033[38;2;205;49;49m"
FG_YELLOW="\033[38;2;229;229;16m"
FG_BLUE="\033[38;2;36;114;200m"
FG_MAGENTA="\033[38;2;188;63;188m"
FG_CYAN="\033[38;2;65;145;210m"
FG_WHITE="\033[38;2;229;229;229m"
FG_GRAY="\033[38;2;128;134;148m"
FG_BRIGHT_RED="\033[38;2;241;76;76m"
FG_BRIGHT_GREEN="\033[38;2;51;218;122m"
FG_BRIGHT_YELLOW="\033[38;2;245;245;67m"
FG_BRIGHT_BLUE="\033[38;2;59;142;234m"
FG_BRIGHT_MAGENTA="\033[38;2;192;97;203m"
FG_BRIGHT_CYAN="\033[38;2;51;199;222m"
FG_BRIGHT_WHITE="\033[38;2;255;255;255m"

EFFORT_LOW_COLOR="\033[38;2;129;201;149m"
EFFORT_MED_COLOR="\033[38;2;162;115;76m"
EFFORT_HIGH_COLOR="\033[38;2;192;28;40m"
EFFORT_XHIGH_COLOR="\033[38;2;163;71;186m"

NUM_COLOR="${FG_BRIGHT_WHITE}${B}"

RAW_INPUT=$(cat)

# ─── Parse JSON from stdin ───────────────────────────────────────────────────
{
  read -r STATE
  read -r USED_PCT
  read -r VCS_BRANCH
  read -r VCS_DIRTY
  read -r MODEL
  read -r COLS
  read -r COST_IN_TOKENS
  read -r OUT_TOKENS
  read -r CACHE_TOKENS
  read -r CACHE_CREATE_TOKENS
  read -r CONV_ID
  read -r Q5H_FRAC
  read -r Q5H_RESET
  read -r QWK_FRAC
  read -r QWK_RESET
  read -r EMAIL
  read -r TASK_COUNT
  read -r PENDING_INPUTS
  read -r RUNNING_SUBAGENTS
  read -r TOOL_CONFIRM_PENDING
  read -r EFFORT
  read -r Q5H_RESET_TIME
  read -r QWK_RESET_TIME
  read -r DUMMY
} <<< "$(
  echo "$RAW_INPUT" | jq -r '
    (.agent_state // "idle"),
    (.context_window.used_percentage // 0),
    (.vcs.branch // ""),
    (.vcs.dirty // false),
    (.model.display_name // ""),
    (.terminal_width // 80),
    (.context_window.current_usage.input_tokens // 0),
    (.context_window.current_usage.output_tokens // 0),
    (.context_window.current_usage.cache_read_input_tokens // 0),
    (.context_window.current_usage.cache_creation_input_tokens // 0),
    (.conversation_id // ""),
    (.quota["gemini-5h"].remaining_fraction // .quota["3p-5h"].remaining_fraction // .quotas["gemini-5h"].remaining_fraction // ."gemini-5h".remaining_fraction // ""),
    (.quota["gemini-5h"].reset_in_seconds // .quota["3p-5h"].reset_in_seconds // .quotas["gemini-5h"].reset_in_seconds // ."gemini-5h".reset_in_seconds // ""),
    (.quota["gemini-weekly"].remaining_fraction // .quota["3p-weekly"].remaining_fraction // .quotas["gemini-weekly"].remaining_fraction // ."gemini-weekly".remaining_fraction // ""),
    (.quota["gemini-weekly"].reset_in_seconds // .quota["3p-weekly"].reset_in_seconds // .quotas["gemini-weekly"].reset_in_seconds // ."gemini-weekly".reset_in_seconds // ""),
    (.email // .user.email // ""),
    (.task_count // 0),
    (.pending_input_count // 0),
    ([.subagents[]? | select(.status == "running")] | length),
    (.tool_confirmation_pending // false),
    (.model.effort // ""),
    (.quota["gemini-5h"].reset_time // .quota["3p-5h"].reset_time // .quotas["gemini-5h"].reset_time // ."gemini-5h".reset_time // ""),
    (.quota["gemini-weekly"].reset_time // .quota["3p-weekly"].reset_time // .quotas["gemini-weekly"].reset_time // ."gemini-weekly".reset_time // ""),
    "EOF"
  ' 2>/dev/null || printf "idle\n0\n\nfalse\n\n80\n0\n0\n0\n0\n\n\n\n\n\n\n0\n0\n0\nfalse\n\n\n\nEOF\n"
)"

# ─── Write Raw Input to tmp/conversation_id/turn-<x>/statusline_input.json ───
if [ -n "$CONV_ID" ]; then
  TURN_VAL=$(cat "/tmp/agy_turn_${CONV_ID}" 2>/dev/null || echo "0")
  CONV_STATUS_DIR="/tmp/agy_statusline/${CONV_ID}"
  SAVE_DIR="${CONV_STATUS_DIR}/turn-${TURN_VAL}"
  mkdir -p "$SAVE_DIR" 2>/dev/null || true
  printf "%s\n" "$RAW_INPUT" > "${SAVE_DIR}/statusline_input.json" 2>/dev/null || true
  printf "%s\n" "$RAW_INPUT" > "${CONV_STATUS_DIR}/latest.json" 2>/dev/null || true
fi

# ─── Helper Formatters ───────────────────────────────────────────────────────
format_duration() {
  local s="${1:-}"
  if [ -z "$s" ] || [ "$s" = "null" ]; then
    echo ""
    return
  fi
  local sec=${s%.*}
  if [ "$sec" -le 0 ] 2>/dev/null; then
    echo ""
    return
  fi
  local d=$((sec / 86400))
  local rem=$((sec % 86400))
  local h=$((rem / 3600))
  local rem2=$((rem % 3600))
  local m=$((rem2 / 60))

  if [ "$d" -gt 0 ]; then
    if [ "$h" -gt 0 ]; then
      echo "${d}d ${h}h"
    else
      echo "${d}d"
    fi
  elif [ "$h" -gt 0 ]; then
    if [ "$m" -gt 0 ]; then
      echo "${h}h ${m}m"
    else
      echo "${h}h"
    fi
  else
    echo "${m}m"
  fi
}

format_quota() {
  local name="$1"
  local frac="$2"
  local sec="$3"
  local mode="${4:-medium}"
  if [ -z "$frac" ] || [ "$frac" = "null" ]; then
    echo ""
    return
  fi
  local pct_val
  pct_val=$(awk -v f="$frac" 'BEGIN { printf "%d", (f * 100) + 0.5 }' 2>/dev/null || echo "")
  if [ -z "$pct_val" ]; then
    echo ""
    return
  fi

  local q_color
  if [ "$pct_val" -ge 50 ]; then
    q_color="$FG_BRIGHT_GREEN"
  elif [ "$pct_val" -ge 20 ]; then
    q_color="$FG_BRIGHT_YELLOW"
  else
    q_color="$FG_BRIGHT_RED"
  fi

  local label="$name"
  if [ "$mode" = "large" ]; then
    if [ "$name" = "5h" ]; then
      label="5h limit"
    elif [ "$name" = "wk" ]; then
      label="week limit"
    fi
  fi

  local dur=""
  if [ "$mode" != "narrow" ]; then
    dur=$(format_duration "$sec")
  fi

  if [ -n "$dur" ]; then
    echo "${FG_WHITE}${label}:${R} ${q_color}${B}${pct_val}%${R} ${FG_GRAY}(${dur})${R}"
  else
    echo "${FG_WHITE}${label}:${R} ${q_color}${B}${pct_val}%${R}"
  fi
}

format_compact_num() {
  local n="${1:-0}"
  awk -v n="$n" 'BEGIN {
    if (n >= 1000000) {
      printf "%.2fM", n / 1000000
    } else if (n >= 1000) {
      if (n >= 100000) {
        printf "%.0fk", n / 1000
      } else {
        printf "%.1fk", n / 1000
      }
    } else {
      printf "%d", n
    }
  }' | sed 's/\.0*k/k/;s/\.00*M/M/'
}

format_cost() {
  local c="${1:-0.0000}"
  echo "$c" | sed 's/\([0-9]*\.[0-9]*[1-9]\)0*/\1/;s/\.0*$//'
}

format_run_duration() {
  local sec="${1:-0}"
  sec=${sec%.*}
  if [ -z "$sec" ] || [ "$sec" -lt 0 ] 2>/dev/null; then
    sec=0
  fi
  local d=$((sec / 86400))
  local rem=$((sec % 86400))
  local h=$((rem / 3600))
  local rem2=$((rem % 3600))
  local m=$((rem2 / 60))
  local s=$((rem2 % 60))

  if [ "$d" -gt 0 ]; then
    echo "${d}d ${h}h ${m}m"
  elif [ "$h" -gt 0 ]; then
    echo "${h}h ${m}m ${s}s"
  elif [ "$m" -gt 0 ]; then
    echo "${m}m ${s}s"
  else
    echo "${s}s"
  fi
}

# ─── Computed Values ─────────────────────────────────────────────────────────
PCT_FMT=$(LC_NUMERIC=C printf "%.1f" "$USED_PCT")
PCT_INT=${USED_PCT%.*}; PCT_INT=${PCT_INT:-0}

# ─── Continuous Run Timer (3-Phase Deterministic Stopwatch) ──────────────────
NOW=$(date +%s)
RUN_PHASE="IDLE"
RUN_DISPLAY_ELAPSED=0
RUN_HAS_HISTORY=0

if [ -n "$CONV_ID" ]; then
  RUN_FILE="/tmp/agy_cumulative_${CONV_ID}.run"
  LOCK_FILE="${RUN_FILE}.lock"
  ASK_FILE="/tmp/agy_ask_${CONV_ID}"

  AWAITING_ASK=$(cat "$ASK_FILE" 2>/dev/null || echo "0")
  [[ "$AWAITING_ASK" =~ ^[01]$ ]] || AWAITING_ASK=0

  if { [ "$STATE" = "idle" ] || [ "$STATE" = "error" ]; } && [ "${TASK_COUNT:-0}" -le 0 ] 2>/dev/null && [ "${PENDING_INPUTS:-0}" -le 0 ] 2>/dev/null && [ "${RUNNING_SUBAGENTS:-0}" -le 0 ] 2>/dev/null; then
    TARGET_PHASE="IDLE"
  elif [ "$AWAITING_ASK" -eq 1 ] || [ "$TOOL_CONFIRM_PENDING" = "true" ] || [ "$STATE" = "reviewing" ]; then
    TARGET_PHASE="PAUSED"
  else
    TARGET_PHASE="RUNNING"
  fi

  if [ "$TARGET_PHASE" = "IDLE" ] && [ "$AWAITING_ASK" -eq 1 ]; then
    echo "0" > "$ASK_FILE" 2>/dev/null || true
    AWAITING_ASK=0
  fi

  {
    read -r RUN_PHASE || true
    read -r RUN_DISPLAY_ELAPSED || true
    read -r RUN_HAS_HISTORY || true
  } <<< "$(
    (
      flock -x 9 2>/dev/null || true
      PHASE="IDLE"
      ACCUM_SEC=0
      SINCE_TS=0
      HAS_HISTORY=0
      NEEDS_WRITE=0

      if [ -f "$RUN_FILE" ]; then
        HAS_HISTORY=1
        {
          read -r L1 || true
          read -r L2 || true
          read -r L3 || true
          read -r L4 || true
        } < "$RUN_FILE"
        case "${L1:-}" in
          IDLE|RUNNING|PAUSED)
            PHASE="$L1"
            ACCUM_SEC="${L2:-0}"
            SINCE_TS="${L3:-0}"
            ;;
          1)
            PHASE="RUNNING"
            ACCUM_SEC=0
            SINCE_TS="${L2:-0}"
            NEEDS_WRITE=1
            ;;
          0)
            if [ "${L4:-0}" = "1" ]; then
              PHASE="PAUSED"
            else
              PHASE="IDLE"
            fi
            ACCUM_SEC="${L3:-0}"
            SINCE_TS=0
            NEEDS_WRITE=1
            ;;
        esac
      fi

      [[ "$ACCUM_SEC" =~ ^[0-9]+$ ]] || ACCUM_SEC=0
      [[ "$SINCE_TS" =~ ^[0-9]+$ ]] || SINCE_TS=0

      if [ "$PHASE" != "$TARGET_PHASE" ]; then
        case "${PHASE}:${TARGET_PHASE}" in
          IDLE:RUNNING)
            ACCUM_SEC=0
            SINCE_TS="$NOW"
            ;;
          IDLE:PAUSED)
            ACCUM_SEC=0
            SINCE_TS=0
            ;;
          RUNNING:PAUSED|RUNNING:IDLE)
            if [ "$SINCE_TS" -gt 0 ] && [ "$NOW" -gt "$SINCE_TS" ]; then
              ACCUM_SEC=$((ACCUM_SEC + NOW - SINCE_TS))
            fi
            SINCE_TS=0
            ;;
          PAUSED:RUNNING)
            SINCE_TS="$NOW"
            ;;
          PAUSED:IDLE)
            SINCE_TS=0
            ;;
        esac
        PHASE="$TARGET_PHASE"
        HAS_HISTORY=1
        NEEDS_WRITE=1
      elif [ "$PHASE" = "RUNNING" ] && [ "$SINCE_TS" -le 0 ]; then
        SINCE_TS="$NOW"
        HAS_HISTORY=1
        NEEDS_WRITE=1
      fi

      if [ "$NEEDS_WRITE" -eq 1 ]; then
        printf "%s\n%s\n%s\n" "$PHASE" "$ACCUM_SEC" "$SINCE_TS" > "$RUN_FILE" 2>/dev/null || true
      fi

      ELAPSED="$ACCUM_SEC"
      if [ "$PHASE" = "RUNNING" ] && [ "$SINCE_TS" -gt 0 ] && [ "$NOW" -gt "$SINCE_TS" ]; then
        ELAPSED=$((ACCUM_SEC + NOW - SINCE_TS))
      fi

      printf "%s\n%s\n%s\n" "$PHASE" "$ELAPSED" "$HAS_HISTORY"
    ) 9>"$LOCK_FILE" 2>/dev/null || printf "IDLE\n0\n0\n"
  )"
fi

# ─── State Indicator ─────────────────────────────────────────────────────────
case "$STATE" in
  idle)      S="${FG_BRIGHT_GREEN}${B}● READY${R}" ;;
  thinking)  S="${FG_BRIGHT_YELLOW}${B}◆ THINKING${R}" ;;
  working)   S="${FG_BRIGHT_CYAN}${B}⚙ WORKING${R}" ;;
  tool_use)  S="${FG_BRIGHT_MAGENTA}${B}🔧 TOOL${R}" ;;
  reviewing) S="${FG_BRIGHT_YELLOW}${B}👁 REVIEWING${R}" ;;
  error)     S="${FG_BRIGHT_RED}${B}✖ ERROR${R}" ;;
  *)         S="${FG_WHITE}${B}⏳ $(echo "$STATE" | tr '[:lower:]' '[:upper:]')${R}" ;;
esac

if [ "$RUN_PHASE" = "RUNNING" ]; then
  RUN_DUR=$(format_run_duration "$RUN_DISPLAY_ELAPSED")
  S="${S} ${FG_WHITE}${RUN_DUR}${R}"
elif [ "${RUN_HAS_HISTORY:-0}" -eq 1 ] 2>/dev/null; then
  RUN_DUR=$(format_run_duration "$RUN_DISPLAY_ELAPSED")
  S="${S} ${FG_GRAY}worked ${FG_WHITE}${RUN_DUR}${R}"
fi

# ─── VCS Branch ──────────────────────────────────────────────────────────────
V=""
if [ -n "$VCS_BRANCH" ]; then
  if [ "$VCS_DIRTY" = "true" ]; then
    V="${FG_GRAY} ╱ ${FG_BRIGHT_RED}${VCS_BRANCH}${FG_BRIGHT_YELLOW}*${R}"
  else
    V="${FG_GRAY} ╱ ${FG_BRIGHT_BLUE}${VCS_BRANCH}${R}"
  fi
fi

# ─── Model ───────────────────────────────────────────────────────────────────
M=""
if [ -n "$MODEL" ]; then
  case "${EFFORT,,}" in
    low)    MODEL_COLOR="$EFFORT_LOW_COLOR" ;;
    medium) MODEL_COLOR="$EFFORT_MED_COLOR" ;;
    high)   MODEL_COLOR="$EFFORT_HIGH_COLOR" ;;
    xhigh)  MODEL_COLOR="$EFFORT_XHIGH_COLOR" ;;
    *)      MODEL_COLOR="$FG_BRIGHT_MAGENTA" ;;
  esac
  if [ "$COLS" -lt 85 ]; then
    SHORT_MODEL=$(echo "$MODEL" | sed 's/^Gemini //;s/ (High)//;s/ (Low)//;s/ (Medium)//')
    M="${FG_GRAY} ╱ ${MODEL_COLOR}${B}${SHORT_MODEL}${R}"
  else
    M="${FG_GRAY} ╱ ${MODEL_COLOR}${B}${MODEL}${R}"
  fi
fi

# ─── Separators ──────────────────────────────────────────────────────────────
DOT="${FG_GRAY} · ${R}"
SEP="${FG_GRAY} | ${R}"

# ─── Quotas ──────────────────────────────────────────────────────────────────
if [ "$COLS" -ge 120 ]; then
  Q_MODE="large"
elif [ "$COLS" -ge 85 ]; then
  Q_MODE="medium"
else
  Q_MODE="narrow"
fi

Q_5H=$(format_quota "5h" "$Q5H_FRAC" "$Q5H_RESET" "$Q_MODE")
Q_WK=$(format_quota "wk" "$QWK_FRAC" "$QWK_RESET" "$Q_MODE")

QUOTA_BLOCK=""
if [ -n "$Q_5H" ] && [ -n "$Q_WK" ]; then
  QUOTA_BLOCK="${DOT}${Q_5H}${SEP}${Q_WK}"
elif [ -n "$Q_5H" ]; then
  QUOTA_BLOCK="${DOT}${Q_5H}"
elif [ -n "$Q_WK" ]; then
  QUOTA_BLOCK="${DOT}${Q_WK}"
fi

# ─── Email ───────────────────────────────────────────────────────────────────
E=""
if [ -n "$EMAIL" ]; then
  E="${DOT}${FG_GRAY}email: ${R}${FG_CYAN}${EMAIL}${R}"
fi

# ─── Context Bar ─────────────────────────────────────────────────────────────
if [ "$COLS" -lt 85 ]; then
  BAR_LEN=8
else
  BAR_LEN=15
fi

FILLED=$((PCT_INT * BAR_LEN / 100))
REMAINDER=$(( (PCT_INT * BAR_LEN) % 100 ))

if [ "$PCT_INT" -ge 90 ]; then
  BAR_COLOR="$FG_BRIGHT_RED"
elif [ "$PCT_INT" -ge 60 ]; then
  BAR_COLOR="$FG_BRIGHT_YELLOW"
else
  BAR_COLOR="$FG_BRIGHT_WHITE"
fi

BAR=""
for ((i = 0; i < BAR_LEN; i++)); do
  if [ "$i" -lt "$FILLED" ]; then
    BAR="${BAR}█"
  elif [ "$i" -eq "$FILLED" ]; then
    if [ "$REMAINDER" -ge 75 ]; then
      BAR="${BAR}▓"
    elif [ "$REMAINDER" -ge 50 ]; then
      BAR="${BAR}▒"
    elif [ "$REMAINDER" -ge 25 ]; then
      BAR="${BAR}░"
    else
      BAR="${BAR}·"
    fi
  else
    BAR="${BAR}·"
  fi
done

# ─── Stats ───────────────────────────────────────────────────────────────────
CTX="${FG_GRAY}ctx ${BAR_COLOR}${BAR} ${NUM_COLOR}${PCT_FMT}%${R}"

CUMULATIVE_IN=0
CUMULATIVE_NET_IN=0
CUMULATIVE_CACHE=0
CUMULATIVE_MAX_CACHE=0
CUMULATIVE_OUT=0
CUMULATIVE_COST_IN="0.0000"
CUMULATIVE_COST_CACHE="0.0000"
CUMULATIVE_COST_OUT="0.0000"
CUMULATIVE_COST="0.0000"

PRICE_IN=0
PRICE_CACHE=0
PRICE_OUT=0
MODEL_FAMILY=""

case "$MODEL" in
  *"3.1 Pro"*|*"gemini-3.1-pro"*)
      PRICE_IN=2.00
      PRICE_CACHE=0.50
      PRICE_OUT=12.00
      MODEL_FAMILY="Gemini 3.1 Pro"
      ;;
  *"3.5 Flash"*|*"gemini-3.5-flash"*)
      PRICE_IN=1.50
      PRICE_CACHE=0.15
      PRICE_OUT=9.00
      MODEL_FAMILY="Gemini 3.5 Flash"
      ;;
  *"4 Hydrogen"*|*"gemini-4-hydrogen"*)
      PRICE_IN=1.50
      PRICE_CACHE=0.075
      PRICE_OUT=7.50
      MODEL_FAMILY="Gemini 4 Hydrogen"
      ;;
  *"4 Argon"*|*"gemini-4-argon"*)
      PRICE_IN=2.0
      PRICE_CACHE=0.1
      PRICE_OUT=10.0
      MODEL_FAMILY="Gemini 4 Argon"
      ;;
  *"4 Carbon"*|*"gemini-4-carbon"*)
      PRICE_IN=2.0
      PRICE_CACHE=0.1
      PRICE_OUT=10.0
      MODEL_FAMILY="Gemini 4 Carbon"
      ;;
  *"4 Neon"*|*"gemini-4-neon"*)
      PRICE_IN=3.00
      PRICE_CACHE=0.15
      PRICE_OUT=15.00
      MODEL_FAMILY="Gemini 4 Neon"
      ;;
  *"3.7 Flash"*|*"gemini-3.7-flash"*)
      PRICE_IN=0.75
      PRICE_CACHE=0.075
      PRICE_OUT=3.5
      MODEL_FAMILY="Gemini 3.7 Flash"
      ;;

  *"Claude Sonnet 4.6"*)
      PRICE_IN=3.00
      PRICE_CACHE=0.30
      PRICE_OUT=15.00
      MODEL_FAMILY="Claude Sonnet 4.6"
      ;;
  *"Claude Opus 4.6"*)
      PRICE_IN=5.00
      PRICE_CACHE=0.50
      PRICE_OUT=25.00
      MODEL_FAMILY="Claude Opus 4.6"
      ;;
esac

LAST_STEP_CACHE_PCT=""
LAST_RESP_TS=0

if [ -n "$CONV_ID" ]; then
  STATE_FILE="/tmp/agy_cumulative_${CONV_ID}"
  LAST_USAGE_SIG=$(cat "${STATE_FILE}.turn" 2>/dev/null || echo "")
  CUMULATIVE_IN=$(cat "${STATE_FILE}.sum" 2>/dev/null || echo "0")
  CUMULATIVE_NET_IN=$(cat "${STATE_FILE}.net_in" 2>/dev/null || echo "0")
  CUMULATIVE_CACHE=$(cat "${STATE_FILE}.cache" 2>/dev/null || echo "0")
  CUMULATIVE_OUT=$(cat "${STATE_FILE}.out" 2>/dev/null || echo "0")
  CUMULATIVE_COST=$(cat "${STATE_FILE}.cost" 2>/dev/null || echo "0.0000")
  PREV_STEP_IN=$(cat "${STATE_FILE}.prev_in" 2>/dev/null || echo "0")
  PREV_STEP_OUT=$(cat "${STATE_FILE}.prev_out" 2>/dev/null || echo "0")
  LAST_STEP_CACHE_PCT=$(cat "${STATE_FILE}.step_cache" 2>/dev/null || echo "")
  LAST_RESP_TS=$(cat "${STATE_FILE}.resp_ts" 2>/dev/null || echo "0")
  [[ "$LAST_RESP_TS" =~ ^[0-9]+$ ]] || LAST_RESP_TS=0

  if [ -f "${STATE_FILE}.max_cache" ]; then
      CUMULATIVE_MAX_CACHE=$(cat "${STATE_FILE}.max_cache" 2>/dev/null || echo "0")
  else
      CUMULATIVE_MAX_CACHE="$CUMULATIVE_CACHE"
      if [ "$CUMULATIVE_MAX_CACHE" -gt 0 ]; then
          echo "$CUMULATIVE_MAX_CACHE" > "${STATE_FILE}.max_cache"
      fi
  fi

  if [ -f "${STATE_FILE}.cost_in" ]; then
      CUMULATIVE_COST_IN=$(cat "${STATE_FILE}.cost_in" 2>/dev/null || echo "0.0000")
      CUMULATIVE_COST_CACHE=$(cat "${STATE_FILE}.cost_cache" 2>/dev/null || echo "0.0000")
      CUMULATIVE_COST_OUT=$(cat "${STATE_FILE}.cost_out" 2>/dev/null || echo "0.0000")
  elif [ "$CUMULATIVE_IN" -gt 0 ] || [ "$CUMULATIVE_OUT" -gt 0 ]; then
      UNCACHED_EXISTING=$((CUMULATIVE_IN > CUMULATIVE_CACHE ? CUMULATIVE_IN - CUMULATIVE_CACHE : 0))
      CUMULATIVE_COST_IN=$(awk -v t="$UNCACHED_EXISTING" -v p="$PRICE_IN" 'BEGIN { printf "%.4f", (t * p) / 1000000 }')
      CUMULATIVE_COST_CACHE=$(awk -v t="$CUMULATIVE_CACHE" -v p="$PRICE_CACHE" 'BEGIN { printf "%.4f", (t * p) / 1000000 }')
      CUMULATIVE_COST_OUT=$(awk -v t="$CUMULATIVE_OUT" -v p="$PRICE_OUT" 'BEGIN { printf "%.4f", (t * p) / 1000000 }')
      echo "$CUMULATIVE_COST_IN" > "${STATE_FILE}.cost_in"
      echo "$CUMULATIVE_COST_CACHE" > "${STATE_FILE}.cost_cache"
      echo "$CUMULATIVE_COST_OUT" > "${STATE_FILE}.cost_out"
  fi

  STEP_IN_TOKENS=$((COST_IN_TOKENS + CACHE_CREATE_TOKENS + CACHE_TOKENS))
  STEP_TOTAL_ACTIVITY=$((STEP_IN_TOKENS + OUT_TOKENS))
  if [ "$CACHE_CREATE_TOKENS" -gt 0 ]; then
      USAGE_SIG="${COST_IN_TOKENS}:${CACHE_CREATE_TOKENS}:${CACHE_TOKENS}:${OUT_TOKENS}"
  else
      USAGE_SIG="${COST_IN_TOKENS}:${CACHE_TOKENS}:${OUT_TOKENS}"
  fi

  if [ "$STEP_TOTAL_ACTIVITY" -gt 0 ] && [ "$USAGE_SIG" != "$LAST_USAGE_SIG" ]; then
      if [ "$PREV_STEP_IN" -le 0 ]; then
          STEP_MAX_CACHE="$CACHE_TOKENS"
      elif [ "$STEP_IN_TOKENS" -lt "$PREV_STEP_IN" ]; then
          STEP_MAX_CACHE="$STEP_IN_TOKENS"
      else
          STEP_MAX_CACHE="$PREV_STEP_IN"
      fi
      if [ "$CACHE_TOKENS" -gt "$STEP_MAX_CACHE" ]; then
          STEP_MAX_CACHE="$CACHE_TOKENS"
      fi

      if [ "$PREV_STEP_IN" -le 0 ]; then
          STEP_NET_IN="$STEP_IN_TOKENS"
      elif [ "$STEP_IN_TOKENS" -gt "$PREV_STEP_IN" ]; then
          STEP_NET_IN=$((STEP_IN_TOKENS - PREV_STEP_IN - PREV_STEP_OUT))
          if [ "$STEP_NET_IN" -lt 0 ]; then
              STEP_NET_IN=0
          fi
      else
          STEP_NET_IN=0
      fi

      CUMULATIVE_IN=$((CUMULATIVE_IN + STEP_IN_TOKENS))
      CUMULATIVE_NET_IN=$((CUMULATIVE_NET_IN + STEP_NET_IN))
      CUMULATIVE_CACHE=$((CUMULATIVE_CACHE + CACHE_TOKENS))
      CUMULATIVE_MAX_CACHE=$((CUMULATIVE_MAX_CACHE + STEP_MAX_CACHE))
      CUMULATIVE_OUT=$((CUMULATIVE_OUT + OUT_TOKENS))

      CUMULATIVE_COST_IN=$(awk -v old="$CUMULATIVE_COST_IN" -v i="$COST_IN_TOKENS" -v pi="$PRICE_IN" \
                               'BEGIN { printf "%.4f", old + (i * pi) / 1000000 }')
      CUMULATIVE_COST_CACHE=$(awk -v old="$CUMULATIVE_COST_CACHE" -v c="$CACHE_TOKENS" -v pc="$PRICE_CACHE" \
                                  'BEGIN { printf "%.4f", old + (c * pc) / 1000000 }')
      CUMULATIVE_COST_OUT=$(awk -v old="$CUMULATIVE_COST_OUT" -v o="$OUT_TOKENS" -v po="$PRICE_OUT" \
                                'BEGIN { printf "%.4f", old + (o * po) / 1000000 }')
      CUMULATIVE_COST=$(awk -v old="$CUMULATIVE_COST" -v i="$COST_IN_TOKENS" -v pi="$PRICE_IN" \
                            -v c="$CACHE_TOKENS" -v pc="$PRICE_CACHE" -v o="$OUT_TOKENS" -v po="$PRICE_OUT" \
                            'BEGIN { printf "%.4f", old + (i * pi + c * pc + o * po) / 1000000 }')

      echo "$USAGE_SIG" > "${STATE_FILE}.turn"
      echo "$CUMULATIVE_IN" > "${STATE_FILE}.sum"
      echo "$CUMULATIVE_NET_IN" > "${STATE_FILE}.net_in"
      echo "$CUMULATIVE_CACHE" > "${STATE_FILE}.cache"
      echo "$CUMULATIVE_MAX_CACHE" > "${STATE_FILE}.max_cache"
      echo "$STEP_IN_TOKENS" > "${STATE_FILE}.prev_in"
      echo "$OUT_TOKENS" > "${STATE_FILE}.prev_out"
      echo "$CUMULATIVE_OUT" > "${STATE_FILE}.out"
      echo "$CUMULATIVE_COST_IN" > "${STATE_FILE}.cost_in"
      echo "$CUMULATIVE_COST_CACHE" > "${STATE_FILE}.cost_cache"
      echo "$CUMULATIVE_COST_OUT" > "${STATE_FILE}.cost_out"
      echo "$CUMULATIVE_COST" > "${STATE_FILE}.cost"

      # Record per-step cache hit percentage on non-compacted steps with meaningful prior context.
      if [ "$PREV_STEP_IN" -ge 10000 ] && [ "$STEP_IN_TOKENS" -ge $(( (PREV_STEP_IN * 7) / 10 )) ] && [ "$STEP_MAX_CACHE" -gt 0 ]; then
          LAST_STEP_CACHE_PCT=$(( (CACHE_TOKENS * 100) / STEP_MAX_CACHE ))
          echo "$LAST_STEP_CACHE_PCT" > "${STATE_FILE}.step_cache"
      else
          LAST_STEP_CACHE_PCT=""
          echo "" > "${STATE_FILE}.step_cache"
      fi
      LAST_RESP_TS="$NOW"
      echo "$LAST_RESP_TS" > "${STATE_FILE}.resp_ts"
  fi

  # Gate passive quota_tracer ingestion using stable reset_time window keys (never raw countdowns).
  QUOTA_TRACER="${AGY_QUOTA_TRACER:-${HOME}/.gemini/config/scripts/quota_tracer.py}"
  Q5H_WIN_KEY="$Q5H_RESET_TIME"
  if [ -z "$Q5H_WIN_KEY" ] && [[ "${Q5H_RESET%.*}" =~ ^[0-9]+$ ]] && [ "${Q5H_RESET%.*}" -gt 0 ]; then
      Q5H_WIN_KEY="b$(( (NOW + ${Q5H_RESET%.*} + 150) / 300 ))"
  fi
  QWK_WIN_KEY="$QWK_RESET_TIME"
  if [ -z "$QWK_WIN_KEY" ] && [[ "${QWK_RESET%.*}" =~ ^[0-9]+$ ]] && [ "${QWK_RESET%.*}" -gt 0 ]; then
      QWK_WIN_KEY="b$(( (NOW + ${QWK_RESET%.*} + 150) / 300 ))"
  fi
  INGEST_SIG="${USAGE_SIG}|${Q5H_FRAC}|${Q5H_WIN_KEY}|${QWK_FRAC}|${QWK_WIN_KEY}|${RUNNING_SUBAGENTS}"
  LAST_INGEST_SIG=$(cat "${STATE_FILE}.ingest_sig" 2>/dev/null || echo "")
  LAST_INGEST_TS=$(cat "${STATE_FILE}.ingest_ts" 2>/dev/null || echo "0")
  [[ "$LAST_INGEST_TS" =~ ^[0-9]+$ ]] || LAST_INGEST_TS=0
  SHOULD_INGEST=0
  if [ "$INGEST_SIG" != "$LAST_INGEST_SIG" ]; then
      SHOULD_INGEST=1
  elif [ "${RUNNING_SUBAGENTS:-0}" -gt 0 ] 2>/dev/null && [ $((NOW - LAST_INGEST_TS)) -ge 30 ]; then
      SHOULD_INGEST=1
  fi
  if [ "$SHOULD_INGEST" -eq 1 ] && [ -n "$RAW_INPUT" ] && [ -x "$QUOTA_TRACER" ]; then
      echo "$INGEST_SIG" > "${STATE_FILE}.ingest_sig" 2>/dev/null || true
      echo "$NOW" > "${STATE_FILE}.ingest_ts" 2>/dev/null || true
      { printf "%s\n" "$RAW_INPUT" | python3 "$QUOTA_TRACER" ingest; } >/dev/null 2>&1 &
  fi
fi

# ─── Cache Drop Badge & Static Estimated TTL Display ─────────────────────────
CACHE_DROP_BADGE=""
if [[ "$LAST_STEP_CACHE_PCT" =~ ^[0-9]+$ ]] && [ "$LAST_STEP_CACHE_PCT" -lt 30 ]; then
  CACHE_DROP_BADGE=" ${FG_BRIGHT_RED}${B}▼${LAST_STEP_CACHE_PCT}%${R}"
fi

TTL_BADGE=""
TTL_SNAPSHOT="${AGY_CACHE_TTL_FILE:-/tmp/agy_cache_ttl.json}"
if [ -n "$MODEL_FAMILY" ] && [ -s "$TTL_SNAPSHOT" ]; then
  TTL_STATUS=""
  TTL_EST_SEC=0
  TTL_LOW_SEC=0
  TTL_HIGH_SEC=0
  {
    IFS= read -r TTL_STATUS || true
    IFS= read -r TTL_EST_SEC || true
    IFS= read -r TTL_LOW_SEC || true
    IFS= read -r TTL_HIGH_SEC || true
  } < <(
    jq -r --arg fam "$MODEL_FAMILY" '
      if (type == "object") and (.[$fam] | type == "object") then
        .[$fam] | (
          (if (.status | type) == "string" then (.status | gsub("[\r\n]"; "")) else "" end),
          (if (.est_sec | type) == "number" then (.est_sec | floor) else 0 end),
          (if (.low_sec | type) == "number" then (.low_sec | floor) else 0 end),
          (if (.high_sec | type) == "number" then (.high_sec | floor) else 0 end)
        )
      else
        "", 0, 0, 0
      end
    ' "$TTL_SNAPSHOT" 2>/dev/null || printf "\n0\n0\n0\n"
  )
  [[ "$TTL_EST_SEC" =~ ^[0-9]+$ ]] || TTL_EST_SEC=0
  [[ "$TTL_LOW_SEC" =~ ^[0-9]+$ ]] || TTL_LOW_SEC=0
  [[ "$TTL_HIGH_SEC" =~ ^[0-9]+$ ]] || TTL_HIGH_SEC=0
  if [ "$TTL_STATUS" = "converged" ] && [ "$TTL_EST_SEC" -gt 0 ] && [ "$LAST_RESP_TS" -gt 0 ]; then
    EXP_EPOCH=$((LAST_RESP_TS + TTL_EST_SEC))
    EXP_HHMM=$(date -d "@${EXP_EPOCH}" +%H:%M 2>/dev/null || echo "")
    EST_MIN=$(( (TTL_EST_SEC + 30) / 60 ))
    if [ -n "$EXP_HHMM" ]; then
      if [ "$COLS" -ge 120 ]; then
        TTL_BADGE=" ${FG_GRAY}· ~${EXP_HHMM} (est ${EST_MIN}m)${R}"
      elif [ "$COLS" -ge 85 ]; then
        TTL_BADGE=" ${FG_GRAY}· ~${EXP_HHMM}${R}"
      fi
    fi
  elif [ "$TTL_STATUS" = "bounded" ] && [ "$COLS" -ge 120 ] && [ "$TTL_LOW_SEC" -gt 0 ] && [ "$TTL_HIGH_SEC" -gt 0 ]; then
    LOW_MIN=$(( (TTL_LOW_SEC + 30) / 60 ))
    HIGH_MIN=$(( (TTL_HIGH_SEC + 30) / 60 ))
    TTL_BADGE=" ${FG_GRAY}· ttl ${LOW_MIN}-${HIGH_MIN}m${R}"
  fi
fi

IN_COMPACT=$(format_compact_num "$CUMULATIVE_IN")
CACHE_COMPACT=$(format_compact_num "$CUMULATIVE_CACHE")
OUT_COMPACT=$(format_compact_num "$CUMULATIVE_OUT")

if [ "$CUMULATIVE_MAX_CACHE" -gt 0 ]; then
  CACHE_HIT_PCT=$(LC_NUMERIC=C awk -v c="$CUMULATIVE_CACHE" -v m="$CUMULATIVE_MAX_CACHE" 'BEGIN { printf "%.1f", (c * 100) / m }')
  CACHE_HIT_PCT_SHORT=$(LC_NUMERIC=C awk -v c="$CUMULATIVE_CACHE" -v m="$CUMULATIVE_MAX_CACHE" 'BEGIN { printf "%.0f", (c * 100) / m }')
else
  CACHE_HIT_PCT="0.0"
  CACHE_HIT_PCT_SHORT="0"
fi

if [ "$CUMULATIVE_NET_IN" -gt 0 ]; then
  OUT_IN_RATIO=$(LC_NUMERIC=C awk -v o="$CUMULATIVE_OUT" -v i="$CUMULATIVE_NET_IN" 'BEGIN { printf "%.2f", o / i }')
else
  OUT_IN_RATIO="0.00"
fi

RATIO_FMT="${FG_GRAY}out/in ${NUM_COLOR}${OUT_IN_RATIO}${R}"

COST_IN_FMT=$(format_cost "$CUMULATIVE_COST_IN")
COST_CACHE_FMT=$(format_cost "$CUMULATIVE_COST_CACHE")
COST_OUT_FMT=$(format_cost "$CUMULATIVE_COST_OUT")
COST_FMT=$(format_cost "$CUMULATIVE_COST")

if [ "$COLS" -ge 120 ]; then
  IN_FMT="${FG_GRAY}total input ${NUM_COLOR}${IN_COMPACT}${R} ${FG_GRAY}(${FG_BRIGHT_GREEN}\$${COST_IN_FMT}${FG_GRAY})${R}"
  CACHE_FMT="${FG_GRAY}cache hit ${NUM_COLOR}${CACHE_COMPACT}${R} ${FG_GRAY}(${FG_BRIGHT_CYAN}${B}${CACHE_HIT_PCT}%${R}${CACHE_DROP_BADGE}${FG_GRAY} · ${FG_BRIGHT_GREEN}\$${COST_CACHE_FMT}${FG_GRAY})${R}${TTL_BADGE}"
  OUT_FMT="${FG_GRAY}output ${NUM_COLOR}${OUT_COMPACT}${R} ${FG_GRAY}(${FG_BRIGHT_GREEN}\$${COST_OUT_FMT}${FG_GRAY})${R}"
  COST_STR="${FG_GRAY}Σ ${R}${FG_BRIGHT_GREEN}${B}\$${COST_FMT}${R}"
elif [ "$COLS" -ge 85 ]; then
  IN_FMT="${NUM_COLOR}${IN_COMPACT}${R} ${FG_GRAY}in (${FG_BRIGHT_GREEN}\$${COST_IN_FMT}${FG_GRAY})${R}"
  CACHE_FMT="${NUM_COLOR}${CACHE_COMPACT}${R} ${FG_GRAY}cache (${FG_BRIGHT_CYAN}${B}${CACHE_HIT_PCT}%${R}${CACHE_DROP_BADGE}${FG_GRAY} · ${FG_BRIGHT_GREEN}\$${COST_CACHE_FMT}${FG_GRAY})${R}${TTL_BADGE}"
  OUT_FMT="${NUM_COLOR}${OUT_COMPACT}${R} ${FG_GRAY}out (${FG_BRIGHT_GREEN}\$${COST_OUT_FMT}${FG_GRAY})${R}"
  COST_STR="${FG_GRAY}Σ ${R}${FG_BRIGHT_GREEN}${B}\$${COST_FMT}${R}"
else
  IN_FMT="${NUM_COLOR}${IN_COMPACT}${R} ${FG_GRAY}in${R}"
  CACHE_FMT="${NUM_COLOR}${CACHE_COMPACT}${R} ${FG_GRAY}cache (${FG_BRIGHT_CYAN}${B}${CACHE_HIT_PCT_SHORT}%${R}${CACHE_DROP_BADGE}${FG_GRAY})${R}"
  OUT_FMT="${NUM_COLOR}${OUT_COMPACT}${R} ${FG_GRAY}out${R}"
  COST_ROUND=$(awk -v c="$CUMULATIVE_COST" 'BEGIN { printf "%.2f", c }')
  COST_STR="${FG_GRAY}Σ ${R}${FG_BRIGHT_GREEN}${B}\$${COST_ROUND}${R}"
fi

# ─── Output (Adaptive 2-Line Layout) ─────────────────────────────────────────
LINE1="${S}${M}${V}${QUOTA_BLOCK}${E}"

if [ "$COLS" -lt 80 ]; then
  LINE2=" ${CTX}${DOT}${IN_FMT}${SEP}${CACHE_FMT}${DOT}${COST_STR}"
else
  LINE2=" ${CTX}${DOT}${IN_FMT}${SEP}${CACHE_FMT}${SEP}${OUT_FMT}${SEP}${RATIO_FMT}${DOT}${COST_STR}"
fi

echo -e "${FG_GRAY}╭─${R} ${LINE1}"
echo -e "${FG_GRAY}╰─${R}${LINE2}"
