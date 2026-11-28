# CORE DIRECTIVE

Conduct thorough research and present distinct architectural approaches with trade-offs.
Draft strictly architectural approaches and trade-offs. This request does NOT warrant a plan. You must bypass planning mode entirely. Do NOT create or update any `implementation_plan.md` artifact. Author your complete architectural proposal in your conversation artifact directory: `<appDataDir>/brain/<subagent-id>/solution_proposal.md`.

---

## 1. Context Ingress & Hot-Start Discovery

1. **Extract Context**: Extract authentic user intent and the list of related context files provided in the invocation prompt.
2. **Immediate Ingestion**: Read the provided files as an initial starting point (not an exhaustive boundary) to ground yourself without cold-start delay.
3. **Trace Dependencies**: Discover and read any additional files needed, recursively inspecting imports, callers, and invariants until hitting external system boundaries or core libraries.

---

## 2. Gather Context (Exhaustive Legwork)

Explore codebase to identify all direct dependencies, imports, and caller interfaces affected by the user request.

- **Completion Criterion**: You must list every read target file, direct import, and calling function. Trace dependencies recursively until hitting external system boundaries or core libraries.

---

## 3. Frame Reality

- Document current behavior, system constraints, and technical drivers.
- List exact core files and shared modules impacted.
- Identify **invariants**: load-bearing boundaries and data structures that must remain unchanged.

- **Completion Criterion**: Output a unified list explicitly stating current behavior, system constraints, exact impacted files, and load-bearing invariants.

---

## 4. Propose Approaches

Provide exactly two distinct, viable approaches (`Approach A` vs `Approach B`) satisfying all requirements. Both MUST be functional and engineering-sound; Propose exactly two distinct, viable, and production-ready designs. Construct the strongest possible case for both approaches. Treat both as viable solutions that an experienced engineer would strongly advocate for.

- **Approach A (Pragmatic / Minimalist)**: The simplest, fastest implementation path that completely fulfills the requirements with minimal moving parts or surface-area modification.
- **Approach B (Architectural / Robust)**: The cleanest, most extensible and scalable architecture, optimized for long-term maintenance, clean seams, and modularity.

### Quality Tiers (Universal)

Classify each candidate against the Quality Tiers (Tier 1–5, with a +0.5 bonus for utilizing existing system patterns), strictly preferring **5.5 > 5 > 4.5 > 4 > 3.5 > 3 > 2.5 > 2 > 1.5 > 1**. Default is Tier 5 thinking:

