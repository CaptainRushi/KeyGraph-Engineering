"""Output checks and transactional turn checkpoints."""

import hashlib
import math
import os
import re
import stat
import subprocess
import time

from . import db, graph

MAX_RETRIES = 3
DECAY = 0.04
WORKTREE_TIMEOUT = 3
HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@(?: |$)")
DIFF_METADATA = (
    "index ", "old mode ", "new mode ", "new file mode ", "deleted file mode ",
    "similarity index ", "dissimilarity index ", "rename from ", "rename to ",
    "copy from ", "copy to ",
)


def worktree_fingerprint(root):
    """Hash tracked and nonignored files without recording their contents."""
    deadline = time.monotonic() + WORKTREE_TIMEOUT
    try:
        listing = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root, capture_output=True, check=True, timeout=WORKTREE_TIMEOUT,
        ).stdout
        digest = hashlib.sha256()
        for name in sorted(set(listing.split(b"\0"))):
            if not name or name == b".kge/memory.sqlite" or name.startswith(b".kge/memory.sqlite-"):
                continue
            if time.monotonic() >= deadline:
                return None
            path = root / os.fsdecode(name)
            digest.update(name + b"\0")
            if not path.parent.resolve().is_relative_to(root):
                return None
            try:
                mode = path.lstat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                digest.update(b"missing\0")
                continue
            digest.update(f"{mode}\0".encode())
            if stat.S_ISLNK(mode):
                digest.update(hashlib.sha256(os.fsencode(os.readlink(path))).digest())
            elif stat.S_ISREG(mode):
                content = hashlib.sha256()
                flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
                flags |= getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(path, flags), "rb") as source:
                    before = os.fstat(source.fileno())
                    if not stat.S_ISREG(before.st_mode):
                        return None
                    while chunk := source.read(64 * 1024):
                        if time.monotonic() >= deadline:
                            return None
                        content.update(chunk)
                    after = path.lstat()
                    if (before.st_ino, before.st_size, before.st_ctime_ns, before.st_mtime_ns) != (
                        after.st_ino, after.st_size, after.st_ctime_ns, after.st_mtime_ns
                    ):
                        return None
                digest.update(content.digest())
        return digest.hexdigest()
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None


def diff_status(text):
    """Return whether a unified diff exists and whether it fills the response."""
    lines = text.strip("\n").splitlines()
    found = False
    clean = True
    in_header = False
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("diff --git "):
            in_header = True
            index += 1
            continue
        if in_header and line.startswith(DIFF_METADATA):
            index += 1
            continue
        in_header = False
        if not (line.startswith("--- ") and index + 1 < len(lines)
                and lines[index + 1].startswith("+++ ")):
            clean = False
            index += 1
            continue
        index += 2
        valid_hunk = False
        while index < len(lines) and (header := HUNK.match(lines[index])):
            index += 1
            old, new = (int(count) if count is not None else 1 for count in header.groups())
            changed = False
            while index < len(lines) and (old or new):
                prefix = lines[index][:1]
                if lines[index] == r"\ No newline at end of file":
                    index += 1
                    continue
                if prefix not in (" ", "-", "+"):
                    break
                index += 1
                old -= prefix != "+"
                new -= prefix != "-"
                changed |= prefix != " "
                if old < 0 or new < 0:
                    break
            if old or new:
                clean = False
                break
            if index < len(lines) and lines[index] == r"\ No newline at end of file":
                index += 1
            valid_hunk = valid_hunk or changed
        clean = clean and valid_hunk
        found = found or valid_hunk
    return found, clean


def verify(directives, answer, evidence):
    errors = []
    if "@diff_only" in directives:
        found, clean = diff_status(answer)
        if not found:
            errors.append("@diff_only requires a unified diff with valid headers and a changed hunk.")
        elif "@no_prose" in directives and not clean:
            errors.append("@no_prose requires the unified diff alone, without prose or fences.")
    elif "@no_prose" in directives and (len(answer.strip().splitlines()) > 6 or len(answer.strip()) > 480):
        errors.append("@no_prose requires at most 6 lines and 480 characters.")
    if "@strict_ts" in directives and evidence.get("typecheck") != "passed":
        errors.append("@strict_ts requires a successful TypeScript typecheck after the last edit.")
    if "@keep_tests" in directives and evidence.get("tests") != "passed":
        errors.append("@keep_tests requires passing tests after the last edit.")
    if "@keep_tests" in directives and evidence.get("deleted_test"):
        errors.append("@keep_tests requires preserving test files. Restore the deleted test.")
    return errors


