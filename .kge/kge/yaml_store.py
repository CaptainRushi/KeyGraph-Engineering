"""Atomic dict-backed memory with a hot snapshot and an explicit cold archive."""

from contextlib import contextmanager
import copy
import errno
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time

import yaml

from . import labels

LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)
VERSION = "kge-dict-v2"
HOT_LIMIT = 400
COLD_LIMIT = 4000
COLD_SCORE = 0.30
MAX_YAML_BYTES = 4 * 1024 * 1024
MAX_DEPTH = 16
LOCK_TIMEOUT = 10
SECTIONS = ("keywords", "aliases", "sessions")
_MAYBE_DEEP = re.compile(r"^(?:  ){17,}", re.M)
_MAYBE_DEEP_FLOW = re.compile(r"(?:\[\s*){17,}|(?:\{\s*){17,}")
_MAYBE_ANCHOR_ALIAS = re.compile(r"(?:^|[\s\[{,:\-?])[&*][^\s,\[\]{}]", re.M)


class StorageLimitError(ValueError):
    """Raised when a compact YAML file would exceed MAX_YAML_BYTES."""

    def __init__(self, message, *, path="", size=0, limit=MAX_YAML_BYTES, revisions=None, evicted=None):
        super().__init__(message)
        self.path = path
        self.size = size
        self.limit = limit
        self.revisions = list(revisions or ())
        self.evicted = list(evicted or ())


def _chmod_0600(fd_or_path):
    if os.name == "posix":
        try:
            if isinstance(fd_or_path, int):
                os.fchmod(fd_or_path, 0o600)
            else:
                os.chmod(fd_or_path, 0o600)
        except OSError:
            pass


class _NoAliasDumper(DUMPER):
    def ignore_aliases(self, data):
        return True


def empty_memory():
    return {"meta": {"version": VERSION, "turn_count": 0}, **{key: {} for key in SECTIONS}}


def dump(data, *, compact=False):
    return yaml.dump(data, Dumper=_NoAliasDumper, allow_unicode=True, sort_keys=False,
                     default_flow_style=compact, width=10_000 if compact else 100)


def _check_directory(directory, root=None):
    if directory.is_symlink():
        raise ValueError("KGE storage directory must not be a symlink")
    if root is None:
        return
    # Store.root is already canonical. Validate a direct child with one realpath
    # walk, including junctions on Windows and changes to parent components.
    if directory.is_absolute() and directory.parent == root and directory.resolve() == directory:
        return
    base = Path(root).resolve()
    current = directory
    while current.parent != current:
        if current.is_symlink():
            raise ValueError("KGE storage directory must not traverse a symlink")
        try:
            if current.resolve() == base:
                break
        except (OSError, RuntimeError) as error:
            raise ValueError("Invalid KGE storage directory") from error
        current = current.parent
    if not directory.resolve().is_relative_to(base):
        raise ValueError("KGE storage directory must stay inside the repository")


def _check_safe_yaml(text, name):
    depth = 0
    for event in yaml.parse(text, Loader=LOADER):
        if isinstance(event, yaml.AliasEvent):
            raise ValueError(f"YAML aliases are not allowed in {name}")
        if getattr(event, "anchor", None) is not None:
            raise ValueError(f"YAML anchors are not allowed in {name}")
        if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
            depth += 1
            if depth > MAX_DEPTH:
                raise ValueError(f"YAML nesting depth exceeds limit in {name}")
        elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
            depth -= 1


