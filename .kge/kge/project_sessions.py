"""Project-local, derived handoffs. Never attach or migrate a sibling's database."""

from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import uuid

from . import capture, git_activity, packer, project

PRIVATE = {"private", "worktree-only"}
_ERRORS = (TypeError, KeyError, AttributeError, OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError, ImportError)
_RESUME = re.compile(r"\b(resume|continue|handoff|previous|unfinished|last session|pick up)\b", re.I)


def enabled():
    return os.getenv("KGE_SHARED_MEMORY", "1").lower() not in ("0", "false", "off")


def _git_dirs(root):
    if not (root / ".git").exists() or (root / ".git").is_symlink():
        return None
    output = project.git_output(root, "rev-parse", "--absolute-git-dir", "--git-common-dir", "--show-toplevel")
    local, common, top = output.splitlines()
    if Path(top).resolve() != root:
        return None
    return Path(local).resolve(), (root / common).resolve()


def same_project(root, candidate):
    registered = project.git_output(root, "worktree", "list", "--porcelain", "-z")
    paths = {Path(x[9:]).resolve() for x in registered.split("\0") if x.startswith("worktree ")}
    if root not in paths or candidate not in paths:
        return False
    a, b = _git_dirs(root), _git_dirs(candidate)
    return bool(a and b and a[1] == b[1])


def _clean(text, limit=240):
    cleaned, count = capture.scrub_text(text, limit)
    return "" if count else packer.safe_field(cleaned)[:limit]


def _rows(root):
    from . import yaml_store

    directory = root / ".kge"
    hot, cold = yaml_store.Store(directory, root=root).load_pair()
    notes = cold["keywords"] | hot["keywords"]
    hidden = {key for key, node in notes.items() if PRIVATE.intersection(node.get("labels", ()))}
    blocked = {sid for key in hidden for sid in notes[key].get("sessions", ())}
    history = cold["sessions"] | hot["sessions"]
    records, tasks, decisions = {}, {}, {}
    path = directory / "memory.sqlite"
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "session_records" in tables:
                for row in db.execute("""SELECT session_id,branch,agent,status,updated_at,labels,keywords,
                                        summary,goal,next_action FROM session_records"""):
                    records[row["session_id"]] = dict(row)
            if "memory_revisions" in tables:
                for row in db.execute("""SELECT session_id,keyword,new_json FROM memory_revisions
                                         WHERE session_id IS NOT NULL AND store='yaml' ORDER BY id DESC"""):
                    node = json.loads(row["new_json"] or "null")
                    if row["keyword"] in hidden or (isinstance(node, dict) and PRIVATE.intersection(node.get("labels", ()))):
                        blocked.add(row["session_id"])
                    elif isinstance(node, dict) and (node.get("ok") or node.get("fail")):
                        facts = decisions.setdefault(row["session_id"], {})
                        key = _clean(row["keyword"], 80)
                        if key and key not in facts and len(facts) < 8:
                            facts[key] = {f: _clean(node[f], 160) for f in ("ok", "fail") if node.get(f)}
            if "work_checkpoints" in tables:
                for row in db.execute("""SELECT session_id,task,state,revision FROM work_checkpoints
                                         WHERE status='open' ORDER BY updated DESC"""):
                    state = json.loads(row["state"])
                    tasks.setdefault(row["session_id"], []).append({
                        "task": _clean(row["task"], 96), "revision": row["revision"],
                        "goal": _clean(state.get("goal")), "next": _clean(state.get("next_step")),
                        "progress": [_clean(p, 120) for p in state.get("progress", [])[:3]],
                        "blockers": [_clean(p, 120) for p in state.get("blockers", [])[:3]],
                    })
            if "sessions" in tables:
                for sid, anchors, delta, ts in db.execute("SELECT session_id,anchors,delta,created_at FROM sessions"):
                    records.setdefault(sid, dict(summary=delta, updated_at=ts, keywords=json.dumps(anchors.split())))
    for sid, item in history.items():
        record = records.setdefault(sid, {})
        if not record.get("summary"):
            record["summary"] = item.get("delta", "")
        if not record.get("updated_at"):
            try:
                record["updated_at"] = datetime.fromisoformat(str(item.get("ts", "")).replace("Z", "+00:00")).timestamp()
            except ValueError:
                record["updated_at"] = 0
    for sid, row in records.items():
        keys = set(json.loads(row.get("keywords", "[]"))) | set(history.get(sid, {}).get("kws", ()))
        if (sid in blocked or PRIVATE.intersection(json.loads(row.get("labels", "[]"))) or
                hidden.intersection(keys) or not sid or _clean(sid, 128) != sid):
            continue
        summary = _clean(row.get("summary") or row.get("goal"))
        pending = tasks.get(sid, [])
        if not summary and pending:
            summary = pending[0]["goal"]
        if not summary and not pending and not keys and not row.get("next_action"):
            continue  # Never derive summaries from raw events or user prompts.
        yield {
            "session_id": sid, "worktree": _clean(root.name, 80), "branch": _clean(row.get("branch"), 128),
            "agent": _clean(row.get("agent"), 64) or "unknown", "status": row.get("status", "completed"),
            "updated_at": row.get("updated_at", 0), "summary": summary,
            "keywords": [_clean(k, 80) for k in sorted(keys)[:32]],
            "next_action": pending[0]["next"] if pending else _clean(row.get("next_action")),
            "open_tasks": pending, "decisions": decisions.get(sid, {}),
        }


