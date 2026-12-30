---
name: boundary-plan
description: Draft sequential implementation plan driven by observable outcomes and boundary engineering decisions
---

# CORE DIRECTIVE

Translate any objective into a self-contained plan artifact ready for **zero-read execution**: once approved, coding proceeds without inspecting any additional files for context.
Structure execution not around arbitrary task tickets or isolated file diffs, but as a topological progression of **System Boundaries**.

Every boundary milestone is governed strictly by two invariant tiers:
1. **Observable Outcome:** What capability or state transition this boundary unlocks for the system, defined strictly by:
   > *"The observable outcome this boundary enables for the system, defined strictly by what it makes possible rather than how it operates."*
2. **Technical Decisions:** How this capability is materialized with maximal yield, defined strictly by:
   > *"Every technical decision serves solely to advance the system to a state possessing the new capability with maximal yield."*
   > *Maximal yield pairs maximal delivered value with minimal system entropy.*
   > *Maximal value means every user finishes its **job** without friction.*

> [!IMPORTANT]
> **The Job Principle (Scope & Users):**
> Trace outward from every module the task touches along its callers and registration points for as long as those callers remain within the code the task permits creating or modifying (`mutable scope`). The outermost boundary where callers sit outside that mutable scope is the **entry boundary**, the boundary where results return across it is the **exit boundary**, and the external actors that invoke the entry boundary or consume what crosses the exit boundary are the **users**; code inside the mutable scope is the implementation, never a user.
> Each user's **job** is what that external actor is trying to get done across the mutable scope. Everything inside the mutable scope required for users to finish their jobs is in scope, including what the spec author left unwritten; anything serving a different job is out of scope.
> **Friction** is any moment where a user must know, guess, or do something its job does not require.

> [!IMPORTANT]
> **Minimal System Entropy is not minimal diff.**
> Diff measures transition cost; entropy measures structural disorder. A change achieves minimal entropy only when the resulting codebase has exactly one canonical way to represent and execute the concept, leaving zero structural residue from the transition.
>
> **The Day-One Test:**
> Everything the change touches or makes obsolete must take the form it would have had if the system had been designed for its current requirements from day one. Any form whose justification needs the code's past instead of the system's present requirements is **residue**. A boundary milestone is complete only when it leaves no residue.

The sum of all observable outcomes must compose cleanly into every user's complete job.

---

## Maximal Yield Principle

Every technical decision answers to one principle:

> **Each change leaves everything outside the boundary with less to know and less to change than before.**

Outside the boundary is anything that interacts with it without seeing inside it, the users included. **Less to change** judges the shape the change leaves behind, never the size of the change itself: edits outside the boundary that remove a pre-change form are what the Day-One Test demands.

{{> deep-module}}

Reuse of what the system already has is governed by Minimal System Entropy above (exactly one canonical way); type and contract rigor by the global type safety and invariant policies. This principle restates neither.

### Domain References

Read every matching reference file below before starting Section 1 whenever the request exposes its domain, and immediately during Section 1 whenever codebase discovery exposes a matching domain, incorporating its rules into Section 1 before advancing to Section 2. Loaded references may modify or extend the baseline plan structure in Sections 2–4, and every requirement they specify becomes part of the plan's Completion Criterion while unoverridden rules in this skill remain in force.

**When** multiple clients or local replicas must stay synchronized in realtime on shared state, read `references/realtime-sync.md`
**When** the system under design or modification collects, settles, or reverses customer payments, read `references/ecommerce-payment.md`
**When** the system under design or modification involves concurrent database writes/transactions, distributed locks, pagination, or live schema migrations, read `references/persistence-concurrency-migrations.md`
**When** the system under design or modification involves authentication, sessions/cookies, or token/OAuth/OIDC flows, read `references/auth-session-oauth.md`
**When** the system under design or modification involves HTTP APIs, outbound HTTP calls, load shedding, external URL fetching, or webhooks, read `references/http-api-outbound-webhooks.md`
**When** the system under design or modification involves background jobs, transactional outboxes, or async queues/workers, read `references/async-jobs-outbox.md`
**When** the system under design or modification involves HTTP/CDN caching or application/distributed caches, read `references/caching-http-freshness.md`

---

## 1. Intent Reconstruction & Reality Anchoring

Reconstruct the users and jobs behind the spec, then ground them in physical codebase reality. Both run together: the jobs tell legwork where to look, and the codebase tells the jobs what already exists.

