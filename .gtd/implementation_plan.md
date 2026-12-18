# Implementation Plan — Persistent Pi Subagents and Timers

## Users, Jobs & Use Scenarios

- **Users & Jobs:**
  - Pi user: inspect durable subagent state and manage/resume saved subagents directly through slash commands without asking the main agent.
  - Pi user: continue working with a subagent session after Pi/window/machine restart without losing context.
  - Pi user: change the model of an active or dormant subagent.
  - Pi user: retain pending one-shot timers and recurring jobs across restart and have them resume with the session.
- **Implied Requirements:** registry persistence, exclusive session ownership, stale-owner reconciliation, timer re-arm without duplicate firing (exposed by S-01–S-05).

| # | User | Product State | Invocation | Observable Response |
|---|---|---|---|---|
| S-01 | Pi user | Active and previously persisted (non-killed) subagents exist; killed records have been removed | `/agents` | One line per record: `<id> | <status> | <agent> | <model> | cwd=<cwd> | <task preview>`, or `No subagents recorded.` |
| S-02 | Pi user | A saved subagent has a session file and is not killed; no live process owns it | `/agents resume <id>` | Resumes via RPC with existing session and replies `Resumed subagent <id>.`; repeated resume reports already active |
| S-03 | Pi user | An active or dormant subagent exists | `/agents model <id> <provider> <modelId>` | Active child calls `setModel`; dormant record stores model; response `Model for subagent <id> set to <provider>/<modelId>.`; invalid model leaves state unchanged |
| S-04 | Pi user | A persisted child has a scheduled timer/cron in its session file, then Pi restarts | `/agents resume <id>` or `send_message` to `<id>` | Session, model, system prompt and pending timers restore; overdue one-shot fires once, future one-shot fires at remaining delay, cron resumes aligned |
| S-05 | Pi user | A persisted timer has `TimerCondition` naming a subagent that is already settled/terminal after restart | Resume/session start | Conditional timer is cancelled and removed from persisted timer state |
| S-06 | Pi user | Active or resumed subagent completes work | Subagent calls `report_to_parent` | Parent receives exactly one `subagent-result` message; normal settles emit no spam |

| # | Invariant | Spans |
|---|---|---|
| I-01 | Every persisted subagent has unique id, owner identity, cwd, session file and status; `/agents` never reports active status for a dead owner; killed records are deleted/omitted from list and never resumed. | S-01, S-02 |
| I-02 | At most one live child/lock exists per subagent id; stale locks are reclaimable only when owner boot/pid/start identity is dead; stop/kill/shutdown always release owned locks and temp files. | S-01, S-02 |
| I-03 | Resume starts a new RpcClient on the persisted session with same cwd/model/system prompt and reattaches the report listener; send_message auto-resumes resumable ids. | S-02, S-04, S-06 |
| I-04 | Runtime model change updates active child via RPC and persists the model; failure does not mutate active or persisted model. | S-03 |
| I-05 | Timer/cron mutations are appended to session entries and replayed on session_start; completed/cancelled timers are never re-fired after restart; shutdown does not mark active timers cancelled. | S-04, S-05 |
| I-06 | Explicit `report_to_parent` protocol remains the only normal completion notification path. | S-06 |

## Canonical Knowledge Rulings

- Persisted subagent status/owner/lease/session lookup repeated across `/agents`, `manage_subagents`, `send_message`, create/resume: shared changing knowledge -> **consolidate at new module `harnesses/assets/pi/extensions/subagent/registry.ts`**.
- Subagent session directory, lease path and record path used by spawn and resume: shared changing knowledge -> **consolidate in registry.ts**.
- Timer/cron scheduled state duplicated between setTimeout callbacks and restore parsing: shared changing knowledge -> **consolidate in `harnesses/assets/pi/extensions/timer/index.ts` persisted entry replay helpers**.
- Subagent terminal state needed by timer restore: shared knowledge across timer and subagent -> **expose `readSubagentRecord`/status helper from registry.ts; timer imports it (acyclic timer -> subagent/registry)**.

## Read-Only External Definitions

- Pi APIs from `@earendil-works/pi-coding-agent`: `RpcClient` options `{cliPath,cwd,args,env}`, methods `start()`, `stop()`, `abort()`, `getState(): Promise<{sessionFile?: string; model?: Model; sessionId: string; ...}>`, `setModel(provider: string, modelId: string)`, `prompt`, `steer`, `onEvent(listener): () => void`; CLI supports `--session-dir <dir>`, `--session-id <id>` for new persistent sessions and `--session <sessionFile> --session-dir <dir>` to reopen; `--session-id` is not combined with `--session`.
- Extension APIs: `pi.registerCommand(name,{description,handler})`, `pi.registerTool`, `pi.appendEntry(customType, data)`, `pi.on("session_start", (_event, ctx) => ...)`, `ctx.sessionManager.getEntries()` (contains `{type:"custom", customType, data}` entries), `ctx.sessionManager.getSessionFile()`, `getAgentDir()` returns `~/.pi/agent`, `loadUserAgents()` returns `AgentConfig[]`.
- `@earendil-works/pi-coding-agent` session resume behavior: `--session <path>` opens existing session file; `--session-dir` controls storage; `--no-session` makes ephemeral and non-resumable.

