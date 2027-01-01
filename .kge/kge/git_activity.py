"""Local observations from registered Git checkouts, independent of KGE notes."""

from contextlib import closing
from hashlib import sha256
import json
import os
import re
import subprocess
import time

from . import capture, memory_text, packer

HISTORY = 200
MAX_FILES = 32
_ERRORS = (OSError, ValueError, subprocess.SubprocessError)
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def enabled():
    from . import project_sessions
    return project_sessions.enabled() and os.getenv("KGE_GIT_ACTIVITY", "1").lower() not in ("0", "false", "off")


def _git(root, *args):
    # No index refresh, external diff helpers, submodule traversal or lazy fetch.
    command = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args]
    return subprocess.run(command, cwd=root, capture_output=True, check=True, timeout=15,
                          env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
                          ).stdout.decode("utf-8", "replace")


def _safe(value, limit=160):
    if len(value) > 2048 or not memory_text.short(value):
        return ""
    for part in re.split(r"[/\\\s]+", value):
        part = part.strip("()[]{}<>,:;'\"`")
        if part.lower().startswith((".env", ".kge")) or capture.is_sensitive_file(part):
            return ""
    text, redactions = capture.scrub_text(value, limit)
    return "" if redactions else packer.safe_field(text)


def _status(root):
    raw = _git(root, "status", "--porcelain=v2", "--branch", "--no-ahead-behind", "-z",
               "--no-renames", "--ignore-submodules=all", "--untracked-files=all",
               "--", ".", ":(exclude).kge", ":(exclude,glob)**/.env*")
    head, branch, changes = "", "", []
    for row in raw.split("\0"):
        if row.startswith("# branch.oid "):
            head = row[13:]
        elif row.startswith("# branch.head "):
            branch = _safe(row[14:], 128)
        elif row.startswith(("1 ", "u ", "? ")):
            kind = row[0]
            name = _safe(row.split(" ", {"1": 8, "u": 10, "?": 1}[kind])[-1], 512)
            if name:
                changes.append(("??" if kind == "?" else row[2:4]) + " " + name)
    if head != "(initial)" and not _OID.fullmatch(head):
        raise ValueError("Missing Git HEAD")
    return head, branch, sorted(changes)


def _commits(root, missing):
    # Bound argv on Windows and avoid re-reading subjects or paths for known commits.
    for start in range(0, len(missing), 64):
        batch = missing[start:start + 64]
        data = _git(root, "log", "--no-walk=unsorted", "--no-ext-diff", "--no-textconv",
                    "--no-renames", "--no-notes", "--no-show-signature", "--name-only", "-z",
                    "--format=%x00%H%x20%ct%x20%s", *batch, "--")
        for record in data.split("\0\0"):
            fields = record.lstrip("\0").split("\0")
            if not fields[0]:
                continue
            oid, timestamp, subject = fields[0].split(" ", 2)
            if oid not in batch:
                raise ValueError("Unexpected commit")
            files = [name for path in fields[1:] if (name := _safe(path.lstrip("\n"), 512))]
            yield "git:" + oid, int(timestamp), _safe(subject) or "Commit " + oid[:12], files