def _is_str_list(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _validate_memory(data, name):
    if not isinstance(data, dict) or any(not isinstance(data.get(key, {}), dict)
                                         for key in ("meta", *SECTIONS)):
        raise ValueError(f"Expected mapping sections in {name}")
    meta = data.get("meta", {})
    if meta.get("version", VERSION) != VERSION:
        raise ValueError(f"Unsupported memory version in {name}")
    turn_count = meta.get("turn_count", 0)
    if type(turn_count) is not int or turn_count < 0:
        raise ValueError(f"Invalid meta.turn_count in {name}")
    for key, node in data.get("keywords", {}).items():
        if not isinstance(key, str) or not isinstance(node, dict):
            raise ValueError(f"Invalid keyword entry in {name}")
        for field in ("where", "hash", "line_hash", "window_hash", "ok", "fail"):
            if field in node and not isinstance(node[field], str):
                raise ValueError(f"Invalid keyword {field} in {name}")
        if "score" in node:
            score = node["score"]
            if type(score) not in (int, float) or not math.isfinite(score):
                raise ValueError(f"Invalid keyword score in {name}")
        for field in ("out", "sessions"):
            if field in node and not _is_str_list(node[field]):
                raise ValueError(f"Invalid keyword {field} in {name}")
        if "labels" in node and not labels.is_valid_label_list(node["labels"]):
            raise ValueError(f"Invalid keyword labels in {name}")
        if "history" in node:
            history = node["history"]
            if not isinstance(history, list) or any(
                not isinstance(note, dict) or any(not isinstance(value, str) for value in note.values())
                for note in history
            ):
                raise ValueError(f"Invalid keyword history in {name}")
        if "links" in node:
            links = node["links"]
            if not isinstance(links, dict) or any(
                not isinstance(rel, str) or not _is_str_list(targets) for rel, targets in links.items()
            ):
                raise ValueError(f"Invalid keyword links in {name}")
    for phrase, target in data.get("aliases", {}).items():
        if not isinstance(phrase, str) or not isinstance(target, str):
            raise ValueError(f"Invalid alias entry in {name}")
    for sid, session in data.get("sessions", {}).items():
        if not isinstance(sid, str) or not isinstance(session, dict):
            raise ValueError(f"Invalid session entry in {name}")
        for field in ("ts", "delta"):
            if field in session and not isinstance(session[field], str):
                raise ValueError(f"Invalid session {field} in {name}")
        if "kws" in session and not _is_str_list(session["kws"]):
            raise ValueError(f"Invalid session kws in {name}")


def _check_depth(value, name, max_depth=MAX_DEPTH):
    stack = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if isinstance(current, dict):
            if depth >= max_depth:
                raise ValueError(f"YAML nesting depth exceeds limit in {name}")
            for child in current.values():
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))
        elif isinstance(current, list):
            if depth >= max_depth:
                raise ValueError(f"YAML nesting depth exceeds limit in {name}")
            for child in current:
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))


def _load(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return empty_memory()
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f"Refusing to follow symlink at {path.name}") from error
        raise
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected regular file at {path.name}")
        if info.st_size > MAX_YAML_BYTES:
            raise ValueError(f"KGE YAML exceeds size limit in {path.name}")
        raw = source.read(MAX_YAML_BYTES + 1)
    if len(raw) > MAX_YAML_BYTES:
        raise ValueError(f"KGE YAML exceeds size limit in {path.name}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"Invalid UTF-8 in {path.name}") from error
    try:
        data = _parse(text, path.name)
    except (yaml.YAMLError, RecursionError) as error:
        raise ValueError(f"Invalid KGE YAML in {path.name}") from error
    if data is not None:
        _check_depth(data, path.name)
    _validate_memory(data, path.name)
    memory = empty_memory()
    for key in memory:
        memory[key].update(data.get(key, {}))
    return memory


def _parse(text, name):
    # JSON is a YAML 1.2 subset. New snapshots use it to avoid the YAML object constructor
    # on every cold hook invocation while continuing to accept existing YAML files.
    if text.lstrip().startswith("{"):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    needs_scan = (
        (("&" in text or "*" in text) and _MAYBE_ANCHOR_ALIAS.search(text))
        or (" " * 34 in text and _MAYBE_DEEP.search(text))
        or (any(pair in text for pair in ("[[", "{{", "[ ", "{ ", "[\n", "{\n", "[\t", "{\t"))
            and _MAYBE_DEEP_FLOW.search(text))
    )
    if needs_scan:
        _check_safe_yaml(text, name)
    return yaml.load(text, Loader=LOADER)


@contextmanager
def _locked(path, timeout=None):
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f"Refusing to follow symlink at {path.name}") from error
        raise
    with os.fdopen(fd, "r+b") as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise ValueError(f"Expected regular lock file at {path.name}")
        _chmod_0600(lock.fileno())
        deadline = time.monotonic() + (LOCK_TIMEOUT if timeout is None else timeout)
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for lock {path.name}")
                    time.sleep(0.05)
        # Closing the descriptor releases the lock, including on error.
        yield


def _serialize(memory):
    try:
        contents = json.dumps(memory, ensure_ascii=True, allow_nan=False, indent=2) + "\n"
    except (TypeError, ValueError):
        # Preserve safe YAML values in unknown fields from existing hand-edited snapshots.
        contents = dump(memory)
    return contents.encode("utf-8")


