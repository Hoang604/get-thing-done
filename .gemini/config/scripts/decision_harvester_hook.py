#!/usr/bin/env python3
import hashlib
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterator, Sequence

try:
    import fcntl
except ImportError:
    fcntl = None

_YAML_UNLOADED: object = object()
_yaml_module: object = _YAML_UNLOADED


def _load_yaml_module() -> object:
    global _yaml_module
    if _yaml_module is _YAML_UNLOADED:
        try:
            import yaml as _imported_yaml

            _yaml_module = _imported_yaml
        except ImportError:
            _yaml_module = None
    return _yaml_module


SCRIPT_DIR: Path = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from compact_threshold_tracker import (
    DEFAULT_STATE_DIR as DEFAULT_COMPACT_STATE_DIR,
    DEFAULT_THRESHOLDS_FILE,
    ConversationTokenState,
    TranscriptActiveView,
    conversation_state_lock,
    parse_non_negative_int,
    resolve_transcript_file,
    sanitize_id,
    sync_conversation_and_thresholds,
)

DEFAULT_STATE_DIR: Path = Path("/tmp/agy_decision_harvester_state")
DEFAULT_STATUSLINE_DIR: Path = Path("/tmp/agy_statusline")
DEFAULT_CONFIG_REL_PATH: str = ".gtd/config.yml"
ALT_CONFIG_REL_PATH: str = ".gtd/config.yaml"
DEFAULT_DECISIONS_REL_DIR: str = ".gtd/decisions"
DEFAULT_EVERY_N_MESSAGES: int = 5

MANAGED_BLOCK_START: str = "<!-- GTD-DECISIONS:START -->"
MANAGED_BLOCK_END: str = "<!-- GTD-DECISIONS:END -->"

FRONTMATTER_RE: re.Pattern[str] = re.compile(
    r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|\Z)", re.DOTALL
)
SLOT_LINE_RE: re.Pattern[str] = re.compile(
    r"^[ \t]*\{\{([a-zA-Z0-9_]+)\}\}[ \t]*\r?\n?", re.MULTILINE
)
INLINE_SLOT_RE: re.Pattern[str] = re.compile(r"\{\{([a-zA-Z0-9_]+)\}\}")
BLOCK_SCALAR_INDICATORS: frozenset[str] = frozenset(
    {"|", "|-", "|+", ">", ">-", ">+"}
)
LEADING_WHEN_RE: re.Pattern[str] = re.compile(
    r"^(?:\*\*)?when(?:\*\*)?(?:\s*:)?\s+", re.IGNORECASE
)

FULL_SECTION_ORDER: tuple[str, ...] = (
    "header",
    "what_to_capture",
    "partitioning",
    "file_contract",
)

REMINDER_SECTION_ORDER: tuple[str, ...] = (
    "header",
    "reminder",
)


def default_full_sections(decisions_dir: str) -> dict[str, str]:
    clean_dir: str = decisions_dir.rstrip("/")
    return {
        "header": (
            "Handle the following decision sync alongside your current task "
            "without referencing this hook."
        ),
        "what_to_capture": (
            f"### 1. Inclusion Principle (`{clean_dir}/`)\n"
            f"An item belongs in `{clean_dir}/` if and only if it satisfies both conditions:\n"
            "1. **User origin**: The user directly stated it or explicitly confirmed "
            "an option for it (not code details, structures, or conclusions introduced "
            "by the agent on its own).\n"
            "2. **Beyond-code future constraint**: It constrains or keeps open a direction "
            "for future work beyond the current task, in a way a fresh run reading only "
            "the current codebase cannot know or guarantee to preserve.\n\n"
            f"**When** evaluating whether to update `{clean_dir}/` in this turn, first list "
            "each candidate user statement or confirmation since the last sync individually "
            "(never grouped), rule on both conditions (`Keep` with the user quote/confirmation, "
            "or `Drop`), and omit every item that fails either condition or is already accurately "
            f"recorded in `{clean_dir}/`. **When** no `Keep` item remains, stop and touch nothing "
            f"in `{clean_dir}/`. **When** items remain, state to the user each decision being "
            f"added or updated, its target `{clean_dir}/<topic>.md` file, and whether it enters "
            "`Confirmed` or `Unconfirmed` before writing.\n"
            "{{extra_capture_rules}}"
        ),
        "partitioning": (
            f"### 2. Partitioning (`{clean_dir}/<topic>.md`)\n"
            f"Current `{clean_dir}/` snapshot (complete list on disk — no need to list "
            "the directory; read a matching file before deduplicating or editing it "
            "since `when` does not summarize its decisions):\n\n"
            "{{existing_decisions}}\n\n"
            "Route each `Keep` item individually by matching its trigger context against each "
            "existing file's frontmatter `when` condition:\n"
            "- **When** an existing file covers the same work area, read it first, omit "
            "items already accurately recorded there, update that file in place, remove any "
            "prior entry reversed or superseded by the user's latest ruling, and adjust its "
            "`when` condition if the trigger boundary changed (or repair it if missing).\n"
            "- **When** no existing file covers that work area without widening an unrelated "
            f"topic, create a new `{clean_dir}/<topic>.md` file.\n\n"
            "{{partition_hints}}"
        ),
        "file_contract": (
            "### 3. File Contract\n"
            f"Write each `{clean_dir}/<topic>.md` file to this structure:\n\n"
            "```markdown\n"
            "---\n"
            'when: "modifying order pricing or discount calculation"\n'
            "---\n\n"
            "## Confirmed\n"
            "- Compute discounts on integer minor units; never round intermediate line totals.\n\n"
            "## Unconfirmed\n"
            "- Keep promo stacking open for future checkout campaigns.\n"
            "```\n\n"
            "Construct every entry strictly from the `Keep` items and the user's terms:\n"
            "- Write `when` solely as the observable task, subsystem, or boundary condition "
            "that a future run can see **before** opening the file—continuing directly after "
            "`When ` without repeating `When` and without summarizing any settled decision, "
            "rule, or implementation detail inside the file.\n"
            "- Place finalized choices under `## Confirmed`, and directions the user left "
            "open under `## Unconfirmed`.\n"
            "- **When** the user's statement points to an earlier conversation item, replace "
            "the pointer with that item's content and location so a cold read stands alone.\n"
            "- **When** the user names a set or category for future work to act on, keep the "
            "category in the user's own words with where its members live, leaving member "
            "enumeration to future runs.\n"
            "- Include only concepts, targets, and conditions present in the user's "
            "statement/confirmation or its expanded reference.\n"
            "{{extra_file_rules}}"
        ),
    }


