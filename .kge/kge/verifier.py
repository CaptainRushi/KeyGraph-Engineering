"""Output checks and transactional turn checkpoints."""

import hashlib
import math
import os
import re
import stat
import time

from . import db, graph

MAX_RETRIES = 3
DECAY = 0.04
FILE_LOG_DECAY = 0.12
WORKTREE_TIMEOUT = 3
HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@(?: |$)")
DIFF_METADATA = (
    "index ", "old mode ", "new mode ", "new file mode ", "deleted file mode ",
    "similarity index ", "dissimilarity index ", "rename from ", "rename to ",
    "copy from ", "copy to ",
)
GIT_ESCAPES = {
    "a": 0x07, "b": 0x08, "f": 0x0C, "n": 0x0A, "r": 0x0D, "t": 0x09, "v": 0x0B,
    "\\": ord("\\"), '"': ord('"'),
}


def _segment_regex(segment):
    out = []
    index = 0
    while index < len(segment):
        char = segment[index]
        if char == "*":
            out.append("[^/]*")
            index += 1
        elif char == "?":
            out.append("[^/]")
            index += 1
        elif char == "[":
            end = index + 1
            if end < len(segment) and segment[end] in ("!", "^"):
                end += 1
            if end < len(segment) and segment[end] == "]":
                end += 1
            while end < len(segment) and segment[end] != "]":
                end += 1
            if end >= len(segment):
                out.append(r"\[")
                index += 1
                continue
            body = segment[index + 1:end]
            negated = body.startswith(("!", "^"))
            if negated:
                body = body[1:]
            body = body.replace("\\", r"\\").replace("/", "")
            if negated:
                out.append(f"[^/{body}]")
            elif body:
                out.append(f"[{body}]")
            else:
                return None
            index = end + 1
        else:
            out.append(re.escape(char))
            index += 1
    return "".join(out)


def match_glob(path, pattern):
    if not pattern:
        return False
    segments = []
    for seg in pattern.split("/"):
        if seg == "**" and segments and segments[-1] == "**":
            continue
        segments.append(seg)
    parts = ["^"]
    for idx, seg in enumerate(segments):
        last = idx == len(segments) - 1
        if seg == "**":
            parts.append(".+" if last else "(?:.*/)?")
        else:
            regex = _segment_regex(seg)
            if regex is None:
                return False
            parts.append(regex)
            if not last:
                parts.append("/")
    parts.append("$")
    try:
        return re.match("".join(parts), path) is not None
    except re.error:
        return False


def worktree_fingerprint(root, *, ignore=(), timeout=WORKTREE_TIMEOUT):
    """Hash tracked and nonignored files without recording their contents."""
    import subprocess

    deadline = time.monotonic() + timeout
    try:
        listing = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root, capture_output=True, check=True, timeout=timeout,
        ).stdout
        digest = hashlib.sha256()
        for name in sorted(set(listing.split(b"\0"))):
            if not name:
                continue
            if name == b".kge/backups" or name.startswith((b".kge/backups/", b".kge/.restore-staging-")):
                continue
            if name.startswith(b".kge/") and name.count(b"/") == 1 and (
                os.fsdecode(name[5:]) in db.KGE_INTERNAL
                or name[5:].startswith((b"memory.sqlite", b".memory.yaml.", b".archive.yaml."))
            ):
                continue
            if time.monotonic() >= deadline:
                return None
            filename = os.fsdecode(name)
            if any(match_glob(filename, pattern) for pattern in ignore):
                continue
            path = root / filename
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


STALE_CHECK_WARNING = "worktree changed since last passing check; inspect dependencies and rerun checks"


