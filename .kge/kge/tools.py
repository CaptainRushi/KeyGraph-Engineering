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
import sys
import time

from . import db, distiller, recall, yaml_store

YAML_TOOLS = ("kge_recall", "kge_get", "kge_compress_session", "kge_link", "kge_alias")
MAX_SOURCE_BYTES = 8 * 1024 * 1024
TRANSCRIPT_PROBE_BYTES = 64 * 1024
_EXPLICIT_TAG = re.compile(
    r"(?:^|(?<=[\s(\[{,]))#([A-Za-z0-9][A-Za-z0-9_-]*(?::[A-Za-z0-9][A-Za-z0-9_-]*)*)(?=$|[\s.,;:!?)\]}])"
)
_KEYWORD_LABEL = re.compile(
    r"^(?:keyword|slug|key)\s*:\s*#?([A-Za-z0-9][A-Za-z0-9_-]*(?::[A-Za-z0-9][A-Za-z0-9_-]*)*)\s*$",
    re.I,
)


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
        if info.st_size > max_bytes:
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
        chunk = os.read(fd, TRANSCRIPT_PROBE_BYTES).decode("utf-8", errors="replace")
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
            return _read_regular_file(source)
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
                    return source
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
                if _is_sensitive_source(rel):
                    raise ValueError("Refusing to read secret or internal KGE file")
                return _read_regular_file(resolved)
        return source

    def kge_recall(self, prompt, max_tokens=recall.DEFAULT_BUDGET, *, include_pins=True):
        memory = self.store.load()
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
        with closing(db.connect(self.root)) as cx:
            if cx.execute("SELECT 1 FROM nodes LIMIT 1").fetchone() is None:
                return {}
            scope = db.branch(self.root)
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

    def _record_revisions(self, revisions, *, session_id=None, default_reason="", storage_warning=None):
        """Record YAML mutations/evictions in SQLite memory_revisions outside memory.lock."""
        if not revisions and not storage_warning:
            return []
        evicted = [rev for rev in revisions if rev.get("reason") == "cold_limit_eviction"]
        if evicted:
            sample = ", ".join(rev["keyword"] for rev in evicted[:5])
            sys.stderr.write(
                f"KGE warning: archive.yaml exceeded COLD_LIMIT ({yaml_store.COLD_LIMIT}); "
                f"evicted {len(evicted)} oldest entries ({sample}); preserved in SQLite memory_revisions\n"
            )
        if storage_warning:
            sys.stderr.write(f"KGE warning: {storage_warning}; preserved history in SQLite\n")

        durable_write = getattr(db, "durable_write", None)
        record_rev = getattr(db, "record_memory_revision", None)
        ensure_session = getattr(db, "ensure_session_row", None)
        if durable_write is None or record_rev is None:
            return []

        capture = None
        try:
            from . import capture as _capture
            capture = _capture
        except ImportError:
            pass

        recorded = []
        now = time.time()
        try:
            with closing(db.connect(self.root)) as cx:
                with durable_write(cx):
                    if session_id and ensure_session is not None:
                        ensure_session(cx, session_id, started_at=now)
                    event_id = None
                    if storage_warning and capture is not None:
                        target_sid = session_id or f"kge-yaml-{int(now)}"
                        if ensure_session is not None:
                            ensure_session(cx, target_sid, started_at=now)
                        summary, _ = capture.scrub_text(
                            f"YAML storage limit prevented compact view update: {storage_warning} "
                            f"({len(revisions)} revisions preserved in SQLite)"
                        )
                        evt = capture.record_event(
                            cx, self.root, target_sid, "capture_error",
                            summary=summary,
                            payload={
                                "reason": "yaml_storage_limit",
                                "revision_count": len(revisions),
                                "evicted_count": len(evicted),
                            },
                            timestamp=now, durable=False,
                        )
                        event_id = evt.get("event_id")
                    for rev in revisions:
                        change_type = rev.get("change_type", "update")
                        if change_type not in ("create", "update", "delete", "archive", "revive", "import"):
                            change_type = "update"
                        prev = rev.get("previous")
                        curr = rev.get("new")
                        if capture is not None:
                            if prev is not None:
                                prev, _ = capture.scrub_value(prev)
                            if curr is not None:
                                curr, _ = capture.scrub_value(curr)
                        reason = rev.get("reason") or default_reason
                        if (
                            not rev.get("reason")
                            and change_type == "update"
                            and isinstance(prev, dict)
                            and isinstance(curr, dict)
                            and prev.get("ok")
                            and curr.get("ok")
                            and prev.get("ok") != curr.get("ok")
                        ):
                            reason = "superseded_decision"
                        if storage_warning:
                            reason = f"yaml_limit_overflow:{reason}" if reason else "yaml_limit_overflow"
                        if capture is not None and reason:
                            reason, _ = capture.scrub_text(reason, limit=200)
                        rev_id = record_rev(
                            cx, "yaml", rev["keyword"], change_type,
                            scope="*",
                            previous=prev,
                            new=curr,
                            reason=reason,
                            session_id=session_id,
                            event_id=event_id,
                            timestamp=now,
                        )
                        recorded.append(rev_id)
        except (sqlite3.Error, OSError) as error:
            sys.stderr.write(f"KGE warning: failed to record SQLite memory revisions: {error}\n")
        return recorded

    def _maybe_backup(self):
        try:
            from . import backup
        except ImportError:
            return
        fn = getattr(backup, "maybe_daily_backup", None)
        if fn is None:
            return
        try:
            fn(self.root)
        except Exception as error:
            sys.stderr.write(f"KGE warning: daily backup failed: {error}\n")

    def kge_compress_session(self, session_id, source_path_or_text, *, final_message="", last_turn=False,
                             lock_timeout=None):
        if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", session_id):
            raise ValueError("Expected a session ID of up to 128 letters, digits or punctuation (._:-)")
        raw = self._read_source(source_path_or_text)
        keywords, aliases, timestamp, delta = distiller.distill(
            self.root, raw, final_message=final_message, last_turn=last_turn
        )
        if not keywords:
            return {"session_id": session_id, "keywords": 0}
        explicit_label = _extract_keyword_label(raw, final_message)

        revisions = []
        try:
            with self.store.edit(lock_timeout=lock_timeout, changes_out=revisions) as (hot, cold):
                existing_keywords = hot["keywords"].keys() | cold["keywords"].keys()
                existing_aliases = {**cold["aliases"], **hot["aliases"]}
                keywords, remap = _resolve_keyword_targets(
                    keywords, existing_keywords, existing_aliases, explicit_label=explicit_label
                )
                if remap:
                    aliases = {
                        phrase: remap.get(target, target)
                        for phrase, target in aliases.items()
                    }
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
                            mapped = remap.get(target, target)
                            if mapped != key:
                                _edge(node, mapped, relationship)
                    node["out"] = list(dict.fromkeys([*node["out"], *previous.get("out", ())]))
                    node["score"] = max(node["score"], previous.get("score", 0))
                    for field in ("ok", "fail"):
                        node[field] = node[field] or previous.get(field, "")
                    if not node["where"]:
                        for field in ("where", "hash", "line_hash", "window_hash"):
                            node[field] = previous.get(field, "")
                    hot["keywords"][key] = node
                for phrase, key in aliases.items():
                    if key not in hot["keywords"] and key not in cold["keywords"]:
                        continue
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
        except yaml_store.StorageLimitError as error:
            self._record_revisions(
                error.revisions, session_id=session_id,
                default_reason="kge_compress_session", storage_warning=str(error),
            )
            self._maybe_backup()
            return {
                "session_id": session_id,
                "keywords": len(keywords),
                "warning": str(error),
                "preserved_in_sqlite": True,
            }
        self._record_revisions(revisions, session_id=session_id, default_reason="kge_compress_session")
        self._maybe_backup()
        return {"session_id": session_id, "keywords": len(keywords)}

    def kge_link(self, src, dst, rel):
        if rel not in db.RELATIONS:
            raise ValueError("Unknown KeyGraph relationship")
        src, dst = db.slug_id(src), db.slug_id(dst)
        revisions = []
        try:
            with self.store.edit(changes_out=revisions) as (hot, cold):
                origin = hot["keywords"].get(src) or cold["keywords"].get(src)
                if origin is None or dst not in hot["keywords"] and dst not in cold["keywords"]:
                    raise ValueError("Both keywords must exist")
                _edge(origin, dst, rel)
        except yaml_store.StorageLimitError as error:
            self._record_revisions(
                error.revisions, default_reason=f"kge_link:{rel}", storage_warning=str(error),
            )
            self._maybe_backup()
            return {"linked": False, "warning": str(error), "preserved_in_sqlite": True}
        self._record_revisions(revisions, default_reason=f"kge_link:{rel}")
        self._maybe_backup()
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
        revisions = []
        try:
            with self.store.edit(changes_out=revisions) as (hot, cold):
                if keyword not in hot["keywords"] and keyword not in cold["keywords"]:
                    raise ValueError("Unknown keyword")
                hot["aliases"][phrase] = keyword
        except yaml_store.StorageLimitError as error:
            self._record_revisions(
                error.revisions, default_reason="kge_alias", storage_warning=str(error),
            )
            self._maybe_backup()
            return {
                "phrase": phrase,
                "keyword": keyword,
                "warning": str(error),
                "preserved_in_sqlite": True,
            }
        self._record_revisions(revisions, default_reason="kge_alias")
        self._maybe_backup()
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
            transcript = self._hook_source(event.get("transcript_path"))
            message = event.get("last_assistant_message") or ""
            if transcript or message:
                self.kge_compress_session(event.get("session_id"), transcript or message,
                                          final_message=message, last_turn=True, lock_timeout=lock_timeout)
        return {}

    def _hook_source(self, path):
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
            fd = _open_regular_fd(candidate)
        except (OSError, ValueError):
            return None
        try:
            if matched_root != self.root and not _transcript_matches_root(fd, self.root):
                return None
        finally:
            os.close(fd)
        return candidate


