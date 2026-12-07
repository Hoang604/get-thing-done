---
name: test-triage
description: Classify every test in scope as REAL or JUNK via a {{subagent.self_type}} subagent following references/test-triager.md
disable-model-invocation: true
requires-capabilities: [subagents]
---

1. Take the scope from the user's message: the paths they named, the scope they want, or the whole suite when they named none.
2. Resolve `<skill-dir>/references/test-triager.md` and `<skill-dir>/references/real-test-standard.md` dynamically without reading either file into Main Agent context, then dispatch a {{subagent.self_type}} subagent via {{subagent.invoke_tool}}:
   - {{subagent.spawn_self_param_line}}
   - **Role**: `Test Triager`
   - **Prompt**: `Read and follow <skill-dir>/references/test-triager.md. Scope: <scope>. Standard: <skill-dir>/references/real-test-standard.md` (substitute `<skill-dir>` with this skill's directory).

   The prompt carries only the reference paths and scope; `references/test-triager.md` carries the rest of the protocol.
3. When the subagent replies, read the triage report it names with {{tool.read_file}} and give the user its link with the `REAL` and `JUNK` counts.

*Completion criterion*: the triage report exists and the user has its link and counts.
