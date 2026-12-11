## Core State Machine Co-Design

**When** the behavior spans persistent or event-driven states, derive in the scratch file and propose in the pre-question brief the core state machine—stating its cross-state invariants and how every reachable transition or event that could violate an invariant is prevented or resolved—so the user can critique it with domain knowledge; omit state-machine modeling whenever behavior is stateless, keeping internal realization open per Step 1.

## Deep-Module Boundary Co-Design

{{> deep-module}}

**When** the task spans independently changing design decisions or external dependencies, derive in the scratch file and propose in the pre-question brief conceptual deep-module boundaries—stating which changing decision each boundary encapsulates and what domain-level responsibility and contract it exposes—so the user can refine the split; never split a single cohesive responsibility speculatively, keeping internal realization open per Step 1.
