"""Weighted activation and live Git blob checks."""

from collections import namedtuple
import hashlib
import os
from pathlib import Path
import stat
import time

from . import db

STALE = "STALE:read_file_first"
MIN_WEIGHT = 0.65
LOOKUP_SECONDS = 0.040
MAX_HASH_BYTES = 4 * 1024 * 1024


Memory = namedtuple("Memory", (
    "slug", "score", "where_ref", "git_hash", "ok_note", "fail_note", "out_tokens", "links",
    "stale", "activation", "parent", "tier", "stored_score", "live_git_hash",
))


def blob_hash(root, where_ref, deadline=None):
    """Hash the current worktree bytes using Git's SHA-1 blob format."""
    if not where_ref or (deadline is not None and time.monotonic() >= deadline):
        return ""
    try:
        root = Path(root).resolve()
        target = (root / db.file_part(db.path_ref(where_ref))).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return ""
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_HASH_BYTES:
                return ""
            digest = hashlib.sha1(f"blob {info.st_size}\0".encode("ascii"))
            size = 0
            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    return ""
                data = stream.read(64 * 1024)
                if not data:
                    after = os.fstat(stream.fileno())
                    stable = size == info.st_size and info.st_mtime_ns == after.st_mtime_ns
                    return digest.hexdigest()[:8] if stable else ""
                size += len(data)
                if size > info.st_size:
                    return ""
                digest.update(data)
    except (OSError, RuntimeError, ValueError):
        return ""


def neighbors(cx, slug, minimum=0):
    return cx.execute("""
        SELECT * FROM edges WHERE src=? AND weight>=?
        UNION ALL SELECT * FROM edges WHERE dst=? AND weight>=?
        ORDER BY weight DESC, src, dst, rel
    """, (slug, minimum, slug, minimum))


def inherit(cx, slug):
    rows = cx.execute("""
        WITH RECURSIVE lineage(slug, parent, out_tokens) AS (
            SELECT slug,parent,out_tokens FROM nodes WHERE slug=?
            UNION SELECT n.slug,n.parent,n.out_tokens FROM nodes n JOIN lineage l ON n.slug=l.parent
        )
        SELECT out_tokens FROM lineage
    """, (slug,))
    return tuple(dict.fromkeys(token for row in rows for token in row["out_tokens"].split()))


def hydrate(row, root, activation=1.0, links=(), hashes=None, deadline=None, out_tokens=()):
    path = db.file_part(row["where_ref"])
    hashes = {} if hashes is None else hashes
    if path and path not in hashes:
        hashes[path] = blob_hash(root, path, deadline)
    stale = bool(path and (not hashes[path] or hashes[path] != row["git_hash"]))
    return Memory(row["slug"], row["score"] * (0.5 if stale else 1), row["where_ref"],
                  row["git_hash"], row["ok_note"], row["fail_note"], out_tokens,
                  tuple(links), stale, activation, row["parent"], row["tier"], row["score"],
                  hashes.get(path, ""))


def expand(cx, root, keyword):
    slug = db.slug_id(keyword)
    row = cx.execute("SELECT * FROM nodes WHERE slug=?", (slug,)).fetchone()
    if not row:
        raise ValueError(f"Keyword #{slug} was not found")
    return hydrate(row, root, links=(dict(edge) for edge in neighbors(cx, slug)),
                   deadline=time.monotonic() + LOOKUP_SECONDS, out_tokens=inherit(cx, slug))


def activate(cx, root, keywords, deadline=None):
    if not keywords:
        return []
    if deadline is None:
        deadline = time.monotonic() + LOOKUP_SECONDS
    strengths = dict.fromkeys(keywords, 1.0)
    frontier = strengths.copy()
    links = {}
    for _ in range(2):
        next_hop = {}
        for slug, strength in frontier.items():
            if time.monotonic() >= deadline:
                break
            for edge in neighbors(cx, slug, MIN_WEIGHT):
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
        row = cx.execute("SELECT * FROM nodes WHERE slug=?", (slug,)).fetchone()
        if row:
            active.append(hydrate(row, root, strength, links.get(slug, {}).values(), hashes,
                                  deadline, inherit(cx, slug)))
    return sorted(active, key=lambda node: (-node.score * node.activation, node.slug))
