"""Match prompt keywords, follow graph edges and render a bounded YAML slice."""

from collections import deque
from hashlib import sha1
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import time

from . import db, graph, packer, verifier, yaml_store
from .db import is_secret_path

DEFAULT_BUDGET = 240
MAX_BUDGET = 4096
MAX_RESULTS = 5
TOKEN = re.compile(r"[\w]+(?:[-.:/][\w]+)*")
WORD = re.compile(r"[^\W_]+")
IGNORED = frozenset((
    "a about after an and are before can could did do does for from get had has have "
    "how i if in into is it just like make me my need new no not now of on or our out "
    "please should show so some still tell that the them then there these they this to "
    "up use using want was we what when where which why will with would you your"
).split())

_SUPERSEDED_STATUSES = frozenset({"superseded", "archived", "deprecated", "replaced", "obsolete"})
_SUPERSEDED_TEXT = re.compile(r"(?i)\bsuperseded\s+by\b|\bstatus\s*:\s*superseded\b|\[superseded\]")
_SYNONYM_GROUPS = (
    frozenset({"auth", "authentication", "login", "signin", "signon", "oauth", "credential"}),
    frozenset({"billing", "payment", "pay", "invoice", "charge", "refund", "stripe", "checkout"}),
    frozenset({"retry", "backoff", "exponential", "attempt", "rerun", "transient"}),
    frozenset({"cache", "memoize", "memo", "ttl", "evict", "eviction"}),
    frozenset({"db", "sqlite", "database", "schema", "migration", "migrate", "sql", "fts"}),
    frozenset({"backup", "snapshot", "restore", "rollback", "recovery", "archive"}),
    frozenset({"decimal", "rounding", "round", "cent", "cents", "penny", "halfup", "money", "currency"}),
    frozenset({"error", "crash", "exception", "fail", "failure", "bug", "broken"}),
    frozenset({"test", "spec", "verify", "verification", "receipt", "check"}),
    frozenset({"lock", "flock", "race", "concurrent", "concurrency", "deadlock", "mutex"}),
    frozenset({"secret", "apikey", "password", "redact", "redaction", "sanitize"}),
    frozenset({"deploy", "release", "rollout", "docker", "container", "wheel", "sdist"}),
    frozenset({"search", "query", "lookup", "find", "recall", "rank"}),
    frozenset({"log", "logging", "audit", "trace", "history", "timeline", "event"}),
    frozenset({"perf", "latency", "slow", "speed", "throughput", "fast", "benchmark"}),
    frozenset({"webhook", "callback", "idempotent", "idempotency", "dedup", "dedupe", "replay"}),
    frozenset({"session", "handoff", "resume", "checkpoint", "compact", "compaction"}),
)
_WORD_TO_GROUPS = {}
for _gid, _group in enumerate(_SYNONYM_GROUPS):
    for _term in _group:
        _WORD_TO_GROUPS.setdefault(_term, set()).add(_gid)


def _stem(word):
    if len(word) <= 3:
        return word
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("ation") and len(word) > 6:
        return word[:-5] + "e"
    if word.endswith("tion") and len(word) > 5:
        return word[:-3] + "t"
    if word.endswith("ment") and len(word) > 6:
        return word[:-4]
    if word.endswith("ing") and len(word) > 5:
        base = word[:-3]
        if len(base) >= 3 and base[-1] == base[-2]:
            base = base[:-1]
        return base
    if word.endswith("ed") and len(word) > 4:
        base = word[:-2]
        if len(base) >= 3 and base[-1] == base[-2]:
            base = base[:-1]
        return base
    if word.endswith("es") and len(word) > 4 and word[-3] in "sxzho":
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def _concept_groups(words):
    groups = set()
    for word in words:
        for form in (word, _stem(word)):
            groups.update(_WORD_TO_GROUPS.get(form, ()))
    return groups


def normalize(text):
    return " ".join(TOKEN.findall(text.casefold()))


def slug(text):
    return "-".join(re.findall(r"[a-z0-9]+", text.casefold()))[:96].rstrip("-")


