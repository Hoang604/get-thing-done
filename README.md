# Get-Thing-Done (GTD) Framework

Systematic agent workflows that prioritize boundary clarity, verified codebase reality, and minimal system entropy over fast, speculative code generation.

## Installation & Architecture

### Global Install

By default, `./install.sh` and `./clean_install.sh` validate, render, and install **all** configured harnesses in `harnesses/*.json`. Pass `--harness <id>` (repeatable) to install only specific harness(es).

**Linux / macOS:**

```bash
git clone https://github.com/Hoang604/get-thing-done.git gtd-temp
cd gtd-temp && chmod +x *.sh
./install.sh                              # all configured harnesses
# or target specific harness(es):
./install.sh --harness antigravity-cli
./clean_install.sh --harness antigravity-cli
cd .. && rm -rf gtd-temp
```

**Windows:**

> [!NOTE]
> Windows does not have a native install script. Run the Linux/macOS commands inside **WSL (Windows Subsystem for Linux)** or a POSIX-compatible shell.

### Configured Harnesses

| Harness ID | Manifest | Skills Target | Plugins Mode | Global Rules Target | Runtime Assets |
|---|---|---|---|---|---|
| `antigravity-cli` | [antigravity-cli.json](harnesses/antigravity-cli.json) | `~/.gemini/config/skills` | `native` (`~/.gemini/config/plugins`) | `~/.gemini/GEMINI.md` | Hooks ([hooks.json](.gemini/config/hooks.json)), scripts, statusline |
| `codex` | [codex.json](harnesses/codex.json) | `~/.agents/skills` | `flatten_enabled` | `~/.codex/AGENTS.md` | Codex hooks ([hooks.json.template](.codex/hooks.json.template)) |
| `opencode` | [opencode.json](harnesses/opencode.json) | `~/.config/opencode/skills` | `flatten_enabled` | `~/.config/opencode/AGENTS.md` | Config & plugins ([harnesses/assets/opencode/](harnesses/assets/opencode/)) |

To add a new harness, open this repository inside that harness and invoke `/add-harness` ([.agents/skills/add-harness/SKILL.md](.agents/skills/add-harness/SKILL.md)) to generate and validate `harnesses/<id>.json`.

### Single Source of Truth (SSoT) & Harness Rendering

- **Core Skills (`src/skills/`)**: Single canonical source for all core skills, parameterized via `{{key}}` placeholders and `{{#if cap.<name>}}` conditionals.
- **Plugins (`src/plugins/`)**: Single canonical source for modular domain skill packs (`plugin.json` + `skills/`).
- **Global Rules (`src/rules/global.md`)**: Single canonical source for user-level global rules rendered per harness.
- **Harness Contracts (`harnesses/`)**: [schema.json](harnesses/schema.json) defines all capabilities and translation keys; each `harnesses/<id>.json` declares install paths, frontmatter transforms, enabled capabilities, and translations; [harnesses/hooks/index.md](harnesses/hooks/index.md) documents all runtime hooks for porting.
- **Repo-Local Tooling (`.agents/`)**: Project-level skills for developing this repository (such as `/add-harness`); never copied to `$HOME/.agents/` by `install.sh`.
- **Renderer & Validator ([scripts/render_harness.py](scripts/render_harness.py))**: Pure Python stdlib renderer invoked by [install.sh](install.sh) and [clean_install.sh](clean_install.sh) (`python3 scripts/render_harness.py --validate`).

---

## 1. Modular Execution Model

GTD is a set of loosely coupled building blocks rather than a rigid waterfall. Enter at the skill or plugin that matches the uncertainty and blast radius of your task:

```mermaid
%%{init: {"flowchart": {"defaultRenderer": "elk"}}}%%
flowchart TD
    subgraph Entrypoints["Entrypoints"]
        E1["Bug / Unexpected Behavior"]
        E2["Underspecified Request"]
        E3["Complex Design / Multi-Boundary System"]
        E4["Ready to Plan"]
        E5["Direct Code-First Refactor"]
        E6["Audit / Browser / Git / Study"]
    end

    subgraph CoreFlow["Core Delivery Skills"]
        C1["/bug-classification<br/>(LOCAL vs ARCHITECTURAL)"]
        C2["/interview<br/>(Problem vs Solution Space)"]
        C3["/boundary-plan<br/>(Zero-Read &lt;task&gt;-implementation-plan.md)"]
        C4["/plan-increment<br/>(Optional Perf / Sec / REAL Tests)"]
        C5["/execute<br/>(Build + Ledger + boundary-auditor)"]
        C6["/loop<br/>(Direct Root-to-Leaf DAG Refinement)"]
        C7["/propose-commit"]
    end

    subgraph Plugins["Plugin Packs (src/plugins/)"]
        P_Arch["gtd-architecture<br/>(/craft-solution, /propose-architecture)"]
        P_Audit["gtd-audit<br/>(/code-review, /residue-hunt)"]
        P_Git["gtd-git-worktree<br/>(/using-git-worktrees, /finishing-a-development-branch)"]
        P_PW["gtd-playwright<br/>(/playwright-cli, /playwright-test)"]
        P_Disc["gtd-product-discovery (disabled)<br/>(/initial-proposal, /product-interview, /entropy-hunt)"]
        P_Study["gtd-study (disabled)<br/>(/learn-any-thing, /academic-report)"]
    end

    E1 --> C1
    C1 -->|LOCAL| C6
    C1 -->|ARCHITECTURAL| C3
    E2 --> C2 --> C3
    E3 --> P_Arch --> C3
    E4 --> C3 --> C4 --> C5 --> C7
    C3 --> C5
    E5 --> C6 --> C7
    E6 --> Plugins
```

