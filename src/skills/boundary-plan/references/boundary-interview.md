# Boundary Interview Resolution

Use the temporary `## Open Investigations` section of the draft `{{paths.artifact_dir}}/<task>-implementation-plan.md` (`<task>` = a short kebab-case slug of a few words describing the plan's job) ({{#if cap.artifacts_ui}}with {{artifact.metadata_name}} setting {{artifact.flag_user_facing_draft}}, {{/if}}creating it with {{tool.write_file}} or updating it with {{tool.edit_file}}) as the **active working record** for all unsettled items, relied-on `Assumption`s, `hold`/`ask now` rulings, candidate analyses, and `locked decisions`—keeping raw intermediate rulings out of chat.

{{> question-rounds}}

After each user answer, fold every new `locked decision` into Section 1 (`Users, Jobs & Use Scenarios`, `Invariants`, `Implied Requirements`), re-run `Fixed-Point Scope Discovery` and the `Boundary Ambiguity Gate` on any newly exposed paths, and repeat until zero **unsettled** items remain; then remove the resolved interview entries from `## Open Investigations` and advance directly to `Retirement Inventory` and Section 2 without halting for standalone playback.