def file_path(root, where):
    relative = PurePosixPath(where.split(":", 1)[0])
    if relative.is_absolute() or not relative.parts or ".." in relative.parts or is_secret_path(relative):
        return None
    try:
        current = root
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                return None
        path = current.resolve()
        resolved_rel = PurePosixPath(path.relative_to(root).as_posix())
        if not is_secret_path(resolved_rel) and stat.S_ISREG(path.lstat().st_mode):
            return path
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def file_snapshot(root, where, *, lines_needed=False):
    path = file_path(root, where)
    if path is None:
        return "", []
    digest = sha1(usedforsecurity=False)
    contents = bytearray()
    try:
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(128 * 1024), b""):
                digest.update(chunk)
                if lines_needed:
                    contents.extend(chunk)
                    if len(contents) > graph.MAX_HASH_BYTES:
                        contents.clear()
                        lines_needed = False
    except OSError:
        return "", []
    return digest.hexdigest()[:8], graph.normalized_lines(contents)


def file_hash(root, where):
    return file_snapshot(root, where)[0]


def estimated_tokens(text):
    return packer.est_tokens(text)


def _trigrams(text):
    return {text[i:i + 3] for i in range(len(text) - 2)}


def _open_readonly_db(root):
    try:
        kge_dir = Path(root) / ".kge"
        if kge_dir.is_symlink():
            return None
        db_path = kge_dir / "memory.sqlite"
        if not db_path.is_file() or db_path.is_symlink():
            return None
        cx = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=1)
        cx.row_factory = sqlite3.Row
        return cx
    except (OSError, sqlite3.Error, ValueError):
        return None


def _superseded_info(keywords, root=None, candidate_keys=None):
    """Return {key: superseded_by_str} for explicitly superseded keywords."""
    superseded = {}
    for key, node in keywords.items():
        if not isinstance(node, dict):
            continue
        target = node.get("superseded_by")
        if target:
            superseded[key] = str(target)
            continue
        if node.get("superseded") is True or node.get("archived") is True:
            superseded[key] = ""
            continue
        status = str(node.get("status", "")).casefold()
        if status in _SUPERSEDED_STATUSES:
            superseded[key] = ""
            continue
        for field in ("ok", "fail"):
            text = str(node.get(field, ""))
            if text and _SUPERSEDED_TEXT.search(text):
                superseded[key] = ""
                break
        # Back-reference: if this node explicitly supersedes/replaces another key.
        for rel_field in ("supersedes", "replaces"):
            ref = node.get(rel_field)
            refs = [ref] if isinstance(ref, str) else ref if isinstance(ref, list) else ()
            for old_key in refs:
                if isinstance(old_key, str) and old_key in keywords and old_key != key:
                    superseded.setdefault(old_key, key)
    if root is not None and candidate_keys:
        cx = _open_readonly_db(root)
        if cx is not None:
            try:
                if cx.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_revisions'"
                ).fetchone():
                    keys = [k for k in candidate_keys if k not in superseded]
                    if keys:
                        placeholders = ",".join("?" for _ in keys)
                        rows = cx.execute(
                            f"SELECT keyword, change_type, new_json, reason FROM memory_revisions "
                            f"WHERE keyword IN ({placeholders}) ORDER BY id DESC",
                            tuple(keys),
                        ).fetchall()
                        seen = set()
                        for row in rows:
                            kw = row["keyword"]
                            if kw in seen:
                                continue
                            seen.add(kw)
                            ctype = row["change_type"]
                            new_raw = row["new_json"]
                            if ctype == "delete":
                                superseded[kw] = ""
                                continue
                            if new_raw:
                                try:
                                    new_obj = json.loads(new_raw)
                                except (TypeError, json.JSONDecodeError):
                                    new_obj = None
                                if isinstance(new_obj, dict):
                                    if new_obj.get("superseded_by"):
                                        superseded[kw] = str(new_obj["superseded_by"])
                                    elif new_obj.get("superseded") is True or str(
                                        new_obj.get("status", "")
                                    ).casefold() in _SUPERSEDED_STATUSES:
                                        superseded[kw] = ""
            except sqlite3.Error:
                pass
            finally:
                cx.close()
    return superseded


def _explicit_query_slugs(prompt):
    tokens = TOKEN.findall(prompt.casefold())
    return {t.lstrip("#") for t in tokens if len(t.lstrip("#")) >= 2}