def stale_check_info(cx, root, *, task=None, scope=None, snapshot=None, timeout=0.5, passed_only=True):
    """Return dependency-staleness info when recorded check receipts are stale against live worktree."""
    empty = {"check_stale": False, "warning": "", "receipt_id": "", "label": ""}
    if cx is None:
        return empty
    try:
        if not cx.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='check_receipts'"
        ).fetchone():
            return empty
        resolved_scope = db.work_scope(root) if scope is None else scope
        params = [resolved_scope]
        clauses = ["scope=?", "snapshot<>''"]
        if task is not None:
            clauses.append("task=?")
            params.append(task)
        if passed_only:
            clauses.append("result='passed'")
        rows = cx.execute(
            f"SELECT invocation, label, result, snapshot FROM check_receipts "
            f"WHERE {' AND '.join(clauses)} ORDER BY finished DESC, invocation LIMIT 6",
            tuple(params),
        ).fetchall()
        if not rows:
            return empty
        live = snapshot if snapshot is not None else worktree_fingerprint(root, timeout=timeout)
        if not live:
            return empty
        for row in rows:
            if row["snapshot"] and row["snapshot"] != live:
                return {
                    "check_stale": True,
                    "warning": STALE_CHECK_WARNING,
                    "receipt_id": row["invocation"][:12],
                    "label": row["label"],
                }
    except Exception:
        return empty
    return empty


def _read_git_token(text, start):
    while start < len(text) and text[start] == " ":
        start += 1
    if start >= len(text):
        return None, start
    if text[start] != '"':
        end = text.find(" ", start)
        return (text[start:] if end == -1 else text[start:end]), (len(text) if end == -1 else end)
    raw = bytearray()
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == '"':
            try:
                return raw.decode("utf-8"), index + 1
            except UnicodeDecodeError:
                return text[start:index + 1], index + 1
        if char == "\\":
            index += 1
            if index >= len(text):
                return text[start:], len(text)
            nxt = text[index]
            if nxt in "01234567" and index + 2 < len(text) and all(c in "01234567" for c in text[index:index + 3]):
                value = int(text[index:index + 3], 8)
                if value > 255:
                    return text[start:], len(text)
                raw.append(value)
                index += 3
            elif nxt in GIT_ESCAPES:
                raw.append(GIT_ESCAPES[nxt])
                index += 1
            else:
                return text[start:], len(text)
        else:
            raw.extend(char.encode("utf-8"))
            index += 1
    return text[start:], len(text)


def _strip_diff_prefix(path, prefix):
    return path[len(prefix):] if path.startswith(prefix) else path


def parse_git_diff_header(line):
    body = line[len("diff --git "):]
    if body.startswith("a/") and " b/" in body:
        split_at = body.find(" b/")
        while split_at != -1:
            left, right = body[2:split_at], body[split_at + 3:]
            if left == right:
                return (left, right)
            split_at = body.find(" b/", split_at + 1)
    first, pos = _read_git_token(body, 0)
    second, end = _read_git_token(body, pos)
    if first is None or second is None or body[end:].strip():
        return ('"' + body,)
    left = first if first.startswith('"') else _strip_diff_prefix(first, "a/")
    right = second if second.startswith('"') else _strip_diff_prefix(second, "b/")
    return (left, right)


def diff_details(text):
    lines = text.strip("\n").splitlines()
    found = False
    clean = True
    in_header = False
    index = 0
    paths = set()
    changed_lines = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("diff --git "):
            paths.update(parse_git_diff_header(line))
            in_header = True
            index += 1
            continue
        if in_header and line.startswith(DIFF_METADATA):
            for prefix in ("rename from ", "rename to ", "copy from ", "copy to "):
                if line.startswith(prefix):
                    value = line[len(prefix):]
                    if value.startswith('"'):
                        value, end = _read_git_token(value, 0)
                        if value is None or line[len(prefix) + end:].strip():
                            value = line[len(prefix):]
                    paths.add(value)
            index += 1
            continue
        in_header = False
        if not (line.startswith("--- ") and index + 1 < len(lines)
                and lines[index + 1].startswith("+++ ")):
            clean = False
            index += 1
            continue
        for header in lines[index:index + 2]:
            path = header[4:].split("\t", 1)[0]
            if path != "/dev/null":
                if path.startswith('"'):
                    decoded, end = _read_git_token(path, 0)
                    path = decoded if decoded is not None and not path[end:] else path
                if not path.startswith('"'):
                    path = path.removeprefix("a/") if header.startswith("--- ") else path.removeprefix("b/")
                paths.add(path)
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
                changed_lines += prefix != " "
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
    return found, clean, paths, changed_lines