---

## 2. Core Skills

All core skills live in `src/skills/` and are rendered per harness at install time (skills declaring `requires-capabilities` are automatically skipped on harnesses that disable those capabilities). Skills marked **Auto** can activate automatically when their trigger holds; skills marked **Manual** set `disable-model-invocation: true` and are invoked explicitly via `/<skill-name>`.

### Planning, Delivery & UI

| Skill | Invocation | What it does | When to use |
|---|---|---|---|
| **[interview](src/skills/interview/SKILL.md)** | Auto / `/interview` | Locks Specification Level (Problem vs. Solution space), grounds gaps in workspace code, runs dependency-ordered question rounds, and outputs a final specification playback. | Requirements are underspecified, multiple valid paths exist, or the request conflicts with current code. |
| **[bug-classification](src/skills/bug-classification/SKILL.md)** | Auto / `/bug-classification` | Establishes the Layer 1 (Symptom) → Layer 2 (Local Cause) → Layer 3 (Architectural Root Cause) causal chain with `file:line` evidence to classify defects as `LOCAL` or `ARCHITECTURAL`. | A bug, failure, or unexpected behavior appears and you need to decide whether to fix locally or redesign a boundary. |
| **[boundary-plan](src/skills/boundary-plan/SKILL.md)** | Auto / `/boundary-plan` | Produces a zero-read `<task>-implementation-plan.md` structured as a topological sequence of boundaries with Users, Jobs, Use Scenarios, Invariants, Retirement Inventory, and exact contracts. | Non-trivial features, multi-module refactors, or high-blast-radius changes where hidden callers or legacy residue cause regressions. |
| **[plan-increment](src/skills/plan-increment/SKILL.md)** | Manual (`/plan-increment`) | Hardens an active `boundary-plan` artifact with runtime/performance (`perf`), security (`sec`), and REAL boundary test (`test`) increments, activating user-requested and plan-applicable references in order (`perf`/`sec` before `test`). | After drafting `<task>-implementation-plan.md` and before execution, when you want runtime/perf guards, security contracts, or REAL boundary tests baked into the plan. |
| **[execute](src/skills/execute/SKILL.md)** | Auto / `/execute` | Executes an approved plan milestone by milestone, maintains `<task>-implementation-ledger.md`, runs baseline checks, and drives the Verify & Remediate loop with `boundary-auditor`. | An `<task>-implementation-plan.md` is approved and ready to build with audit gates and deviation tracking. |
| **[loop](src/skills/loop/SKILL.md)** | Manual (`/loop`) | Maps the task's mutable scope and dependency DAG into `loop_dag.md`, then refines every node directly on disk from root to leaf under Maximal Yield, Day-One Test, and Deletion Test rules. | Direct code-first refactors or cleanup passes where you want disciplined root-to-leaf execution without full `boundary-plan` ceremony. |
| **[ui](src/skills/ui/SKILL.md)** | Auto / `/ui` | Guides UI design, implementation, and review across visual hierarchy, layout geometry, typography, color contrast, accessibility, and interactive states. | Building, modifying, or reviewing frontend layouts, components, and interactive pages. |

### Analysis, Testing Hygiene & Utilities