def _replace(path, memory, *, encoded=None, revisions=None, evicted=None):
    if encoded is None:
        encoded = _serialize(memory)
    if len(encoded) > MAX_YAML_BYTES:
        raise StorageLimitError(
            f"KGE YAML exceeds size limit in {path.name} ({len(encoded)} > {MAX_YAML_BYTES} bytes)",
            path=path.name, size=len(encoded), limit=MAX_YAML_BYTES,
            revisions=revisions, evicted=evicted,
        )
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temp_name)
    try:
        _chmod_0600(fd)
        with os.fdopen(fd, "wb") as target:
            target.write(encoded)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _signature(path):
    try:
        state = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(state.st_mode):
        raise ValueError(f"Refusing to follow symlink at {path.name}")
    return state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns


def _latest_ts(node, *session_maps):
    latest = ""
    for sid in node.get("sessions", ()):
        for sessions in session_maps:
            ts = sessions.get(sid, {}).get("ts", "")
            if ts > latest:
                latest = ts
    return latest


def _diff_revisions(hot_before, cold_before, hot_after, cold_after, archived_hot, evicted_cold):
    revisions = []
    hb_kw, cb_kw = hot_before["keywords"], cold_before["keywords"]
    ha_kw, ca_kw = hot_after["keywords"], cold_after["keywords"]
    all_kw = sorted(hb_kw.keys() | cb_kw.keys() | ha_kw.keys() | ca_kw.keys() | evicted_cold.keys())
    for kw in all_kw:
        in_hb = kw in hb_kw
        in_cb = kw in cb_kw
        in_ha = kw in ha_kw
        in_ca = kw in ca_kw
        prev = hb_kw[kw] if in_hb else (cb_kw[kw] if in_cb else None)
        curr = ha_kw[kw] if in_ha else (ca_kw[kw] if in_ca else None)
        if prev is None and curr is None:
            evicted_node = evicted_cold.get(kw)
            revisions.append({
                "keyword": kw,
                "change_type": "delete",
                "previous": copy.deepcopy(evicted_node) if evicted_node is not None else None,
                "new": None,
                "reason": "cold_limit_eviction",
            })
            continue
        if prev is None:
            if in_ha:
                revisions.append({
                    "keyword": kw,
                    "change_type": "create",
                    "previous": None,
                    "new": copy.deepcopy(curr),
                    "reason": "",
                })
            else:
                revisions.append({
                    "keyword": kw,
                    "change_type": "archive",
                    "previous": None,
                    "new": copy.deepcopy(curr),
                    "reason": archived_hot.get(kw, "archive_insert"),
                })
        elif curr is None:
            reason = "cold_limit_eviction" if kw in evicted_cold else "deleted"
            revisions.append({
                "keyword": kw,
                "change_type": "delete",
                "previous": copy.deepcopy(prev),
                "new": None,
                "reason": reason,
            })
        elif in_hb and not in_ha and in_ca:
            revisions.append({
                "keyword": kw,
                "change_type": "archive",
                "previous": copy.deepcopy(prev),
                "new": copy.deepcopy(curr),
                "reason": archived_hot.get(kw, "hot_limit_eviction"),
            })
        elif in_cb and not in_hb and in_ha:
            revisions.append({
                "keyword": kw,
                "change_type": "revive",
                "previous": copy.deepcopy(prev),
                "new": copy.deepcopy(curr),
                "reason": "revived_from_archive",
            })
        elif prev != curr:
            reason = "archive_update" if (in_ca and not in_ha) else ""
            revisions.append({
                "keyword": kw,
                "change_type": "update",
                "previous": copy.deepcopy(prev),
                "new": copy.deepcopy(curr),
                "reason": reason,
            })

    hb_al, cb_al = hot_before["aliases"], cold_before["aliases"]
    ha_al, ca_al = hot_after["aliases"], cold_after["aliases"]
    for phrase in sorted(hb_al.keys() | cb_al.keys() | ha_al.keys() | ca_al.keys()):
        prev_target = hb_al.get(phrase) if phrase in hb_al else cb_al.get(phrase)
        curr_target = ha_al.get(phrase) if phrase in ha_al else ca_al.get(phrase)
        if prev_target == curr_target:
            if (phrase in hb_al) and (phrase not in ha_al) and (phrase in ca_al):
                revisions.append({
                    "keyword": f"alias:{phrase}",
                    "change_type": "archive",
                    "previous": {"phrase": phrase, "target": prev_target},
                    "new": {"phrase": phrase, "target": curr_target},
                    "reason": "alias_archived",
                })
            elif (phrase in cb_al) and (phrase not in hb_al) and (phrase in ha_al):
                revisions.append({
                    "keyword": f"alias:{phrase}",
                    "change_type": "revive",
                    "previous": {"phrase": phrase, "target": prev_target},
                    "new": {"phrase": phrase, "target": curr_target},
                    "reason": "alias_revived",
                })
            continue
        if prev_target is None:
            revisions.append({
                "keyword": f"alias:{phrase}",
                "change_type": "create",
                "previous": None,
                "new": {"phrase": phrase, "target": curr_target},
                "reason": "alias_created",
            })
        elif curr_target is None:
            revisions.append({
                "keyword": f"alias:{phrase}",
                "change_type": "delete",
                "previous": {"phrase": phrase, "target": prev_target},
                "new": None,
                "reason": "alias_evicted_or_deleted",
            })
        else:
            revisions.append({
                "keyword": f"alias:{phrase}",
                "change_type": "update",
                "previous": {"phrase": phrase, "target": prev_target},
                "new": {"phrase": phrase, "target": curr_target},
                "reason": "alias_updated",
            })
    return revisions


