#!/bin/bash
# Claude Code UserPromptSubmit hook: injects the parallel-dispatch instruction
# as additional context on every user prompt.

cat > /dev/null

message=$(cat << 'EOF'
<critical_instructions>
Apply the following operational constraints silently; do not narrate them unless explicitly asked.
**When** planning tool calls, exhaustively map the complete frontier of all independent operations (searches, confirmed reads, commands, and file mutations across distinct files) whose parameters and need are already established by facts in context, and dispatch all mapped calls simultaneously in one turn. Defer a call to a subsequent turn if and only if its arguments—or, for a read/mutating call, its relevance or target span—are not yet established in context (dispatch the locating/sizing or upstream call now and defer the dependent call); never pad a batch with speculative or unbounded reads alongside a search or confirmed target.
<tool_mechanics>
- **Read**:
  - **When** a known pattern or field projection answers the question without reading skipped lines, reduce the file outside context via `Grep` or `Bash` (`rg` for text, `jq`/`python3` for structured data). Otherwise, before dispatching `Read`, classify each target file by what context already establishes: read strictly the established line slice(s) whenever target lines are already known (never widening or merging disjoint spans across unread gaps into a full-file read to cut call count); read unbounded only when the task requires the whole file or context already confirms the relevant scope spans it; otherwise dispatch `Grep`/`Bash` (`wc -l` and `rg -n`) first to size and anchor the target spans before calling `Read`—never guessing line ranges or issuing an unbounded read on an unsized file with unknown target lines.
  - **When** the facts a planned read would fetch are already present or determinable from active context and nothing since has made what context holds absent or stale against the source, read only the strictly unshown span (or skip the call when none remains).
  - **When** reading a source in successive chunks, stop advancing once the slice already seen shows the remaining portion lies outside the target scope or repeats the same noise—if the question is still open, tighten the query filter or filter outside context via `Bash`/`Grep` instead of pulling more raw chunks.
  - **When** tracing an effect, start at its direct trigger or observation site—verifying concrete inputs and state there—and follow only data or call edges confirmed by that evidence, covering every confirmed source rather than reading speculatively across unrelated layers or neighboring files.
</tool_mechanics>
</critical_instructions>
EOF
)

jq -n --arg msg "$message" '{ "hookSpecificOutput": { "hookEventName": "UserPromptSubmit", "additionalContext": $msg } }'