| Skill | Invocation | What it does | When to use |
|---|---|---|---|
| **[trace-flow](src/skills/trace-flow/SKILL.md)** | Manual (`/trace-flow`) | Traces an end-to-end execution path from ingress to egress across modules and generates a causal architectural report. | Understanding how a real request, job, or event propagates through an unfamiliar or complex codebase before changing it. |
| **[explain](src/skills/explain/SKILL.md)** | Manual (`/explain`) | Explains code and mechanisms in direct, accurate natural language—system context, responsibility, and internal flow—before showing code. | Asking for an exact technical walkthrough of existing code without oversimplification. |
| **[test-triage](src/skills/test-triage/SKILL.md)** | Manual (`/test-triage`) | Dispatches `test-triager` *(requires `subagents`)* to evaluate every test in scope and classify each as `REAL` (guards consumer contracts) or `JUNK` (brittle or redundant). | Auditing and pruning noisy, brittle, or low-signal test suites. |
| **[propose-commit](src/skills/propose-commit/SKILL.md)** | Manual (`/propose-commit`) | Synthesizes verified workspace changes into a Conventional Commit message. | Changes are tested and ready to commit. |
| **[safe](src/skills/safe/SKILL.md)** | Manual (`/safe`) | Safeguard gate presenting rationale, blast radius, assumptions, and contingency before proceeding on risky actions. | Running destructive commands, speculative domain mutations, or resolving semantic git / modify-delete conflicts. |
| **[spawn-subagent](src/skills/spawn-subagent/SKILL.md)** | Manual (`/spawn-subagent`) | Delegates work to a fresh subagent *(requires `subagents`)* through a self-contained cold-read prompt resolving references by disk path or inline content. | Offloading an isolated task to a subagent without leaking parent context or distorting the user's request. |
| **[write-skills](src/skills/write-skills/SKILL.md)** | Manual (`/write-skills`) | Meta-framework for authoring and auditing skills using judge-grounded rules, cause-driven generality (`Fit` / anti-`Enumeration`), decidable completion criteria, and a two-step authoring protocol. | Creating, updating, or reviewing skills or instruction files. |

---

## 3. Plugins

Plugins live in `src/plugins/<plugin-name>/` with a `plugin.json` manifest. Harnesses with `plugins_mode: "native"` install each pack under `plugins_dir`; harnesses with `plugins_mode: "flatten_enabled"` render skills from enabled packs directly into `skills_dir` and skip packs marked `"disabled": true`.

### `gtd-architecture` *(Enabled)*
- **When to use**: Before `boundary-plan`, when a problem has competing architectural directions or spans multiple subsystems that need upfront contract design and adversarial review.
- **Skills**:
  - **[craft-solution](src/plugins/gtd-architecture/skills/craft-solution/SKILL.md)** *(requires `subagents`)*: Delegates to an autonomous subagent to craft competing design approaches and audit them via `proposal-auditor` without bloating parent context. *Use when* solving a hard subsystem design decision with trade-offs.
  - **[propose-architecture](src/plugins/gtd-architecture/skills/propose-architecture/SKILL.md)** *(requires `subagents`, `subagent_messaging`)*: Decomposes large multi-boundary systems into a boundary DAG, defines shared invariants, and adjudicates exported contracts via `architecture-adjudicator`. *Use when* architecting a greenfield or multi-service system.

### `gtd-audit` *(Enabled)*
- **When to use**: Reviewing pull requests, commits, specific modules, or an entire repository for security vulnerabilities, runtime/architecture/performance defects, or leftover transition debt.
- **Skills**:
  - **[code-review](src/plugins/gtd-audit/skills/code-review/SKILL.md)** *(requires `subagents`)*: Dispatches parallel `security-reviewer` + `architecture-perf-reviewer` pairs (automatically sharded above 500 KB, with a 10-minute timer budget when `timers` is enabled), classifies every confirmed finding as `LOCAL` or `ARCHITECTURAL` under [review-contract.md](src/plugins/gtd-audit/skills/code-review/references/review-contract.md), and reconciles into one main report. *Use when* running a blind, evidence-backed code review.
  - **[residue-hunt](src/plugins/gtd-audit/skills/residue-hunt/SKILL.md)** *(requires `subagents`)*: Dispatches `residue-hunter` (5-minute timer budget when `timers` is enabled) to surface obsolete code forms, legacy bridges, and transition residue, classifying author failure as `LAZY` vs. `WEAK`. *Use when* verifying a refactor left zero dead paths or hunting accumulated migration debt.

### `gtd-git-worktree` *(Enabled)*
- **When to use**: Isolating feature or plan execution from your primary checkout and cleanly integrating the branch once all checks pass.
- **Skills**:
  - **[using-git-worktrees](src/plugins/gtd-git-worktree/skills/using-git-worktrees/SKILL.md)**: Creates or verifies an isolated workspace via native tools or `git worktree` before making edits. *Use when* starting parallel feature work or executing a plan without disturbing your current working tree.
  - **[finishing-a-development-branch](src/plugins/gtd-git-worktree/skills/finishing-a-development-branch/SKILL.md)**: Guides final verification and branch integration choices (merge, PR, keep, or discard). *Use when* implementation and tests are complete and you need to close out a development branch.

