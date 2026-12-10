from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Tuple

OWNER_RE = re.compile(r"^[A-Za-z0-9-]+$")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
PER_PR_FILE_RE = re.compile(r"^\d+\.")
PER_REPO_DIRS = ("desk", "running", "try", "logs", "diffs")
SHARED_STATE_KEYS = ("last_ts", "slack_error_notified_at", "last_tick_at")
SPLIT_OFF_STATE_KEYS = ("last_ts", "slack_error_notified_at")
BAD_REPO = "Type a repo as owner/name or paste its GitHub link"


class RepoError(ValueError):
    pass


@dataclass
class Entry:
    repo: str
    checkout: str = ""
    enabled: bool = True


def normalise(text: str) -> str:
    raw = (text or "").strip()
    if not raw or re.search(r"\s", raw):
        raise RepoError(BAD_REPO)
    raw = re.split(r"[?#]", raw, 1)[0]
    had_host = False
    match = re.match(r"^(?:https?://)?(?:www\.)?github\.com/", raw, re.I)
    if match:
        raw = raw[match.end():]
        had_host = True
    parts = [p for p in raw.split("/") if p]
    if len(parts) < 2 or (len(parts) > 2 and not had_host):
        raise RepoError(BAD_REPO)
    owner, name = parts[0], parts[1]
    if name.lower().endswith(".git"):
        name = name[:-4]
    if not OWNER_RE.match(owner) or not NAME_RE.match(name) or name in (".", "..") or owner[0] in "-." or name[0] == "-":
        raise RepoError(BAD_REPO)
    return f"{owner}/{name}"


def key(repo: str) -> str:
    return repo.lower()


def parse_entries(value) -> List[Entry]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise RepoError("repos must be a list")
    entries: List[Entry] = []
    seen = set()
    for item in value:
        if not isinstance(item, dict):
            raise RepoError("Each repo must be an object with a repo name")
        repo = normalise(str(item.get("repo", "")))
        checkout = item.get("checkout", "")
        enabled = item.get("enabled", True)
        if not isinstance(checkout, str):
            raise RepoError(f"{repo}: checkout must be text")
        if not isinstance(enabled, bool):
            raise RepoError(f"{repo}: enabled must be true or false")
        if key(repo) in seen:
            raise RepoError(f"{repo} is listed twice")
        seen.add(key(repo))
        entries.append(Entry(repo=repo, checkout=checkout.strip(), enabled=enabled))
    return entries


def entries_to_value(entries: List[Entry]) -> List[dict]:
    return [{"repo": e.repo, "checkout": e.checkout, "enabled": e.enabled} for e in entries]


def folder(reviews_root: Path, repo: str) -> Path:
    owner, name = key(repo).split("/", 1)
    return Path(reviews_root) / "repos" / owner / name


def checkout_path(clones_root: Path, entry: Entry) -> Path:
    if entry.checkout:
        return Path(entry.checkout).expanduser()
    owner, name = key(entry.repo).split("/", 1)
    return Path(clones_root) / owner / name


def check_checkouts(entries: List[Entry], clones_root: Path) -> None:
    seen = {}
    for entry in entries:
        path = str(checkout_path(clones_root, entry).expanduser().resolve()).casefold()
        if path in seen:
            raise RepoError(f"{seen[path]} already uses that checkout")
        seen[path] = entry.repo


def known_folders(reviews_root: Path) -> List[Tuple[str, Path]]:
    base = Path(reviews_root) / "repos"
    found: List[Tuple[str, Path]] = []
    if not base.is_dir():
        return found
    for owner in sorted(base.iterdir()):
        if not owner.is_dir():
            continue
        for name in sorted(owner.iterdir()):
            if name.is_dir():
                found.append((f"{owner.name}/{name.name}".lower(), name))
    return found


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json_object(path: Path):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _max_strikes(a, b):
    try:
        return max(a, b)
    except TypeError:
        return a


def _merge_repo_state(dest_state: dict, top_state: dict) -> dict:
    merged = dict(dest_state)
    reviewed = top_state.get("reviewed")
    if isinstance(reviewed, dict):
        base = merged.get("reviewed")
        merged["reviewed"] = {**reviewed, **(base if isinstance(base, dict) else {})}
    failures = top_state.get("failures")
    if isinstance(failures, dict):
        base = merged.get("failures")
        base = base if isinstance(base, dict) else {}
        merged["failures"] = {
            k: _max_strikes(base[k], failures[k]) if k in base else failures[k] for k in failures
        }
        merged["failures"].update({k: v for k, v in base.items() if k not in failures})
    return merged


