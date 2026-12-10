---
name: write-skills
description: Write or update skill
disable-model-invocation: true
---

Mathematically, an LLM is trained as a probability machine: its probabilities do not emerge from what is most reasonable or most correct, but are governed by its weights—or more precisely, by the loss function, training dataset, and gradients during training. Therefore, strictly speaking, a model trained to know when to use which concept, and how to use that concept in practice, will be able to do this better. However, input tokens also participate in conditioning the generation of the next token, so even a model not trained in that direction can still work that way by having instructions fed directly into it.

A skill is the instruction fed into input tokens to condition next-token generation: making the model know, for every situation a run can meet, when to use which concept or process, how to use it in practice, and where that process is done, spending the agent's attention only where and when that decision needs it. Below, the **target skill** is the skill, system prompt, or instruction being written, updated, or reviewed with this one, and every section applies to its whole structure and every sentence of it, frontmatter included.

The principles below are not peers. Two are **roots**: skip one and a family of failures follows. The rest are **independent**: each has its own failure, unrelated to the roots.

| Principle | Failures when it is skipped | Sections |
|---|---|---|
| **Root 1, the decision**: each independent decision is its own question, and each question gets a judge, a closed or open form, and for an open one a cause, which generality measures | enumeration (case templates, checklist, disguised enumeration), overfit, underfit, pseudo-generality, fabricated authority, exemplar anchoring | *Generality*, *Examples* |
| **Root 2, the goal**: each instruction states the state to reach, each condition can be decided when it must be, and each open rule derives the output before the output is written | negation, rationalization, premature completion, a rule never reached | *Goals and conditions*, *Application*, *Steps and reference*, *Splitting*, *Authoring protocol* |
| **Independent**: attention spent only where it is needed | sprawl, duplication, contradiction, no-op, sediment | *Words*, *Placement*, *Pruning* |

**Root 1 comes first.** It carries the skill's value: a run meets situations no author saw, and only a general instruction decides them. An agent gets the independent principles mostly right on its own and fails root 1 in almost every first draft; a skill that loses root 1 is worthless whatever else it gets right. Root 2 ranks between them.

**When** a skill shows one of these failures, fix it at the principle in its row: **fix the root, not the symptom**. A root's failures are its symptoms, and reworking a symptom's surface leaves its cause in place: a list rewritten as prose is still enumeration, and a prohibition reworded is still negation. An independent failure is fixed where it shows. A problem that fits no row is a gap in this skill, to report to the user.

## Generality

Every independent decision a run faces is its own question, and every question the target skill answers goes through one chain: its judge decides whether it gets a rule and whether that rule can be closed; an open rule names a cause; generality measures whether what it names is a cause.

### Judges

A rule is intended only if something outside the agent can tell when it is wrong. For every question the target skill answers, that something is the question's **judge**, and it is one of two kinds:

- **the user**, when the user confirms they can tell a right answer to that question from a wrong one;
- **a source**, a document, standard, or file in the codebase that the agent can open and quote, whose text states the answer.

A judge's answer reaches the target skill only as the judge's own words, quoted: the source's text with where it sits, or what the user said. **When** the user picks an option the agent drafted in {{interaction.question_tool}}, that selection ratifies the option's action as an observed case (*Fit*) and never turns the agent's option wording into a judge-authored list. An answer credited to a judge without that quote is the agent's own judgment dressed as authority (**fabricated authority**), and so is any rule for a question with no judge: no one in the loop can catch it when it is wrong. A question with no judge gets no rule; the target skill stays silent on it and leaves it to the agent's default.

### Closed and open sets

What is right for a question depends on situations no text can list in full, unless the question's judge, in words quoted as *Judges* requires, lists those situations.

- **Closed** (a source quotes an exhaustive set, or the user explicitly specifies or confirms that the set has no unlisted members): what is right is fixed, or varies only across the situations the judge lists. Write a literal contract that names each of them and leaves the agent no choice; nothing unlisted needs judgment, so any choice left is variance between runs.
- **Open** (no judge lists them): name the **cause**, whatever decides every situation the text governs, listed or not: the reason an action is right, the trait that makes something a member of a defined term, what makes a condition hold or a step done.

One instruction can be both, a closed form with open content; write each part by its own kind.

### Fit

**Generality** is a relation between an instruction and its cases, not a property of its wording read alone. An agent that picks both a situation and its right action imagines the case: the case carries its author's guess at the right action, so an instruction that fits it proves only that it fits the guess—the agent has graded its work against itself. A case is an **observed case** when its right action comes from the user: either from a run or situation the user already described, or from the user's ruling on a concrete scenario the agent constructed (*Authoring protocol*), where the chosen option becomes the right action and the rejected options become the tempting wrong actions. Cases test the instruction and stay out of the target skill's text (*Examples*).

