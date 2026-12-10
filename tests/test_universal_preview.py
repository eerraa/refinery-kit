"""Exercise the staged standalone candidate in synthetic, disposable projects."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SHARED = ("_fs.py", "_git.py", "_state.py", "_review.py", "_roster.py")


def run(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def git(root, *args):
    proc = run("git", "-C", str(root), *args)
    if proc.returncode:
        raise RuntimeError(proc.stderr)
    return proc.stdout.strip()


def put(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def init_git(root):
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "commit", "--allow-empty", "-m", "start")


class Preview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        base = Path(cls.tmp.name)
        source = base / "source"
        source.mkdir()
        init_git(source)
        shutil.copytree(ROOT / "preview", source / "preview", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(ROOT / "LICENSE", source / "LICENSE")
        scripts = source / "skills/refinery/scripts"
        scripts.mkdir(parents=True)
        for name in SHARED:
            shutil.copyfile(ROOT / "skills/refinery/scripts" / name, scripts / name)
        git(source, "add", ".")
        git(source, "commit", "-m", "fixture package")
        cls.revision = git(source, "rev-parse", "HEAD")
        staged = base / "host"
        staged.mkdir()
        proc = run(sys.executable, "-B", str(source / "preview/stage.py"), str(staged), "--host", "claude")
        if proc.returncode:
            raise RuntimeError(proc.stderr)
        cls.skill = Path(json.loads(proc.stdout)["skill"])
        cls.cli = cls.skill.parent / "scripts/task.py"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.doc = self.root / "answer.txt"
        self.doc.write_bytes(b"version one")

    def command(self, *args, workspace=None):
        return [sys.executable, "-B", str(self.cli), "--workspace", str(workspace or self.root), *map(str, args)]

    def call(self, *args, workspace=None, ok=True):
        proc = run(*self.command(*args, workspace=workspace))
        if not ok:
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            return
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def start(self, *args):
        opened = self.call("start", "--goal", "Correct the note", "--target", "answer.txt", *args)
        return opened["task"], opened["generation"]

    def test_minimal_provenance_receipt_and_git_status(self):
        init_git(self.root)
        git(self.root, "add", "answer.txt")
        git(self.root, "commit", "-m", "answer")
        before = git(self.root, "status", "--porcelain", "-uall")
        task, gen = self.start()
        self.call("finish", task, gen, "checked answer", "--file", "answer.txt")
        folder = self.root / ".refinery/state/tasks" / task
        rows = [json.loads(line) for line in (folder / "MERGE_LEDGER.jsonl").read_bytes().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["package"]["path"], str(self.skill))
        self.assertEqual(rows[0]["package"]["commit"], self.revision)
        self.assertEqual(rows[-1]["evidence"][str(self.doc)], hashlib.sha256(b"version one").hexdigest())
        self.assertEqual(git(self.root, "status", "--porcelain", "-uall"), before)
        self.assertEqual(self.call("status")["unfinished"], [])

    def test_legacy_routing_subdirectory_worktree_and_partial_state(self):
        init_git(self.root)
        state = self.root / ".refinery/state"
        before = self.call("route")
        self.assertEqual(before["route"], "new")
        put(self.root / ".refinery/config.json", {"mode": "private"})
        child = self.root / "nested"
        child.mkdir()
        self.assertEqual(self.call("route", workspace=child)["route"], "ambiguous")
        self.call("start", "--goal", "test", "--target", "x", workspace=child, ok=False)
        self.assertFalse(state.exists())
        queue = {"control_plane": "refinery", "schema_version": 1,
                 "slots": {"first": {"status": "IN_PROGRESS", "jobs": 2},
                           "second": {"status": "IN_PROGRESS", "custom": 9}},
                 "custom_tickets": ["parked"], "handoff": {"when": "after review"}}
        put(state / "QUEUE.json", queue)
        put(state / "MERGE_LEDGER.jsonl", {"event": "DISPATCH", "ticket": "example"})
        snapshot = {p.name: p.read_bytes() for p in state.iterdir()}
        self.assertEqual(self.call("route", workspace=child)["route"], "legacy")
        linked = self.root / "other"
        git(self.root, "worktree", "add", "--detach", str(linked), "HEAD")
        self.assertEqual(self.call("route", workspace=linked)["route"], "legacy")
        self.call("start", "--goal", "test", "--target", "x", workspace=linked, ok=False)
        self.assertEqual({p.name: p.read_bytes() for p in state.iterdir()}, snapshot)
        self.assertFalse((linked / ".refinery").exists())

    def test_resume_race_torn_tail_and_late_attempt(self):
        task, gen = self.start()
        a = self.call("intent", task, gen, "draft", "local", "draft the note")
        log = self.root / ".refinery/state/tasks" / task / "MERGE_LEDGER.jsonl"
        with log.open("ab") as stream:
            stream.write(b'{"torn')
        with subprocess.Popen(self.command("resume", task, gen), stdout=subprocess.PIPE, stderr=subprocess.PIPE) as one:
            second = run(*self.command("resume", task, gen))
            one.communicate(timeout=20)
            self.assertEqual(sum(rc == 0 for rc in (one.returncode, second.returncode)), 1)
        self.assertIn(b'{"torn', (log.parent / "MERGE_LEDGER.torn").read_bytes())
        self.call("note", task, gen, "stale", ok=False)
        b = self.call("intent", task, 2, "draft", "local", "continue", "--replace")
        self.assertNotEqual(a["place"], b["place"])
        isolated = Path(b["place"]) / "result.txt"
        isolated.parent.mkdir(parents=True)
        isolated.write_bytes(b"new result")
        self.call("result", task, 2, "draft", a["attempt"], "done", "--file", isolated, ok=False)
        self.call("result", task, 2, "draft", b["attempt"], "done", "--file", self.doc, ok=False)
        self.call("result", task, 2, "draft", b["attempt"], "done", "--file", isolated)
        self.call("finish", task, 2, "complete", "--file", isolated)

    def test_unknown_external_effect_survives_recovery(self):
        task, gen = self.start("--id", "a" * 32)
        self.assertEqual(self.start("--id", "a" * 32), (task, gen))
        a = self.call("intent", task, gen, "send-once", "external", "send request")
        state = self.call("resume", task, gen)
        self.assertEqual(state["actions"]["send-once"]["outcome"], "pending")
        self.call("intent", task, 2, "send-once", "external", "retry", "--replace", ok=False)
        self.call("finish", task, 2, "all done", "--file", self.doc, ok=False)
        self.call("result", task, 2, "send-once", a["attempt"], "done", "--file", self.doc)
        self.call("intent", task, 2, "send-once", "external", "retry", "--replace", ok=False)

    def test_review_requires_fresh_attempt_matching_artifact_and_verdict(self):
        task, gen = self.start("--require-review")
        self.call("finish", task, gen, "complete", "--file", self.doc, ok=False)
        key = "audit"
        old = self.call("intent", task, gen, key, "review", "check result", "--file", self.doc)
        new = self.call("intent", task, gen, key, "review", "check result", "--file", self.doc, "--replace")
        report = self.root / "verdict.json"
        record = {"reviewer": "context-B", "outcome": "approved", "inputs": new["inputs"], "attempt": old["attempt"]}
        put(report, record)
        result = ("result", task, gen, key, new["attempt"], "approved", "--reviewer", "context-B", "--file", report)
        self.call(*result, ok=False)
        put(report, dict(record, attempt=new["attempt"]))
        self.call(*result)
        self.doc.write_bytes(b"new revision")
        self.call("finish", task, gen, "complete", "--file", self.doc, ok=False)
        self.doc.write_bytes(b"version one")
        self.call("finish", task, gen, "complete", "--file", self.doc)

    def test_check_runs_keep_missing_supplement_and_exact_inputs(self):
        task, gen = self.start()
        manifest = self.root / "checks.json"
        inputs = {str(self.doc): hashlib.sha256(self.doc.read_bytes()).hexdigest()}
        spec = {"run": "first", "planned": ["a", "b", "c"], "results": {"a": "PASS", "b": "FAIL"}, "inputs": inputs}
        put(manifest, spec)
        self.call("checks", task, gen, manifest)
        supplement = self.root / "supplement.json"
        put(supplement, dict(spec, run="extra", supplements="first", results=dict.fromkeys("abc", "PASS")))
        state = self.call("checks", task, gen, supplement)["checks"]
        self.assertEqual(state["first"]["missing"], ["c"])
        self.assertEqual(state["first"]["counts"], {"PASS": 1, "FAIL": 1})
        for key in ("first", "extra"):
            self.call("finish", task, gen, "complete", "--file", self.doc, "--passing-run", key, ok=False)
        passed = self.root / "passed.json"
        put(passed, dict(spec, run="fresh", results=dict.fromkeys("abc", "PASS")))
        self.call("checks", task, gen, passed)
        self.doc.write_bytes(b"different")
        self.call("finish", task, gen, "complete", "--file", self.doc, "--passing-run", "fresh", ok=False)
        self.doc.write_bytes(b"version one")
        self.call("finish", task, gen, "complete", "--file", self.doc, "--passing-run", "fresh")

    def test_short_skill_and_reference_route(self):
        text = self.skill.read_text(encoding="utf-8")
        self.assertLessEqual(len(text.split()), 1050)
        self.assertNotRegex(text, r"(?i)\b(?:gpt-[0-9]|opus[- ][0-9]|gemini[- ][0-9])")
        task, _ = self.start()
        child = self.root / "nested"
        child.mkdir()
        self.assertEqual(self.call("status", workspace=child)["unfinished"][0]["task"], task)
        self.assertEqual(self.call("route", workspace=child)["route"], "new")

    def test_process_loss_on_each_side_of_external_dispatch(self):
        child = (
            "import json, os, pathlib, subprocess, sys\n"
            "cli, root, task, point = sys.argv[1:]\n"
            "def call(*args):\n"
            "    return json.loads(subprocess.check_output([sys.executable, '-B', cli, '--workspace', root, *args]))\n"
            "a = call('intent', task, '1', 'deliver', 'external', 'deliver once')\n"
            "if point == 'before-send': os._exit(73)\n"
            "remote = pathlib.Path(root) / (task + '.remote')\n"
            "with remote.open('xb') as f:\n"
            "    f.write(b'one delivery'); f.flush(); os.fsync(f.fileno())\n"
            "if point == 'lost-response': os._exit(73)\n"
            "call('handle', task, '1', 'deliver', a['attempt'], 'host-handle')\n"
            "if point == 'before-result': os._exit(73)\n"
            "call('result', task, '1', 'deliver', a['attempt'], 'done', '--file', str(remote))\n"
            "os._exit(73)\n"
        )
        for point in ("before-send", "lost-response", "before-result", "lost-result-ack"):
            with self.subTest(point=point):
                task, _ = self.start()
                crash = run(sys.executable, "-B", "-c", child, str(self.cli), str(self.root), task, point)
                self.assertEqual(crash.returncode, 73, crash.stderr)
                resumed = self.call("resume", task, 1)
                action = resumed["actions"]["deliver"]
                self.assertEqual(action.get("handle"), "host-handle" if point in ("before-result", "lost-result-ack") else None)
                remote = self.root / (task + ".remote")
                self.assertEqual(remote.exists(), point != "before-send")
                if action["outcome"] == "pending":
                    self.call("intent", task, 2, "deliver", "external", "repeat", "--replace", ok=False)
                    if remote.exists():
                        self.call("result", task, 2, "deliver", action["attempt"], "done", "--file", remote)
                    else:
                        absent = self.root / (task + ".absent")
                        absent.write_text("the recipient has no delivery with this key", encoding="utf-8")
                        self.call("result", task, 2, "deliver", action["attempt"], "not-run", "--file", absent)
                        retry = self.call("intent", task, 2, "deliver", "external", "retry", "--replace")
                        with remote.open("xb") as stream:
                            stream.write(b"one delivery")
                        self.call("result", task, 2, "deliver", retry["attempt"], "done", "--file", remote)
                self.assertEqual(remote.read_bytes(), b"one delivery")
                self.call("finish", task, 2, "observed", "--file", remote)

    def test_conflicting_check_results_and_torn_status_are_read_only(self):
        task, gen = self.start()
        log = self.root / ".refinery/state/tasks" / task / "MERGE_LEDGER.jsonl"
        manifest = self.root / "invalid.json"
        manifest.write_bytes(b'{"run":"r","planned":["a"],"results":{"a":"FAIL","a":"PASS"}}')
        before = log.read_bytes()
        self.call("checks", task, gen, manifest, ok=False)
        self.assertEqual(before, log.read_bytes())
        log.write_bytes(before + b'{"partial')
        self.assertIn("warning", self.call("status", task))
        self.assertEqual(log.read_bytes(), before + b'{"partial')

    def test_tracked_control_files_never_become_candidate_state(self):
        init_git(self.root)
        config = self.root / ".refinery/config.json"
        put(config, {"mode": "team"})
        git(self.root, "add", ".refinery/config.json")
        git(self.root, "commit", "-m", "fixture policy")
        config.unlink()
        self.assertEqual(self.call("route")["route"], "ambiguous")
        self.call("start", "--goal", "x", "--target", "doc", ok=False)
        self.assertFalse((config.parent / "state").exists())

    def test_evidence_uses_the_invoking_worktree_and_subdirectory(self):
        primary = self.root / "primary"
        primary.mkdir()
        init_git(primary)
        (primary / "answer.txt").write_bytes(b"primary")
        git(primary, "add", "answer.txt")
        git(primary, "commit", "-m", "tracked answer")
        linked = self.root / "linked"
        git(primary, "worktree", "add", "--detach", str(linked), "HEAD")
        nested = primary / "docs"
        nested.mkdir()
        for ws in (linked, nested):
            with self.subTest(workspace=ws):
                answer = ws / "answer.txt"
                answer.write_bytes(ws.name.encode())
                evidence = {str(answer): hashlib.sha256(answer.read_bytes()).hexdigest()}
                start = self.call("start", "--goal", "verify", "--target", "answer.txt",
                                  "--require-review", workspace=ws)
                self.assertEqual(start["workspace"], str(ws))
                task = start["task"]
                attempt = self.call("intent", task, 1, "check", "review", "read", "--file", "answer.txt", workspace=ws)
                self.assertEqual(attempt["inputs"], evidence)
                put(ws / "review.json", {"attempt": attempt["attempt"], "outcome": "approved",
                                         "inputs": evidence, "reviewer": "reader"})
                self.call("result", task, 1, "check", attempt["attempt"], "approved", "--reviewer", "reader",
                          "--file", "review.json", workspace=ws)
                put(ws / "checks.json", {"run": "r", "planned": ["a"], "results": {"a": "PASS"},
                                         "inputs": {"answer.txt": evidence[str(answer)]}})
                self.call("checks", task, 1, "checks.json", workspace=ws)
                self.call("finish", task, 1, "verified", "--file", "answer.txt", "--passing-run", "r", workspace=ws)
                self.assertEqual(self.call("status", task, workspace=primary)["evidence"], evidence)
                self.assertFalse((ws / ".refinery").exists())

    def test_status_is_read_only_and_isolates_damaged_tasks(self):
        empty, torn, corrupt, live = [self.start()[0] for _ in range(4)]
        store = self.root / ".refinery/state/tasks"
        def log(task):
            return store / task / "MERGE_LEDGER.jsonl"
        log(empty).write_bytes(b"")
        log(torn).write_bytes(b'{"vers')
        log(corrupt).write_bytes(log(corrupt).read_bytes() + b"bad row\n{}\n")
        for task in (empty, torn, corrupt, live):
            (store / task / ".lock").unlink()
        snapshot = {p: p.read_bytes() for p in store.rglob("*") if p.is_file()}
        seen = {row["task"]: row for row in self.call("status")["unfinished"]}
        self.assertEqual(set(seen), {empty, torn, corrupt, live})
        self.assertEqual(seen[empty]["status"], "incomplete start")
        self.assertEqual(seen[torn]["warning"], "torn start record")
        self.assertEqual(seen[corrupt]["status"], "unreadable")
        self.assertEqual(seen[live]["status"], "open")
        self.assertEqual(snapshot, {p: p.read_bytes() for p in store.rglob("*") if p.is_file()})

    def test_failed_attempts_and_required_review(self):
        for kind, required, finish_allowed in (("review", False, True), ("review", True, False),
                                               ("local", False, True), ("external", False, False)):
            with self.subTest(kind=kind, required=required):
                task, gen = self.start(*(["--require-review"] if required else []))
                args = ("--file", self.doc) if kind == "review" else ()
                trial = self.call("intent", task, gen, "work", kind, "assign", *args)
                error = self.root / "host-error.txt"
                error.write_text("capacity unavailable", encoding="utf-8")
                self.call("result", task, gen, "work", trial["attempt"], "failed", "--file", error,
                          ok=kind != "external")
                self.call("finish", task, gen, "verified", "--file", self.doc, ok=finish_allowed)

    def test_failed_replacement_does_not_clear_review_findings(self):
        task, gen = self.start()
        intent = ("intent", task, gen, "review", "review", "audit", "--file", self.doc)
        first = self.call(*intent)
        verdict = self.root / "verdict.json"
        put(verdict, {"attempt": first["attempt"], "inputs": first["inputs"], "outcome": "changes",
                      "reviewer": "reader"})
        self.call("result", task, gen, "review", first["attempt"], "changes", "--reviewer", "reader", "--file", verdict)
        retry = self.call(*intent, "--replace")
        failure = self.root / "host.txt"
        failure.write_bytes(b"capacity error")
        self.call("result", task, gen, "review", retry["attempt"], "failed", "--file", failure)
        self.call("finish", task, gen, "verified", "--file", self.doc, ok=False)
        approved = self.call(*intent, "--replace")
        put(verdict, {"attempt": approved["attempt"], "inputs": approved["inputs"], "outcome": "approved",
                      "reviewer": "reader"})
        self.call("result", task, gen, "review", approved["attempt"], "approved", "--reviewer", "reader", "--file", verdict)
        self.call("finish", task, gen, "verified", "--file", self.doc)

    def test_retried_start_cannot_acquire_another_generation(self):
        args = ("start", "--id", "d" * 32, "--target", "answer", "--goal", "verify")
        first = self.call(*args)
        self.assertEqual(self.call(*args), first)
        self.call("note", first["task"], 1, "started")
        self.call(*args, ok=False)
        self.call("resume", first["task"], 1)
        self.call(*args, ok=False)
        self.call("note", first["task"], 1, "late", ok=False)
        self.call("finish", first["task"], 2, "done", "--file", self.doc)
        self.call(*args, ok=False)
