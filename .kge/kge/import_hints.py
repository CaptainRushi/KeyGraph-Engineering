"""Import a local Graphify export as a branch-scoped source snapshot."""

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from . import db, graph

MAX_BYTES = 8 * 1024 * 1024
SOURCE_LINE = re.compile(r"^L?([1-9]\d{0,8})(?:\b|-)")


@dataclass(frozen=True)
class Symbol:
    slug: str
    label: str
    ref: str

    @property
    def alias(self):
        return db.normalize_phrase(self.label)[:db.MAX_ALIAS_CHARS].strip()


def source_ref(root, entry):
    path = entry.get("source_file", entry.get("path"))
    if not isinstance(path, str) or not path:
        return ""
    file = Path(path)
    if file.is_absolute():
        if not file.is_relative_to(root):
            return ""
        path = file.relative_to(root).as_posix()
    line = SOURCE_LINE.match(str(entry.get("source_location", "")))
    try:
        ref = db.path_ref(path, source=True)
        return ref + ":" + line[1] if line and ":" not in ref else ref
    except ValueError:
        return ""


def symbols_from(entries, root, scope, source):
    symbols = {}
    for entry in entries:
        if not isinstance(entry, dict) or type(entry.get("id")) not in (str, int):
            continue
        identity = str(entry["id"])
        if not identity or identity in symbols:
            continue
        material = json.dumps([scope, source, identity], ensure_ascii=True).encode()
        slug = "hint:" + hashlib.blake2s(material, digest_size=10).hexdigest()
        title = entry.get("label") or entry.get("name") or identity
        label = db.clean_text(str(title), 240)
        symbols[identity] = Symbol(slug, label, source_ref(root, entry))
    if entries and not symbols:
        raise ValueError("Graphify export contains no valid node IDs")
    return symbols


def edge_evidence(root, entry):
    confidence = entry.get("confidence", "")
    confidence = db.clean_text(confidence, 32) if isinstance(confidence, str) else ""
    try:
        score = db.unit_number(entry.get("confidence_score"))
    except ValueError:
        score = None
    return source_ref(root, entry), confidence, score


def edges_from(entries, symbols, root):
    edges = {}
    skipped = Counter()
    for entry in entries:
        if not isinstance(entry, dict):
            skipped["invalid_edge"] += 1
            continue
        raw_src = entry.get("source")
        raw_dst = entry.get("target")
        if type(raw_src) not in (str, int) or type(raw_dst) not in (str, int):
            skipped["invalid_endpoint"] += 1
            continue
        src = symbols.get(str(raw_src))
        dst = symbols.get(str(raw_dst))
        if src is None or dst is None:
            skipped["missing_endpoint"] += 1
            continue
        if src == dst:
            skipped["self_loop"] += 1
            continue
        rel = entry.get("relation", "depends_on")
        if not isinstance(rel, str) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,47}", rel):
            skipped["invalid_relation"] += 1
            continue
        where, confidence, score = edge_evidence(root, entry)
        extra = entry.get("also_seen")
        alternative = {}
        if isinstance(extra, list):
            for occurrence in extra:
                if isinstance(occurrence, dict):
                    site, tag, strength = edge_evidence(root, occurrence)
                    if site and site != where:
                        alternative.setdefault(site, {"where_ref": site, "confidence": tag,
                                                      "confidence_score": strength})
        key = src.slug, dst.slug, rel, where
        if key in edges:
            skipped["duplicate"] += 1
            alternative = {**edges[key][2], **alternative}
        edges[key] = (confidence, score, alternative)
    return edges, skipped


def anchor_hashes(root, symbols):
    # Group reads by path and only retain one source file in memory.
    hashes = {}
    line_paths = {db.file_part(node.ref) for node in symbols if node.ref and graph.line_number(node.ref)}
    previous = ""
    for node in sorted((node for node in symbols if node.ref), key=lambda node: db.file_part(node.ref)):
        path = db.file_part(node.ref)
        if previous != path:
            needs_lines = path in line_paths
            digest, content = graph.read_blob(root, path, time.monotonic() + graph.LOOKUP_SECONDS,
                                              content_needed=needs_lines)
            lines = graph.normalized_lines(content) if digest and needs_lines else []
            previous = path
        line, window = graph.line_hashes(lines, graph.line_number(node.ref) - 1)
        hashes[node.slug] = digest, line, window
    return hashes


