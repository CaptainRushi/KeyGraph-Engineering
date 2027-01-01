"""Persistent session records, pagination, deletion, and legacy import."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import time

from . import db

STATUSES = db.SESSION_STATUSES
MAX_LIST_ITEMS = 64
MAX_ITEM_CHARS = 240
MAX_SUMMARY_CHARS = 1000
MAX_GOAL_CHARS = 400
MAX_YAML_BYTES = 4 * 1024 * 1024
_DEFAULT_EVENT_LIMIT = 50
_MAX_EVENT_LIMIT = 500


def _capture_mod():
    try:
        from . import capture
        return capture
    except ImportError:
        return None


def _scrub_text(value, limit=MAX_ITEM_CHARS):
    text = str(value or "")
    cap = _capture_mod()
    if cap is not None:
        cleaned, _ = cap.scrub_text(text, limit)
        return cleaned
    text = re.sub(
        r"(?is)<(?:thinking|analysis|reasoning)>.*?</(?:thinking|analysis|reasoning)>",
        "[REDACTED]", text,
    )
    text = re.sub(
        r"(?i)(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16}|"
        r"Bearer\s+[A-Za-z0-9._~+/=-]{12,}|"
        r"(?:password|secret|token|api[_-]?key)\s*[:=]\s*['\"]?[^\s'\";,]{6,})",
        "[REDACTED]", text,
    )
    return " ".join(text[:limit * 4].split())[:limit]


def _is_sensitive(path):
    cap = _capture_mod()
    if cap is not None:
        return bool(cap.is_sensitive_file(path))
    return db.is_secret_path(path)


def _new_session_id():
    return "kge-" + secrets.token_hex(6)


def _new_event_id():
    return "evt_" + secrets.token_hex(8)


def _validate_session_id(session_id, *, generate=False):
    if session_id is None or session_id == "":
        if generate:
            return _new_session_id()
        raise ValueError("Invalid session ID")
    if (not isinstance(session_id, str) or len(session_id) > 128
            or any(ord(char) < 32 for char in session_id)):
        raise ValueError("Invalid session ID")
    return session_id


def _validate_status(status):
    if status not in STATUSES:
        raise ValueError(f"Invalid session status {status!r}; expected one of {STATUSES}")
    return status


def _clean_list(values, *, max_items=MAX_LIST_ITEMS, max_chars=MAX_ITEM_CHARS, filter_files=False):
    if values is None:
        return []
    if isinstance(values, str):
        items = [values]
    elif isinstance(values, (list, tuple, set)):
        items = list(values)
    else:
        raise ValueError("Expected a list of strings")
    result = []
    seen = set()
    for raw in items:
        if raw is None:
            continue
        cleaned = _scrub_text(raw, max_chars)
        if not cleaned:
            continue
        if filter_files and _is_sensitive(cleaned):
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
            if len(result) >= max_items:
                break
    return result


def _json_list(raw):
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except (TypeError, ValueError):
        return []


def _json_dict(raw):
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def _parse_ts(value, *, is_until=False):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("Invalid timestamp filter")
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        raise ValueError("Invalid timestamp filter")
    text = value.strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        from . import search as _search
        lo, hi = _search.parse_date_filter(text)
        return hi if is_until else lo
    except (ImportError, AttributeError):
        pass
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso):
        dt = datetime.strptime(iso, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return dt.timestamp() + (86399.999 if is_until else 0.0)
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _resolve_repo_meta(root, *, branch=None, scope=None, worktree=None):
    root_path = Path(root) if root else None
    resolved_branch = db.branch(root_path) if (branch is None and root_path) else str(branch or "")
    if scope is None:
        resolved_scope = db.work_scope(root_path) if root_path else "*"
    else:
        resolved_scope = db.check_work_scope(scope or "*")
    resolved_worktree = str(root_path) if (worktree is None and root_path) else str(worktree or "")
    project = root_path.name if root_path else ""
    return resolved_branch, resolved_scope, resolved_worktree, project


def _row_to_session(row):
    started = row["started_at"]
    updated = row["updated_at"]
    ended = row["ended_at"]
    return {
        "session_id": row["session_id"],
        "parent_session_id": row["parent_session_id"],
        "agent": row["agent"],
        "project": row["project"],
        "branch": row["branch"],
        "scope": row["scope"],
        "worktree": row["worktree"],
        "status": row["status"],
        "goal": row["goal"],
        "summary": row["summary"],
        "pending_work": _json_list(row["pending_work"]),
        "next_action": row["next_action"],
        "incomplete_flag": bool(row["incomplete_flag"]),
        "labels": _json_list(row["labels"]),
        "keywords": _json_list(row["keywords"]),
        "files": _json_list(row["files"]),
        "event_count": int(row["event_count"]),
        "started_at": started,
        "started_at_iso": db.utc_iso(started) if started is not None else None,
        "updated_at": updated,
        "updated_at_iso": db.utc_iso(updated) if updated is not None else None,
        "ended_at": ended,
        "ended_at_iso": db.utc_iso(ended) if ended is not None else None,
    }


def _row_to_event(row):
    ts = row["timestamp"]
    return {
        "event_id": row["event_id"],
        "dedup_key": row["dedup_key"],
        "session_id": row["session_id"],
        "event_type": row["event_type"],
        "timestamp": ts,
        "timestamp_iso": db.utc_iso(ts) if ts is not None else None,
        "agent": row["agent"],
        "branch": row["branch"],
        "scope": row["scope"],
        "task": row["task"],
        "related_files": _json_list(row["related_files"]),
        "keywords": _json_list(row["keywords"]),
        "payload": _json_dict(row["payload"]),
        "summary_text": row["summary_text"],
    }


def _row_to_checkpoint(row):
    ts = row["timestamp"]
    return {
        "id": row["id"],
        "scope": row["scope"],
        "task": row["task"],
        "revision": row["revision"],
        "session_id": row["session_id"],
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
        "timestamp": ts,
        "timestamp_iso": db.utc_iso(ts) if ts is not None else None,
    }


def _row_to_verification(row):
    finished = row["finished"]
    return {
        "id": row["id"],
        "scope": row["scope"],
        "task": row["task"],
        "invocation": row["invocation"],
        "session_id": row["session_id"],
        "checkpoint_revision_id": row["checkpoint_revision_id"],
        "kind": row["kind"],
        "label": row["label"],
        "result": row["result"],
        "snapshot": row["snapshot"],
        "exit_code": row["exit_code"],
        "reason": row["reason"],
        "finished": finished,
        "finished_iso": db.utc_iso(finished) if finished is not None else None,
    }


def _merge_unique(existing, incoming, *, max_items=MAX_LIST_ITEMS):
    out = list(existing)
    seen = set(out)
    for item in incoming:
        if item not in seen:
            seen.add(item)
            out.append(item)
            if len(out) >= max_items:
                break
    return out


def _estimate_tokens(obj):
    return max(1, len(json.dumps(obj, ensure_ascii=True, separators=(",", ":"))) // 4)


def start_session(cx, root, session_id=None, *, agent="", goal="", parent_session_id=None,
                  labels=(), keywords=(), branch=None, scope=None, worktree=None,
                  timestamp=None):
    """Create or activate a persistent session record (no 50-session eviction)."""
    sid = _validate_session_id(session_id, generate=True)
    ts = time.time() if timestamp is None else float(timestamp)
    resolved_branch, resolved_scope, resolved_worktree, project = _resolve_repo_meta(
        root, branch=branch, scope=scope, worktree=worktree,
    )
    clean_agent = _scrub_text(agent, 120)
    clean_goal = _scrub_text(goal, MAX_GOAL_CHARS)
    clean_labels = _clean_list(labels)
    clean_keywords = _clean_list(keywords)

    with db.durable_write(cx):
        parent = None
        if parent_session_id and parent_session_id != sid:
            if cx.execute("SELECT 1 FROM session_records WHERE session_id=?", (parent_session_id,)).fetchone():
                parent = parent_session_id
        existing = cx.execute("SELECT * FROM session_records WHERE session_id=?", (sid,)).fetchone()
        if existing is None:
            cx.execute(
                """INSERT INTO session_records(
                       session_id, parent_session_id, agent, project, branch, scope, worktree,
                       status, goal, labels, keywords, started_at, updated_at
                   ) VALUES (?,?,?,?,?,?,?,'active',?,?,?,?,?)""",
                (
                    sid, parent, clean_agent, _scrub_text(project, 120),
                    _scrub_text(resolved_branch, 200), resolved_scope,
                    _scrub_text(resolved_worktree, 512), clean_goal,
                    json.dumps(clean_labels, ensure_ascii=True, separators=(",", ":")),
                    json.dumps(clean_keywords, ensure_ascii=True, separators=(",", ":")),
                    ts, ts,
                ),
            )
        else:
            merged_labels = _merge_unique(_json_list(existing["labels"]), clean_labels)
            merged_keywords = _merge_unique(_json_list(existing["keywords"]), clean_keywords)
            cx.execute(
                """UPDATE session_records SET
                       parent_session_id=COALESCE(parent_session_id, ?),
                       agent=CASE WHEN ?!='' THEN ? ELSE agent END,
                       project=CASE WHEN project='' THEN ? ELSE project END,
                       branch=CASE WHEN branch='' THEN ? ELSE branch END,
                       scope=CASE WHEN scope='*' AND ?!='*' THEN ? ELSE scope END,
                       worktree=CASE WHEN worktree='' THEN ? ELSE worktree END,
                       goal=CASE WHEN ?!='' THEN ? ELSE goal END,
                       labels=?, keywords=?,
                       updated_at=?
                   WHERE session_id=?""",
                (
                    parent,
                    clean_agent, clean_agent,
                    _scrub_text(project, 120),
                    _scrub_text(resolved_branch, 200),
                    resolved_scope, resolved_scope,
                    _scrub_text(resolved_worktree, 512),
                    clean_goal, clean_goal,
                    json.dumps(merged_labels, ensure_ascii=True, separators=(",", ":")),
                    json.dumps(merged_keywords, ensure_ascii=True, separators=(",", ":")),
                    max(float(existing["updated_at"]), ts),
                    sid,
                ),
            )
        row = cx.execute("SELECT * FROM session_records WHERE session_id=?", (sid,)).fetchone()
    return _row_to_session(row)


def update_session(cx, root, session_id, *, status=None, goal=None, summary=None,
                   pending_work=None, next_action=None, incomplete_flag=None,
                   labels=None, keywords=None, files=None, agent=None, ended_at=None,
                   superseded_by=None):
    """Update fields on a persistent session record inside a durable transaction."""
    sid = _validate_session_id(session_id)
    if status is not None:
        _validate_status(status)
    sup_id = None
    if superseded_by is not None and superseded_by != "":
        sup_id = _validate_session_id(superseded_by)
        if sup_id == sid:
            raise ValueError("A session cannot supersede itself")
        status = "archived"
    now = time.time()
    resolved_branch, resolved_scope, resolved_worktree, project = _resolve_repo_meta(root)

    with db.durable_write(cx):
        db.ensure_session_row(
            cx, sid, agent=agent or "", project=project, branch=resolved_branch,
            scope=resolved_scope, worktree=resolved_worktree, started_at=now,
        )
        updates = ["updated_at=?"]
        params = [now]
        if status is not None:
            updates.append("status=?")
            params.append(status)
        if goal is not None:
            updates.append("goal=?")
            params.append(_scrub_text(goal, MAX_GOAL_CHARS))
        if summary is not None:
            updates.append("summary=?")
            params.append(_scrub_text(summary, MAX_SUMMARY_CHARS))
        if pending_work is not None:
            updates.append("pending_work=?")
            params.append(json.dumps(_clean_list(pending_work), ensure_ascii=True, separators=(",", ":")))
        if next_action is not None:
            updates.append("next_action=?")
            params.append(_scrub_text(next_action, MAX_ITEM_CHARS))
        if incomplete_flag is not None:
            updates.append("incomplete_flag=?")
            params.append(1 if incomplete_flag else 0)
        if labels is not None or sup_id is not None:
            if labels is not None:
                next_labels = _clean_list(labels)
            else:
                cur_row = cx.execute("SELECT labels FROM session_records WHERE session_id=?", (sid,)).fetchone()
                next_labels = _json_list(cur_row["labels"]) if cur_row is not None else []
            if sup_id is not None:
                next_labels = [
                    lbl for lbl in next_labels
                    if lbl != "superseded" and not lbl.startswith("superseded_by:")
                ]
                next_labels = _merge_unique(
                    next_labels,
                    ["superseded", f"superseded_by:{sup_id}"],
                    max_items=MAX_LIST_ITEMS,
                )
            updates.append("labels=?")
            params.append(json.dumps(next_labels, ensure_ascii=True, separators=(",", ":")))
        if keywords is not None:
            updates.append("keywords=?")
            params.append(json.dumps(_clean_list(keywords), ensure_ascii=True, separators=(",", ":")))
        if files is not None:
            updates.append("files=?")
            params.append(json.dumps(_clean_list(files, filter_files=True), ensure_ascii=True, separators=(",", ":")))
        if agent is not None:
            updates.append("agent=?")
            params.append(_scrub_text(agent, 120))
        if ended_at is not None:
            updates.append("ended_at=?")
            params.append(float(ended_at))
        params.append(sid)
        cx.execute(f"UPDATE session_records SET {', '.join(updates)} WHERE session_id=?", params)
        row = cx.execute("SELECT * FROM session_records WHERE session_id=?", (sid,)).fetchone()
    from . import project_sessions
    project_sessions.publish(root)
    return _row_to_session(row)


def finish_automatic(root, session_id):
    """Close the generated session on clean exit, leaving unfinished tasks resumable."""
    database = Path(root) / ".kge" / "memory.sqlite"
    if database.parent.is_symlink() or database.is_symlink() or not database.is_file():
        return
    with closing(db.connect(root)) as cx, db.durable_write(cx):
        pending = cx.execute("SELECT 1 FROM work_checkpoints WHERE session_id=? AND status='open' LIMIT 1",
                             (session_id,)).fetchone()
        now = time.time()
        changed = cx.execute("""
            UPDATE session_records SET status=?, incomplete_flag=?, ended_at=?, updated_at=?
            WHERE session_id=? AND status='active'
        """, ("paused" if pending else "completed", int(bool(pending)), now, now, session_id)).rowcount
    if changed:
        from . import project_sessions
        project_sessions.publish(root)


def end_session(cx, root, session_id, *, status="completed", summary="",
                pending_work=None, next_action=None, incomplete_flag=False,
                superseded_by=None):
    """Finalize a session record with end timestamp, summary, and completion status."""
    _validate_status(status)
    effective_status = "archived" if (superseded_by is not None and superseded_by != "") else status
    flag = bool(incomplete_flag or effective_status in ("interrupted", "failed"))
    return update_session(
        cx, root, session_id,
        status=effective_status,
        summary=summary if summary != "" else None,
        pending_work=pending_work,
        next_action=next_action,
        incomplete_flag=flag,
        ended_at=time.time(),
        superseded_by=superseded_by,
    )


def list_sessions(cx, *, status=None, agent=None, branch=None, scope=None,
                  label=None, keyword=None, since=None, until=None,
                  incomplete_only=False, limit=25, offset=0):
    """List persistent session records with filtering and pagination."""
    if status is not None:
        _validate_status(status)
    capped_limit = max(1, min(int(limit), db.HISTORY_SESSION_LIST_LIMIT))
    safe_offset = max(0, int(offset))
    clauses = []
    params = []

    if status is not None:
        clauses.append("status=?")
        params.append(status)
    if agent:
        clauses.append("agent=?")
        params.append(agent)
    if branch:
        clauses.append("branch=?")
        params.append(branch)
    if scope:
        clauses.append("scope=?")
        params.append(scope)
    if incomplete_only:
        clauses.append("incomplete_flag=1")
    since_ts = _parse_ts(since, is_until=False)
    if since_ts is not None:
        clauses.append("updated_at>=?")
        params.append(since_ts)
    until_ts = _parse_ts(until, is_until=True)
    if until_ts is not None:
        clauses.append("updated_at<=?")
        params.append(until_ts)
    if label:
        clauses.append("EXISTS (SELECT 1 FROM json_each(labels) WHERE lower(value)=lower(?))")
        params.append(label)
    if keyword:
        clauses.append("EXISTS (SELECT 1 FROM json_each(keywords) WHERE lower(value)=lower(?))")
        params.append(keyword)

    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    total = int(cx.execute(f"SELECT COUNT(*) FROM session_records{where_sql}", params).fetchone()[0])
    rows = cx.execute(
        f"SELECT * FROM session_records{where_sql} ORDER BY updated_at DESC, session_id ASC LIMIT ? OFFSET ?",
        [*params, capped_limit, safe_offset],
    ).fetchall()
    return {
        "sessions": [_row_to_session(row) for row in rows],
        "total": total,
        "limit": capped_limit,
        "offset": safe_offset,
    }


def get_session(cx, root, session_id, *, include_events=True, event_limit=_DEFAULT_EVENT_LIMIT,
                include_checkpoints=True, include_verifications=True):
    """Fetch a single session record with optional events, checkpoints, and verifications."""
    del root
    sid = _validate_session_id(session_id)
    row = cx.execute("SELECT * FROM session_records WHERE session_id=?", (sid,)).fetchone()
    if row is None:
        return {"status": "missing", "session_id": sid}
    result = {"status": "found", "session": _row_to_session(row)}
    if include_events:
        capped = max(0, min(int(event_limit), _MAX_EVENT_LIMIT))
        if capped:
            ev_rows = cx.execute(
                "SELECT * FROM session_events WHERE session_id=? ORDER BY timestamp DESC, event_id DESC LIMIT ?",
                (sid, capped),
            ).fetchall()
            ev_rows.reverse()
            result["events"] = [_row_to_event(ev) for ev in ev_rows]
        else:
            result["events"] = []
    if include_checkpoints:
        cp_rows = cx.execute(
            "SELECT * FROM checkpoint_revisions WHERE session_id=? ORDER BY timestamp DESC, revision DESC LIMIT 50",
            (sid,),
        ).fetchall()
        result["checkpoints"] = [_row_to_checkpoint(cp) for cp in cp_rows]
    if include_verifications:
        vh_rows = cx.execute(
            "SELECT * FROM verification_history WHERE session_id=? ORDER BY finished DESC, id DESC LIMIT 50",
            (sid,),
        ).fetchall()
        result["verifications"] = [_row_to_verification(vh) for vh in vh_rows]
    return result


def expand_session(cx, root, target_id, *, event_type=None, limit=_DEFAULT_EVENT_LIMIT,
                   offset=0, max_tokens=None):
    """Expand either a single event_id or a paginated session_id record."""
    del root
    if not isinstance(target_id, str) or not target_id.strip():
        raise ValueError("Invalid target ID")
    tid = target_id.strip()
    ev_row = cx.execute("SELECT * FROM session_events WHERE event_id=?", (tid,)).fetchone()
    if ev_row is not None:
        s_row = cx.execute("SELECT * FROM session_records WHERE session_id=?", (ev_row["session_id"],)).fetchone()
        return {
            "status": "found",
            "kind": "event",
            "event": _row_to_event(ev_row),
            "session": _row_to_session(s_row) if s_row else None,
            "total": 1,
            "limit": 1,
            "offset": 0,
            "truncated": False,
        }

    s_row = cx.execute("SELECT * FROM session_records WHERE session_id=?", (tid,)).fetchone()
    if s_row is None:
        return {"status": "missing", "target_id": tid}

    capped_limit = max(1, min(int(limit), _MAX_EVENT_LIMIT))
    safe_offset = max(0, int(offset))
    clauses = ["session_id=?"]
    params = [tid]
    if event_type:
        clauses.append("event_type=?")
        params.append(event_type)
    where_sql = " WHERE " + " AND ".join(clauses)
    total = int(cx.execute(f"SELECT COUNT(*) FROM session_events{where_sql}", params).fetchone()[0])
    rows = cx.execute(
        f"SELECT * FROM session_events{where_sql} ORDER BY timestamp ASC, event_id ASC LIMIT ? OFFSET ?",
        [*params, capped_limit, safe_offset],
    ).fetchall()

    events = []
    truncated = False
    budget = int(max_tokens) if (max_tokens is not None and int(max_tokens) > 0) else None
    used = 0
    if budget is not None:
        used += _estimate_tokens({"session_id": tid, "summary": s_row["summary"], "goal": s_row["goal"]})
    for row in rows:
        item = _row_to_event(row)
        cost = _estimate_tokens(item)
        if budget is not None and events and used + cost > budget:
            truncated = True
            break
        if budget is not None and not events and used + cost > budget:
            truncated = True
            events.append(item)
            break
        events.append(item)
        used += cost
    if safe_offset + len(events) < total:
        truncated = True
    return {
        "status": "found",
        "kind": "session",
        "session": _row_to_session(s_row),
        "events": events,
        "total": total,
        "limit": capped_limit,
        "offset": safe_offset,
        "truncated": truncated,
    }


def delete_session(cx, root, session_id, *, confirm=False):
    """Delete a session and its events durably; requires confirm=True."""
    from . import project_sessions
    if confirm is not True:
        raise ValueError("Deleting a session requires confirm=True / --confirm")
    sid = _validate_session_id(session_id)
    with db.durable_write(cx):
        exists = cx.execute("SELECT 1 FROM session_records WHERE session_id=?", (sid,)).fetchone()
        if not exists:
            return {"deleted": False, "session_id": sid, "events_deleted": 0, "reason": "not_found"}
        events_deleted = int(
            cx.execute("SELECT COUNT(*) FROM session_events WHERE session_id=?", (sid,)).fetchone()[0]
        )
        cx.execute("UPDATE session_records SET parent_session_id=NULL WHERE parent_session_id=?", (sid,))
        cx.execute("UPDATE checkpoint_revisions SET session_id=NULL WHERE session_id=?", (sid,))
        cx.execute("UPDATE verification_history SET session_id=NULL WHERE session_id=?", (sid,))
        cx.execute("UPDATE memory_revisions SET session_id=NULL WHERE session_id=?", (sid,))
        cx.execute(
            "UPDATE memory_revisions SET event_id=NULL WHERE event_id IN "
            "(SELECT event_id FROM session_events WHERE session_id=?)",
            (sid,),
        )
        cx.execute("DELETE FROM session_events WHERE session_id=?", (sid,))
        cx.execute("DELETE FROM session_records WHERE session_id=?", (sid,))
    project_sessions.publish(root, deleted=sid)
    return {"deleted": True, "session_id": sid, "events_deleted": events_deleted}


def _dedup_hash(*parts):
    joined = "\0".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(joined.encode("utf-8", errors="replace")).hexdigest()


def _safe_yaml_load(path, yaml_mod):
    if path.is_symlink() or not path.is_file():
        return None
    if path.stat().st_size > MAX_YAML_BYTES:
        return None
    text = path.read_text(encoding="utf-8")
    data = yaml_mod.safe_load(text)
    return data if isinstance(data, dict) else None


def import_legacy(cx, root, *, include_yaml=True):
    """Idempotently import existing SQLite tables and optional YAML stores into v7 history."""
    root_path = Path(root) if root else db.ROOT
    counts = {
        "sessions": 0,
        "events": 0,
        "checkpoints": 0,
        "verifications": 0,
        "revisions": 0,
        "yaml_imported": False,
        "warnings": [],
    }
    now = time.time()

    yaml_mod = None
    if include_yaml:
        try:
            import yaml as _yaml
            yaml_mod = _yaml
        except ModuleNotFoundError:
            counts["warnings"].append("PyYAML unavailable; skipped YAML legacy import")

    with db.durable_write(cx):
        # 1. Legacy sessions cache table
        for row in cx.execute("SELECT session_id, anchors, delta, turn_count, created_at, scope FROM sessions").fetchall():
            sid = row["session_id"]
            if not sid:
                continue
            created = float(row["created_at"]) if row["created_at"] is not None else now
            scope = row["scope"] or "*"
            try:
                scope = db.check_work_scope(scope)
            except ValueError:
                scope = "*"
            anchors = _clean_list([tok.strip() for tok in str(row["anchors"] or "").split(",") if tok.strip()])
            delta = _scrub_text(row["delta"] or "", MAX_SUMMARY_CHARS)
            cur = cx.execute(
                """INSERT OR IGNORE INTO session_records(
                       session_id, scope, status, summary, keywords, incomplete_flag,
                       started_at, updated_at, ended_at
                   ) VALUES (?,?,?,?,?,1,?,?,NULL)""",
                (sid, scope, "completed", delta, json.dumps(anchors, ensure_ascii=True, separators=(",", ":")),
                 created, created),
            )
            if cur.rowcount:
                counts["sessions"] += 1
            dk = _dedup_hash("legacy", "session", sid)
            ev_cur = cx.execute(
                """INSERT OR IGNORE INTO session_events(
                       event_id, dedup_key, session_id, event_type, timestamp,
                       scope, keywords, payload, summary_text
                   ) VALUES (?,?,?,'import',?,?,?,?,?)""",
                (
                    _new_event_id(), dk, sid, created, scope,
                    json.dumps(anchors, ensure_ascii=True, separators=(",", ":")),
                    json.dumps({"source": "sqlite.sessions", "turn_count": int(row["turn_count"] or 0),
                                "incomplete": True}, separators=(",", ":")),
                    delta or f"Imported legacy session {sid}",
                ),
            )
            if ev_cur.rowcount:
                counts["events"] += 1
                cx.execute("UPDATE session_records SET event_count=event_count+1 WHERE session_id=?", (sid,))

        # 2. Legacy work_checkpoints
        for row in cx.execute("SELECT scope, task, session_id, status, revision, state, updated FROM work_checkpoints").fetchall():
            scope = row["scope"] or "*"
            task = row["task"]
            rev = int(row["revision"] or 1)
            updated = float(row["updated"]) if row["updated"] is not None else now
            state = _json_dict(row["state"])
            sid = row["session_id"] or None
            if sid:
                try:
                    checked_scope = db.check_work_scope(scope)
                except ValueError:
                    checked_scope = "*"
                cur = cx.execute(
                    """INSERT OR IGNORE INTO session_records(
                           session_id, scope, status, goal, incomplete_flag, started_at, updated_at
                       ) VALUES (?,?,?,?,?,?,?)""",
                    (
                        sid, checked_scope,
                        "paused" if row["status"] == "open" else "completed",
                        _scrub_text(state.get("goal", ""), MAX_GOAL_CHARS),
                        1 if row["status"] == "open" else 0,
                        updated, updated,
                    ),
                )
                if cur.rowcount:
                    counts["sessions"] += 1
            branch = scope.removeprefix("ref: refs/heads/") if scope.startswith("ref: refs/heads/") else ""
            cp_cur = cx.execute(
                """INSERT OR IGNORE INTO checkpoint_revisions(
                       scope, task, revision, session_id, branch, status, goal,
                       progress, next_action, blockers, file_refs, timestamp
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope, task, rev, sid, branch,
                    row["status"] if row["status"] in ("open", "done") else "open",
                    _scrub_text(state.get("goal", ""), MAX_GOAL_CHARS),
                    json.dumps(_clean_list(state.get("progress", [])), ensure_ascii=True, separators=(",", ":")),
                    _scrub_text(state.get("next_step", ""), MAX_ITEM_CHARS),
                    json.dumps(_clean_list(state.get("blockers", [])), ensure_ascii=True, separators=(",", ":")),
                    json.dumps(state.get("files", {}) if isinstance(state.get("files"), dict) else {},
                               ensure_ascii=True, separators=(",", ":")),
                    updated,
                ),
            )
            if cp_cur.rowcount:
                counts["checkpoints"] += 1

        # 3. Legacy check_receipts
        for row in cx.execute(
            "SELECT scope, task, invocation, kind, label, result, snapshot, exit_code, finished, reason "
            "FROM check_receipts"
        ).fetchall():
            finished = float(row["finished"]) if row["finished"] is not None else now
            exists = cx.execute(
                "SELECT 1 FROM verification_history WHERE scope=? AND task=? AND invocation=? AND finished=?",
                (row["scope"], row["task"], row["invocation"], finished),
            ).fetchone()
            if not exists:
                cx.execute(
                    """INSERT INTO verification_history(
                           scope, task, invocation, kind, label, result, snapshot,
                           exit_code, reason, finished
                       ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        row["scope"], row["task"], row["invocation"], row["kind"],
                        row["label"], row["result"], row["snapshot"],
                        int(row["exit_code"]), row["reason"], finished,
                    ),
                )
                counts["verifications"] += 1

        # 4. Legacy nodes baseline revisions
        for row in cx.execute(
            "SELECT slug, parent, score, where_ref, ok_note, fail_note, out_tokens, "
            "kind, scope, err_sig, updated_at, archive FROM nodes"
        ).fetchall():
            slug = row["slug"]
            if cx.execute(
                "SELECT 1 FROM memory_revisions WHERE store='sqlite' AND keyword=? LIMIT 1",
                (slug,),
            ).fetchone():
                continue
            ok_note, fail_note = db.notes(row)
            scope = row["scope"] or "*"
            try:
                scope = db.check_work_scope(scope)
            except ValueError:
                scope = "*"
            ts = float(row["updated_at"]) if row["updated_at"] is not None else now
            snap = {
                "kind": row["kind"], "scope": scope, "parent": row["parent"],
                "where_ref": row["where_ref"], "ok_note": ok_note, "fail_note": fail_note,
                "out_tokens": row["out_tokens"], "score": round(float(row["score"]), 4),
                "err_sig": row["err_sig"],
            }
            db.record_memory_revision(
                cx, "sqlite", slug, "import", scope=scope, previous=None, new=snap,
                reason="legacy sqlite import", timestamp=ts,
            )
            counts["revisions"] += 1

        # 5. Optional YAML stores (.kge/memory.yaml and .kge/archive.yaml)
        if yaml_mod is not None:
            kge_dir = root_path / ".kge"
            any_yaml = False
            for fname in ("memory.yaml", "archive.yaml"):
                fpath = kge_dir / fname
                try:
                    data = _safe_yaml_load(fpath, yaml_mod)
                except (OSError, UnicodeError, ValueError, yaml_mod.YAMLError) as err:
                    counts["warnings"].append(f"Skipped {fname}: {err}")
                    continue
                if data is None:
                    continue
                any_yaml = True
                try:
                    file_mtime = fpath.stat().st_mtime
                except OSError:
                    file_mtime = now

                kw_section = data.get("keywords")
                if isinstance(kw_section, dict):
                    for key, entry in kw_section.items():
                        kw = str(key).strip()[:128]
                        if not kw:
                            continue
                        if cx.execute(
                            "SELECT 1 FROM memory_revisions WHERE store='yaml' AND keyword=? AND change_type='import' LIMIT 1",
                            (kw,),
                        ).fetchone():
                            continue
                        entry_scope = "*"
                        entry_ts = file_mtime
                        if isinstance(entry, dict):
                            raw_scope = entry.get("scope") or "*"
                            try:
                                entry_scope = db.check_work_scope(str(raw_scope))
                            except ValueError:
                                entry_scope = "*"
                            for tkey in ("updated_at", "updated", "created_at", "created", "ts"):
                                val = entry.get(tkey)
                                if isinstance(val, (int, float)):
                                    entry_ts = float(val)
                                    break
                        db.record_memory_revision(
                            cx, "yaml", kw, "import", scope=entry_scope, previous=None,
                            new=entry, reason=f"legacy {fname} import", timestamp=entry_ts,
                        )
                        counts["revisions"] += 1

                sess_section = data.get("sessions")
                if isinstance(sess_section, dict):
                    for raw_sid, entry in sess_section.items():
                        sid = str(raw_sid).strip()[:128]
                        if not sid or any(ord(c) < 32 for c in sid):
                            continue
                        entry_ts = file_mtime
                        summary = ""
                        kws = []
                        if isinstance(entry, dict):
                            summary = _scrub_text(entry.get("summary") or entry.get("delta") or "", MAX_SUMMARY_CHARS)
                            raw_kws = entry.get("keywords") or entry.get("anchors") or []
                            kws = _clean_list(raw_kws) if isinstance(raw_kws, (list, tuple)) else _clean_list([raw_kws])
                            for tkey in ("updated_at", "created_at", "ts"):
                                val = entry.get(tkey)
                                if isinstance(val, (int, float)):
                                    entry_ts = float(val)
                                    break
                        cur = cx.execute(
                            """INSERT OR IGNORE INTO session_records(
                                   session_id, status, summary, keywords, incomplete_flag,
                                   started_at, updated_at
                               ) VALUES (?,'completed',?,?,1,?,?)""",
                            (sid, summary, json.dumps(kws, ensure_ascii=True, separators=(",", ":")),
                             entry_ts, entry_ts),
                        )
                        if cur.rowcount:
                            counts["sessions"] += 1
                        dk = _dedup_hash("legacy", "yaml", fname, sid)
                        ev_cur = cx.execute(
                            """INSERT OR IGNORE INTO session_events(
                                   event_id, dedup_key, session_id, event_type, timestamp,
                                   keywords, payload, summary_text
                               ) VALUES (?,?,?,'import',?,?,?,?)""",
                            (
                                _new_event_id(), dk, sid, entry_ts,
                                json.dumps(kws, ensure_ascii=True, separators=(",", ":")),
                                json.dumps({"source": f"yaml.{fname}", "incomplete": True}, separators=(",", ":")),
                                summary or f"Imported legacy YAML session {sid}",
                            ),
                        )
                        if ev_cur.rowcount:
                            counts["events"] += 1
                            cx.execute("UPDATE session_records SET event_count=event_count+1 WHERE session_id=?", (sid,))
            counts["yaml_imported"] = any_yaml

    return counts