def default_reminder_sections(decisions_dir: str) -> dict[str, str]:
    clean_dir: str = decisions_dir.rstrip("/")
    return {
        "header": (
            "Handle the following decision sync alongside your current task "
            "without referencing this hook."
        ),
        "reminder": (
            "Check user statements and confirmations since the last sync individually "
            "against both tests: (1) **User origin** (directly stated or confirmed by the "
            "user) and (2) **Beyond-code future constraint** (constrains or keeps open "
            "future work in a way reading the codebase alone cannot guarantee). "
            f"**When** none pass, do nothing. **When** items pass, route each against the "
            f"complete `{clean_dir}/` snapshot below (no need to list the directory; read any "
            "matching file first to skip already-recorded items or remove superseded "
            "entries), state each decision being added or updated, its target "
            f"`{clean_dir}/<topic>.md`, and `Confirmed`/`Unconfirmed` before writing "
            "(updating `when` if shifted or missing, or creating a new file rather than "
            "widening an unrelated topic), keep `when` strictly an observable pre-read "
            "trigger without summarizing the decisions inside, expand pointers for a cold "
            "read, keep open categories unenumerated in the user's words, and write only "
            "what came from the user.\n\n"
            "{{existing_decisions}}\n\n"
            "{{extra_reminder_rules}}"
        ),
    }


@dataclass(frozen=True)
class DecisionHarvesterConfig:
    enabled: bool = False
    every_n_messages: int = DEFAULT_EVERY_N_MESSAGES
    decisions_dir: str = DEFAULT_DECISIONS_REL_DIR
    replace_full: dict[str, str] = field(default_factory=dict)
    replace_reminder: dict[str, str] = field(default_factory=dict)
    inject_slots: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DecisionHarvesterState:
    conversation_id: str
    messages_since_cycle_start: int = 0
    injected_in_cycle: bool = False
    last_planner_turn: int = -1
    decisions_fingerprint: str = ""
    workspace_root: str = ""


@dataclass(frozen=True)
class DecisionFileEntry:
    rel_path: str
    # None when an existing .md file in decisions_dir lacks valid frontmatter `when`.
    when: str | None
    age_days: int = 0


@contextmanager
def harvester_state_lock(state_dir: Path, lock_name: str) -> Iterator[None]:
    clean_name: str = sanitize_id(lock_name)
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        lock_file: Path = state_dir / f"{clean_name}.lock"
        with open(lock_file, "a", encoding="utf-8") as f:
            if fcntl is not None:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except Exception:
        yield


def _parse_simple_yaml_mapping(text: str) -> dict[str, object]:
    yaml_mod: object = _load_yaml_module()
    if yaml_mod is not None:
        safe_load: object = getattr(yaml_mod, "safe_load", None)
        if callable(safe_load):
            try:
                loaded: object = safe_load(text)
                if isinstance(loaded, dict):
                    return {str(k): v for k, v in loaded.items()}
            except Exception:
                pass

    result: dict[str, object] = {}
    lines: list[str] = text.splitlines()
    idx: int = 0
    while idx < len(lines):
        raw_line: str = lines[idx]
        stripped: str = raw_line.strip()
        idx += 1
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        if raw_line[0].isspace():
            continue
        key, raw_val = stripped.split(":", 1)
        clean_key: str = key.strip()
        val_stripped: str = raw_val.strip()
        if not clean_key:
            continue
        if val_stripped in BLOCK_SCALAR_INDICATORS:
            block_lines: list[str] = []
            while idx < len(lines):
                cont_line: str = lines[idx]
                if cont_line.strip() and not cont_line[0].isspace():
                    break
                if cont_line.strip():
                    block_lines.append(cont_line.strip())
                idx += 1
            if block_lines:
                result[clean_key] = " ".join(block_lines)
            continue
        clean_val: str = val_stripped.strip("\"'")
        if clean_val.lower() == "true":
            result[clean_key] = True
        elif clean_val.lower() == "false":
            result[clean_key] = False
        elif clean_val.isdigit():
            result[clean_key] = int(clean_val)
        else:
            result[clean_key] = clean_val
    return result


