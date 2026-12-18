#!/usr/bin/env python3
"""Render and validate harness-parameterized GTD skills, plugins, and global rules."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, Sequence

HARNESS_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
PARTIAL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
KEY_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_.]*$")
CAP_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
VALID_KEY_KINDS = frozenset({"token", "phrase", "block"})
VALID_PLUGINS_MODES = frozenset({"native", "flatten_enabled", "none"})
_EMPTY_PARTIALS: Mapping[str, str] = MappingProxyType({})

# Matches template directives and placeholders in a single scan.
_TAG_RE = re.compile(
    r"(?P<if_line>(?:^|\n)[ \t]*\{\{#if[ \t]+cap\.(?P<if_line_cap>[a-z][a-z0-9_]*)\}\}[ \t]*(?=\n|\Z))"
    r"|(?P<else_line>(?:^|\n)[ \t]*\{\{else\}\}[ \t]*(?=\n|\Z))"
    r"|(?P<endif_line>(?:^|\n)[ \t]*\{\{/if\}\}[ \t]*(?=\n|\Z))"
    r"|(?P<if_inline>\{\{#if[ \t]+cap\.(?P<if_inline_cap>[a-z][a-z0-9_]*)\}\})"
    r"|(?P<else_inline>\{\{else\}\})"
    r"|(?P<endif_inline>\{\{/if\}\})"
)
_PARTIAL_LINE_RE = re.compile(
    r"(?m)^(?P<indent>[ \t]*)\{\{>[ \t]*(?P<name>[a-z0-9][a-z0-9_-]{0,63})[ \t]*\}\}[ \t]*$"
)
_PARTIAL_INLINE_RE = re.compile(r"\{\{>[ \t]*(?P<name>[a-z0-9][a-z0-9_-]{0,63})[ \t]*\}\}")
_PARTIAL_ANY_RE = re.compile(r"\{\{>[^}]*\}\}")
_REF_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"(?P<prefix><skill-dir>/|\.\./\.\./(?P<other>[a-z0-9][a-z0-9_-]*)/)?"
    r"references/(?P<name>[A-Za-z0-9_-][A-Za-z0-9_.-]*\.md)"
)
_PLACEHOLDER_RE = re.compile(r"\{\{([a-z][a-z0-9_]*\.[a-z][a-z0-9_.]*)\}\}")
_SUSPICIOUS_DIRECTIVE_RE = re.compile(
    r"\{\{(?:#if\b[^}]*|else\b[^}]*|/if\b[^}]*|>[^}]*|[a-z][a-z0-9_.-]*)\}\}"
)
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.DOTALL)
_FM_KEY_LINE_RE = re.compile(r"^([A-Za-z0-9_-]+)[ \t]*:(.*)$")
_INTERNAL_FM_KEYS = frozenset({"requires-capabilities"})


class ValidationError(Exception):
    """Raised when schema, harness manifest, or source template validation fails."""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors: tuple[str, ...] = tuple(errors)
        super().__init__("\n".join(self.errors))


@dataclass(frozen=True)
class CapabilitySpec:
    name: str
    description: str
    requires: tuple[str, ...]


@dataclass(frozen=True)
class KeySpec:
    name: str
    kind: str
    # None when the key is required by every harness regardless of capabilities.
    required_capability: str | None
    description: str
    usage_example: str
    reference: str


@dataclass(frozen=True)
class HarnessSchema:
    version: int
    capabilities: Mapping[str, CapabilitySpec]
    keys: Mapping[str, KeySpec]

    def expand_capabilities(self, caps: Sequence[str]) -> frozenset[str]:
        expanded: set[str] = set()
        stack = list(caps)
        while stack:
            cap = stack.pop()
            if cap in expanded:
                continue
            expanded.add(cap)
            spec = self.capabilities.get(cap)
            if spec is not None:
                stack.extend(spec.requires)
        return frozenset(expanded)


@dataclass(frozen=True)
class InstallConfig:
    skills_dir: str
    plugins_mode: str
    # None when plugins_mode is "flatten_enabled" or "none".
    plugins_dir: str | None
    # None when the harness does not install a rendered global rules file.
    rules_file: str | None
    exclude_skills: tuple[str, ...] = ()


@dataclass(frozen=True)
class FrontmatterConfig:
    strip_keys: tuple[str, ...]
    rename_keys: Mapping[str, str]


@dataclass(frozen=True)
class HarnessConfig:
    id: str
    display_name: str
    install: InstallConfig
    frontmatter: FrontmatterConfig
    capabilities: Mapping[str, bool]
    translations: Mapping[str, str]


@dataclass(frozen=True)
class RenderReport:
    harness_id: str
    written_files: tuple[Path, ...]
    skipped_skills: tuple[tuple[str, tuple[str, ...]], ...]
    excluded_skills: tuple[str, ...] = ()


@dataclass(frozen=True)
class _TextNode:
    text: str
    line: int


@dataclass(frozen=True)
class _IfNode:
    capability: str
    line: int
    then_nodes: tuple[_AstNode, ...]
    else_nodes: tuple[_AstNode, ...]


_AstNode = _TextNode | _IfNode


def _require_mapping(value: object, label: str, errors: list[str]) -> dict[str, object] | None:
    if not isinstance(value, dict):
        errors.append(f"{label}: expected JSON object")
        return None
    for k in value:
        if not isinstance(k, str):
            errors.append(f"{label}: expected string keys")
            return None
    return value


def _require_nonempty_str(value: object, label: str, errors: list[str]) -> str | None:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{label}: expected non-empty string")
        return None
    return value


def _load_json_object(path: Path) -> dict[str, object]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValidationError([f"{path}: failed to read file ({exc})"]) from exc
    except json.JSONDecodeError as exc:
        raise ValidationError([f"{path}: invalid JSON ({exc})"]) from exc
    errors: list[str] = []
    mapping = _require_mapping(raw, str(path), errors)
    if errors or mapping is None:
        raise ValidationError(errors)
    return mapping


def _resolve_under_home(raw_path: str, home_dir: Path, label: str) -> Path:
    stripped = raw_path.strip()
    if not stripped:
        raise ValidationError([f"{label}: path cannot be empty"])
    if stripped == "~":
        raise ValidationError([f"{label}: path cannot target home directory root directly"])
    if stripped.startswith("~/"):
        rel = Path(stripped[2:])
    elif Path(stripped).is_absolute():
        raise ValidationError([f"{label}: path must be relative to '~/' (got {raw_path!r})"])
    else:
        raise ValidationError([f"{label}: path must start with '~/' (got {raw_path!r})"])
    if ".." in rel.parts:
        raise ValidationError([f"{label}: path traversal '..' is forbidden ({raw_path!r})"])
    home_resolved = home_dir.resolve()
    target = (home_resolved / rel).resolve()
    try:
        target.relative_to(home_resolved)
    except ValueError as exc:
        raise ValidationError(
            [f"{label}: resolved path {target} escapes home directory {home_resolved}"]
        ) from exc
    if target == home_resolved:
        raise ValidationError([f"{label}: path cannot resolve to home directory root"])
    return target


def load_schema(schema_path: Path) -> HarnessSchema:
    data = _load_json_object(schema_path)
    errors: list[str] = []

    version_obj = data.get("version")
    if isinstance(version_obj, bool) or not isinstance(version_obj, int) or version_obj < 1:
        errors.append(f"{schema_path}: 'version' must be a positive integer")
        version = 0
    else:
        version = version_obj

    caps_raw = _require_mapping(data.get("capabilities"), f"{schema_path}:capabilities", errors)
    keys_raw = _require_mapping(data.get("keys"), f"{schema_path}:keys", errors)

    capabilities: dict[str, CapabilitySpec] = {}
    if caps_raw is not None:
        for cap_name, spec_obj in caps_raw.items():
            if not CAP_NAME_RE.match(cap_name):
                errors.append(f"{schema_path}: invalid capability name {cap_name!r}")
                continue
            spec_map = _require_mapping(spec_obj, f"{schema_path}:capabilities.{cap_name}", errors)
            if spec_map is None:
                continue
            desc = _require_nonempty_str(
                spec_map.get("description"),
                f"{schema_path}:capabilities.{cap_name}.description",
                errors,
            )
            reqs_obj = spec_map.get("requires", [])
            reqs: list[str] = []
            if not isinstance(reqs_obj, list) or not all(isinstance(r, str) for r in reqs_obj):
                errors.append(
                    f"{schema_path}:capabilities.{cap_name}.requires: expected list of capability names"
                )
            else:
                reqs = list(reqs_obj)
            if desc is not None:
                capabilities[cap_name] = CapabilitySpec(
                    name=cap_name, description=desc, requires=tuple(reqs)
                )

        # Verify capability requirement references and acyclicity.
        for cap_name, spec in capabilities.items():
            for req in spec.requires:
                if req not in capabilities:
                    errors.append(
                        f"{schema_path}:capabilities.{cap_name}.requires references unknown capability {req!r}"
                    )
        visiting: set[str] = set()
        visited: set[str] = set()

        def _check_cycle(name: str) -> None:
            if name in visited:
                return
            if name in visiting:
                errors.append(f"{schema_path}: capability dependency cycle involving {name!r}")
                return
            visiting.add(name)
            spec = capabilities.get(name)
            if spec is not None:
                for req in spec.requires:
                    if req in capabilities:
                        _check_cycle(req)
            visiting.remove(name)
            visited.add(name)

        for cap_name in capabilities:
            _check_cycle(cap_name)

    keys: dict[str, KeySpec] = {}
    if keys_raw is not None:
        for key_name, spec_obj in keys_raw.items():
            if not KEY_NAME_RE.match(key_name):
                errors.append(
                    f"{schema_path}: invalid key name {key_name!r} (must be dotted lowercase, e.g. 'tool.read_file')"
                )
                continue
            spec_map = _require_mapping(spec_obj, f"{schema_path}:keys.{key_name}", errors)
            if spec_map is None:
                continue
            kind = spec_map.get("kind")
            if not isinstance(kind, str) or kind not in VALID_KEY_KINDS:
                errors.append(
                    f"{schema_path}:keys.{key_name}.kind must be one of {sorted(VALID_KEY_KINDS)}"
                )
                continue
            req_cap_obj = spec_map.get("required_capability")
            if req_cap_obj is None:
                req_cap: str | None = None
            elif isinstance(req_cap_obj, str):
                if req_cap_obj not in capabilities:
                    errors.append(
                        f"{schema_path}:keys.{key_name}.required_capability references unknown capability {req_cap_obj!r}"
                    )
                req_cap = req_cap_obj
            else:
                errors.append(
                    f"{schema_path}:keys.{key_name}.required_capability must be null or capability name"
                )
                continue
            desc = _require_nonempty_str(
                spec_map.get("description"), f"{schema_path}:keys.{key_name}.description", errors
            )
            usage = _require_nonempty_str(
                spec_map.get("usage_example"), f"{schema_path}:keys.{key_name}.usage_example", errors
            )
            ref = _require_nonempty_str(
                spec_map.get("reference"), f"{schema_path}:keys.{key_name}.reference", errors
            )
            if desc is not None and usage is not None and ref is not None:
                keys[key_name] = KeySpec(
                    name=key_name,
                    kind=kind,
                    required_capability=req_cap,
                    description=desc,
                    usage_example=usage,
                    reference=ref,
                )

    if errors:
        raise ValidationError(errors)
    return HarnessSchema(version=version, capabilities=capabilities, keys=keys)


def load_harness(harness_path: Path, schema: HarnessSchema) -> HarnessConfig:
    data = _load_json_object(harness_path)
    errors: list[str] = []

    harness_id = _require_nonempty_str(data.get("id"), f"{harness_path}:id", errors)
    if harness_id is not None:
        if not HARNESS_ID_RE.match(harness_id):
            errors.append(
                f"{harness_path}:id {harness_id!r} must match {HARNESS_ID_RE.pattern}"
            )
        elif harness_path.stem != harness_id:
            errors.append(
                f"{harness_path}: filename stem {harness_path.stem!r} must match id {harness_id!r}"
            )

    display_name = _require_nonempty_str(
        data.get("display_name"), f"{harness_path}:display_name", errors
    )

    install_raw = _require_mapping(data.get("install"), f"{harness_path}:install", errors)
    install_cfg: InstallConfig | None = None
    if install_raw is not None:
        skills_dir = _require_nonempty_str(
            install_raw.get("skills_dir"), f"{harness_path}:install.skills_dir", errors
        )
        plugins_mode_obj = install_raw.get("plugins_mode")
        if not isinstance(plugins_mode_obj, str) or plugins_mode_obj not in VALID_PLUGINS_MODES:
            errors.append(
                f"{harness_path}:install.plugins_mode must be one of {sorted(VALID_PLUGINS_MODES)}"
            )
            plugins_mode = None
        else:
            plugins_mode = plugins_mode_obj

        plugins_dir_obj = install_raw.get("plugins_dir")
        plugins_dir: str | None = None
        if plugins_mode == "native":
            plugins_dir = _require_nonempty_str(
                plugins_dir_obj,
                f"{harness_path}:install.plugins_dir (required when plugins_mode='native')",
                errors,
            )
        elif plugins_mode in ("flatten_enabled", "none"):
            if plugins_dir_obj is not None:
                errors.append(
                    f"{harness_path}:install.plugins_dir must be null when plugins_mode={plugins_mode!r}"
                )

        rules_file_obj = install_raw.get("rules_file")
        rules_file: str | None = None
        if rules_file_obj is not None:
            rules_file = _require_nonempty_str(
                rules_file_obj, f"{harness_path}:install.rules_file", errors
            )

        exclude_obj = install_raw.get("exclude_skills", [])
        exclude_skills: list[str] = []
        if not isinstance(exclude_obj, list) or not all(
            isinstance(x, str) and x.strip() for x in exclude_obj
        ):
            errors.append(
                f"{harness_path}:install.exclude_skills must be a list of non-empty strings"
            )
        else:
            exclude_skills = list(dict.fromkeys(x.strip() for x in exclude_obj))

        # Validate path syntax eagerly against a synthetic home directory.
        synthetic_home = Path("/__gtd_home__")
        for label, raw_p in (
            (f"{harness_path}:install.skills_dir", skills_dir),
            (f"{harness_path}:install.plugins_dir", plugins_dir),
            (f"{harness_path}:install.rules_file", rules_file),
        ):
            if raw_p is not None:
                try:
                    _resolve_under_home(raw_p, synthetic_home, label)
                except ValidationError as exc:
                    errors.extend(exc.errors)

        if skills_dir is not None and plugins_mode is not None:
            install_cfg = InstallConfig(
                skills_dir=skills_dir,
                plugins_mode=plugins_mode,
                plugins_dir=plugins_dir,
                rules_file=rules_file,
                exclude_skills=tuple(exclude_skills),
            )

    fm_raw = _require_mapping(data.get("frontmatter"), f"{harness_path}:frontmatter", errors)
    fm_cfg: FrontmatterConfig | None = None
    if fm_raw is not None:
        strip_obj = fm_raw.get("strip_keys", [])
        strip_keys: list[str] = []
        if not isinstance(strip_obj, list) or not all(
            isinstance(x, str) and x.strip() for x in strip_obj
        ):
            errors.append(f"{harness_path}:frontmatter.strip_keys must be a list of non-empty strings")
        else:
            strip_keys = list(strip_obj)

        rename_obj = fm_raw.get("rename_keys", {})
        rename_keys: dict[str, str] = {}
        if not isinstance(rename_obj, dict) or not all(
            isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
            for k, v in rename_obj.items()
        ):
            errors.append(
                f"{harness_path}:frontmatter.rename_keys must be an object of non-empty string pairs"
            )
        else:
            rename_keys = dict(rename_obj)

        overlap = set(strip_keys) & set(rename_keys)
        if overlap:
            errors.append(
                f"{harness_path}:frontmatter keys cannot be both stripped and renamed: {sorted(overlap)}"
            )
        fm_cfg = FrontmatterConfig(strip_keys=tuple(strip_keys), rename_keys=rename_keys)

    caps_raw = _require_mapping(data.get("capabilities"), f"{harness_path}:capabilities", errors)
    caps_map: dict[str, bool] = {}
    if caps_raw is not None:
        for cap_name in schema.capabilities:
            if cap_name not in caps_raw:
                errors.append(f"{harness_path}:capabilities missing required boolean {cap_name!r}")
                continue
            val = caps_raw[cap_name]
            if not isinstance(val, bool):
                errors.append(f"{harness_path}:capabilities.{cap_name} must be a boolean")
                continue
            caps_map[cap_name] = val
        for cap_name in caps_raw:
            if cap_name not in schema.capabilities:
                errors.append(f"{harness_path}:capabilities contains unknown capability {cap_name!r}")
        for cap_name, enabled in caps_map.items():
            if not enabled:
                continue
            for req in schema.capabilities[cap_name].requires:
                if not caps_map.get(req, False):
                    errors.append(
                        f"{harness_path}:capabilities.{cap_name}=true requires capabilities.{req}=true"
                    )

    trans_raw = _require_mapping(data.get("translations"), f"{harness_path}:translations", errors)
    trans_map: dict[str, str] = {}
    if trans_raw is not None:
        for key_name, val in trans_raw.items():
            if key_name not in schema.keys:
                errors.append(f"{harness_path}:translations contains unknown key {key_name!r}")
                continue
            if not isinstance(val, str) or not val.strip():
                errors.append(f"{harness_path}:translations.{key_name} must be a non-empty string")
                continue
            trans_map[key_name] = val

        for key_name, key_spec in schema.keys.items():
            req_cap = key_spec.required_capability
            is_needed = req_cap is None or caps_map.get(req_cap, False)
            if is_needed and key_name not in trans_map:
                reason = (
                    "required by all harnesses"
                    if req_cap is None
                    else f"required because capabilities.{req_cap}=true"
                )
                errors.append(f"{harness_path}:translations missing {key_name!r} ({reason})")
            if not is_needed and key_name in trans_map:
                errors.append(
                    f"{harness_path}:translations.{key_name} must be omitted because capabilities.{req_cap}=false"
                )

    if errors or harness_id is None or display_name is None or install_cfg is None or fm_cfg is None:
        raise ValidationError(errors)

    return HarnessConfig(
        id=harness_id,
        display_name=display_name,
        install=install_cfg,
        frontmatter=fm_cfg,
        capabilities=caps_map,
        translations=trans_map,
    )


def _line_number_at(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _parse_frontmatter(
    content: str, source_label: str
) -> tuple[list[tuple[str, str]], tuple[str, ...], str, int]:
    """Return (raw_entries, requires_capabilities, body, body_start_line)."""
    match = _FRONTMATTER_RE.match(content)
    if match is None:
        return [], (), content, 1

    fm_text = match.group(1)
    body = content[match.end() :]
    body_start_line = _line_number_at(content, match.end())

    entries: list[tuple[str, str]] = []
    req_caps: list[str] = []
    errors: list[str] = []
    lines = fm_text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        line_no = idx + 2
        if not line.strip():
            idx += 1
            continue
        m = _FM_KEY_LINE_RE.match(line)
        if m is None:
            errors.append(f"{source_label}:{line_no}: invalid YAML frontmatter line {line!r}")
            idx += 1
            continue
        key = m.group(1)
        rest = m.group(2).strip()
        if key == "requires-capabilities":
            if rest.startswith("[") and rest.endswith("]"):
                inner = rest[1:-1].strip()
                if inner:
                    for part in inner.split(","):
                        cap = part.strip().strip("'\"")
                        if cap:
                            req_caps.append(cap)
                idx += 1
            elif not rest:
                idx += 1
                while idx < len(lines) and re.match(r"^[ \t]+-[ \t]+", lines[idx]):
                    item = re.sub(r"^[ \t]+-[ \t]+", "", lines[idx]).strip().strip("'\"")
                    if item:
                        req_caps.append(item)
                    idx += 1
            else:
                errors.append(
                    f"{source_label}:{line_no}: 'requires-capabilities' must be a YAML list"
                )
                idx += 1
            continue
        entries.append((key, rest))
        idx += 1

    if errors:
        raise ValidationError(errors)
    return entries, tuple(req_caps), body, body_start_line


def _parse_ast(body: str, source_label: str, start_line: int) -> tuple[_AstNode, ...]:
    """Parse {{#if cap.<name>}} / {{else}} / {{/if}} blocks into an AST."""
    errors: list[str] = []
    # Stack frame: [cap_name, line_no, then_nodes, else_nodes, in_else]
    root: list[_AstNode] = []
    stack: list[tuple[str, int, list[_AstNode], list[_AstNode], bool]] = []

    def _current_target() -> list[_AstNode]:
        if not stack:
            return root
        _, _, then_nodes, else_nodes, in_else = stack[-1]
        return else_nodes if in_else else then_nodes

    cursor = 0
    for match in _TAG_RE.finditer(body):
        start, end = match.span()
        if start > cursor:
            seg = body[cursor:start]
            _current_target().append(_TextNode(text=seg, line=start_line + body.count("\n", 0, cursor)))

        line_no = start_line + body.count("\n", 0, start)
        if match.group("if_line") is not None or match.group("if_inline") is not None:
            cap = match.group("if_line_cap") or match.group("if_inline_cap")
            assert cap is not None
            stack.append((cap, line_no, [], [], False))
            # If the directive started with a leading newline, preserve a single newline only if needed:
            # line-level directives consume the whole directive line (including its leading newline when not at pos 0)
            # except when the directive starts at pos 0, where we also consume the trailing newline.
            if match.group("if_line") is not None and start == 0 and end < len(body) and body[end] == "\n":
                end += 1
        elif match.group("else_line") is not None or match.group("else_inline") is not None:
            if not stack:
                errors.append(f"{source_label}:{line_no}: unexpected {{{{else}}}} without matching {{{{#if}}}}")
            else:
                cap, open_line, then_nodes, else_nodes, in_else = stack[-1]
                if in_else:
                    errors.append(
                        f"{source_label}:{line_no}: duplicate {{{{else}}}} for {{{{#if cap.{cap}}}}} opened at line {open_line}"
                    )
                else:
                    stack[-1] = (cap, open_line, then_nodes, else_nodes, True)
            if match.group("else_line") is not None and start == 0 and end < len(body) and body[end] == "\n":
                end += 1
        elif match.group("endif_line") is not None or match.group("endif_inline") is not None:
            if not stack:
                errors.append(f"{source_label}:{line_no}: unexpected {{{{/if}}}} without matching {{{{#if}}}}")
            else:
                cap, open_line, then_nodes, else_nodes, _ = stack.pop()
                _current_target().append(
                    _IfNode(
                        capability=cap,
                        line=open_line,
                        then_nodes=tuple(then_nodes),
                        else_nodes=tuple(else_nodes),
                    )
                )
            if match.group("endif_line") is not None and start == 0 and end < len(body) and body[end] == "\n":
                end += 1

        cursor = end

    if cursor < len(body):
        _current_target().append(_TextNode(text=body[cursor:], line=start_line + body.count("\n", 0, cursor)))

    for cap, open_line, _, _, _ in stack:
        errors.append(f"{source_label}:{open_line}: unclosed {{{{#if cap.{cap}}}}}")

    if errors:
        raise ValidationError(errors)
    return tuple(root)


def _validate_ast_nodes(
    nodes: Sequence[_AstNode],
    active_caps: frozenset[str],
    schema: HarnessSchema,
    source_label: str,
    errors: list[str],
) -> None:
    for node in nodes:
        if isinstance(node, _TextNode):
            for m in _SUSPICIOUS_DIRECTIVE_RE.finditer(node.text):
                raw = m.group(0)
                line_no = node.line + node.text.count("\n", 0, m.start())
                pm = _PLACEHOLDER_RE.fullmatch(raw)
                if pm is None:
                    errors.append(f"{source_label}:{line_no}: malformed template directive or key {raw!r}")
                    continue
                key = pm.group(1)
                spec = schema.keys.get(key)
                if spec is None:
                    errors.append(f"{source_label}:{line_no}: unknown translation key {key!r}")
                    continue
                if spec.required_capability is not None and spec.required_capability not in active_caps:
                    errors.append(
                        f"{source_label}:{line_no}: key {key!r} requires capability "
                        f"{spec.required_capability!r} which is not guaranteed by frontmatter "
                        f"requires-capabilities or enclosing {{{{#if cap.{spec.required_capability}}}}}"
                    )
        else:
            if node.capability not in schema.capabilities:
                errors.append(
                    f"{source_label}:{node.line}: unknown capability {node.capability!r} in {{{{#if}}}}"
                )
                then_caps = active_caps
            else:
                then_caps = active_caps | schema.expand_capabilities([node.capability])
            _validate_ast_nodes(node.then_nodes, then_caps, schema, source_label, errors)
            _validate_ast_nodes(node.else_nodes, active_caps, schema, source_label, errors)


def _indent_block(text: str, indent: str) -> str:
    if not indent:
        return text
    return "\n".join(f"{indent}{line}" if line else line for line in text.split("\n"))


def _expand_partials(
    body: str,
    partials: Mapping[str, str],
    source_label: str,
    start_line: int,
    active_stack: tuple[str, ...] = (),
) -> str:
    errors: list[str] = []

    def _resolve(name: str, line_no: int) -> str | None:
        if name in active_stack:
            cycle = " -> ".join((*active_stack, name))
            errors.append(f"{source_label}:{line_no}: cyclic partial include ({cycle})")
            return None
        snippet = partials.get(name)
        if snippet is None:
            errors.append(f"{source_label}:{line_no}: unknown partial {name!r}")
            return None
        try:
            return _expand_partials(
                snippet,
                partials,
                f"partial:{name}",
                1,
                (*active_stack, name),
            )
        except ValidationError as exc:
            errors.extend(exc.errors)
            return None

    def _replace_line(match: re.Match[str]) -> str:
        line_no = start_line + body.count("\n", 0, match.start())
        expanded = _resolve(match.group("name"), line_no)
        if expanded is None:
            return match.group(0)
        return _indent_block(expanded, match.group("indent"))

    step1 = _PARTIAL_LINE_RE.sub(_replace_line, body)

    def _replace_inline(match: re.Match[str]) -> str:
        line_no = start_line + step1.count("\n", 0, match.start())
        expanded = _resolve(match.group("name"), line_no)
        if expanded is None:
            return match.group(0)
        return expanded

    step2 = _PARTIAL_INLINE_RE.sub(_replace_inline, step1)

    for m in _PARTIAL_ANY_RE.finditer(step2):
        if _PARTIAL_INLINE_RE.fullmatch(m.group(0)) is None:
            line_no = start_line + step2.count("\n", 0, m.start())
            errors.append(f"{source_label}:{line_no}: malformed partial directive {m.group(0)!r}")

    if errors:
        raise ValidationError(errors)
    return step2


def _load_partials(src_dir: Path) -> dict[str, str]:
    partials_root = src_dir / "partials"
    if not partials_root.exists():
        return {}
    if not partials_root.is_dir():
        raise ValidationError([f"{partials_root}: partials path must be a directory"])

    errors: list[str] = []
    partials: dict[str, str] = {}
    for entry in sorted(partials_root.iterdir()):
        if entry.name.startswith("."):
            continue
        if not entry.is_file() or entry.suffix != ".md":
            errors.append(f"{entry}: partials directory must contain only .md files")
            continue
        name = entry.stem
        if not PARTIAL_NAME_RE.fullmatch(name):
            errors.append(
                f"{entry}: invalid partial name {name!r} (expected {PARTIAL_NAME_RE.pattern})"
            )
            continue
        raw = entry.read_text(encoding="utf-8")
        if _FRONTMATTER_RE.match(raw):
            errors.append(f"{entry}: partial files must not contain frontmatter")
            continue
        stripped = raw.strip("\n")
        if not stripped.strip():
            errors.append(f"{entry}: partial file must be non-empty")
            continue
        partials[name] = stripped

    if errors:
        raise ValidationError(errors)
    return partials


def _validate_template_file(
    content: str,
    schema: HarnessSchema,
    source_label: str,
    inherited_caps: frozenset[str] = frozenset(),
    partials: Mapping[str, str] = _EMPTY_PARTIALS,
) -> tuple[str, ...]:
    errors: list[str] = []
    try:
        fm_entries, req_caps, body, body_start_line = _parse_frontmatter(content, source_label)
    except ValidationError as exc:
        return exc.errors

    for cap in req_caps:
        if cap not in schema.capabilities:
            errors.append(f"{source_label}: frontmatter requires unknown capability {cap!r}")

    active_caps = inherited_caps | schema.expand_capabilities(req_caps)

    for key, val in fm_entries:
        for m in _SUSPICIOUS_DIRECTIVE_RE.finditer(val):
            raw = m.group(0)
            pm = _PLACEHOLDER_RE.fullmatch(raw)
            if pm is None:
                errors.append(
                    f"{source_label}: frontmatter key {key!r} has malformed directive/placeholder {raw!r}"
                )
                continue
            tkey = pm.group(1)
            spec = schema.keys.get(tkey)
            if spec is None:
                errors.append(f"{source_label}: frontmatter key {key!r} references unknown key {tkey!r}")
                continue
            if spec.required_capability is not None and spec.required_capability not in active_caps:
                errors.append(
                    f"{source_label}: frontmatter key {key!r} uses {tkey!r} requiring capability "
                    f"{spec.required_capability!r} without declaring it in requires-capabilities"
                )

    try:
        expanded_body = _expand_partials(body, partials, source_label, body_start_line)
    except ValidationError as exc:
        errors.extend(exc.errors)
        return tuple(errors)

    try:
        ast = _parse_ast(expanded_body, source_label, body_start_line)
    except ValidationError as exc:
        errors.extend(exc.errors)
        return tuple(errors)

    _validate_ast_nodes(ast, active_caps, schema, source_label, errors)
    return tuple(errors)


def _evaluate_ast(nodes: Sequence[_AstNode], capabilities: Mapping[str, bool]) -> str:
    parts: list[str] = []
    for node in nodes:
        if isinstance(node, _TextNode):
            parts.append(node.text)
        else:
            branch = node.then_nodes if capabilities.get(node.capability, False) else node.else_nodes
            parts.append(_evaluate_ast(branch, capabilities))
    return "".join(parts)


def _substitute_placeholders(text: str, translations: Mapping[str, str], source_label: str) -> str:
    missing: list[str] = []
    residual: list[str] = []
    out: list[str] = []
    cursor = 0

    for match in _PLACEHOLDER_RE.finditer(text):
        start, end = match.span()
        literal_seg = text[cursor:start]
        residual.extend(m.group(0) for m in _SUSPICIOUS_DIRECTIVE_RE.finditer(literal_seg))
        out.append(literal_seg)

        key = match.group(1)
        val = translations.get(key)
        if val is None:
            missing.append(key)
            out.append(match.group(0))
        else:
            out.append(val)
        cursor = end

    tail = text[cursor:]
    residual.extend(m.group(0) for m in _SUSPICIOUS_DIRECTIVE_RE.finditer(tail))
    out.append(tail)

    if missing:
        raise ValidationError(
            [f"{source_label}: missing translation(s) for {sorted(set(missing))}"]
        )
    if residual:
        raise ValidationError(
            [f"{source_label}: unresolved template syntax remained after render: {residual}"]
        )
    return "".join(out)


def render_template(
    content: str,
    harness: HarnessConfig,
    schema: HarnessSchema,
    source_label: str,
    inherited_caps: frozenset[str] = frozenset(),
    partials: Mapping[str, str] = _EMPTY_PARTIALS,
) -> str:
    """Validate and render a single markdown template for a harness."""
    errors = _validate_template_file(
        content, schema, source_label, inherited_caps=inherited_caps, partials=partials
    )
    if errors:
        raise ValidationError(errors)

    fm_entries, req_caps, body, body_start_line = _parse_frontmatter(content, source_label)
    missing_caps = tuple(c for c in req_caps if not harness.capabilities.get(c, False))
    if missing_caps:
        raise ValidationError(
            [
                f"{source_label}: requires capability/capabilities {list(missing_caps)} "
                f"disabled in harness {harness.id!r}"
            ]
        )

    expanded_body = _expand_partials(body, partials, source_label, body_start_line)
    ast = _parse_ast(expanded_body, source_label, body_start_line)
    evaluated_body = _evaluate_ast(ast, harness.capabilities)
    rendered_body = _substitute_placeholders(evaluated_body, harness.translations, source_label)

    # Collapse excessive consecutive blank lines introduced by dropped blocks (>2 blank lines -> 2).
    rendered_body = re.sub(r"\n{3,}", "\n\n", rendered_body)

    if not fm_entries and not _FRONTMATTER_RE.match(content):
        return rendered_body.lstrip("\n") if content.startswith("{{#if") else rendered_body

    strip_set = set(harness.frontmatter.strip_keys) | set(_INTERNAL_FM_KEYS)
    out_fm_lines: list[str] = []
    for key, val in fm_entries:
        if key in strip_set:
            continue
        out_key = harness.frontmatter.rename_keys.get(key, key)
        rendered_val = _substitute_placeholders(val, harness.translations, f"{source_label}:frontmatter:{key}")
        out_fm_lines.append(f"{out_key}: {rendered_val}" if rendered_val else f"{out_key}:")

    fm_block = "---\n" + "\n".join(out_fm_lines) + "\n---\n"
    return fm_block + rendered_body


def _skill_required_capabilities(skill_dir: Path, schema: HarnessSchema) -> tuple[str, ...]:
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        return ()
    _, req_caps, _, _ = _parse_frontmatter(skill_md.read_text(encoding="utf-8"), str(skill_md))
    return req_caps


def _iter_skill_dirs(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))


def _read_plugin_disabled(plugin_dir: Path) -> bool:
    manifest_path = plugin_dir / "plugin.json"
    if not manifest_path.is_file():
        raise ValidationError([f"{plugin_dir}: missing plugin.json"])
    data = _load_json_object(manifest_path)
    disabled = data.get("disabled", False)
    if not isinstance(disabled, bool):
        raise ValidationError([f"{manifest_path}: 'disabled' must be a boolean"])
    return disabled


def _collect_src_skill_dirs(src_dir: Path) -> dict[str, Path]:
    result: dict[str, Path] = {}
    skills_root = src_dir / "skills"
    if skills_root.is_dir():
        for skill_dir in _iter_skill_dirs(skills_root):
            result[skill_dir.name] = skill_dir
    plugins_root = src_dir / "plugins"
    if plugins_root.is_dir():
        for plugin_dir in _iter_skill_dirs(plugins_root):
            plugin_skills = plugin_dir / "skills"
            if plugin_skills.is_dir():
                for skill_dir in _iter_skill_dirs(plugin_skills):
                    result.setdefault(skill_dir.name, skill_dir)
    return result


def _validate_reference_paths(
    body: str,
    skill_src_dir: Path,
    src_skill_dirs: Mapping[str, Path],
    source_label: str,
) -> tuple[str, ...]:
    errors: list[str] = []
    for match in _REF_PATH_RE.finditer(body):
        prefix = match.group("prefix")
        other = match.group("other")
        name = match.group("name")
        if ".." in name:
            errors.append(f"{source_label}: unsafe reference filename {name!r}")
            continue
        if other is not None:
            other_src = src_skill_dirs.get(other)
            if other_src is None or not (other_src / "references" / name).is_file():
                errors.append(
                    f"{source_label}: broken cross-skill reference {match.group(0)!r}"
                )
        elif prefix == "<skill-dir>/":
            if not (skill_src_dir / "references" / name).is_file():
                errors.append(
                    f"{source_label}: broken skill reference {match.group(0)!r}"
                )
    return tuple(errors)


def _resolve_reference_paths(
    rendered: str,
    skill_src_dir: Path,
    skill_dst_dir: Path,
    src_skill_dirs: Mapping[str, Path],
    dst_skill_dirs: Mapping[str, Path],
    source_label: str,
) -> str:
    fm_match = _FRONTMATTER_RE.match(rendered)
    if fm_match is not None:
        fm_prefix = rendered[: fm_match.end()]
        body = rendered[fm_match.end() :]
    else:
        fm_prefix = ""
        body = rendered

    errors: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        prefix = match.group("prefix")
        other = match.group("other")
        name = match.group("name")
        if ".." in name:
            errors.append(f"{source_label}: unsafe reference filename {name!r}")
            return match.group(0)
        if other is not None:
            other_src = src_skill_dirs.get(other)
            other_dst = dst_skill_dirs.get(other)
            if (
                other_src is None
                or other_dst is None
                or not (other_src / "references" / name).is_file()
            ):
                errors.append(
                    f"{source_label}: unresolved cross-skill reference {match.group(0)!r}"
                )
                return match.group(0)
            return (other_dst / "references" / name).as_posix()
        if prefix == "<skill-dir>/":
            if not (skill_src_dir / "references" / name).is_file():
                errors.append(
                    f"{source_label}: unresolved skill reference {match.group(0)!r}"
                )
                return match.group(0)
            return (skill_dst_dir / "references" / name).as_posix()
        if (skill_src_dir / "references" / name).is_file():
            return (skill_dst_dir / "references" / name).as_posix()
        return match.group(0)

    resolved_body = _REF_PATH_RE.sub(_replace, body)
    if errors:
        raise ValidationError(errors)
    return fm_prefix + resolved_body


def validate_sources(src_dir: Path, schema: HarnessSchema) -> None:
    """Validate every markdown template under src/partials, src/skills, src/plugins, and src/rules."""
    errors: list[str] = []
    partials: dict[str, str] = {}
    try:
        partials = _load_partials(src_dir)
    except ValidationError as exc:
        errors.extend(exc.errors)

    src_skill_dirs = _collect_src_skill_dirs(src_dir)

    all_caps = frozenset(schema.capabilities)
    for name, content in partials.items():
        # Validate partial AST, directives, nested partials, and known keys; consumer sites enforce capability gating.
        errors.extend(
            _validate_template_file(
                content,
                schema,
                str(src_dir / "partials" / f"{name}.md"),
                inherited_caps=all_caps,
                partials=partials,
            )
        )

    skills_root = src_dir / "skills"
    if not skills_root.is_dir():
        errors.append(f"{skills_root}: missing skills directory")
    else:
        for skill_dir in _iter_skill_dirs(skills_root):
            skill_md = skill_dir / "SKILL.md"
            if not skill_md.is_file():
                errors.append(f"{skill_dir}: missing SKILL.md")
                continue
            try:
                req_caps = _skill_required_capabilities(skill_dir, schema)
            except ValidationError as exc:
                errors.extend(exc.errors)
                continue
            inherited = schema.expand_capabilities(req_caps)
            for md_file in sorted(skill_dir.rglob("*.md")):
                content = md_file.read_text(encoding="utf-8")
                file_inherited = frozenset() if md_file == skill_md else inherited
                errors.extend(
                    _validate_template_file(
                        content,
                        schema,
                        str(md_file),
                        inherited_caps=file_inherited,
                        partials=partials,
                    )
                )
                fm_match = _FRONTMATTER_RE.match(content)
                body_only = content[fm_match.end() :] if fm_match is not None else content
                errors.extend(
                    _validate_reference_paths(body_only, skill_dir, src_skill_dirs, str(md_file))
                )

    plugins_root = src_dir / "plugins"
    if plugins_root.is_dir():
        for plugin_dir in _iter_skill_dirs(plugins_root):
            try:
                _read_plugin_disabled(plugin_dir)
            except ValidationError as exc:
                errors.extend(exc.errors)
            plugin_skills = plugin_dir / "skills"
            if not plugin_skills.is_dir():
                errors.append(f"{plugin_dir}: missing skills/ directory")
                continue
            for skill_dir in _iter_skill_dirs(plugin_skills):
                skill_md = skill_dir / "SKILL.md"
                if not skill_md.is_file():
                    errors.append(f"{skill_dir}: missing SKILL.md")
                    continue
                try:
                    req_caps = _skill_required_capabilities(skill_dir, schema)
                except ValidationError as exc:
                    errors.extend(exc.errors)
                    continue
                inherited = schema.expand_capabilities(req_caps)
                for md_file in sorted(skill_dir.rglob("*.md")):
                    content = md_file.read_text(encoding="utf-8")
                    file_inherited = frozenset() if md_file == skill_md else inherited
                    errors.extend(
                        _validate_template_file(
                            content,
                            schema,
                            str(md_file),
                            inherited_caps=file_inherited,
                            partials=partials,
                        )
                    )
                    fm_match = _FRONTMATTER_RE.match(content)
                    body_only = content[fm_match.end() :] if fm_match is not None else content
                    errors.extend(
                        _validate_reference_paths(
                            body_only, skill_dir, src_skill_dirs, str(md_file)
                        )
                    )

    rules_file = src_dir / "rules" / "global.md"
    if rules_file.is_file():
        errors.extend(
            _validate_template_file(
                rules_file.read_text(encoding="utf-8"),
                schema,
                str(rules_file),
                partials=partials,
            )
        )

    if errors:
        raise ValidationError(errors)


def _render_skill_tree(
    skill_src_dir: Path,
    skill_dst_dir: Path,
    harness: HarnessConfig,
    schema: HarnessSchema,
    partials: Mapping[str, str],
    src_skill_dirs: Mapping[str, Path],
    dst_skill_dirs: Mapping[str, Path],
    written: list[Path],
    skipped: list[tuple[str, tuple[str, ...]]],
) -> bool:
    """Render one skill directory into skill_dst_dir. Returns False if skipped."""
    req_caps = _skill_required_capabilities(skill_src_dir, schema)
    missing_caps = tuple(c for c in req_caps if not harness.capabilities.get(c, False))
    if missing_caps:
        skipped.append((skill_src_dir.name, missing_caps))
        return False

    inherited = schema.expand_capabilities(req_caps)
    skill_md = skill_src_dir / "SKILL.md"
    if skill_dst_dir.exists():
        shutil.rmtree(skill_dst_dir)
    skill_dst_dir.mkdir(parents=True, exist_ok=True)

    for src_file in sorted(skill_src_dir.rglob("*")):
        if not src_file.is_file():
            continue
        rel = src_file.relative_to(skill_src_dir)
        dst_file = skill_dst_dir / rel
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        if src_file.suffix == ".md":
            file_inherited = frozenset() if src_file == skill_md else inherited
            rendered = render_template(
                src_file.read_text(encoding="utf-8"),
                harness,
                schema,
                str(src_file),
                inherited_caps=file_inherited,
                partials=partials,
            )
            rendered = _resolve_reference_paths(
                rendered,
                skill_src_dir,
                skill_dst_dir,
                src_skill_dirs,
                dst_skill_dirs,
                str(src_file),
            )
            dst_file.write_text(rendered, encoding="utf-8")
        else:
            shutil.copy2(src_file, dst_file)
        written.append(dst_file)
    return True


def render_harness(
    src_dir: Path,
    harness: HarnessConfig,
    schema: HarnessSchema,
    home_dir: Path | None = None,
    # None when installing directly to resolved paths under home_dir; set to redirect output into a preview directory.
    dry_run_dir: Path | None = None,
) -> RenderReport:
    """Render skills, plugins, and global rules for one harness."""
    validate_sources(src_dir, schema)
    partials = _load_partials(src_dir)

    base_home = (home_dir if home_dir is not None else Path.home()).resolve()
    if dry_run_dir is not None:
        base_home = dry_run_dir.resolve()
        base_home.mkdir(parents=True, exist_ok=True)

    skills_dst = _resolve_under_home(
        harness.install.skills_dir, base_home, f"{harness.id}:install.skills_dir"
    )
    plugins_dst = (
        _resolve_under_home(
            harness.install.plugins_dir, base_home, f"{harness.id}:install.plugins_dir"
        )
        if harness.install.plugins_dir is not None
        else None
    )
    rules_dst = (
        _resolve_under_home(
            harness.install.rules_file, base_home, f"{harness.id}:install.rules_file"
        )
        if harness.install.rules_file is not None
        else None
    )

    src_skill_dirs = _collect_src_skill_dirs(src_dir)
    dst_skill_dirs: dict[str, Path] = {
        skill_dir.name: skills_dst / skill_dir.name
        for skill_dir in _iter_skill_dirs(src_dir / "skills")
    }
    plugins_root = src_dir / "plugins"
    if plugins_root.is_dir():
        if harness.install.plugins_mode == "native":
            assert plugins_dst is not None
            for plugin_dir in _iter_skill_dirs(plugins_root):
                for skill_dir in _iter_skill_dirs(plugin_dir / "skills"):
                    dst_skill_dirs.setdefault(
                        skill_dir.name, plugins_dst / plugin_dir.name / "skills" / skill_dir.name
                    )
        elif harness.install.plugins_mode == "flatten_enabled":
            for plugin_dir in _iter_skill_dirs(plugins_root):
                if _read_plugin_disabled(plugin_dir):
                    continue
                for skill_dir in _iter_skill_dirs(plugin_dir / "skills"):
                    dst_skill_dirs.setdefault(skill_dir.name, skills_dst / skill_dir.name)

    written: list[Path] = []
    skipped: list[tuple[str, tuple[str, ...]]] = []
    excluded_names = set(harness.install.exclude_skills)
    excluded_report: list[str] = []
    installed_flat_skill_names: set[str] = set()

    # 1. Core skills
    skills_dst.mkdir(parents=True, exist_ok=True)
    for skill_dir in _iter_skill_dirs(src_dir / "skills"):
        target = skills_dst / skill_dir.name
        if skill_dir.name in excluded_names:
            if target.exists():
                shutil.rmtree(target)
            excluded_report.append(skill_dir.name)
            continue
        rendered = _render_skill_tree(
            skill_dir,
            target,
            harness,
            schema,
            partials,
            src_skill_dirs,
            dst_skill_dirs,
            written,
            skipped,
        )
        if rendered:
            installed_flat_skill_names.add(skill_dir.name)
        elif target.exists():
            shutil.rmtree(target)

    # 2. Plugins
    if plugins_root.is_dir():
        if harness.install.plugins_mode == "native":
            assert plugins_dst is not None
            plugins_dst.mkdir(parents=True, exist_ok=True)
            for plugin_dir in _iter_skill_dirs(plugins_root):
                target_plugin = plugins_dst / plugin_dir.name
                if target_plugin.exists():
                    shutil.rmtree(target_plugin)
                target_plugin.mkdir(parents=True, exist_ok=True)

                manifest_dst = target_plugin / "plugin.json"
                shutil.copy2(plugin_dir / "plugin.json", manifest_dst)
                written.append(manifest_dst)

                for skill_dir in _iter_skill_dirs(plugin_dir / "skills"):
                    if skill_dir.name in excluded_names:
                        if skill_dir.name not in excluded_report:
                            excluded_report.append(skill_dir.name)
                        continue
                    # Remove stale core-skill copy if a skill was migrated into a plugin.
                    stale_core = skills_dst / skill_dir.name
                    if stale_core.exists() and skill_dir.name not in installed_flat_skill_names:
                        shutil.rmtree(stale_core)
                    _render_skill_tree(
                        skill_dir,
                        target_plugin / "skills" / skill_dir.name,
                        harness,
                        schema,
                        partials,
                        src_skill_dirs,
                        dst_skill_dirs,
                        written,
                        skipped,
                    )
        elif harness.install.plugins_mode == "flatten_enabled":
            for plugin_dir in _iter_skill_dirs(plugins_root):
                if _read_plugin_disabled(plugin_dir):
                    continue
                for skill_dir in _iter_skill_dirs(plugin_dir / "skills"):
                    if skill_dir.name in excluded_names:
                        target = skills_dst / skill_dir.name
                        if target.exists():
                            shutil.rmtree(target)
                        if skill_dir.name not in excluded_report:
                            excluded_report.append(skill_dir.name)
                        continue
                    if skill_dir.name in installed_flat_skill_names:
                        raise ValidationError(
                            [
                                f"{harness.id}: flattened plugin skill {skill_dir.name!r} "
                                f"from {plugin_dir.name!r} collides with an existing skill"
                            ]
                        )
                    target = skills_dst / skill_dir.name
                    rendered = _render_skill_tree(
                        skill_dir,
                        target,
                        harness,
                        schema,
                        partials,
                        src_skill_dirs,
                        dst_skill_dirs,
                        written,
                        skipped,
                    )
                    if rendered:
                        installed_flat_skill_names.add(skill_dir.name)
                    elif target.exists():
                        shutil.rmtree(target)

    # 3. Global rules
    rules_src = src_dir / "rules" / "global.md"
    if rules_dst is not None and rules_src.is_file():
        rules_dst.parent.mkdir(parents=True, exist_ok=True)
        rendered_rules = render_template(
            rules_src.read_text(encoding="utf-8"),
            harness,
            schema,
            str(rules_src),
            partials=partials,
        )
        rules_dst.write_text(rendered_rules, encoding="utf-8")
        written.append(rules_dst)

    return RenderReport(
        harness_id=harness.id,
        written_files=tuple(written),
        skipped_skills=tuple(skipped),
        excluded_skills=tuple(excluded_report),
    )


def discover_harnesses(harnesses_dir: Path) -> list[Path]:
    if not harnesses_dir.is_dir():
        return []
    return sorted(
        p for p in harnesses_dir.glob("*.json") if p.is_file() and p.name != "schema.json"
    )


def _clean_targets_for_harness(
    harness: HarnessConfig, src_dir: Path, home_dir: Path
) -> list[Path]:
    base_home = home_dir.resolve()
    targets: list[Path] = [
        _resolve_under_home(
            harness.install.skills_dir, base_home, f"{harness.id}:install.skills_dir"
        )
    ]
    if harness.install.plugins_mode == "native" and harness.install.plugins_dir is not None:
        plugins_dst = _resolve_under_home(
            harness.install.plugins_dir, base_home, f"{harness.id}:install.plugins_dir"
        )
        for plugin_dir in _iter_skill_dirs(src_dir / "plugins"):
            targets.append(plugins_dst / plugin_dir.name)
    return targets


def main(argv: list[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Validate and render GTD harness bundles.")
    parser.add_argument("--src-dir", type=Path, default=repo_root / "src")
    parser.add_argument("--harnesses-dir", type=Path, default=repo_root / "harnesses")
    parser.add_argument("--home", type=Path, default=None)

    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--validate",
        nargs="*",
        metavar="HARNESS_JSON",
        help="Validate schema, src/ templates, and specified (or all discovered) harness manifests.",
    )
    mode.add_argument(
        "--render",
        action="store_true",
        help="Render skills, plugins, and rules for --harness (or all discovered harnesses).",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Render into --out directory for inspection without touching $HOME.",
    )
    mode.add_argument(
        "--list-harnesses",
        action="store_true",
        help="Print discovered harness IDs one per line.",
    )
    mode.add_argument(
        "--clean-targets",
        action="store_true",
        help="Print resolved target directories to clean for --harness (or all discovered harnesses).",
    )

    parser.add_argument("--harness", action="append", default=[], help="Target harness ID(s).")
    parser.add_argument("--out", type=Path, default=None, help="Output directory for --dry-run.")

    args = parser.parse_args(argv)
    schema_path = args.harnesses_dir / "schema.json"

    try:
        if args.list_harnesses:
            for p in discover_harnesses(args.harnesses_dir):
                print(p.stem)
            return 0

        schema = load_schema(schema_path)

        if args.validate is not None:
            validate_sources(args.src_dir, schema)
            partials = _load_partials(args.src_dir)
            targets = (
                [Path(p) for p in args.validate]
                if args.validate
                else discover_harnesses(args.harnesses_dir)
            )
            if not targets:
                raise ValidationError([f"{args.harnesses_dir}: no harness manifests found"])
            for manifest_path in targets:
                harness = load_harness(manifest_path, schema)
                # Verify full rendering in-memory / temp dry-run catches any runtime collision.
                excluded_names = set(harness.install.exclude_skills)
                for skill_dir in _iter_skill_dirs(args.src_dir / "skills"):
                    if skill_dir.name in excluded_names:
                        continue
                    req = _skill_required_capabilities(skill_dir, schema)
                    if all(harness.capabilities.get(c, False) for c in req):
                        inherited = schema.expand_capabilities(req)
                        skill_md = skill_dir / "SKILL.md"
                        for md in sorted(skill_dir.rglob("*.md")):
                            render_template(
                                md.read_text(encoding="utf-8"),
                                harness,
                                schema,
                                str(md),
                                inherited_caps=frozenset() if md == skill_md else inherited,
                                partials=partials,
                            )
                plugins_root = args.src_dir / "plugins"
                if plugins_root.is_dir() and harness.install.plugins_mode != "none":
                    seen_flat: set[str] = {
                        d.name
                        for d in _iter_skill_dirs(args.src_dir / "skills")
                        if d.name not in excluded_names
                        and all(
                            harness.capabilities.get(c, False)
                            for c in _skill_required_capabilities(d, schema)
                        )
                    }
                    for plugin_dir in _iter_skill_dirs(plugins_root):
                        if harness.install.plugins_mode == "flatten_enabled" and _read_plugin_disabled(
                            plugin_dir
                        ):
                            continue
                        for skill_dir in _iter_skill_dirs(plugin_dir / "skills"):
                            if skill_dir.name in excluded_names:
                                continue
                            req = _skill_required_capabilities(skill_dir, schema)
                            if not all(harness.capabilities.get(c, False) for c in req):
                                continue
                            if harness.install.plugins_mode == "flatten_enabled":
                                if skill_dir.name in seen_flat:
                                    raise ValidationError(
                                        [
                                            f"{harness.id}: flattened plugin skill {skill_dir.name!r} "
                                            f"from {plugin_dir.name!r} collides with an existing skill"
                                        ]
                                    )
                                seen_flat.add(skill_dir.name)
                            inherited = schema.expand_capabilities(req)
                            skill_md = skill_dir / "SKILL.md"
                            for md in sorted(skill_dir.rglob("*.md")):
                                render_template(
                                    md.read_text(encoding="utf-8"),
                                    harness,
                                    schema,
                                    str(md),
                                    inherited_caps=frozenset() if md == skill_md else inherited,
                                    partials=partials,
                                )
                rules_src = args.src_dir / "rules" / "global.md"
                if harness.install.rules_file is not None and rules_src.is_file():
                    render_template(
                        rules_src.read_text(encoding="utf-8"),
                        harness,
                        schema,
                        str(rules_src),
                        partials=partials,
                    )
                print(f"OK: {harness.id} ({manifest_path})")
            return 0

        harness_paths = (
            [args.harnesses_dir / f"{hid}.json" for hid in args.harness]
            if args.harness
            else discover_harnesses(args.harnesses_dir)
        )
        if not harness_paths:
            raise ValidationError([f"{args.harnesses_dir}: no harness manifests found"])

        harnesses = [load_harness(p, schema) for p in harness_paths]

        if args.clean_targets:
            home_dir = args.home if args.home is not None else Path.home()
            for harness in harnesses:
                for target in _clean_targets_for_harness(harness, args.src_dir, home_dir):
                    print(target)
            return 0

        if args.dry_run:
            if args.out is None:
                raise ValidationError(["--dry-run requires --out <directory>"])
            for harness in harnesses:
                out_dir = args.out / harness.id if len(harnesses) > 1 else args.out
                report = render_harness(
                    args.src_dir, harness, schema, dry_run_dir=out_dir
                )
                print(
                    f"Dry-run {report.harness_id}: {len(report.written_files)} files -> {out_dir}"
                )
                for skill_name, missing_caps in report.skipped_skills:
                    print(
                        f"  Skipped skill '{skill_name}' (missing capabilities: {', '.join(missing_caps)})"
                    )
                for skill_name in report.excluded_skills:
                    print(f"  Excluded skill '{skill_name}' (harness manifest)")
            return 0

        # --render
        for harness in harnesses:
            report = render_harness(args.src_dir, harness, schema, home_dir=args.home)
            print(f"Rendered {report.harness_id}: {len(report.written_files)} files")
            for skill_name, missing_caps in report.skipped_skills:
                print(
                    f"  Skipped skill '{skill_name}' (missing capabilities: {', '.join(missing_caps)})"
                )
            for skill_name in report.excluded_skills:
                print(f"  Excluded skill '{skill_name}' (harness manifest)")
        return 0
    except ValidationError as exc:
        print(f"Validation error:\n{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