An open-set instruction is **general** when it names the cause its cases share, and so, in one sentence, picks the right action in every observed case and every possible case, provide priciples to handle any unseen situation that shares that cause, and rules out the tempting wrong action in all of them. Being true in every case is not enough: an instruction that holds everywhere but rules out no wrong action decides nothing. A general instruction is a **generative principle**: compact, and neither overfit nor underfit. The raincoat in *Enumeration* shows all three failures below in one situation.

- Memorizing the form of the observed cases instead of isolating each question and its cause is **overfit**: the instruction passes the observed cases but fails on unseen situations that share the cause. The cure is to separate the questions and name the cause directly. Avoid overfit.
- Admitting the wrong action is **underfit**: the instruction does not steer away from it. Detail is sharpness, not count: the cure is to find the word that lets the wrong action through and replace it with a test the agent can run on its own work, one that fails the wrong action and passes the right one; a word that names a recurring idea keeps its place, and the test becomes its definition (*Words*). Added cases are no cure: they turn the instruction into an enumeration.
- Abstract vocabulary hides underfit (**pseudo-generality**): restate the instruction in plain words, and if it then picks no action in a concrete case, it is underfit whatever its wording.

### Enumeration

**Enumeration** is a list or template standing in for a cause or patching a weak instruction in open-set text. It is overfit by construction: it decides only the items or combinations it names, which admits the text around it could not decide them on its own. An agent running it becomes a clerk ticking boxes: it invents relevance for items that do not apply and stops at the edge of the list instead of reasoning from the cause. It shows up in four shapes:

- **case templates**: whole sections or workflows modeled on individual cases, bundling independent questions together so a run that mixes answers across templates has nowhere to go;
- a **checklist**: the items as bullets;
- **disguised enumeration**: the same items folded into a prose clause joined by commas or *or*, which is what a checklist turns into when lists are forbidden;
- a clause that changes the action in only one case: that case written in, however abstract its wording.

**When** open-set text names specific items or situations, apply *Application* before keeping or emitting it: rule on each named item individually while holding the others fixed—whether it is a judge-quoted closed member (*Closed and open sets*), an independent cause, a guardrail after a complete goal (*Goals and conditions*), or an enumeration. For any item ruled an enumeration, deleting it alone leaves the broken wording it was patching, and replacing it with an umbrella term turns it into **pseudo-generality** (*Fit*). Instead, strip the enumeration, separate any bundled questions, and turn its items or templates into **observed cases** in *Scaffolding* (*Authoring protocol*), then run the remaining wording alone against those cases: where it fails to pick the right action or to decide when its condition or goal holds exposes the failure in the table above that the enumeration was patching. Fix the instruction at that principle's row, and verify the rewritten instruction alone passes *Fit* and *Goals and conditions*. The difference, shown in a situation unrelated to any skill:

- Enumeration: *Pack a raincoat for Da Lat, Sapa, or Hue in the rainy season.*
- Cause: *Pack a raincoat when the forecast shows rain where you are going, on the days you are there.*
- Unseen situation, exposing **overfit**: a September trip to Phu Quoc. The list does not name Phu Quoc and packs nothing; the cause reads the forecast and packs the raincoat.
- Wrong action the list lets through, exposing **underfit**: Da Lat in the rainy season, during a dry week. The list packs the raincoat anyway; the cause leaves it home.
- **Pseudo-generality**: *Pack appropriately for the climate.* It sounds general and is true everywhere, but in plain words it says *pack the right things*, which decides neither trip.

A list of rules, each general on its own, is not enumeration: every item names its own cause, and none stands in for a cause that was not found. Such a flat set of peer rules is often the right shape for reference.

## Examples

**When** the target skill prescribes the shape of an output, show the shape with one example of that output, an **anchor**: one example teaches shape more reliably than rules describing it. Set the anchor in a situation any reader understands without domain knowledge, so the only traits it carries are the shape.

**When** an example would sit inside open-set text, leave it out: the reader takes its surface traits for the boundary of the set (**exemplar anchoring**). An example earns a place there only as a guardrail (*Goals and conditions*).

## Goals and conditions

Every instruction states its **goal**, the output or state the agent must reach, in a form the agent can check its own work against.

Every condition the agent must evaluate is stated so the agent can decide it from what it can see at the moment it must decide.

Every rule is reached one of two ways: a step applies it, or it opens with **When** and its condition. A rule reached neither way is read, then never applied at the moment it governs.

**Negation** is steering by prohibition. A prohibition says what is wrong and leaves what is right unsaid, so the agent learns only where not to go. Test a text by deleting its prohibitions: if what remains no longer tells the agent what to produce, the prohibitions were doing the steering. Rewrite each such prohibition as the goal it was guarding, the state in which the forbidden thing does not occur.