def _extract_str_dict(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, (str, int, float, bool)):
            out[k] = str(v)
    return out


def load_harvester_config(workspace_root: Path) -> DecisionHarvesterConfig:
    cfg_path: Path = workspace_root / DEFAULT_CONFIG_REL_PATH
    if not cfg_path.is_file():
        alt_path: Path = workspace_root / ALT_CONFIG_REL_PATH
        if alt_path.is_file():
            cfg_path = alt_path
        else:
            return DecisionHarvesterConfig(enabled=False)

    try:
        raw_text: str = cfg_path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return DecisionHarvesterConfig(enabled=False)

    parsed: dict[str, object] = _parse_simple_yaml_mapping(raw_text)
    enabled_raw: object = parsed.get("enabled")
    enabled: bool = enabled_raw is True

    n_raw: object = parsed.get(
        "every_n_messages",
        parsed.get("interval", parsed.get("n_messages", DEFAULT_EVERY_N_MESSAGES)),
    )
    every_n: int = parse_non_negative_int(n_raw, DEFAULT_EVERY_N_MESSAGES)
    if every_n < 1:
        every_n = DEFAULT_EVERY_N_MESSAGES

    decisions_dir_raw: object = parsed.get("decisions_dir")
    decisions_dir: str = (
        decisions_dir_raw.strip()
        if isinstance(decisions_dir_raw, str) and decisions_dir_raw.strip()
        else DEFAULT_DECISIONS_REL_DIR
    )

    replace_full: dict[str, str] = _extract_str_dict(parsed.get("replace_full"))
    replace_reminder: dict[str, str] = _extract_str_dict(parsed.get("replace_reminder"))
    inject_slots: dict[str, str] = _extract_str_dict(parsed.get("inject"))

    prompt_obj: object = parsed.get("prompt")
    if isinstance(prompt_obj, dict):
        replace_obj: object = prompt_obj.get("replace")
        if isinstance(replace_obj, dict):
            replace_full.update(_extract_str_dict(replace_obj.get("full")))
            replace_reminder.update(_extract_str_dict(replace_obj.get("reminder")))
        inject_slots.update(_extract_str_dict(prompt_obj.get("inject")))

    return DecisionHarvesterConfig(
        enabled=enabled,
        every_n_messages=every_n,
        decisions_dir=decisions_dir,
        replace_full=replace_full,
        replace_reminder=replace_reminder,
        inject_slots=inject_slots,
    )


def _apply_slots(text: str, slots: dict[str, str]) -> str:
    def replace_line_slot(match: re.Match[str]) -> str:
        slot_name: str = match.group(1)
        val: str = slots.get(slot_name, "").strip()
        if not val:
            return ""
        newline: str = "\n" if match.group(0).endswith("\n") else ""
        return f"{val}{newline}"

    after_line_slots: str = SLOT_LINE_RE.sub(replace_line_slot, text)

    def replace_inline_slot(match: re.Match[str]) -> str:
        slot_name: str = match.group(1)
        return slots.get(slot_name, "").strip()

    return INLINE_SLOT_RE.sub(replace_inline_slot, after_line_slots).strip()


def render_existing_decisions_summary(
    entries: Sequence[DecisionFileEntry],
    decisions_dir: str = DEFAULT_DECISIONS_REL_DIR,
) -> str:
    clean_dir: str = decisions_dir.rstrip("/")
    if not entries:
        return f"Existing decision files in `{clean_dir}/` (0): none."
    lines: list[str] = [f"Existing decision files in `{clean_dir}/` ({len(entries)}):"]
    for entry in entries:
        age_suffix: str = f" (updated {entry.age_days}d ago)" if entry.age_days >= 1 else ""
        if entry.when is not None:
            lines.append(
                f"- `{entry.rel_path}`{age_suffix} — `when`: {json.dumps(entry.when, ensure_ascii=False)}"
            )
        else:
            lines.append(
                f"- `{entry.rel_path}`{age_suffix} — missing valid `when` frontmatter"
            )
    return "\n".join(lines)


def _build_effective_slots(
    config: DecisionHarvesterConfig,
    entries: Sequence[DecisionFileEntry],
) -> dict[str, str]:
    return {
        "existing_decisions": render_existing_decisions_summary(
            entries, config.decisions_dir
        ),
        "existing_decisions_count": str(len(entries)),
        **config.inject_slots,
    }


def build_full_prompt(
    config: DecisionHarvesterConfig,
    entries: Sequence[DecisionFileEntry] = (),
) -> str:
    sections: dict[str, str] = default_full_sections(config.decisions_dir)
    slots: dict[str, str] = _build_effective_slots(config, entries)
    assembled_parts: list[str] = []

    for sec_name in FULL_SECTION_ORDER:
        raw_section: str = (
            config.replace_full[sec_name]
            if sec_name in config.replace_full
            else sections[sec_name]
        )
        rendered: str = _apply_slots(raw_section, slots)
        if rendered:
            assembled_parts.append(rendered)

    for extra_sec_name, extra_sec_body in config.replace_full.items():
        if extra_sec_name not in FULL_SECTION_ORDER:
            rendered_extra: str = _apply_slots(extra_sec_body, slots)
            if rendered_extra:
                assembled_parts.append(rendered_extra)

    body: str = "\n\n".join(assembled_parts)
    return f"<critical_instructions>\n{body}\n</critical_instructions>"


