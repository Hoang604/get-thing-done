#!/usr/bin/env python3
"""Canonical stdlib quote-aware POSIX shell command lexer and segment splitter."""

from __future__ import annotations

import re
from dataclasses import dataclass

_ENV_ASSIGN_RE: re.Pattern[str] = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_FD_REDIR_RE: re.Pattern[str] = re.compile(r"^[0-9]+$")


@dataclass(frozen=True)
class ShellSegment:
    """One simple command extracted from a POSIX shell command line."""

    tokens: tuple[str, ...]
    env_assignments: tuple[tuple[str, str], ...]
    pipeline_index: int
    # List/pipe connector preceding this segment: "", "&&", "||", ";", "\n", "|", "&".
    connector_before: str
    has_redirect: bool
    has_expansion: bool
    has_background_op: bool


@dataclass(frozen=True)
class _LexItem:
    kind: str  # "WORD" | "OP" | "REDIR"
    text: str
    has_expansion: bool = False


def _scan_command_subst(cmd: str, start_idx: int) -> int | None:
    """Scan a `$(...)` substitution starting at `$`; return index past closing `)` or None."""
    n: int = len(cmd)
    i: int = start_idx + 2  # past "$("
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


def _lex(cmd: str) -> list[_LexItem] | None:
    items: list[_LexItem] = []
    n: int = len(cmd)
    i: int = 0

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
            items.append(_LexItem(kind="OP", text="\n"))
            i += 1
            continue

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
            if ch == ">" and i + 1 < n and cmd[i + 1] in (">", "&", "|"):
                items.append(_LexItem(kind="REDIR", text=cmd[i : i + 2]))
                i += 2
            elif ch == "<" and i + 1 < n and cmd[i + 1] == "<":
                if i + 2 < n and cmd[i + 2] in ("<", "-"):
                    items.append(_LexItem(kind="REDIR", text=cmd[i : i + 3]))
                    i += 3
                else:
                    items.append(_LexItem(kind="REDIR", text="<<"))
                    i += 2
            elif ch == "<" and i + 1 < n and cmd[i + 1] == "&":
                items.append(_LexItem(kind="REDIR", text="<&"))
                i += 2
            elif ch == "<" and i + 1 < n and cmd[i + 1] == "(":
                # Process substitution <(...) is treated as an expansion word.
                end_ps = _scan_command_subst(cmd, i)
                if end_ps is None:
                    return None
                items.append(
                    _LexItem(kind="WORD", text=cmd[i:end_ps], has_expansion=True)
                )
                i = end_ps
            else:
                items.append(_LexItem(kind="REDIR", text=ch))
                i += 1
            continue

        # Scan a word token (may contain quoted spans, escapes, and substitutions).
        buf: list[str] = []
        word_has_expansion: bool = False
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
                    if dc == "$":
                        if i + 1 < n and cmd[i + 1] == "(":
                            end_sub = _scan_command_subst(cmd, i)
                            if end_sub is None:
                                return None
                            buf.append(cmd[i:end_sub])
                            word_has_expansion = True
                            i = end_sub
                            continue
                        if i + 1 < n and (
                            cmd[i + 1].isalpha()
                            or cmd[i + 1] in ("_", "{", "?", "!", "$", "@", "*", "#")
                            or cmd[i + 1].isdigit()
                        ):
                            word_has_expansion = True
                        buf.append(dc)
                        i += 1
                        continue
                    if dc == "`":
                        end_bt = _scan_backtick(cmd, i)
                        if end_bt is None:
                            return None
                        buf.append(cmd[i:end_bt])
                        word_has_expansion = True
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

            if c == "$":
                if i + 1 < n and cmd[i + 1] == "(":
                    end_sub = _scan_command_subst(cmd, i)
                    if end_sub is None:
                        return None
                    buf.append(cmd[i:end_sub])
                    word_has_expansion = True
                    i = end_sub
                    continue
                if i + 1 < n and (
                    cmd[i + 1].isalpha()
                    or cmd[i + 1] in ("_", "{", "?", "!", "$", "@", "*", "#")
                    or cmd[i + 1].isdigit()
                ):
                    word_has_expansion = True
                buf.append(c)
                i += 1
                continue

            if c == "`":
                end_bt = _scan_backtick(cmd, i)
                if end_bt is None:
                    return None
                buf.append(cmd[i:end_bt])
                word_has_expansion = True
                i = end_bt
                continue

            buf.append(c)
            i += 1

        if buf or word_had_quote:
            items.append(
                _LexItem(
                    kind="WORD",
                    text="".join(buf),
                    has_expansion=word_has_expansion,
                )
            )

    return items


def parse_shell_segments(command_line: str) -> tuple[ShellSegment, ...] | None:
    """Parse a POSIX shell command line into simple command segments.

    Returns None when quotes, escapes, or substitutions are syntactically unbalanced.
    Never splits on operators inside single/double quotes, backslash escapes, or
    $(...) / `...` substitutions. Marks has_background_op=True only for standalone '&'
    (not '&&' or fd redirects like '2>&1', '>&2', '&>').
    """
    if not command_line or not command_line.strip():
        return ()

    items: list[_LexItem] | None = _lex(command_line)
    if items is None:
        return None

    segments: list[ShellSegment] = []
    cur_words: list[str] = []
    cur_env: list[tuple[str, str]] = []
    cur_redirect: bool = False
    cur_expansion: bool = False
    connector_before: str = ""
    pipeline_idx: int = 0
    expect_redir_target: bool = False

    def flush(trailing_op: str) -> None:
        nonlocal cur_words, cur_env, cur_redirect, cur_expansion, connector_before, pipeline_idx
        has_bg: bool = trailing_op == "&"
        if cur_words or cur_env or cur_redirect or has_bg:
            segments.append(
                ShellSegment(
                    tokens=tuple(cur_words),
                    env_assignments=tuple(cur_env),
                    pipeline_index=pipeline_idx,
                    connector_before=connector_before,
                    has_redirect=cur_redirect,
                    has_expansion=cur_expansion,
                    has_background_op=has_bg,
                )
            )
            if trailing_op != "|":
                pipeline_idx += 1
        cur_words = []
        cur_env = []
        cur_redirect = False
        cur_expansion = False
        connector_before = trailing_op

    for item in items:
        if item.kind == "OP":
            expect_redir_target = False
            flush(item.text)
            continue

        if item.kind == "REDIR":
            cur_redirect = True
            expect_redir_target = True
            continue

        # item.kind == "WORD"
        if item.has_expansion:
            cur_expansion = True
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