def _extract_explicit_tags(text):
    if not isinstance(text, str) or "#" not in text:
        return []
    tags = []
    for match in _EXPLICIT_TAG.finditer(text):
        tag = match.group(1).casefold()
        if any("a" <= ch <= "z" for ch in tag) and re.fullmatch(db.SLUG, tag):
            if tag not in tags:
                tags.append(tag)
    return tags


def _scan_label_lines(text):
    if not isinstance(text, str) or not text:
        return ""
    cleaned = distiller.PRIVATE_TAG.sub("", text)
    fence = None
    skip = False
    found = ""
    for raw in cleaned.splitlines():
        line = raw.strip()
        if fence:
            if line.startswith(fence):
                fence = None
            continue
        if line.startswith(("```", "~~~")):
            fence = line[:3]
            continue
        if raw.startswith(("    ", "\t")):
            continue
        line = re.sub(r"^(?:[-*]\s+|\d+\.\s+)", "", line).lstrip("# ")
        line = re.sub(r"^\*\*([^*]+)\*\*", r"\1", line)
        if distiller.NOISE.match(line) or distiller.PRIVATE_FIELD.search(line) or distiller.PRIVATE_MARKER.search(line):
            skip = True
            continue
        if skip:
            continue
        match = _KEYWORD_LABEL.fullmatch(line)
        if match:
            candidate = match.group(1).casefold()
            if any("a" <= ch <= "z" for ch in candidate) and re.fullmatch(db.SLUG, candidate):
                found = candidate
    return found


