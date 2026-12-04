#!/usr/bin/env python3
"""PreToolUse run_command guard blocking background `&` and pure shell read/search bypasses."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Sequence

SCRIPT_DIR: Path = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from shell_parser import ShellSegment, parse_shell_segments

_CAT_DENY_FLAGS: frozenset[str] = frozenset(
    {"-A", "-v", "-e", "-E", "-t", "-T", "--show-all", "--show-nonprinting"}
)
_HEAD_DENY_FLAGS: frozenset[str] = frozenset({"-c", "--bytes"})
_TAIL_DENY_FLAGS: frozenset[str] = frozenset(
    {"-c", "-f", "-F", "--bytes", "--follow", "--retry"}
)
_SED_PRINT_RE: re.Pattern[str] = re.compile(r"^(\d+)(?:,(\d+))?p$")
_SHORT_COUNT_RE: re.Pattern[str] = re.compile(r"^-(\d+)$")


def _extract_head_tail_count_and_files(
    args: Sequence[str], *, deny_flags: frozenset[str]
) -> tuple[int, list[str]] | None:
    count: int = 10
    files: list[str] = []
    idx: int = 0
    while idx < len(args):
        tok: str = args[idx]
        if tok == "--":
            files.extend(args[idx + 1 :])
            break
        if tok in deny_flags or any(tok.startswith(f"{f}=") for f in deny_flags):
            return None
        if tok in ("-n", "--lines"):
            if idx + 1 >= len(args):
                return None
            raw_n: str = args[idx + 1]
            if not raw_n.isdigit() or int(raw_n) < 1:
                return None
            count = int(raw_n)
            idx += 2
            continue
        if tok.startswith("--lines="):
            raw_n = tok.split("=", 1)[1]
            if not raw_n.isdigit() or int(raw_n) < 1:
                return None
            count = int(raw_n)
            idx += 1
            continue
        if tok.startswith("-n") and len(tok) > 2:
            raw_n = tok[2:]
            if not raw_n.isdigit() or int(raw_n) < 1:
                return None
            count = int(raw_n)
            idx += 1
            continue
        m_short: re.Match[str] | None = _SHORT_COUNT_RE.match(tok)
        if m_short is not None:
            val: int = int(m_short.group(1))
            if val < 1:
                return None
            count = val
            idx += 1
            continue
        if tok.startswith("-"):
            return None
        files.append(tok)
        idx += 1
    return count, files


def _extract_cat_files(args: Sequence[str]) -> list[str] | None:
    files: list[str] = []
    idx: int = 0
    while idx < len(args):
        tok: str = args[idx]
        if tok == "--":
            files.extend(args[idx + 1 :])
            break
        if tok in _CAT_DENY_FLAGS:
            return None
        if tok == "-":
            return None
        if tok.startswith("-"):
            # Allow simple line-numbering flags (-n/-b/-s); reject unknown or combined deny flags.
            if any(ch in tok[1:] for ch in ("A", "v", "e", "E", "t", "T")):
                return None
            idx += 1
            continue
        files.append(tok)
        idx += 1
    if not files:
        return None
    return files


def _suggest_single_segment(seg: ShellSegment) -> str | None:
    if not seg.tokens:
        return None
    exe: str = seg.tokens[0]
    args: tuple[str, ...] = seg.tokens[1:]

    if exe == "cat":
        files: list[str] | None = _extract_cat_files(args)
        if files is None:
            return None
        if len(files) == 1:
            return f'read_file(Path="{files[0]}")'
        return f"read_file(...) in parallel for {', '.join(files)}"

    if exe == "head":
        parsed = _extract_head_tail_count_and_files(args, deny_flags=_HEAD_DENY_FLAGS)
        if parsed is None:
            return None
        count, files_h = parsed
        if len(files_h) != 1:
            return None
        return f'read_file(Path="{files_h[0]}", StartLine=1, EndLine={count})'

    if exe == "tail":
        parsed = _extract_head_tail_count_and_files(args, deny_flags=_TAIL_DENY_FLAGS)
        if parsed is None:
            return None
        count, files_t = parsed
        if len(files_t) != 1:
            return None
        return (
            f'wc -l "{files_t[0]}" then read_file(Path="{files_t[0]}", '
            f"StartLine=<total-{count}+1>, EndLine=<total>)"
        )

    if exe == "sed":
        has_n: bool = False
        positionals: list[str] = []
        for tok in args:
            if tok in ("-n", "--quiet", "--silent"):
                has_n = True
                continue
            if tok.startswith("-"):
                return None
            positionals.append(tok)
        if not has_n or len(positionals) != 2:
            return None
        m_sed: re.Match[str] | None = _SED_PRINT_RE.match(positionals[0])
        if m_sed is None:
            return None
        start_l: int = int(m_sed.group(1))
        end_l: int = int(m_sed.group(2)) if m_sed.group(2) is not None else start_l
        if start_l < 1 or end_l < start_l:
            return None
        return f'read_file(Path="{positionals[1]}", StartLine={start_l}, EndLine={end_l})'

    if exe == "grep":
        return "rg -n <pattern> <path> (instead of grep)"

    if exe == "find":
        return "fd <pattern> <path> (instead of find)"

    return None


def _suggest_pipeline(stages: Sequence[ShellSegment]) -> str | None:
    if len(stages) == 1:
        return _suggest_single_segment(stages[0])

    if len(stages) == 2 and stages[0].tokens and stages[1].tokens:
        first_exe: str = stages[0].tokens[0]
        second_exe: str = stages[1].tokens[0]
        if first_exe == "cat" and second_exe in ("head", "tail"):
            cat_files: list[str] | None = _extract_cat_files(stages[0].tokens[1:])
            if cat_files is None or len(cat_files) != 1:
                return None
            deny_flags = _HEAD_DENY_FLAGS if second_exe == "head" else _TAIL_DENY_FLAGS
            parsed = _extract_head_tail_count_and_files(
                stages[1].tokens[1:], deny_flags=deny_flags
            )
            if parsed is None:
                return None
            count, pipe_files = parsed
            if pipe_files:
                return None
            if second_exe == "head":
                return f'read_file(Path="{cat_files[0]}", StartLine=1, EndLine={count})'
            return (
                f'wc -l "{cat_files[0]}" then read_file(Path="{cat_files[0]}", '
                f"StartLine=<total-{count}+1>, EndLine=<total>)"
            )

    return None


def evaluate_shell_command_guard(tool_call: dict[str, object]) -> dict[str, object]:
    """Evaluate a PreToolUse run_command call.

    Returns {"decision": "deny", "reason": ...} when:
      1. Any parsed segment has has_background_op=True (standalone '&'), or
      2. After optional leading `cd <dir>` segments, all remaining segments are pure
         unredirected, unexpanded read/search commands (`cat`, `head`, `tail`,
         `sed -n 'M,Np'|'Mp'`, `cat FILE | head|tail`, `grep`, `find`) without `||`
         fallback or arbitrary pipes.
    Otherwise returns {"decision": "allow"} (failing open on unparseable shell syntax).
    """
    if tool_call.get("name") != "run_command":
        return {"decision": "allow"}

    args_obj: object = tool_call.get("args")
    if not isinstance(args_obj, dict):
        return {"decision": "allow"}

    cmd_obj: object = args_obj.get("CommandLine")
    if not isinstance(cmd_obj, str) or not cmd_obj.strip():
        return {"decision": "allow"}

    segments: tuple[ShellSegment, ...] | None = parse_shell_segments(cmd_obj)
    if not segments:
        return {"decision": "allow"}

    if any(seg.has_background_op for seg in segments):
        return {
            "decision": "deny",
            "reason": (
                "Blocked: shell backgrounding with '&' blocks or detaches unpredictably. "
                "Use IsDaemon: true for long-running servers or WaitMsBeforeAsync: 500 "
                "for background commands instead."
            ),
        }

    # Skip leading pure `cd <dir>` segments (e.g. from worktree isolation prefix).
    idx: int = 0
    while idx < len(segments):
        seg: ShellSegment = segments[idx]
        if (
            seg.tokens
            and seg.tokens[0] == "cd"
            and len(seg.tokens) <= 2
            and not seg.has_redirect
            and not seg.has_expansion
            and seg.connector_before in ("", "&&", ";", "\n")
        ):
            idx += 1
            continue
        break

    remaining: tuple[ShellSegment, ...] = segments[idx:]
    if not remaining:
        return {"decision": "allow"}

    if any(
        seg.has_redirect or seg.has_expansion or seg.connector_before == "||"
        for seg in remaining
    ):
        return {"decision": "allow"}

    pipelines: dict[int, list[ShellSegment]] = {}
    for seg in remaining:
        pipelines.setdefault(seg.pipeline_index, []).append(seg)

    suggestions: list[str] = []
    for p_idx in sorted(pipelines):
        suggestion: str | None = _suggest_pipeline(pipelines[p_idx])
        if suggestion is None:
            return {"decision": "allow"}
        suggestions.append(suggestion)

    if not suggestions:
        return {"decision": "allow"}

    unique_suggestions: list[str] = list(dict.fromkeys(suggestions))
    return {
        "decision": "deny",
        "reason": (
            "Blocked: use dedicated tools instead of shell read/search:\n"
            + "\n".join(f"- {s}" for s in unique_suggestions)
        ),
    }


def main() -> None:
    try:
        raw_input: str = sys.stdin.read()
        payload: object = json.loads(raw_input) if raw_input.strip() else {}
    except Exception:
        print(json.dumps({"decision": "allow"}))
        return

    if not isinstance(payload, dict):
        print(json.dumps({"decision": "allow"}))
        return

    tool_call_obj: object = payload.get("toolCall")
    if not isinstance(tool_call_obj, dict):
        print(json.dumps({"decision": "allow"}))
        return

    print(json.dumps(evaluate_shell_command_guard(tool_call_obj)))


if __name__ == "__main__":
    main()
