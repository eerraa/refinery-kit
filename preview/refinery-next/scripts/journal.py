"""Append-only task history and its derived handoff."""
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import uuid

from _fs import file_lock, now, sync_directory, write_bytes
from _state import reconcile_torn_ledger_unlocked
from workspace import digest, redirected


def durable_append(path, row):
    raw = json.dumps(row, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n"
    with path.open("a+b") as stream:
        if stream.tell():
            stream.seek(-1, os.SEEK_END)
            if stream.read() not in (b"\r", b"\n"):
                raw = b"\n" + raw
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(str(path.parent))


def identifier(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 100:
        raise ValueError("provide a nonempty identifier of at most 100 characters")
    return value


def receipts(root, names):
    result = {}
    for name in names:
        path = (root / name).resolve(strict=True)
        if not path.is_file():
            raise ValueError(f"expected a file: {name}")
        result[str(path)] = digest(path)
    return result


def prepare_store(tasks):
    tasks.mkdir(parents=True, exist_ok=True)
    ignore = tasks / ".gitignore"
    if os.path.lexists(ignore):
        if redirected(ignore) or ignore.read_bytes() != b"*\n":
            raise ValueError("unexpected tasks/.gitignore; inspect the workspace")
    else:
        write_bytes(str(ignore), b"*\n")
    for p in (tasks, tasks.parent, tasks.parent.parent):
        sync_directory(str(p.parent))


def strict_object(raw):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"duplicate JSON key: {key}")
            obj[key] = value
        return obj
    obj = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    return obj


def read_rows(path, task_id, read_only):
    if not read_only:
        reconcile_torn_ledger_unlocked(str(path.parent))
    rows = []
    if path.is_file():
        with path.open("rb") as stream:
            for number, line in enumerate(stream, 1):
                if read_only and not line.endswith((b"\n", b"\r")):
                    # A concurrent append can expose an incomplete final JSON value.
                    try:
                        json.loads(line)
                    except ValueError:
                        return rows, True
                row = strict_object(line)
                if (row["version"] != 1 or row["seq"] != number or row["task"] != task_id
                        or (number == 1 and row["event"] != "start")):
                    raise ValueError(f"invalid journal sequence or format at {number}")
                rows.append(row)
    return rows, False


def summarize(rows):
    first = rows[0]
    state = {"task": first["task"], "goal": first["goal"], "target": first["target"],
             "package": first["package"], "workspace": first.get("workspace"), "updated": rows[-1]["time"],
             "generation": 1, "required_review": first["required_review"],
             "status": "open", "next": "", "last_note": "", "actions": {}, "checks": {}, "issues": {}}
    for row in rows[1:]:
        event = row["event"]
        if event == "resume":
            state["generation"] = row["generation"]
        elif event == "note":
            if row["require_review"]:
                state["required_review"] = True
            state["last_note"] = row["text"]
            state["next"] = row["next"]
            if row["issue"]:
                if row["resolved"]:
                    state["issues"].pop(row["issue"], None)
                else:
                    state["issues"][row["issue"]] = row["text"]
        elif event == "intent":
            previous = state["actions"].get(row["key"], {})
            state["actions"][row["key"]] = {k: row[k] for k in
                ("attempt", "kind", "description", "place", "inputs")}
            state["actions"][row["key"]]["outcome"] = "pending"
            if previous.get("changes_requested"):
                state["actions"][row["key"]]["changes_requested"] = True
        elif event == "result":
            action = state["actions"][row["key"]]
            action.update(outcome=row["outcome"], evidence=row["evidence"], reviewer=row["reviewer"])
            if row["outcome"] in ("approved", "changes"):
                action["changes_requested"] = row["outcome"] == "changes"
        elif event == "handle":
            state["actions"][row["key"]]["handle"] = row["handle"]
        elif event == "checks":
            state["checks"][row["run"]] = {k: row[k] for k in ("counts", "missing", "supplements", "evidence", "inputs")}
        elif event == "finish":
            state.update(status="finished", result=row["result"], evidence=row["evidence"], basis=row["basis"])
        else:
            raise ValueError(f"unknown journal event: {event}")
    return state


def check_run(root, args, state):
    path = (root / args.manifest).resolve(strict=True)
    raw = path.read_bytes()
    spec = strict_object(raw)
    run = identifier(spec["run"])
    planned, results = spec["planned"], spec["results"]
    if not isinstance(planned, list) or not all(isinstance(i, str) and i.strip() for i in planned):
        raise ValueError("planned must be a list of check IDs")
    if len(set(planned)) != len(planned) or not isinstance(results, dict) or results.keys() - set(planned):
        raise ValueError("duplicate planned ID or unexpected result")
    if any(v not in ("PASS", "FAIL", "SKIP", "NOT_RUN") for v in results.values()):
        raise ValueError("invalid check outcome")
    parent = spec.get("supplements")
    if parent is not None and (parent not in state["checks"] or parent == run):
        raise ValueError("supplement must name an existing, distinct run")
    inputs = {}
    declared_inputs = spec.get("inputs", {})
    if not isinstance(declared_inputs, dict):
        raise ValueError("inputs must map file paths to SHA-256 digests")
    for name, value in declared_inputs.items():
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError("check input needs its SHA-256 at execution time")
        inputs[str((root / name).resolve())] = value
    evidence = {str(path): sha256(raw).hexdigest()}
    if run in state["checks"]:
        if state["checks"][run]["evidence"] == evidence:
            return None
        raise ValueError("run ID already belongs to a different observation")
    missing = [i for i in planned if i not in results]
    return {"run": run, "counts": dict(Counter(results.values())), "missing": missing,
            "supplements": parent, "evidence": evidence, "inputs": inputs}


def transition(root, directory, state, args):
    cmd = args.command
    if cmd == "resume":
        return {"generation": state["generation"] + 1}
    if cmd == "note":
        if args.resolved and args.issue not in state["issues"]:
            raise ValueError("cannot resolve an unknown issue")
        return {"text": args.text, "next": args.next, "issue": args.issue, "resolved": args.resolved,
                "require_review": args.require_review}
    if cmd == "intent":
        old = state["actions"].get(args.key)
        if old and (old["kind"] != args.kind or
                    (old["kind"] == "external" and old["outcome"] != "not-run")):
            raise ValueError("inspect the existing action before repeating it")
        if old and not args.replace:
            raise ValueError("action already exists; use a new key or explicitly replace the attempt")
        if args.kind == "review" and not args.file:
            raise ValueError("bind the review to at least one candidate file")
        attempt = uuid.uuid4().hex
        place = str(directory / "attempts" / attempt) if args.kind == "local" else None
        return {"key": args.key, "attempt": attempt, "kind": args.kind, "place": place,
                "description": args.description, "inputs": receipts(root, args.file)}
    if cmd == "handle":
        action = state["actions"].get(args.key)
        if not action or action["attempt"] != args.attempt or action["outcome"] != "pending":
            raise ValueError("unknown, closed or superseded attempt")
        if action.get("handle") and action["handle"] != args.handle:
            raise ValueError("attempt already bound to a different handle")
        return {"key": args.key, "attempt": args.attempt, "handle": args.handle}
    if cmd == "result":
        action = state["actions"].get(args.key)
        if not action or action["attempt"] != args.attempt or action["outcome"] != "pending":
            raise ValueError("unknown, closed or superseded attempt")
        allowed = {"local": ("done", "not-run", "failed"), "external": ("done", "not-run"),
                   "review": ("approved", "changes", "failed")}
        if args.outcome not in allowed[action["kind"]]:
            raise ValueError("outcome does not match the action kind")
        if args.outcome in ("approved", "changes"):
            if not args.reviewer:
                raise ValueError("record the independently dispatched reviewer context ID")
            if receipts(root, action["inputs"]) != action["inputs"]:
                raise ValueError("candidate changed since review dispatch")
            if len(args.file) != 1:
                raise ValueError("a review requires one verdict JSON file")
            report = (root / args.file[0]).resolve(strict=True)
            raw = report.read_bytes()
            verdict = strict_object(raw)
            expected = {"attempt": args.attempt, "outcome": args.outcome,
                        "reviewer": args.reviewer, "inputs": action["inputs"]}
            if any(verdict.get(k) != v for k, v in expected.items()):
                raise ValueError("review report does not match the attempt, reviewer, outcome and inputs")
            evidence = {str(report): sha256(raw).hexdigest()}
        else:
            evidence = receipts(root, args.file)
            if action["kind"] == "local" and args.outcome == "done":
                place = Path(action["place"])
                if not all(Path(p).is_relative_to(place) for p in evidence):
                    raise ValueError("local result must refer to this attempt's private output")
        return {"key": args.key, "attempt": args.attempt, "outcome": args.outcome,
                "reviewer": args.reviewer, "evidence": evidence}
    if cmd == "checks":
        return check_run(root, args, state)
    if cmd == "finish":
        evidence = receipts(root, args.file)
        if not evidence and not args.basis:
            raise ValueError("give a verified file or an observation explaining the result")
        actions = state["actions"].values()
        if state["issues"] or any(a["outcome"] == "pending" or a.get("changes_requested") for a in actions):
            raise ValueError("unresolved actions or findings remain; record a handoff note")
        if state["required_review"]:
            if not any(a["kind"] == "review" and a["outcome"] == "approved"
                       and a["inputs"] == evidence and receipts(root, a["evidence"]) == a["evidence"]
                       for a in actions):
                raise ValueError("required review does not approve this exact set of files")
        for run in args.passing_run:
            check = state["checks"].get(run)
            if (not check or not evidence or check["inputs"] != evidence
                    or check["supplements"] is not None or check["missing"]
                    or set(check["counts"]) != {"PASS"} or receipts(root, check["evidence"]) != check["evidence"]):
                raise ValueError(f"missing complete passing evidence for {run}")
        return {"result": args.result, "evidence": evidence, "basis": args.basis}
    raise ValueError(f"unknown command: {cmd}")


def operate(root, args, source):
    tasks = root / ".refinery" / "state" / "tasks"
    if args.command == "start":
        task_id = args.id or uuid.uuid4().hex
    else:
        task_id = args.task
    if not isinstance(task_id, str) or len(task_id) != 32 or any(c not in "0123456789abcdef" for c in task_id):
        raise ValueError("task ID must be 32 lowercase hexadecimal digits")
    directory = tasks / task_id
    if args.command == "start":
        prepare_store(tasks)
        directory.mkdir(exist_ok=True)
        sync_directory(str(tasks))
    if not directory.is_dir() or redirected(directory):
        raise ValueError("unknown or redirected task directory")
    path = directory / "MERGE_LEDGER.jsonl"
    for member in (path, directory / ".lock", directory / "MERGE_LEDGER.torn"):
        if os.path.lexists(member) and (redirected(member) or not member.is_file()):
            raise ValueError(f"unexpected task state: {member.name}")
    cmd = args.command
    if cmd == "status":
        rows, torn = read_rows(path, task_id, read_only=True)
        if not rows:
            return {"task": task_id, "status": "incomplete start",
                    "warning": "torn start record" if torn else "no complete start record"}
        state = summarize(rows)
        if torn:
            state["warning"] = "torn final record; the next writer archives the incomplete bytes"
        return state
    with file_lock(str(directory / ".lock")):
        rows, _ = read_rows(path, task_id, read_only=False)
        if cmd == "start":
            fields = {"goal": args.goal, "target": args.target, "package": source, "workspace": str(args.workspace),
                      "required_review": args.require_review}
            if rows:
                if len(rows) != 1 or rows[0]["generation"] != 1:
                    raise ValueError("task has progressed; inspect its handoff before taking ownership")
                if any(rows[0].get(k) != v for k, v in fields.items()):
                    raise ValueError("task ID belongs to a different start")
                return summarize(rows)
            generation = 1
        else:
            if not rows:
                raise ValueError("task has no complete start record")
            state = summarize(rows)
            if state["generation"] != args.generation or state["status"] != "open":
                raise ValueError("stale lead generation or closed task")
            fields = transition(args.workspace, directory, state, args)
            if fields is None:
                return state
            generation = fields.get("generation", args.generation)
        row = dict(fields, event=cmd, version=1, seq=len(rows)+1, task=task_id,
                   generation=generation, time=now())
        durable_append(path, row)
        return summarize(rows + [row])
