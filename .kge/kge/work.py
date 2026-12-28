"""Save and resume a coding task with grounded file and check status."""

import json
import time

from . import db, graph, memory_text, packer, verification, verifier

MAX_NOTES = 6
MAX_FILES = 8
MAX_NOTE = 240


def note(value):
    if (not isinstance(value, str) or len(value) > MAX_NOTE or "\n" in value or "\r" in value
            or memory_text.NOISE.match(value.lstrip()) or value.lstrip().startswith(("```", "diff --git "))
            or any(ord(char) < 32 for char in value)):
        raise ValueError("Expected a short, single-line task fact")
    cleaned = memory_text.short(value, MAX_NOTE)
    if value.strip() and not cleaned:
        raise ValueError("Task facts must exclude private reasoning and credentials")
    return cleaned


def notes(values):
    if not isinstance(values, list) or len(values) > MAX_NOTES:
        raise ValueError("Expected up to six task notes")
    return list(dict.fromkeys(cleaned for value in values if (cleaned := note(value))))


def anchor_snapshot(root, refs):
    if not isinstance(refs, list) or len(refs) > MAX_FILES:
        raise ValueError("Expected up to eight repository-relative files")
    deadline = time.monotonic() + 0.30
    paths = {db.path_ref(ref, source=True) for ref in refs}
    return {ref: graph.blob_hash(root, ref, deadline) for ref in sorted(paths)}


def save(cx, root, task, *, goal=None, progress=None, next_step=None, blockers=None,
         files=None, session_id=None, status=None, revision=None):
    task = db.slug_id(task)
    scope = db.work_scope(root)
    if session_id is not None and (not isinstance(session_id, str) or len(session_id) > 128
                                   or any(ord(char) < 32 for char in session_id)):
        raise ValueError("Invalid session ID")
    if status is not None and status not in ("open", "done"):
        raise ValueError("Expected open or done")
    if revision is not None and (type(revision) is not int or revision < 1):
        raise ValueError("Expected a positive checkpoint revision")
    patch = {}
    for key, value, validate in (
        ("goal", goal, note), ("progress", progress, notes), ("next_step", next_step, note),
        ("blockers", blockers, notes), ("files", files, lambda refs: anchor_snapshot(root, refs)),
    ):
        if value is not None:
            patch[key] = validate(value)
    with db.write(cx):
        if db.work_scope(root) != scope:
            raise ValueError("The repository branch changed during checkpoint save")
        previous = cx.execute("SELECT * FROM work_checkpoints WHERE scope=? AND task=?", (scope, task)).fetchone()
        if revision is not None and (not previous or previous["revision"] != revision):
            raise ValueError("Checkpoint changed. Read the latest revision before updating.")
        state = (json.loads(previous["state"]) if previous else {}) | patch
        if not state.get("goal"):
            raise ValueError("A work checkpoint needs a goal")
        owner = session_id if session_id is not None else previous["session_id"] if previous else ""
        completion = status or (previous["status"] if previous else "open")
        version = previous["revision"] + 1 if previous else 1
        cx.execute("""
            INSERT INTO work_checkpoints VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(scope,task) DO UPDATE SET session_id=excluded.session_id,status=excluded.status,
                revision=excluded.revision,state=excluded.state,updated=excluded.updated
        """, (scope, task, owner, completion, version, json.dumps(state, ensure_ascii=True), time.time()))
    return {"task": task, "status": completion, "revision": version}


def file_status(root, files):
    deadline = time.monotonic() + 0.30
    result = {}
    for ref, original in files.items():
        live = graph.blob_hash(root, ref, deadline)
        result[ref] = ("unknown" if not original else "missing_or_unreadable" if not live else
                       "unchanged" if live == original else "changed")
    return result


def resume(cx, root, task=None, *, session_id=None, timeout=1):
    scope = db.work_scope(root)
    if task is not None:
        rows = cx.execute("SELECT * FROM work_checkpoints WHERE scope=? AND task=?",
                          (scope, db.slug_id(task))).fetchall()
    else:
        rows = cx.execute("""
            SELECT * FROM work_checkpoints WHERE scope=? AND status='open'
            AND (? IS NULL OR session_id IN ('',?))
            ORDER BY (session_id=?) DESC,updated DESC,task LIMIT 20
        """, (scope, session_id, session_id, session_id)).fetchall()
        if session_id and rows and rows[0]["session_id"] == session_id:
            rows = [row for row in rows if row["session_id"] == session_id]
    if not rows:
        return {"status": "missing"}
    if len(rows) > 1:
        return {"status": "choose", "tasks": [
            {"task": row["task"], "goal": json.loads(row["state"])["goal"]} for row in rows
        ]}
    row = rows[0]
    state = json.loads(row["state"])
    checks = cx.execute("""
        SELECT * FROM check_receipts WHERE scope=? AND task=?
        ORDER BY finished DESC,invocation LIMIT 6
    """, (scope, row["task"])).fetchall()
    snapshot = verifier.worktree_fingerprint(root, timeout=timeout) if checks else None
    files = file_status(root, state.get("files", {}))
    if db.work_scope(root) != scope:
        return {"status": "missing"}
    return {
        "task": row["task"], "status": row["status"], "revision": row["revision"],
        **state, "files": files,
        "checks": [verification.public(check, snapshot) for check in checks],
    }


def context(cx, root, session, packet, cap, window):
    cap = min(cap, int(window * 0.15)) if window is not None else cap
    if cap - packer.est_tokens(packet) < 25:
        return packet
    state = resume(cx, root, session_id=session, timeout=0.5)
    if state["status"] == "missing":
        return packet
    lines = [packet] if packet else []
    if state["status"] == "choose":
        choices = ", ".join(item["task"] for item in state["tasks"][:4])
        packer.add_line(lines, "[WORK] Open checkpoints " + choices + ". Use kge_work_resume.", cap)
        return "\n".join(lines)
    if not packer.add_line(lines, "[WORK] " + state["task"] + " " + packer.safe_field(state["goal"]), cap):
        if packer.add_line(lines, "[WORK] " + state["task"], cap):
            packer.add_line(lines, "Use kge_work_resume for this checkpoint.", cap)
        return "\n".join(lines)
    if state.get("next_step"):
        packer.add_line(lines, "Next " + packer.safe_field(state["next_step"]), cap)
    for blocker in state.get("blockers", ()):
        packer.add_line(lines, "Blocker " + packer.safe_field(blocker), cap)
    for check in state["checks"]:
        line = f'Check {check["label"]} {check["result"]} ({check["freshness"]})'
        if not packer.add_line(lines, line + " " + check["receipt_id"], cap):
            packer.add_line(lines, line, cap)
    for ref, status in state["files"].items():
        packer.add_line(lines, f'File {packer.safe_field(ref)} {status}', cap)
    for step in state.get("progress", ()):
        packer.add_line(lines, "Done " + packer.safe_field(step), cap)
    return "\n".join(lines)