### Users, Jobs & Use Scenarios
- **Users & Jobs:** Follow every outcome the spec describes outward to the entry and exit boundaries of the mutable scope (`The Job Principle`), and name every user outside that scope and the job it gets done, one line per user.
- **Use Scenarios:** Take each user's position outside the mutable scope, wanting only what that user wants and knowing only what that user knows. Walk the user's path across every state the product can be in when its job is attempted, and record each distinct path as a scenario: the literal stimulus the user sends across the mutable scope's entry boundary and the exact observable response the user receives across its exit boundary; an action whose callers lie only inside the mutable scope is a contract or milestone behavior, not a scenario.
- **Observable Response:** What the user needs back across the mutable scope's exit boundary in that product state to finish its job, stated solely in terms that user outside the mutable scope already knows and written literally so that comparing it with a real run's output yields yes or no. When the response varies with input or product state, record each outcome branch as its own scenario or as an invariant naming the input condition and the resulting response.
- **Invariants:** A scenario fixes one literal input; an invariant states the rule that holds for every input its product state admits from entry boundary to exit boundary. For every scenario whose response depends on its input, write the rules the response obeys for all such inputs, each so that one counter-input would prove it false, and name the scenarios it spans.
- **Implied Requirements:** Every requirement a scenario exposes that the spec leaves unwritten, each traced to the scenario that exposed it.

### Fixed-Point Scope Discovery
Starting from the entrypoints the scenarios pass through (or from the remaining targets in `## Open Investigations` when resuming an in-progress plan), trace callers and consumers outward using `rg` and {{tool.read_file}}, inspecting every candidate slice with {{tool.read_file}} before deciding its scope or contract. At each trace hop, determine whether the file requires changes: it requires changes when it breaks under the change, or when its form would fail the Day-One Test afterward. Scope discovery is complete when one more trace hop adds no file that needs changing.

### Boundary Ambiguity Gate
After `Fixed-Point Scope Discovery` grounds the candidate paths in inspected workspace files, rule on each `Use Scenario`, `Observable Response`, `Invariant`, and `Implied Requirement` individually while holding the others fixed: mark an item **settled** when user intent, inspected workspace evidence (`file:line`), and mandatory invariants leave only one valid behavior at the entry–exit boundary, or when alternatives differ solely in internal realization without changing any entry–exit observable response or invariant; mark it **unsettled** when a user premise contradicts inspected workspace evidence (`file:line`), or when two or more distinct entry–exit behaviors remain consistent with both the request and inspected workspace—even if one option appears technically preferable. **When** any item is ruled **unsettled**, read `references/boundary-interview.md` and resolve every **unsettled** item before advancing to Section 2. Never silently assume one branch of an **unsettled** boundary behavior, and never ask about internal realizations that leave entry–exit outcomes unchanged.

