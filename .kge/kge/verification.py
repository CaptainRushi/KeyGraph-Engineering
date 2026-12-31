"""Record observed check results and revalidate their worktree snapshots."""

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from . import db, verifier

OUTPUT_TAIL = 32 * 1024
RECEIPT_LIMIT = 50
OPEN_RECEIPT_LIMIT = 12
MARKER = "KGE_VERIFY_RESULT="


def invocation(root, argv, cwd=None):
    if (not isinstance(argv, (list, tuple)) or not 1 <= len(argv) <= 128
            or any(not isinstance(arg, str) or len(arg) > 4096 or "\0" in arg for arg in argv)
            or not argv[0]):
        raise ValueError("Expected a check command as a list of arguments")
    if cwd is not None and not isinstance(cwd, (str, Path)):
        raise ValueError("Expected a working directory inside the repository")
    directory = (root / (cwd or ".")).resolve()
    if not directory.is_relative_to(root) or not directory.is_dir():
        raise ValueError("Expected a working directory inside the repository")
    program = argv[0]
    if os.path.dirname(program):
        executable = shutil.which(str(directory / program))
    else:
        search = os.pathsep.join(str(directory / part) for part in os.get_exec_path())
        executable = shutil.which(program, path=search)
    try:
        info = Path(executable).stat() if executable else None
    except OSError:
        info = None
    stamp = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns] if info else []
    material = json.dumps([str(directory.relative_to(root)), list(argv), executable, stamp], ensure_ascii=True)
    return sha256(material.encode()).hexdigest(), directory


def public(row, snapshot):
    fields = {key: row[key] for key in ("kind", "label", "result", "exit_code", "finished")}
    fields["receipt_id"] = row["invocation"][:12]
    fields["freshness"] = ("unknown" if not snapshot or not row["snapshot"] else
                           "current" if snapshot == row["snapshot"] else "stale")
    if row["reason"]:
        fields["reason"] = row["reason"]
    return fields


def runner_label(argv):
    runner = Path(argv[0]).name
    if tuple(argv[1:3]) in (("-m", "pytest"), ("-m", "unittest"), ("run", "pytest")):
        return " ".join([runner, *argv[1:3]])
    return runner


def lookup(cx, root, scope, argv, *, task=None, cwd=None):
    key, _ = invocation(root, argv, cwd)
    return cx.execute("""
        SELECT * FROM check_receipts WHERE scope=? AND task=? AND invocation=?
    """, (scope, db.slug_id(task) if task is not None else "", key)).fetchone()


def status(cx, root, argv, *, task=None, cwd=None):
    scope = db.work_scope(root)
    row = lookup(cx, root, scope, argv, task=task, cwd=cwd)
    if row is None:
        return {"status": "missing"}
    snapshot = verifier.worktree_fingerprint(root, timeout=1)
    return {"status": "recorded", **public(row, snapshot if db.work_scope(root) == scope else None)}