def build_reminder_prompt(
    config: DecisionHarvesterConfig,
    entries: Sequence[DecisionFileEntry] = (),
) -> str:
    sections: dict[str, str] = default_reminder_sections(config.decisions_dir)
    slots: dict[str, str] = _build_effective_slots(config, entries)
    assembled_parts: list[str] = []

    for sec_name in REMINDER_SECTION_ORDER:
        raw_section: str = (
            config.replace_reminder[sec_name]
            if sec_name in config.replace_reminder
            else sections[sec_name]
        )
        rendered: str = _apply_slots(raw_section, slots)
        if rendered:
            assembled_parts.append(rendered)

    for extra_sec_name, extra_sec_body in config.replace_reminder.items():
        if extra_sec_name not in REMINDER_SECTION_ORDER:
            rendered_extra: str = _apply_slots(extra_sec_body, slots)
            if rendered_extra:
                assembled_parts.append(rendered_extra)

    body: str = "\n\n".join(assembled_parts)
    return f"<critical_instructions>\n{body}\n</critical_instructions>"


def extract_decision_when(md_file: Path) -> str | None:
    if not md_file.is_file():
        return None
    try:
        head_text: str = md_file.read_text(encoding="utf-8", errors="ignore")[:8192]
    except Exception:
        return None

    fm_match: re.Match[str] | None = FRONTMATTER_RE.match(head_text)
    if fm_match is None:
        return None

    fm_dict: dict[str, object] = _parse_simple_yaml_mapping(fm_match.group(1))
    when_raw: object = fm_dict.get("when")
    if isinstance(when_raw, str):
        collapsed: str = " ".join(when_raw.strip().splitlines()).strip()
        collapsed = LEADING_WHEN_RE.sub("", collapsed).strip()
        collapsed = collapsed.rstrip("., ").strip()
        if collapsed:
            return collapsed
    return None


