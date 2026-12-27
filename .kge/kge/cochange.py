"""Bounded temporal file coupling from Git commits."""

from itertools import combinations
import os
from pathlib import PurePosixPath

from . import db

COMMIT_LIMIT = 200
EDGE_LIMIT = 4000
TEMPORAL_DECAY = 0.98


def git(root, *args):
    import subprocess

    return subprocess.run(["git", *args], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          check=True, timeout=5).stdout


def file_group(path):
    filename = PurePosixPath(path)
    if filename.name == "conftest.py":
        return "fixtures"
    if any(part in ("test", "tests", "__tests__") for part in filename.parts[:-1]) or filename.name.startswith("test_") or (
        ".test." in filename.name or ".spec." in filename.name
    ):
        return "tests"
    return {".yml": "yaml", ".yaml": "yaml", ".md": "docs", ".rst": "docs"}.get(
        filename.suffix.lower(), filename.suffix.lower()
    )


def commits(payload):
    for block in payload.split(b"\0\x1e"):
        block = block.lstrip(b"\x1e\n")
        if not block:
            continue
        fields = block.split(b"\0")
        revision = fields[0].decode("ascii")
        if len(revision) not in (40, 64) or any(c not in "0123456789abcdef" for c in revision):
            raise ValueError("Unexpected git log revision")
        paths = {}
        for index, raw in enumerate(fields[1:]):
            if index == 0 and raw.startswith(b"\n"):
                raw = raw[1:]
            if not raw:
                continue
            try:
                path = db.path_ref(os.fsdecode(raw))
            except ValueError:
                continue
            paths[path] = file_group(path)
            if len(paths) == 32:
                break
        yield revision, paths


def sync(cx, root):
    import subprocess

    scope = db.branch(root)
    head = git(root, "rev-parse", "HEAD").decode().strip()
    key = "cochange:" + scope
    initial = db.get_meta(cx, key, {})
    if initial.get("head") == head:
        return {"commits": 0, "head": head}
    previous = initial.get("head")
    start = head
    if previous:
        try:
            git(root, "merge-base", "--is-ancestor", previous, head)
            start = f"{previous}..{head}"
        except subprocess.CalledProcessError:
            pass
    # --reverse applies after --max-count. Replay a bounded recent window in chronological order.
    history = list(commits(git(root, "log", "--reverse", f"--max-count={COMMIT_LIMIT}",
                               "--format=%x1e%H", "--name-only", "-z", "--no-renames", start, "--")))
    with db.write(cx):
        if db.get_meta(cx, key, {}) != initial:
            return {"commits": 0, "head": head}
        tick = initial.get("tick", 0) if previous and start != head else 0
        if previous and start == head:
            cx.execute("DELETE FROM cochanges WHERE scope=?", (scope,))
        for _, paths in history:
            tick += 1
            ids = {}
            for left, right in combinations(paths, 2):
                if paths[left] == paths[right]:
                    continue
                for path in (left, right):
                    if path not in ids:
                        cx.execute("INSERT OR IGNORE INTO files(path) VALUES (?)", (path,))
                        ids[path] = cx.execute("SELECT id FROM files WHERE path=?", (path,)).fetchone()[0]
                src, dst = sorted((ids[left], ids[right]))
                pair = (scope, src, dst)
                row = cx.execute("SELECT weight,seen FROM cochanges WHERE scope=? AND src=? AND dst=?",
                                 pair).fetchone()
                weight = 1 + row["weight"] * TEMPORAL_DECAY ** (tick - row["seen"]) if row else 1
                cx.execute("INSERT OR REPLACE INTO cochanges VALUES (?,?,?,?,?)", (*pair, weight, tick))
        db.set_meta(cx, key, {"head": head, "tick": tick})
        cx.execute("""
            DELETE FROM cochanges WHERE scope=? AND (src,dst) IN (
                SELECT src,dst FROM cochanges WHERE scope=? ORDER BY seen DESC,weight DESC,src,dst LIMIT -1 OFFSET ?
            )
        """, (scope, scope, EDGE_LIMIT))
        cx.execute("DELETE FROM files WHERE id NOT IN (SELECT src FROM cochanges UNION SELECT dst FROM cochanges)")
    return {"commits": len(history), "head": head}


def nearby(cx, scope, path):
    file = cx.execute("SELECT id FROM files WHERE path=?", (path,)).fetchone()
    if not file:
        return ()
    tick = db.get_meta(cx, "cochange:" + scope, {}).get("tick", 0)
    rows = cx.execute("""
        SELECT f.path,e.weight,e.seen FROM cochanges e JOIN files f ON f.id=e.dst WHERE e.scope=? AND e.src=?
        UNION ALL SELECT f.path,e.weight,e.seen FROM cochanges e JOIN files f ON f.id=e.src
        WHERE e.scope=? AND e.dst=?
    """, (scope, file[0], scope, file[0]))
    return tuple(row["path"] for row in sorted(
        rows, key=lambda row: (-row["weight"] * TEMPORAL_DECAY ** (tick - row["seen"]), row["path"])
    )[:3])