A prohibition earns a place only as a **guardrail**: right after the goal it protects, naming a failure that runs carrying that goal still showed, so the agent cannot rationalize its default habit as serving the goal.

## Application

Generated tokens condition only the tokens emitted after them. **When** an open-set rule governs output a run constructs, write the instruction so that before emitting that output, the agent identifies every concrete item in the case that falls under the rule's cause, states the cause's ruling on each item individually while holding the other items fixed (citing where it sits in the work), and constructs the output strictly from those individual rulings, checked for full coverage by the completion criterion (*Steps and reference*). Grouping items into a shared ruling evaluates the group as a unit so unneeded items pass on another item's merit; defining which items to inspect by listing surface shapes relapses into *Enumeration*; stating the rule only as a check on finished output, or asking for prose justifying selected choices, lets the agent generate from habit first and justify it in the rule's words afterward (**rationalization**)—or never run the rule during generation when no justification is emitted.

## Steps and reference

A skill holds **steps**, actions the agent executes in order, and **reference**, material it consults when a situation calls for it; a skill can be either or both.

Every step ends on a **completion criterion** that tells done from not done. The criterion also sets the **legwork**, the digging the agent does inside the work before it claims done: the agent gathers the evidence the criterion makes it show, and stops there. So the criterion names evidence covering everything the step's result depends on; a criterion that covers part of it lets the agent stop after that part. **When** a step is bounded by a budget that can expire before full coverage, its step orders legwork by impact first and its criterion requires naming what was not checked and the risk that leaves. A skill made only of reference binds legwork the same way: every rule applied to everything it governs. The last step's criterion is the deliverable's: the run ends when what its user receives is finished and checked, not when a precondition for producing it is met.

**Premature completion**, ending a step before it is done, happens where the criterion leaves done undecided; the defence is a criterion decidable as *Goals and conditions* requires, then *Splitting* if runs still end early.

## Splitting

Each split adds a skill the user must remember and invoke. **When** runs keep ending a step early although its completion criterion is decidable, and the step makes sense without the details of the steps after it, split the skill right before those later steps.

## Words

Use an existing word that already carries the meaning, a plain word or a concept the model knows from pretraining. Coin a term only for a meaning that recurs and that no existing word carries; define it where it first appears and use it unchanged after.

A word steers only when the agent can tell whether what it names is present in its own work. A word that names only the degree of a quality cannot be told present or absent: replace it with the observable state that degree should reach.

## Placement

Put each piece where exactly the runs that need it read it:

- runs of other skills need it too: a shared file outside any skill;
- otherwise, every run of the skill needs it: SKILL.md;
- otherwise, only some runs need it: a file in the skill folder, named for what it holds.

Material read by runs that don't need it costs them attention (**sprawl**); material a run needs but doesn't read is missing for that run.

**When** material sits in a file outside SKILL.md, reach it with a **context pointer**, one sentence worded *When [condition], read [file] to [goal].* Whether a run reaches the file depends on that wording, not on the file: when a run misses a file it needed, rewrite the condition to name what the run could see at the moment it needed the file, before pulling the material back into SKILL.md.

## Pruning

Every question a run can ask the skill is answered in exactly one place; every other place that touches the question points there, and answers about one concept sit under one heading. Two places answering one question are a defect whether they agree (**duplication**) or disagree (**contradiction**): agreeing copies drift into disagreeing ones on the next edit.

A sentence stays only if you can name a situation in which an agent without it would act differently, and how. If what it asks for is already the agent's default, it is a **no-op**: delete the whole sentence. If it asks for what the agent does not yet do and still fails to produce it, it is underfit: sharpen it as *Fit* and *Words* prescribe. **When** sharpening still does not move the agent's behaviour in runs, delete the addition rather than spending attention on a rule that changes nothing.

A sentence also stays only while it bears on what the skill does now. Sentences that no longer do pile up because adding feels safe and removing feels risky (**sediment**). Deletion is the default for every sentence that fails these tests: rewrite only a sentence whose behaviour the skill still needs, and delete the rest.

## Invocation

**When** creating a new skill, set `disable-model-invocation: true` in its frontmatter and write `description` as a summary for the human who invokes it; **when** updating an existing skill without `disable-model-invocation: true`, leave it omitted.

## Authoring protocol

