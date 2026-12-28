"""Atomic dict-backed memory with a hot snapshot and an explicit cold archive."""

from contextlib import contextmanager
import os
from pathlib import Path
import time

import yaml

LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)
VERSION = "kge-dict-v2"
HOT_LIMIT = 400
COLD_SCORE = 0.30
SECTIONS = ("keywords", "aliases", "sessions")


def empty_memory():
    return {"meta": {"version": VERSION, "turn_count": 0}, **{key: {} for key in SECTIONS}}


def dump(data, *, compact=False):
    return yaml.dump(data, Dumper=DUMPER, allow_unicode=True, sort_keys=False,
                     default_flow_style=compact, width=10_000 if compact else 100)


def _load(path):
    try:
        with path.open(encoding="utf-8") as source:
            data = yaml.load(source, Loader=LOADER)
    except FileNotFoundError:
        return empty_memory()
    except yaml.YAMLError as error:
        raise ValueError(f"Invalid KGE YAML in {path.name}") from error
    if not isinstance(data, dict) or any(not isinstance(data.get(key, {}), dict)
                                        for key in ("meta", *SECTIONS)):
        raise ValueError(f"Expected mapping sections in {path.name}")
    if data.get("meta", {}).get("version", VERSION) != VERSION:
        raise ValueError(f"Unsupported memory version in {path.name}")
    memory = empty_memory()
    for key in memory:
        memory[key].update(data.get(key, {}))
    return memory


@contextmanager
def _locked(path):
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+b") as lock:
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + 10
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

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        # Closing the descriptor releases the lock, including on error.
        yield


def _replace(path, memory):
    contents = dump(memory)
    temporary = path.with_suffix(".yaml.tmp")
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
                       "w", encoding="utf-8", newline="\n") as target:
            target.write(contents)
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
        state = path.stat()
    except FileNotFoundError:
        return None
    return state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns


class Store:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = self.directory / "memory.yaml"
        self.archive_path = self.directory / "archive.yaml"
        self._cache = {}

    def load(self, *, archive=False):
        """Return a read-only-by-convention snapshot, reloaded after atomic replacement."""
        path = self.archive_path if archive else self.path
        signature = _signature(path)
        cached = self._cache.get(path)
        if cached is None or signature != cached[0]:
            cached = signature, _load(path)
            self._cache[path] = cached
        return cached[1]

    @contextmanager
    def edit(self):
        """Hold one lock for reads, edits and replacements across both files."""
        self.directory.mkdir(parents=True, exist_ok=True)
        with _locked(self.directory / "memory.lock"):
            hot = _load(self.path)
            cold = _load(self.archive_path)
            yield hot, cold
            if len(hot["keywords"]) > HOT_LIMIT:
                for keyword, node in list(hot["keywords"].items()):
                    if node.get("score", 0) < COLD_SCORE:
                        cold["keywords"][keyword] = hot["keywords"].pop(keyword)

            for phrase, keyword in cold["aliases"].items():
                if keyword in hot["keywords"]:
                    hot["aliases"].setdefault(phrase, keyword)
            for phrase, keyword in list(hot["aliases"].items()):
                if keyword not in hot["keywords"] and keyword in cold["keywords"]:
                    cold["aliases"][phrase] = hot["aliases"].pop(phrase)

            hot_sessions = {sid for node in hot["keywords"].values() for sid in node.get("sessions", ())}
            cold_sessions = {sid for node in cold["keywords"].values() for sid in node.get("sessions", ())}
            for sid in hot["sessions"].keys() & cold_sessions:
                cold["sessions"][sid] = hot["sessions"][sid]
            for sid in hot["sessions"].keys() & (cold_sessions - hot_sessions):
                del hot["sessions"][sid]

            # Publish the destination of archived entries before removing their hot copies.
            if cold != _load(self.archive_path):
                _replace(self.archive_path, cold)
            if hot != _load(self.path):
                _replace(self.path, hot)

    def save(self, changes):
        """Merge a patch by keyword, alias and session ID under the writer lock."""
        with self.edit() as (hot, _):
            for section in SECTIONS:
                hot[section].update(changes.get(section, {}))
            count = changes.get("meta", {}).get("turn_count", 0)
            hot["meta"]["turn_count"] = max(hot["meta"]["turn_count"], count)


def load(directory):
    return Store(directory).load()


def save(directory, changes):
    Store(directory).save(changes)
