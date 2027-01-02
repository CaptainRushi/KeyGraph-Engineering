"""Shared YAML tool entry points for the CLI, hooks and MCP."""

from contextlib import closing
from functools import cached_property, lru_cache
import errno
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import sys
import time

from . import db, distiller, graph, labels, project, project_sessions, recall, yaml_store

YAML_TOOLS = (
    "kge_recall", "kge_get", "kge_save", "kge_label", "kge_labels",
    "kge_reindex", "kge_semantic_status", "kge_compress_session", "kge_link", "kge_alias",
)
MAX_SOURCE_BYTES = 8 * 1024 * 1024
TRANSCRIPT_PROBE_BYTES = 64 * 1024
HOOK_TRANSCRIPT_BYTES = 1024 * 1024
GIT_LINE_BYTES = 256 * 1024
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


def _session_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
        raise ValueError("Expected a session ID of up to 128 letters, digits or punctuation (._:-)")
    return value


def _remember_session(hot, cold, sid, keys, timestamp, delta):
    """Publish sessions and their keyword references under the same YAML lock."""
    prior = hot["sessions"].get(sid) or cold["sessions"].get(sid)
    if prior is None:
        hot["meta"]["turn_count"] += 1
    prior = prior or {}
    hot["sessions"][sid] = {
        "ts": prior.get("ts", timestamp),
        "kws": list(dict.fromkeys([*keys, *prior.get("kws", ())])),
        "delta": delta,
    }
    for key in keys:
        node = hot["keywords"][key]
        node["sessions"] = list(dict.fromkeys([sid, *node.get("sessions", ())]))


