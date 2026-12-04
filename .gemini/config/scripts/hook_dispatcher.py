#!/usr/bin/env python3
"""Unified per-event Python hook dispatcher for Antigravity CLI.

Runs all active Python hooks for a single lifecycle event in one Python process,
loading `transcript.jsonl` at most once per event and sharing synced state in memory.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPT_DIR: Path = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import compact_threshold_tracker
import context_budget_guard
import decision_harvester_hook
import loop_hook
import read_file_guard
import run_command_wait_hook
import shell_command_guard
import skill_usage_tracker
import worktree_isolation_guard
from compact_threshold_tracker import (
    DEFAULT_STATE_DIR as COMPACT_STATE_DIR,
    DEFAULT_THRESHOLDS_FILE,
    ConversationTokenState,
    ModelThresholdEntry,
    TranscriptActiveView,
    conversation_state_lock,
    estimate_tool_call_tokens,
    load_active_transcript_view,
    resolve_transcript_file,
    sync_conversation_and_thresholds,
)


def _str_field(payload: dict[str, object], key: str) -> str:
    val: object = payload.get(key)
    return val if isinstance(val, str) else ""


def _load_shared_view(
    transcript_path: str, *, prefer_full: bool = True
) -> TranscriptActiveView | None:
    if not transcript_path:
        return None
    target: Path | None = resolve_transcript_file(
        transcript_path, prefer_full=prefer_full
    )
    if target is None:
        return None
    return load_active_transcript_view(target, since_line=0)


def _sync_compact_once(
    conv_id: str,
    model_name: str,
    transcript_path: str,
    active_view: TranscriptActiveView | None,
    state_dir: Path = COMPACT_STATE_DIR,
    thresholds_file: Path = DEFAULT_THRESHOLDS_FILE,
) -> tuple[ConversationTokenState, ModelThresholdEntry] | None:
    if not conv_id.strip():
        return None
    with conversation_state_lock(state_dir, conv_id):
        return sync_conversation_and_thresholds(
            conv_id=conv_id,
            fallback_model_name=model_name,
            transcript_path=transcript_path,
            state_dir=state_dir,
            thresholds_file=thresholds_file,
            active_view=active_view,
        )


def _collect_inject_steps(
    target: list[object], response: dict[str, object]
) -> None:
    steps_obj: object = response.get("injectSteps")
    if isinstance(steps_obj, list):
        target.extend(steps_obj)


def dispatch_session_start(payload: dict[str, object]) -> dict[str, object]:
    conv_id: str = _str_field(payload, "conversationId") or "default"
    workspace_root: Path = decision_harvester_hook.resolve_workspace_root(
        payload, state_dir=decision_harvester_hook.DEFAULT_STATE_DIR
    )
    res: dict[str, object] = decision_harvester_hook.evaluate_session_start(
        conv_id=conv_id,
        workspace_root=workspace_root,
        state_dir=decision_harvester_hook.DEFAULT_STATE_DIR,
    )
    inject_steps: list[object] = []
    _collect_inject_steps(inject_steps, res)
    return {"injectSteps": inject_steps}


def dispatch_pre_invocation(payload: dict[str, object]) -> dict[str, object]:
    conv_id: str = _str_field(payload, "conversationId")
    model_name: str = _str_field(payload, "modelName")
    transcript_path: str = _str_field(payload, "transcriptPath")
    last_user_input: str = _str_field(payload, "lastUserInput")

    active_view: TranscriptActiveView | None = _load_shared_view(
        transcript_path, prefer_full=True
    )
    preloaded: tuple[ConversationTokenState, ModelThresholdEntry] | None = (
        _sync_compact_once(
            conv_id,
            model_name,
            transcript_path,
            active_view,
            state_dir=COMPACT_STATE_DIR,
            thresholds_file=DEFAULT_THRESHOLDS_FILE,
        )
    )

    inject_steps: list[object] = []

    budget_res: dict[str, object] = context_budget_guard.evaluate_budget_guard(
        conv_id=conv_id,
        fallback_model_name=model_name,
        transcript_path=transcript_path,
        state_dir=context_budget_guard.DEFAULT_STATE_DIR,
        thresholds_file=context_budget_guard.DEFAULT_THRESHOLDS_FILE,
        last_user_input=last_user_input,
        preloaded=preloaded,
        active_view=active_view,
    )
    _collect_inject_steps(inject_steps, budget_res)

    skill_res: dict[str, object] = skill_usage_tracker.evaluate_pre_invocation(
        payload,
        usage_file=skill_usage_tracker.DEFAULT_USAGE_FILE,
        state_dir=skill_usage_tracker.DEFAULT_STATE_DIR,
        active_view=active_view,
    )
    _collect_inject_steps(inject_steps, skill_res)

    loop_res: dict[str, object] = loop_hook.evaluate_pre_invocation(
        payload, state_dir=loop_hook.DEFAULT_STATE_DIR
    )
    _collect_inject_steps(inject_steps, loop_res)

    workspace_root: Path = decision_harvester_hook.resolve_workspace_root(
        payload,
        state_dir=decision_harvester_hook.DEFAULT_STATE_DIR,
        active_view=active_view,
    )
    harvester_res: dict[str, object] = decision_harvester_hook.evaluate_pre_invocation(
        conv_id=conv_id or "default",
        transcript_path=transcript_path,
        workspace_root=workspace_root,
        state_dir=decision_harvester_hook.DEFAULT_STATE_DIR,
        compact_state=preloaded[0] if preloaded is not None else None,
        active_view=active_view,
    )
    _collect_inject_steps(inject_steps, harvester_res)

    return {"injectSteps": inject_steps}


def dispatch_post_invocation(payload: dict[str, object]) -> dict[str, object]:
    conv_id: str = _str_field(payload, "conversationId")
    model_name: str = _str_field(payload, "modelName")
    transcript_path: str = _str_field(payload, "transcriptPath")

    active_view: TranscriptActiveView | None = _load_shared_view(
        transcript_path, prefer_full=True
    )
    preloaded: tuple[ConversationTokenState, ModelThresholdEntry] | None = (
        _sync_compact_once(
            conv_id,
            model_name,
            transcript_path,
            active_view,
            state_dir=COMPACT_STATE_DIR,
            thresholds_file=DEFAULT_THRESHOLDS_FILE,
        )
    )

    return context_budget_guard.evaluate_post_invocation_guard(
        conv_id=conv_id,
        fallback_model_name=model_name,
        transcript_path=transcript_path,
        state_dir=context_budget_guard.DEFAULT_STATE_DIR,
        thresholds_file=context_budget_guard.DEFAULT_THRESHOLDS_FILE,
        preloaded=preloaded,
        active_view=active_view,
    )


def dispatch_pre_tool_use(payload: dict[str, object]) -> dict[str, object]:
    tool_call_obj: object = payload.get("toolCall")
    if not isinstance(tool_call_obj, dict):
        return {"decision": "allow"}

    tool_name: str = _str_field(tool_call_obj, "name")

    # 1. Worktree isolation runs first across all guarded file/shell tools.
    wt_res: dict[str, object] = worktree_isolation_guard.evaluate_pre_tool_use(
        payload, state_dir=worktree_isolation_guard.DEFAULT_STATE_DIR
    )
    if wt_res.get("decision") == "deny":
        return wt_res

    # 2. Shell command guard blocks `&` and pure shell read/search bypasses.
    if tool_name == "run_command":
        shell_res: dict[str, object] = shell_command_guard.evaluate_shell_command_guard(
            tool_call_obj
        )
        if shell_res.get("decision") == "deny":
            return shell_res

    merged_overwrite: dict[str, object] = {}
    effective_tool_call: dict[str, object] = tool_call_obj
    transcript_path: str = _str_field(payload, "transcriptPath")
    conv_id: str = _str_field(payload, "conversationId")
    model_name: str = _str_field(payload, "modelName")

    active_view: TranscriptActiveView | None = None
    view_loaded: bool = False

    def get_view() -> TranscriptActiveView | None:
        nonlocal active_view, view_loaded
        if not view_loaded:
            active_view = _load_shared_view(transcript_path, prefer_full=True)
            view_loaded = True
        return active_view

    preloaded: tuple[ConversationTokenState, ModelThresholdEntry] | None = None

    # 3. Read/write/edit guard (dedup/trim on read_file, read-before-write & staleness on write/edit).
    if tool_name in ("read_file", "edit_file", "write_file"):
        view_for_read: TranscriptActiveView | None = get_view()
        if tool_name == "read_file":
            preloaded = _sync_compact_once(
                conv_id,
                model_name,
                transcript_path,
                view_for_read,
                state_dir=COMPACT_STATE_DIR,
                thresholds_file=DEFAULT_THRESHOLDS_FILE,
            )
        rf_res: dict[str, object] = read_file_guard.evaluate_pre_tool_use(
            payload,
            state_dir=read_file_guard.DEFAULT_STATE_DIR,
            compact_state_dir=read_file_guard.COMPACT_STATE_DIR,
            active_view=view_for_read,
            compact_compactions=(
                preloaded[0].compaction_count if preloaded is not None else None
            ),
        )
        if rf_res.get("decision") == "deny":
            return rf_res
        rf_over: object = rf_res.get("overwrite")
        if isinstance(rf_over, dict) and rf_over:
            merged_overwrite.update(rf_over)
            orig_args: object = tool_call_obj.get("args")
            if isinstance(orig_args, dict):
                effective_tool_call = {
                    **tool_call_obj,
                    "args": {**orig_args, **rf_over},
                }

    # 4. Context budget guard (only syncs transcript when the call actually contributes tokens).
    if tool_name in ("read_file", "run_command"):
        incoming: int | None = estimate_tool_call_tokens(effective_tool_call)
        if incoming is not None:
            view_for_budget: TranscriptActiveView | None = get_view()
            if preloaded is None:
                preloaded = _sync_compact_once(
                    conv_id,
                    model_name,
                    transcript_path,
                    view_for_budget,
                    state_dir=COMPACT_STATE_DIR,
                    thresholds_file=DEFAULT_THRESHOLDS_FILE,
                )
            cb_res: dict[str, object] = context_budget_guard.evaluate_tool_budget_guard(
                conv_id=conv_id,
                fallback_model_name=model_name,
                transcript_path=transcript_path,
                tool_call=effective_tool_call,
                state_dir=context_budget_guard.DEFAULT_STATE_DIR,
                thresholds_file=context_budget_guard.DEFAULT_THRESHOLDS_FILE,
                preloaded=preloaded,
                active_view=view_for_budget,
            )
            if cb_res.get("decision") == "deny":
                return cb_res

    # 5. Run-command wait/timeout normalization.
    if tool_name == "run_command":
        wait_res: dict[str, object] = run_command_wait_hook.evaluate_run_command_wait(
            effective_tool_call
        )
        wait_over: object = wait_res.get("overwrite")
        if isinstance(wait_over, dict) and wait_over:
            merged_overwrite.update(wait_over)

    if merged_overwrite:
        return {"decision": "allow", "overwrite": merged_overwrite}
    return {"decision": "allow"}


def dispatch_post_tool_use(payload: dict[str, object]) -> dict[str, object]:
    tool_call_obj: object = payload.get("toolCall")
    if not isinstance(tool_call_obj, dict):
        return {}

    tool_name: str = _str_field(tool_call_obj, "name")
    transcript_path: str = _str_field(payload, "transcriptPath")

    if tool_name in ("read_file", "run_command"):
        worktree_isolation_guard.handle_post_tool_use(
            payload, state_dir=worktree_isolation_guard.DEFAULT_STATE_DIR
        )

    active_view: TranscriptActiveView | None = None
    if tool_name in ("read_file", "edit_file", "write_file"):
        active_view = _load_shared_view(transcript_path, prefer_full=True)
        read_file_guard.evaluate_post_tool_use(
            payload,
            state_dir=read_file_guard.DEFAULT_STATE_DIR,
            compact_state_dir=read_file_guard.COMPACT_STATE_DIR,
            active_view=active_view,
        )
        if tool_name == "read_file":
            skill_usage_tracker.evaluate_post_tool_use(
                payload,
                usage_file=skill_usage_tracker.DEFAULT_USAGE_FILE,
                state_dir=skill_usage_tracker.DEFAULT_STATE_DIR,
                active_view=active_view,
            )

    if tool_name in ("write_file", "edit_file", "run_command"):
        workspace_root: Path = decision_harvester_hook.resolve_workspace_root(
            payload,
            state_dir=decision_harvester_hook.DEFAULT_STATE_DIR,
            active_view=active_view,
        )
        decision_harvester_hook.evaluate_post_tool_use(
            payload=payload,
            workspace_root=workspace_root,
            state_dir=decision_harvester_hook.DEFAULT_STATE_DIR,
        )

    return {}


def dispatch_stop(payload: dict[str, object]) -> dict[str, object]:
    conv_id: str = _str_field(payload, "conversationId")
    model_name: str = _str_field(payload, "modelName")
    transcript_path: str = _str_field(payload, "transcriptPath")
    term_reason: str = _str_field(payload, "terminationReason") or "NO_TOOL_CALL"

    active_view: TranscriptActiveView | None = _load_shared_view(
        transcript_path, prefer_full=True
    )
    preloaded: tuple[ConversationTokenState, ModelThresholdEntry] | None = (
        _sync_compact_once(
            conv_id,
            model_name,
            transcript_path,
            active_view,
            state_dir=COMPACT_STATE_DIR,
            thresholds_file=DEFAULT_THRESHOLDS_FILE,
        )
    )

    budget_stop: dict[str, object] = context_budget_guard.evaluate_stop_guard(
        conv_id=conv_id,
        fallback_model_name=model_name,
        transcript_path=transcript_path,
        termination_reason=term_reason,
        state_dir=context_budget_guard.DEFAULT_STATE_DIR,
        thresholds_file=context_budget_guard.DEFAULT_THRESHOLDS_FILE,
        preloaded=preloaded,
        active_view=active_view,
    )
    if budget_stop.get("decision") == "continue":
        return budget_stop

    loop_stop: dict[str, object] = loop_hook.evaluate_stop(
        payload, state_dir=loop_hook.DEFAULT_STATE_DIR
    )
    if loop_stop.get("decision") == "continue":
        return loop_stop

    return {"decision": "allow"}


def _fallback_response(event: str) -> dict[str, object]:
    if event in ("pre_tool_use", "stop"):
        return {"decision": "allow"}
    if event == "post_tool_use":
        return {}
    return {"injectSteps": []}


def main() -> None:
    event: str = sys.argv[1].strip().lower() if len(sys.argv) > 1 else ""
    try:
        raw_input: str = sys.stdin.read()
        payload: object = json.loads(raw_input) if raw_input.strip() else {}
    except Exception:
        print(json.dumps(_fallback_response(event)))
        return

    if not isinstance(payload, dict):
        print(json.dumps(_fallback_response(event)))
        return

    if event == "session_start":
        print(json.dumps(dispatch_session_start(payload)))
    elif event == "pre_invocation":
        print(json.dumps(dispatch_pre_invocation(payload)))
    elif event == "post_invocation":
        print(json.dumps(dispatch_post_invocation(payload)))
    elif event == "pre_tool_use":
        print(json.dumps(dispatch_pre_tool_use(payload)))
    elif event == "post_tool_use":
        print(json.dumps(dispatch_post_tool_use(payload)))
    elif event == "stop":
        print(json.dumps(dispatch_stop(payload)))
    else:
        print(json.dumps(_fallback_response(event)))


if __name__ == "__main__":
    main()
