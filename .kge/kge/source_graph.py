"""Read-only symbol and impact queries over imported Graphify snapshots."""

import json

from . import db

DIRECTIONS = {"callers": ("dst", "src"), "callees": ("src", "dst"),
              "tests": ("dst", "src"), "impact": ("dst", "src")}
MAX_WALK_ROWS = 5000


def query(cx, scope, symbol, kind="callers", depth=1, limit=25, *, root=None):
    if not isinstance(symbol, str) or not symbol.strip() or len(symbol) > 512:
        raise ValueError("Expected a symbol, file::symbol, or hint ID")
    if not isinstance(kind, str) or kind not in DIRECTIONS:
        raise ValueError("Expected callers, callees, tests, or impact")
    if type(depth) is not int or not 1 <= depth <= 6 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Expected depth from 1 to 6 and limit from 1 to 100")

    cx.execute("SAVEPOINT graphify_lookup")
    try:
        result = _query(cx, scope, symbol.strip(), kind, depth, limit)
    finally:
        cx.execute("RELEASE graphify_lookup")
    if root and kind in ("callers", "impact") and result["status"] == "ok":
        from .source_hints import registrations

        node = result["symbol"]
        if db.file_part(node["where_ref"]).endswith((".ts", ".tsx", ".js", ".jsx", ".mjs")):
            for path, line in registrations(root, node["label"]):
                if path in result["files"]:
                    continue
                if len(result["related"]) >= limit:
                    result["truncated"] = True
                    break
                site = f"{path}:{line}"
                result["files"].append(path)
                result["related"].append({"label": "serve", "where_ref": site, "call_site": site,
                                          "depth": 1, "via": node["slug"], "relation": "registration",
                                          "confidence": "inferred", "confidence_score": None, "also_seen": []})
    return result


def _query(cx, scope, symbol, kind, depth, limit):
    file, separator, name = symbol.rpartition("::")
    path = db.path_ref(file, source=True) if separator else ""
    term = db.normalize_phrase(name)[:db.MAX_ALIAS_CHARS].strip()
    matches = [dict(row) for row in cx.execute("""
        SELECT g.slug,g.label,n.where_ref,g.source FROM graphify_nodes g JOIN nodes n USING(slug)
        WHERE g.scope IN ('*',?) AND ((?<>'' AND g.symbol=?) OR g.slug=?)
          AND (?='' OR n.where_ref=? OR substr(n.where_ref,1,length(?)+1)=? || ':')
        ORDER BY n.where_ref,g.slug LIMIT ?
    """, (scope, term, term, name.removeprefix("#"), path, path, path, path, limit + 1))]
    if len(matches) != 1:
        return {"status": "ambiguous" if matches else "missing", "matches": matches[:limit],
                "truncated": len(matches) > limit}

    head = matches[0]
    entry, peer = DIRECTIONS[kind]
    # Directed traversal follows call edges. Every row retains its preceding call site,
    # and selecting the shortest row per symbol keeps recursive cycles out of the result.
    # Bound the raw CTE row count so dense cyclic graphs cannot blow up at high depth.
    rows = cx.execute(f"""
        WITH RECURSIVE walk(slug,depth,via,relation,call_site,confidence,confidence_score,also_seen) AS (
            VALUES (?,0,'','','','',NULL,'[]')
            UNION
            SELECT e.{peer},w.depth+1,w.slug,e.rel,e.where_ref,e.confidence,e.confidence_score,e.also_seen
            FROM walk w JOIN graphify_edges e ON e.{entry}=w.slug
            WHERE e.rel IN ('calls','indirect_call') AND w.depth<?
            LIMIT ?
        ), bounded AS (
            SELECT *,count(*) OVER () AS walk_rows FROM walk
        ), unique_hits AS (
            SELECT *,row_number() OVER (PARTITION BY slug ORDER BY depth,call_site,via) AS rank
            FROM bounded
        )
        SELECT w.slug,g.label,n.where_ref,w.depth,w.via,w.relation,w.call_site,w.confidence,
               w.confidence_score,w.also_seen,w.walk_rows
        FROM unique_hits w JOIN graphify_nodes g USING(slug) JOIN nodes n USING(slug)
        WHERE w.rank=1 AND w.depth>0
        ORDER BY w.depth,n.where_ref,w.slug
    """, (head["slug"], depth, MAX_WALK_ROWS + 1))
    related = []
    walk_truncated = False
    for row in rows:
        walk_truncated = walk_truncated or row["walk_rows"] > MAX_WALK_ROWS
        ref = row["where_ref"]
        filename = db.file_part(ref)
        label = row["label"].split(".")[-1]
        if kind == "tests" and not (label.startswith("test_") or db.TEST_PATH.search(filename)):
            continue
        item = {key: row[key] for key in row.keys() if key != "walk_rows"}
        item["also_seen"] = json.loads(item["also_seen"])
        related.append(item)
        if len(related) > limit:
            break
    included = related[:limit]
    files = list(dict.fromkeys(db.file_part(row["where_ref"]) for row in included if row["where_ref"]))
    return {"status": "ok", "symbol": head, "related": included,
            "files": files, "truncated": walk_truncated or len(related) > limit}
