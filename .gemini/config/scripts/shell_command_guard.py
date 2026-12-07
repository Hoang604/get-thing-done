#!/usr/bin/env python3
"""PreToolUse run_command guard blocking shell `cat` file reads and `sed` file operations."""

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
_CAT_DENY_SHORT_CHARS: frozenset[str] = frozenset({"A", "v", "e", "E", "t", "T"})
_SED_PRINT_RE: re.Pattern[str] = re.compile(r"^(\d+)(?:,(\d+))?p$")
_SED_QUIT_RE: re.Pattern[str] = re.compile(r"^(\d+)q$")
_SED_KEEP_RANGE_RE: re.Pattern[str] = re.compile(r"^(\d+)(?:,(\d+))?!d$")


def _extract_cat_files(args: Sequence[str]) -> list[str] | None:
    files: list[str] = []
    idx: int = 0
    while idx < len(args):
        tok: str = args[idx]
        if tok == "--":
            files.extend(args[idx + 1 :])
            break
        if tok in _CAT_DENY_FLAGS or tok == "-":
            return None
        if tok.startswith("-"):
            if not tok.startswith("--") and any(
                ch in _CAT_DENY_SHORT_CHARS for ch in tok[1:]
            ):
                return None
            idx += 1
            continue
        files.append(tok)
        idx += 1
    if not files or "-" in files:
        return None
    return files


def _parse_sed(
    args: Sequence[str],
) -> tuple[bool, list[str], tuple[int, int] | None]:
    """Parse `sed` args into (is_in_place, file_operands, optional_line_range)."""
    is_in_place: bool = False
    has_n: bool = False
    has_script_opt: bool = False
    exprs: list[str] = []
    positionals: list[str] = []
    idx: int = 0

    while idx < len(args):
        tok: str = args[idx]
        if tok == "--":
            positionals.extend(args[idx + 1 :])
            break
        if tok in ("-i", "--in-place") or tok.startswith("--in-place="):
            is_in_place = True
            idx += 1
            continue
        if tok in ("-f", "--file"):
            has_script_opt = True
            idx += 2
            continue
        if tok.startswith("--file="):
            has_script_opt = True
            idx += 1
            continue
        if tok in ("-n", "--quiet", "--silent"):
            has_n = True
            idx += 1
            continue
        if tok in ("-e", "--expression"):
            has_script_opt = True
            if idx + 1 < len(args):
                exprs.append(args[idx + 1])
            idx += 2
            continue
        if tok.startswith("--expression="):
            has_script_opt = True
            exprs.append(tok.split("=", 1)[1])
            idx += 1
            continue
        if tok.startswith("--"):
            idx += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            short: str = tok[1:]
            j: int = 0
            while j < len(short):
                ch: str = short[j]
                if ch == "i":
                    is_in_place = True
                    break
                if ch == "f":
                    has_script_opt = True
                    if j + 1 >= len(short):
                        idx += 1
                    break
                if ch == "n":
                    has_n = True
                    j += 1
                    continue
                if ch == "e":
                    has_script_opt = True
                    rest: str = short[j + 1 :]
                    if rest:
                        exprs.append(rest)
                    elif idx + 1 < len(args):
                        idx += 1
                        exprs.append(args[idx])
                    break
                j += 1
            idx += 1
            continue
        positionals.append(tok)
        idx += 1

    # Handle BSD/macOS `sed -i '' 's/a/b/' file` where an empty backup suffix precedes the script.
    if is_in_place and not has_script_opt and len(positionals) >= 3 and positionals[0] == "":
        positionals = positionals[1:]

    if has_script_opt:
        raw_files: list[str] = positionals
    elif positionals:
        exprs = [positionals[0]]
        raw_files = positionals[1:]
    else:
        raw_files = []

    files: list[str] = [f for f in raw_files if f != "-"]

    line_range: tuple[int, int] | None = None
    if len(exprs) == 1:
        expr: str = exprs[0]
        if has_n:
            m_print: re.Match[str] | None = _SED_PRINT_RE.match(expr)
            if m_print is not None:
                start_l: int = int(m_print.group(1))
                end_l: int = int(m_print.group(2)) if m_print.group(2) is not None else start_l
                if start_l >= 1 and end_l >= start_l:
                    line_range = (start_l, end_l)
        else:
            m_quit: re.Match[str] | None = _SED_QUIT_RE.match(expr)
            if m_quit is not None:
                end_q: int = int(m_quit.group(1))
                if end_q >= 1:
                    line_range = (1, end_q)
            else:
                m_keep: re.Match[str] | None = _SED_KEEP_RANGE_RE.match(expr)
                if m_keep is not None:
                    start_k: int = int(m_keep.group(1))
                    end_k: int = (
                        int(m_keep.group(2)) if m_keep.group(2) is not None else start_k
                    )
                    if start_k >= 1 and end_k >= start_k:
                        line_range = (start_k, end_k)

    return is_in_place, files, line_range


