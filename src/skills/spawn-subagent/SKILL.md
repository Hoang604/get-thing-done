---
name: spawn-subagent
description: Delegate work to a fresh subagent through a cold-read prompt that resolves references by disk path or inline content and leaves the user's request intact
disable-model-invocation: true
requires-capabilities: [subagents]
---

## 1. Frame the Prompt

Write the task body from the user's message so an engineer holding only the prompt can complete the work without asking anything back, dropping orchestration words about delegating. For every **reference** — a pointer to a specific item the conversation already pinned down — determine individually whether the subagent can read that exact item directly on disk from its workspace and sandbox: when it can, replace the reference in place with only its absolute path (plus the narrowed line range or section, if any, without copying or summarizing its contents); otherwise, replace it in place with the item's full content and origin. Carry over every **category** — a set whose members the work must find or act on — in the user's own words with where its members live, without listing members you found yourself (listing members you found claims completeness and makes the subagent stop at the list's edge; **when** the user named the members, their list is the category and enters verbatim). **When** and only when the user explicitly requests out-of-bounds areas or forbidden mutations, include an `### Out of Bounds` section stating those exact restrictions; otherwise omit `### Out of Bounds`. Check the drafted task body by deleting the user's words and the resolved references: if anything remains beyond pure connecting syntax, delete that added material.

- **Completion Criterion**: The task body passes the cold read with every reference individually resolved (only its absolute path and any narrowed line range or section when directly readable on disk by the subagent, otherwise its full content and origin) and every category preserved unenumerated in the user's own words, `### Out of Bounds` is included if and only if explicitly requested by the user, and deleting the user's words and resolved references from the task body leaves only pure connecting syntax.

---

## 2. Dispatch

Always call {{subagent.spawn_self_inline}} (changing {{subagent.invoke_tool}} parameters if and only if the user explicitly requests exact parameters), and `Prompt` formatted as:

```markdown
<From Step 1>

### Out of Bounds (include if and only if explicitly requested by the user)
<From Step 1>

### Delivery
1. Write the full result to `{{paths.subagent_dir}}/<artifact>.md`.
2. Reply with only: Completed: <artifact>.md written to {{paths.subagent_dir}}/<artifact>.md
```

- **Completion Criterion**: A new subagent is launched via {{subagent.spawn_self_inline}} (or the exact parameters explicitly requested by the user) and `Prompt` containing the task body from Step 1, `### Out of Bounds` if and only if explicitly requested by the user, and `### Delivery`.

---

## 3. Surface Dispatched Prompt

Immediately after calling {{subagent.invoke_tool}}, output the verbatim `Prompt` into the conversation inside a blockquote (`>`).

- **Completion Criterion**: The conversation contains the verbatim `Prompt` sent to {{subagent.invoke_tool}} inside a blockquote (`>`).

---

## 4. Receive & Follow Up

1. When the subagent replies, read `{{paths.subagent_dir}}/<artifact>.md` in full with {{tool.read_file}}{{#if cap.subagent_messaging}}, and leave the subagent in idle state without calling {{subagent.manage_tool}} to kill it. Do not call {{subagent.send_message_tool}} to follow up unless the user requests a follow-up{{/if}}.
{{#if cap.subagent_messaging}}
2. **When** the user requests a follow-up with an existing subagent, call {{subagent.send_message_tool}} with only the new directive framed by Step 1, opening with the `### Delivery` block from Step 2 and pointing to the subagent's prior findings by their identifiers.
{{/if}}

- **Completion Criterion**: `<artifact>.md` is read in full with {{tool.read_file}}{{#if cap.subagent_messaging}}, the subagent remains unkilled, and {{subagent.send_message_tool}} is called only when requested by the user{{/if}}.
