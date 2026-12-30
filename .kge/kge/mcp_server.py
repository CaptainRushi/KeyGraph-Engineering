"""KGE's stdio MCP server. Each line is one JSON-RPC message."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import time

_source_script = not __package__
if _source_script:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "kge"

from . import __version__, db, graph, packer, project, verifier

YAML_TOOLS = (
    "kge_recall", "kge_get", "kge_save", "kge_label", "kge_labels",
    "kge_reindex", "kge_semantic_status", "kge_compress_session", "kge_link", "kge_alias",
)
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
TEXT = {"type": "string"}
STR_LIST = {"type": "array", "items": TEXT}
UNIT = {"type": "number", "minimum": 0, "maximum": 1}
MIN_BUDGET = packer.est_tokens(json.dumps({}))
BUDGET = {"type": "integer", "minimum": MIN_BUDGET, "maximum": 4096}
RESOURCES = [
    {
        "uri": "kge://keywords",
        "name": "KGE Keywords Directory",
        "description": "Compact directory of saved keywords, labels, and file anchors.",
        "mimeType": "text/plain",
    }
]
TOOLS = {
    "kge_expand": ("Read a node, inherited directives, live staleness and incident links.",
                   {"slug": TEXT, "max_tokens": BUDGET}, ("slug",)),
    "kge_expand_many": ("Read multiple nodes within one shared context budget.",
                        {"slugs": {"type": "array", "items": TEXT, "minItems": 1, "maxItems": 40},
                         "max_tokens": BUDGET}, ("slugs",)),
    "kge_pin": ("Store or update a verified decision or failed approach.",
                {"slug": TEXT, "parent": {"type": ["string", "null"]}, "where_ref": TEXT,
                 "ok_note": TEXT, "fail_note": TEXT, "out_tokens": {"anyOf": [
                     TEXT, {"type": "array", "items": TEXT}
                 ]}, "score": UNIT, "kind": {"enum": db.KINDS}, "scope": TEXT}, ("slug",)),
    "kge_link": ("Link two YAML keywords. Supply weight to link legacy SQLite pins.",
                 {"src": TEXT, "dst": TEXT, "rel": {"enum": db.RELATIONS}, "weight": UNIT},
                 ("src", "dst", "rel")),
    "kge_learn_alias": ("Map recurring user phrasing to a keyword or output directive.",
                        {"phrase": TEXT, "kind": {"enum": ("kw", "out")}, "target": TEXT},
                        ("phrase", "kind", "target")),
    "kge_session_close": ("Save a compact session decision and decay untouched nodes.",
                          {"session_id": TEXT, "anchors": {"type": "array", "items": TEXT, "maxItems": 8},
                           "delta": TEXT}, ("session_id", "anchors", "delta")),
    "kge_recall": ("Recall relevant decisions, failed approaches, labels, and pins within a YAML context budget.",
                   {"prompt": TEXT, "max_tokens": {"type": "integer", "minimum": 1, "maximum": 4096},
                    "labels": STR_LIST, "match_all": {"type": "boolean"}},
                   ("prompt",)),
    "kge_get": ("Read a keyword or pin with its full notes, labels, history, and live anchor status.",
                {"keyword": TEXT}, ("keyword",)),
    "kge_save": ("Save or update a short mnemonic keyword directly with ok/fail notes, anchor, labels, and aliases.",
                 {"keyword": TEXT, "ok": TEXT, "fail": TEXT, "where": TEXT,
                  "labels": STR_LIST, "aliases": STR_LIST, "kind": TEXT,
                  "replace_labels": {"type": "boolean"}, "score": UNIT},
                 ("keyword",)),
    "kge_label": ("Add, remove, or replace labels on a saved YAML keyword.",
                  {"keyword": TEXT, "action": {"enum": ["add", "rm", "set"]}, "labels": STR_LIST},
                  ("keyword", "action", "labels")),
    "kge_labels": ("List all labels with hot, archived, and SQLite counts.", {}, ()),
    "kge_reindex": ("Incrementally build or refresh semantic embeddings in SQLite.",
                    {"backend": {"enum": ["auto", "fastembed", "ollama", "openai", "none"]},
                     "model": TEXT, "allow_download": {"type": "boolean"}}, ()),
    "kge_semantic_status": ("Report semantic embedding backend, model, readiness state, and index counts.", {}, ()),
    "kge_compress_session": ("Distill a coding transcript, Git patch, Markdown decision log, or labeled facts.",
                             {"session_id": TEXT, "source_path_or_text": TEXT,
                              "keyword": TEXT, "labels": STR_LIST},
                             ("session_id", "source_path_or_text")),
    "kge_alias": ("Map a prompt phrase to a YAML keyword.",
                  {"phrase": TEXT, "keyword": TEXT}, ("phrase", "keyword")),
    "kge_graph_query": ("Trace callers, callees, impacted files, or tests in a local Graphify snapshot.",
                        {"symbol": TEXT, "kind": {"enum": ["callers", "callees", "tests", "impact"]},
                         "depth": {"type": "integer", "minimum": 1, "maximum": 6},
                         "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, ("symbol",)),
    "kge_work_save": ("Save or update progress, next action, blockers, and file anchors for a named task.",
                      {"task": TEXT, "goal": TEXT, "next_step": TEXT, "session_id": TEXT,
                       "progress": {"type": "array", "items": TEXT, "maxItems": 6},
                       "blockers": {"type": "array", "items": TEXT, "maxItems": 6},
                       "files": {"type": "array", "items": TEXT, "maxItems": 8},
                       "status": {"enum": ["open", "done"]},
                       "revision": {"type": "integer", "minimum": 1}}, ("task",)),
    "kge_work_resume": ("Read a checkpoint and recheck captured file anchors and verification receipts.",
                        {"task": TEXT}, ()),
    "kge_check_status": ("Find the verification receipt for an exact check without running it.",
                         {"argv": {"type": "array", "items": TEXT, "minItems": 1, "maxItems": 128},
                          "task": TEXT, "cwd": TEXT}, ("argv",)),
}


def list_tools():
    return [{"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": required, "additionalProperties": False
    }} for name, (description, properties, required) in TOOLS.items()]


def budgeted(nodes, limit, recalled):
    if type(limit) is not int or not MIN_BUDGET <= limit <= BUDGET["maximum"]:
        raise ValueError(f"Expected a max_tokens integer between {MIN_BUDGET} and {BUDGET['maximum']}")
    lines = []
    for node in nodes:
        for form in ("full", "terse", "pointer"):
            line = packer.memory_line(node, form)
            result = {"memory": "\n".join([*lines, line])}
            wire = json.dumps(result, ensure_ascii=False)
            if packer.est_tokens(wire) <= limit:
                lines.append(line)
                recalled.append(node.slug)
                break
    return {"memory": "\n".join(lines)} if lines else {}


def call_tool(cx, root, name, args):
    if name not in TOOLS:
        raise ValueError("Unknown tool")
    _, properties, required = TOOLS[name]
    if not isinstance(args, dict) or not set(required) <= args.keys() <= properties.keys():
        raise ValueError("Tool arguments do not match the input schema")
    if name in YAML_TOOLS and "weight" not in args:
        try:
            from . import tools
        except ModuleNotFoundError as error:
            if error.name == "yaml":
                raise ValueError(
                    "PyYAML is required for YAML memory tools: python3 -m pip install -r .kge/requirements.txt"
                ) from error
            raise
        client = tools.for_root(root)
        if name == "kge_recall":
            value = client.kge_recall(**args, allow_semantic_load=True)
            return {"memory": value}
        if name == "kge_save":
            call_args = dict(args)
            if "labels" in call_args:
                call_args["labels_list"] = call_args.pop("labels")
            return client.kge_save(**call_args)
        if name == "kge_label":
            return client.kge_label(args["keyword"], args["action"], args["labels"])
        return getattr(client, name)(**args)
    if cx is None:
        with closing(db.connect(root)) as connection:
            result = call_tool(connection, root, name, args)
            db.maintain(connection, root)
            return result
    scope = db.branch(root)
    if name in ("kge_work_save", "kge_work_resume"):
        from . import work

        action = work.save if name == "kge_work_save" else work.resume
        return action(cx, Path(root).resolve(), **args)
    if name == "kge_check_status":
        from . import verification

        return verification.status(cx, Path(root).resolve(), **args)
    if name == "kge_graph_query":
        from . import source_graph

        return source_graph.query(cx, scope, **args)
    if name == "kge_expand":
        node = graph.expand(cx, root, args["slug"], scope)
        if "max_tokens" in args:
            recalled = []
            payload = budgeted((node,), args["max_tokens"], recalled)
            cx.executemany("UPDATE nodes SET recall_hits=recall_hits+1 WHERE slug=?", ((slug,) for slug in recalled))
            return payload
        cx.execute("UPDATE nodes SET recall_hits=recall_hits+1 WHERE slug=?", (node.slug,))
        result = node._asdict()
        result["recall_hits"] += 1
        for key in ("ok_note", "fail_note"):
            result[key] = packer.safe_field(result[key])
        result["where_ref"] = packer.safe_path(node.where_ref)
        result["coupled"] = tuple(packer.safe_path(path) for path in node.coupled)
        if node.stale:
            result["warning"] = graph.STALE
        return result
    if name == "kge_expand_many":
        slugs = args["slugs"]
        if not isinstance(slugs, list) or not 1 <= len(slugs) <= 40:
            raise ValueError("Expected one to forty keyword slugs")
        hashes = {}
        nodes = [graph.expand(cx, root, slug, scope, hashes=hashes)
                 for slug in dict.fromkeys(map(db.slug_id, slugs))]
        recalled = []
        payload = budgeted(nodes, args.get("max_tokens", packer.DEFAULT_CAP), recalled)
        with db.write(cx):
            cx.executemany("UPDATE nodes SET recall_hits=recall_hits+1 WHERE slug=?", ((slug,) for slug in recalled))
        return payload
    with db.write(cx):
        if name == "kge_pin":
            slug = db.slug_id(args["slug"])
            existing = cx.execute("SELECT * FROM nodes WHERE slug=?", (slug,)).fetchone()
            fields = {field: existing[field] for field in (
                "parent", "where_ref", "out_tokens", "score", "kind", "scope", "err_sig",
                "git_hash", "line_hash", "window_hash"
            )} if existing else {}
            if existing:
                fields["ok_note"], fields["fail_note"] = db.notes(existing)
            fields.update({key: value for key, value in args.items() if key != "slug"})
            if fields.get("parent") is not None:
                fields["parent"] = db.slug_id(fields["parent"])
            ref = fields.get("where_ref", "")
            if not isinstance(ref, str):
                raise ValueError("Invalid file reference")
            if ref:
                ref = db.path_ref(ref)
            revalidated = not existing or any(key in args for key in ("where_ref", "ok_note", "fail_note"))
            if revalidated:
                fields["git_hash"], fields["line_hash"], fields["window_hash"] = graph.anchor_hashes(
                    root, ref, time.monotonic() + graph.LOOKUP_SECONDS
                )
            stored = db.upsert_node(cx, slug, **fields)
            if stored:
                db.rebalance(cx)
            return {"slug": slug, "stored": stored}
        if name == "kge_link":
            db.link(cx, **args)
            return {"linked": True}
        if name == "kge_learn_alias":
            return {"phrase": db.learn_alias(cx, **args, scope=scope or "*")}
        session_id = args["session_id"]
        anchors = args["anchors"]
        if not isinstance(session_id, str) or not 1 <= len(session_id) <= 128:
            raise ValueError("Invalid session ID")
        if not isinstance(anchors, list) or len(anchors) > 8:
            raise ValueError("Expected up to eight keyword anchors")
        anchors = list(dict.fromkeys(db.slug_id(anchor) for anchor in anchors))
        delta = db.clean_text(args["delta"], 240)
        session_scope = scope or "*"
        previous = cx.execute("SELECT anchors,delta,scope FROM sessions WHERE session_id=?",
                              (session_id,)).fetchone()
        if previous and (previous["anchors"], previous["delta"], previous["scope"] or "*") == (
            " ".join(anchors), delta, session_scope
        ):
            return {"session_id": session_id, "turn": db.get_meta(cx, "turn", 0)}
        verifier.save_session(cx, session_id, anchors, delta, session_scope)
        turn = verifier.decay(cx, anchors, scope)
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
        result = {
            "protocolVersion": version if version in VERSIONS else VERSIONS[0],
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "kge", "version": __version__},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": list_tools()}
    elif method == "resources/list":
        result = {"resources": RESOURCES}
    elif method == "resources/read":
        uri = params.get("uri")
        if uri != "kge://keywords":
            return rpc_error(request_id, -32002, "Resource not found")
        try:
            from . import tools

            text = tools.for_root(root).kge_directory()
        except ModuleNotFoundError as error:
            if error.name == "yaml":
                return rpc_error(request_id, -32603, "PyYAML is required for kge://keywords")
            raise
        except (OSError, ValueError, sqlite3.Error) as error:
            return rpc_error(request_id, -32603, str(error))
        result = {"contents": [{"uri": uri, "mimeType": "text/plain", "text": text}]}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOLS:
            return rpc_error(request_id, -32602, "Unknown tool")
        try:
            payload = call_tool(cx, root, name, params.get("arguments", {}))
        except (ValueError, TypeError, sqlite3.IntegrityError) as error:
            result = {"content": [{"type": "text", "text": str(error)}], "isError": True}
        else:
            result = {"content": [{"type": "text", "text": payload.get("memory", json.dumps(payload, ensure_ascii=False))}],
                      "structuredContent": payload}
    else:
        return rpc_error(request_id, -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main(default_root=None):
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=default_root)
    args = parser.parse_args()
    try:
        root = project.resolve(args.root)
    except (OSError, ValueError) as error:
        parser.exit(1, f"KGE: {error}\n")
    for line in sys.stdin.buffer:
        try:
            request = json.loads(line)
        except ValueError:
            response = rpc_error(None, -32700, "Parse error")
        else:
            try:
                response = dispatch(None, root, request)
            except (OSError, sqlite3.Error):
                response = rpc_error(request.get("id"), -32603, "KGE storage error")
        if response is not None:
            print(json.dumps(response), flush=True)


if __name__ == "__main__":
    raise SystemExit(main(db.ROOT if _source_script else None))