## Retirement Inventory

- `createManagedAgent` `--no-session` argument at `harnesses/assets/pi/extensions/subagent/index.ts:263`: **rewritten** (Milestone 1) to `--session-dir` + `--session-id`.
- In-memory-only `managedById` as sole `/agents`/`manage_subagents list` source at `index.ts:340-350, 584-595`: **rewritten** (Milestone 1) to merge registry records with live map.
- `session_shutdown` marking children killed without preserving resumability at `index.ts:422-435`: **rewritten** (Milestone 1) to `stopped` + lease release preserving session.
- Immutable dispatch-time model assumption in `ManagedSubagent/createManagedAgent` at `index.ts:48-60, 256-309`: **rewritten** (Milestone 1) to persisted model + `set_model`/command support.
- In-memory-only timer/cron Maps and `clearTimeout` shutdown cleanup at `harnesses/assets/pi/extensions/timer/index.ts:67-113`: **rewritten** (Milestone 2) to persisted session entries, restore on `session_start`, and shutdown clear without cancelling persisted state.

## Milestone 1: Persistent Subagent Registry, Resume, Durable Listing and Model Change

- **Observable Outcome:** Pi users can list durable subagent records after restart, resume saved sessions, send follow-ups after restart, and change active/dormant subagent models without asking the main agent.
- **Acceptance Signal:** S-01, S-02, S-03, S-06 responses and invariants I-01–I-04, I-06 through `/agents` and extension loader/runtime checks.
- **Provenance & Justification:** Makes durable visibility and resume scenarios runnable; prerequisite for timer persistence in Milestone 2.

### Technical Decisions & Physical Contracts
- **Seam Derivation:**
  - **Caller Coupling:** `/agents` command handler (`index.ts:340-352`) and manage tool (`:584-610`) originate display/action jobs -> **keep** thin formatting, absorb record scanning/lease/status logic into `registry.ts`.
  - **Caller Coupling:** `send_message` (`:505-557`) needs unknown-id resume -> **keep** message delivery semantics, absorb registry lookup/connection setup into resume helper.
  - **Caller Coupling:** `createManagedAgent` (`:256-309`) and shutdown (`:422-435`) own lifecycle -> **keep** child process args/system prompt/report hookup; absorb record persistence/locks/status into `registry.ts`.
  - **Declaration Survival:** `SubagentRecord` and registry functions exported from `registry.ts`: removing them forces directory layout, atomic write, lease and owner-liveness logic back into `subagent/index.ts` and timer -> **keep at registry module public boundary**.
  - **Declaration Survival:** internal status strings/format helper can stay private in `index.ts`; do not export.
- **Internal Module Architecture:**
  - **Module Partitioning & Boundary Survival:** registry storage/leases/records (`registry.ts`) changes independently from Pi child lifecycle (`subagent/index.ts`) -> **separate**; child lifecycle helpers `createManagedAgent`, `promptManaged`, `attachReportListener`, `resumeManagedAgent`, command/tool handlers share process lifecycle -> **together in subagent extension index**.
  - **Dependency Direction:** `subagent/index.ts -> registry.ts` and `timer/index.ts -> registry.ts`; registry imports only `node:*`, `@earendil-works/pi-coding-agent` getAgentDir/ThinkingLevel -> **acyclic keep**.
