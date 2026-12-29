"""Shared YAML tool entry points for the CLI, hooks and MCP."""

from contextlib import closing
from functools import lru_cache
import errno
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat

from . import db, distiller, recall, yaml_store

YAML_TOOLS = ("kge_recall", "kge_get", "kge_compress_session", "kge_link", "kge_alias")
MAX_SOURCE_BYTES = 8 * 1024 * 1024
TRANSCRIPT_PROBE_BYTES = 64 * 1024
HOOK_TRANSCRIPT_BYTES = 1024 * 1024
GIT_LINE_BYTES = 256 * 1024


def _open_regular_fd(path, *, max_bytes=MAX_SOURCE_BYTES):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f"Refusing to follow symlink: {path.name}") from error
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected a regular file: {path.name}")
        if max_bytes is not None and info.st_size > max_bytes:
            raise ValueError(f"Source file exceeds {max_bytes} byte limit")
        return fd
    except Exception:
        os.close(fd)
        raise


def _read_regular_file(path, *, max_bytes=MAX_SOURCE_BYTES):
    fd = _open_regular_fd(path, max_bytes=max_bytes)
    with os.fdopen(fd, "rb") as source:
        raw = source.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"Source file exceeds {max_bytes} byte limit")
    return raw.decode("utf-8", errors="replace")


def _transcript_tail(source):
    end = source.seek(0, os.SEEK_END)
    start = max(0, end - HOOK_TRANSCRIPT_BYTES)
    on_boundary = not start
    if start:
        source.seek(start - 1)
        on_boundary = source.read(1) == b"\n"
    source.seek(start)
    raw = source.read(end - start)
    if not on_boundary:
        raw = raw.partition(b"\n")[2]
    return raw.decode("utf-8-sig", errors="replace")


def _git_lines(stream, first):
    yield first.decode("utf-8-sig", errors="replace").rstrip("\r\n")
    while line := stream.readline(GIT_LINE_BYTES + 1):
        if len(line) > GIT_LINE_BYTES and not line.endswith(b"\n"):
            if not line.startswith((b"+", b"-", b" ")):
                raise ValueError("Git patch metadata line exceeds the input limit")
            # A generated file can put megabytes on a single diff line. Patch bodies are never saved.
            while line and not line.endswith(b"\n"):
                line = stream.readline(GIT_LINE_BYTES + 1)
            continue
        yield line.decode("utf-8", errors="replace").rstrip("\r\n")


def _has_symlink_below(base, target):
    try:
        rel = os.path.relpath(os.path.normpath(str(target)), str(base))
    except ValueError:
        return True
    if rel == ".." or rel.startswith(".." + os.sep):
        return True
    current = base
    for part in Path(rel).parts:
        if part in ("", "."):
            continue
        current = current / part
        if current.is_symlink():
            return True
    return False


def _transcript_matches_root(fd, root):
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        chunk = os.read(fd, TRANSCRIPT_PROBE_BYTES).decode("utf-8-sig", errors="replace")
    except OSError:
        return False
    for line in chunk.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        candidates = [record]
        payload = record.get("payload")
        if isinstance(payload, dict):
            candidates.append(payload)
        for obj in candidates:
            for field in ("cwd", "project", "project_path", "working_directory"):
                value = obj.get(field)
                if isinstance(value, str) and value:
                    candidate = Path(value)
                    if candidate.is_absolute():
                        try:
                            if candidate.resolve().is_relative_to(root):
                                return True
                        except (OSError, RuntimeError, ValueError):
                            continue
    return False


