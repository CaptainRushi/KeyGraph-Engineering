"""Import read-only Graphify JSON as low-weight, expiring hints."""

import hashlib
import json
import re
import time

from . import db, graph


def import_graphify(cx, source, root):
    with source.open("rb") as stream:
        data = stream.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("Graphify JSON exceeds 8 MiB")
    payload = json.loads(data)
    if not isinstance(payload, dict):
        raise ValueError("Expected a Graphify JSON object")
    nodes = payload.get("nodes", [])
    edges = payload.get("links", payload.get("edges", []))
    if not isinstance(nodes, list) or not isinstance(edges, list):
        raise ValueError("Expected Graphify nodes and links arrays")
    ids = {}
    scope = db.branch(root) or "*"
    prepared = []
    for node in nodes[:500]:
        if not isinstance(node, dict) or not isinstance(node.get("id"), (str, int)):
            continue
        identity = str(node["id"])
        digest = hashlib.blake2s(f"{scope}\0{identity}".encode(), digest_size=10).hexdigest()
        slug = "hint:" + digest
        title = str(node.get("label", node.get("name", identity)))
        location = node.get("source_file", node.get("path", ""))
        if location:
            try:
                location = db.path_ref(location)
            except ValueError:
                location = ""
        source_line = re.match(r"^L?([1-9]\d{0,8})(?:\b|-)", str(node.get("source_location", "")))
        if location and ":" not in location and source_line:
            location += ":" + source_line[1]
        phrase = db.normalize_phrase(title[:120])[:db.MAX_ALIAS_CHARS].strip()
        prepared.append((identity, slug, title, location, phrase))
    existing = set()
    if prepared:
        slugs = [item[1] for item in prepared]
        placeholders = ",".join("?" for _ in slugs)
        existing = {row[0] for row in cx.execute(f"SELECT slug FROM nodes WHERE slug IN ({placeholders})", slugs)}
    # Hash files before opening the write transaction so slow disk I/O cannot hold BEGIN IMMEDIATE.
    hashes = {}
    cached_path = ""
    cached_blob = ("", [])
    for _, slug, _, location, _ in prepared:
        if slug in existing or not location:
            continue
        path = db.file_part(location)
        number = graph.line_number(location)
        if path != cached_path or (number and cached_blob[0] and not cached_blob[1]):
            digest, data = graph.read_blob(root, path, time.monotonic() + graph.LOOKUP_SECONDS,
                                           content_needed=bool(number))
            cached_path = path
            cached_blob = (digest, graph.normalized_lines(data) if data else [])
        git_hash, lines = cached_blob
        line_hash, window_hash = graph.line_hashes(lines, number - 1) if git_hash and number else ("", "")
        hashes[slug] = (git_hash, line_hash, window_hash)
    linked = 0
    with db.write(cx):
        for identity, slug, title, location, phrase in prepared:
            if not cx.execute("SELECT 1 FROM nodes WHERE slug=?", (slug,)).fetchone():
                git_hash, line_hash, window_hash = hashes.get(slug, ("", "", ""))
                db.upsert_node(cx, slug, where_ref=location, kind="file_log", score=0.60, scope=scope,
                               git_hash=git_hash, line_hash=line_hash, window_hash=window_hash,
                               ok_note="Imported symbol " + title)
            if phrase and not cx.execute(
                """SELECT 1 FROM aliases WHERE phrase=? AND (
                       scope=? OR (scope='*' AND (kind='out' OR target NOT LIKE '#hint:%'))
                   )""",
                (phrase, scope),
            ).fetchone():
                db.learn_alias(cx, phrase, "kw", slug, scope=scope)
            ids[identity] = slug
        for edge in edges[:1500]:
            if not isinstance(edge, dict):
                continue
            src = ids.get(str(edge.get("source")))
            dst = ids.get(str(edge.get("target")))
            if src and dst and src != dst:
                db.link(cx, src, dst, "depends_on", 0.60)
                linked += 1
        db.rebalance(cx)
    return {"nodes": len(ids), "edges": linked}
