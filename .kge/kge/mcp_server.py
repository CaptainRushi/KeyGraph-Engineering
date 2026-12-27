"""KGE's stdio MCP server. Each line is one JSON-RPC message."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from kge import db, graph, verifier
else:
    from . import db, graph, verifier

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
TEXT = {"type": "string"}
UNIT = {"type": "number", "minimum": 0, "maximum": 1}
TOOLS = {
    "kge_expand": ("Read a node, inherited directives, live staleness and incident links.",
                   {"slug": TEXT}, ("slug",)),
    "kge_pin": ("Store or update a verified decision or failed approach.",
                {"slug": TEXT, "parent": {"type": ["string", "null"]}, "where_ref": TEXT,
                 "ok_note": TEXT, "fail_note": TEXT, "out_tokens": {"anyOf": [
                     TEXT, {"type": "array", "items": TEXT}
                 ]}, "score": UNIT}, ("slug",)),
    "kge_link": ("Store a weighted, directed relationship between two keywords.",
                 {"src": TEXT, "dst": TEXT, "rel": {"enum": db.RELATIONS}, "weight": UNIT},
                 ("src", "dst", "rel", "weight")),
    "kge_learn_alias": ("Map recurring user phrasing to a keyword or output directive.",
                        {"phrase": TEXT, "kind": {"enum": ("kw", "out")}, "target": TEXT},
                        ("phrase", "kind", "target")),
    "kge_session_close": ("Save a compact session decision and decay untouched nodes.",
                          {"session_id": TEXT, "anchors": {"type": "array", "items": TEXT, "maxItems": 8},
                           "delta": TEXT}, ("session_id", "anchors", "delta")),
}


def list_tools():
    return [{"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": required, "additionalProperties": False
    }} for name, (description, properties, required) in TOOLS.items()]


def call_tool(cx, root, name, args):
    if name not in TOOLS:
        raise ValueError("Unknown tool")
    _, properties, required = TOOLS[name]
    if not isinstance(args, dict) or not set(required) <= args.keys() <= properties.keys():
        raise ValueError("Tool arguments do not match the input schema")
    if name == "kge_expand":
        node = graph.expand(cx, root, args["slug"])
        result = node._asdict()
        if node.stale:
            result["warning"] = graph.STALE
        return result
    with db.write(cx):
        if name == "kge_pin":
            slug = db.slug_id(args["slug"])
            existing = cx.execute("SELECT * FROM nodes WHERE slug=?", (slug,)).fetchone()
            fields = {field: existing[field] for field in ("parent", "where_ref", "ok_note",
                                                           "fail_note", "out_tokens", "score")} if existing else {}
            fields.update({key: value for key, value in args.items() if key != "slug"})
            if fields.get("parent") is not None:
                fields["parent"] = db.slug_id(fields["parent"])
            ref = fields.get("where_ref", "")
            if not isinstance(ref, str):
                raise ValueError("Invalid file reference")
            if ref:
                ref = db.path_ref(ref)
            revalidated = not existing or any(key in args for key in ("where_ref", "ok_note", "fail_note"))
            fields["git_hash"] = (graph.blob_hash(root, ref, time.monotonic() + graph.LOOKUP_SECONDS)
                                  if revalidated else existing["git_hash"])
            stored = db.upsert_node(cx, slug, **fields)
            if stored:
                db.rebalance(cx)
            return {"slug": slug, "stored": stored}
        if name == "kge_link":
            db.link(cx, **args)
            return {"linked": True}
        if name == "kge_learn_alias":
            return {"phrase": db.learn_alias(cx, **args)}
        session_id = args["session_id"]
        anchors = args["anchors"]
        if not isinstance(session_id, str) or not 1 <= len(session_id) <= 128:
            raise ValueError("Invalid session ID")
        if not isinstance(anchors, list) or len(anchors) > 8:
            raise ValueError("Expected up to eight keyword anchors")
        anchors = list(dict.fromkeys(db.slug_id(anchor) for anchor in anchors))
        delta = db.clean_text(args["delta"], 240)
        previous = cx.execute("SELECT anchors,delta FROM sessions WHERE session_id=?",
                              (session_id,)).fetchone()
        if previous and (previous["anchors"], previous["delta"]) == (" ".join(anchors), delta):
            return {"session_id": session_id, "turn": db.get_meta(cx, "turn", 0)}
        verifier.save_session(cx, session_id, anchors, delta)
        turn = verifier.decay(cx, anchors)
        return {"session_id": session_id, "turn": turn}


def rpc_error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def dispatch(cx, root, request):
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(
        request.get("method"), str
    ):
        return rpc_error(None, -32600, "Invalid Request")
    if "id" not in request:
        return None
    request_id = request["id"]
    if type(request_id) not in (str, int):
        return rpc_error(None, -32600, "Invalid request ID")
    method = request["method"]
    params = request.get("params", {})
    if not isinstance(params, dict):
        return rpc_error(request_id, -32602, "Invalid params")
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {"protocolVersion": version if version in VERSIONS else VERSIONS[0],
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "kge", "version": "2.0.0"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": list_tools()}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOLS:
            return rpc_error(request_id, -32602, "Unknown tool")
        try:
            payload = call_tool(cx, root, name, params.get("arguments", {}))
        except (ValueError, TypeError, sqlite3.IntegrityError) as error:
            result = {"content": [{"type": "text", "text": str(error)}], "isError": True}
        else:
            result = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                      "structuredContent": payload}
    else:
        return rpc_error(request_id, -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main():
    root = db.ROOT
    if len(sys.argv) > 1:
        import argparse

        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--root", type=Path, default=root)
        root = parser.parse_args().root.resolve()
    with closing(db.connect(root)) as cx:
        for line in sys.stdin:
            try:
                request = json.loads(line)
            except ValueError:
                response = rpc_error(None, -32700, "Parse error")
            else:
                try:
                    response = dispatch(cx, root, request)
                except (OSError, sqlite3.Error):
                    response = rpc_error(request.get("id"), -32603, "KGE storage error")
            if response is not None:
                print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