def _extract_keyword_label(raw, final_message=""):
    found = ""
    if isinstance(raw, str) and raw.strip():
        lines = raw.splitlines()
        first = next((line.lstrip() for line in lines if line.strip()), "")
        if first.startswith("{"):
            for line in lines:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                kind = record.get("type")
                payload = record.get("payload")
                texts = []
                if kind == "event_msg" and isinstance(payload, dict):
                    if payload.get("type") == "agent_message" and payload.get("phase") in (None, "final", "final_answer"):
                        texts.append(payload.get("message"))
                elif kind == "response_item" and isinstance(payload, dict) and payload.get("type") == "message":
                    if payload.get("role") == "assistant" and payload.get("phase") in (None, "final", "final_answer"):
                        content = payload.get("content", [])
                        if isinstance(content, str):
                            texts.append(content)
                        elif isinstance(content, list):
                            for item in content:
                                if isinstance(item, dict) and item.get("type") in ("text", "output_text"):
                                    texts.append(item.get("text"))
                elif kind in ("assistant", "message"):
                    message = record.get("message", record)
                    if isinstance(message, dict) and message.get("role") == "assistant":
                        content = message.get("content", [])
                        if isinstance(content, str):
                            texts.append(content)
                        elif isinstance(content, list):
                            for item in content:
                                if isinstance(item, dict) and item.get("type") in ("text", "output_text"):
                                    texts.append(item.get("text"))
                for text in texts:
                    label = _scan_label_lines(text)
                    if label:
                        found = label
        else:
            found = _scan_label_lines(raw) or found
    if final_message:
        found = _scan_label_lines(final_message) or found
    return found