def collect_decision_entries(
    workspace_root: Path,
    decisions_rel_dir: str = DEFAULT_DECISIONS_REL_DIR,
    *,
    now_ts: float | None = None,
) -> list[DecisionFileEntry]:
    decisions_dir: Path = workspace_root / decisions_rel_dir
    if not decisions_dir.is_dir():
        return []

    ref_ts: float = time.time() if now_ts is None else now_ts
    entries: list[DecisionFileEntry] = []
    for md_file in sorted(decisions_dir.glob("*.md")):
        if not md_file.is_file():
            continue
        when_cond: str | None = extract_decision_when(md_file)
        rel_path: str = md_file.relative_to(workspace_root).as_posix()
        age_days: int = 0
        try:
            delta_sec: float = ref_ts - md_file.stat().st_mtime
            if delta_sec >= 86400.0:
                age_days = int(delta_sec // 86400.0)
        except OSError:
            age_days = 0
        entries.append(
            DecisionFileEntry(rel_path=rel_path, when=when_cond, age_days=age_days)
        )
    return entries


def compute_decisions_fingerprint(
    workspace_root: Path, decisions_rel_dir: str = DEFAULT_DECISIONS_REL_DIR
) -> str:
    decisions_dir: Path = workspace_root / decisions_rel_dir
    hasher = hashlib.sha256()
    if decisions_dir.is_dir():
        for md_file in sorted(decisions_dir.glob("*.md")):
            if not md_file.is_file():
                continue
            try:
                stat = md_file.stat()
                when_val: str | None = extract_decision_when(md_file)
                when_salt: str = when_val if when_val is not None else ""
                hasher.update(
                    f"{md_file.name}:{stat.st_mtime_ns}:{stat.st_size}:{when_salt}\n".encode(
                        "utf-8"
                    )
                )
            except Exception:
                continue
    return hasher.hexdigest()


def resolve_target_rules_file(workspace_root: Path) -> Path:
    gemini_md: Path = workspace_root / "GEMINI.md"
    if gemini_md.is_file():
        return gemini_md
    agents_md: Path = workspace_root / "AGENTS.md"
    if agents_md.is_file():
        return agents_md
    return gemini_md


def render_managed_decisions_block(entries: Sequence[DecisionFileEntry]) -> str:
    lines: list[str] = [
        MANAGED_BLOCK_START,
        "## System Decisions",
        "",
    ]
    for entry in entries:
        if entry.when is None:
            continue
        lines.append(
            f"- **When** {entry.when}, read [`{entry.rel_path}`]({entry.rel_path}) before acting."
        )
    lines.append(MANAGED_BLOCK_END)
    return "\n".join(lines)


def sync_decisions_index(
    workspace_root: Path, decisions_rel_dir: str = DEFAULT_DECISIONS_REL_DIR
) -> Path | None:
    entries: list[DecisionFileEntry] = [
        entry
        for entry in collect_decision_entries(workspace_root, decisions_rel_dir)
        if entry.when is not None
    ]
    target_file: Path = resolve_target_rules_file(workspace_root)
    existing_exists: bool = target_file.is_file()

    if not entries and not existing_exists:
        return None

    existing_content: str = ""
    if existing_exists:
        try:
            existing_content = target_file.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            return None

    block_pattern: re.Pattern[str] = re.compile(
        re.escape(MANAGED_BLOCK_START) + r".*?" + re.escape(MANAGED_BLOCK_END),
        re.DOTALL,
    )
    has_existing_block: bool = bool(block_pattern.search(existing_content))

    if not entries:
        if not has_existing_block:
            return None
        new_content: str = block_pattern.sub("", existing_content).rstrip() + "\n"
        if new_content == "\n":
            new_content = ""
    else:
        rendered_block: str = render_managed_decisions_block(entries)
        if has_existing_block:
            new_content = block_pattern.sub(
                lambda _: rendered_block, existing_content, count=1
            )
        elif existing_content.strip():
            new_content = existing_content.rstrip() + "\n\n" + rendered_block + "\n"
        else:
            new_content = rendered_block + "\n"

    if new_content != existing_content or not existing_exists:
        try:
            target_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_file: Path = target_file.with_suffix(target_file.suffix + ".tmp")
            tmp_file.write_text(new_content, encoding="utf-8")
            os.replace(tmp_file, target_file)
        except Exception:
            return None

    return target_file


def load_harvester_state(state_dir: Path, conv_id: str) -> DecisionHarvesterState:
    clean_id: str = sanitize_id(conv_id)
    state_file: Path = state_dir / f"{clean_id}.json"
    if not state_file.is_file():
        return DecisionHarvesterState(conversation_id=clean_id)
    try:
        raw: object = json.loads(
            state_file.read_text(encoding="utf-8", errors="ignore")
        )
    except Exception:
        return DecisionHarvesterState(conversation_id=clean_id)

    if not isinstance(raw, dict):
        return DecisionHarvesterState(conversation_id=clean_id)

    msgs: int = parse_non_negative_int(raw.get("messages_since_cycle_start"), 0)
    injected_raw: object = raw.get("injected_in_cycle")
    injected: bool = injected_raw is True
    last_turn_raw: object = raw.get("last_planner_turn")
    last_turn: int = (
        last_turn_raw
        if isinstance(last_turn_raw, int) and not isinstance(last_turn_raw, bool)
        else -1
    )
    fp_raw: object = raw.get("decisions_fingerprint")
    fp: str = fp_raw if isinstance(fp_raw, str) else ""
    ws_raw: object = raw.get("workspace_root")
    ws_root: str = ws_raw.strip() if isinstance(ws_raw, str) else ""

    return DecisionHarvesterState(
        conversation_id=clean_id,
        messages_since_cycle_start=msgs,
        injected_in_cycle=injected,
        last_planner_turn=last_turn,
        decisions_fingerprint=fp,
        workspace_root=ws_root,
    )


def save_harvester_state(state_dir: Path, state: DecisionHarvesterState) -> None:
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        state_file: Path = state_dir / f"{state.conversation_id}.json"
        payload: dict[str, object] = asdict(state)
        tmp_file: Path = state_file.with_suffix(".json.tmp")
        tmp_file.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        os.replace(tmp_file, state_file)
    except Exception:
        pass


def is_explicit_user_message_step(step: dict[str, object]) -> bool:
    if step.get("type") != "USER_INPUT":
        return False
    if step.get("source") != "USER_EXPLICIT":
        return False
    content_obj: object = step.get("content")
    if not isinstance(content_obj, str):
        return False
    stripped: str = content_obj.strip()
    if not stripped:
        return False
    if (
        stripped == "/compact"
        or stripped.startswith("/compact ")
        or "<CONTEXT_SUMMARY>" in stripped
        or "<SYSTEM_MESSAGE>" in stripped
    ):
        return False
    return True


def count_user_messages_since(
    transcript_path: str,
    after_line: int,
    active_view: TranscriptActiveView | None = None,
) -> tuple[int, int]:
    """Return (new_user_msgs, new_last_scanned_line)."""
    if active_view is not None:
        new_user_msgs: int = 0
        cur_line: int = after_line
        for entry in active_view.steps:
            if entry.line_idx <= after_line:
                continue
            cur_line = max(cur_line, entry.line_idx)
            if is_explicit_user_message_step(entry.step):
                new_user_msgs += 1
        return new_user_msgs, cur_line

    target_file: Path | None = resolve_transcript_file(transcript_path)
    if target_file is None:
        return 0, after_line

    try:
        with open(target_file, "r", encoding="utf-8", errors="ignore") as f:
            lines: list[str] = f.readlines()
    except Exception:
        return 0, after_line

    new_user_msgs = 0
    cur_line = after_line

    for line_idx, raw_line in enumerate(lines, 1):
        if line_idx <= after_line:
            continue
        line_str: str = raw_line.strip()
        if not line_str:
            continue
        try:
            step: object = json.loads(line_str)
        except Exception:
            continue
        if not isinstance(step, dict):
            continue

        cur_line = max(cur_line, line_idx)
        if is_explicit_user_message_step(step):
            new_user_msgs += 1

    return new_user_msgs, cur_line


TOOL_PATH_KEYS: tuple[str, ...] = (
    "Path",
    "Cwd",
    "DirectoryPath",
    "SearchPath",
    "TargetFile",
    "FilePath",
)


def _extract_workspace_paths_from_dict(obj: dict[str, object]) -> list[Path]:
    out: list[Path] = []
    ws_paths_obj: object = obj.get("workspacePaths")
    if isinstance(ws_paths_obj, list):
        for item in ws_paths_obj:
            if isinstance(item, str) and item.strip():
                out.append(Path(os.path.expanduser(item.strip())))
    for key in ("workspacePath", "cwd", "project_dir", "current_dir"):
        val: object = obj.get(key)
        if isinstance(val, str) and val.strip():
            out.append(Path(os.path.expanduser(val.strip())))
    ws_obj: object = obj.get("workspace")
    if isinstance(ws_obj, dict):
        for ws_key in ("project_dir", "current_dir"):
            ws_val: object = ws_obj.get(ws_key)
            if isinstance(ws_val, str) and ws_val.strip():
                out.append(Path(os.path.expanduser(ws_val.strip())))
    return out


def _extract_statusline_workspace_candidates(
    statusline_dir: Path, clean_conv_id: str
) -> list[Path]:
    if not clean_conv_id or clean_conv_id == "default":
        return []
    conv_dir: Path = statusline_dir / clean_conv_id
    if not conv_dir.is_dir():
        return []

    json_files: list[Path] = []
    latest_file: Path = conv_dir / "latest.json"
    if latest_file.is_file():
        json_files.append(latest_file)

    turn_files: list[tuple[int, Path]] = []
    for child in conv_dir.iterdir():
        if not child.is_dir() or not child.name.startswith("turn-"):
            continue
        turn_num: int = parse_non_negative_int(child.name[5:], -1)
        candidate_file: Path = child / "statusline_input.json"
        if candidate_file.is_file():
            turn_files.append((turn_num, candidate_file))

    turn_files.sort(key=lambda item: item[0], reverse=True)
    if turn_files:
        json_files.append(turn_files[0][1])

    out: list[Path] = []
    for jf in json_files:
        try:
            parsed: object = json.loads(
                jf.read_text(encoding="utf-8", errors="ignore")
            )
            if isinstance(parsed, dict):
                out.extend(_extract_workspace_paths_from_dict(parsed))
        except Exception:
            continue
    return out


def _extract_workspace_candidates_from_steps(
    steps: Sequence[dict[str, object]],
) -> list[Path]:
    out: list[Path] = []
    for step in reversed(steps[-200:]):
        tool_calls_obj: object = step.get("tool_calls")
        if not isinstance(tool_calls_obj, list):
            continue
        for tc in reversed(tool_calls_obj):
            if not isinstance(tc, dict):
                continue
            args_obj: object = tc.get("args", tc.get("arguments"))
            if isinstance(args_obj, str):
                try:
                    args_obj = json.loads(args_obj)
                except Exception:
                    args_obj = None
            if not isinstance(args_obj, dict):
                continue
            for arg_key in TOOL_PATH_KEYS:
                arg_val: object = args_obj.get(arg_key)
                if isinstance(arg_val, str) and arg_val.strip():
                    p: Path = Path(os.path.expanduser(arg_val.strip()))
                    out.append(p if p.is_dir() else p.parent)
    return out


def _extract_transcript_workspace_candidates(
    transcript_path: str,
    active_view: TranscriptActiveView | None = None,
) -> list[Path]:
    if active_view is not None:
        return _extract_workspace_candidates_from_steps(
            [entry.step for entry in active_view.steps]
        )
    target_file: Path | None = resolve_transcript_file(transcript_path)
    if target_file is None:
        return []
    try:
        with open(target_file, "r", encoding="utf-8", errors="ignore") as f:
            lines: list[str] = f.readlines()
    except Exception:
        return []

    parsed_steps: list[dict[str, object]] = []
    for raw_line in lines[-200:]:
        line_str: str = raw_line.strip()
        if not line_str:
            continue
        try:
            step: object = json.loads(line_str)
        except Exception:
            continue
        if isinstance(step, dict):
            parsed_steps.append(step)
    return _extract_workspace_candidates_from_steps(parsed_steps)


def _find_gtd_root(candidates: Sequence[Path]) -> Path | None:
    for start_path in candidates:
        try:
            curr: Path = start_path.resolve()
        except Exception:
            continue
        for ancestor in (curr, *curr.parents):
            if (ancestor / ".gtd").is_dir():
                return ancestor
    return None


def resolve_workspace_root(
    payload: dict[str, object],
    fallback_root: Path | None = None,
    state_dir: Path = DEFAULT_STATE_DIR,
    statusline_dir: Path = DEFAULT_STATUSLINE_DIR,
    active_view: TranscriptActiveView | None = None,
) -> Path:
    base: Path = fallback_root if fallback_root is not None else Path.cwd()
    early_candidates: list[Path] = []

    early_candidates.extend(_extract_workspace_paths_from_dict(payload))

    tool_call_obj: object = payload.get("toolCall")
    if isinstance(tool_call_obj, dict):
        args_obj: object = tool_call_obj.get("args")
        if isinstance(args_obj, dict):
            for arg_key in TOOL_PATH_KEYS:
                arg_val: object = args_obj.get(arg_key)
                if isinstance(arg_val, str) and arg_val.strip():
                    p: Path = Path(os.path.expanduser(arg_val.strip()))
                    early_candidates.append(p if p.is_dir() else p.parent)

    conv_id_obj: object = payload.get("conversationId")
    clean_conv_id: str = sanitize_id(
        conv_id_obj if isinstance(conv_id_obj, str) else "default"
    )
    if clean_conv_id and clean_conv_id != "default":
        prior_state: DecisionHarvesterState = load_harvester_state(
            state_dir, clean_conv_id
        )
        if prior_state.workspace_root:
            early_candidates.append(
                Path(os.path.expanduser(prior_state.workspace_root))
            )
        early_candidates.extend(
            _extract_statusline_workspace_candidates(
                statusline_dir, clean_conv_id
            )
        )

    matched: Path | None = _find_gtd_root(early_candidates)
    if matched is not None:
        return matched

    transcript_obj: object = payload.get("transcriptPath")
    if active_view is not None or (
        isinstance(transcript_obj, str) and transcript_obj.strip()
    ):
        transcript_candidates: list[Path] = _extract_transcript_workspace_candidates(
            transcript_obj.strip() if isinstance(transcript_obj, str) else "",
            active_view=active_view,
        )
        matched_t: Path | None = _find_gtd_root(transcript_candidates)
        if matched_t is not None:
            return matched_t

    matched_base: Path | None = _find_gtd_root((base,))
    if matched_base is not None:
        return matched_base
    return base.resolve()


def evaluate_session_start(
    conv_id: str,
    workspace_root: Path,
    state_dir: Path = DEFAULT_STATE_DIR,
) -> dict[str, object]:
    """Sync decisions index on cold new-session prefix before the first model call."""
    config: DecisionHarvesterConfig = load_harvester_config(workspace_root)
    decisions_dir: Path = workspace_root / config.decisions_dir
    if not config.enabled and not decisions_dir.is_dir():
        return {"injectSteps": []}

    clean_conv_id: str = sanitize_id(conv_id or "default")
    resolved_ws: str = str(workspace_root.resolve())
    with harvester_state_lock(state_dir, clean_conv_id):
        state: DecisionHarvesterState = load_harvester_state(state_dir, clean_conv_id)
        current_fp: str = compute_decisions_fingerprint(
            workspace_root, config.decisions_dir
        )
        sync_decisions_index(workspace_root, config.decisions_dir)
        updated_state: DecisionHarvesterState = DecisionHarvesterState(
            conversation_id=clean_conv_id,
            messages_since_cycle_start=state.messages_since_cycle_start,
            injected_in_cycle=state.injected_in_cycle,
            last_planner_turn=state.last_planner_turn,
            decisions_fingerprint=current_fp,
            workspace_root=resolved_ws,
        )
        save_harvester_state(state_dir, updated_state)
    return {"injectSteps": []}


def evaluate_pre_invocation(
    conv_id: str,
    transcript_path: str,
    workspace_root: Path,
    state_dir: Path = DEFAULT_STATE_DIR,
    compact_state: ConversationTokenState | None = None,
    active_view: TranscriptActiveView | None = None,
    now_ts: float | None = None,
) -> dict[str, object]:
    config: DecisionHarvesterConfig = load_harvester_config(workspace_root)
    if not config.enabled:
        return {"injectSteps": []}

    clean_conv_id: str = sanitize_id(conv_id or "default")
    resolved_ws: str = str(workspace_root.resolve())
    with harvester_state_lock(state_dir, clean_conv_id):
        state: DecisionHarvesterState = load_harvester_state(state_dir, clean_conv_id)

        entries: list[DecisionFileEntry] = collect_decision_entries(
            workspace_root, config.decisions_dir, now_ts=now_ts
        )
        has_indexed_entries: bool = any(e.when is not None for e in entries)

        current_fp: str = compute_decisions_fingerprint(
            workspace_root, config.decisions_dir
        )
        target_rules_file: Path = resolve_target_rules_file(workspace_root)
        target_missing_block: bool = has_indexed_entries and (
            not target_rules_file.is_file()
            or MANAGED_BLOCK_START
            not in target_rules_file.read_text(encoding="utf-8", errors="ignore")
        )

        resolved_compact_state: ConversationTokenState
        if compact_state is not None:
            resolved_compact_state = compact_state
        else:
            compact_state_dir: Path = (
                DEFAULT_COMPACT_STATE_DIR
                if state_dir == DEFAULT_STATE_DIR
                else state_dir / "compact_state"
            )
            thresholds_file: Path = (
                DEFAULT_THRESHOLDS_FILE
                if state_dir == DEFAULT_STATE_DIR
                else state_dir / "compact_thresholds.json"
            )
            with conversation_state_lock(compact_state_dir, clean_conv_id):
                resolved_compact_state, _ = sync_conversation_and_thresholds(
                    conv_id=clean_conv_id,
                    fallback_model_name="",
                    transcript_path=transcript_path,
                    state_dir=compact_state_dir,
                    thresholds_file=thresholds_file,
                    active_view=active_view,
                )

        is_first_invocation: bool = state.last_planner_turn < 0
        compacted: bool = (
            state.last_planner_turn >= 0
            and resolved_compact_state.last_compaction_turn > state.last_planner_turn
        )
        # Only mutate GEMINI.md/AGENTS.md on cold-prefix boundaries so mid-window prompt cache stays intact.
        # On compaction, sync unconditionally (sync_decisions_index is idempotent) because mid-session
        # updates recorded decisions_fingerprint without rewriting the rules file.
        if compacted or (
            is_first_invocation
            and (current_fp != state.decisions_fingerprint or target_missing_block)
        ):
            sync_decisions_index(workspace_root, config.decisions_dir)

        scan_after: int = max(
            state.last_planner_turn, resolved_compact_state.last_compaction_turn
        )
        new_user_msgs, new_turn = count_user_messages_since(
            transcript_path=transcript_path,
            after_line=scan_after,
            active_view=active_view,
        )

        msgs: int = 0 if compacted else state.messages_since_cycle_start
        injected_in_cycle: bool = False if compacted else state.injected_in_cycle

        msgs += new_user_msgs
        inject_steps: list[dict[str, dict[str, str]]] = []

        if (
            new_user_msgs > 0
            and msgs >= config.every_n_messages
            and (msgs % config.every_n_messages == 0)
        ):
            if not injected_in_cycle:
                prompt_msg: str = build_full_prompt(config, entries)
                injected_in_cycle = True
            else:
                prompt_msg = build_reminder_prompt(config, entries)
            inject_steps.append({"systemMessage": {"systemMessage": prompt_msg}})

        updated_state = DecisionHarvesterState(
            conversation_id=clean_conv_id,
            messages_since_cycle_start=msgs,
            injected_in_cycle=injected_in_cycle,
            last_planner_turn=new_turn,
            decisions_fingerprint=current_fp,
            workspace_root=resolved_ws,
        )
        save_harvester_state(state_dir, updated_state)
        return {"injectSteps": inject_steps}


READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {"read_file", "view_file", "list_dir", "grep_search", "find_by_name"}
)