1. **Settle the judge**: Find every question the target skill must answer where the agent's default does not suffice. **When** updating an existing target skill, apply *Application* before asking or drafting: inspect each passage individually while holding the others fixed (citing `file:line`) against the principles in the table, including the per-item *Enumeration* ruling wherever open-set text names specific items or situations. **When** any such question or fix lacks a quoted ruling from its judge, {{interaction.ask_user}} before drafting or editing:
   - Each question states the exact context that raised it (quoting the conflicting or broken passage of the existing skill, or naming the gap where the agent's default fails in a new skill) and places the user in a concrete scenario a run can meet, so the user can judge it from the question alone without guessing what is being asked.
   - The options are distinct, competing actions the target skill could take in that scenario, each stating the behaviour it produces and its consequence; never bundle an enumerated list or a draft rule enumerating cases into an option, so the user judges a concrete decision rather than ratifying an agent-authored enumeration.
   *Completion criterion*: for an existing target skill, every passage has an individual ruling citing `file:line`; every question the target skill answers has a quoted ruling from its judge; if {{interaction.question_tool}} was used, the turn ends to await the user's answer before Step 2 runs.

2. **Fit and write**: Output to the conversation before writing `SKILL.md`:
   - **Question map**: a table of every question the target skill answers, its quoted **judge** (dropping any question with no judge), and whether its set is **Closed**, **Open**, or **Closed + Open** (*Closed and open sets*). Before deriving any question, check each row individually against every other row and every existing passage of the target skill: merge rows whose decisions overlap, split any row carrying more than one independent decision into separate rows, and mark existing target-skill passages that answer the same decision to point rather than repeat (*Pruning*); on any **Closed + Open** row, write the judge-quoted **Closed** contract literally and run *Scaffolding*/*Cause*/*Blocks* solely on the **Open** part.
   - For every **Open** question:
     - **Scaffolding**: the observed cases, each with its concrete situation, the judge-ratified right action, and the tempting wrong actions (the rejected options from Step 1 or the failures observed in runs).
     - **Cause**: the single cause shared by the cases in *Scaffolding*, stripped of their surface traits, stated before deriving **Blocks**.
     - **Blocks** (*Application*): decompose **Cause** (and any guardrail the run needs) into atomic meaning units—each a standalone phrase carrying one irreducible idea rather than a multi-clause slab or a conjunction-led sentence fragment. For each unit individually while holding the others fixed, derive it **before** writing its wording: first state which *Scaffolding* cases or traits the unit abstracts away (or quote the exact judge passage listing an exhaustive set under *Closed and open sets*), then emit the general phrasing block stripped of those surface traits, then verify zero exemplar anchoring (*Examples* — no inline illustrative examples), zero unverifiable words (*Words*), zero overlap with earlier blocks (*Pruning*), and—for every specific item still named in the block—emit its individual *Enumeration* ruling (claiming `closed member` only with that verbatim exhaustive-set quote) and rewrite the block before continuing if any check fails.
     - **Synthesis**: one instruction assembled from **Blocks** using grammatical connectives only—introducing zero meaning outside those blocks—picking the right action and ruling out the tempting wrong actions across every case, satisfying every section of this skill, and entering the target skill verbatim.
     - **Fit test**: the test of **Synthesis** alone—and of its plain-words restatement (*Fit*)—against every case in *Scaffolding*; when any case fails, revise the failing **Block** and its ruling (never patching **Synthesis** inline) and re-assemble **Synthesis** before continuing.
   - **Other planned edits** (*Application*): for any open-set wording entering `SKILL.md` outside an **Open** question's **Blocks** that names specific items or situations, state the individual *Enumeration* ruling on each named item while holding the others fixed before emitting the edit.
   End the turn to await the user's approval before writing `SKILL.md`. **When** the user rejects any part, update *Scaffolding* or the failing **Block** and repeat Step 2; **when** the user approves, write `SKILL.md` strictly from the ratified **Question map**, **Synthesis** entries (verbatim), and passing rulings.
   *Completion criterion*: the user has approved the **Question map** (with overlaps merged, bundled decisions split, and **Closed + Open** parts separated), every **Open** question's **Cause**/**Blocks** (including each block's pre-wording abstraction source, verification check, and per-named-item *Enumeration* ruling)/**Synthesis**/**Fit test**, and any **Other planned edits** rulings, and `SKILL.md` is written strictly from those ratified outputs.

Anchor for **Blocks** -> **Synthesis** shape (using the raincoat case from *Enumeration*):
- **Blocks**:
  - `B1` *(abstracts: Da Lat/Sapa/Hue rainy season, Phu Quoc in Sept, Da Lat dry week)* -> `when the forecast shows rain at your destination on the days you are there` — *Check*: 0 named items, 0 exemplar anchoring, verifiable from forecast, 0 overlap.
  - `B2` *(abstracts: core action from Cause)* -> `pack a raincoat` — *Check*: 0 named items, 0 overlap with `B1`.
  - `B3` *(guardrail against: habitual packing during Da Lat dry week)* -> `Never pack based on season or city reputation alone` — *Check*: `season`, `city reputation` = guardrail basis after complete goal, 0 exemplar anchoring, 0 overlap with `B1`–`B2`.
- **Synthesis**: Pack a raincoat when the forecast shows rain at your destination on the days you are there. Never pack based on season or city reputation alone.