def _match(memory, prompt, *, superseded=None, allow_superseded=False, strong_only=False):
    keywords, aliases = memory["keywords"], memory["aliases"]
    superseded = superseded or {}
    tokens = TOKEN.findall(prompt.casefold())
    explicit_slugs = _explicit_query_slugs(prompt)
    exact = {}
    for index, token in enumerate(tokens):
        if token in keywords:
            exact[token] = 12
        if ":" in token:
            filename, _, line = token.rpartition(":")
            canonical = aliases.get(filename)
            if line.isdigit() and canonical in keywords:
                exact[canonical] = max(exact.get(canonical, 0), 9)
        for length in range(1, min(4, len(tokens) - index) + 1):
            phrase = " ".join(tokens[index:index + length])
            canonical = aliases.get(phrase)
            if canonical in keywords:
                exact[canonical] = max(exact.get(canonical, 0), 5 + length)
            candidate = "-".join(tokens[index:index + length])
            if candidate in keywords:
                exact[candidate] = max(exact.get(candidate, 0), 8 + length)

    fuzzy = {}
    if len(exact) < 2:
        prompt_words = WORD.findall(prompt.casefold())
        words = set(prompt_words) - IGNORED
        prompt_stems = {_stem(w) for w in words}
        prompt_groups = _concept_groups(words)
        trigrams = _trigrams("-".join(prompt_words))
        for mapping in (keywords, aliases):
            for key in mapping:
                target = key if mapping is keywords else aliases[key]
                if target not in keywords or target in exact:
                    continue
                parts = set(WORD.findall(key)) - IGNORED
                part_stems = {_stem(p) for p in parts}
                overlap = len(words & parts)
                stem_overlap = len(prompt_stems & part_stems)
                key_trigrams = _trigrams(slug(key))
                resemblance = len(key_trigrams & trigrams) / max(1, len(key_trigrams))
                if strong_only:
                    if overlap >= 2 or stem_overlap >= 2:
                        fuzzy[target] = max(fuzzy.get(target, 0), overlap + 0.8 * stem_overlap + resemblance)
                    continue
                if overlap or stem_overlap or (resemblance >= 0.65 and len(key_trigrams) >= 3):
                    score = overlap + 0.75 * max(0, stem_overlap - overlap)
                    score += max(overlap, stem_overlap) / max(1, len(parts)) + resemblance
                    fuzzy[target] = max(fuzzy.get(target, 0), score)
        if len(words) >= 2 and not exact and not strong_only:
            for key, node in keywords.items():
                if not isinstance(node, dict) or key in exact:
                    continue
                combined_parts = set(WORD.findall(key)) - IGNORED
                for field in ("ok", "fail"):
                    text = node.get(field, "")
                    if text:
                        combined_parts.update(set(WORD.findall(str(text).casefold())) - IGNORED)
                if not combined_parts:
                    continue
                note_stems = {_stem(w) for w in combined_parts}
                exact_hits = len(words & combined_parts)
                stem_hits = len(prompt_stems & note_stems)
                group_hits = len(prompt_groups & _concept_groups(combined_parts)) if prompt_groups else 0
                concept_hits = max(exact_hits, stem_hits) + max(0, group_hits - (1 if stem_hits else 0))
                coverage = max(exact_hits, stem_hits) / len(words)
                concept_coverage = concept_hits / len(words)
                if (
                    (exact_hits >= 2 and coverage >= 0.45)
                    or (stem_hits >= 2 and coverage >= 0.45)
                    or (concept_hits >= 2 and concept_coverage >= 0.50 and (stem_hits >= 1 or group_hits >= 2))
                ):
                    score = exact_hits + 0.8 * max(0, stem_hits - exact_hits) + 0.65 * group_hits + concept_coverage
                    fuzzy[key] = max(fuzzy.get(key, 0), score)

    def rank(scores, *, include_sup):
        keys = [k for k in scores if include_sup or k not in superseded]
        return sorted(keys, key=lambda key: (-scores[key], -keywords[key].get("score", 0), key))

    seeds = rank(exact, include_sup=allow_superseded)
    if len(seeds) < 2:
        fuzzy_ranked = rank(fuzzy, include_sup=allow_superseded)
        seeds.extend([k for k in fuzzy_ranked if k not in seeds][:2 - len(seeds)])
    # If the prompt explicitly named a superseded slug, surface it flagged so callers see it is obsolete.
    if not allow_superseded:
        explicit_sup = [k for k in rank(exact, include_sup=True) if k in superseded and k in explicit_slugs]
        for sup_key in explicit_sup[:1]:
            if sup_key not in seeds:
                seeds.insert(0, sup_key)
    return seeds[:MAX_RESULTS], bool(rank(exact, include_sup=False))