class Store:
    def __init__(self, directory, *, root=None):
        self.directory = Path(directory)
        self.root = Path(root).resolve() if root is not None else None
        self.path = self.directory / "memory.yaml"
        self.archive_path = self.directory / "archive.yaml"
        self._cache = {}
        self.last_changes = []
        self.last_evicted = []

    def load(self, *, archive=False):
        """Return a read-only-by-convention snapshot, reloaded after atomic replacement."""
        _check_directory(self.directory, self.root)
        return self._snapshot(self.archive_path if archive else self.path)

    def load_pair(self):
        """Check the directory once for a hot and archived lookup."""
        _check_directory(self.directory, self.root)
        return self._snapshot(self.path), self._snapshot(self.archive_path)

    def _snapshot(self, path):
        signature = _signature(path)
        cached = self._cache.get(path)
        if cached is None or signature != cached[0]:
            cached = signature, _load(path)
            self._cache[path] = cached
        return cached[1]

    @contextmanager
    def edit(self, *, lock_timeout=None, on_change=None, changes_out=None):
        """Hold one lock for reads, edits and replacements across both files.

        Optional ``on_change(revisions)`` is invoked strictly after ``memory.lock``
        is released so callers can record SQLite revisions without nested locks.
        """
        _check_directory(self.directory, self.root)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        _check_directory(self.directory, self.root)
        revisions = []
        evicted_list = []
        evicted_cold = {}
        with _locked(self.directory / "memory.lock", lock_timeout):
            hot = _load(self.path)
            cold = _load(self.archive_path)
            hot_before = copy.deepcopy(hot)
            cold_before = copy.deepcopy(cold)
            yield hot, cold
            # Keep hot and cold disjoint when entries are revived or updated.
            for keyword in hot["keywords"]:
                cold["keywords"].pop(keyword, None)
            for phrase in hot["aliases"]:
                cold["aliases"].pop(phrase, None)

            archived_hot = {}
            if len(hot["keywords"]) > HOT_LIMIT:
                for keyword, node in list(hot["keywords"].items()):
                    if node.get("score", 0) < COLD_SCORE:
                        cold["keywords"][keyword] = hot["keywords"].pop(keyword)
                        archived_hot[keyword] = "cold_score_eviction"
            if len(hot["keywords"]) > HOT_LIMIT:
                overflow = len(hot["keywords"]) - HOT_LIMIT
                evict = sorted(
                    hot["keywords"],
                    key=lambda key: (hot["keywords"][key].get("score", 0), _latest_ts(hot["keywords"][key], hot["sessions"]), key),
                )[:overflow]
                for keyword in evict:
                    cold["keywords"][keyword] = hot["keywords"].pop(keyword)
                    archived_hot[keyword] = "hot_limit_eviction"

            if len(cold["keywords"]) > COLD_LIMIT:
                drop = len(cold["keywords"]) - COLD_LIMIT
                oldest = sorted(
                    cold["keywords"],
                    key=lambda key: (cold["keywords"][key].get("score", 0),
                                     _latest_ts(cold["keywords"][key], cold["sessions"], hot["sessions"]), key),
                )[:drop]
                for keyword in oldest:
                    evicted_cold[keyword] = cold["keywords"].pop(keyword, None)
                for phrase, keyword in list(cold["aliases"].items()):
                    if keyword not in cold["keywords"] and keyword not in hot["keywords"]:
                        del cold["aliases"][phrase]
                referenced_cold = {sid for node in cold["keywords"].values() for sid in node.get("sessions", ())}
                for sid in list(cold["sessions"]):
                    if sid not in referenced_cold:
                        del cold["sessions"][sid]

            for phrase, keyword in list(cold["aliases"].items()):
                if keyword in hot["keywords"]:
                    hot["aliases"].setdefault(phrase, keyword)
                    del cold["aliases"][phrase]
            for phrase, keyword in list(hot["aliases"].items()):
                if keyword not in hot["keywords"] and keyword in cold["keywords"]:
                    cold["aliases"][phrase] = hot["aliases"].pop(phrase)

            hot_sessions = {sid for node in hot["keywords"].values() for sid in node.get("sessions", ())}
            cold_sessions = {sid for node in cold["keywords"].values() for sid in node.get("sessions", ())}
            for sid in hot["sessions"].keys() & cold_sessions:
                cold["sessions"][sid] = hot["sessions"][sid]
            for sid in hot["sessions"].keys() & (cold_sessions - hot_sessions):
                del hot["sessions"][sid]

            cold_changed = cold != cold_before
            hot_changed = hot != hot_before
            if cold_changed or hot_changed or evicted_cold:
                revisions = _diff_revisions(hot_before, cold_before, hot, cold, archived_hot, evicted_cold)
                evicted_list = [r for r in revisions if r.get("reason") == "cold_limit_eviction"]
                # Validate both serialized payloads before replacing either file so
                # a MAX_YAML_BYTES overflow leaves YAML consistent and carries revisions.
                encoded_cold = _serialize(cold) if cold_changed else None
                encoded_hot = _serialize(hot) if hot_changed else None
                if encoded_cold is not None and len(encoded_cold) > MAX_YAML_BYTES:
                    raise StorageLimitError(
                        f"KGE YAML exceeds size limit in {self.archive_path.name} "
                        f"({len(encoded_cold)} > {MAX_YAML_BYTES} bytes)",
                        path=self.archive_path.name, size=len(encoded_cold), limit=MAX_YAML_BYTES,
                        revisions=revisions, evicted=evicted_list,
                    )
                if encoded_hot is not None and len(encoded_hot) > MAX_YAML_BYTES:
                    raise StorageLimitError(
                        f"KGE YAML exceeds size limit in {self.path.name} "
                        f"({len(encoded_hot)} > {MAX_YAML_BYTES} bytes)",
                        path=self.path.name, size=len(encoded_hot), limit=MAX_YAML_BYTES,
                        revisions=revisions, evicted=evicted_list,
                    )
                # Publish the destination of archived entries before removing their hot copies.
                if cold_changed:
                    _replace(self.archive_path, cold, encoded=encoded_cold,
                             revisions=revisions, evicted=evicted_list)
                if hot_changed:
                    _replace(self.path, hot, encoded=encoded_hot,
                             revisions=revisions, evicted=evicted_list)

        self.last_changes = revisions
        self.last_evicted = evicted_list
        if changes_out is not None:
            changes_out.extend(revisions)
        if evicted_cold and on_change is None and changes_out is None:
            sample = ", ".join(sorted(evicted_cold)[:5])
            sys.stderr.write(
                f"KGE warning: archive.yaml exceeded COLD_LIMIT ({COLD_LIMIT}); "
                f"evicted {len(evicted_cold)} oldest entries ({sample})\n"
            )
        if on_change is not None and revisions:
            on_change(revisions)

    def save(self, changes, *, lock_timeout=None, on_change=None, changes_out=None):
        """Merge a patch by keyword, alias and session ID under the writer lock."""
        collected = [] if changes_out is None else changes_out
        with self.edit(lock_timeout=lock_timeout, on_change=on_change, changes_out=collected) as (hot, _):
            for section in SECTIONS:
                hot[section].update(changes.get(section, {}))
            count = changes.get("meta", {}).get("turn_count", 0)
            hot["meta"]["turn_count"] = max(hot["meta"]["turn_count"], count)
        if on_change is None and changes_out is None and self.last_evicted:
            sample = ", ".join(r["keyword"] for r in self.last_evicted[:5])
            sys.stderr.write(
                f"KGE warning: archive.yaml exceeded COLD_LIMIT ({COLD_LIMIT}); "
                f"evicted {len(self.last_evicted)} oldest entries ({sample})\n"
            )
        return collected


def load(directory):
    return Store(directory).load()


def save(directory, changes, *, lock_timeout=None, on_change=None):
    return Store(directory).save(changes, lock_timeout=lock_timeout, on_change=on_change)