def _schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS trees(
            id TEXT PRIMARY KEY, name TEXT, branch TEXT, head TEXT, dirty TEXT);
        CREATE TABLE IF NOT EXISTS facts(
            ref TEXT PRIMARY KEY, updated INTEGER, summary TEXT, files TEXT, file_count INTEGER);
        CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(text);
        CREATE TABLE IF NOT EXISTS origins(
            ref TEXT, tree TEXT, branch TEXT, name TEXT, seen INTEGER,
            PRIMARY KEY(ref,tree,branch,name));
        CREATE INDEX IF NOT EXISTS by_dirty ON trees(dirty);
        CREATE INDEX IF NOT EXISTS by_time ON facts(updated DESC,ref);
    """)


def _record(db, ref, updated, summary, files):
    cursor = db.execute("INSERT OR IGNORE INTO facts VALUES (?,?,?,?,?)",
                        (ref, updated, summary, json.dumps(files[:MAX_FILES]), len(files)))
    if cursor.rowcount:
        db.execute("INSERT INTO terms(rowid,text) VALUES (?,?)",
                   (cursor.lastrowid, " ".join([ref, summary, *files[:MAX_FILES]])))
    return cursor.rowcount


def _scan(db, root, local, previous, histories, now, report):
    tree = sha256(os.fsencode(local)).hexdigest()
    name = _safe(root.name, 80)
    head, branch, files = _status(root)
    dirty = "changes:" + sha256(json.dumps([head, files]).encode()).hexdigest() if files else ""
    state = (name, branch, head, dirty)
    old = previous.get(tree)
    refs = []
    commits = []
    if head != "(initial)" and (not old or old[:3] != state[:3]):
        if head not in histories:
            ids = _git(root, "rev-list", f"--max-count={HISTORY}", head, "--").splitlines()
            if not ids or not all(_OID.fullmatch(oid) for oid in ids):
                raise ValueError("Invalid Git history")
            histories[head] = ids
        ids = histories[head]
        refs = ["git:" + oid for oid in ids]
        known = {r[0] for r in db.execute("SELECT ref FROM facts WHERE ref IN (" +
                                         ",".join("?" for _ in refs) + ")", refs)}
        commits = list(_commits(root, [oid for oid in ids if "git:" + oid not in known]))
        if known | {c[0] for c in commits} != set(refs):
            raise ValueError("Incomplete Git history")
    if old != state:
        with db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT name,branch,head,dirty FROM trees WHERE id=?", (tree,)).fetchone()
            if current != old:
                raise ValueError("Concurrent collection")
            added = sum(_record(db, *commit) for commit in commits)
            snapshots = 0
            if dirty:
                refs.append(dirty)
                summary = f"{len(files)} changed {'path' if len(files) == 1 else 'paths'} — " + ", ".join(files[:3])
                snapshots = _record(db, dirty, now, summary[:200], files)
            for ref in refs:
                cursor = db.execute("INSERT OR IGNORE INTO origins VALUES (?,?,?,?,?)",
                                    (ref, tree, branch, name, now))
                if cursor.rowcount:
                    db.execute("UPDATE terms SET text=text || ? WHERE rowid=(SELECT rowid FROM facts WHERE ref=?)",
                               (" " + branch + " " + name, ref))
            db.execute("INSERT OR REPLACE INTO trees VALUES (?,?,?,?,?)", (tree, *state))
        report["commits_added"] += added
        report["snapshots_added"] += snapshots
        report["changed"] += 1
    report["worktrees"].append(dict(worktree=name, branch=branch, head=head, pending_paths=len(files),
                                    ref=dirty or ("git:" + head if head != "(initial)" else "")))


def collect(path, candidates, registered):
    from .project_sessions import _connect
    report = dict(enabled=True, registered=registered, scanned=0, without_memory=0,
                  commits_added=0, snapshots_added=0, changed=0, worktrees=[])
    now = int(time.time())
    with closing(_connect(path, True)) as db:
        _schema(db)
        previous = {r[0]: r[1:] for r in db.execute("SELECT * FROM trees")}
        histories = {}
        for root, local in candidates:
            try:
                _scan(db, root, local, previous, histories, now, report)
            except _ERRORS:
                continue
            report["scanned"] += 1
            report["without_memory"] += int(not (root / ".kge").is_dir())
        report["skipped"] = registered - report["scanned"]
        if not report["skipped"]:
            # Retain historical facts, but retire pending status for removed checkouts.
            removed = set(previous) - {sha256(os.fsencode(local)).hexdigest() for _, local in candidates}
            with db:
                for tree in removed:
                    db.execute("DELETE FROM trees WHERE id=? AND head=? AND dirty=?",
                               (tree, *previous[tree][2:]))
    return report


def query(path, match, ref, limit, offset):
    from .project_sessions import _connect
    if not enabled() or not path.is_file():
        return []
    sql = "SELECT f.*, EXISTS(SELECT 1 FROM trees WHERE dirty=f.ref) AS pending FROM facts f"
    conditions, args = [], []
    if match:
        sql += " JOIN terms ON terms.rowid=f.rowid"
        conditions.append("terms MATCH ?")
        args.append(match)
    if ref:
        conditions.append("f.ref=?")
        args.append(ref)
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    order = "rank," if match else ""
    # Completed or removed snapshots are searchable, but should never crowd out a live handoff.
    sql += " ORDER BY " + order + "pending DESC,(f.ref LIKE 'git:%') DESC,updated DESC,f.ref LIMIT ? OFFSET ?"
    results = []
    with closing(_connect(path)) as db:
        db.execute("BEGIN")
        for key, updated, summary, files, count, pending in db.execute(sql, (*args, limit, offset)):
            locations = db.execute("""SELECT o.name,o.branch FROM origins o LEFT JOIN trees t
                ON t.id=o.tree AND t.branch=o.branch AND t.dirty=o.ref WHERE o.ref=?
                ORDER BY t.id IS NOT NULL DESC,o.seen DESC,o.name,o.branch""", (key,)).fetchall()
            if not locations:
                continue
            name, branch = locations[0]
            commit = key.startswith("git:")
            item = dict(source="git", kind="commit" if commit else "working_tree", ref=key,
                        branch=branch, worktree=name, updated_at=updated, summary=summary,
                        status="committed" if commit else ("pending" if pending else "historical"),
                        files=json.loads(files), file_count=count,
                        next_action="Recheck Git status before continuing" if pending else "")
            if ref:
                item["origins"] = [dict(worktree=n, branch=b) for n, b in locations]
            results.append(item)
    return results