def _linked(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _origin(local):
    # A newly-created worktree may reuse a deleted checkout's path and session IDs.
    marker = local / "kge-origin"
    if _linked(marker):
        raise ValueError("Linked KGE origin")
    if not marker.exists():
        with marker.open("x", encoding="ascii") as stream:
            stream.write(uuid.uuid4().hex)
    return uuid.UUID(hex=marker.read_text(encoding="ascii")).hex


def _connect(path, write=False):
    for suffix in ("", "-journal", "-wal", "-shm"):
        if _linked(Path(str(path) + suffix)):
            raise ValueError("Linked project session index")
    if _linked(path.parent):
        raise ValueError("Linked project session directory")
    if write:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if not path.exists():
            path.touch(mode=0o600, exist_ok=True)
    db = sqlite3.connect(path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True)
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def _deletion_key(ref):
    return sha256(ref.encode("utf-8")).hexdigest()


def _sync(root, local, path, deleted=None):
    directory = root / ".kge"
    if not directory.is_dir() or _linked(directory):
        return None
    for name in ("memory.sqlite", "memory.sqlite-wal", "memory.sqlite-shm", "memory.yaml", "archive.yaml"):
        if _linked(directory / name):
            raise ValueError("Linked KGE memory")
    with closing(_connect(path, True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS handoffs USING fts5(
                      origin UNINDEXED, ref UNINDEXED, updated UNINDEXED, data UNINDEXED, terms)""")
        db.execute("CREATE TABLE IF NOT EXISTS deleted(ref TEXT PRIMARY KEY)")
        origin = _origin(local)
        if deleted:
            db.execute("INSERT OR IGNORE INTO deleted VALUES (?)", (_deletion_key(origin + ":" + deleted),))
        removed = {r[0] for r in db.execute("SELECT ref FROM deleted")}
        current = {r[0]: r[1] for r in db.execute("SELECT ref,data FROM handoffs WHERE origin=?", (origin,))}
        for row in _rows(root):
            ref = origin + ":" + row["session_id"]
            if removed and _deletion_key(ref) in removed:
                continue
            row["ref"] = ref
            data = json.dumps(row, ensure_ascii=False)
            old = current.pop(ref, None)
            if data == old:
                continue
            if old:
                db.execute("DELETE FROM handoffs WHERE ref=?", (ref,))
            terms = " ".join([row["branch"], row["worktree"], row["summary"], row["next_action"],
                              *row["keywords"], *(v for fact in row["decisions"].values() for v in fact.values()),
                              *(" ".join([t["task"], t["goal"], t["next"], *t["progress"], *t["blockers"]])
                                for t in row["open_tasks"])])
            db.execute("INSERT INTO handoffs VALUES (?,?,?,?,?)", (origin, ref, row["updated_at"], data, terms))
        db.executemany("DELETE FROM handoffs WHERE ref=?", [(ref,) for ref in current])
        return origin


def publish(root, *, deleted=None):
    """Best effort after local commit. A failed cache update never rolls back a save."""
    if not enabled():
        return
    try:
        root = Path(root).resolve()
        dirs = _git_dirs(root)
        if dirs:
            _sync(root, dirs[0], dirs[1] / "kge" / "sessions.sqlite", deleted)
    except _ERRORS as error:
        print(f"KGE: project handoff sync unavailable ({type(error).__name__})", file=sys.stderr)


class Index:
    def __init__(self, root, *, git_only=False, cached=False):
        self.activity = {"enabled": False}
        root = Path(root).resolve()
        self.path = self.origin = None
        self.skipped = 0
        if not enabled() or (git_only and not git_activity.enabled()):
            return
        try:
            dirs = _git_dirs(root)
            if not dirs:
                return
            self.path = dirs[1] / "kge" / "sessions.sqlite"
            if cached:
                self.activity = {"enabled": git_activity.enabled(), "cached": True,
                                 "available": self.path.with_name("activity.sqlite").is_file()}
                marker = dirs[0] / "kge-origin"
                if marker.is_file():
                    self.origin = _origin(dirs[0])
                if self.path.is_file():
                    return
                # Backfill older notes once. Never run Git status/log on a read.
            listing = project.git_output(root, "worktree", "list", "--porcelain", "-z")
            candidates = []
            registered = 0
            for block in listing.split("\0\0"):
                fields = block.split("\0")
                if not fields[0].startswith("worktree ") or "bare" in fields:
                    continue
                registered += 1
                try:
                    candidate = Path(fields[0][9:]).resolve()
                    if cached and not (candidate / ".kge").is_dir():
                        continue
                    peer = dirs if candidate == root else _git_dirs(candidate)
                    if not peer or peer[1] != dirs[1]:
                        self.skipped += 1
                        continue
                    candidates.append((candidate, peer[0]))
                    if not git_only:
                        origin = _sync(candidate, peer[0], self.path)
                        if candidate == root:
                            self.origin = origin
                except _ERRORS:
                    self.skipped += 1
            if not cached and git_activity.enabled():
                self.activity = git_activity.collect(self.path.with_name("activity.sqlite"), candidates, registered)
        except _ERRORS:
            self.skipped += 1
            self.activity = {"enabled": False, "warning": "Project indexing unavailable"}

    def listing(self, query="", ref="", limit=10, offset=0, full=False):
        """Keep list responses small. An exact reference always expands the record."""
        if type(full) is not bool:
            raise ValueError("Expected a boolean full flag")
        result = self.query(query, ref, limit, offset)
        if full or ref:
            return result
        for key in ("sessions", "observations"):
            rows = []
            for item in result[key]:
                fields = ("ref", "branch", "status", "agent", "session_id", "file_count")
                row = {k: item[k] for k in fields if k in item}
                if not row["branch"]:
                    row["worktree"] = item["worktree"]
                task = next(iter(item.get("open_tasks", ())), {})
                if task:
                    row["task"] = task["task"]
                row["summary"] = (task.get("goal") or item["summary"])[:100]
                if item["next_action"]:
                    row["next_action"] = item["next_action"][:80]
                if "verify_decisions" in item:
                    row["verify_decisions"] = item["verify_decisions"]
                rows.append(row)
            result[key] = rows
        return result

    def query(self, query="", ref="", limit=10, offset=0, *, remote=False, prefer_open=False, task=None):
        if not isinstance(query, str) or not isinstance(ref, str) or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Expected text query/ref and limit between 1 and 100")
        if type(offset) is not int or offset < 0:
            raise ValueError("Expected nonnegative offset")
        result = {"sessions": [], "observations": [], "skipped_worktrees": self.skipped,
                  "enabled": bool(self.path and enabled())}
        if not result["enabled"]:
            return result
        conditions, params = [], []
        if remote and self.origin:
            conditions.append("origin != ?")
            params.append(self.origin)
        if ref:
            conditions.append("ref=?")
            params.append(ref)
        if task is not None:
            conditions.append("""EXISTS (SELECT 1 FROM json_each(handoffs.data, '$.open_tasks')
                               WHERE json_extract(value, '$.task')=?)""")
            params.append(task)
        order = "updated DESC,ref"
        if prefer_open:
            order = "(json_array_length(data, '$.open_tasks') > 0) DESC," + order
        match = ""
        if query:
            tokens = list(dict.fromkeys(re.findall(r"[^\W_]{3,}", query[:2048].lower())))
            tokens = [s for s in tokens if s not in {"the","this","for","and","with","from","what","how","can","please"}]
            if not tokens:
                return result
            conditions.append("handoffs MATCH ?")
            match = " OR ".join('"' + word + '"' for word in tokens[:24])
            params.append(match)
            order = "rank," + order
        if task is None and self.activity["enabled"] and (not ref or ref.startswith(("git:", "changes:"))):
            try:
                result["observations"] = git_activity.query(self.path.with_name("activity.sqlite"),
                                                            match, ref, limit, offset)
            except _ERRORS:
                result["warning"] = "Git observations unavailable"
        if not self.path.is_file() or ref.startswith(("git:", "changes:")):
            return result
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        with closing(_connect(self.path)) as db:
            rows = db.execute("SELECT data FROM handoffs" + where + " ORDER BY " + order + " LIMIT ? OFFSET ?",
                              (*params, limit, offset))
            result["sessions"] = [json.loads(r[0]) for r in rows]
        variants = {}
        for item in result["sessions"]:
            item["source"] = "agent"
            for keyword, note in item["decisions"].items():
                variants.setdefault(keyword, set()).add(tuple(sorted(note.items())))
        for item in result["sessions"]:
            differing = [k for k in item["decisions"] if len(variants[k]) > 1]
            if differing:
                item["verify_decisions"] = differing
        return result

    def recall(self, prompt):
        if not self.path or not enabled() or not isinstance(prompt, str):
            return []
        try:
            resume = bool(_RESUME.search(prompt))
            topic = _RESUME.sub(" ", prompt).strip()
            hits = self.query(topic, limit=2, remote=not resume, prefer_open=resume)
            if resume and topic and not (hits["sessions"] or hits["observations"]):
                hits = self.query(limit=2, prefer_open=True)
            observations = hits["observations"]
            if resume and not topic:
                observations = [row for row in observations if row["status"] != "historical"]
            return (hits["sessions"] + observations)[:2]
        except _ERRORS:
            return []


def resume(root, max_tokens):
    """Offer another checkout's handoff only when local work is exhausted."""
    from . import work

    if type(max_tokens) is not int or not 1 <= max_tokens <= work.MAX_HANDOFF_TOKENS:
        raise ValueError("Invalid handoff token budget")
    try:
        result = Index(root, cached=True).query(limit=1, remote=True, prefer_open=True)
        recent = result["sessions"] or [r for r in result["observations"] if r["status"] != "historical"]
    except _ERRORS:
        return {"status": "none", "candidates": [], "warning": "Project handoffs unavailable"}
    if not recent:
        return {"status": "none", "candidates": []}
    row = recent[0]
    checkpoint = next(iter(row.get("open_tasks", ())), {})
    pointer = "kge_project_sessions ref=" + row["ref"]
    payload = {"source": row["source"], "status": row["status"], "branch": row["branch"] or row["worktree"],
               "goal": checkpoint.get("goal") or row["summary"], "next_action": row["next_action"], "expand": pointer,
               "warning": "Historical handoff. Recheck files and tests in this worktree."}
    text, truncated, _ = work._fit_handoff_yaml(payload, max_tokens, pointer)
    return {"status": "project_history", "ref": row["ref"], "handoff_yaml": text, "truncated": truncated}
