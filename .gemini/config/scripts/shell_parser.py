#!/usr/bin/env python3
"""Canonical stdlib quote- and heredoc-aware POSIX shell command lexer and segment splitter."""

from __future__ import annotations

import re
from dataclasses import dataclass

_ENV_ASSIGN_RE: re.Pattern[str] = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_FD_REDIR_RE: re.Pattern[str] = re.compile(r"^[0-9]+$")
_STDOUT_FILE_REDIRS: frozenset[str] = frozenset(
    {">", ">>", ">|", "&>", "&>>", "1>", "1>>", "1>|"}
)


@dataclass(frozen=True)
class ShellSegment:
    """One simple command extracted from a POSIX shell command line."""

    tokens: tuple[str, ...]
    env_assignments: tuple[tuple[str, str], ...]
    pipeline_index: int
    has_stdout_redirect: bool


@dataclass(frozen=True)
class _LexItem:
    kind: str  # "WORD" | "OP" | "REDIR"
    text: str


def _scan_command_subst(cmd: str, start_idx: int) -> int | None:
    """Scan a `$(...)` or `<(...)` substitution; return index past closing `)` or None."""
    n: int = len(cmd)
    i: int = start_idx + 2  # past "$(" or "<("
    depth: int = 1
    in_single: bool = False
    in_double: bool = False

    while i < n:
        ch: str = cmd[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
            elif ch == "$" and i + 1 < n and cmd[i + 1] == "(":
                nested = _scan_command_subst(cmd, i)
                if nested is None:
                    return None
                i = nested
                continue
            elif ch == "`":
                bt = _scan_backtick(cmd, i)
                if bt is None:
                    return None
                i = bt
                continue
            i += 1
            continue

        if ch == "\\":
            if i + 1 >= n:
                return None
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "`":
            bt = _scan_backtick(cmd, i)
            if bt is None:
                return None
            i = bt
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth -= 1
            i += 1
            if depth == 0:
                return i
            continue
        i += 1
    return None


def _scan_backtick(cmd: str, start_idx: int) -> int | None:
    """Scan a `` `...` `` substitution starting at opening backtick; return index past closing backtick."""
    n: int = len(cmd)
    i: int = start_idx + 1
    while i < n:
        ch: str = cmd[i]
        if ch == "\\":
            if i + 1 >= n:
                return None
            i += 2
            continue
        if ch == "`":
            return i + 1
        i += 1
    return None


def _skip_heredoc_bodies(
    cmd: str, start_idx: int, pending_heredocs: list[tuple[str, bool]]
) -> int | None:
    """Skip queued heredoc bodies starting after a newline; return next index or None if unterminated."""
    n: int = len(cmd)
    i: int = start_idx
    for delim, strip_tabs in pending_heredocs:
        found: bool = False
        while i <= n:
            if i == n:
                break
            nl: int = cmd.find("\n", i)
            if nl == -1:
                line: str = cmd[i:n].rstrip("\r")
                i = n
            else:
                line = cmd[i:nl].rstrip("\r")
                i = nl + 1
            candidate: str = line.lstrip("\t") if strip_tabs else line
            if candidate == delim:
                found = True
                break
        if not found:
            return None
    return i


def _lex(cmd: str) -> list[_LexItem] | None:
    items: list[_LexItem] = []
    n: int = len(cmd)
    i: int = 0
    awaiting_heredoc_strip: bool | None = None
    pending_heredocs: list[tuple[str, bool]] = []

    while i < n:
        ch: str = cmd[i]

        if ch in (" ", "\t", "\r"):
            i += 1
            continue

        if ch == "#":
            while i < n and cmd[i] != "\n":
                i += 1
            continue

        if ch == "\n":
            if awaiting_heredoc_strip is not None:
                return None
            items.append(_LexItem(kind="OP", text="\n"))
            i += 1
            if pending_heredocs:
                next_i = _skip_heredoc_bodies(cmd, i, pending_heredocs)
                if next_i is None:
                    return None
                pending_heredocs.clear()
                i = next_i
            continue

        if ch in (";", "|", "&"):
            if awaiting_heredoc_strip is not None:
                return None

        if ch == ";":
            items.append(_LexItem(kind="OP", text=";"))
            i += 1
            continue

        if ch == "|":
            if i + 1 < n and cmd[i + 1] == "|":
                items.append(_LexItem(kind="OP", text="||"))
                i += 2
            else:
                items.append(_LexItem(kind="OP", text="|"))
                i += 1
            continue

        if ch == "&":
            if i + 1 < n and cmd[i + 1] == "&":
                items.append(_LexItem(kind="OP", text="&&"))
                i += 2
            elif i + 1 < n and cmd[i + 1] == ">":
                if i + 2 < n and cmd[i + 2] == ">":
                    items.append(_LexItem(kind="REDIR", text="&>>"))
                    i += 3
                else:
                    items.append(_LexItem(kind="REDIR", text="&>"))
                    i += 2
            else:
                items.append(_LexItem(kind="OP", text="&"))
                i += 1
            continue

        if ch in (">", "<"):
            if awaiting_heredoc_strip is not None:
                return None
            if ch == ">" and i + 1 < n and cmd[i + 1] in (">", "&", "|"):
                items.append(_LexItem(kind="REDIR", text=cmd[i : i + 2]))
                i += 2
            elif ch == "<" and i + 1 < n and cmd[i + 1] == "<":
                if i + 2 < n and cmd[i + 2] == "<":
                    items.append(_LexItem(kind="REDIR", text="<<<"))
                    i += 3
                elif i + 2 < n and cmd[i + 2] == "-":
                    items.append(_LexItem(kind="REDIR", text="<<-"))
                    awaiting_heredoc_strip = True
                    i += 3
                else:
                    items.append(_LexItem(kind="REDIR", text="<<"))
                    awaiting_heredoc_strip = False
                    i += 2
            elif ch == "<" and i + 1 < n and cmd[i + 1] == "&":
                items.append(_LexItem(kind="REDIR", text="<&"))
                i += 2
            elif ch == "<" and i + 1 < n and cmd[i + 1] == "(":
                end_ps = _scan_command_subst(cmd, i)
                if end_ps is None:
                    return None
                items.append(_LexItem(kind="WORD", text=cmd[i:end_ps]))
                i = end_ps
            else:
                items.append(_LexItem(kind="REDIR", text=ch))
                i += 1
            continue

        # Scan a word token (may contain quoted spans, escapes, and substitutions).
        buf: list[str] = []
        word_had_quote: bool = False

        while i < n:
            c: str = cmd[i]
            if c in (" ", "\t", "\r", "\n", ";", "|", "&"):
                break
            if c in (">", "<"):
                # Numeric fd prefix immediately before > or < (e.g. 2>&1, 2>/dev/null).
                if not word_had_quote and buf and _FD_REDIR_RE.match("".join(buf)):
                    fd_prefix: str = "".join(buf)
                    buf.clear()
                    if c == ">" and i + 1 < n and cmd[i + 1] in (">", "&", "|"):
                        items.append(_LexItem(kind="REDIR", text=fd_prefix + cmd[i : i + 2]))
                        i += 2
                    elif c == "<" and i + 1 < n and cmd[i + 1] == "&":
                        items.append(_LexItem(kind="REDIR", text=fd_prefix + "<&"))
                        i += 2
                    else:
                        items.append(_LexItem(kind="REDIR", text=fd_prefix + c))
                        i += 1
                break

            if c == "'":
                word_had_quote = True
                i += 1
                end_sq: int = cmd.find("'", i)
                if end_sq == -1:
                    return None
                buf.append(cmd[i:end_sq])
                i = end_sq + 1
                continue

            if c == '"':
                word_had_quote = True
                i += 1
                closed: bool = False
                while i < n:
                    dc: str = cmd[i]
                    if dc == "\\":
                        if i + 1 >= n:
                            return None
                        nxt: str = cmd[i + 1]
                        if nxt in ('"', "\\", "$", "`", "\n"):
                            if nxt != "\n":
                                buf.append(nxt)
                        else:
                            buf.append("\\")
                            buf.append(nxt)
                        i += 2
                        continue
                    if dc == '"':
                        i += 1
                        closed = True
                        break
                    if dc == "$" and i + 1 < n and cmd[i + 1] == "(":
                        end_sub = _scan_command_subst(cmd, i)
                        if end_sub is None:
                            return None
                        buf.append(cmd[i:end_sub])
                        i = end_sub
                        continue
                    if dc == "`":
                        end_bt = _scan_backtick(cmd, i)
                        if end_bt is None:
                            return None
                        buf.append(cmd[i:end_bt])
                        i = end_bt
                        continue
                    buf.append(dc)
                    i += 1
                if not closed:
                    return None
                continue

            if c == "\\":
                if i + 1 >= n:
                    return None
                nxt_u: str = cmd[i + 1]
                if nxt_u != "\n":
                    buf.append(nxt_u)
                i += 2
                continue

            if c == "$" and i + 1 < n and cmd[i + 1] == "(":
                end_sub = _scan_command_subst(cmd, i)
                if end_sub is None:
                    return None
                buf.append(cmd[i:end_sub])
                i = end_sub
                continue

            if c == "`":
                end_bt = _scan_backtick(cmd, i)
                if end_bt is None:
                    return None
                buf.append(cmd[i:end_bt])
                i = end_bt
                continue

            buf.append(c)
            i += 1

        if buf or word_had_quote:
            word_text: str = "".join(buf)
            if awaiting_heredoc_strip is not None:
                pending_heredocs.append((word_text, awaiting_heredoc_strip))
                awaiting_heredoc_strip = None
            items.append(_LexItem(kind="WORD", text=word_text))

    if awaiting_heredoc_strip is not None or pending_heredocs:
        return None
    return items


def parse_shell_segments(command_line: str) -> tuple[ShellSegment, ...] | None:
    """Parse a POSIX shell command line into simple command segments.

    Returns None when quotes, escapes, substitutions, or heredocs are unbalanced.
    Skips heredoc bodies and never splits on operators inside quotes, escapes, or
    $(...) / `...` substitutions.
    """
    if not command_line or not command_line.strip():
        return ()

    items: list[_LexItem] | None = _lex(command_line)
    if items is None:
        return None

    segments: list[ShellSegment] = []
    cur_words: list[str] = []
    cur_env: list[tuple[str, str]] = []
    cur_stdout_redirect: bool = False
    pipeline_idx: int = 0
    expect_redir_target: bool = False

    def flush(trailing_op: str) -> None:
        nonlocal cur_words, cur_env, cur_stdout_redirect, pipeline_idx
        if cur_words or cur_env or cur_stdout_redirect:
            segments.append(
                ShellSegment(
                    tokens=tuple(cur_words),
                    env_assignments=tuple(cur_env),
                    pipeline_index=pipeline_idx,
                    has_stdout_redirect=cur_stdout_redirect,
                )
            )
            if trailing_op != "|":
                pipeline_idx += 1
        cur_words = []
        cur_env = []
        cur_stdout_redirect = False

    for item in items:
        if item.kind == "OP":
            expect_redir_target = False
            flush(item.text)
            continue

        if item.kind == "REDIR":
            if item.text in _STDOUT_FILE_REDIRS:
                cur_stdout_redirect = True
            expect_redir_target = True
            continue

        if expect_redir_target:
            expect_redir_target = False
            continue

        if not cur_words:
            m: re.Match[str] | None = _ENV_ASSIGN_RE.match(item.text)
            if m is not None:
                cur_env.append((m.group(1), m.group(2)))
                continue
        cur_words.append(item.text)

    flush("")
    return tuple(segments)
