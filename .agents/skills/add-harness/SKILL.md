---
name: add-harness
description: Add or update a harness configuration manifest under harnesses/<id>.json for the currently running agent harness
disable-model-invocation: true
---

# Add Harness Configuration

Configure this repository to render and install GTD skills, plugins, and global rules for the **exact agent harness you are currently running in**.

## Hard Scope Boundary

- Your only code deliverable is `harnesses/<id>.json` (where `<id>` matches `^[a-z0-9][a-z0-9_-]{0,63}$`).
- Never edit files under `src/`, `harnesses/schema.json`, `scripts/render_harness.py`, or `install.sh` to compensate for harness differences.
- **When** your harness has a structural difference that `harnesses/schema.json` cannot express cleanly, stop before writing a broken manifest and report the exact schema gap (missing capability, key, or install option) to the user.

---

## Step 1: Introspect Your Live Harness & Read the Schema

1. Read `harnesses/schema.json` and `harnesses/antigravity-cli.json` (the canonical reference manifest) in full.
2. Inspect your own live runtime environment — your declared tool definitions, system instructions, and existing harness directories under `$HOME` — to verify:
   - Exact tool names for reading files, creating/overwriting files, editing files, and executing shell commands.
   - Whether you have a structured interactive question tool (and its exact parameter syntax) or ask clarifying questions directly in chat.
   - Whether you can launch subagents (and the exact tool name, inheriting-agent type/parameters, and whether follow-up messaging / termination tools exist).
   - Whether you have an async timer/schedule tool with early cancellation on subagent completion.
   - Whether you have a dedicated conversation artifact UI with metadata flags, pre-compaction context-budget hooks, or a worktree isolation hook.
   - Exact global installation targets under `~/` (`install.skills_dir`, `install.plugins_mode` + `install.plugins_dir`, and `install.rules_file`) and any unsupported YAML frontmatter keys (`frontmatter.strip_keys` / `frontmatter.rename_keys`).
3. **When** any global install path (`skills_dir`, `plugins_dir`, `rules_file`), plugin loading behavior, or frontmatter constraint cannot be verified from your live environment or local harness config, ask the user before guessing.
4. Check existing `harnesses/*.json` manifests to ensure your `install.skills_dir` does not collide with another harness whose rendered instructions differ.

*Completion criterion*: `harnesses/schema.json` and `harnesses/antigravity-cli.json` are read, every runtime tool name and install target is grounded in verified runtime evidence or user confirmation, and no unverified target path collides with an existing harness.

---

## Step 2: Rule on Capabilities & Author `harnesses/<id>.json`

1. Evaluate every capability declared in `harnesses/schema.json` individually (`true` or `false`) strictly from Step 1's verified runtime facts:
   - Set a capability to `true` only when your harness actually provides that runtime primitive.
   - Satisfy every `requires` dependency declared in `harnesses/schema.json` (if a required capability is `false`, dependent capabilities must also be `false`).
2. Write `harnesses/<id>.json` containing:
   - `id` (matching the filename stem `<id>`) and `display_name`.
   - `install`:
     - `skills_dir`: path starting with `~/` (no `..` traversal).
     - `plugins_mode`: `"native"` (harness loads `plugins/<pack>/plugin.json` natively; requires `plugins_dir`), `"flatten_enabled"` (harness loads flat skills only; renders enabled plugin skills into `skills_dir`; requires `plugins_dir: null`), or `"none"` (`plugins_dir: null`).
     - `rules_file`: path starting with `~/` for the rendered global rules file, or `null` if your harness does not load one.
   - `frontmatter`: `strip_keys` (e.g. `["disable-model-invocation"]` if unsupported) and `rename_keys`.
   - `capabilities`: explicit boolean for every capability in `harnesses/schema.json`.
   - `translations`:
     - Provide a non-empty string for **every** key in `harnesses/schema.json` whose `required_capability` is `null` or enabled (`true`).
     - **Omit** every key whose `required_capability` is disabled (`false`).
     - Match each key's `kind` (`token`, `phrase`, or `block`) and verify grammatical and formatting fit (especially backticks — note which keys expect backticks vs plain path expressions) by substituting your value into that key's `usage_example` in `harnesses/schema.json`.

*Completion criterion*: `harnesses/<id>.json` exists with explicit boolean values for every schema capability, exact required-only translation keys matching each `kind` and `usage_example`, and zero edits outside `harnesses/<id>.json`.

---

## Step 3: Validate, Dry-Run Inspect, and Test

1. Run validation:
   ```bash
   python3 scripts/render_harness.py --validate harnesses/<id>.json
   ```
   Fix any reported schema, capability, path, or translation error until it exits `0`.
2. Render a dry-run preview without touching `$HOME`:
   ```bash
   python3 scripts/render_harness.py --dry-run --harness <id> --out /tmp/gtd-preview-<id>
   ```
3. Read rendered preview files across all tiers to verify natural prose, valid YAML frontmatter, clean punctuation (no doubled backticks or stray blank lines), and zero contradictions with your live harness:
   - Harness-agnostic skill: `bug-classification/SKILL.md`
   - Tool / path / question skill: `interview/SKILL.md` and `boundary-plan/SKILL.md`
   - Subagent / timer skill (when `subagents: true`): `spawn-subagent/SKILL.md` and `code-review/SKILL.md`
   - Global rules file (when `rules_file` is non-null)
4. Run the renderer test suite:
   ```bash
   python3 -m unittest tests/test_render_harness.py
   ```
5. Remove `/tmp/gtd-preview-<id>` and reply with:
   - The created manifest path (`harnesses/<id>.json`).
   - Enabled and disabled capabilities.
   - Any skills skipped due to disabled capabilities.
   - The command to install for this harness (`./install.sh --harness <id>`).
   - Optional next step: point the user to `harnesses/hooks/index.md` if they want to port runtime hooks (e.g., `critical-instructions`, `context-budget`, `read-file-guard`, `shell-command-guard`) in a separate follow-up.

*Completion criterion*: `--validate` exits `0`, dry-run preview files across all applicable tiers have been read and verified free of rendering defects, `python3 -m unittest tests/test_render_harness.py` passes, temporary preview output is removed, and the summary is delivered.