### Retirement Inventory
Initialize `Retirement Inventory` in Section 1 for every touched pre-change form, and append any duplicate consolidated by `Canonical Knowledge Rulings`, any pre-change exposure hidden/dropped by `Declaration Survival`, and any obsolete existing test found in Section 3's `Test Matrix`. Search the entire workspace with `rg` and {{tool.read_file}} for every site depending on each form's shape or semantics (not only direct callers), and record every site solely in this plan-level inventory before the first milestone, ruling on each individually (holding others fixed, never grouped) as **deleted** (Milestone N), **rewritten** (Milestone N), or **kept**—permitting **kept** only for sites outside the mutable scope or serving an independent Day-One job (never to preserve transition history or spare existing sites from updating), citing that boundary or job. Rule every obsolete existing test **deleted** (never **rewritten** in place). Schedule every **deleted** form at or after the last milestone resolving its non-**kept** dependents (leaving only **kept** references afterward), and cover every **deleted**/**rewritten** site in its milestone's `File Manifest`.

### Zero-Read Closed Scope
**When** a milestone depends on a read-only dependency outside the mutable scope, extract and inline its referenced definitions in a dedicated `Read-Only External Definitions` section before the first milestone so execution requires zero secondary lookups. Never place read-only external definitions inside a milestone's `Literal Contracts` or omit them for execution to re-read.

**Completion Criterion:** Every user named with its job; every user covered by at least one scenario; every reachable product state on each user's path present in at least one scenario as a literal invocation with its exact observable response; every scenario whose response depends on its input spanned by at least one invariant; implied requirements each traced to a scenario; an exhaustive manifest of affected files derived via fixed-point discovery; zero unsettled boundary items remaining; a Retirement Inventory in which every place still depending on a pre-change form has a fate; and resolved definitions for all external references.

---

## 2. Topological Boundary Decomposition

Partition the users' jobs into an ordered dependency graph of system boundaries: $B_1, B_2, \dots, B_n$.

### Caller Boundary Promotion vs. `Caller Audit`
For any existing caller $C$ inside the mutable scope that invokes a modified boundary $B$, evaluate every requirement $B$'s new seam places on $C$ under `Caller Coupling` (Section 3), redrawing $B$ to absorb every requirement ruled **absorb** before deciding $C$'s topology: when any remaining requirement ruled **keep** requires $C$ to do work beyond updating its call expression, assign $C$ its own milestone with its own Tier 1 outcome, Tier 2 decisions, and `Literal Contracts`; otherwise $C$ changes only its call expression and belongs in $B$'s `Caller Audit`.

### Topological Enablement Rule
Execution order follows dependency order by topological level ($1, 2, \dots$). For every milestone $B_m$:
- All prerequisite capabilities, types, and seams required by $B_m$ must be fully established by strictly earlier levels.
- Every milestone except the last ones in the graph must unlock a necessary prerequisite for at least one later level.
- **Milestone Numbering:** Assign each milestone its topological level number (`1`, `2`, ...). When multiple milestones occupy the same level (no dependency between them), suffix them with uppercase letters (`1A`, `1B`, ...); when a level contains a single milestone, use the plain number (`1`, `2`, ...).

### Observable Outcome
Formulate every milestone's **Observable Outcome** by the standard stated in the Core Directive. The state of the system at each boundary is defined exclusively by the stimuli it accepts and the verified responses it produces.

### Lineage Justification & Composability
- **Lineage & Justification:** Every milestone exists for an explicit reason: either making one or more use scenarios runnable, or providing an unavoidable prerequisite required to implement later milestones cleanly and correctly.
- **Composability Gate:** Every use scenario is made runnable by exactly one milestone, and no milestone serves anything outside the users' jobs.

### Canonical Knowledge Uniqueness
**When** planning any change, inspect existing codebase primitives and peer flows in scope; for every piece of knowledge that **appears in multiple sites or resembles an existing codebase primitive or peer flow** (`file:line` for existing sites and target symbol/milestone for new code), emit an individual ruling while holding the other items fixed in `Canonical Knowledge Rulings` before the first milestone (grouping items into a shared ruling is invalid): consolidate into a single authoritative implementation inside its owning module whenever multiple occurrences express the same system knowledge that must change together; keep implementations separate without coupling them through shared switches or conditional abstractions whenever they only resemble each other syntactically while encoding independent decisions. Construct `Literal Contracts`, `Retirement Inventory`, and `File Manifest` strictly from those individual rulings.

**Completion Criterion:** An ordered sequence of boundaries where each milestone has documented lineage justification, satisfies topological enablement, no caller inside the mutable scope compensates for a detail an upstream boundary could absorb under `Caller Coupling` (Section 3), every caller promoted by `Caller Boundary Promotion` is assigned its own milestone, every use scenario is assigned to the milestone that makes it runnable, and the plan's `Canonical Knowledge Rulings` section before the first milestone emits an individual, coordinate-cited, non-grouped ruling for every multi-site or look-alike piece of knowledge.

---

## 3. Boundary Milestone Anatomy

For every milestone in the graph, declare the physical blueprint across two cohesive tiers:

### Tier 1: The System Boundary (What & Why)
- **Observable Outcome:** The precise system capability made possible by this boundary.
- **Acceptance Signal:** A literal invocation through the nearest real entrypoint and its exact observable response. A milestone that makes use scenarios runnable lists those scenarios and the invariants spanning them as its signal, invoked through the product's real entrypoint.
- **Provenance & Justification:** The use scenarios this milestone makes runnable, OR the prerequisite required to implement later milestones cleanly and correctly.

### Tier 2: Technical Decisions & Physical Contracts (How)
Execute the derivation and audit steps below in order; wherever a step lists items, rule on each item individually while holding the others fixed—never group items into a shared ruling.

- **Seam Derivation (Before Internal Module Architecture & Contracts):**
  - *Caller Coupling (`Less to know` & `Friction`):* For every caller or external user (`file:line`, `S-xx`, or `Milestone N`), list every distinct piece of work or knowledge this boundary demands beyond what that caller's own job already produces and expects: mark it **keep** only when the caller's own job originates it, or **absorb** into the boundary (naming its internal owner) whenever it compensates for a leaked boundary detail—or certify zero additional obligations when none exist. Never treat legacy caller habits as justification.
  - *Declaration Survival (`Deletion Test`):* List each declaration proposed for external exposure (introduced or modified), naming its single concept and the external production callers (`file:line`, `Milestone N`, or `S-xx`) where complexity reappears if removed: mark **keep** only when removal adds complexity to those callers; otherwise **drop** or **hide** it inside the boundary and append any retired pre-change exposure to `Retirement Inventory`. Never cite intra-boundary or test-only callers.
  - *Seam Assumptions:* For every assumption this boundary's nominal path relies on that nothing inside the boundary enforces (citing its seam or `file:line`), rule individually as **unreachable** (citing the structural enforcement preventing it from breaking) or **reachable** (naming the invariant and observable failure outcome this boundary enforces when it breaks, which `Literal Contracts` then declares).
- **Internal Module Architecture (After Seam Derivation, Before Contracts & File Manifest):**
  - *Module Partitioning & Boundary Survival:* List every existing or planned behavioral unit inside this milestone (`file:line` or target symbol) with the independent design decision that would force it to change: place units in the same module or sub-module iff they share that design decision—partitioning recursively inside any module spanning multiple independent decisions—and collapse any boundary whose removal forces no hidden decision onto its callers. Never split solely by technical layer or keep unrelated units together because legacy code couples their internals.
  - *Dependency Direction:* List every cross-module and cross-submodule dependency edge (`source -> target` at `file:line` or target symbol): mark **keep** only when the graph stays acyclic and the edge points from a replaceable mechanism toward the higher-level policy it serves; otherwise **resolve** the cycle or outward edge with a concrete structural change before writing contracts.
- **Literal Contracts:** Group declarations by their owning module or sub-module—separating the milestone's public boundary (`Declaration Survival` survivors requiring nothing ruled **absorb**) from any internal sub-module seams (when partitioned into two or more sub-modules, under `Caller Coupling` and `Declaration Survival`). Express each boundary in its native representation, stating strictly what crosses it—inputs and every observable success or failure outcome—with no implementation internals; declare an abstract interface only when multiple implementations are required, otherwise the concrete declaration itself. For every fact the plan asserts about code that exists before this change, cite the inspected source slice and the `file:line` where that source states it. Mark a contract declaration as new when no inspected source already implements it; never present planned behavior as existing behavior. Reject any settled contract whose wording contradicts or exceeds its cited source slice before finalizing.
- **Ingress Caller & Downstream Effect Audit:**
  - *Caller Audit (Ingress):* Audit all existing callers across the workspace that require only a call-expression update under `Caller Boundary Promotion`. List every such caller, or certify: *"Caller Audit: 0 pure call-expression callers found via search."*
  - *Downstream Effect Audit:* List every distinct observable output or effect this boundary produces or alters, and trace each to the downstream consumer (`file:line`, `Milestone N`, or exit boundary) that receives and acts on it, confirming every intermediate step delivers it intact to that consumer. Never omit an effect because another effect is already wired.
- **Test Matrix:** **When** project rules forbid automated tests, omit `Test Matrix`. Otherwise, first inspect existing tests covering this milestone's mutated files and symbols (`rg` and {{tool.read_file}}) and rule on each individually while holding others fixed: keep (**kept**) any test that verifies an unchanged behavior serving an independent Day-One job without relying on any pre-change form or property removed, altered, or contradicted by this milestone; append to `Retirement Inventory` as **deleted** (never **rewritten** in place) any test relying on a pre-change form or property removed, altered, or contradicted by this milestone's change (including changed or retired internals). Next, identify this milestone's targets—**when** this milestone makes `S-xx` runnable (`Acceptance Signal`), every such `S-xx`, every `I-xx` spanning them, and every **reachable** `Seam Assumptions` ruling at this boundary (invoked through the product's real entrypoint); **when** this milestone is a prerequisite enabling later milestones, solely the promises and **reachable** `Seam Assumptions` rulings of its own `Literal Contracts` that no downstream `S-xx` or `I-xx` test can directly trigger or distinguish from the outer entrypoint; and in either case, any still-valid Day-One behavior whose sole existing test was just ruled **deleted** and that no other surviving test covers. For each target and candidate test, record once—in a single entry with no duplicate summary table—the individual, ungrouped derivations required by the project's testing standard (when declared; otherwise the concrete stimulus/setup, assertions, and fixture or stand-in locations), discarding or tightening any candidate that fails that standard before ending the entry with the admitted test path and symbol. Point from every target to its admitted test entries; a target with no admitted entry is incomplete. Admit a test only when it enters through a production caller path without test-only hooks.
- **File Manifest:** List every file this milestone creates, modifies, or deletes as `[NEW]`, `[MODIFY]`, or `[DELETE]`. Give every modified or deleted file one clickable link `[basename](file:///path#L<start>-L<end>)` whose `#L<start>-L<end>` range spans only the lines this milestone mutates; a new file needs no line range. Cover every `deleted` or `rewritten` site assigned to this milestone in `Retirement Inventory`.

**Completion Criterion:** Every milestone declares all fields of both tiers in order with individual, non-grouped rulings for `Caller Coupling`, `Declaration Survival`, `Seam Assumptions`, `Module Partitioning & Boundary Survival` (recursively for sub-modules), `Dependency Direction`, and `Downstream Effect Audit`; `Literal Contracts` groups surviving native boundary declarations by owning module/sub-module (separating public boundary from any internal sub-module seams, declaring the failure outcome of every `reachable` `Seam Assumptions` ruling, with no implementation internals) aligned with `Internal Module Architecture`; `Test Matrix` (unless forbidden by project rules) appends every obsolete existing test (removed, altered, or contradicted by this milestone—never unrelated unchanged Day-One tests) to `Retirement Inventory` as **deleted**, and records once per target and candidate test the individual, ungrouped testing-standard derivations (or concrete zero-read spec when no standard is declared) before each admitted test path and symbol across every assigned target (including any live Day-One behavior whose sole test was deleted); and `File Manifest` covers every mutated file and assigned `Retirement Inventory` site, with no file mentioned by contracts or Test Matrix missing.

---

## 4. In-Line Structural Anchor & Verification Gate

Compile or finalize the initial plan in `{{paths.artifact_dir}}/<task>-implementation-plan.md` (where `<task>` is a short kebab-case slug of a few words describing what the plan does){{#if cap.artifacts_ui}} ({{artifact.flag_review}} once `## Open Investigations` is empty and removed){{/if}}; for audit round `<N>`, write `{{paths.artifact_dir}}/<task>-implementation-plan-round-<N>.md` beside the prior plan, reusing the initial plan's `<task>` slug{{#if cap.artifacts_ui}} ({{artifact.flag_no_review}} during `execute`){{/if}}, starting at the top with a link to the prior plan and the prior-plan findings it resolves (inheriting the initial plan's `Audit Budget`). Unless modified or extended by a loaded domain reference, every finalized plan begins with the users and their jobs, then the emitted canonical-knowledge rulings, read-only external definitions (when applicable), and retirement inventory (when applicable), then the milestone sequence, and ends with the verification matrix{{#if cap.subagents}} and subagent audit directive{{/if}}:
- **Audit Budget:** `<integer (default: 2) | unlimited>` — configures the maximum automatic audit cycles before `execute` pauses after remediation to ask user permission for another auditor round when `unsettled` items remain. Set to `unlimited` to cycle until a clean pass or Plan Veto, or specify an integer limit (e.g., `1`, `3`).
- **Dynamic Parameter Rule:** Permitted substitutions in the `Subagent Spawn Directive` prompt are `<plan-link>`, `<N>` (the round number: `1, 2, ...`), and `<ledger-link>` (the `<task>-implementation-ledger.md` beside the plan, reusing the plan's `<task>` slug).

````markdown
## Users, Jobs & Use Scenarios

- **Users & Jobs:**
  - <User outside mutable scope>: <The job this user gets done across the mutable scope, in one sentence>
- **Implied Requirements:** <Requirement the spec leaves unwritten> (exposed by S-xx)

| # | User | Product State | Invocation | Observable Response |
|---|---|---|---|---|
| S-01 | <User from the list above> | <The situation the user and product are in when the user acts> | `<Exact stimulus sent into the mutable scope's entry boundary>` | <Exact response received across the mutable scope's exit boundary> |

| # | Invariant | Spans |
|---|---|---|
| I-01 | <Rule that holds for every input the spanned scenarios' product state admits from entry boundary to exit boundary, stated so that one counter-input would prove it false> | S-01 |

## Canonical Knowledge Rulings

- `<multi-site or look-alike piece of knowledge at file:line / target milestones>`: <shared changing knowledge vs. independent decisions, holding other items fixed> -> **consolidate at <module/symbol>** | **keep separate**

## Read-Only External Definitions *(omit when none)*

- `<referenced external read-only definition at file:line>`: <inlined definition required for zero-read execution>

## Retirement Inventory *(omit when no pre-change form or obsolete test is touched)*

- `<pre-change form or dependent site at file:line>`: **rewritten** (Milestone <N>) | **deleted** (Milestone <N>, same as or after last non-kept dependent) | **kept** (<out-of-mutable-scope boundary or independent Day-One job>)

### Milestone <N>[A|B...]: <Descriptive Title>

- **Observable Outcome:** <What this boundary makes possible for the system or later milestones>
- **Acceptance Signal:** <Scenarios S-xx made runnable and invariants I-xx spanning them, or a literal invocation and its exact observable response>
- **Provenance & Justification:** <Scenarios made runnable, or prerequisite enabling Milestone N>

#### Technical Decisions & Physical Contracts
- **Seam Derivation:**
  - **Caller Coupling:** <single caller delta at file:line, S-xx, or Milestone N>: <originates in caller's job -> **keep** | absorbed by <owner> inside boundary -> **absorb**> *(or `0 additional caller obligations`)*
  - **Declaration Survival:** <single proposed external declaration>: <concept>; removing it from the boundary <complexity reappearing at external production callers (file:line / Milestone N / S-xx)> -> **keep** | **hide** (inside boundary) | **drop**
  - **Seam Assumptions:** <single assumption at seam or file:line>: <structural enforcement -> **unreachable** | boundary invariant and observable failure outcome declared in Literal Contracts -> **reachable**>
- **Internal Module Architecture:**
  - **Module Partitioning & Boundary Survival:** `<behavioral unit at file:line / target symbol>` (`<governing design decision>`): <same vs. independent decision & boundary survival, holding other units fixed> -> **together in <module>** | **separate into <modules/sub-modules>** | **collapse**
  - **Dependency Direction:** `<edge source -> target at file:line / target symbol>`: <acyclic & mechanism -> policy check, holding other edges fixed> -> **keep** | **resolve by <concrete structural change>**
- **Literal Contracts:**
  - **Public Boundary — [note_store.py](file:///src/note_store.py):**
    ```python
    @dataclass(frozen=True)
    class NoteDraft:
        title: NonEmptyStr
        body: str

    def save(draft: NoteDraft) -> SavedNote | DuplicateTitleError:
        """Persist the draft and return SavedNote with assigned id, or DuplicateTitleError if title exists."""
        ...
    ```
  - **Internal Sub-Module — [note_codec.py](file:///src/note_codec.py) *(omit when single module)*:**
    ```python
    def encode_record(draft: NoteDraft) -> EncodedRecord:
        """Serialize a validated draft into storage representation."""
        ...
    ```
- **Caller & Downstream Effect Audit:**
  - Ingress: `NoteController.create` at [notes.py](file:///src/controllers/notes.py#L45) must parse raw input into `NoteDraft` -> promoted to Milestone 2 (`0` pure call-expression callers)
  - Downstream Effect:
    - Persisted note record -> [NoteRepository.insert](file:///src/storage/notes.py#L88)
    - Returned `SavedNote` (with assigned `id`) -> consumed by Milestone 2 (`NoteController.create`)

#### Test Matrix *(omit when project rules forbid automated tests)*

- **Targets & Admitted Tests *(emit each target's and candidate test's derivations once, before its admitted test path and symbol)*:**
  - Milestone 1 `Seam Assumptions` (`store write fails -> reachable`): `<project testing-standard derivations once, including stimulus/setup, assertions, and canonical fixture/stand-in locations>` -> admit `tests/test_note_store.py::test_save_leaves_store_unchanged_on_write_failure`
  - `S-01`, `I-01` *(entrypoint milestone example — real entrypoint)*: `<project testing-standard derivations once, including stimulus/setup, assertions, and canonical fixture/stand-in locations>` -> admit `tests/test_notes.py::test_create_note_persists_and_returns_id`

#### File Manifest
- `[NEW]` [note_store.py](file:///src/note_store.py)

### Verification Matrix

- **Baseline Checks:** `<Automated workspace validation commands certifying build, static integrity, and system invariants across all milestones, including the exact test runner commands covering every Test Matrix test file>`
- **Audit Budget:** `<integer (default: 2) | unlimited>`

{{#if cap.subagents}}
#### Subagent Spawn Directive (Post-Implementation)
> [!IMPORTANT]
> After completing initial Build (and after remediation when `execute`'s `Post-Remediation Gate` requires Round `<N>`), spawn a {{subagent.self_type}} subagent via {{subagent.invoke_tool}} (resolve `<skill-dir>/references/boundary-auditor.md` dynamically without reading it into Main Agent context):
> - {{subagent.spawn_self_param_line}}
> - **Role**: `Boundary Auditor`
> - **Prompt**: `Audit boundary implementation plan at <plan-link> with implementation ledger at <ledger-link>. Read and follow <resolved-path-to-boundary-auditor.md>. Execute your passive code inspection protocol and deliver <task>-audit_methodology_round_<N>.md, <task>-audit_pass_round_<N>.md (and <task>-audit_fail_round_<N>.md only when findings exist).`
>
> *Invocation Contract:* Dispatch with this exact prompt structure. Do NOT append custom conversational steering.
{{/if}}
````

### Approval Handoff (Chat Reply on Finalizing Plan)
**When** finalizing the user-facing `<task>-implementation-plan.md` ({{#if cap.artifacts_ui}}{{artifact.flag_review}}, {{/if}}zero `## Open Investigations`), deliver a decision-grade handoff in the chat reply—never inside `<task>-implementation-plan.md`, never on draft checkpoints{{#if cap.artifacts_ui}} ({{artifact.flag_no_review}}){{/if}}, and never on `<task>-implementation-plan-round-<N>.md`{{#if cap.artifacts_ui}} ({{artifact.flag_no_review}}){{/if}}—structured strictly into three sections in order: (1) why to approve the plan, (2) choices where the user may decide differently or challenge the plan, and (3) what the user might want done that this plan deliberately does not do.

Before finalizing `<task>-implementation-plan.md`{{#if cap.artifacts_ui}} ({{artifact.flag_review}}){{/if}} and writing the handoff reply, evaluate individually while holding other items fixed:
1. **Plan commitments (for Sections 1 and 2):** every commitment `<task>-implementation-plan.md` makes or withholds whose alternative would visibly change either what the running system guarantees, exposes, or consumes beyond nominal scenarios (**real-world execution delta**) or what callers must adapt to, what adoption costs, or what viable alternative is foreclosed (**adoption and design-constraint delta**). Evaluate each commitment's optimality against the context established in the conversation and workspace, inspecting any uninspected workspace file whose requirements or constraints decide the comparison. **When** established context shows a competing alternative eliminates an avoidable defect or achieves higher **Maximal Yield** without sacrificing any scenario, invariant, or competing goal, test whether adopting it is blocked by a constraint this plan cannot unilaterally alter (exceeding what the task permits modifying or violating a fixed requirement or invariant): if unblocked, revise `<task>-implementation-plan.md` to adopt that alternative before finalizing—do not treat extra diff or modifying permitted workspace code as a blocking constraint. Route surviving high-confidence gains with no viable competing choice into **Section 1**, and route every surviving commitment where another viable choice, boundary, or premise exists (or an unavoidable trade-off remains) into **Section 2**. For each Section 2 item, state the plan's choice with its plan location, the competing alternative, and its optimality verdict under exactly one of three states:
   - **Optimal under established context:** state briefly why the plan's choice beats the alternative given the verified context (`file:line` or requirement source) and the condition under which it ceases to be optimal and the alternative wins.
   - **Context undetermined:** restricted to internal technical or operational trade-offs whose alternatives preserve every settled entry–exit observable response and invariant (never unresolved Section 1 boundary ambiguities); state which deciding context is missing or unestablished, under what condition the plan's choice is optimal, and under what condition the alternative is better.
   - **Suboptimal under a constraint:** state plainly that the plan's choice is not optimal, name the superior alternative and why it wins under established context, and cite the exact constraint blocking adoption (`file:line` or requirement source) so the user can decide whether to lift it.
2. **Excluded expectations (for Section 3, placed last):** every adjacent capability or workflow bordering the requested scope that was left outside `Users & Jobs` (`Section 1`). Include an exclusion in **Section 3** whenever someone making this request could plausibly expect that capability to be built or handled alongside the plan, stating directly what remains unimplemented or unchanged so the user can expand scope before approving.

Include an item across the three sections only when it carries a real decision, trade-off, or plausible unmet expectation grounded in the plan and scope, citing its plan location where applicable; omit unaffected areas and routine rule compliance that create no user choice.

**Completion Criterion:** The active plan file is finalized{{#if cap.artifacts_ui}} ({{artifact.flag_review}} per Section 4){{/if}}, zero `## Open Investigations` remaining, every settled contract, caller/downstream effect audit, retirement entry, and `#L<start>-L<end>` manifest backed by prior {{tool.read_file}} inspection, no settled section contains an unresolved alternative whose choices are not contract-equivalent, and contains the users-and-jobs list, the scenario table, the invariant table, the `Canonical Knowledge Rulings` section before the first milestone, `Read-Only External Definitions` (when read-only external dependencies exist), `Retirement Inventory` (when pre-change forms or obsolete tests are touched, meeting Section 1's rules), every milestone (meeting Section 3's Completion Criterion), the Verification Matrix (`Baseline Checks`, `Audit Budget`{{#if cap.subagents}}, and the verbatim `Subagent Spawn Directive`{{/if}}), and every requirement imposed by loaded domain references; and, when finalizing for user approval, every unblocked avoidable defect or suboptimal choice exposed by established context during pre-handoff evaluation is resolved in `<task>-implementation-plan.md` before handoff and the chat handoff reply delivers all three sections in order—approval reasons, alternative decisions/challenges (each carrying one of the three optimality verdicts grounded in its verified context, missing context, or blocking constraint), and excluded expectations placed last—constructed strictly from those individual pre-handoff evaluations.
{{#if cap.compaction_hooks}}

---

## 5. Compaction Checkpointing & Monotonic Resume

- **Pre-Compaction Draft Checkpoint:** **When** a context-budget warning or 1-step tool deferral arrives while any completion criterion above remains unmet, persist current planning state in that step to the active plan file in `{{paths.artifact_dir}}` ({{tool.write_file}} on first checkpoint, {{tool.edit_file}} on subsequent checkpoints){{#if cap.artifacts_ui}} with {{artifact.metadata_name}} setting {{artifact.flag_user_facing_draft}}{{/if}}, appending or updating `## Open Investigations` for all unfinished discovery, and on the very next step continue dispatching the remaining needed {{tool.read_file}} and `rg` calls until every plan unit is either settled in the plan body or paired with an `O-xx` record. Once every plan unit is settled and `## Open Investigations` is empty, finalize the active plan file by deleting `## Open Investigations` and every `[OPEN: O-xx]` placeholder{{#if cap.artifacts_ui}} and setting {{artifact.flag_review}} per Section 4{{/if}}. Facts observed in current context that are not in the plan body belong either as settled content in the plan body or in an added or updated `O-xx` record; never preserve them as source excerpts or notes outside the plan.
- **Settlement & Open-Investigation Partition:** **When** writing or updating the active plan file in `{{paths.artifact_dir}}`, ground every entry in code slices inspected with {{tool.read_file}}:
  - **Each independent plan unit in scope:** Every independent unit in the plan—a plan-level section, an individual `Canonical Knowledge Rulings` entry, a milestone's Tier 1 block, its `Seam Derivation`, its `Internal Module Architecture`, its `Literal Contracts`, an individual entry in its `Test Matrix`, or an individual line in `Caller & Downstream Effect Audit` or `File Manifest`—depends solely on the upstream decisions and {{tool.read_file}} slices that determine its own assertions (`Seam Derivation` and `Literal Contracts` depend on the boundary's implementation and external production boundary callers, whereas test files and pass-through callers govern only their own lines). **When** updating or checkpointing the active plan file, evaluate every unit in scope individually while holding the rest fixed: whenever all upstream decisions and source slices a unit depends on are present in current context or settled in the plan body and the unit's content can be stated literally, write that unit literally into its place in the plan body; whenever the unit's missing content depends on a source slice or user decision not present there, mark that missing part `[OPEN: O-xx]` inline inside a started milestone (or omit an unstarted unit from settled sections) and add the matching `O-xx` record with its remaining {{tool.read_file}}/`rg` targets to `## Open Investigations`.
  - **`## Open Investigations` content:** A unit whose upstream decisions and source slices are present in current context or settled in the plan body and whose content can be stated literally goes into the plan body; every other unit exists only as `[OPEN: O-xx]` plus its `O-xx` record. An `O-xx` record contains only its blocked plan unit, the exact missing question, one or more `Read on resume` targets, and the observable condition that resolves it. Each source target executes from the source without memory of the prior conversation: a file path, a line range when known, or a search pattern when the relevant span is unknown, with the symbol or search pattern included when a line range could move; an explicit user-question step is valid when the missing input is a user decision. Each target names a source location the agent's current knowledge identifies as relevant to that record's `Question` and needing to be read or re-read from source, covering every source target currently known to be relevant to that question; no target is a slice already settled in the plan body. The targets for one `O-xx` fit within one bounded resume batch; when the listed targets do not fit within one bounded resume batch, split the blocked plan unit into independent plan units before checkpointing. The record never stores source text, prose summaries, or a claim that a slice was already inspected, and nothing in the plan prevents reading a target again. When an `O-xx` is resolved, write the settled content with citations into the plan body and delete both its placeholder and its record. New source evidence that contradicts an existing settled unit reopens that unit as a new `O-xx`; when a read only narrows a question, update that `O-xx` record rather than storing partial facts as settled content.
  - *Anchor (partial milestone + `## Open Investigations` shape):*
    ```markdown
    - **Seam Assumptions:** `[OPEN: O-02]` — see `## Open Investigations`.

    ## Open Investigations
    - `O-02` — **Unit:** Milestone 1 / Seam Assumptions / `parse rejects empty input`
      - **Question:** does `parse()` reject empty or whitespace input, and which error does it raise?
      - **Read on resume:** `[parser.py](file:///src/parser.py#L12-L48)` — inspect `parse` and its input check; `rg "parse\(" [runner.py](file:///src/runner.py)` — find callers relying on that behavior
      - **Resolved when:** source shows the rejection condition and error, and the settled assumption names the affected callers.
    ```
  - *Checkpoint Completion Criterion:* Every plan unit is either settled in the plan body with its citations or appears as one `[OPEN: O-xx]` paired with one matching `O-xx` record containing non-empty `Unit`, `Question`, `Read on resume`, and `Resolved when`; every `Read on resume` is an executable source address or an explicit user-question step; no record stores source text, prose summary, or inspected status; each record resolves within one bounded resume batch; and no record remains for a settled unit.
{{#if cap.compaction_protocol_in_rules}}
- **Compaction `<summary>` Rules:** **When** the harness prompts for a compaction `<summary>` while `boundary-plan` governs the work, list this `SKILL.md` path (plus any active domain `references/*.md`) in `<active-skills>` and the active plan file path in `{{paths.artifact_dir}}` in `<active-guides>` without restating their contents; put one bounded batch of `O-xx` IDs with their `Read on resume` targets currently recorded in `## Open Investigations` as the Section 3 next step, list each inspected source slice the remaining work relies on as one `path:start-end` line inside `<important-context>`, and in Section 3 record only decisions or source deltas present in current context and not yet in the plan body; never copy source slices, inspected summaries, or claims that a slice was already read, and treat facts in the summary as unverified until read from their source or from an `<important-context>` slice covering that source.
{{/if}}
- **Post-Compaction Resume Rules:** **When** resuming `boundary-plan` after context compaction, remain in planning mode rather than executing code: {{#if cap.compaction_auto_context}}use the injected skill, plan, and reference files and `<important-context>` slices{{else}}read this `SKILL.md` (and any active domain `references/*.md`), the active plan file in `{{paths.artifact_dir}}`, and the `<important-context>` slices in a single batch{{/if}}. Fold any pending deltas recorded in `<summary>` Section 3 into the active plan file via {{tool.edit_file}} on the first step after reading the draft (concurrently with reads whose `O-xx` records are in the active plan file, or finalizing immediately if no `O-xx` records remain). Execute each unresolved `O-xx` record's `Read on resume` fresh from the source, treating a loaded `<important-context>` slice as the fresh source read for a target it covers; treat the settled plan body as closed evidence unless a new source read contradicts it, and when contradicted reopen the affected unit as an `O-xx`. Resolve or update each `O-xx` immediately from the fresh read—write settled content with citations into the plan body and delete the placeholder and record, or update the record if the question narrowed—and never treat summary prose or prior inspected notes as source evidence. Stop only when `## Open Investigations`, every `[OPEN: O-xx]`, and the finalization criteria are empty or met.
{{/if}}