def evaluate_post_tool_use(
    payload: dict[str, object],
    workspace_root: Path,
    state_dir: Path = DEFAULT_STATE_DIR,
) -> dict[str, object]:
    error_val: object = payload.get("error")
    if isinstance(error_val, str) and error_val.strip():
        return {}

    config: DecisionHarvesterConfig = load_harvester_config(workspace_root)
    decisions_dir: Path = workspace_root / config.decisions_dir
    if not config.enabled and not decisions_dir.is_dir():
        return {}

    conv_id_obj: object = payload.get("conversationId")
    clean_conv_id: str = sanitize_id(
        conv_id_obj if isinstance(conv_id_obj, str) else "default"
    )
    resolved_ws: str = str(workspace_root.resolve())

    with harvester_state_lock(state_dir, clean_conv_id):
        state: DecisionHarvesterState = load_harvester_state(state_dir, clean_conv_id)
        current_fp: str = compute_decisions_fingerprint(
            workspace_root, config.decisions_dir
        )

        mutated_via_tool: bool = False
        tool_call_obj: object = payload.get("toolCall")
        if isinstance(tool_call_obj, dict):
            tool_name_obj: object = tool_call_obj.get("name")
            tool_name: str = (
                tool_name_obj.strip() if isinstance(tool_name_obj, str) else ""
            )
            args_obj: object = tool_call_obj.get("args")
            if isinstance(args_obj, dict) and tool_name not in READ_ONLY_TOOLS:
                for key in ("Path", "TargetFile", "FilePath"):
                    path_obj: object = args_obj.get(key)
                    if isinstance(path_obj, str) and config.decisions_dir in path_obj:
                        mutated_via_tool = True
                        break

        fp_changed: bool = (
            bool(state.decisions_fingerprint)
            and current_fp != state.decisions_fingerprint
        )
        decision_file_modified: bool = fp_changed or mutated_via_tool

        if (
            current_fp != state.decisions_fingerprint
            or decision_file_modified
            or state.workspace_root != resolved_ws
        ):
            updated_state = DecisionHarvesterState(
                conversation_id=state.conversation_id,
                messages_since_cycle_start=(
                    0
                    if decision_file_modified
                    else state.messages_since_cycle_start
                ),
                injected_in_cycle=state.injected_in_cycle,
                last_planner_turn=state.last_planner_turn,
                decisions_fingerprint=current_fp,
                workspace_root=resolved_ws,
            )
            save_harvester_state(state_dir, updated_state)

    return {}