def _format_read_file_suggestion(
    files: Sequence[str], line_range: tuple[int, int] | None
) -> str:
    if len(files) == 1:
        if line_range is not None:
            return (
                f'read_file(Path="{files[0]}", '
                f"StartLine={line_range[0]}, EndLine={line_range[1]})"
            )
        return f'read_file(Path="{files[0]}")'
    return f"read_file(...) in parallel for {', '.join(files)}"


def _format_edit_file_suggestion(files: Sequence[str]) -> str:
    if len(files) == 1:
        return f'edit_file(Path="{files[0]}", ...)'
    if files:
        return f"edit_file(...) for {', '.join(files)}"
    return "edit_file(...) instead of sed -i"


def _suggest_sed_segment(seg: ShellSegment) -> str | None:
    if not seg.tokens or seg.tokens[0] != "sed":
        return None
    is_in_place, sed_files, line_range = _parse_sed(seg.tokens[1:])
    if is_in_place:
        return _format_edit_file_suggestion(sed_files)
    if sed_files:
        return _format_read_file_suggestion(sed_files, line_range)
    return None


def _suggest_pipeline(stages: Sequence[ShellSegment]) -> list[str]:
    suggestions: list[str] = []

    if len(stages) == 1:
        seg: ShellSegment = stages[0]
        if not seg.tokens:
            return suggestions
        exe: str = seg.tokens[0]
        if exe == "cat" and not seg.has_stdout_redirect:
            files: list[str] | None = _extract_cat_files(seg.tokens[1:])
            if files is not None:
                suggestions.append(_format_read_file_suggestion(files, None))
            return suggestions
        if exe == "sed":
            sed_sug: str | None = _suggest_sed_segment(seg)
            if sed_sug is not None:
                suggestions.append(sed_sug)
            return suggestions
        return suggestions

    if (
        len(stages) == 2
        and stages[0].tokens
        and stages[1].tokens
        and not stages[0].has_stdout_redirect
        and stages[0].tokens[0] == "cat"
        and stages[1].tokens[0] == "sed"
    ):
        cat_files: list[str] | None = _extract_cat_files(stages[0].tokens[1:])
        if cat_files is not None and len(cat_files) == 1:
            is_in_place, sed_files, line_range = _parse_sed(stages[1].tokens[1:])
            if is_in_place:
                suggestions.append(_format_edit_file_suggestion(sed_files or cat_files))
            elif not sed_files:
                suggestions.append(_format_read_file_suggestion(cat_files, line_range))
            else:
                suggestions.append(_format_read_file_suggestion(sed_files, line_range))
            return suggestions

    for stage in stages:
        sed_sug = _suggest_sed_segment(stage)
        if sed_sug is not None:
            suggestions.append(sed_sug)
    return suggestions


def evaluate_shell_command_guard(tool_call: dict[str, object]) -> dict[str, object]:
    """Evaluate a PreToolUse run_command call.

    Returns {"decision": "deny", "reason": ...} when any pipeline in the command line
    uses `cat` to read files without stdout redirection, `sed -i`, `sed` with file
    operands, or `cat <file> | sed ...`.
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

    pipelines: dict[int, list[ShellSegment]] = {}
    for seg in segments:
        pipelines.setdefault(seg.pipeline_index, []).append(seg)

    suggestions: list[str] = []
    for p_idx in sorted(pipelines):
        suggestions.extend(_suggest_pipeline(pipelines[p_idx]))

    if not suggestions:
        return {"decision": "allow"}

    unique_suggestions: list[str] = list(dict.fromkeys(suggestions))
    return {
        "decision": "deny",
        "reason": (
            "Blocked: use read_file/edit_file instead of shell cat/sed on files:\n"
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