def diff_status(text):
    """Return whether a unified diff exists and whether it fills the response."""
    return diff_details(text)[:2]


def file_globs(directives):
    return tuple(token.partition(":")[2] for token in directives if token.startswith("@only_files:"))


def verify(directives, answer, evidence):
    errors = []
    limits = [int(token.partition(":")[2]) for token in directives if token.startswith("@max_diff_lines:")]
    allowed = file_globs(directives)
    if "@diff_only" in directives or limits or allowed:
        found, clean, paths, changed_lines = diff_details(answer)
    if "@diff_only" in directives:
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
    if limits and (not found or not clean):
        errors.append("@max_diff_lines requires a complete unified diff.")
    if limits and changed_lines > min(limits):
        errors.append(f"@max_diff_lines:{min(limits)} allows at most {min(limits)} added or removed lines.")
    if allowed:
        forbidden = evidence.get("outside_files_changed", False)
        for path in sorted(paths | set(evidence.get("changed_files", ()))):
            try:
                valid = not path.startswith('"') and db.path_ref(path) == path
            except ValueError:
                valid = False
            if not valid or not any(match_glob(path, pattern) for pattern in allowed):
                forbidden = True
                break
        if forbidden:
            errors.append("@only_files requires every changed path to match an allowed glob.")
    return errors


def _node_snapshot(row):
    if row is None:
        return None
    ok_note, fail_note = db.notes(row)
    return {
        "slug": row["slug"],
        "parent": row["parent"],
        "tier": row["tier"],
        "score": round(float(row["score"]), 4),
        "where_ref": row["where_ref"],
        "git_hash": row["git_hash"],
        "ok_note": ok_note,
        "fail_note": fail_note,
        "out_tokens": row["out_tokens"],
        "kind": row["kind"],
        "scope": row["scope"],
        "err_sig": row["err_sig"],
        "failures": row["failures"],
    }


def _record_node_revision(cx, keyword, change_type, *, scope="*", previous=None, new=None,
                          reason="", session_id=None):
    recorder = getattr(db, "record_memory_revision", None)
    if recorder is None:
        return
    sid = session_id or None
    if sid:
        ensurer = getattr(db, "ensure_session_row", None)
        if ensurer is not None:
            ensurer(cx, sid, scope=scope or "*")
    try:
        recorder(
            cx, "sqlite", keyword, change_type,
            scope=scope or "*", previous=previous, new=new,
            reason=reason, session_id=sid,
        )
    except Exception:
        # Revision logging must not break legacy unmigrated test databases.
        if not cx.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_revisions'"
        ).fetchone():
            return
        raise


def decay(cx, touched, scope=""):
    turn = db.get_meta(cx, "turn", 0) + 1
    db.set_meta(cx, "turn", turn)
    cx.executemany("UPDATE nodes SET last_hit_turn=? WHERE slug=? AND scope IN ('*',?)",
                   ((turn, slug, scope) for slug in dict.fromkeys(touched)))
    rates = tuple(math.exp(-DECAY / (2 ** level)) for level in range(5))
    cx.execute("""
        UPDATE nodes SET score=CASE kind
            WHEN 'invariant' THEN max(?,score * ?)
            WHEN 'file_log' THEN score * ?
            ELSE score * CASE min(recall_hits,4) WHEN 0 THEN ? WHEN 1 THEN ?
                       WHEN 2 THEN ? WHEN 3 THEN ? ELSE ? END *
                CASE WHEN injected_count>=8 AND helped_count*8<injected_count THEN 0.88 ELSE 1 END
        END WHERE last_hit_turn<? AND scope IN ('*',?) AND slug NOT IN (SELECT slug FROM graphify_nodes)
    """, (db.INVARIANT_FLOOR, rates[0], math.exp(-FILE_LOG_DECAY), *rates, turn, scope))
    # Preserve deleted node state in memory_revisions before removing low-score rows.
    evicted = cx.execute(
        "SELECT * FROM nodes WHERE score < 0.4 AND kind<>'invariant' AND scope IN ('*',?)",
        (scope,),
    ).fetchall()
    for row in evicted:
        _record_node_revision(
            cx, row["slug"], "delete", scope=row["scope"],
            previous=_node_snapshot(row), new=None, reason="decay_eviction",
        )
    # Active low-score bridge nodes can be refreshed by a new explicit pin.
    cx.execute("DELETE FROM nodes WHERE score < 0.4 AND kind<>'invariant' AND scope IN ('*',?)", (scope,))
    db.rebalance(cx)
    db.archive_notes(cx, turn)
    return turn