def _find_unique_existing_slug(text, existing_keywords):
    if not text or not existing_keywords:
        return ""
    lowered = text.casefold()
    matches = []
    for candidate in existing_keywords:
        if len(candidate) < 5 or ("-" not in candidate and ":" not in candidate):
            continue
        if candidate not in lowered:
            continue
        if re.search(rf"(?<![a-z0-9_:-]){re.escape(candidate)}(?![a-z0-9_:-])", lowered):
            matches.append(candidate)
    return matches[0] if len(matches) == 1 else ""


def _merge_distilled_node(base, incoming):
    merged = base.copy()
    if incoming.get("where"):
        for field in ("where", "hash", "line_hash", "window_hash"):
            if field in incoming:
                merged[field] = incoming[field]
    for field in ("ok", "fail"):
        merged[field] = incoming.get(field) or base.get(field, "")
    merged["out"] = list(dict.fromkeys([*incoming.get("out", ()), *base.get("out", ())]))
    merged["score"] = max(base.get("score", 0), incoming.get("score", 0))
    links = {rel: list(targets) for rel, targets in base.get("links", {}).items()}
    merged["links"] = links
    for relationship, targets in incoming.get("links", {}).items():
        for target in targets:
            _edge(merged, target, relationship)
    merged["sessions"] = list(dict.fromkeys([*incoming.get("sessions", ()), *base.get("sessions", ())]))
    return merged


def _resolve_keyword_targets(keywords, existing_keywords, existing_aliases, *, explicit_label=""):
    resolved = {}
    remap = {}
    single = len(keywords) == 1
    for key, node in keywords.items():
        target = key
        if key not in existing_keywords and (single or not node.get("where")):
            if explicit_label:
                mapped_label = explicit_label
                if explicit_label not in existing_keywords:
                    alias_target = existing_aliases.get(recall.normalize(explicit_label))
                    if alias_target in existing_keywords:
                        mapped_label = alias_target
                target = mapped_label
            else:
                tags = _extract_explicit_tags(node.get("ok", "")) or _extract_explicit_tags(node.get("fail", ""))
                chosen = ""
                for tag in tags:
                    if tag in existing_keywords:
                        chosen = tag
                        break
                    alias_target = existing_aliases.get(recall.normalize(tag))
                    if alias_target in existing_keywords:
                        chosen = alias_target
                        break
                if not chosen and tags:
                    chosen = tags[0]
                if not chosen and not node.get("where"):
                    chosen = _find_unique_existing_slug(
                        f"{node.get('ok', '')} {node.get('fail', '')}", existing_keywords
                    )
                if chosen:
                    target = chosen
        if target != key:
            remap[key] = target
        if target in resolved:
            resolved[target] = _merge_distilled_node(resolved[target], node)
        else:
            resolved[target] = node
    return resolved, remap


def _is_sensitive_source(rel):
    if recall.is_secret_path(rel):
        return True
    try:
        from . import capture
    except ImportError:
        return False
    checker = getattr(capture, "is_sensitive_file", None)
    if checker is None:
        return False
    try:
        return bool(checker(rel.as_posix() if hasattr(rel, "as_posix") else str(rel)))
    except Exception:
        return False


def _edge(node, target, relationship):
    targets = node.setdefault("links", {}).setdefault(relationship, [])
    if target not in targets:
        node["links"][relationship] = [*targets, target]


@lru_cache(maxsize=8)
def for_root(root):
    return Tools(root)