def file_version(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def import_graphify(cx, source, root, *, source_id=None):
    root, source = Path(root).resolve(), Path(source).resolve()
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    path_version = file_version(source.stat())
    with os.fdopen(os.open(source, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Expected a regular Graphify JSON export file")
        descriptor_version = file_version(info)
        # Windows can report different ctime values through stat and fstat.
        # Compare ctime only between samples taken through the same API.
        if descriptor_version[:-1] != path_version[:-1]:
            raise ValueError("Graphify export or repository branch changed during import")
        data = stream.read(MAX_BYTES + 1)
        if file_version(os.fstat(stream.fileno())) != descriptor_version:
            raise ValueError("Graphify export or repository branch changed during import")
    if len(data) > MAX_BYTES:
        raise ValueError("Graphify JSON exceeds 8 MiB")
    payload = json.loads(data)
    if not isinstance(payload, dict):
        raise ValueError("Expected a Graphify JSON object")
    nodes = payload.get("nodes")
    edges = payload.get("links", payload.get("edges", []))
    if not isinstance(nodes, list) or not isinstance(edges, list):
        raise ValueError("Expected Graphify nodes and links arrays")
    scope = db.branch(root) or "*"
    if source_id is not None and (
        not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 240
        or any(ord(char) < 32 for char in source_id)
    ):
        raise ValueError("Expected a nonempty Graphify source ID of up to 240 characters")
    source_key = ("id:" + source_id if source_id is not None else
                  "path:" + (source.relative_to(root).as_posix() if source.is_relative_to(root) else str(source)))
    symbols = symbols_from(nodes, root, scope, source_key)
    links, skipped_edges = edges_from(edges, symbols, root)
    hashes = anchor_hashes(root, symbols.values())
    with db.write(cx):
        if file_version(source.stat()) != path_version or (db.branch(root) or "*") != scope:
            raise ValueError("Graphify export or repository branch changed during import")
        # Old imports had no source provenance. Replace only their generated hints on refresh.
        legacy = cx.execute("""
            SELECT n.* FROM nodes n LEFT JOIN graphify_nodes g USING(slug)
            WHERE n.scope=? AND n.slug LIKE 'hint:%' AND n.kind='file_log' AND g.slug IS NULL
        """, (scope,)).fetchall()
        cx.executemany("DELETE FROM nodes WHERE slug=?",
                       ((row["slug"],) for row in legacy if db.notes(row)[0].startswith("Imported symbol ")))

        prior = dict(cx.execute("SELECT slug,label FROM graphify_nodes WHERE scope=? AND source=?",
                                (scope, source_key)).fetchall())
        current = {node.slug for node in symbols.values()}
        cx.executemany("DELETE FROM nodes WHERE slug=?", ((slug,) for slug in prior.keys() - current))
        cx.execute("""
            DELETE FROM graphify_edges WHERE src IN (
                SELECT slug FROM graphify_nodes WHERE scope=? AND source=?
            )
        """, (scope, source_key))

        for node in symbols.values():
            digest, line, window = hashes.get(node.slug, ("", "", ""))
            db.upsert_node(cx, node.slug, where_ref=node.ref, kind="file_log", score=0.60, scope=scope,
                           git_hash=digest, line_hash=line, window_hash=window,
                           ok_note="Imported symbol " + node.label, source_ref=True)
            cx.execute("""
                INSERT INTO graphify_nodes VALUES (?,?,?,?,?)
                ON CONFLICT(slug) DO UPDATE SET label=excluded.label,symbol=excluded.symbol
            """, (node.slug, scope, source_key, node.label, node.alias))
            if node.slug in prior and prior[node.slug] != node.label:
                cx.execute("DELETE FROM aliases WHERE phrase=? AND scope=? AND kind='kw' AND target=?",
                           (db.normalize_phrase(prior[node.slug])[:db.MAX_ALIAS_CHARS].strip(),
                            scope, "#" + node.slug))

        for node in symbols.values():
            if node.alias and not cx.execute("""
                SELECT 1 FROM aliases WHERE phrase=? AND (
                    scope=? OR (scope='*' AND (kind='out' OR target NOT LIKE '#hint:%'))
                )
            """, (node.alias, scope)).fetchone():
                db.learn_alias(cx, node.alias, "kw", node.slug, scope=scope)
        cx.executemany("INSERT INTO graphify_edges VALUES (?,?,?,?,?,?,?)",
                       ((*key, confidence, score, json.dumps(list(extra.values())))
                        for key, (confidence, score, extra) in links.items()))
        db.rebalance(cx)

    counts = {"nodes": len(symbols), "edges": len(links)}
    if len(nodes) != len(symbols) or len(edges) != len(links):
        counts.update(skipped_nodes=len(nodes) - len(symbols), skipped_edges=len(edges) - len(links))
    if skipped_edges:
        counts["skipped_edge_reasons"] = dict(skipped_edges)
    return counts