class Tools:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.ranking = recall.RankingCache()
        self.store = yaml_store.Store(self.root / ".kge", root=self.root)
        primary = project.primary_worktree(self.root)
        self.shared = yaml_store.Store(primary / ".kge", root=primary) if primary else None

    @cached_property
    def project_sessions(self):
        return project_sessions.Index(self.root, cached=True)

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
                if _is_sensitive_source(rel):
                    raise ValueError("Refusing to read secret or internal KGE file")
                return _read_regular_file(resolved), rel.as_posix()
        return source, ""

    def _layers(self):
        """Overlay primary YAML notes for reads only. Local names always win."""
        hot, cold = self.store.load_pair()
        if self.shared is None or not project_sessions.enabled():
            return hot, cold
        try:
            shared_hot, shared_cold = self.shared.load_pair()
        except (OSError, ValueError, RuntimeError):
            print("KGE: primary project memory unavailable, using local memory", file=sys.stderr)
            return hot, cold

        local_keys = hot["keywords"].keys() | cold["keywords"].keys()
        local_aliases = hot["aliases"].keys() | cold["aliases"].keys()
        shared = shared_cold["keywords"] | shared_hot["keywords"]
        visible = {
            key for key, node in shared.items()
            if key not in local_keys and recall.normalize(key) not in local_aliases
            and not {"private", "worktree-only"}.intersection(node.get("labels", ()))
        }

        def overlay(local, inherited):
            keywords = dict(local["keywords"])
            for key, node in inherited["keywords"].items():
                if key not in visible:
                    continue
                # Sessions, directives and revision history belong to the source checkout.
                fields = ("ok", "fail", "where", "hash", "line_hash", "window_hash", "labels", "score", "superseded")
                entry = {field: node[field] for field in fields if field in node}
                links = {rel: [v for v in values if v in visible or v in local_keys]
                         for rel, values in node.get("links", {}).items()}
                keywords[key] = dict(entry, links=links, sessions=[], out=[], source="primary")
            aliases = {phrase: target for phrase, target in inherited["aliases"].items()
                       if target in visible and phrase not in local_aliases and phrase not in local_keys}
            return {**local, "keywords": keywords, "aliases": aliases | local["aliases"]}

        return overlay(hot, shared_hot), overlay(cold, shared_cold)

    def _all_memory(self, *, local_only=False):
        if local_only:
            hot, cold = self.store.load_pair()
        else:
            hot, cold = self._layers()
        return {section: cold[section] | hot[section] for section in yaml_store.SECTIONS}

    def _semantic_hits(self, prompt, *, allowed_keys=None, allow_load=False, min_cosine=None, cx=None):
        database = self.root / ".kge" / "memory.sqlite"
        if not database.is_file() or database.is_symlink():
            return None
        from . import embeddings, semantic_index

        embedder = embeddings.get_backend(self.root, allow_download=False, allow_load=allow_load)
        if embedder is None:
            return None
        cleaned_prompt, _ = labels.extract_filters(prompt[:8192])

        def _query(conn):
            try:
                has_rows = conn.execute(
                    "SELECT 1 FROM memory_embeddings WHERE model_id=? AND source='yaml' LIMIT 1",
                    (embedder.model_id,),
                ).fetchone()
            except sqlite3.OperationalError:
                return None
            if not has_rows:
                return None
            return semantic_index.search(
                conn,
                cleaned_prompt,
                embedder,
                source="yaml",
                limit=12,
                min_cosine=embeddings.configured_min_cosine(self.root, min_cosine=min_cosine),
                allowed_keys=allowed_keys,
            )

        if cx is not None:
            return _query(cx)
        with closing(db.connect(self.root)) as conn:
            return _query(conn)

    def _sync_embedding(self, key, node, aliases=()):
        database = self.root / ".kge" / "memory.sqlite"
        if not database.is_file() or database.is_symlink():
            return
        try:
            from . import embeddings, semantic_index

            backend, model_id = embeddings.configured(self.root)
            if backend == "none" or not embeddings.is_warm(backend, model_id):
                return
            embedder = embeddings.get_backend(self.root, allow_download=False, allow_load=False)
            if embedder is None:
                return
            text = semantic_index.build_text(key, node, aliases)
            with closing(db.connect(self.root)) as cx:
                semantic_index.upsert_single(cx, "yaml", key, text, embedder)
        except (OSError, ValueError, sqlite3.Error, RuntimeError):
            pass

    def _connect_readonly(self, database):
        # Skip WAL transitions and schema migrations on the hot recall path.
        cx = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=5)
        cx.row_factory = sqlite3.Row
        return cx

    def kge_recall(
        self,
        prompt,
        max_tokens=recall.DEFAULT_BUDGET,
        *,
        include_pins=True,
        labels=None,
        match_all=False,
        use_semantic=None,
        allow_semantic_load=False,
        min_cosine=None,
    ):
        memory = self._all_memory()
        pins = {}
        semantic_hits = None
        database = self.root / ".kge" / "memory.sqlite"
        want_pins = include_pins and isinstance(prompt, str)
        want_sem = isinstance(prompt, str) and use_semantic is not False
        cx = None
        if (want_pins or want_sem) and database.is_file() and not database.is_symlink():
            try:
                cx = self._connect_readonly(database)
            except sqlite3.Error:
                pass
        try:
            if cx is not None and want_pins:
                try:
                    pins = self._recall_pins(prompt, cx=cx)
                except sqlite3.Error:
                    # Older or unavailable SQLite stores do not prevent explicit YAML recall.
                    pass
            if cx is not None and want_sem:
                try:
                    from . import labels as label_mod

                    allowed = None
                    bounded = prompt if len(prompt) <= 8192 else prompt[:4096] + "\n" + prompt[-4096:]
                    _, inline_req = label_mod.extract_filters(bounded)
                    explicit_req = tuple(label_mod.clean_labels(labels, strict=False)) if labels else ()
                    req = tuple(dict.fromkeys((*inline_req, *explicit_req)))
                    if req:
                        allowed = {
                            key for key, node in memory["keywords"].items()
                            if label_mod.matches(node.get("labels", ()), req, match_all=match_all)
                        }
                    semantic_hits = self._semantic_hits(
                        bounded,
                        allowed_keys=allowed,
                        allow_load=bool(allow_semantic_load or use_semantic),
                        min_cosine=min_cosine,
                        cx=cx,
                    )
                except (OSError, ValueError, sqlite3.Error, RuntimeError):
                    semantic_hits = None
            for key in pins:
                if memory["keywords"].get(key, {}).get("source") == "primary":
                    del memory["keywords"][key]
            return recall.recall(
                memory,
                prompt,
                self.root,
                max_tokens,
                pins=pins,
                semantic_hits=semantic_hits,
                label_filter=labels,
                match_all=match_all,
                project_history=self.project_sessions, ranking=self.ranking, connection=cx,
            )
        finally:
            if cx is not None:
                cx.close()

    def _recall_pins(self, prompt, *, cx=None):
        from . import compiler

        if cx is None:
            database = self.root / ".kge" / "memory.sqlite"
            if not database.is_file() or database.is_symlink():
                return {}
            with closing(self._connect_readonly(database)) as conn:
                return self._recall_pins(prompt, cx=conn)
        if cx.execute("SELECT 1 FROM nodes LIMIT 1").fetchone() is None:
            return {}
        scope = db.branch(self.root)
        compiled = compiler.compile_prompt(cx, prompt, scope, record_hits=False)
        keywords = [key for key in compiled.keywords if not key.startswith("hint:")][:recall.MAX_RESULTS]
        pin_labels = {}
        if keywords:
            placeholders = ",".join("?" for _ in keywords)
            try:
                for row in cx.execute(f"SELECT slug, labels FROM nodes WHERE slug IN ({placeholders})", keywords):
                    try:
                        parsed = json.loads(row["labels"]) if row["labels"] else []
                        if isinstance(parsed, list) and parsed:
                            pin_labels[row["slug"]] = parsed
                    except ValueError:
                        pass
            except sqlite3.OperationalError:
                # Schema v5 databases do not have the optional labels column yet.
                pass
        return {
            node.slug: {
                "where": node.where_ref,
                "ok": node.ok_note,
                "fail": node.fail_note,
                "out": node.out_tokens,
                "stale": node.stale,
                "shifted": node.status == "SHIFTED",
                **({"labels": pin_labels[node.slug]} if node.slug in pin_labels else {}),
            }
            for node in graph.activate(cx, self.root, keywords, scope=scope, read_only=True)
            if not node.slug.startswith("hint:")
        }

    def _load_pins_for_index(self, cx):
        pins = {}
        try:
            rows = cx.execute(
                "SELECT slug, where_ref, ok_note, fail_note, labels, archive FROM nodes WHERE slug NOT LIKE 'hint:%'"
            ).fetchall()
            has_labels = True
        except sqlite3.OperationalError:
            try:
                rows = cx.execute(
                    "SELECT slug, where_ref, ok_note, fail_note, archive FROM nodes WHERE slug NOT LIKE 'hint:%'"
                ).fetchall()
                has_labels = False
            except sqlite3.Error:
                return {}
        for row in rows:
            ok_note, fail_note = db.notes(row)
            pin_labels = []
            if has_labels and row["labels"]:
                try:
                    parsed = json.loads(row["labels"])
                    if isinstance(parsed, list):
                        pin_labels = parsed
                except ValueError:
                    pass
            pins[row["slug"]] = {
                "where": row["where_ref"],
                "ok": ok_note,
                "fail": fail_note,
                "labels": pin_labels,
            }
        return pins

    def kge_get(self, keyword):
        if not isinstance(keyword, str):
            raise ValueError("Expected a keyword")
        hot, cold = self._layers()
        key = keyword.casefold().strip().removeprefix("#")
        key = hot["aliases"].get(recall.normalize(key), key) if key not in hot["keywords"] else key
        node = hot["keywords"].get(key)
        if node is None:
            if key not in cold["keywords"]:
                key = cold["aliases"].get(recall.normalize(key), key)
            node = hot["keywords"].get(key) or cold["keywords"].get(key)
        if node is None:
            return self._get_pin(keyword)
        if node.get("source") == "primary":
            pin = self._get_pin(keyword)
            if pin:
                return pin
        sessions = {}
        for sid in node.get("sessions", ()):
            session = hot["sessions"].get(sid)
            if session is None:
                session = cold["sessions"].get(sid)
            if session and session.get("delta"):
                sessions[sid] = session["delta"]
        return {
            "keyword": key,
            **node,
            "labels": list(node.get("labels", ())),
            "stale": False,
            "shifted": False,
            **recall.anchor_status(node, self.root),
            "sessions": sessions,
        }

    def _get_pin(self, keyword):
        database = self.root / ".kge" / "memory.sqlite"
        if not database.is_file() or database.is_symlink():
            return {}
        scope = db.branch(self.root)
        with closing(self._connect_readonly(database)) as cx:
            alias = cx.execute("""
                SELECT target FROM aliases WHERE phrase=? AND kind='kw' AND scope IN ('*',?)
                ORDER BY scope=? DESC LIMIT 1
            """, (db.normalize_phrase(keyword), scope, scope)).fetchone()
            key = alias["target"] if alias else keyword
            try:
                node = graph.expand(cx, self.root, key, scope, read_only=True)
            except ValueError:
                return {}
            pin_labels = []
            try:
                row = cx.execute("SELECT labels FROM nodes WHERE slug=?", (node.slug,)).fetchone()
                if row and row["labels"]:
                    try:
                        parsed = json.loads(row["labels"])
                        if isinstance(parsed, list):
                            pin_labels = parsed
                    except ValueError:
                        pass
            except sqlite3.OperationalError:
                pass
        if node.slug.startswith("hint:"):
            return {}
        return {
            "keyword": node.slug,
            "where": node.where_ref,
            "ok": node.ok_note,
            "fail": node.fail_note,
            "out": node.out_tokens,
            "labels": pin_labels,
            "stale": node.stale,
            "shifted": node.status == "SHIFTED",
            "source": "sqlite",
        }

    def kge_save(
        self,
        keyword,
        *,
        ok="",
        fail="",
        where="",
        labels_list=None,
        label=None,
        aliases=None,
        alias=None,
        kind=None,
        replace_labels=False,
        score=0.85,
        session_id=None,
        agent="cli",
    ):
        if session_id is not None:
            _session_id(session_id)
        key = db.slug_id(keyword)
        if not isinstance(ok, str) or not isinstance(fail, str) or not isinstance(where, str):
            raise ValueError("Expected text values for ok, fail, and where")
        clean_ok = ""
        clean_fail = ""
        if ok.strip():
            clean_ok = distiller._short(ok)
            if not clean_ok:
                raise ValueError("Rejected secret or private text in ok note")
        if fail.strip():
            clean_fail = distiller._short(fail)
            if not clean_fail:
                raise ValueError("Rejected secret or private text in fail note")
        if not clean_ok and not clean_fail and not where.strip():
            raise ValueError("Provide at least one of ok, fail, or where")
        score = db.unit_number(score)
        norm_where = ""
        digest = ""
        line_h = ""
        window_h = ""
        if where.strip():
            norm_where = db.path_ref(where.strip())
            filename = db.file_part(norm_where)
            digest, code = recall.file_snapshot(self.root, filename, lines_needed=True)
            line_h, window_h = graph.line_hashes(code, graph.line_number(norm_where) - 1)

        explicit_raw = []
        if labels_list is not None:
            explicit_raw.extend(labels.clean_labels(labels_list))
        if label is not None:
            explicit_raw.extend(labels.clean_labels(label))
        if kind is not None:
            explicit_raw.extend(labels.clean_labels(kind))
        explicit_tags = labels.clean_labels(explicit_raw)

        alias_phrases = []
        for raw_group in (aliases, alias):
            if raw_group is None:
                continue
            items = [raw_group] if isinstance(raw_group, str) else list(raw_group)
            for item in items:
                if not isinstance(item, str) or len(item) > 120 or not distiller._short(item, 120):
                    raise ValueError(f"Expected a visible alias phrase up to 120 chars: {item!r}")
                norm_phrase = recall.normalize(item)
                if norm_phrase:
                    alias_phrases.append(norm_phrase)

        displaced_owners = {}
        revisions = []
        with self.store.edit(changes_out=revisions) as (hot, cold):
            previous = hot["keywords"].get(key) or cold["keywords"].get(key, {})
            if replace_labels:
                node_labels = explicit_tags
            elif explicit_tags:
                # Prioritize explicit user labels before preserving existing tags up to MAX_LABELS.
                merged = list(dict.fromkeys([*explicit_tags, *previous.get("labels", ())]))[:labels.MAX_LABELS]
                node_labels = sorted(merged)
            else:
                inferred = labels.auto_label(where=norm_where or previous.get("where", ""), ok=clean_ok, fail=clean_fail)
                node_labels = labels.clean_labels([*previous.get("labels", ()), *inferred], strict=False)
            node = {
                "where": norm_where or previous.get("where", ""),
                "hash": digest if norm_where else previous.get("hash", ""),
                "score": max(score, previous.get("score", 0)),
                "ok": clean_ok,
                "fail": clean_fail,
                "out": list(previous.get("out", ())),
                "links": dict(previous.get("links", {})),
                "sessions": list(previous.get("sessions", ())),
            }
            if norm_where:
                if line_h:
                    node["line_hash"] = line_h
                    node["window_hash"] = window_h
            else:
                for field in ("line_hash", "window_hash"):
                    if previous.get(field):
                        node[field] = previous[field]
            if node_labels:
                node["labels"] = node_labels
            distiller.retain_notes(node, previous)
            hot["keywords"][key] = node
            for phrase in alias_phrases:
                old_owner = hot["aliases"].get(phrase) or cold["aliases"].get(phrase)
                if old_owner and old_owner != key:
                    old_node = hot["keywords"].get(old_owner) or cold["keywords"].get(old_owner)
                    if old_node is not None:
                        displaced_owners[old_owner] = dict(old_node)
                hot["aliases"][phrase] = key
            all_aliases = cold["aliases"] | hot["aliases"]
            saved_aliases = [phrase for phrase, target in all_aliases.items() if target == key]
            displaced_aliases = {
                owner: [phrase for phrase, target in all_aliases.items() if target == owner]
                for owner in displaced_owners
            }

            delta = clean_ok or clean_fail or f"Saved anchor for {key}"
            if session_id:
                _remember_session(hot, cold, session_id, [key], db.utc_iso(), delta)
        self._record_revisions(revisions, default_reason="kge_save", session_id=session_id,
                               session_delta=delta, session_keys=[key], agent=agent)
        if session_id:
            self._maybe_backup()
        self._sync_embedding(key, node, saved_aliases)
        for owner, owner_node in displaced_owners.items():
            self._sync_embedding(owner, owner_node, displaced_aliases[owner])
        return {
            "keyword": key,
            **({"session_id": session_id} if session_id else {}),
            "where": node["where"],
            "ok": node["ok"],
            "fail": node["fail"],
            "labels": list(node.get("labels", ())),
            "aliases": sorted(dict.fromkeys(alias_phrases)),
            "stale": False,
            "shifted": False,
            **recall.anchor_status(node, self.root),
        }

    def kge_label(self, keyword, action, values=()):
        if action not in ("add", "rm", "set"):
            raise ValueError("Expected action add, rm, or set")
        key = db.slug_id(keyword)
        cleaned = labels.clean_labels(values)
        revisions = []
        with self.store.edit(changes_out=revisions) as (hot, cold):
            if key in hot["keywords"]:
                node = hot["keywords"][key]
            elif key in cold["keywords"]:
                node = cold["keywords"][key]
            else:
                raise ValueError(f"Unknown keyword: {key}")
            current = list(node.get("labels", ()))
            if action == "add":
                updated = labels.clean_labels([*current, *cleaned])
            elif action == "rm":
                drop = set(cleaned)
                updated = [item for item in current if item not in drop]
            else:
                updated = cleaned
            if updated:
                node["labels"] = updated
            else:
                node.pop("labels", None)
            saved_aliases = [phrase for phrase, target in (cold["aliases"] | hot["aliases"]).items() if target == key]
            snapshot = dict(node)
        self._record_revisions(revisions, default_reason="kge_label")
        self._sync_embedding(key, snapshot, saved_aliases)
        return {"keyword": key, "labels": updated}

    def kge_labels(self):
        hot, cold = self._layers()
        counts: dict[str, dict[str, int]] = {}

        def bump(tag, bucket):
            row = counts.setdefault(tag, {"total": 0, "hot": 0, "archived": 0, "sqlite": 0})
            row[bucket] += 1
            row["total"] += 1

        for node in hot["keywords"].values():
            for tag in node.get("labels", ()):
                bump(tag, "hot")
        for node in cold["keywords"].values():
            for tag in node.get("labels", ()):
                bump(tag, "archived")
        database = self.root / ".kge" / "memory.sqlite"
        if database.is_file() and not database.is_symlink():
            try:
                with closing(self._connect_readonly(database)) as cx:
                    for row in cx.execute(
                        "SELECT labels FROM nodes WHERE slug NOT LIKE 'hint:%' AND labels <> '[]' AND labels <> ''"
                    ):
                        try:
                            for tag in json.loads(row["labels"]):
                                bump(tag, "sqlite")
                        except ValueError:
                            pass
            except sqlite3.Error:
                pass
        return {
            "labels": dict(sorted(counts.items())),
            "total_keywords": len(hot["keywords"]) + len(cold["keywords"]),
        }

    def kge_reindex(self, *, backend=None, model=None, allow_download=True):
        from . import embeddings, semantic_index

        memory = self._all_memory(local_only=True)
        embedder = embeddings.get_backend(
            self.root, backend=backend, model=model, allow_download=allow_download, allow_load=True
        )
        if embedder is None:
            chosen, model_id = embeddings.configured(self.root, backend=backend, model=model)
            raise ValueError(f"Semantic backend {chosen!r} ({model_id or 'none'}) is unavailable or disabled")
        with closing(db.connect(self.root)) as cx:
            pins = self._load_pins_for_index(cx)
            return semantic_index.reindex(cx, memory, embedder, pins=pins)

    def kge_semantic_status(self):
        from . import semantic_index

        memory = self._all_memory(local_only=True)
        database = self.root / ".kge" / "memory.sqlite"
        if database.is_file() and not database.is_symlink():
            try:
                with closing(self._connect_readonly(database)) as cx:
                    pins = self._load_pins_for_index(cx)
                    return semantic_index.status(cx, self.root, memory, pins=pins)
            except sqlite3.Error:
                pass
        return semantic_index.status(None, self.root, memory)

    def kge_directory(self):
        hot, _ = self._layers()
        lines = []
        for key in sorted(hot["keywords"]):
            node = hot["keywords"][key]
            tags = ",".join(node.get("labels", ()))
            tag_part = f" [{tags}]" if tags else ""
            where = node.get("where", "")
            where_part = f" -> {where}" if where else ""
            origin = " (primary)" if node.get("source") == "primary" else ""
            lines.append(f"{key}{tag_part}{where_part}{origin}")
        database = self.root / ".kge" / "memory.sqlite"
        if database.is_file() and not database.is_symlink():
            try:
                with closing(self._connect_readonly(database)) as cx:
                    scope = db.branch(self.root)
                    for row in db.anchors(cx, scope):
                        slug = row["slug"]
                        if slug in hot["keywords"]:
                            continue
                        try:
                            info = cx.execute("SELECT where_ref, labels FROM nodes WHERE slug=?", (slug,)).fetchone()
                            has_labels = True
                        except sqlite3.OperationalError:
                            info = cx.execute("SELECT where_ref FROM nodes WHERE slug=?", (slug,)).fetchone()
                            has_labels = False
                        if info is None:
                            continue
                        lbls = []
                        if has_labels and info["labels"]:
                            try:
                                parsed = json.loads(info["labels"])
                                if isinstance(parsed, list):
                                    lbls = parsed
                            except ValueError:
                                pass
                        tag_part = f" [{','.join(lbls)}]" if lbls else ""
                        where_part = f" -> {info['where_ref']}" if info["where_ref"] else ""
                        lines.append(f"{slug}{tag_part}{where_part} (sqlite)")
            except sqlite3.Error:
                pass
        return "\n".join(lines)

    def _record_revisions(self, revisions, *, session_id=None, default_reason="", storage_warning=None,
                          session_delta="", session_keys=(), agent="cli"):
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
                    event_id = None
                    if session_id and session_delta and capture is not None:
                        summary, _ = capture.scrub_text(session_delta)
                        event = capture.record_event(
                            cx, self.root, session_id, "memory_save", summary=summary,
                            keywords=session_keys, agent=agent, payload={"source": default_reason},
                            timestamp=now, durable=False, auto_backup=False,
                        )
                        event_id = event["event_id"]
                        cx.execute("UPDATE session_records SET summary=? WHERE session_id=?", (summary, session_id))
                    elif session_id and ensure_session is not None:
                        ensure_session(cx, session_id, started_at=now)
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
                            event_id=event_id, agent=agent,
                            timestamp=now,
                        )
                        recorded.append(rev_id)
        except (sqlite3.Error, OSError) as error:
            sys.stderr.write(f"KGE warning: failed to record SQLite memory revisions: {error}\n")
        if session_id or default_reason == "kge_label":
            project_sessions.publish(self.root)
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
                             lock_timeout=None, keyword=None, labels=None, agent="cli"):
        raw, source = self._read_source(source_path_or_text)
        facts = distiller.distill(
            self.root, raw, source=source, final_message=final_message, last_turn=last_turn,
            keyword=keyword, explicit_labels=labels,
        )
        explicit_label = db.slug_id(keyword) if keyword else _extract_keyword_label(raw, final_message)
        return self._save_facts(session_id, facts, lock_timeout, explicit_label=explicit_label, agent=agent)

    def compress_stream(self, session_id, stream, *, keyword=None, labels=None):
        first = stream.readline(GIT_LINE_BYTES + 1)
        if distiller.is_git_header(first.decode("utf-8-sig", errors="replace")):
            if len(first) > GIT_LINE_BYTES:
                raise ValueError("Git patch metadata line exceeds the input limit")
            facts = distiller.distill_git(
                self.root, _git_lines(stream, first), keyword=keyword, explicit_labels=labels
            )
            explicit_label = db.slug_id(keyword) if keyword else ""
            return self._save_facts(session_id, facts, None, explicit_label=explicit_label)
        raw = first + stream.read(MAX_SOURCE_BYTES + 1 - len(first))
        if len(raw) > MAX_SOURCE_BYTES:
            raise ValueError(f"Source text exceeds {MAX_SOURCE_BYTES} byte limit")
        return self.kge_compress_session(
            session_id, raw.decode("utf-8-sig", errors="replace"), keyword=keyword, labels=labels
        )

    def _save_facts(self, session_id, facts, lock_timeout, *, explicit_label="", agent="cli"):
        _session_id(session_id)
        keywords, aliases, timestamp, delta = facts
        if not keywords:
            return {"session_id": session_id, "keywords": 0}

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
                for key, node in keywords.items():
                    previous = hot["keywords"].get(key) or cold["keywords"].get(key, {})
                    node["sessions"] = previous.get("sessions", [])
                    edges = node["links"]
                    node["links"] = previous.get("links", {}).copy()
                    for relationship, targets in edges.items():
                        for target in targets:
                            mapped = remap.get(target, target)
                            if mapped != key:
                                _edge(node, mapped, relationship)
                    node["out"] = list(dict.fromkeys([*node["out"], *previous.get("out", ())]))
                    node["score"] = max(node["score"], previous.get("score", 0))
                    merged_labels = list(dict.fromkeys([*node.get("labels", ()), *previous.get("labels", ())]))
                    if merged_labels:
                        node["labels"] = sorted(merged_labels[:labels.MAX_LABELS])
                    distiller.retain_notes(node, previous)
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
                _remember_session(hot, cold, session_id, keywords, timestamp, delta)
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
        self._record_revisions(revisions, session_id=session_id, default_reason="kge_compress_session",
                               session_delta=delta, session_keys=list(keywords), agent=agent)
        for key, node in keywords.items():
            self._sync_embedding(key, node, [phrase for phrase, owner in aliases.items() if owner == key])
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
        old_owner = None
        old_node = None
        revisions = []
        try:
            with self.store.edit(changes_out=revisions) as (hot, cold):
                if keyword not in hot["keywords"] and keyword not in cold["keywords"]:
                    raise ValueError("Unknown keyword")
                old_owner = hot["aliases"].get(phrase) or cold["aliases"].get(phrase)
                if old_owner and old_owner != keyword:
                    found_old = hot["keywords"].get(old_owner) or cold["keywords"].get(old_owner)
                    old_node = dict(found_old) if found_old else None
                hot["aliases"][phrase] = keyword
                target_node = dict(hot["keywords"].get(keyword) or cold["keywords"][keyword])
                all_aliases = cold["aliases"] | hot["aliases"]
                target_aliases = [p for p, t in all_aliases.items() if t == keyword]
                old_aliases = [p for p, t in all_aliases.items() if t == old_owner] if old_node else []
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
        self._sync_embedding(keyword, target_node, target_aliases)
        if old_owner and old_node:
            self._sync_embedding(old_owner, old_node, old_aliases)
        return {"phrase": phrase, "keyword": keyword}

    def hook(self, event, name, *, lock_timeout=None, progress=None):
        if not isinstance(event, dict):
            raise ValueError("Unexpected hook payload")
        event_name = event.get("hook_event_name", name)
        gemini_map = {"BeforeAgent": "UserPromptSubmit", "AfterAgent": "Stop"}
        if gemini_map.get(event_name, event_name) != name:
            raise ValueError("Unexpected hook payload")
        if name == "SessionStart":
            self.store.load()
        elif name == "UserPromptSubmit":
            memory = self.kge_recall(event.get("prompt", ""), include_pins=False)
            if memory != "{}":
                out_event = event_name if event_name in gemini_map else name
                return {"hookSpecificOutput": {"hookEventName": out_event, "additionalContext": memory}}
        elif name == "Stop" and not event.get("stop_hook_active"):
            transcript = self._hook_transcript(event.get("transcript_path"))
            message = event.get("last_assistant_message")
            if not isinstance(message, str) or not message:
                message = event.get("prompt_response")
            if not isinstance(message, str):
                message = ""
            if transcript or message:
                saved = self.kge_compress_session(event.get("session_id"), (transcript or message) + "\n",
                                                  final_message=message, last_turn=True, lock_timeout=lock_timeout, agent="hook")
                if saved["keywords"]:
                    return {}
            if progress:
                from hashlib import sha256

                sid = _session_id(event.get("session_id"))
                key = "progress-" + sha256(sid.encode()).hexdigest()[:16]
                self.kge_compress_session(sid, f"Result: {progress}\n", keyword=key, labels=["worktree-only"],
                                          last_turn=True, lock_timeout=lock_timeout, agent="hook")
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
