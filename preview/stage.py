"""Stage a committed candidate in a project-local skill directory for evaluation."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
CANDIDATE = "refinery-next"
SHARED = ("_fs.py", "_git.py", "_state.py", "_review.py", "_roster.py")


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def stage(workspace, host):
    workspace = workspace.resolve(strict=True)
    if not workspace.is_dir() or workspace in (Path.home(), Path(workspace.anchor)):
        raise ValueError("select an isolated project directory")
    folder = ".claude" if host == "claude" else ".agents"
    parent = workspace / folder / "skills"
    if parent.resolve() != parent:
        raise ValueError("staging through a redirected skill directory is unsupported")
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / CANDIDATE
    if os.path.lexists(target):
        raise ValueError(f"skill already exists: {target}")
    commit = git("rev-parse", "HEAD").decode().strip()
    prefix = f"preview/{CANDIDATE}/"
    sources = git("ls-tree", "-r", "--name-only", "-z", commit, "--", prefix)
    paths = {name[len(prefix):]: name for name in sources.decode().split("\0") if name}
    if "SKILL.md" not in paths or "scripts/task.py" not in paths:
        raise ValueError("candidate must be present in the source commit")
    paths.update({f"scripts/{name}": f"skills/refinery/scripts/{name}" for name in SHARED})
    paths["LICENSE"] = "LICENSE"
    with TemporaryDirectory(dir=parent) as tmp:
        staged = Path(tmp) / CANDIDATE
        hashes = {}
        for name, source in paths.items():
            raw = git("show", f"{commit}:{source}")
            path = staged / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            hashes[name] = hashlib.sha256(raw).hexdigest()
        (staged / "source.json").write_text(json.dumps({"commit": commit, "files": hashes}), encoding="utf-8")
        staged.rename(target)
    return {"skill": str(target / "SKILL.md"), "commit": commit}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("workspace", type=Path)
    cli.add_argument("--host", choices=("codex", "claude", "antigravity", "pi"), required=True)
    opts = cli.parse_args()
    try:
        print(json.dumps(stage(opts.workspace, opts.host)))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        cli.exit(2, f"{error}\n")
