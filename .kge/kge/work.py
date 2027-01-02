"""Save and resume a coding task with grounded file, check, and handoff state."""

import json
from pathlib import Path
import re
import sqlite3
import time

from . import db, graph, memory_text, packer, verification, verifier

MAX_NOTES = 6
MAX_HISTORY_NOTES = 12
MAX_REFS = 16
MAX_FILES = 8
MAX_NOTE = 240
DEFAULT_HANDOFF_TOKENS = 280
MAX_HANDOFF_TOKENS = 4096

_YAML_RESERVED = frozenset({"true", "false", "null", "yes", "no", "on", "off", "y", "n", "~"})
_YAML_SAFE_BARE = re.compile(r"^[A-Za-z0-9_./:-][A-Za-z0-9_./: -]*$")
_YAML_NUMBER = re.compile(r"^[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?$")


def _load_capture():
    try:
        from . import capture
        return capture
    except ImportError:
        return None


def _durable_ctx(cx):
    durable = getattr(db, "durable_write", None)
    return durable(cx) if durable is not None else db.write(cx)


def _scrub_note_text(value, limit=MAX_NOTE):
    capture = _load_capture()
    if capture is not None:
        cleaned, _ = capture.scrub_text(value, limit)
        return cleaned
    return db.clean_text(value, limit)


def _has_table(cx, name):
    return cx.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _validate_session_id(session_id):
    if session_id is not None and (not isinstance(session_id, str) or len(session_id) > 128
                                   or any(ord(char) < 32 for char in session_id)):
        raise ValueError("Invalid session ID")
    return session_id


def _validate_agent(agent):
    if agent is None:
        return ""
    if not isinstance(agent, str) or len(agent) > 64 or any(ord(char) < 32 for char in agent):
        raise ValueError("Invalid agent name")
    return _scrub_note_text(agent.strip(), 64)


def note(value):
    if (not isinstance(value, str) or len(value) > MAX_NOTE or "\n" in value or "\r" in value
            or memory_text.NOISE.match(value.lstrip()) or value.lstrip().startswith(("```", "diff --git "))
            or any(ord(char) < 32 for char in value)):
        raise ValueError("Expected a short, single-line task fact")
    if memory_text.PRIVATE_MARKER.search(value) or memory_text.PRIVATE_FIELD.search(value):
        raise ValueError("Task facts must exclude private reasoning and credentials")
    scrubbed = _scrub_note_text(value, MAX_NOTE)
    cleaned = memory_text.short(scrubbed, MAX_NOTE)
    if value.strip() and not cleaned:
        raise ValueError("Task facts must exclude private reasoning and credentials")
    return cleaned


def notes(values):
    if not isinstance(values, list) or len(values) > MAX_NOTES:
        raise ValueError("Expected up to six task notes")
    return list(dict.fromkeys(cleaned for value in values if (cleaned := note(value))))


def _history_notes(values, *, max_items=MAX_HISTORY_NOTES):
    if not isinstance(values, list) or len(values) > max_items:
        raise ValueError(f"Expected up to {max_items} task items")
    out = []
    for value in values:
        if (not isinstance(value, str) or len(value) > MAX_NOTE or "\n" in value or "\r" in value
                or any(ord(char) < 32 for char in value)):
            raise ValueError("Expected short, single-line task items")
        if memory_text.PRIVATE_MARKER.search(value) or memory_text.PRIVATE_FIELD.search(value):
            raise ValueError("Task items must exclude private reasoning")
        cleaned = _scrub_note_text(value, MAX_NOTE)
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def _reference_list(values):
    if not isinstance(values, list) or len(values) > MAX_REFS:
        raise ValueError(f"Expected up to {MAX_REFS} references")
    capture = _load_capture()
    out = []
    for value in values:
        if not isinstance(value, str) or not value or len(value) > MAX_NOTE or any(ord(c) < 32 for c in value):
            raise ValueError("Expected short reference strings")
        if capture is not None and capture.is_sensitive_file(value):
            continue
        cleaned = _scrub_note_text(value, MAX_NOTE)
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def anchor_snapshot(root, refs):
    if not isinstance(refs, list) or len(refs) > MAX_FILES:
        raise ValueError("Expected up to eight repository-relative files")
    deadline = time.monotonic() + 0.30
    paths = {db.path_ref(ref, source=True) for ref in refs}
    return {ref: graph.blob_hash(root, ref, deadline) for ref in sorted(paths)}


def _json_list(raw):
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except (TypeError, json.JSONDecodeError):
        return []


def _json_dict(raw):
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _revision_to_dict(row):
    return {
        "id": row["id"],
        "scope": row["scope"],
        "task": row["task"],
        "revision": row["revision"],
        "session_id": row["session_id"] or "",
        "agent": row["agent"],
        "branch": row["branch"],
        "worktree": row["worktree"],
        "status": row["status"],
        "goal": row["goal"],
        "progress": _json_list(row["progress"]),
        "completed": _json_list(row["completed"]),
        "failed_attempts": _json_list(row["failed_attempts"]),
        "pending": _json_list(row["pending"]),
        "next_action": row["next_action"],
        "blockers": _json_list(row["blockers"]),
        "file_refs": _json_dict(row["file_refs"]),
        "references": _json_list(row["references_json"]),
        "timestamp": row["timestamp"],
    }


