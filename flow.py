"""Review flow: ordered steps saved as markdown files with front matter."""
from __future__ import annotations

import copy
import json
import os
import re
import shutil
import threading
import time
from functools import wraps
from dataclasses import dataclass, field
from pathlib import Path

import repos

KINDS = ("find", "review", "double-check", "notify", "custom")
BUILTIN_NAMES = {"find": "Find PRs", "review": "Review", "double-check": "Double-check", "notify": "Notify"}
ALWAYS_ON_KINDS = ("find", "review")
DEFAULT_CUSTOM_NAME = "New step"
REPORT_SECTION_NAMES = ("Review", "TL;DR", "Candidates checked and dropped")

DEFAULTS = {
    "find": {
        "source": "all",
        "repos": [],
        "skip_own_and_bots": True,
        "hours": {"days": [1, 2, 3, 4, 5], "start": 9, "end": 17},
        "look_back_days": 2,
    },
    "review": {},
    "double-check": {},
    "notify": {"mac": True, "slack_dm": False, "slack_user": ""},
    "custom": {},
}

RESERVED_KEYS = ("step", "name", "enabled", "skills")
MANIFEST = ".tmp-manifest"
TMP_PREFIX = ".tmp-"

_LOCK = threading.RLock()


def _locked(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        with _LOCK:
            return fn(*args, **kwargs)

    return wrapper


class StepError(Exception):
    def __init__(self, file: str, reason: str):
        super().__init__(f"{file}: {reason}")
        self.file = file
        self.reason = reason


@dataclass
class Step:
    file: str
    kind: str
    name: str
    enabled: bool
    skills: list
    settings: dict
    instructions: str


@dataclass
class Flow:
    steps: list = field(default_factory=list)
    errors: list = field(default_factory=list)


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "step"


def _parse_value(raw: str):
    raw = raw.strip()
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _render_value(value) -> str:
    if isinstance(value, str):
        if value and value == value.strip() and "\n" not in value:
            try:
                json.loads(value)
            except ValueError:
                return value
        return json.dumps(value)
    return json.dumps(value)


def parse_step(file: str, text: str) -> Step:
    lines = text.split("\n")
    if not lines or lines[0].rstrip() != "---":
        raise StepError(file, "missing front matter")
    try:
        close = next(i for i in range(1, len(lines)) if lines[i].rstrip() == "---")
    except StopIteration:
        raise StepError(file, "front matter is not closed with ---")
    values = {}
    for number, line in enumerate(lines[1:close], start=2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, raw = line.partition(":")
        if not sep or not key.strip():
            raise StepError(file, f"line {number}: expected 'key: value'")
        values[key.strip()] = _parse_value(raw)
    kind = values.get("step")
    if kind is None:
        raise StepError(file, "missing 'step' key")
    if kind not in KINDS:
        raise StepError(file, f"unknown step kind {kind!r}")
    name = BUILTIN_NAMES.get(kind) or values.get("name", DEFAULT_CUSTOM_NAME)
    enabled = True if kind in ALWAYS_ON_KINDS else values.get("enabled", True)
    skills = values.get("skills", [])
    if not isinstance(name, str):
        raise StepError(file, "name must be text")
    if not isinstance(enabled, bool):
        raise StepError(file, "enabled must be true or false")
    if not isinstance(skills, list) or not all(isinstance(s, str) for s in skills):
        raise StepError(file, "skills must be a list of skill names")
    settings = copy.deepcopy(DEFAULTS[kind])
    settings.update({k: v for k, v in values.items() if k not in RESERVED_KEYS})
    body = "\n".join(lines[close + 1:])
    if body.startswith("\n"):
        body = body[1:]
    return Step(file, kind, name, enabled, skills, settings, body)


def render_step(step: Step) -> str:
    pairs = [("step", step.kind), ("name", step.name), ("enabled", step.enabled), ("skills", step.skills)]
    pairs += list(step.settings.items())
    head = "".join(f"{key}: {_render_value(value)}\n" for key, value in pairs)
    return f"---\n{head}---\n\n{step.instructions}"


def _md_files(flow_dir: Path) -> list:
    return sorted(p.name for p in flow_dir.glob("*.md") if not p.name.startswith("."))


def _recover(flow_dir: Path) -> None:
    manifest_path = flow_dir / MANIFEST
    tmp_files = [p for p in flow_dir.iterdir() if p.name.startswith(TMP_PREFIX) and p.name != MANIFEST]
    manifest = None
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text())
        except ValueError:
            manifest = None
    if manifest is not None:
        for name in manifest:
            tmp = flow_dir / (TMP_PREFIX + name)
            if tmp.exists():
                os.replace(tmp, flow_dir / name)
        for name in _md_files(flow_dir):
            if name not in manifest:
                (flow_dir / name).unlink()
        manifest_path.unlink()
        return
    for tmp in tmp_files:
        final = flow_dir / tmp.name[len(TMP_PREFIX):]
        if final.exists():
            tmp.unlink()
        else:
            os.replace(tmp, final)
    if manifest_path.exists():
        manifest_path.unlink()


@_locked
def load_flow(flow_dir: Path) -> Flow:
    result = Flow()
    if not flow_dir.is_dir():
        return result
    _recover(flow_dir)
    for name in _md_files(flow_dir):
        try:
            result.steps.append(parse_step(name, (flow_dir / name).read_text()))
        except StepError as err:
            result.errors.append({"file": err.file, "reason": err.reason})
        except UnicodeDecodeError:
            result.errors.append({"file": name, "reason": "file is not valid UTF-8 text"})
    return result


def order_problem(steps: list):
    kinds = [s.kind for s in steps]
    if kinds.count("review") > 1:
        return "Only one Review step is allowed"
    if kinds.count("find") != 1 or kinds[0] != "find":
        return "Find PRs must be first"
    if kinds.count("review") != 1 or kinds[1:2] != ["review"]:
        return "Review must come right after Find PRs"
    if kinds.count("notify") != 1 or kinds[-1] != "notify":
        return "Notify must be last"
    return None


def runnable_problem(flow: Flow):
    if flow.errors:
        first = flow.errors[0]
        return f"{first['file']}: {first['reason']}"
    problem = order_problem(flow.steps)
    if problem:
        return problem
    try:
        entries = repos.parse_entries(flow.steps[0].settings.get("repos"))
    except repos.RepoError as error:
        return f"{flow.steps[0].file}: {error}"
    if not any(entry.enabled for entry in entries):
        return "Add a repo to watch"
    return None


def _checked_name(flow_dir: Path, file: str) -> Path:
    if os.path.basename(file) != file or not file.endswith(".md") or file.startswith("."):
        raise StepError(file, "invalid step file name")
    path = flow_dir / file
    if not path.is_file():
        raise StepError(file, "no such step file")
    return path


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(TMP_PREFIX + path.name)
    tmp.write_text(text)
    os.replace(tmp, path)


def _validated_changes(file: str, data: dict) -> dict:
    changes = {}
    if "instructions" in data:
        if not isinstance(data["instructions"], str):
            raise StepError(file, "instructions must be text")
        changes["instructions"] = data["instructions"]
    if "skills" in data:
        skills = data["skills"]
        if not isinstance(skills, list) or not all(isinstance(s, str) and s.strip() for s in skills):
            raise StepError(file, "skills must be a list of non-empty skill names")
        changes["skills"] = skills
    if "settings" in data:
        settings = data["settings"]
        if not isinstance(settings, dict):
            raise StepError(file, "settings must be an object")
        bad = sorted(str(k) for k in settings if not isinstance(k, str) or not k.strip() or ":" in k or k in RESERVED_KEYS)
        if bad:
            raise StepError(file, f"settings keys not allowed: {', '.join(bad)}")
        if "repos" in settings:
            try:
                repos.parse_entries(settings["repos"])
            except repos.RepoError as error:
                raise StepError(file, str(error))
        changes["settings"] = settings
    if "enabled" in data:
        if not isinstance(data["enabled"], bool):
            raise StepError(file, "enabled must be true or false")
        changes["enabled"] = data["enabled"]
    if "name" in data:
        if not isinstance(data["name"], str) or not data["name"].strip() or "\n" in data["name"]:
            raise StepError(file, "name must be a non-empty single line of text")
        changes["name"] = data["name"].strip()
    return changes


def _other_custom_names(flow_dir: Path, skip_file: str) -> set:
    names = set()
    for name in _md_files(flow_dir):
        if name == skip_file:
            continue
        try:
            step = parse_step(name, (flow_dir / name).read_text())
        except (StepError, UnicodeDecodeError):
            continue
        if step.kind == "custom":
            names.add(step.name.strip().lower())
    return names


def _name_clash(flow_dir: Path, file: str, name: str):
    wanted = name.strip().lower()
    if wanted in {n.lower() for n in REPORT_SECTION_NAMES}:
        return f"{name!r} is a section the review report already has; pick another name"
    if wanted in {n.lower() for n in BUILTIN_NAMES.values()}:
        return f"{name!r} is a built-in step's name; pick another name"
    if wanted in _other_custom_names(flow_dir, file):
        return f"another step is already called {name!r}"
    return None


@_locked
def save_step(flow_dir: Path, file: str, data: dict) -> Step:
    """Save edits; a renamed custom step goes through _commit so the old and new file never both show."""
    path = _checked_name(flow_dir, file)
    step = parse_step(file, path.read_text())
    changes = _validated_changes(file, data)
    if "name" in changes and step.kind == "custom":
        clash = _name_clash(flow_dir, file, changes["name"])
        if clash:
            raise StepError(file, clash)
    if "instructions" in changes:
        step.instructions = changes["instructions"]
    if "skills" in changes:
        step.skills = changes["skills"]
    if "settings" in changes:
        step.settings.update(changes["settings"])
    if "enabled" in changes and step.kind not in ALWAYS_ON_KINDS:
        step.enabled = changes["enabled"]
    if "name" in changes and step.kind == "custom":
        step.name = changes["name"]
    new_file = file
    if step.kind == "custom":
        prefix = re.match(r"^(\d+)-", file)
        wanted = f"{prefix.group(1) if prefix else '00'}-{slugify(step.name)}.md"
        if wanted != file and not (flow_dir / wanted).exists():
            new_file = wanted
    step.file = new_file
    text = render_step(step)
    if new_file == file:
        _write_atomic(path, text)
    else:
        ordered = [(new_file if f == file else f, text if f == file else (flow_dir / f).read_text()) for f in _md_files(flow_dir)]
        _commit(flow_dir, ordered)
    return step


def find_entries(flow_dir: Path) -> list:
    for step in load_flow(flow_dir).steps:
        if step.kind == "find":
            try:
                return repos.parse_entries(step.settings.get("repos"))
            except repos.RepoError:
                return []
    return []


@_locked
def set_find_entries(flow_dir: Path, entries: list) -> None:
    for step in load_flow(flow_dir).steps:
        if step.kind == "find":
            step.settings["repos"] = repos.entries_to_value(entries)
            _write_atomic(flow_dir / step.file, render_step(step))
            return
    raise StepError("flow", "there is no Find PRs step")


def _numbered(position: int, file: str) -> str:
    rest = re.sub(r"^\d+-", "", file)
    return f"{position:02d}-{rest}"


def _commit(flow_dir: Path, ordered: list) -> None:
    """Write [(final_name, text)] as the whole flow; load_flow finishes it if interrupted."""
    names = [name for name, _ in ordered]
    for name, text in ordered:
        (flow_dir / (TMP_PREFIX + name)).write_text(text)
    (flow_dir / MANIFEST).write_text(json.dumps(names))
    for name in names:
        os.replace(flow_dir / (TMP_PREFIX + name), flow_dir / name)
    for name in _md_files(flow_dir):
        if name not in names:
            (flow_dir / name).unlink()
    (flow_dir / MANIFEST).unlink()


@_locked
def add_custom_step(flow_dir: Path) -> Step:
    loaded = load_flow(flow_dir)
    kind_by_file = {s.file: s.kind for s in loaded.steps}
    files = _md_files(flow_dir)
    insert_at = next((i for i, f in enumerate(files) if kind_by_file.get(f) == "notify"), len(files))
    name, suffix = DEFAULT_CUSTOM_NAME, 1
    while _name_clash(flow_dir, "", name):
        suffix += 1
        name = f"{DEFAULT_CUSTOM_NAME} {suffix}"
    step = Step("", "custom", name, True, [], copy.deepcopy(DEFAULTS["custom"]), "")
    step.file = f"{insert_at + 1:02d}-{slugify(step.name)}.md"
    texts = [(f, (flow_dir / f).read_text()) for f in files]
    texts.insert(insert_at, (step.file, render_step(step)))
    ordered = [(step.file if f == step.file else _numbered(i + 1, f), t) for i, (f, t) in enumerate(texts)]
    _commit(flow_dir, ordered)
    return step


@_locked
def delete_step(flow_dir: Path, file: str) -> None:
    path = _checked_name(flow_dir, file)
    try:
        step = parse_step(file, path.read_text())
    except StepError:
        step = None
    if step is not None and step.kind in BUILTIN_NAMES:
        raise StepError(file, "built-in steps can't be deleted")
    path.unlink()


@_locked
def reorder(flow_dir: Path, files: list) -> Flow:
    loaded = load_flow(flow_dir)
    current = _md_files(flow_dir)
    if sorted(files) != current:
        raise StepError("flow", "the new order must list every step file exactly once")
    if loaded.errors:
        raise StepError(loaded.errors[0]["file"], "fix this step file before reordering: " + loaded.errors[0]["reason"])
    by_file = {s.file: s for s in loaded.steps}
    problem = order_problem([by_file[f] for f in files])
    if problem:
        raise StepError("flow", problem)
    ordered = [(_numbered(i + 1, f), (flow_dir / f).read_text()) for i, f in enumerate(files)]
    _commit(flow_dir, ordered)
    return load_flow(flow_dir)


@_locked
def reset_to_starter(flow_dir: Path, starter_dir: Path) -> Path:
    backup = flow_dir.with_name(f"{flow_dir.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.move(str(flow_dir), str(backup))
    shutil.copytree(starter_dir, flow_dir)
    return backup


@_locked
def ensure_flow(flow_dir: Path, starter_dir: Path) -> None:
    if not flow_dir.exists():
        shutil.copytree(starter_dir, flow_dir)


def _front_matter_field(text: str, key: str) -> str:
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return ""
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            break
        head, sep, value = line.partition(":")
        if sep and head.strip() == key:
            value = value.strip()
            if value in (">", "|", ">-", "|-"):
                value = next((l.strip() for l in lines[i + 1:] if l.strip()), "")
            return value
    return ""


def list_skills(dirs: list) -> list:
    found = {}
    for base in dirs:
        if not base.is_dir():
            continue
        for skill_file in sorted(base.glob("*/SKILL.md")):
            try:
                text = skill_file.read_text()
            except (OSError, UnicodeDecodeError):
                continue
            name = _front_matter_field(text, "name") or skill_file.parent.name
            found.setdefault(
                name,
                {"name": name, "description": _front_matter_field(text, "description"), "path": str(skill_file)},
            )
    return [found[name] for name in sorted(found)]