def _move_file(src: Path, target: Path) -> bool:
    """Move src to target; an existing target is replaced only by a strictly newer src."""
    if target.exists() or target.is_symlink():
        try:
            if not target.is_file() or src.lstat().st_mtime <= target.lstat().st_mtime:
                return False
        except OSError:
            return False
        os.replace(src, target)
        return True
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(target))
    return True


def _merge_index(src: Path, target: Path) -> bool:
    """Prepend the top-level index lines the repo copy lacks, keeping their order, then drop the top-level file."""
    existing = target.read_text()
    known = set(existing.splitlines())
    new = [line for line in src.read_text().splitlines() if line not in known]
    if new:
        _write_atomic(target, "\n".join(new) + "\n" + existing)
    src.unlink()
    return True


def _move_tree(src: Path, dest: Path) -> int:
    moved = 0
    for path in sorted(src.rglob("*")):
        if not path.is_file() and not path.is_symlink():
            continue
        moved += _move_file(path, dest / path.relative_to(src))
    for path in sorted(src.rglob("*"), reverse=True):
        if path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass
    try:
        src.rmdir()
    except OSError:
        pass
    return moved


def sweep(reviews_root: Path, dest: Path) -> int:
    reviews_root, dest = Path(reviews_root), Path(dest)
    moved = 0
    if not reviews_root.is_dir():
        return 0
    for path in sorted(reviews_root.iterdir()):
        if path.is_file() and path.name == "index.md" and (dest / "index.md").is_file():
            moved += _merge_index(path, dest / "index.md")
        elif path.is_file() and (PER_PR_FILE_RE.match(path.name) or path.name == "index.md"):
            moved += _move_file(path, dest / path.name)
        elif path.is_dir() and path.name in PER_REPO_DIRS:
            moved += _move_tree(path, dest / path.name)
    state_path = reviews_root / "state.json"
    state = _read_json_object(state_path) if state_path.is_file() else None
    if state is not None:
        dest_state_path = dest / "state.json"
        if dest_state_path.exists():
            dest_state = _read_json_object(dest_state_path)
            if dest_state is not None:
                _write_atomic(dest_state_path, json.dumps(_merge_repo_state(dest_state, state), indent=2))
        else:
            repo_state = {k: v for k, v in state.items() if k not in SPLIT_OFF_STATE_KEYS}
            _write_atomic(dest_state_path, json.dumps(repo_state, indent=2))
            moved += 1
    return moved


def has_top_level_reviews(reviews_root: Path) -> bool:
    reviews_root = Path(reviews_root)
    if not reviews_root.is_dir():
        return False
    for path in reviews_root.iterdir():
        if path.is_file() and (PER_PR_FILE_RE.match(path.name) or path.name == "index.md"):
            return True
        if path.is_dir() and path.name in PER_REPO_DIRS and any(p.is_file() for p in path.rglob("*")):
            return True
    state_path = reviews_root / "state.json"
    if state_path.is_file():
        return any(k not in SHARED_STATE_KEYS for k in (_read_json_object(state_path) or {}))
    return False


def migrate(reviews_root: Path, repo: str, now: datetime) -> str:
    reviews_root = Path(reviews_root)
    repos_dir = reviews_root / "repos"
    marker = repos_dir / ".migrated"
    migrating = repos_dir / ".migrating"
    if marker.exists():
        return "done"
    record = _read_json_object(migrating) if migrating.exists() else None
    if migrating.exists() and record is None:
        record = {}
    if record is None:
        if not has_top_level_reviews(reviews_root):
            repos_dir.mkdir(parents=True, exist_ok=True)
            marker.write_text("")
            return "nothing"
        backup = reviews_root.parent / f"{reviews_root.name}.bak-{now:%Y%m%d-%H%M%S}"
        attempt = 1
        while backup.exists():
            attempt += 1
            backup = reviews_root.parent / f"{reviews_root.name}.bak-{now:%Y%m%d-%H%M%S}-{attempt}"
        repos_dir.mkdir(parents=True, exist_ok=True)
        record = {"backup": str(backup), "complete": False}
        _write_atomic(migrating, json.dumps(record))
    if record.get("complete") is not True:
        backup = Path(record["backup"]) if record.get("backup") else None
        if backup is None:
            raise RuntimeError(f"{migrating} names no backup path; remove it to start the migration over")
        if backup.exists():
            shutil.rmtree(backup)

        def skip_repos(directory, names):
            return ["repos"] if Path(directory) == reviews_root and "repos" in names else []

        shutil.copytree(reviews_root, backup, ignore=skip_repos)
        _write_atomic(migrating, json.dumps({"backup": str(backup), "complete": True}))
    sweep(reviews_root, folder(reviews_root, repo))
    _write_atomic(marker, "")
    try:
        migrating.unlink()
    except OSError:
        pass
    return "moved"