### `gtd-playwright` *(Enabled)*
- **When to use**: Working with web applications in a live browser or authoring/debugging automated Playwright test suites.
- **Skills**:
  - **[playwright-cli](src/plugins/gtd-playwright/skills/playwright-cli/SKILL.md)**: Drives a live browser via `playwright-cli` to inspect rendered DOM snapshots, walk through UI flows, capture console/network errors, manipulate storage/network state, record traces, and interactively debug failing tests. *Use when* inspecting a running app, reproducing UI bugs, or diagnosing why an E2E test fails.
  - **[playwright-test](src/plugins/gtd-playwright/skills/playwright-test/SKILL.md)**: Writes, debugs, and scales `@playwright/test` suites (TypeScript/JavaScript) using modern Playwright (up to 1.64) patterns—accessible locators, web-first assertions, auth/mocking, realtime/multi-user coverage, CI setup, and REAL-test standards. *Use when* writing or refactoring automated Playwright E2E/integration test files.

### `gtd-product-discovery` *(Disabled by default)*
- **When to use**: Upstream product discovery for complex, ambiguous business requirements before technical design—enable to run the 4-stage Domain Spec Engine (`initial-proposal` → core `trace-flow` → `product-interview` → `entropy-hunt`).
- **Skills**:
  - **[initial-proposal](src/plugins/gtd-product-discovery/skills/initial-proposal/SKILL.md)** *(Stage 1)*: Zero-code interview capturing raw business intent, scope boundaries, and domain vocabulary before reading code. *Use when* starting from a raw product idea or business brief.
  - **[product-interview](src/plugins/gtd-product-discovery/skills/product-interview/SKILL.md)** *(Stage 3)*: Codebase-grounded domain interview reconciling the Stage 1 proposal and Stage 2 `trace-flow` trace into a product draft. *Use when* aligning business rules with real codebase constraints.
  - **[entropy-hunt](src/plugins/gtd-product-discovery/skills/entropy-hunt/SKILL.md)** *(Stage 4, requires `subagents`)*: Dispatches `codebase-auditor` to adversarially eliminate spec ambiguities and unintegrable requirements, locking a zero-entropy specification. *Use when* hardening a product draft before architectural design or planning.

### `gtd-study` *(Disabled by default)*
- **When to use**: Deep technical learning or academic writing outside normal software delivery—enable during dedicated study or report-writing sessions.
- **Skills**:
  - **[learn-any-thing](src/plugins/gtd-study/skills/learn-any-thing/SKILL.md)**: Two-phase interactive tutor that maps prerequisite knowledge with operational depth probes, then teaches strictly one building block per turn in bottom-up causal order using domain-native mechanics. *Use when* learning a complex subject or mechanism from first principles.
  - **[academic-report](src/plugins/gtd-study/skills/academic-report/SKILL.md)**: Standardizes peer-level academic tone and monolingual domain terminology in Vietnamese/specialized technical writing. *Use when* drafting or polishing formal academic or research reports.

---

## 4. Runtime Hooks & Execution Safeguards

- **Hook Porting Specifications ([harnesses/hooks/index.md](harnesses/hooks/index.md))**: Priority-ranked behavioral specs (`P0`–`P3`) for every runtime hook so agents in other harnesses can filter by lifecycle event and port each hook independently.
- **Antigravity CLI Hooks ([hooks.json](.gemini/config/hooks.json))**: Unified `gtd-hooks` dispatcher ([hook_dispatcher.py](.gemini/config/scripts/hook_dispatcher.py)) coordinating `context-budget-guard` + `compact-threshold-tracker`, `worktree-isolation-guard`, `shell-command-guard`, `read-file-guard`, `run-command-wait`, `decision-harvester`, and `skill-usage-tracker`, alongside `critical-instructions` and `statusline-tracker`.
- **Codex Hooks ([hooks.json.template](.codex/hooks.json.template))**: Lifecycle hooks running [critical_instructions.sh](.codex/hooks/critical_instructions.sh) + [critical_instructions_tracker.py](.codex/hooks/critical_instructions_tracker.py) for critical-instruction throttling and 90%/95% context-budget guards.
- **OpenCode Plugins ([harnesses/assets/opencode/plugins/](harnesses/assets/opencode/plugins/))**: [subagent-manage.ts](harnesses/assets/opencode/plugins/subagent-manage.ts) (`subagent_manage` tool adding `list`/`send`/`interrupt`/`delete`); critical instructions are rendered directly into `~/.config/opencode/AGENTS.md` via `cap.system_critical_instructions`.
- **Execution Circuit Breakers ([execute](src/skills/execute/SKILL.md))**:
  - **`PLAN VETO`**: Raised by `boundary-auditor` when the plan itself has structural flaws; halts only on parts unresolved by global/project rules.
  - **`Audit Budget`**: Hard stop once the plan's remediation round budget is exhausted.
  - **Automated Verification Gate**: Closes an audit round without extra subagent rounds only when changed sites are directly exercised by passing checks and retired forms return zero unintended `rg` hits.