- **Literal Contracts:**
  - **Public Boundary — [registry.ts](file:///home/hoang/agent_develop/get-thing-done/harnesses/assets/pi/extensions/subagent/registry.ts):**
    ```ts
    export type PersistedSubagentStatus = "running" | "idle" | "failed" | "stopped" | "killed";
    export interface OwnerIdentity { pid: number; bootId: string; startTicks: string; }
    export interface SubagentRecord {
      id: string; agent: string; task: string; cwd: string; sessionFile: string;
      model?: string; thinkingLevel?: string; approveProject: boolean;
      status: PersistedSubagentStatus; createdAt: number; updatedAt: number; owner: OwnerIdentity;
    }
    export function getSubagentRootDir(): string; // ~/.pi/agent/subagents
    export function getSubagentSessionsDir(): string; // ~/.pi/agent/subagents/sessions
    export function ensureSubagentDirs(): void;
    export function currentOwner(): OwnerIdentity;
    export function isOwnerAlive(owner: OwnerIdentity): boolean;
    export function saveSubagentRecord(record: SubagentRecord): void; // atomic temp+rename
    export function updateSubagentRecord(id: string, patch: Partial<SubagentRecord>): SubagentRecord | undefined;
    export function readSubagentRecord(id: string): SubagentRecord | undefined;
    export function listSubagentRecords(): SubagentRecord[];
    export function acquireSubagentLease(id: string): string | null; // token or null if live owner
    export function releaseSubagentLease(id: string, token: string): void;
    ```
  - **Subagent lifecycle contract — [index.ts](file:///home/hoang/agent_develop/get-thing-done/harnesses/assets/pi/extensions/subagent/index.ts):**
    - `createManagedAgent`: acquire lease; create persistent child with `["--session", path.join(getSubagentSessionsDir(), `${id}.jsonl`), "--session-dir", getSubagentSessionsDir()]` (avoids Pi CLI `--session-id` warning); after `client.start()` call `getState()`; require `sessionFile`; save record running; on failure stop/release/update failed.
    - `stopManaged(managed, status)`: detach report listener, stop client, cleanup temp prompt, release lease, update record to status (`failed`/`stopped`; `killed` is only transient before deletion).
    - `session_shutdown`: for each live child set status `stopped`, abort pending, stop process, release lease; preserve session record for resume.
    - `killSubagentById(id)`: active handle stops, is removed from `managedById`, and its registry record/session/lock are deleted; dormant record is deleted only when no other live process owns it; legacy `killed` records are hidden from list and deleted on kill; `gtd:subagent-settled` emitted.
    - `attachReportListener` / report contract: on `subagent-report`, mark report handled, set status `stopped`, abort turn, stop child process immediately (preserving record/session as resumable), remove from `managedById`, emit `gtd:subagent-settled`, and forward exactly one `subagent-result` message to parent; `stopPromise` serializes `send_message`/`kill`/shutdown while stopping; no report on settle leaves process alive in `idle` as before.
    - `resumeManagedAgent(id)`: reject missing/killed/missing session; if already in `managedById` return existing; acquire lease (reclaim stale owner); load agent by record.agent; spawn RpcClient with `--session <sessionFile> --session-dir <sessionsDir>` + persisted model/thinking/approve/system prompt; `getState` confirm; create idle ManagedSubagent; attach report listener; update record status idle/owner/update; return.
    - `send_message`: if id has a pending `stopPromise`, await it; if id unknown/stopped, attempt `resumeManagedAgent(id)` then deliver; if unknown/unresumable return error unchanged structure.
    - Model change: `manage_subagents` action `set_model` with `provider`, `model_id`; active child calls `await client.setModel(provider, model_id)` then updates record.model; dormant record updates record.model only if not killed; reject invalid/missing params.
    - `/agents` parsing: no args or `list` -> durable listing; `resume <id>`; `kill <id>`; `model <id> <provider> <modelId>`; output exact contract as S-01–S-03.
    - Effective status in listing: live map status if active and not `killed`; persisted `killed` records are omitted; else `missing` if sessionFile absent/missing; `resumable` if sessionFile exists and owner not alive or status stopped/idle; otherwise persisted status.
  - **System prompt/report contract:** `SUBAGENT_SYSTEM_PROMPT` and `report_to_parent` tool description unchanged; `report_to_parent` emits `gtd:subagent-reporting` before sending `subagent-report`; resumed child receives env `PI_SUBAGENT_CHILD=1`, report listener and system prompt.
- **Caller & Downstream Effect Audit:**
  - Ingress: `/agents` command, `send_message`, `manage_subagents` actions list/kill/resume/set_model, `subagent` spawn -> registry.ts.
  - Downstream: durable record files -> `/agents`, manage tools, timer restore; resumed RpcClient -> existing report listener -> `pi.sendMessage` main; session file -> timer restore.
- **File Manifest:**
  - `[NEW]` [registry.ts](file:///home/hoang/agent_develop/get-thing-done/harnesses/assets/pi/extensions/subagent/registry.ts#L1-L180)
  - `[MODIFY]` [index.ts](file:///home/hoang/agent_develop/get-thing-done/harnesses/assets/pi/extensions/subagent/index.ts#L1-L691)

## Milestone 2: Persistent Timers and Cron Jobs

- **Observable Outcome:** Scheduled one-shot timers and recurring cron jobs survive Pi/subagent shutdown and restart when the session resumes; settled timer conditions cancel; shutdown does not erase pending schedules.
- **Acceptance Signal:** S-04, S-05, I-05 through timer extension restore/replay checks and resumed child timer test.
- **Provenance & Justification:** Requires persistent subagent session files and registry condition state from Milestone 1.

### Technical Decisions & Physical Contracts
- **Seam Derivation:**
  - **Caller Coupling:** `schedule`/`cron` tool handlers (`timer/index.ts:120-246`) own validation and prompt semantics -> **keep**; absorb persistence/replay/alignment into timer module internal helpers.
  - **Declaration Survival:** custom session entry schema `{customType:"gtd-timer", data}` is internal to timer extension; no external export -> **hide** inside timer module.
  - **Caller Coupling:** timer condition settlement depends on subagent terminal state across restart -> **absorb** by calling `readSubagentRecord` from registry in timer restore.
- **Internal Module Architecture:**
  - **Module Partitioning & Boundary Survival:** timer scheduling/restoration and timer tool handlers share timer state -> **together in timer/index.ts**; registry remains independent identity/status module.
  - **Dependency Direction:** `timer/index.ts -> subagent/registry.ts` only; no reverse import -> **keep**.
- **Literal Contracts:**
  - **Internal session entry schema (timer/index.ts):**
    ```ts
    const TIMER_ENTRY_TYPE = "gtd-timer";
    type TimerEntry =
      | { event: "add"; id: string; kind: "timer"; fireAt: number; prompt: string; condition?: string }
      | { event: "add"; id: string; kind: "cron"; anchorAt: number; intervalSeconds: number; prompt: string }
      | { event: "remove"; id: string };
    ```
  - **Schedule/cron mutation contract:** on successful `schedule` append add entry with absolute `fireAt = Date.now()+DurationSeconds*1000`; on successful `cron` append add entry with `anchorAt = Date.now()+IntervalSeconds*1000`; on timer fire or condition cancel/remove append remove entry before/with local deletion; on cron tick keep add active; on `session_shutdown` clear local timers/handles only, never append remove; on `gtd:subagent-reporting` cancel all active timers/crons, append remove for each, and reject new timer/cron schedules in that process.
  - **Restore contract:** `session_start` replays all `ctx.sessionManager.getEntries()` custom entries with `customType="gtd-timer"` in order; apply add/remove map; for each remaining timer: if condition exists and `readSubagentRecord(condition)` is missing or status is `idle|failed|killed`, append remove and skip; else setTimeout once for max(0, fireAt-now), on fire append remove then `sendWakeup`; for cron compute next aligned `anchorAt + ceil(max(0,now-anchorAt)/intervalMs)*intervalMs` and recursively schedule ticks with same interval, sending wakeup without persisting remove.
  - **Bounded maps:** still enforce `MAX_ACTIVE_SCHEDULES=64`, `MAX_TIMEOUT_MS=2147483647`; replay ignores malformed entries and keeps at most 64 active.
- **Caller & Downstream Effect Audit:**
  - Ingress: timer extension session_start replays session entries; schedule/cron tools append entries; subagent settlement event/registry state cancels condition timers.
  - Downstream: timer wakeups call `pi.sendMessage` in owning session; persisted entries become source for resumed main/subagent sessions.
- **File Manifest:**
  - `[MODIFY]` [timer/index.ts](file:///home/hoang/agent_develop/get-thing-done/harnesses/assets/pi/extensions/timer/index.ts#L1-L260)

### Verification Matrix

- **Baseline Checks:** `python3 -m unittest` (exit 0); `python3 scripts/render_harness.py --validate harnesses/pi.json`; `./install.sh --harness pi`; Node loader check confirming main commands `agents`, tools `subagent/send_message/manage_subagents`, child additionally `report_to_parent`, and timer extension loads without errors; persistence inspection checks for registry/lock/session files and timer session entries.
- **Audit Budget:** 0

#### Subagent Spawn Directive (Post-Implementation)
> [!IMPORTANT]
> After completing initial Build (and after remediation when `execute`'s `Post-Remediation Gate` requires Round `<N>`), spawn a `self` subagent via `subagent` (resolve `/home/hoang/.pi/agent/skills/boundary-plan/references/boundary-auditor.md` dynamically without reading it into Main Agent context):
> - **agent**: `self`
> - **Role**: `Boundary Auditor`
> - **Prompt**: `Audit boundary implementation plan at <plan-link> with implementation ledger at <ledger-link>. Read and follow <resolved-path-to-boundary-auditor.md>. Execute your passive code inspection protocol and deliver audit_methodology_round_<N>.md, audit_pass_round_<N>.md (and audit_fail_round_<N>.md only when findings exist).`
>
> *Invocation Contract:* Dispatch with this exact prompt structure. Do NOT append custom conversational steering.