def save(cx, root, task, *, goal=None, progress=None, next_step=None, blockers=None,
         files=None, session_id=None, status=None, revision=None,
         agent="", completed=None, failed_attempts=None, pending=None, references=None, default_session_id=None):
    task = db.slug_id(task)
    scope = db.work_scope(root)
    _validate_session_id(session_id)
    clean_agent = _validate_agent(agent)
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
    hist_patch = {}
    if completed is not None:
        hist_patch["completed"] = _history_notes(completed)
    if failed_attempts is not None:
        hist_patch["failed_attempts"] = _history_notes(failed_attempts)
    if pending is not None:
        hist_patch["pending"] = _history_notes(pending)
    if references is not None:
        hist_patch["references"] = _reference_list(references)

    capture = _load_capture()
    now = time.time()
    branch_name = db.branch(root)
    worktree_str = str(Path(root).resolve())
    project_name = Path(root).name
    owner = ""
    completion = "open"
    version = 1
    goal_val = ""
    next_val = ""
    rev_files = {}
    has_revs = False
    with _durable_ctx(cx):
        if db.work_scope(root) != scope:
            raise ValueError("The repository branch changed during checkpoint save")
        previous = cx.execute("SELECT * FROM work_checkpoints WHERE scope=? AND task=?", (scope, task)).fetchone()
        if revision is not None and (not previous or previous["revision"] != revision):
            raise ValueError("Checkpoint changed. Read the latest revision before updating.")
        state = (json.loads(previous["state"]) if previous else {}) | patch
        if capture is not None:
            state, _ = capture.scrub_value(state)
        if not state.get("goal"):
            raise ValueError("A work checkpoint needs a goal")
        owner = session_id if session_id is not None else previous["session_id"] if previous else ""
        if not owner and session_id is None and default_session_id:
            owner = _validate_session_id(default_session_id)
        completion = status or (previous["status"] if previous else "open")
        version = previous["revision"] + 1 if previous else 1
        cx.execute("""
            INSERT INTO work_checkpoints VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(scope,task) DO UPDATE SET session_id=excluded.session_id,status=excluded.status,
                revision=excluded.revision,state=excluded.state,updated=excluded.updated
        """, (scope, task, owner, completion, version, json.dumps(state, ensure_ascii=True), now))

        goal_val = state.get("goal", "")
        next_val = state.get("next_step", "")
        rev_files = state.get("files", {})
        has_revs = _has_table(cx, "checkpoint_revisions")
        if has_revs:
            prev_rev = cx.execute(
                "SELECT * FROM checkpoint_revisions WHERE scope=? AND task=? ORDER BY revision DESC LIMIT 1",
                (scope, task),
            ).fetchone()
            rev_agent = clean_agent or (prev_rev["agent"] if prev_rev else "")
            rev_completed = hist_patch.get(
                "completed", _json_list(prev_rev["completed"]) if prev_rev else []
            )
            rev_failed = hist_patch.get(
                "failed_attempts", _json_list(prev_rev["failed_attempts"]) if prev_rev else []
            )
            rev_pending = hist_patch.get(
                "pending", _json_list(prev_rev["pending"]) if prev_rev else []
            )
            rev_refs = hist_patch.get(
                "references", _json_list(prev_rev["references_json"]) if prev_rev else []
            )
            owner_fk = owner or None
            if owner_fk:
                ensurer = getattr(db, "ensure_session_row", None)
                if ensurer is not None:
                    ensurer(
                        cx, owner_fk, agent=rev_agent, project=project_name,
                        branch=branch_name, scope=scope, worktree=worktree_str, started_at=now,
                    )
            cx.execute("""
                INSERT INTO checkpoint_revisions(
                    scope, task, revision, session_id, agent, branch, worktree, status,
                    goal, progress, completed, failed_attempts, pending, next_action,
                    blockers, file_refs, references_json, timestamp
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                scope, task, version, owner_fk, rev_agent, branch_name, worktree_str, completion,
                goal_val,
                json.dumps(state.get("progress", []), ensure_ascii=True),
                json.dumps(rev_completed, ensure_ascii=True),
                json.dumps(rev_failed, ensure_ascii=True),
                json.dumps(rev_pending, ensure_ascii=True),
                next_val,
                json.dumps(state.get("blockers", []), ensure_ascii=True),
                json.dumps(rev_files, ensure_ascii=True),
                json.dumps(rev_refs, ensure_ascii=True),
                now,
            ))
        if completion == "open" and owner and _has_table(cx, "session_records"):
            cx.execute(
                "UPDATE session_records SET status='paused', incomplete_flag=1, ended_at=NULL, "
                "updated_at=? WHERE session_id=? AND status='completed'", (now, owner)
            )
        if completion == "done" and owner and _has_table(cx, "session_records"):
            other_open = cx.execute(
                "SELECT 1 FROM work_checkpoints WHERE session_id=? AND status='open' "
                "AND NOT (scope=? AND task=?) LIMIT 1",
                (owner, scope, task),
            ).fetchone()
            if other_open is None:
                cx.execute(
                    "UPDATE session_records SET status='completed', ended_at=?, "
                    "incomplete_flag=0, updated_at=? WHERE session_id=? AND status IN ('active','paused','interrupted')",
                    (now, now, owner),
                )

    if capture is not None and owner:
        try:
            summary = f"Checkpoint {task} r{version} ({completion}): {goal_val}"
            dedup_key = capture.compute_dedup_key(
                owner, "checkpoint", turn_id=f"{task}:{version}", summary=summary,
                related_files=tuple(sorted(rev_files)),
            )
            capture.record_event(
                cx, root, owner, "checkpoint",
                summary=summary,
                payload={
                    "task": task,
                    "revision": version,
                    "status": completion,
                    "next_action": next_val,
                },
                related_files=tuple(sorted(rev_files)),
                task=task,
                agent=clean_agent,
                branch=branch_name,
                scope=scope,
                dedup_key=dedup_key,
                timestamp=now,
                durable=True,
            )
        except Exception as exc:
            recorder = getattr(capture, "record_capture_failure", None)
            if recorder is not None:
                recorder(cx, root, owner, "checkpoint", exc)
    if owner:
        from . import project_sessions
        project_sessions.publish(root)
    return {"task": task, "status": completion, "revision": version}


def file_status(root, files):
    deadline = time.monotonic() + 0.30
    result = {}
    for ref, original in files.items():
        live = graph.blob_hash(root, ref, deadline)
        result[ref] = ("unknown" if not original else "missing_or_unreadable" if not live else
                       "unchanged" if live == original else "changed")
    return result


def _find_moved_file(root, ref, original, deadline):
    """Bounded lookup for an identical blob hash at another repo path."""
    import os
    import subprocess

    if not original or time.monotonic() >= deadline:
        return ""
    target_path = db.file_part(ref)
    target_name = Path(target_path).name
    try:
        listing = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root, capture_output=True, check=True, timeout=0.20,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    candidates = []
    for raw in listing.split(b"\0"):
        if not raw:
            continue
        rel = os.fsdecode(raw)
        if rel == target_path or rel.startswith(".kge/") or db.is_secret_path(rel):
            continue
        candidates.append(rel)
    # Prioritize files sharing the same basename for fast relocation detection.
    candidates.sort(key=lambda p: (Path(p).name != target_name, p))
    for rel in candidates[:200]:
        if time.monotonic() >= deadline:
            return ""
        if graph.blob_hash(root, rel, deadline) == original:
            return rel
    return ""


def _find_shifted_line_from_git(root, ref, original, number, live_lines, deadline):
    """Detect unique line shift by comparing against HEAD blob when its hash matches original."""
    import hashlib
    import subprocess

    if not original or not number or not live_lines or time.monotonic() >= deadline:
        return 0
    file_rel = db.file_part(ref)
    try:
        old_data = subprocess.run(
            ["git", "show", f"HEAD:{file_rel}"],
            cwd=root, capture_output=True, check=True, timeout=0.15,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    old_hash = hashlib.sha1(f"blob {len(old_data)}\0".encode("ascii") + old_data).hexdigest()[:8]
    if old_hash != original:
        return 0
    old_lines = graph.normalized_lines(old_data)
    if not 0 < number <= len(old_lines):
        return 0
    target_line = old_lines[number - 1]
    if not target_line.strip():
        return 0
    matches = [idx + 1 for idx, line in enumerate(live_lines) if line == target_line]
    if len(matches) == 1 and matches[0] != number:
        return matches[0]
    return 0


def _handoff_references(cx, root, files, scope):
    deadline = time.monotonic() + 0.30
    branch_scope = db.branch(root)
    refs = []
    for ref, original in files.items():
        number = graph.line_number(ref)
        live = graph.blob_hash(root, ref, deadline)
        if not original:
            refs.append({"file": packer.safe_path(ref), "status": "unknown"})
            continue
        if not live:
            moved_path = _find_moved_file(root, ref, original, deadline)
            if moved_path:
                moved_ref = f"{moved_path}:{number}" if number else moved_path
                refs.append({"file": packer.safe_path(moved_ref), "status": "moved"})
            else:
                refs.append({"file": packer.safe_path(ref), "status": "missing"})
            continue
        if live == original:
            refs.append({"file": packer.safe_path(ref), "status": "fresh"})
            continue
        # Detect shifted line anchors via node window metadata, then git HEAD fallback.
        shifted_file = None
        if number:
            _, data = graph.read_blob(root, ref, deadline)
            lines = graph.normalized_lines(data)
            row = cx.execute(
                "SELECT where_ref, line_hash, window_hash FROM nodes "
                "WHERE where_ref=? AND window_hash<>'' AND scope IN ('*',?,?) LIMIT 1",
                (ref, scope, branch_scope),
            ).fetchone()
            if lines and row and re.fullmatch(r"\d{1,2}:\d{1,2}:[0-9a-f]{16}", row["window_hash"]):
                moved = graph.locate(lines, number, row["line_hash"], row["window_hash"], deadline)
                if moved and moved != number:
                    shifted_file = f"{db.file_part(ref)}:{moved}"
            if not shifted_file and lines:
                moved = _find_shifted_line_from_git(root, ref, original, number, lines, deadline)
                if moved and moved != number:
                    shifted_file = f"{db.file_part(ref)}:{moved}"
        if shifted_file:
            refs.append({"file": packer.safe_path(shifted_file), "status": "shifted"})
        else:
            refs.append({"file": packer.safe_path(ref), "status": "changed"})
    return refs


def list_revisions(cx, root, task, *, scope=None, limit=25):
    task_slug = db.slug_id(task)
    resolved_scope = db.work_scope(root) if scope is None else scope
    if type(limit) is not int or limit < 1:
        raise ValueError("Expected a positive limit")
    limit = min(limit, 200)
    if not _has_table(cx, "checkpoint_revisions"):
        return []
    rows = cx.execute(
        "SELECT * FROM checkpoint_revisions WHERE scope=? AND task=? ORDER BY revision DESC LIMIT ?",
        (resolved_scope, task_slug, limit),
    ).fetchall()
    return [_revision_to_dict(row) for row in rows]


def list_open_sessions(cx, root, *, all_branches=False, limit=10):
    if type(limit) is not int or limit < 1:
        raise ValueError("Expected a positive limit")
    limit = min(limit, 100)
    scope = db.work_scope(root)
    items = []
    seen_pairs = set()

    if all_branches:
        cp_rows = cx.execute(
            "SELECT * FROM work_checkpoints WHERE status='open' ORDER BY updated DESC, task LIMIT ?",
            (limit,),
        ).fetchall()
    else:
        cp_rows = cx.execute(
            "SELECT * FROM work_checkpoints WHERE scope=? AND status='open' ORDER BY updated DESC, task LIMIT ?",
            (scope, limit),
        ).fetchall()
    for row in cp_rows:
        state = _json_dict(row["state"])
        sid = row["session_id"] or ""
        rev_agent = ""
        if _has_table(cx, "checkpoint_revisions"):
            rev = cx.execute(
                "SELECT agent FROM checkpoint_revisions WHERE scope=? AND task=? ORDER BY revision DESC LIMIT 1",
                (row["scope"], row["task"]),
            ).fetchone()
            if rev:
                rev_agent = rev["agent"]
        branch_val = row["scope"].removeprefix("ref: refs/heads/") if row["scope"].startswith("ref: refs/heads/") else ""
        items.append({
            "kind": "checkpoint",
            "session_id": sid,
            "task": row["task"],
            "scope": row["scope"],
            "branch": branch_val,
            "agent": rev_agent,
            "status": row["status"],
            "goal": state.get("goal", ""),
            "next_action": state.get("next_step", ""),
            "updated_at": row["updated"],
            "revision": row["revision"],
            "incomplete_flag": True,
        })
        if sid:
            seen_pairs.add((row["scope"], sid))

    if _has_table(cx, "session_records"):
        if all_branches:
            sr_rows = cx.execute(
                "SELECT * FROM session_records WHERE status IN ('active','paused','interrupted') "
                "ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            sr_rows = cx.execute(
                "SELECT * FROM session_records WHERE scope=? AND status IN ('active','paused','interrupted') "
                "ORDER BY updated_at DESC LIMIT ?",
                (scope, limit),
            ).fetchall()
        for row in sr_rows:
            if (row["scope"], row["session_id"]) in seen_pairs:
                continue
            items.append({
                "kind": "session",
                "session_id": row["session_id"],
                "task": "",
                "scope": row["scope"],
                "branch": row["branch"],
                "agent": row["agent"],
                "status": row["status"],
                "goal": row["goal"],
                "next_action": row["next_action"],
                "updated_at": row["updated_at"],
                "revision": None,
                "incomplete_flag": bool(row["incomplete_flag"]),
            })

    items.sort(key=lambda item: (-(item["updated_at"] or 0), item["session_id"], item["task"]))
    return items[:limit]


def _yaml_scalar(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if not text:
        return '""'
    if (text.strip() != text or text.lower() in _YAML_RESERVED or _YAML_NUMBER.match(text)
            or any(ord(c) < 32 or ord(c) == 127 for c in text)
            or ": " in text or text.endswith(":") or " #" in text or text.startswith("#")
            or not _YAML_SAFE_BARE.match(text)):
        return json.dumps(text, ensure_ascii=True)
    return text


def _dump_yaml(value, indent=0):
    prefix = "  " * indent
    if isinstance(value, dict):
        if not value:
            return "{}"
        lines = []
        for k, v in value.items():
            key = _yaml_scalar(str(k))
            if isinstance(v, list):
                if not v:
                    lines.append(f"{prefix}{key}: []")
                else:
                    lines.append(f"{prefix}{key}:")
                    for item in v:
                        if isinstance(item, dict):
                            items = list(item.items())
                            if not items:
                                lines.append(f"{prefix}  - {{}}")
                            else:
                                first_k, first_v = items[0]
                                lines.append(f"{prefix}  - {_yaml_scalar(str(first_k))}: {_yaml_scalar(first_v)}")
                                for sub_k, sub_v in items[1:]:
                                    lines.append(f"{prefix}    {_yaml_scalar(str(sub_k))}: {_yaml_scalar(sub_v)}")
                        else:
                            lines.append(f"{prefix}  - {_yaml_scalar(item)}")
            elif isinstance(v, dict):
                if not v:
                    lines.append(f"{prefix}{key}: {{}}")
                else:
                    lines.append(f"{prefix}{key}:")
                    lines.append(_dump_yaml(v, indent + 1))
            else:
                lines.append(f"{prefix}{key}: {_yaml_scalar(v)}")
        return "\n".join(lines)
    if isinstance(value, list):
        if not value:
            return "[]"
        return "\n".join(f"{prefix}- {_yaml_scalar(item)}" for item in value)
    return _yaml_scalar(value)


def _token_estimate(text):
    return max(packer.est_tokens(text), (len(text) + 3) // 4)


def _truncate_str(text, limit):
    if not text or len(text) <= limit:
        return text
    return text[:max(0, limit - 3)].rstrip() + "..."


def _fit_handoff_yaml(data, max_tokens, expand_pointer):
    payload = {k: (list(v) if isinstance(v, list) else v) for k, v in data.items()}
    truncated = False

    def render():
        return _dump_yaml(payload) + "\n"

    yaml_text = render()
    if _token_estimate(yaml_text) <= max_tokens:
        return yaml_text, False, ""

    truncated = True
    payload["expand"] = expand_pointer

    # Trim lower-priority list fields first while keeping core handoff metadata & warnings.
    for field in ("completed", "failed_attempts", "pending", "blockers", "checks", "references"):
        while payload.get(field) and _token_estimate(render()) > max_tokens:
            payload[field] = payload[field][:-1]
        if not payload.get(field) and field in payload and _token_estimate(render()) > max_tokens:
            del payload[field]

    # Shorten prose fields if still over budget.
    for field in ("goal", "next_action", "warning"):
        cur = payload.get(field, "")
        if not isinstance(cur, str):
            continue
        for limit in (120, 80, 48, 24):
            if _token_estimate(render()) <= max_tokens:
                break
            if len(cur) > limit:
                payload[field] = _truncate_str(cur, limit)

    # Drop optional metadata fields if budget is very tight (preserve checks_stale flag longest).
    for field in ("previous_agent", "current_agent", "project", "session", "next_action", "goal", "warning", "checks_stale"):
        if _token_estimate(render()) <= max_tokens:
            break
        if field in payload:
            del payload[field]

    # Absolute fallback for tiny budgets.
    if _token_estimate(render()) > max_tokens:
        minimal = {"status": payload.get("status", "open")}
        if _token_estimate(_dump_yaml({**minimal, "expand": expand_pointer}) + "\n") <= max_tokens:
            minimal["expand"] = expand_pointer
        yaml_text = _dump_yaml(minimal) + "\n"
        if _token_estimate(yaml_text) > max_tokens:
            yaml_text = "status: open\n"[:max(1, max_tokens * 4)]
        return yaml_text, True, expand_pointer

    return render(), truncated, expand_pointer


def handoff(cx, root, task=None, *, session_id=None, previous_agent="", current_agent="",
            max_tokens=DEFAULT_HANDOFF_TOKENS, timeout=1, revision=None):
    if type(max_tokens) is not int or not 1 <= max_tokens <= MAX_HANDOFF_TOKENS:
        raise ValueError(f"Expected max_tokens between 1 and {MAX_HANDOFF_TOKENS}")
    if revision is not None and (type(revision) is not int or revision < 1):
        raise ValueError("Expected a positive checkpoint revision")
    _validate_session_id(session_id)
    prev_agent_arg = _validate_agent(previous_agent)
    curr_agent_arg = _validate_agent(current_agent)
    scope = db.work_scope(root)
    project = Path(root).name
    branch_name = db.branch(root)

    cp_row = None
    rev_row = None
    sr_row = None

    if task is not None:
        task_slug = db.slug_id(task)
        if revision is not None:
            if not _has_table(cx, "checkpoint_revisions"):
                return {"status": "missing", "handoff_yaml": "status: missing\n"}
            rev_row = cx.execute(
                "SELECT * FROM checkpoint_revisions WHERE scope=? AND task=? AND revision=?",
                (scope, task_slug, revision),
            ).fetchone()
            if rev_row is None:
                return {"status": "missing", "handoff_yaml": "status: missing\n"}
        else:
            cp_row = cx.execute(
                "SELECT * FROM work_checkpoints WHERE scope=? AND task=?", (scope, task_slug)
            ).fetchone()
            if cp_row is None:
                return {"status": "missing", "handoff_yaml": "status: missing\n"}
            if _has_table(cx, "checkpoint_revisions"):
                rev_row = cx.execute(
                    "SELECT * FROM checkpoint_revisions WHERE scope=? AND task=? ORDER BY revision DESC LIMIT 1",
                    (scope, task_slug),
                ).fetchone()
    else:
        if session_id:
            rows = cx.execute("""
                SELECT * FROM work_checkpoints WHERE scope=? AND status='open'
                AND session_id=?
                ORDER BY updated DESC,task LIMIT 20
            """, (scope, session_id)).fetchall()
        else:
            rows = cx.execute("""
                SELECT * FROM work_checkpoints WHERE scope=? AND status='open'
                ORDER BY updated DESC,task LIMIT 20
            """, (scope,)).fetchall()
        if len(rows) > 1:
            choices = [{"task": row["task"], "goal": _json_dict(row["state"]).get("goal", "")} for row in rows]
            choose_yaml = _dump_yaml({
                "status": "choose",
                "project": project,
                "pending": [item["task"] for item in choices[:8]],
                "expand": "kge_work_resume",
            }) + "\n"
            return {"status": "choose", "tasks": choices, "handoff_yaml": choose_yaml}
        if len(rows) == 1:
            cp_row = rows[0]
            if _has_table(cx, "checkpoint_revisions"):
                if revision is not None:
                    rev_row = cx.execute(
                        "SELECT * FROM checkpoint_revisions WHERE scope=? AND task=? AND revision=?",
                        (scope, cp_row["task"], revision),
                    ).fetchone()
                    if rev_row is None:
                        return {"status": "missing", "handoff_yaml": "status: missing\n"}
                else:
                    rev_row = cx.execute(
                        "SELECT * FROM checkpoint_revisions WHERE scope=? AND task=? ORDER BY revision DESC LIMIT 1",
                        (scope, cp_row["task"]),
                    ).fetchone()
        elif session_id and _has_table(cx, "session_records"):
            sr_row = cx.execute(
                "SELECT * FROM session_records WHERE scope=? AND session_id=?",
                (scope, session_id),
            ).fetchone()

    if cp_row is None and rev_row is None and sr_row is None:
        return {"status": "missing", "handoff_yaml": "status: missing\n"}

    if cp_row is not None or rev_row is not None:
        resolved_task = rev_row["task"] if rev_row else cp_row["task"]
        resolved_rev = rev_row["revision"] if rev_row else cp_row["revision"]
        resolved_status = rev_row["status"] if rev_row else cp_row["status"]
        resolved_session = (rev_row["session_id"] if rev_row else cp_row["session_id"]) or ""
        state = _json_dict(cp_row["state"]) if cp_row else {}
        goal_text = rev_row["goal"] if rev_row else state.get("goal", "")
        next_text = rev_row["next_action"] if rev_row else state.get("next_step", "")
        completed_list = _json_list(rev_row["completed"]) if rev_row else state.get("progress", [])
        if not completed_list and rev_row:
            completed_list = _json_list(rev_row["progress"])
        failed_list = _json_list(rev_row["failed_attempts"]) if rev_row else []
        blockers_list = _json_list(rev_row["blockers"]) if rev_row else list(state.get("blockers", ()))
        pending_list = _json_list(rev_row["pending"]) if rev_row else []
        file_map = _json_dict(rev_row["file_refs"]) if rev_row else state.get("files", {})
        resolved_prev_agent = prev_agent_arg or (rev_row["agent"] if rev_row else "")
        checks_rows = cx.execute(
            "SELECT * FROM check_receipts WHERE scope=? AND task=? ORDER BY finished DESC, invocation LIMIT 6",
            (scope, resolved_task),
        ).fetchall()
        snapshot = verifier.worktree_fingerprint(root, timeout=timeout) if checks_rows else None
        checks_out = []
        for chk in checks_rows:
            pub = verification.public(chk, snapshot)
            checks_out.append({
                "label": packer.safe_field(pub["label"]),
                "result": pub["result"],
                "freshness": pub["freshness"],
            })
        references_out = _handoff_references(cx, root, file_map, scope)
        expand_pointer = (
            f"kge_session_expand(target_id={resolved_session!r})"
            if resolved_session else f"kge_work_resume(task={resolved_task!r})"
        )
    else:
        resolved_task = ""
        resolved_rev = None
        resolved_status = sr_row["status"]
        resolved_session = sr_row["session_id"]
        goal_text = sr_row["goal"] or sr_row["summary"]
        next_text = sr_row["next_action"]
        completed_list = []
        failed_list = []
        blockers_list = []
        pending_list = _json_list(sr_row["pending_work"])
        resolved_prev_agent = prev_agent_arg or sr_row["agent"]
        checks_out = []
        snapshot = None
        references_out = []
        if _has_table(cx, "session_events"):
            ev_rows = cx.execute(
                "SELECT event_type, summary_text FROM session_events "
                "WHERE session_id=? ORDER BY timestamp DESC LIMIT 12",
                (resolved_session,),
            ).fetchall()
            for ev in reversed(ev_rows):
                text = packer.safe_field(ev["summary_text"])
                if not text:
                    continue
                if ev["event_type"] == "dead_end":
                    failed_list.append(text)
                elif ev["event_type"] == "decision":
                    completed_list.append(text)
        if _has_table(cx, "verification_history"):
            vh_rows = cx.execute(
                "SELECT * FROM verification_history WHERE session_id=? ORDER BY finished DESC LIMIT 4",
                (resolved_session,),
            ).fetchall()
            snapshot = verifier.worktree_fingerprint(root, timeout=timeout) if vh_rows else None
            for chk in vh_rows:
                pub = verification.public(chk, snapshot)
                checks_out.append({
                    "label": packer.safe_field(pub["label"]),
                    "result": pub["result"],
                    "freshness": pub["freshness"],
                })
        file_list = _json_list(sr_row["files"])[:MAX_FILES]
        deadline = time.monotonic() + 0.30
        for ref in file_list:
            live = graph.blob_hash(root, ref, deadline)
            references_out.append({
                "file": packer.safe_path(ref),
                "status": "fresh" if live else "missing",
            })
        expand_pointer = f"kge_session_expand(target_id={resolved_session!r})"

    if db.work_scope(root) != scope:
        return {"status": "missing", "handoff_yaml": "status: missing\n"}

    checks_stale = any(c["freshness"] == "stale" for c in checks_out)
    dependency_warning = verifier.STALE_CHECK_WARNING if checks_stale else ""
    if not checks_stale:
        stale_info = verifier.stale_check_info(
            cx, root, scope=scope, snapshot=snapshot, timeout=timeout,
        )
        if stale_info["check_stale"]:
            checks_stale = True
            dependency_warning = stale_info["warning"]

    safe_completed = [packer.safe_field(x) for x in completed_list if x]
    safe_failed = [packer.safe_field(x) for x in failed_list if x]
    safe_blockers = [packer.safe_field(x) for x in blockers_list if x]
    safe_pending = [packer.safe_field(x) for x in pending_list if x]
    safe_goal = packer.safe_field(goal_text)
    safe_next = packer.safe_field(next_text)

    yaml_data = {
        "session": resolved_session,
        "project": packer.safe_field(project),
        "previous_agent": packer.safe_field(resolved_prev_agent),
        "current_agent": packer.safe_field(curr_agent_arg),
        "status": resolved_status,
        "goal": safe_goal,
        "completed": safe_completed,
        "failed_attempts": safe_failed,
        "pending": safe_pending,
    }
    if safe_blockers:
        yaml_data["blockers"] = safe_blockers
    yaml_data["references"] = references_out
    yaml_data["checks"] = checks_out
    if checks_stale:
        yaml_data["checks_stale"] = True
        yaml_data["warning"] = dependency_warning
    yaml_data["next_action"] = safe_next

    handoff_yaml, truncated, expand = _fit_handoff_yaml(yaml_data, max_tokens, expand_pointer)
    result = {
        "status": resolved_status,
        "scope": scope,
        "branch": branch_name,
        "session": resolved_session,
        "project": project,
        "previous_agent": resolved_prev_agent,
        "current_agent": curr_agent_arg,
        "goal": goal_text,
        "completed": completed_list,
        "failed_attempts": failed_list,
        "blockers": blockers_list,
        "pending": pending_list,
        "references": references_out,
        "checks": checks_out,
        "checks_stale": checks_stale,
        "check_stale": checks_stale,
        "warning": dependency_warning,
        "dependency_warning": dependency_warning,
        "next_action": next_text,
        "truncated": truncated,
        "expand": expand,
        "token_estimate": _token_estimate(handoff_yaml),
        "handoff_yaml": handoff_yaml,
    }
    if resolved_task:
        result["task"] = resolved_task
    if resolved_rev is not None:
        result["revision"] = resolved_rev
    return result


def _attach_stale_warning(payload, cx, root, scope, checks_out, snapshot, timeout):
    if any(c["freshness"] == "stale" for c in checks_out):
        payload["checks_stale"] = True
        payload["check_stale"] = True
        payload["warning"] = verifier.STALE_CHECK_WARNING
        payload["dependency_warning"] = verifier.STALE_CHECK_WARNING
        return payload
    stale_info = verifier.stale_check_info(cx, root, scope=scope, snapshot=snapshot, timeout=timeout)
    if stale_info["check_stale"]:
        payload["checks_stale"] = True
        payload["check_stale"] = True
        payload["warning"] = stale_info["warning"]
        payload["dependency_warning"] = stale_info["warning"]
    return payload


def resume(cx, root, task=None, *, session_id=None, timeout=1, revision=None,
           handoff=False, max_tokens=DEFAULT_HANDOFF_TOKENS, current_agent=""):
    if handoff:
        return globals()["handoff"](
            cx, root, task=task, session_id=session_id,
            current_agent=current_agent, max_tokens=max_tokens,
            timeout=timeout, revision=revision,
        )
    if revision is not None and (type(revision) is not int or revision < 1):
        raise ValueError("Expected a positive checkpoint revision")
    scope = db.work_scope(root)
    if task is not None:
        task_slug = db.slug_id(task)
        if revision is not None:
            if not _has_table(cx, "checkpoint_revisions"):
                return {"status": "missing"}
            rev = cx.execute(
                "SELECT * FROM checkpoint_revisions WHERE scope=? AND task=? AND revision=?",
                (scope, task_slug, revision),
            ).fetchone()
            if rev is None:
                return {"status": "missing"}
            checks = cx.execute("""
                SELECT * FROM check_receipts WHERE scope=? AND task=?
                ORDER BY finished DESC,invocation LIMIT 6
            """, (scope, task_slug)).fetchall()
            snapshot = verifier.worktree_fingerprint(root, timeout=timeout) if checks else None
            files = file_status(root, _json_dict(rev["file_refs"]))
            if db.work_scope(root) != scope:
                return {"status": "missing"}
            checks_out = [verification.public(check, snapshot) for check in checks]
            return _attach_stale_warning({
                "task": rev["task"],
                "status": rev["status"],
                "revision": rev["revision"],
                "session_id": rev["session_id"] or "",
                "agent": rev["agent"],
                "goal": rev["goal"],
                "progress": _json_list(rev["progress"]),
                "completed": _json_list(rev["completed"]),
                "failed_attempts": _json_list(rev["failed_attempts"]),
                "pending": _json_list(rev["pending"]),
                "next_step": rev["next_action"],
                "blockers": _json_list(rev["blockers"]),
                "references": _json_list(rev["references_json"]),
                "files": files,
                "checks": checks_out,
                "timestamp": rev["timestamp"],
            }, cx, root, scope, checks_out, snapshot, timeout)
        rows = cx.execute("SELECT * FROM work_checkpoints WHERE scope=? AND task=?",
                          (scope, task_slug)).fetchall()
    else:
        if session_id and _has_table(cx, "checkpoint_revisions"):
            rows = cx.execute("""
                SELECT w.* FROM work_checkpoints w
                WHERE w.scope=? AND w.status='open'
                AND (
                    w.session_id IN ('',?)
                    OR EXISTS (
                        SELECT 1 FROM checkpoint_revisions cr
                        WHERE cr.scope=w.scope AND cr.task=w.task AND cr.session_id=?
                    )
                )
                ORDER BY (
                    w.session_id=?
                    OR EXISTS (
                        SELECT 1 FROM checkpoint_revisions cr
                        WHERE cr.scope=w.scope AND cr.task=w.task AND cr.session_id=?
                    )
                ) DESC, w.updated DESC, w.task LIMIT 20
            """, (scope, session_id, session_id, session_id, session_id)).fetchall()
            if rows:
                def _owns_or_joined(row):
                    if row["session_id"] == session_id:
                        return True
                    return cx.execute(
                        "SELECT 1 FROM checkpoint_revisions WHERE scope=? AND task=? AND session_id=? LIMIT 1",
                        (row["scope"], row["task"], session_id),
                    ).fetchone() is not None
                matched = [row for row in rows if _owns_or_joined(row)]
                if matched:
                    rows = matched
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
    if revision is not None:
        return resume(
            cx, root, task=row["task"], session_id=session_id,
            timeout=timeout, revision=revision,
        )
    state = json.loads(row["state"])
    checks = cx.execute("""
        SELECT * FROM check_receipts WHERE scope=? AND task=?
        ORDER BY finished DESC,invocation LIMIT 6
    """, (scope, row["task"])).fetchall()
    snapshot = verifier.worktree_fingerprint(root, timeout=timeout) if checks else None
    files = file_status(root, state.get("files", {}))
    if db.work_scope(root) != scope:
        return {"status": "missing"}
    checks_out = [verification.public(check, snapshot) for check in checks]
    return _attach_stale_warning({
        "task": row["task"], "status": row["status"], "revision": row["revision"],
        **state, "files": files,
        "checks": checks_out,
    }, cx, root, scope, checks_out, snapshot, timeout)


def resume_or_suggest(cx, root, task=None, *, history=None):
    """Keep local checkpoint ownership. Offer read-only shared checkpoints on a local miss."""
    from . import project_sessions

    result = resume(cx, root, task)
    if result["status"] != "missing":
        return result
    history = history or project_sessions.Index(root, cached=True)
    task = db.slug_id(task) if task is not None else None
    try:
        rows = history.query(limit=3, remote=True, prefer_open=True, task=task)["sessions"]
    except (ValueError, OSError, sqlite3.Error):
        return result
    if task is not None:
        matches = [{"ref": row["ref"], "worktree": row["worktree"], "branch": row["branch"],
                    "task": task, "goal": item["goal"], "next_step": item["next"],
                    "revision": item["revision"], "progress": item["progress"], "blockers": item["blockers"]}
                   for row in rows for item in row["open_tasks"] if item["task"] == task]
        if matches:
            return {"status": "project_history", "expand": "kge_project_sessions",
                    **(matches[0] if len(matches) == 1 else {"suggestions": matches})}
        return result
    pending = [{"ref": row["ref"], "worktree": row["worktree"], "branch": row["branch"],
                "task": item["task"], "next": item["next"]}
               for row in rows for item in row["open_tasks"][:3]]
    if pending:
        return {"status": "project_history", "suggestions": pending[:3], "expand": "kge_project_sessions"}
    return result


def context(cx, root, session, packet, cap, window, *, source=None):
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
    if state.get("checks_stale"):
        packer.add_line(lines, "Warning checks stale; inspect dependencies and rerun", cap)
    for check in state["checks"]:
        line = f'Check {check["label"]} {check["result"]} ({check["freshness"]})'
        if not packer.add_line(lines, line + " " + check["receipt_id"], cap):
            packer.add_line(lines, line, cap)
    for ref, status in state["files"].items():
        packer.add_line(lines, f'File {packer.safe_field(ref)} {status}', cap)
    for step in state.get("progress", ()):
        packer.add_line(lines, "Done " + packer.safe_field(step), cap)
    return "\n".join(lines)