class Tools:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.store = yaml_store.Store(self.root / ".kge", root=self.root)

    def _read_source(self, source):
        if isinstance(source, Path):
            if source.is_symlink():
                raise ValueError("Refusing to follow symlink source path")
            path = source.resolve()
            ref = path.relative_to(self.root).as_posix() if path.is_relative_to(self.root) else ""
            return _read_regular_file(path), ref
        if not isinstance(source, str):
            raise ValueError("Expected a source path or text")
        if "\x00" in source:
            raise ValueError("Invalid NUL byte in source")
        if len(source.encode("utf-8", errors="replace")) > MAX_SOURCE_BYTES:
            raise ValueError(f"Source text exceeds {MAX_SOURCE_BYTES} byte limit")
        if "\n" not in source and "\r" not in source and 0 < len(source) < 1024:
            raw_path = Path(source)
            candidate = raw_path if raw_path.is_absolute() else self.root / source
            try:
                exists = os.path.lexists(candidate)
            except (OSError, ValueError):
                exists = False
            if exists:
                if candidate.is_dir() and not candidate.is_symlink():
                    return source, ""
                if _has_symlink_below(self.root, candidate):
                    try:
                        resolved = candidate.resolve()
                    except (OSError, RuntimeError) as error:
                        raise ValueError("Invalid source path") from error
                    if not resolved.is_relative_to(self.root):
                        raise ValueError("Source path must stay inside the repository")
                    raise ValueError("Refusing to follow symlink source path")
                resolved = candidate.resolve()
                if not resolved.is_relative_to(self.root):
                    raise ValueError("Source path must stay inside the repository")
                rel = PurePosixPath(resolved.relative_to(self.root).as_posix())
                if recall.is_secret_path(rel):
                    raise ValueError("Refusing to read secret or internal KGE file")
                return _read_regular_file(resolved), rel.as_posix()
        return source, ""

    def kge_recall(self, prompt, max_tokens=recall.DEFAULT_BUDGET, *, include_pins=True):
        hot, cold = self.store.load(), self.store.load(archive=True)
        memory = {section: cold[section] | hot[section] for section in yaml_store.SECTIONS}
        pins = {}
        if include_pins and isinstance(prompt, str):
            try:
                pins = self._recall_pins(prompt)
            except sqlite3.Error:
                # Older or unavailable SQLite stores do not prevent explicit YAML recall.
                pass
        return recall.recall(memory, prompt, self.root, max_tokens, pins=pins)

    def _recall_pins(self, prompt):
        from . import compiler, graph

        database = self.root / ".kge" / "memory.sqlite"
        if not database.is_file() or database.is_symlink():
            return {}
        scope = db.branch(self.root)
        with closing(db.connect(self.root)) as cx:
            compiled = compiler.compile_prompt(cx, prompt, scope, record_hits=False)
            keywords = [key for key in compiled.keywords if not key.startswith("hint:")][:recall.MAX_RESULTS]
            return {
                node.slug: {"where": node.where_ref, "ok": node.ok_note, "fail": node.fail_note,
                            "out": node.out_tokens, "stale": node.stale, "shifted": node.status == "SHIFTED"}
                for node in graph.activate(cx, self.root, keywords, scope=scope, read_only=True)
                if not node.slug.startswith("hint:")
            }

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
            return self._get_pin(keyword)
        sessions = {}
        for sid in node.get("sessions", ()):
            session = hot["sessions"].get(sid)
            if session is None:
                if cold is None:
                    cold = self.store.load(archive=True)
                session = cold["sessions"].get(sid)
            if session and session.get("delta"):
                sessions[sid] = session["delta"]
        return {"keyword": key, **node, "stale": False, "shifted": False,
                **recall.anchor_status(node, self.root), "sessions": sessions}

    def _get_pin(self, keyword):
        from . import graph

        database = self.root / ".kge" / "memory.sqlite"
        if not database.is_file() or database.is_symlink():
            return {}
        scope = db.branch(self.root)
        with closing(db.connect(self.root)) as cx:
            alias = cx.execute("""
                SELECT target FROM aliases WHERE phrase=? AND kind='kw' AND scope IN ('*',?)
                ORDER BY scope=? DESC LIMIT 1
            """, (db.normalize_phrase(keyword), scope, scope)).fetchone()
            key = alias["target"] if alias else keyword
            try:
                node = graph.expand(cx, self.root, key, scope, read_only=True)
            except ValueError:
                return {}
        if node.slug.startswith("hint:"):
            return {}
        return {"keyword": node.slug, "where": node.where_ref, "ok": node.ok_note, "fail": node.fail_note,
                "out": node.out_tokens, "stale": node.stale, "shifted": node.status == "SHIFTED", "source": "sqlite"}

    def kge_compress_session(self, session_id, source_path_or_text, *, final_message="", last_turn=False,
                             lock_timeout=None):
        raw, source = self._read_source(source_path_or_text)
        facts = distiller.distill(self.root, raw, final_message=final_message, last_turn=last_turn, source=source)
        return self._save_facts(session_id, facts, lock_timeout)

    def compress_stream(self, session_id, stream):
        first = stream.readline(GIT_LINE_BYTES + 1)
        if distiller.is_git_header(first.decode("utf-8-sig", errors="replace")):
            if len(first) > GIT_LINE_BYTES:
                raise ValueError("Git patch metadata line exceeds the input limit")
            facts = distiller.distill_git(self.root, _git_lines(stream, first))
            return self._save_facts(session_id, facts, None)
        raw = first + stream.read(MAX_SOURCE_BYTES + 1 - len(first))
        if len(raw) > MAX_SOURCE_BYTES:
            raise ValueError(f"Source text exceeds {MAX_SOURCE_BYTES} byte limit")
        return self.kge_compress_session(session_id, raw.decode("utf-8-sig", errors="replace"))

    def _save_facts(self, session_id, facts, lock_timeout):
        if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", session_id):
            raise ValueError("Expected a session ID of up to 128 letters, digits or punctuation (._:-)")
        keywords, aliases, timestamp, delta = facts
        if not keywords:
            return {"session_id": session_id, "keywords": 0}

        with self.store.edit(lock_timeout=lock_timeout) as (hot, cold):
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
                distiller.retain_notes(node, previous)
                if not node["where"]:
                    for field in ("where", "hash", "line_hash", "window_hash"):
                        node[field] = previous.get(field, "")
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

    def hook(self, event, name, *, lock_timeout=None):
        if not isinstance(event, dict) or event.get("hook_event_name", name) != name:
            raise ValueError("Unexpected hook payload")
        if name == "SessionStart":
            self.store.load()
        elif name == "UserPromptSubmit":
            memory = self.kge_recall(event.get("prompt", ""), include_pins=False)
            if memory != "{}":
                return {"hookSpecificOutput": {"hookEventName": name, "additionalContext": memory}}
        elif name == "Stop" and not event.get("stop_hook_active"):
            transcript = self._hook_transcript(event.get("transcript_path"))
            message = event.get("last_assistant_message")
            if not isinstance(message, str):
                message = ""
            if transcript or message:
                self.kge_compress_session(event.get("session_id"), (transcript or message) + "\n",
                                          final_message=message, last_turn=True, lock_timeout=lock_timeout)
        return {}

    def _hook_transcript(self, path):
        if not isinstance(path, str) or not path or "\x00" in path:
            return None
        raw_target = Path(path) if Path(path).is_absolute() else self.root / path
        try:
            if not os.path.lexists(raw_target):
                return None
            candidate = raw_target.resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
        claude_home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").resolve()
        allowed = (self.root, codex_home / "sessions", claude_home / "projects")
        matched_root = next((base for base in allowed if candidate.is_relative_to(base)), None)
        if matched_root is None or candidate.suffix != ".jsonl":
            return None
        if raw_target.is_symlink() or _has_symlink_below(matched_root, raw_target):
            return None
        try:
            fd = _open_regular_fd(candidate, max_bytes=None)
        except (OSError, ValueError):
            return None
        with os.fdopen(fd, "rb") as source:
            try:
                if matched_root != self.root and not _transcript_matches_root(fd, self.root):
                    return None
                return _transcript_tail(source)
            except OSError:
                return None


def _edge(node, target, relationship):
    targets = node.setdefault("links", {}).setdefault(relationship, [])
    if target not in targets:
        node["links"][relationship] = [*targets, target]


@lru_cache(maxsize=8)
def for_root(root):
    return Tools(root)