def stream_check(argv, directory):
    tail = b""
    destination = sys.stdout.buffer
    with subprocess.Popen(argv, cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as runner:
        while chunk := runner.stdout.read1(8192):
            if destination is not None:
                try:
                    destination.write(chunk)
                    destination.flush()
                except BrokenPipeError:
                    destination = None
            tail = (tail + chunk)[-OUTPUT_TAIL:]
        code = runner.wait()
    return code, tail.decode("utf-8", errors="replace"), destination is not None


def _durable_ctx(cx):
    durable = getattr(db, "durable_write", None)
    return durable(cx) if durable is not None else db.write(cx)


def verify(root, argv, kind, *, task=None, cwd=None, session_id=None):
    # Share the shell hook's runner and empty-test detection with the explicit wrapper.
    from .cli import GO_TEST_SUMMARY, empty_test_run, reported_status

    if session_id is not None and (not isinstance(session_id, str) or len(session_id) > 128
                                   or any(ord(char) < 32 for char in session_id)):
        raise ValueError("Invalid session ID")
    key, directory = invocation(root, argv, cwd)
    scope = db.work_scope(root)
    name = db.slug_id(task) if task is not None else ""
    if name:
        with closing(db.connect(root)) as cx:
            if cx.execute("SELECT 1 FROM work_checkpoints WHERE scope=? AND task=?", (scope, name)).fetchone() is None:
                raise ValueError(f"No work checkpoint named {name} on this branch")
    before = verifier.worktree_fingerprint(root)
    code, output, stdout_open = stream_check(argv, directory)
    finished = time.time()
    after = verifier.worktree_fingerprint(root) if before else None
    unchanged = bool(before and after == before and db.work_scope(root) == scope)
    if unchanged:
        unchanged = invocation(root, argv, directory)[0] == key
    reason = ""
    if not unchanged:
        result, reason = "unverified", "Worktree or runner changed, or a fingerprint was unavailable"
    elif kind == "tests" and empty_test_run(output):
        result, reason = "no_tests", "Runner reported zero executed tests"
    elif code:
        result = "failed"
    elif kind == "tests" and reported_status(output, False) != "passed" and not any(
        line.startswith("ok") for line in GO_TEST_SUMMARY.findall(output)
    ):
        result, reason = "unverified", "Runner exited successfully without a recognized test summary"
    else:
        result = "passed"
    label = runner_label(argv)
    snapshot = before if unchanged else ""
    owner_session = session_id or ""
    with closing(db.connect(root)) as cx:
        with _durable_ctx(cx):
            cx.execute("""
                INSERT INTO check_receipts VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(scope,task,invocation) DO UPDATE SET
                    result=excluded.result,snapshot=excluded.snapshot,exit_code=excluded.exit_code,
                    finished=excluded.finished,reason=excluded.reason
                WHERE excluded.finished>=check_receipts.finished
            """, (scope, name, key, kind, label, result, snapshot, code, finished, reason))
            # Evict ad-hoc and closed-task receipts globally while keeping bounded evidence per open checkpoint.
            cx.execute("""
                DELETE FROM check_receipts WHERE (scope,task,invocation) IN (
                    SELECT r.scope,r.task,r.invocation FROM check_receipts r
                    WHERE NOT EXISTS (
                        SELECT 1 FROM work_checkpoints w
                        WHERE w.scope=r.scope AND w.task=r.task AND w.status='open'
                    )
                    ORDER BY r.finished DESC,r.scope,r.task,r.invocation LIMIT -1 OFFSET ?
                )
            """, (RECEIPT_LIMIT,))
            cx.execute("""
                DELETE FROM check_receipts WHERE (scope,task,invocation) IN (
                    SELECT scope,task,invocation FROM (
                        SELECT r.scope,r.task,r.invocation,
                               row_number() OVER (PARTITION BY r.scope,r.task ORDER BY r.finished DESC,r.invocation) AS rank
                        FROM check_receipts r
                        JOIN work_checkpoints w ON w.scope=r.scope AND w.task=r.task AND w.status='open'
                    ) WHERE rank>?
                )
            """, (OPEN_RECEIPT_LIMIT,))
            if cx.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='verification_history'"
            ).fetchone():
                checkpoint_rev_id = None
                if name:
                    cp_row = cx.execute(
                        "SELECT session_id FROM work_checkpoints WHERE scope=? AND task=?",
                        (scope, name),
                    ).fetchone()
                    if not owner_session and cp_row and cp_row["session_id"]:
                        owner_session = cp_row["session_id"]
                    rev_row = cx.execute(
                        "SELECT id, session_id FROM checkpoint_revisions WHERE scope=? AND task=? "
                        "ORDER BY revision DESC LIMIT 1",
                        (scope, name),
                    ).fetchone()
                    if rev_row:
                        checkpoint_rev_id = rev_row["id"]
                        if not owner_session and rev_row["session_id"]:
                            owner_session = rev_row["session_id"]
                owner_fk = owner_session or None
                if owner_fk:
                    ensurer = getattr(db, "ensure_session_row", None)
                    if ensurer is not None:
                        ensurer(
                            cx, owner_fk, project=Path(root).name,
                            branch=db.branch(root), scope=scope,
                            worktree=str(Path(root).resolve()), started_at=finished,
                        )
                cx.execute("""
                    INSERT INTO verification_history(
                        scope, task, invocation, session_id, checkpoint_revision_id,
                        kind, label, result, snapshot, exit_code, reason, finished
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """, (scope, name, key, owner_fk, checkpoint_rev_id,
                      kind, label, result, snapshot, code, reason, finished))
        if owner_session:
            try:
                from . import capture
            except ImportError:
                capture = None
            if capture is not None:
                try:
                    summary = f"{kind} ({label}): {result} (exit {code})"
                    if reason:
                        summary += f" - {reason}"
                    dedup_key = capture.compute_dedup_key(
                        owner_session, "verification",
                        turn_id=f"{name}:{key[:12]}:{int(finished * 1000)}",
                        summary=summary,
                    )
                    capture.record_event(
                        cx, root, owner_session, "verification",
                        summary=summary,
                        payload={
                            "kind": kind,
                            "label": label,
                            "result": result,
                            "exit_code": code,
                            "receipt_id": key[:12],
                            "task": name,
                            "reason": reason,
                        },
                        task=name,
                        branch=db.branch(root),
                        scope=scope,
                        dedup_key=dedup_key,
                        timestamp=finished,
                        durable=True,
                    )
                except Exception as exc:
                    recorder = getattr(capture, "record_capture_failure", None)
                    if recorder is not None:
                        recorder(cx, root, owner_session, "verification", exc)
    if stdout_open:
        try:
            print("\n" + MARKER + result, flush=True)
        except BrokenPipeError:
            pass
    return code if code >= 0 else 128 - code