def main() -> None:
    mode: str = sys.argv[1].strip().lower() if len(sys.argv) > 1 else ""
    try:
        raw_input: str = sys.stdin.read()
        payload: object = json.loads(raw_input) if raw_input.strip() else {}
    except Exception:
        print(json.dumps({}))
        return

    if not isinstance(payload, dict):
        print(json.dumps({}))
        return

    workspace_root: Path = resolve_workspace_root(payload)
    conv_id_obj: object = payload.get("conversationId")
    conv_id: str = conv_id_obj if isinstance(conv_id_obj, str) else "default"

    if mode in ("session_start", "sessionstart") or payload.get("hookEventName") == "SessionStart":
        print(json.dumps(evaluate_session_start(conv_id=conv_id, workspace_root=workspace_root)))
        return

    tool_call_obj: object = payload.get("toolCall")

    if isinstance(tool_call_obj, dict):
        post_res: dict[str, object] = evaluate_post_tool_use(
            payload=payload,
            workspace_root=workspace_root,
        )
        print(json.dumps(post_res))
        return

    transcript_obj: object = payload.get("transcriptPath")
    transcript_path: str = transcript_obj if isinstance(transcript_obj, str) else ""

    pre_res: dict[str, object] = evaluate_pre_invocation(
        conv_id=conv_id,
        transcript_path=transcript_path,
        workspace_root=workspace_root,
    )
    print(json.dumps(pre_res))


if __name__ == "__main__":
    main()
