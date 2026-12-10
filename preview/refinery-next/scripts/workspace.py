"""Locate the existing control plane before any candidate writes."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil

from _git import resolve_repo_context, run_git


def redirected(path):
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def package():
    root = Path(__file__).resolve().parents[1]
    manifest = json.loads((root / "source.json").read_text(encoding="utf-8"))
    if not re.fullmatch(r"[0-9a-f]{40,64}", manifest["commit"]):
        raise ValueError("invalid staged source commit")
    for name, expected in manifest["files"].items():
        if digest(root / name) != expected:
            raise ValueError(f"staged skill differs from source: {name}")
    return {"path": str(root / "SKILL.md"), "commit": manifest["commit"],
            "sha256": manifest["files"]["SKILL.md"]}


def locate(start):
    start = start.resolve(strict=True)
    if not start.is_dir():
        raise ValueError("workspace must be a directory")
    ancestors = (start, *start.parents)
    git_root = next((p for p in ancestors if os.path.lexists(p / ".git")
                     or ((p / "HEAD").is_file() and (p / "objects").is_dir())), None)
    tracked = set()
    if git_root is not None:
        if not shutil.which("git"):
            raise ValueError("Git is required to locate this checkout's primary workspace")
        root = Path(resolve_repo_context(str(start))["primary"])
        tracked = set(run_git(root, "ls-files", "-z", "--", ".refinery").stdout.split("\0")) - {""}
        if run_git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode == 0:
            tracked.update(filter(None, run_git(root, "ls-tree", "-r", "-z", "--name-only",
                                                "HEAD", "--", ".refinery").stdout.split("\0")))
    else:
        root = next((p for p in ancestors if os.path.lexists(p / ".refinery")), start)
    kit = root / ".refinery"
    state = kit / "state"
    tasks = state / "tasks"
    for path in (kit, state, tasks):
        if os.path.lexists(path) and (redirected(path) or not path.is_dir()):
            return root, "ambiguous"
    if any(p == ".refinery/state/tasks" or p.startswith(".refinery/state/tasks/") for p in tracked):
        return root, "ambiguous"
    legacy = (kit / "config.json", state / "QUEUE.json", state / "MERGE_LEDGER.jsonl")
    if all(p.is_file() and not redirected(p) for p in legacy):
        q = json.loads(legacy[1].read_text(encoding="utf-8"))
        if (not tasks.exists() and isinstance(q, dict) and q.get("control_plane") == "refinery"
                and type(q.get("schema_version")) is int and q["schema_version"] == 1
                and isinstance(q.get("slots"), dict)):
            return root, "legacy"
        return root, "ambiguous"
    if tracked or (kit.exists() and any(p != state for p in kit.iterdir())):
        return root, "ambiguous"
    if state.exists() and any(p != tasks for p in state.iterdir()):
        return root, "ambiguous"
    return root, "new"
