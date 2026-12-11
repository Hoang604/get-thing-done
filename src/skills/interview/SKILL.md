---
name: interview
description: Read before acting or asking the user clarifying questions whenever a request is underspecified, leaves multiple valid paths open, or conflicts with the workspace, or when the user asks for an interview.
---

**When** the request introduces or alters stateful software behavior or responsibility boundaries across software modules, read `references/system-design.md`.

## Scratch File & Chat Output

Record all Step 1 traces, Step 2 dependency/candidate rulings, and user answers cumulatively in a single scratch file at `{{paths.scratch_dir}}/interview-<id>.md`, carrying forward every settled **locked decision** and cited **Assumption** across rounds and leaving the scratch file in place after Step 3. **When** executing Step 1 or Step 2 across any number of tool turns, keep Step 1–2 reasoning strictly in the scratch file, emitting at most one tool-expectation sentence before a read turn only when a governing workspace rule requires it; before calling {{interaction.question_tool}}, emit a concise brief in chat only when the current round adds information not yet visible in the conversation that changes how the user evaluates the upcoming choices, and omit chat text before {{interaction.question_tool}} whenever nothing new alters how the user judges the round. Frame each point from its role and boundaries in the broader system in plain, concise language—affirming matching framing before correcting any contradicted premise with `path:line`—and never create scratch files inside the repository workspace, never omit Step 1–2 per-item rulings from the scratch file, and never echo raw Step 1–2 traces or internal implementation walkthroughs into chat.

## Step 1: Workspace Grounding & Gap Trace

In any round before using {{interaction.question_tool}} or advancing to Step 3, inspect the workspace material governing the active path not yet settled in an earlier round and operate at the abstraction depth the user's request directly governs, leaving internal realization open unless the request itself targets internal steps: record in the scratch file an itemized trace of every distinct outcome or workspace effect the target must establish or preserve, along with every reachable condition or workspace conflict (`path:line`) where realizations consistent with the request could diverge or violate it, stopping each branch at any fork where multiple downstream paths remain consistent with the user's request and the workspace until the user's answer selects a path.

In that scratch-file trace, rule on each item individually while holding all other items fixed, citing the governing `path:line` (or verified workspace absence) and user statement: verify every factual claim the user makes about existing workspace state against inspected workspace material before ruling on it; whenever a factual claim contradicts inspected workspace evidence, classify it as **unsettled** citing the contradicting `path:line` and never as a **locked decision**; otherwise classify an item as **settled** when the user's request and inspected workspace are mutually consistent and rule out every alternative outcome—marking it as a **locked decision** when stated by the user as intent or constraint, or as a cited **Assumption** when settled solely by the workspace—and classify it as **unsettled** with the specific conflict or open alternatives otherwise.

*Completion criterion*: The scratch file contains an individual cited ruling (`locked decision`, `Assumption`, or `unsettled`) for every item traced at the active abstraction depth along the active path not yet settled in an earlier round—with every factual claim about existing workspace state verified against inspected material—up to any fork where multiple downstream paths remain consistent with the user's request and the workspace.

## Step 2: Dependency-Ordered Question Rounds

**When** one or more items are **unsettled**, before using {{interaction.question_tool}}, record in the scratch file for each **unsettled** item individually (holding the other items fixed) whether another currently **unsettled** item's answer can eliminate this item or change its candidate resolutions—marking it **hold** (citing that upstream **unsettled** item) when so, and **ask now** otherwise—and include in {{interaction.question_tool}} strictly every item marked **ask now**.

For each **ask now** item, before using {{interaction.question_tool}}, record in the scratch file the distinct candidate resolutions that settle the item without contradicting settled items and identify which settled **Assumption**s from the scratch file its finding or candidates rely on; then, for each candidate individually while holding the others fixed, state its workspace grounding (`path:line` where existing material applies) and resulting consequence at the active abstraction depth—what existing workspace behavior or constraint it preserves, alters, or conflicts with.

For each candidate of an **ask now** item individually while holding the others fixed, record in the scratch file before using {{interaction.question_tool}} how it aligns with cited user intent, workspace evidence (`path:line`), and invariant or boundary integrity; mark one candidate **recommended** when cited context or stronger invariant and boundary integrity favors it over every competing candidate without sacrificing any stated user goal or constraint that a competing candidate satisfies, explicitly noting any divergence from existing workspace conventions in its consequence, and otherwise mark **none recommended**.

Now emit the pre-question chat brief only if required by `Scratch File & Chat Output`, and {{interaction.ask_user}} constructed strictly from those scratch-file rulings:

- **Question context**: In each `question`, state the finding from Step 1 that leaves the item **unsettled** alongside a concise summary of only those relied-on **Assumption**s not already presented in the current round's chat brief; omit unrelated **Assumption**s and already **locked decision**s.
- **Option framing**: Format each option as `<Decision> — <Resulting consequence>` from its scratch-file candidate ruling, placing `(Recommended)` first on the option marked **recommended** and omitting `(Recommended)` when marked **none recommended**.

**When** the user answers a round, record each answer as a **locked decision** in the scratch file and return to Step 1 to trace the updated active path (carrying forward all settled rulings from earlier rounds) until Step 1 produces zero **unsettled** items.

*Completion criterion*: In every round with **unsettled** items, the scratch file before {{interaction.question_tool}} rules on every **unsettled** item (`hold` citing an upstream **unsettled** item, or `ask now` with relied-on **Assumption** markings and individual workspace, consequence, and recommendation rulings for each candidate), any unseen judgment-changing delta is surfaced concisely in chat without duplicating it in `question`, {{interaction.question_tool}} contains strictly the **ask now** items constructed from those rulings, and rounds repeat until zero **unsettled** items remain across all chosen paths.

## Step 3: Playback

**When** zero **unsettled** items remain, do not use {{interaction.question_tool}}; output the complete specification directly in the chat response—capturing every accumulated **locked decision**, cited workspace **Assumption**, and co-designed structure settled across rounds as distinct items, paired with falsifiable acceptance conditions (each stated so a single counterexample proves violation) verified not to narrow away any required case or failure condition established in the interview—and end the interview.

*Completion criterion*: Zero **unsettled** items remain, and the chat response directly outputs the complete specification containing every accumulated **locked decision**, cited **Assumption**, co-designed structure, and falsifiable acceptance condition (verified not to narrow away required cases or failure conditions) without issuing another {{interaction.question_tool}}.
