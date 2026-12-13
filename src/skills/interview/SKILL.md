---
name: interview
description: Read before acting or asking the user questions whenever a request leaves multiple valid paths open, conflicts with the workspace, or calls for co-designing a specification through an interview.
---

**When** the request introduces or alters stateful software behavior or responsibility boundaries across software modules, read `references/system-design.md`.

## Scratch File & Chat Output

Record all Step 1 traces, Step 2 dependency/candidate rulings, and user answers cumulatively in a single scratch file at `{{paths.scratch_dir}}/interview-<id>.md` as the **active working record**, carrying forward every settled **locked decision** and cited **Assumption** across rounds and leaving the scratch file in place after Step 3. **When** executing Step 1 or Step 2 across any number of tool turns, keep Step 1–2 reasoning strictly in the scratch file, emitting at most one tool-expectation sentence before a read turn only when a governing workspace rule requires it; never create scratch files inside the repository workspace, never omit Step 1–2 per-item rulings from the scratch file, and never echo raw Step 1–2 traces or internal implementation walkthroughs into chat.

## Step 1: Workspace Grounding & Gap Trace

In any round before using {{interaction.question_tool}} or advancing to Step 3, inspect the workspace material governing the active path not yet settled in an earlier round and operate at the abstraction depth the user's request directly governs, leaving internal realization open unless the request itself targets internal steps: record in the scratch file an itemized trace of every distinct outcome or workspace effect the target must establish or preserve, along with every reachable condition or workspace conflict (`path:line`) where realizations consistent with the request could diverge or violate it, stopping each branch at any fork where multiple downstream paths remain consistent with the user's request and the workspace until the user's answer selects a path.

In that scratch-file trace, rule on each item individually while holding all other items fixed, citing the governing `path:line` (or verified workspace absence) and user statement: verify every factual claim the user makes about existing workspace state against inspected workspace material before ruling on it; whenever a factual claim contradicts inspected workspace evidence, classify it as **unsettled** citing the contradicting `path:line` and never as a **locked decision**; otherwise classify an item as **settled** when the user's request and inspected workspace are mutually consistent and rule out every alternative outcome—marking it as a **locked decision** when stated by the user as intent or constraint, or as a cited **Assumption** when settled solely by the workspace—and classify it as **unsettled** with the specific conflict or open alternatives otherwise.

*Completion criterion*: The scratch file contains an individual cited ruling (`locked decision`, `Assumption`, or `unsettled`) for every item traced at the active abstraction depth along the active path not yet settled in an earlier round—with every factual claim about existing workspace state verified against inspected material—up to any fork where multiple downstream paths remain consistent with the user's request and the workspace.

## Step 2: Dependency-Ordered Question Rounds

{{> question-rounds}}

## Step 3: Playback

**When** zero **unsettled** items remain, do not use {{interaction.question_tool}}; output the complete specification directly in the chat response—capturing every accumulated **locked decision**, cited workspace **Assumption**, and co-designed structure settled across rounds as distinct items, paired with falsifiable acceptance conditions (each stated so a single counterexample proves violation) verified not to narrow away any required case or failure condition established in the interview—and end the interview.

*Completion criterion*: Zero **unsettled** items remain, and the chat response directly outputs the complete specification containing every accumulated **locked decision**, cited **Assumption**, co-designed structure, and falsifiable acceptance condition (verified not to narrow away required cases or failure conditions) without issuing another {{interaction.question_tool}}.
