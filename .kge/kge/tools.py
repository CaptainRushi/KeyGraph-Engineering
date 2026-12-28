"""Shared YAML tool entry points for the CLI, hooks and MCP."""

from functools import lru_cache
import os
from pathlib import Path
import re

from . import db, distiller, recall, yaml_store

YAML_TOOLS = ("kge_recall", "kge_get", "kge_compress_session", "kge_link", "kge_alias")


class Tools:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.store = yaml_store.Store(self.root / ".kge")

    def kge_recall(self, prompt, max_tokens=recall.DEFAULT_BUDGET):
        return recall.recall(self.store.load(), prompt, self.root, max_tokens)

    def kge_get(self, keyword):
        if not isinstance(keyword, str):
            raise ValueError("Expected a keyword")
        hot = self.store.load()
        cold = None
        key = keyword.casefold().strip().removeprefix("#")
        key = hot["aliases"].get(recall.normalize(key), key) if key not in hot["keywords"] else key
        node = hot["keywords"].get(key)
        if node is None:
            cold = self.store.load(archive=True)
            if key not in cold["keywords"]:
                key = cold["aliases"].get(recall.normalize(key), key)
            node = hot["keywords"].get(key) or cold["keywords"].get(key)
        if node is None:
            return {}
        sessions = {}
        for sid in node.get("sessions", ()):
            session = hot["sessions"].get(sid)
            if session is None:
                if cold is None:
                    cold = self.store.load(archive=True)
                session = cold["sessions"].get(sid)
            if session and session.get("delta"):
                sessions[sid] = session["delta"]
        return {"keyword": key, **node, "sessions": sessions}

    def kge_compress_session(self, session_id, source_path_or_text, *, final_message="", last_turn=False):
        if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", session_id):
            raise ValueError("Expected a session ID of up to 128 letters, digits or punctuation (._:-)")
        source = source_path_or_text
        if isinstance(source, Path):
            raw = source.read_text(encoding="utf-8", errors="replace")
        elif isinstance(source, str):
            raw = source
            if "\n" not in source and "\r" not in source and 0 < len(source) < 1024:
                candidate = self.root / source
                if candidate.is_file():
                    raw = candidate.read_text(encoding="utf-8", errors="replace")
        else:
            raise ValueError("Expected a source path or text")
        keywords, aliases, timestamp, delta = distiller.distill(
            self.root, raw, final_message=final_message, last_turn=last_turn
        )
        if not keywords:
            return {"session_id": session_id, "keywords": 0}

        with self.store.edit() as (hot, cold):
            prior = hot["sessions"].get(session_id) or cold["sessions"].get(session_id)
            if prior is None:
                hot["meta"]["turn_count"] += 1
            for key, node in keywords.items():
                previous = hot["keywords"].get(key) or cold["keywords"].get(key, {})
                session_ids = previous.get("sessions", ())
                node["sessions"] = list(dict.fromkeys([session_id, *session_ids]))
                edges = node["links"]
                node["links"] = previous.get("links", {}).copy()
                for relationship, targets in edges.items():
                    for target in targets:
                        _edge(node, target, relationship)
                node["out"] = list(dict.fromkeys([*node["out"], *previous.get("out", ())]))
                node["score"] = max(node["score"], previous.get("score", 0))
                for field in ("ok", "fail"):
                    node[field] = node[field] or previous.get(field, "")
                if not node["where"]:
                    node["where"] = previous.get("where", "")
                    node["hash"] = previous.get("hash", "")
                hot["keywords"][key] = node
            for phrase, key in aliases.items():
                old = hot["aliases"].get(phrase) or cold["aliases"].get(phrase)
                if old and old != key and (old in hot["keywords"] or old in cold["keywords"]):
                    _edge(hot["keywords"][key], old, "part_of")
                hot["aliases"].setdefault(phrase, old or key)
            previous_keys = prior.get("kws", ()) if prior else ()
            hot["sessions"][session_id] = {
                "ts": prior.get("ts", timestamp) if prior else timestamp,
                "kws": list(dict.fromkeys([*keywords, *previous_keys])),
                "delta": delta,
            }
        return {"session_id": session_id, "keywords": len(keywords)}

    def kge_link(self, src, dst, rel):
        if rel not in db.RELATIONS:
            raise ValueError("Unknown KeyGraph relationship")
        src, dst = db.slug_id(src), db.slug_id(dst)
        with self.store.edit() as (hot, cold):
            origin = hot["keywords"].get(src) or cold["keywords"].get(src)
            if origin is None or dst not in hot["keywords"] and dst not in cold["keywords"]:
                raise ValueError("Both keywords must exist")
            _edge(origin, dst, rel)
        return {"linked": True}

    def kge_alias(self, phrase, keyword):
        if not isinstance(phrase, str) or len(phrase) > 120:
            raise ValueError("Expected a phrase of up to 120 characters")
        if not distiller._short(phrase, 120):
            raise ValueError("Expected a visible phrase")
        phrase = recall.normalize(phrase)
        keyword = db.slug_id(keyword)
        if not phrase:
            raise ValueError("Expected a visible phrase")
        with self.store.edit() as (hot, cold):
            if keyword not in hot["keywords"] and keyword not in cold["keywords"]:
                raise ValueError("Unknown keyword")
            hot["aliases"][phrase] = keyword
        return {"phrase": phrase, "keyword": keyword}

    def hook(self, event, name):
        if not isinstance(event, dict) or event.get("hook_event_name", name) != name:
            raise ValueError("Unexpected hook payload")
        if name == "SessionStart":
            self.store.load()
        elif name == "UserPromptSubmit":
            memory = self.kge_recall(event.get("prompt", ""))
            if memory != "{}":
                return {"hookSpecificOutput": {"hookEventName": name, "additionalContext": memory}}
        elif name == "Stop" and not event.get("stop_hook_active"):
            transcript = self._hook_source(event.get("transcript_path"))
            message = event.get("last_assistant_message") or ""
            if transcript or message:
                self.kge_compress_session(event.get("session_id"), transcript or message,
                                          final_message=message, last_turn=True)
        return {}

    def _hook_source(self, path):
        if not isinstance(path, str) or not path:
            return None
        candidate = (self.root / path).resolve()
        codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
        claude_home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").resolve()
        allowed = (self.root, codex_home / "sessions", claude_home / "projects")
        if candidate.suffix == ".jsonl" and any(candidate.is_relative_to(root) for root in allowed):
            if candidate.is_file():
                return candidate
        return None


def _edge(node, target, relationship):
    targets = node.setdefault("links", {}).setdefault(relationship, [])
    if target not in targets:
        node["links"][relationship] = [*targets, target]


@lru_cache(maxsize=8)
def for_root(root):
    return Tools(root)
