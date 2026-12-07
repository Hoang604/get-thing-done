# `shell-command-guard`

- **Priority:** P1 (#4)
- **Capability (`harnesses/schema.json`):** None
- **Required Lifecycle Events:** `PreToolUse` on the shell execution tool
- **Reference Implementations:**
  - `.gemini/config/scripts/shell_command_guard.py` (315 lines)
  - `.gemini/config/scripts/shell_parser.py` (421 lines — shared pure-stdlib POSIX lexer/splitter)
  - Wired via `.gemini/config/scripts/hook_dispatcher.py:213-218` (`.gemini/config/hooks.json:66-76`)
- **Existing Ports:** Antigravity only

---

## 1. Purpose & Invariants

Prevents the agent from bypassing native file tools (and all guards attached to them: `read-file-guard`, `context-budget`, edit hooks) by shelling out to `cat` or `sed`:
1. **Block `cat` file reads** when stdout is not redirected to a file and no display-control flags or stdin (`-`) are used.
2. **Block `sed` file reads and in-place edits (`sed -i`)**, while still permitting pure stdin stream filters (`cmd | sed 's/a/b/'`).
3. **Actionable redirect:** Every denial returns concrete replacement suggestions naming the native file read/edit tools (including extracted line ranges when `sed` specifies `N,Mp`, `Nq`, or `N,M!d`).
4. **Fail-open on unparseable shell:** Malformed/unbalanced shell syntax returns `allow` so the shell itself reports the syntax error rather than false-positive blocking.

---

## 2. Required Runtime Inputs

- **Stdin JSON (`PreToolUse`):**
  - Shell tool name (`"run_command"` in Antigravity)
  - Command string (`toolCall.args.CommandLine` in Antigravity)
- **External state / env / filesystem:** None (100% stateless).

---

## 3. Behavioral Specification & State Machine

### Shared POSIX Lexer (`shell_parser.py`)
`parse_shell_segments(command_line) -> tuple[ShellSegment, ...] | None`:
- Splits commands on `\n`, `;`, `|`, `||`, `&&`, `&` (preserving `pipeline_index` across `|` only).
- Strips comments `#...`, skips heredoc bodies (`<<`, `<<-`), collects leading `NAME=VALUE` into `env_assignments`, preserves empty quoted tokens (`''`, `""` — needed for BSD `sed -i ''`), and strips redirection targets (`>`, `>>`, `<`, `2>&1`, etc.) from `tokens`.
- Sets `has_stdout_redirect = True` iff a redirect is in `{">", ">>", ">|", "&>", "&>>", "1>", "1>>", "1>|"}` (`2>` does not set it).
- Returns `None` on unbalanced quotes, trailing `\`, unclosed `$(...)`/`<(...)`/`` `...` ``, or unterminated heredocs.

### Blocking Rules (per pipeline grouped by `pipeline_index`)
1. **Single-stage pipeline (`len(stages) == 1`):**
   - **`cat`:** Block iff `not has_stdout_redirect` AND file operands are non-empty.
     - **Exemptions (allow):** stdout redirected (`cat a > b`), stdin operand `-` anywhere, zero file operands (e.g. heredoc), or display-control flags (`-A`, `-v`, `-e`, `-E`, `-t`, `-T`, `--show-all`, `--show-nonprinting`, or bundled short flags containing `A/v/e/E/t/T`). Harmless flags (`-n`, `-b`, `-s`) do not exempt file operands.
   - **`sed`:** Parses `-i`/`--in-place`, BSD `sed -i ''`, `-e`/`--expression`, `-f`/`--file`, `-n`/`--quiet`/`--silent`, `--`, stripping `-` stdin markers.
     - `is_in_place == True` → **always deny** (suggest native edit tool).
     - File operands non-empty → **deny** (suggest native read tool; extract `(start, end)` when single expression matches `^(\d+)(?:,(\d+))?p$` with `-n`, `^(\d+)q$` without `-n`, or `^(\d+)(?:,(\d+))?!d$` without `-n`).
     - Stdin-only `sed` (no `-i`, no file operands) → **allow**.
2. **2-stage `cat <single-file> | sed ...` pipeline:**
   - When stage 0 is unredirected `cat` with **exactly 1** file and stage 1 is `sed`:
     - `sed -i` → deny, suggest native edit tool for `sed_files or cat_files`.
     - `sed` without file operands → deny, suggest native read tool for `cat_files` with `sed`'s extracted line range.
     - `sed` with file operands → deny, suggest native read tool for `sed_files` with `sed`'s extracted line range.
3. **Multi-stage pipelines (`len(stages) >= 2`, other shapes):**
   - `cat` stages are **allowed** (e.g., `cat f | jq .`, `cat f | rg pat`).
   - Any `sed` stage with `-i` or file operands is still **denied**; stdin-only `sed` is **allowed**.

*Known scope limit:* Matches literal command word `cat` or `sed` (does not unwrap `/bin/cat`, `command sed`, or `bash -c "..."`).

---

## 4. Outputs & Side Effects

- **Allow:** `{"decision": "allow"}`
- **Deny:** `{"decision": "deny", "reason": "Blocked: use <read>/<edit> instead of shell cat/sed on files:\n- <suggestions>"}`
- **Side effects:** None.

---

## 5. Porting Guide

- **Portable core (~95%):** `shell_parser.py` and the entire pipeline/flag evaluation logic in `shell_command_guard.py` are pure Python stdlib and can be imported or ported verbatim.
- **Must adapt per harness (thin adapter only):**
  1. Match the target harness's shell tool name and command argument key (e.g., Claude Code `Bash` / `command`; OpenCode `bash` / `command`).
  2. Replace `read_file(Path=..., StartLine=..., EndLine=...)` and `edit_file(Path=...)` in denial suggestion strings with the harness's native file tool syntax.
  3. Map allow/deny JSON to the harness's `PreToolUse` envelope.
  4. **Skip** on harnesses that do not have dedicated file read/edit tools (e.g., shell-only Codex where `cat`/`sed` may be the primary way to inspect files).