def save_session(cx, session_id, anchors, delta, scope="*"):
    cx.execute("""
        INSERT INTO sessions(session_id,anchors,delta,turn_count,created_at,scope) VALUES (?,?,?,1,?,?)
        ON CONFLICT(session_id) DO UPDATE SET anchors=excluded.anchors,delta=excluded.delta,
            turn_count=sessions.turn_count+1, created_at=excluded.created_at, scope=excluded.scope
    """, (session_id, " ".join(dict.fromkeys(anchors)), db.clean_text(delta, 240), time.time(), scope))
    cx.execute("DELETE FROM sessions WHERE session_id IN "
               "(SELECT session_id FROM sessions ORDER BY created_at DESC,session_id LIMIT -1 OFFSET ?)",
               (db.SESSION_LIMIT,))


def checkpoint(cx, root, session_id, state, errors):
    keys = state["keywords"]
    evidence = state["evidence"]
    touched = []
    notes = []
    scope = state.get("scope", "")
    status = [f"{name} {evidence[name]}" for name in ("tests", "typecheck") if name in evidence]
    for path in list(state["edits"])[:3]:
        digest = graph.blob_hash(root, path, time.monotonic() + graph.LOOKUP_SECONDS)
        if not digest:
            continue
        suffix = hashlib.sha256(f"{scope}\0{path}".encode()).hexdigest()[:8]
        name = re.sub(r"[^a-z0-9]+", "-", path.casefold()).strip("-")[:75].rstrip("-") or "path"
        slug = f"file:{name}-{suffix}"
        existing = existing_anchor(cx, path, scope)
        generated = existing and existing["slug"] == slug and existing["kind"] == "file_log"
        # Handwritten decisions keep their original anchor until a pin revalidates them.
        if existing and not generated:
            touched.append(existing["slug"])
            continue
        note = "Edited " + path
        if status:
            note += " (" + ", ".join(status) + ")"
        prev_snapshot = _node_snapshot(existing) if generated else None
        db.upsert_node(cx, slug, where_ref=path, git_hash=digest, ok_note=note,
                       parent=existing["parent"] if generated else None,
                       out_tokens=existing["out_tokens"] if generated else (),
                       fail_note="; ".join(errors), score=0.70, kind="file_log", scope=scope or "*")
        after_row = cx.execute("SELECT * FROM nodes WHERE slug=?", (slug,)).fetchone()
        new_snapshot = _node_snapshot(after_row)
        if not generated or (
            prev_snapshot and new_snapshot
            and (prev_snapshot["git_hash"], prev_snapshot["ok_note"], prev_snapshot["fail_note"])
            != (new_snapshot["git_hash"], new_snapshot["ok_note"], new_snapshot["fail_note"])
        ):
            _record_node_revision(
                cx, slug, "update" if generated else "create", scope=scope or "*",
                previous=prev_snapshot, new=new_snapshot, reason="checkpoint_file_log",
                session_id=session_id,
            )
        touched.append(slug)
        notes.append(slug)
    for slug in keys:
        row = cx.execute("""
            SELECT slug FROM nodes WHERE slug=? AND scope IN ('*',?)
            AND slug NOT IN (SELECT slug FROM graphify_nodes)
        """, (slug, scope)).fetchone()
        if row:
            touched.append(slug)
    anchors = tuple(dict.fromkeys([*keys, *touched]))[:8]
    observed = state.get("injected", [])
    successful = not errors and "failed" not in evidence.values()
    if successful and not state["retries"]:
        cx.executemany("""
            UPDATE nodes SET helped_count=helped_count+1,score=min(1.0,score+0.025)
            WHERE slug=? AND scope IN ('*',?) AND slug NOT IN (SELECT slug FROM graphify_nodes)
        """, ((slug, scope) for slug in observed))
    if successful:
        for dead in state.get("failures", ()):
            if cx.execute("SELECT 1 FROM nodes WHERE slug=?", (dead,)).fetchone():
                for fixed in [slug for slug in touched if slug != dead][:2]:
                    db.link(cx, fixed, dead, "fixes", 0.85)
    if not keys and state.get("shadow"):
        candidates = [*state.get("pins", ()), *touched]
        if state.get("shadow_files"):
            after = shadow_snapshot(cx, root, scope)
            candidates.extend(slug for slug, stamp in after.items()
                              if slug in state["shadow_files"] and stamp != state["shadow_files"][slug])
        for slug in candidates:
            row = cx.execute("""
                SELECT slug FROM nodes WHERE slug=? AND where_ref<>'' AND kind IN ('invariant','decision')
                AND scope IN ('*',?)
            """, (slug, scope)).fetchone()
            if row:
                turn_id = state.get("turn_id") or str(db.get_meta(cx, "turn", 0))
                db.observe_shadows(cx, slug, state["shadow"], f"{session_id}:{turn_id}")
                break
    decay(cx, [*touched, *observed], scope)
    changes = f"{len(state['edits'])} edited file(s)" if state["edits"] else "no tracked edits"
    result = "contract exhausted" if errors else "turn complete"
    delta = " | ".join([result, changes, *status, *(f"#{slug}" for slug in anchors)])
    save_session(cx, session_id, anchors, delta, scope or "*")
    cache = db.session_cache(cx, session_id)
    cache["failed"] = bool(errors or "failed" in evidence.values())
    db.save_cache(cx, session_id, cache)
    return notes