def _load_archive_fallback(root, prompt, hot_superseded, *, cx=None):
    kge_dir = Path(root) / ".kge"
    if kge_dir.is_symlink():
        return {}, {}
    archive_path = kge_dir / "archive.yaml"
    if not archive_path.is_file() or archive_path.is_symlink():
        return {}, {}
    try:
        archived = yaml_store.Store(kge_dir, root=root).load(archive=True)
    except (OSError, ValueError):
        return {}, {}
    if not archived or not archived.get("keywords"):
        return {}, {}
    sup = _superseded_info(archived["keywords"])
    sup.update({k: v for k, v in hot_superseded.items() if k not in sup})
    explicit_slugs = _explicit_query_slugs(prompt)
    tokens = TOKEN.findall(prompt.casefold())
    candidates = set(explicit_slugs)
    for index in range(len(tokens)):
        for length in range(1, min(4, len(tokens) - index) + 1):
            candidates.add("-".join(tokens[index:index + length]))
    matched_seeds = [
        key for key in sorted(
            (k for k in candidates if k in archived["keywords"] and k not in sup),
            key=lambda k: (-archived["keywords"][k].get("score", 0), k),
        )
    ][:MAX_RESULTS]
    if cx is not None and matched_seeds:
        rev_sup = _superseded_from_revisions(cx, matched_seeds)
        if rev_sup:
            sup.update({k: v for k, v in rev_sup.items() if k not in sup})
            matched_seeds = [k for k in matched_seeds if k not in rev_sup]
    entries = {}
    for key in matched_seeds:
        node = dict(archived["keywords"][key])
        node["archived"] = True
        entries[key] = node
    return entries, sup


def _superseded_from_revisions(cx, candidate_keys):
    sup = {}
    keys = list(dict.fromkeys(candidate_keys))
    if cx is None or not keys:
        return sup
    try:
        if not cx.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_revisions'"
        ).fetchone():
            return sup
        placeholders = ",".join("?" for _ in keys)
        rows = cx.execute(
            f"SELECT keyword, change_type, new_json FROM memory_revisions "
            f"WHERE keyword IN ({placeholders}) ORDER BY id DESC",
            tuple(keys),
        ).fetchall()
        seen = set()
        for row in rows:
            kw = row["keyword"]
            if kw in seen:
                continue
            seen.add(kw)
            if row["change_type"] == "delete":
                sup[kw] = ""
                continue
            new_raw = row["new_json"]
            if new_raw:
                try:
                    new_obj = json.loads(new_raw)
                except (TypeError, json.JSONDecodeError):
                    new_obj = None
                if isinstance(new_obj, dict):
                    if new_obj.get("superseded_by"):
                        sup[kw] = str(new_obj["superseded_by"])
                    elif new_obj.get("superseded") is True or str(
                        new_obj.get("status", "")
                    ).casefold() in _SUPERSEDED_STATUSES:
                        sup[kw] = ""
    except sqlite3.Error:
        pass
    return sup


def _traverse(keywords, seeds, *, superseded=None):
    superseded = superseded or {}
    found = dict.fromkeys(seeds)
    queue = deque((key, 0) for key in seeds)
    while queue and len(found) < MAX_RESULTS:
        key, depth = queue.popleft()
        if depth == 2:
            continue
        for destinations in keywords[key].get("links", {}).values():
            for target in destinations:
                if target not in keywords or target in found or target in superseded:
                    continue
                found[target] = None
                queue.append((target, depth + 1))
                if len(found) == MAX_RESULTS:
                    return found
    return found