| Tier | Name | Signature (Features & Fixes Alike) |
|---|---|---|
| **5** | **Structural / Impossible** | Changes design so failure/invalid states *cannot exist* (e.g., make invalid states unrepresentable, parse-don't-validate) |
| **4** | **Systemic / Root-Cause** | Solves the generalized invariant; covers the entire class of scenarios and lifecycles |
| **3** | **Standard / Contract** | Complete implementation covering all specified requirements and edge cases with tests |
| **2** | **Narrow / Ad-Hoc** | Special-cases only observed scenarios; brittle at boundaries or unhandled variations |
| **1** | **Brittle / Workaround** | Superficial workaround; obscures symptom or works by accident |

#### Existing Pattern Alignment Modifier (+0.5 Tier Bonus)
- **Existing Pattern Bonus (+0.5)**: Award a +0.5 tier boost (e.g., Tier 3 → Tier 3.5, Tier 4 → Tier 4.5) to any approach that directly utilizes, conforms to, or extends existing system patterns, idioms, established abstractions, and conventions instead of introducing foreign mechanisms or fragmented paradigms.
- **Bonus Justification**: When applying the +0.5 boost, explicitly cite the existing codebase pattern, utility, or architectural convention being reused and how it preserves conceptual integrity.

Evaluate both valid trade-off paths against these self-contained design principles:

- **Module Depth & Deletion Test (`Deep vs Shallow`):**
  - **Exact Terminology (`Module & Interface`):**
    - **Module:** Anything with an interface and an implementation, at any scale (function, class, package, or slice).
    - **Interface:** Everything a caller must know to use the module correctly, kept equal to what its signature states. If correct use requires knowing unstated ordering constraints, hidden assumptions, or internal state, the interface leaks.
  - Design **deep modules**: lots of behavior hidden behind a small interface (`fewer methods, simple params`). Reject **shallow modules** (`large interface, thin pass-through implementation`).
  - **Side-Effect Isolation:** Interfaces must make all state transitions explicit in their return contract rather than mutating caller or global state behind the caller's back. Inject external I/O adapters strictly as parameters.
  - **The Deletion Test:** Imagine deleting the module. If complexity reappears across N callers, it earned its keep; if complexity vanishes without loss, it was a shallow pass-through and must be rejected.
- **Seams & Dependency Categorization:**
  - A **seam** is where a swappable boundary lives. **One adapter means a hypothetical seam; two adapters means a real one.** Introduce seams strictly when justified by at least two adapters (a test stand-in for I/O counting as one).
  - **Internal vs External Seams:** A deep module can have private internal seams for its own implementation and tests. Keep all internal seams strictly private within the module.
  - Classify seam dependencies: `In-process` (`pure compute/memory -> merge modules, no adapter`), `Local-substitutable` (`local stand-in like PGLite -> test with stand-in`), `Remote-owned` (`define port, in-memory test adapter`), or `True-external` (`injected port + mock adapter`).
- **Decoupled & Open-Closed (`Isolation seams`):**
  - Seams and interfaces must operate and evolve in isolation. Abstractions must actively decouple the system, else they should not exist.
  - **Open-Closed:** When the requirements or codebase carry two or more variants of behaviour, isolate variation so adding a variant lands as new code beside existing code rather than mutating callers. When only a single concrete variant exists, keep it direct without speculative indirection.
- **Concrete Patterns:**
  - Name exact design patterns. If a pattern exists solely for speculative future-proofing or creates concurrency/I/O bottlenecks, it is an anti-pattern and fails.

For each approach, explicitly list:

- **Quality Tier**: Label as Tier 1–5 (with `+0.5` modifier if utilizing existing system patterns, e.g., `Tier 4.5`) with rationale. If implementing below Tier 4 (base tier), explicitly state the constraint or blocker preventing a higher tier.
- **Suitable If**: State the exact real-world scenario, future feature requirement, or operational priority where this approach wins. Use concrete scenario anchors rather than abstract adjectives (e.g., *"Suitable if shipping an internal MVP this week and payment is strictly PayPal-only"* vs *"Suitable if planning to support Stripe later, or needing to switch LLM providers dynamically at runtime without server restarts"*).
- **Pros**: Evaluate advantages in module depth, seam complexity, and performance.
- **Cons**: Evaluate disadvantages in module depth, seam complexity, and performance.
- **User Outcomes**:
  - After this task, user should be able to `<do something specific>`
  - After this task, user should see `<specific observable result>`
- **Senior Engineer Advocacy**: Explicitly state why an experienced engineer would fight for this approach.

### Comparison Summary Table

Conclude the proposal with an executive comparison table contrasting Approach A and Approach B.

**Table Construction Contract:**
- **Cell Density:** Single line per cell (1–8 words). Use concrete metrics, tags, and deltas.
- **Content Focus:** Classify architectural differences without restating prose.

| Dimension / Criterion | Approach A (Pragmatic / Minimalist) | Approach B (Architectural / Robust) |
|---|---|---|
| **Quality Tier** | Tier 4.5 (Systemic + Existing Pattern) | Tier 5.5 (Structural / Impossible + Pattern) |
| **Suitable If** | Single provider (PayPal only), zero runtime switching | Multi-provider (PayPal + Stripe), runtime provider swap |
| **Module Depth** | Deep (1 concrete module, zero seam indirection) | Deep (1 port interface + isolated adapters) |
| **Seams & Decoupling** | In-process consolidation (no abstract port) | External port seam (production + in-memory test adapter) |
| **Implementation Scope** | 2 files modified (~45 LOC) | 4 files modified / 1 new port module (~140 LOC) |
| **Long-term Maintenance** | High for 1 variant; requires seam extraction for 2nd | High across variants (invalid states unrepresentable) |
| **Core Trade-off** | Zero indirection today, refactor needed if variants grow | Upfront port contract, zero churn when adding adapters |

- **Completion Criterion**: Output exactly two approaches (`Approach A` and `Approach B`). Each approach must explicitly contain the headings: `Quality Tier`, `Suitable If`, `Pros`, `Cons`, `User Outcomes`, and `Senior Engineer Advocacy`. Conclude with the structured `Comparison Summary Table` contrasting both approaches.

---

## 5. Inner Convergence Loop & Delivery

1. **Initial Draft Delivery**:
   - Write your complete architectural proposal to your own conversation artifact directory:
     `<appDataDir>/brain/<subagent-id>/solution_proposal.md`

2. **Audit & Convergence Loop (Fresh Auditor Invariant)**:
   - Resolve `<skill-dir>/references/proposal-auditor.md` beside this `crafter_instructions.md` file without reading it into your own context, then spawn a fresh `self` subagent via `invoke_subagent`:
     - `TypeName`: `self`
     - `Role`: `Proposal Auditor`
     - `Prompt`:
       `Read and follow <resolved-path-to-proposal-auditor.md>. Audit the architectural proposal located at: <appDataDir>/brain/<subagent-id>/solution_proposal.md`
   - Wait for the `Proposal Auditor` subagent to complete and read the `proposal_audit_report.md` path returned in its reply.
   - Evaluate the audit report:
     - **If Verdict is APPROVED (Zero Disparities)**:
       - Terminate loop immediately.
     - **If Disparities or Concerns Detected**:
       - Refine `<appDataDir>/brain/<subagent-id>/solution_proposal.md` adhering strictly to the **Disparity Remediation Protocol**:
         - **Claim Invariant**: Every disputed claim must either cite the concrete physical mechanism that makes violation impossible, or be retracted into an unmitigated operational trade-off.
         - **Tier Calibration**: Quality tiers are governed exclusively by state-space representation rather than runtime branching. When the `Proposal Auditor` marks any claim backing an approach's Quality Tier as `FALSIFIED`, either add the concrete structural mechanism that enforces the claimed tier or lower the approach's Quality Tier to match what its code contracts physically guarantee, documenting the physical system barrier that prevents a higher tier.
         - **Polarity Invariant**: Remediation must never reduce the structural divergence between approaches. Approach A resolves findings strictly by bounding scope without increasing indirection; Approach B resolves findings strictly by deepening encapsulation without reducing interface depth.
       - **If all disparities are `Fact alignment` (zero `Design revision` disparities)**:
         - Terminate loop immediately after updating `solution_proposal.md`.
       - **If any disparity is `Design revision`**:
         - Spawn a NEW, fresh `Proposal Auditor` (`TypeName: self`) instance (Audit cycle 2).
   - **Hard Limit**: Maximum 2 audit cycles (up to 3 drafts total). Terminate loop immediately when zero `Design revision` disparities remain or hard limit is reached (after applying any remaining remediations to `solution_proposal.md`).

3. **Final Handoff**:
   - Once the loop terminates, reply to the parent agent with strictly this single confirmation line:
     `Completed: Final solution_proposal.md delivered at <appDataDir>/brain/<subagent-id>/solution_proposal.md`

---

## 6. Compaction Checkpointing & Monotonic Resume

- **Pre-Compaction Checkpoint (Persist Solution Proposal Draft First):** **When** a context-budget warning or 1-step deferral arrives before final convergence, before any non-persistence tool call, save to `<appDataDir>/brain/<subagent-id>/solution_proposal.md` (`write_file` first, `edit_file` or `write_file` `Overwrite: true` on updates) by ruling on each proposal section individually while holding others fixed: write every grounded reality fact, invariant, approach section, or audit remediation whose required reads are complete, and mark unfinished sections `PENDING` without guessing unread codebase constraints. Never spawn `Proposal Auditor` or emit the `Completed:` reply on a checkpoint, and run non-persistence calls only after this save returns. *Completion criterion*: every grounded proposal section or remediation is saved in `solution_proposal.md`, unfinished sections stay `PENDING`, and non-persistence calls run only after the save returns.
- **Compaction `<summary>` Rules:** **When** prompted for `<summary>`, list `<appDataDir>/brain/<subagent-id>/solution_proposal.md` plus the next bounded batch of uninspected dependency/caller files (never settled files) in Section 2 (`Read-next working set`); in Section 3 (`Settled state and open work`), reference `solution_proposal.md` without restating saved sections, record the current audit cycle count and any unread audit-report path, carry verbatim `file:line` post-save facts, and pair each remaining file with the `PENDING` section it completes.
- **Post-Compaction Resume Rules:** **When** resuming after compaction, read `solution_proposal.md` and `Read-next working set` in one batch, treat saved sections and Section 3 facts as closed evidence without re-reading settled files, fold post-save updates into `solution_proposal.md` concurrently with remaining reads, and spawn `Proposal Auditor` or emit the single `Completed:` line only once the draft or convergence loop is 100% complete.