def latest_delta(cx, session_id, scope=""):
    row = cx.execute("""
        SELECT delta FROM sessions WHERE scope IN ('*',?)
        ORDER BY (session_id=?) DESC,created_at DESC,session_id LIMIT 1
    """, (scope, session_id)).fetchone()
    return row["delta"] if row else ""


def existing_anchor(cx, path, scope):
    pattern = path.replace("[", "[[]").replace("*", "[*]").replace("?", "[?]") + ":[0-9]*"
    return cx.execute("""
        SELECT * FROM nodes WHERE (where_ref=? OR where_ref GLOB ?) AND scope IN ('*',?)
        AND slug NOT IN (SELECT slug FROM graphify_nodes)
        ORDER BY kind='file_log',score DESC,slug LIMIT 1
    """, (path, pattern, scope)).fetchone()


def shadow_snapshot(cx, root, scope):
    """Take cheap edit markers for a bounded set of established path anchors."""
    rows = cx.execute("""
        SELECT slug,where_ref FROM nodes WHERE where_ref<>'' AND scope IN ('*',?)
        AND kind IN ('invariant','decision') ORDER BY score DESC,slug LIMIT 32
    """, (scope,))
    observed = {}
    for row in rows:
        try:
            path = (root / db.file_part(row["where_ref"])).resolve()
            if not path.is_relative_to(root):
                continue
            info = path.stat()
        except (OSError, RuntimeError):
            continue
        if stat.S_ISREG(info.st_mode):
            observed[row["slug"]] = [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    return observed


ERROR_TYPE = re.compile(r"\b((?:[A-Za-z_][\w]*)?(?:Error|Exception|Failure))(?=\s*:|\s*$)", re.MULTILINE)
PY_FRAME = re.compile(r'File ["\']([^"\'\r\n]+)["\'], line \d+(?:, in ([\w.<>]+))?')
JS_FRAME = re.compile(r"(?m)^\s*at\s+(?:([\w.<>]+)\s+\()?([^\s()]+\.[cm]?[jt]sx?):\d+:\d+\)?")
TS_DIAG = re.compile(r"(?m)(?:^|\s)([^\s():]+\.[cm]?[jt]sx?)\(\d+,\d+\):\s*(?:error|warning)\s+(TS\d+)\b")
FILE_DIAG = re.compile(
    r"(?m)(?:^|\s)([^\s():]+\.(?:[cm]?[jt]sx?|py|go|rs|java|c|cc|cpp|h|rb)):\d+(?::\d+)?:\s*(?:error|warning)?\s*\[?((?:TS|CS|E|W)\d{3,5}|[A-Z]\d{3,4})\]?"
)
DIAG_CODE = re.compile(r"\b((?:TS|CS|E)\d{4})\b")
HTTP_CODE = re.compile(r"\bHTTP(?:/\d(?:\.\d)?)?\s+(\d{3})\b", re.IGNORECASE)
EXIT_CODE = re.compile(r"(?im)^(?:KGE_CHECK_EXIT=|Process exited with code |Exit code:\s*)(-?\d+)\s*$")


def _normalize_frame(file, name, root):
    file = file.replace("\\", "/")
    if any(part in file for part in ("/site-packages/", "/dist-packages/", "/node_modules/", "/lib/python")):
        return ""
    if root and file.startswith(str(root).replace("\\", "/") + "/"):
        file = file[len(str(root)) + 1:]
    elif file.startswith("/") or ":" in file:
        file = file.rsplit("/", 1)[-1]
    if not re.fullmatch(r"[\w./-]+\.[A-Za-z0-9]+", file):
        return ""
    # Basenames survive relocation and absolute worktree paths in copied stack traces.
    function = f"::{name}" if re.fullmatch(r"[\w.]+", name or "") else ""
    return file.rsplit("/", 1)[-1] + function


def error_signature(text, root=None, exit_code=None):
    """Extract a bounded normalized diagnostic and its stable lookup key."""
    text = text[-16_384:]
    kinds = ERROR_TYPE.findall(text)
    http = HTTP_CODE.findall(text)
    exits = EXIT_CODE.findall(text)
    exit_value = exits[-1] if exits else exit_code
    ts_diags = TS_DIAG.findall(text)
    file_diags = FILE_DIAG.findall(text)
    diag_codes = [code for _, code in (*ts_diags, *file_diags)] or DIAG_CODE.findall(text)
    frames = [
        *PY_FRAME.findall(text),
        *((file, name) for name, file in JS_FRAME.findall(text)),
        *((file, "") for file, _ in (*ts_diags, *file_diags)),
    ]
    relative = []
    for file, name in reversed(frames):
        normalized = _normalize_frame(file, name, root)
        if not normalized:
            continue
        relative.append(normalized)
        if len(relative) == 3:
            break
    if kinds:
        label = kinds[-1]
    elif diag_codes:
        label = diag_codes[-1]
    elif http:
        label = "HTTP " + http[-1]
    elif exit_value is not None and str(exit_value) != "0" and relative:
        label = "Exit " + str(exit_value)
    else:
        return "", ""
    parts = [label, *dict.fromkeys(relative)]
    if http and (kinds or diag_codes):
        parts.append("HTTP " + http[-1])
    summary = " | ".join(parts)
    return hashlib.blake2s(summary.encode(), digest_size=12).hexdigest(), summary


def remember_failure(cx, root, state, log, kind, exit_code=None):
    signature, summary = error_signature(log, root, exit_code)
    if not signature:
        return "", False
    scope = state.get("scope", "")
    material = "\0".join((scope, kind, signature, *sorted(state["edits"])))
    slug = "dead-end:" + hashlib.blake2s(material.encode(), digest_size=10).hexdigest()
    original = cx.execute("SELECT * FROM nodes WHERE slug=?", (slug,)).fetchone()
    prev_snapshot = _node_snapshot(original)
    count = (original["failures"] if original else 0) + 1
    db.upsert_node(cx, slug, kind="dead_end", err_sig=signature, score=0.85, scope=scope or "*",
                   fail_note=f"{kind} failed ({count}×). {summary}. Change approach before retrying.")
    cx.execute("UPDATE nodes SET failures=? WHERE slug=?", (count, slug))
    after_row = cx.execute("SELECT * FROM nodes WHERE slug=?", (slug,)).fetchone()
    _record_node_revision(
        cx, slug, "update" if original else "create", scope=scope or "*",
        previous=prev_snapshot, new=_node_snapshot(after_row),
        reason=f"failure:{kind}",
    )
    db.rebalance(cx)
    return slug, count > 1