def _format_session_pointer(item):
    if isinstance(item, str):
        target = packer.safe_field(item)[:128]
        if not target:
            return None
        tool = "kge_session_expand" if target.startswith("evt_") else "kge_session_get"
        return {"id": target, "expand": tool}
    if not isinstance(item, dict):
        return None
    entry = {}
    sid = item.get("session_id") or item.get("session") or ""
    eid = item.get("event_id") or item.get("event") or ""
    if sid:
        cleaned_sid = packer.safe_field(str(sid))[:128]
        if cleaned_sid:
            entry["session"] = cleaned_sid
    if eid:
        cleaned_eid = packer.safe_field(str(eid))[:128]
        if cleaned_eid:
            entry["event"] = cleaned_eid
    if not entry:
        raw_id = item.get("id") or ""
        if not raw_id:
            return None
        cleaned_id = packer.safe_field(str(raw_id))[:128]
        if not cleaned_id:
            return None
        entry["id"] = cleaned_id
    status = item.get("status")
    if status:
        cleaned_status = packer.safe_field(str(status))[:24]
        if cleaned_status:
            entry["status"] = cleaned_status
    summary = item.get("summary") or item.get("goal") or item.get("summary_text") or ""
    if summary:
        cleaned_summary = packer.safe_field(str(summary))
        if len(cleaned_summary) > 80:
            cleaned_summary = cleaned_summary[:77].rstrip() + "..."
        if cleaned_summary:
            entry["summary"] = cleaned_summary
    entry["expand"] = "kge_session_expand" if "event" in entry else "kge_session_get"
    return entry


def _check_stale_deps(root, *, cx=None):
    owned = False
    if cx is None:
        cx = _open_readonly_db(root)
        owned = cx is not None
    if cx is None:
        return False
    try:
        return bool(verifier.stale_check_info(cx, root, timeout=0.3)["check_stale"])
    except Exception:
        return False
    finally:
        if owned:
            cx.close()


