"""Weighted activation and live Git blob checks."""

from collections import namedtuple
import hashlib
import json
import os
from pathlib import Path
import stat
import time

from . import db

STALE = "STALE:read_file_first"
MIN_WEIGHT = 0.65
LOOKUP_SECONDS = 0.040
MAX_HASH_BYTES = 4 * 1024 * 1024
MAX_CACHED_BLOB = 512 * 1024
WINDOW = 10

Memory = namedtuple("Memory", (
    "slug", "score", "where_ref", "git_hash", "ok_note", "fail_note", "out_tokens", "links",
    "stale", "activation", "parent", "tier", "stored_score", "live_git_hash",
    "status", "kind", "recall_hits", "scope", "coupled", "err_sig", "failures",
), defaults=("FRESH", "decision", 0, "*", (), "", 0))


def read_blob(root, where_ref, deadline=None, *, content_needed=True):
    if not where_ref or (deadline is not None and time.monotonic() >= deadline):
        return "", b""
    try:
        root = Path(root).resolve()
        target = (root / db.file_part(db.path_ref(where_ref, source=True))).resolve()
        if not target.is_relative_to(root) or db.is_secret_path(target.relative_to(root)) or not target.is_file():
            return "", b""
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(target, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_HASH_BYTES:
                return "", b""
            chunks = []
            size = 0
            digest = hashlib.sha1(f"blob {info.st_size}\0".encode("ascii"))
            while deadline is None or time.monotonic() < deadline:
                data = stream.read(64 * 1024)
                if not data:
                    after = os.fstat(stream.fileno())
                    if size == info.st_size and info.st_mtime_ns == after.st_mtime_ns:
                        return digest.hexdigest()[:8], b"".join(chunks) if content_needed else None
                    break
                size += len(data)
                if size > info.st_size:
                    break
                digest.update(data)
                if content_needed:
                    chunks.append(data)
    except (OSError, RuntimeError, ValueError):
        pass
    return "", b""


def blob_hash(root, where_ref, deadline=None):
    """Hash the current worktree bytes using Git's SHA-1 blob format."""
    return read_blob(root, where_ref, deadline, content_needed=False)[0]


def line_number(ref):
    _, separator, number = ref.rpartition(":")
    return int(number) if separator and number.isdecimal() and len(number) <= 9 else 0


def normalized_lines(content):
    # Preserve indentation and internal spaces, which can change code or string semantics.
    return [line.rstrip(b" \t") for line in content.splitlines()] if b"\0" not in content else []


def small_hash(text):
    return hashlib.blake2s(text, digest_size=8).hexdigest()


def window_hash(lines, index, before, after):
    return small_hash(b"\n".join(lines[index - before:index + after + 1]))


def anchor_hashes(root, ref, deadline=None):
    digest, data = read_blob(root, ref, deadline)
    number = line_number(ref)
    if not digest or not number:
        return digest, "", ""
    return digest, *line_hashes(normalized_lines(data), number - 1)


def line_hashes(lines, index):
    if not 0 <= index < len(lines):
        return "", ""
    before, after = min(index, WINDOW), min(len(lines) - index - 1, WINDOW)
    return small_hash(lines[index]), f"{before}:{after}:{window_hash(lines, index, before, after)}"


def locate(lines, number, line, window, deadline):
    before_text, after_text, digest = window.split(":")
    before, after = int(before_text), int(after_text)

    def match(index):
        return (before <= index < len(lines) - after and small_hash(lines[index]) == line
                and window_hash(lines, index, before, after) == digest)

    if match(number - 1):
        return number
    found = 0
    for index in range(before, len(lines) - after):
        if deadline is not None and time.monotonic() >= deadline:
            return 0
        if match(index):
            if found:
                return 0
            found = index + 1
    return found


def neighbors(cx, slug, minimum=0, scope=""):
    return cx.execute("""
        SELECT e.* FROM edges e JOIN nodes n ON n.slug=e.dst
        WHERE e.src=? AND e.weight>=? AND n.scope IN ('*',?)
        UNION ALL
        SELECT e.* FROM edges e JOIN nodes n ON n.slug=e.src
        WHERE e.dst=? AND e.weight>=? AND n.scope IN ('*',?)
        ORDER BY weight DESC, src, dst, rel
    """, (slug, minimum, scope, slug, minimum, scope))


def source_neighbors(cx, slug, scope):
    rows = cx.execute("""
        SELECT e.*,0.60 AS weight FROM graphify_edges e JOIN graphify_nodes n ON n.slug=e.dst
        WHERE e.src=? AND n.scope IN ('*',?)
        UNION ALL
        SELECT e.*,0.60 AS weight FROM graphify_edges e JOIN graphify_nodes n ON n.slug=e.src
        WHERE e.dst=? AND n.scope IN ('*',?)
        ORDER BY rel,src,dst,where_ref LIMIT 40
    """, (slug, scope, slug, scope))
    return ({**row, "also_seen": json.loads(row["also_seen"])} for row in rows)


def inherit(cx, slug, scope=""):
    rows = cx.execute("""
        WITH RECURSIVE lineage(slug, parent, out_tokens) AS (
            SELECT slug,parent,out_tokens FROM nodes WHERE slug=? AND scope IN ('*',?)
            UNION SELECT n.slug,n.parent,n.out_tokens FROM nodes n JOIN lineage l ON n.slug=l.parent
            WHERE n.scope IN ('*',?)
        )
        SELECT out_tokens FROM lineage
    """, (slug, scope, scope))
    return tuple(dict.fromkeys(token for row in rows for token in row["out_tokens"].split()))


def hydrate(cx, row, root, activation=1.0, links=(), hashes=None, deadline=None, out_tokens=(), scope="",
            *, read_only=False):
    ref = row["where_ref"]
    path = db.file_part(ref)
    hashes = {} if hashes is None else hashes
    number = line_number(ref)
    live, data = hashes.get(path, ("", None))
    needs_window = bool(number and (not row["line_hash"] or live != row["git_hash"]))
    if path and (path not in hashes or (needs_window and live and data is None)):
        live, data = read_blob(root, path, deadline, content_needed=bool(number))
        if data:
            # Keep one small blob for adjacent nodes without holding every activated file in RAM.
            for previous_path, (known, content) in tuple(hashes.items()):
                if content:
                    hashes[previous_path] = known, None
        hashes[path] = live, data if data is None or len(data) <= MAX_CACHED_BLOB else None
    digest = row["git_hash"]
    stale = bool(path and (not live or live != digest))
    status = "STALE" if stale else "FRESH"
    if live and number and stale and row["line_hash"] and row["window_hash"]:
        moved = locate(normalized_lines(data), number, row["line_hash"], row["window_hash"], deadline)
        if moved:
            ref = f"{path}:{moved}"
            status = "SHIFTED" if moved != number else "FRESH"
            stale = False
            if not read_only and not row["slug"].startswith("hint:"):
                cx.execute("UPDATE nodes SET where_ref=?,git_hash=? WHERE slug=? AND where_ref=? AND git_hash=?",
                           (ref, live, row["slug"], row["where_ref"], digest))
            digest = live
    elif live and number and not stale and not row["line_hash"]:
        line, window = line_hashes(normalized_lines(data), number - 1)
        if line and not read_only and not row["slug"].startswith("hint:"):
            cx.execute("UPDATE nodes SET line_hash=?,window_hash=? WHERE slug=? AND where_ref=? AND git_hash=?",
                       (line, window, row["slug"], ref, digest))
    ok_note, fail_note = db.notes(row)
    coupled = ()
    if path:
        from . import cochange

        coupled = cochange.nearby(cx, scope, path)
    return Memory(row["slug"], row["score"] * (0.5 if stale else 1), ref,
                  digest, ok_note, fail_note, out_tokens, tuple(links), stale, activation, row["parent"],
                  row["tier"], row["score"], live, status, row["kind"], row["recall_hits"], row["scope"],
                  coupled, row["err_sig"], row["failures"])


def expand(cx, root, keyword, scope=None, *, hashes=None, read_only=False):
    scope = db.branch(root) if scope is None else scope
    slug = db.slug_id(keyword)
    row = cx.execute("SELECT * FROM nodes WHERE slug=? AND scope IN ('*',?)", (slug, scope)).fetchone()
    if not row:
        raise ValueError(f"Keyword #{slug} was not found")
    edges = [dict(edge) for edge in neighbors(cx, slug, scope=scope)]
    if slug.startswith("hint:"):
        edges.extend(map(dict, source_neighbors(cx, slug, scope)))
    return hydrate(cx, row, root, links=edges, hashes=hashes,
                   deadline=time.monotonic() + LOOKUP_SECONDS, out_tokens=inherit(cx, slug, scope), scope=scope,
                   read_only=read_only)


def activate(cx, root, keywords, deadline=None, scope=None, *, read_only=False):
    if not keywords:
        return []
    scope = db.branch(root) if scope is None else scope
    if deadline is None:
        deadline = time.monotonic() + LOOKUP_SECONDS
    strengths = {slug: 1.0 for slug in keywords if cx.execute(
        "SELECT 1 FROM nodes WHERE slug=? AND scope IN ('*',?)", (slug, scope)
    ).fetchone()}
    frontier = strengths.copy()
    links = {}
    for _ in range(2):
        next_hop = {}
        for slug, strength in frontier.items():
            if time.monotonic() >= deadline:
                break
            for edge in neighbors(cx, slug, MIN_WEIGHT, scope):
                if time.monotonic() >= deadline:
                    break
                other = edge["dst"] if edge["src"] == slug else edge["src"]
                links.setdefault(other, {}).setdefault((edge["src"], edge["dst"], edge["rel"]), dict(edge))
                links.setdefault(slug, {}).setdefault((edge["src"], edge["dst"], edge["rel"]), dict(edge))
                propagated = strength * edge["weight"]
                if propagated > strengths.get(other, 0):
                    strengths[other] = propagated
                    next_hop[other] = propagated
        frontier = next_hop
    active = []
    hashes = {}
    for slug, strength in sorted(strengths.items(), key=lambda item: -item[1]):
        if time.monotonic() >= deadline:
            break
        row = cx.execute("SELECT * FROM nodes WHERE slug=? AND scope IN ('*',?)", (slug, scope)).fetchone()
        if row:
            visible_links = links.get(slug, {}).values()
            if not visible_links and slug.startswith("hint:"):
                visible_links = [dict(edge) for edge in source_neighbors(cx, slug, scope)]
                if not visible_links:
                    visible_links = map(dict, neighbors(cx, slug, 0.60, scope))
            active.append(hydrate(cx, row, root, strength, visible_links, hashes,
                                  deadline, inherit(cx, slug, scope), scope, read_only=read_only))
    return sorted(active, key=lambda node: (-node.score * node.activation, node.slug))