def decay(cx, touched):
    turn = db.get_meta(cx, "turn", 0) + 1
    db.set_meta(cx, "turn", turn)
    cx.executemany("UPDATE nodes SET last_hit_turn=? WHERE slug=?",
                   ((turn, slug) for slug in dict.fromkeys(touched)))
    cx.execute("UPDATE nodes SET score=score*? WHERE last_hit_turn<?", (math.exp(-DECAY), turn))
    # Active low-score bridge nodes can be refreshed by a new explicit pin.
    cx.execute("DELETE FROM nodes WHERE score < 0.4")
    db.rebalance(cx)
    return turn


def save_session(cx, session_id, anchors, delta):
    cx.execute("""
        INSERT INTO sessions VALUES (?,?,?,1,?)
        ON CONFLICT(session_id) DO UPDATE SET anchors=excluded.anchors,delta=excluded.delta,
            turn_count=sessions.turn_count+1, created_at=excluded.created_at
    """, (session_id, " ".join(dict.fromkeys(anchors)), db.clean_text(delta, 240), time.time()))


def checkpoint(cx, root, session_id, state, errors):
    keys = state["keywords"]
    evidence = state["evidence"]
    touched = []
    notes = []
    status = [f"{name} {evidence[name]}" for name in ("tests", "typecheck") if name in evidence]
    for path in list(state["edits"])[:3]:
        digest = graph.blob_hash(root, path, time.monotonic() + graph.LOOKUP_SECONDS)
        if not digest:
            continue
        suffix = hashlib.sha256(path.encode()).hexdigest()[:8]
        name = re.sub(r"[^a-z0-9]+", "-", path.casefold()).strip("-")[:75].rstrip("-") or "path"
        slug = f"file:{name}-{suffix}"
        rows = cx.execute("""
            SELECT * FROM nodes WHERE where_ref=? OR where_ref GLOB ? ORDER BY score DESC,slug
        """, (path, path.replace("[", "[[]").replace("*", "[*]").replace("?", "[?]") + ":[0-9]*"))
        existing = next(iter(rows), None)
        generated = existing and existing["slug"] == slug and existing["ok_note"].startswith("Edited ")
        # Handwritten decisions keep their original anchor until a pin revalidates them.
        if existing and not generated:
            touched.append(existing["slug"])
            continue
        note = "Edited " + path
        if status:
            note += " (" + ", ".join(status) + ")"
        db.upsert_node(cx, slug, where_ref=path, git_hash=digest, ok_note=note,
                       parent=existing["parent"] if generated else None,
                       out_tokens=existing["out_tokens"] if generated else (),
                       fail_note="; ".join(errors), score=0.70)
        touched.append(slug)
        notes.append(slug)
    for slug in keys:
        row = cx.execute("SELECT slug FROM nodes WHERE slug=?", (slug,)).fetchone()
        if row:
            touched.append(slug)
    anchors = tuple(dict.fromkeys([*keys, *touched]))[:8]
    decay(cx, touched)
    changes = f"{len(state['edits'])} edited file(s)" if state["edits"] else "no tracked edits"
    result = "contract exhausted" if errors else "turn complete"
    delta = " | ".join([result, changes, *status, *(f"#{slug}" for slug in anchors)])
    save_session(cx, session_id, anchors, delta)
    return notes


def latest_delta(cx, session_id):
    row = cx.execute("""
        SELECT delta FROM sessions ORDER BY (session_id=?) DESC,created_at DESC,session_id LIMIT 1
    """, (session_id,)).fetchone()
    return row["delta"] if row else ""