def recall(memory, prompt, root, max_tokens=DEFAULT_BUDGET, *, pins=None,
           session_pointers=None, include_history=False):
    if not isinstance(prompt, str):
        raise ValueError("Expected a text prompt")
    if type(max_tokens) is not int or not 1 <= max_tokens <= MAX_BUDGET:
        raise ValueError(f"Expected max_tokens between 1 and {MAX_BUDGET}")
    empty = "{}"
    if max_tokens < estimated_tokens(empty):
        return ""
    keywords, sessions = memory["keywords"], memory["sessions"]
    superseded = _superseded_info(keywords)
    seeds, had_exact = _match(memory, prompt, superseded=superseded)

    ro_cx = _open_readonly_db(root)
    try:
        if ro_cx is not None and seeds:
            rev_sup = _superseded_from_revisions(ro_cx, [k for k in seeds if k not in superseded])
            if rev_sup:
                superseded.update(rev_sup)
                seeds, had_exact = _match(memory, prompt, superseded=superseded)

        archived_entries = {}
        if not had_exact:
            archived_entries, archived_sup = _load_archive_fallback(root, prompt, superseded, cx=ro_cx)
            if archived_entries:
                # Prefer strong archive matches when hot store had no exact match.
                keywords = keywords | archived_entries
                seeds = list(dict.fromkeys([*archived_entries, *seeds]))[:MAX_RESULTS]
                superseded.update(archived_sup)

        stale_deps = bool(seeds) and _check_stale_deps(root, cx=ro_cx)
    finally:
        if ro_cx is not None:
            ro_cx.close()

    found = _traverse(keywords, seeds, superseded=superseded)
    if pins:
        pin_entries = {}
        for key, node in pins.items():
            while key in keywords or key in pin_entries:
                key = "sqlite:" + key
            pin_entries[key] = node
        yaml_keep = min(len(found), 2)
        pin_keep = max(0, MAX_RESULTS - yaml_keep)
        pin_keys = tuple(pin_entries)
        merged = (*pin_keys[:pin_keep], *found, *pin_keys[pin_keep:])
        found = tuple(dict.fromkeys(merged))[:MAX_RESULTS]
        keywords = keywords | pin_entries
    if not found and not session_pointers:
        return empty

    packet = {"keywords": {}} if found else {}
    hashes = {}

    def fits():
        return estimated_tokens(yaml_store.dump(packet, compact=True)) <= max_tokens

    anchored_files = {db.file_part(keywords[key]["where"]) for key in found
                      if keywords[key].get("where") and keywords[key].get("window_hash")}
    for key in found:
        node = keywords[key]
        where = node.get("where", "")
        entry = {"where": packer.safe_path(where)} if where else {}
        for status in ("stale", "shifted", "archived"):
            if node.get(status):
                entry[status] = True
        if key in superseded:
            entry["superseded"] = True
            if superseded[key]:
                entry["superseded_by"] = packer.safe_field(superseded[key])
        if where and node.get("hash"):
            filename = where.split(":", 1)[0]
            if filename not in hashes:
                hashes[filename] = file_snapshot(root, where, lines_needed=filename in anchored_files)
            digest, lines = hashes[filename]
            if digest != node["hash"]:
                entry["stale"] = True
                window = node.get("window_hash", "")
                if lines and re.fullmatch(r"\d{1,2}:\d{1,2}:[0-9a-f]{16}", window):
                    number = graph.line_number(where)
                    moved = graph.locate(lines, number, node.get("line_hash", ""), window,
                                         time.monotonic() + graph.LOOKUP_SECONDS)
                    if moved and moved != number:
                        entry = {"where": packer.safe_path(f"{filename}:{moved}"), "shifted": True}
                        if node.get("archived"):
                            entry["archived"] = True
                        if key in superseded:
                            entry["superseded"] = True
        packet["keywords"][key] = entry
        if not fits():
            del packet["keywords"][key]

    for field in ("out", "ok", "fail", "links"):
        for key, entry in packet.get("keywords", {}).items():
            value = keywords[key].get(field)
            if not value:
                continue
            if field in ("ok", "fail"):
                value = packer.safe_field(value)
                if not value:
                    continue
            elif field == "out":
                cleaned = []
                for token in value:
                    try:
                        cleaned.extend(db.directives([token]))
                    except ValueError:
                        continue
                value = cleaned
                if not value:
                    continue
            elif field == "links":
                cleaned = {}
                for rel, targets in value.items():
                    if rel not in db.RELATIONS:
                        continue
                    safe_targets = [target for target in targets if not packer.FIELD_CONTROL.search(target)]
                    if safe_targets:
                        cleaned[rel] = safe_targets
                value = cleaned
                if not value:
                    continue
            entry[field] = value
            if not fits():
                del entry[field]

    if packet.get("keywords") and stale_deps:
        packet["check_stale"] = True
        packet["warning"] = "check:stale-deps; rerun checks"
        if not fits():
            packet["warning"] = "stale-deps"
            if not fits():
                del packet["warning"]
                if not fits():
                    del packet["check_stale"]

    for key, entry in packet.get("keywords", {}).items():
        for sid in keywords[key].get("sessions", ()):
            delta = sessions.get(sid, {}).get("delta")
            if not delta:
                continue
            delta = packer.safe_field(delta)
            if not delta:
                continue
            deltas = packet.setdefault("sessions", {})
            new_session = sid not in deltas
            deltas[sid] = delta
            pointers = entry.setdefault("sessions", [])
            pointers.append(sid)
            if not fits():
                if new_session:
                    del deltas[sid]
                    if not deltas:
                        del packet["sessions"]
                pointers.pop()
                if not pointers:
                    del entry["sessions"]
                break

    pointers_source = session_pointers
    if pointers_source is None and include_history and packet.get("sessions"):
        pointers_source = list(packet["sessions"])
    if pointers_source:
        for item in pointers_source:
            pointer = _format_session_pointer(item)
            if not pointer:
                continue
            history = packet.setdefault("history", [])
            history.append(pointer)
            if not fits():
                history.pop()
                # Retry without summary if the compact reference alone fits.
                if "summary" in pointer:
                    slim = {k: v for k, v in pointer.items() if k != "summary"}
                    history.append(slim)
                    if not fits():
                        history.pop()
                if not history:
                    del packet["history"]
                break

    has_content = bool(packet.get("keywords") or packet.get("history"))
    if not has_content:
        return empty
    if "keywords" in packet and not packet["keywords"]:
        del packet["keywords"]
    return yaml_store.dump(packet, compact=True)
