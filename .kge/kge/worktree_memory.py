"""Cross-worktree memory discovery, privacy filtering, and merging.

Supports both:
- Auto-seeding a new worktree's local .kge/ store from the primary checkout,
  all accessible linked sibling worktrees, and non-deleted decisions from the
  project session index (for already-removed worktrees).
- Live read-only overlay across all sibling worktrees so subsequent notes
  saved in one worktree stay visible everywhere else.
"""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess

from . import capture, db, packer, project

SEED_MODES = ("auto", "all", "primary", "main", "worktrees", "none")
PRIVATE = frozenset({"private", "worktree-only"})
SAFE_FIELDS = ("ok", "fail", "where", "hash", "line_hash", "window_hash", "labels", "score", "superseded")
INHERITED_SOURCES = frozenset({"primary", "worktree", "history"})


@dataclass
class SourceStore:
    origin_type: str  # "primary", "worktree", or "history"
    origin_label: str  # Short scrubbed label (never an absolute host path)
    hot: dict
    cold: dict
    private_keys: set


def _linked(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _safe_label(value, fallback="worktree"):
    cleaned, count = capture.scrub_text(str(value or ""), 80)
    if count:
        return fallback
    safe = packer.safe_field(cleaned).strip()[:80]
    return safe or fallback


def _is_clean_text(value):
    if not value:
        return True
    if not isinstance(value, str):
        return False
    _, count = capture.scrub_text(value, max(len(value) + 1, 240))
    return count == 0


def _origin_label(path, is_primary):
    if is_primary:
        return "primary"
    try:
        branch = db.branch(path)
        if branch and branch != "*":
            return _safe_label(branch, _safe_label(path.name))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return _safe_label(path.name)


def validate_seed_mode(seed_from, *, allow_path=False):
    if seed_from is None:
        return "auto"
    if not isinstance(seed_from, str) or not seed_from.strip():
        raise ValueError("Expected seed_from to be one of: " + ", ".join(SEED_MODES))
    value = seed_from.strip()
    lowered = value.lower()
    if lowered in SEED_MODES:
        return lowered
    if allow_path:
        return value
    raise ValueError("Expected seed_from to be one of: " + ", ".join(SEED_MODES))


def _private_keywords(directory):
    """Return keywords that ever carried private/worktree-only labels in SQLite history."""
    path = directory / "memory.sqlite"
    for suffix in ("", "-journal", "-wal", "-shm"):
        if _linked(Path(str(path) + suffix)):
            return set()
    if not path.is_file():
        return set()
    hidden = set()
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as cx:
            cx.execute("PRAGMA trusted_schema=OFF")
            cx.execute("BEGIN")
            has_table = cx.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_revisions'"
            ).fetchone()
            if not has_table:
                return set()
            for col in ("new_json", "previous_json"):
                rows = cx.execute(
                    f"""SELECT DISTINCT keyword
                        FROM memory_revisions, json_each({col}, '$.labels') AS label
                        WHERE store='yaml'
                          AND {col} IS NOT NULL
                          AND json_valid({col})
                          AND label.value IN ('private', 'worktree-only')"""
                ).fetchall()
                for row in rows:
                    if isinstance(row[0], str) and row[0]:
                        hidden.add(row[0])
    except (OSError, sqlite3.Error, ValueError):
        return set()
    return hidden


def _read_source_store(kge_dir, source_root, *, is_primary, origin_label=None):
    """Safely load one sibling worktree's YAML stores without locking or following symlinks."""
    from . import yaml_store

    if _linked(kge_dir) or (os.name == "nt" and kge_dir.resolve() != kge_dir):
        return None
    if not kge_dir.is_dir():
        return None
    yaml_path = kge_dir / "memory.yaml"
    archive_path = kge_dir / "archive.yaml"
    if _linked(yaml_path) or _linked(archive_path):
        return None
    if not yaml_path.is_file() and not archive_path.is_file():
        return None
    try:
        store = yaml_store.Store(kge_dir, root=source_root)
        hot, cold = store.load_pair()
    except (OSError, ValueError, RuntimeError):
        return None
    private_keys = _private_keywords(kge_dir)
    origin_type = "primary" if is_primary else "worktree"
    label = origin_label if origin_label is not None else _origin_label(source_root, is_primary)
    return SourceStore(origin_type=origin_type, origin_label=label, hot=hot, cold=cold, private_keys=private_keys)


def _resolve_explicit_folder(root, raw_path):
    """Resolve a user-supplied CLI path pointing to a worktree root or .kge directory."""
    from . import project_sessions

    candidate = Path(raw_path).expanduser().absolute()
    if _linked(candidate):
        raise ValueError("Refusing symlink seed directory")
    if not candidate.is_dir():
        raise ValueError(f"Seed directory does not exist: {raw_path}")
    resolved = candidate.resolve()
    if (resolved / ".kge").is_dir() and not _linked(resolved / ".kge"):
        kge_dir = resolved / ".kge"
        source_root = resolved
    elif (resolved / "memory.yaml").is_file() or (resolved / "archive.yaml").is_file():
        kge_dir = resolved
        source_root = resolved.parent
    else:
        raise ValueError(f"No KGE memory files found in: {raw_path}")
    if _linked(kge_dir) or _linked(kge_dir / "memory.yaml") or _linked(kge_dir / "archive.yaml"):
        raise ValueError("Refusing symlinked KGE memory files in seed directory")
    if kge_dir.resolve() == (Path(root).resolve() / ".kge").resolve():
        return []
    primary = project.primary_worktree(root)
    is_primary = bool(primary and source_root.resolve() == primary.resolve())
    label = _origin_label(source_root, is_primary)
    if not is_primary:
        # Also recognize an explicit main checkout folder when invoked from a linked tree.
        try:
            if (source_root / ".git").is_dir() and project_sessions.same_project(Path(root).resolve(), source_root):
                is_primary = True
                label = "primary"
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    source = _read_source_store(kge_dir, source_root, is_primary=is_primary, origin_label=label)
    if source is None:
        raise ValueError(f"Could not read valid KGE memory from: {raw_path}")
    return [source]


def _load_history_source(root):
    """Build a low-priority fallback source from non-deleted decisions in sessions.sqlite.

    Allows newly created worktrees to inherit scrubbed decisions saved in
    previous worktrees that have already been removed.
    """
    from . import project_sessions, yaml_store

    try:
        dirs = project_sessions._git_dirs(Path(root).resolve())
        if not dirs:
            return None
        path = dirs[1] / "kge" / "sessions.sqlite"
        if not path.is_file():
            return None
        with closing(project_sessions._connect(path)) as cx:
            has_table = cx.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='handoffs'"
            ).fetchone()
            if not has_table:
                return None
            rows = cx.execute("SELECT updated, data FROM handoffs ORDER BY updated DESC").fetchall()
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
        return None

    keywords = {}
    sessions = {}
    best_ts = {}
    for updated, raw in rows:
        try:
            item = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(item, dict):
            continue
        decisions = item.get("decisions")
        if not isinstance(decisions, dict) or not decisions:
            continue
        try:
            ts_val = float(updated or item.get("updated_at") or 0)
            iso_ts = datetime.fromtimestamp(ts_val, tz=timezone.utc).isoformat() if ts_val > 0 else ""
        except (TypeError, ValueError, OSError, OverflowError):
            iso_ts = ""
        origin = _safe_label(item.get("branch") or item.get("worktree") or "history", "history")
        sid = f"history:{len(sessions)}"
        for key, note in decisions.items():
            if not isinstance(key, str) or not isinstance(note, dict):
                continue
            ok = note.get("ok", "") if isinstance(note.get("ok"), str) else ""
            fail = note.get("fail", "") if isinstance(note.get("fail"), str) else ""
            if not ok and not fail:
                continue
            if not _is_clean_text(ok) or not _is_clean_text(fail):
                continue
            if key in best_ts and iso_ts <= best_ts[key]:
                continue
            best_ts[key] = iso_ts
            entry = {
                "ok": ok,
                "fail": fail,
                "where": "",
                "score": 0.5,
                "links": {},
                "sessions": [sid] if iso_ts else [],
                "out": [],
                "_history_origin": origin,
            }
            keywords[key] = entry
        if iso_ts:
            sessions[sid] = {"ts": iso_ts, "kws": [], "delta": ""}

    if not keywords:
        return None
    hot = yaml_store.empty_memory()
    hot["keywords"] = keywords
    hot["sessions"] = sessions
    return SourceStore(origin_type="history", origin_label="history", hot=hot, cold=yaml_store.empty_memory(), private_keys=set())


def collect_sources(root, mode="all", *, allow_path=False, include_history=False):
    """Collect readable sibling memory sources according to the selected mode."""
    if not project.shared_enabled():
        return []
    resolved = validate_seed_mode(mode, allow_path=allow_path)
    if resolved == "none":
        return []
    root = Path(root).resolve()
    if resolved not in SEED_MODES:
        return _resolve_explicit_folder(root, resolved)
    if resolved == "main":
        resolved = "primary"

    include_primary = resolved in ("auto", "all", "primary")
    include_linked = resolved in ("auto", "all", "worktrees")
    sources = []
    for path, is_primary in project.sibling_worktrees(
        root, include_primary=include_primary, include_linked=include_linked, require_kge=True
    ):
        source = _read_source_store(path / ".kge", path, is_primary=is_primary)
        if source is not None:
            sources.append(source)
    if include_history and include_linked:
        history = _load_history_source(root)
        if history is not None:
            sources.append(history)
    return sources


def _is_original_node(source_type, node):
    if source_type == "history":
        return False
    return not node.get("seeded_from") and node.get("source") not in INHERITED_SOURCES


def _tier_rank(source_type):
    if source_type == "primary":
        return 2
    if source_type == "worktree":
        return 1
    return 0


def _sanitize_node(node, source, *, visible_keys, local_keys, for_seed):
    entry = {field: node[field] for field in SAFE_FIELDS if field in node}
    if "labels" in entry:
        entry["labels"] = list(entry["labels"])
    links = {}
    for rel, targets in node.get("links", {}).items():
        kept = [target for target in targets if target in visible_keys or target in local_keys]
        if kept:
            links[rel] = kept
    entry["links"] = links
    entry["sessions"] = []
    entry["out"] = []
    entry["source"] = source.origin_type
    origin = node.get("_history_origin") or source.origin_label
    if for_seed:
        entry["seeded_from"] = "primary" if source.origin_type == "primary" else origin
    elif source.origin_type != "primary":
        entry["origin"] = origin
    return entry


def merge_into(local_hot, local_cold, sources, *, for_seed=False):
    """Merge non-private keywords, links, and aliases from sources without touching local names.

    Conflict resolution prefers:
    1. Local worktree notes (never overwritten)
    2. Original authored notes over unedited seeded copies or session history fallbacks
    3. Newer latest session timestamp
    4. Primary checkout over linked worktrees over removed-worktree history
    """
    from . import recall, yaml_store

    if not sources:
        return local_hot, local_cold, {
            "sources": [], "keywords_added": 0, "archived_added": 0, "aliases_added": 0,
        }

    local_keys = local_hot["keywords"].keys() | local_cold["keywords"].keys()
    local_aliases = local_hot["aliases"].keys() | local_cold["aliases"].keys()

    winners = {}  # key -> (rank, tier, source, node)
    alias_winners = {}  # phrase -> (rank, source, target)
    contributing_sources = []

    for source in sources:
        combined_sessions = {**source.cold.get("sessions", {}), **source.hot.get("sessions", {})}
        for tier, data in (("cold", source.cold), ("hot", source.hot)):
            for key, node in data.get("keywords", {}).items():
                if key in local_keys or recall.normalize(key) in local_aliases:
                    continue
                if key in source.private_keys:
                    continue
                if PRIVATE.intersection(node.get("labels", ())):
                    continue
                if not _is_clean_text(node.get("ok", "")) or not _is_clean_text(node.get("fail", "")):
                    continue
                if not _is_clean_text(node.get("where", "")):
                    continue
                ts = yaml_store._latest_ts(node, combined_sessions)
                rank = (
                    _is_original_node(source.origin_type, node),
                    ts,
                    _tier_rank(source.origin_type),
                    tier == "hot",
                    source.origin_label,
                )
                current = winners.get(key)
                if current is None or rank > current[0]:
                    winners[key] = (rank, tier, source, node)

    contributing_sources = list(dict.fromkeys(
        node.get("_history_origin") or source.origin_label
        for _, _, source, node in winners.values()
    ))

    visible_keys = set(winners.keys())
    merged_hot = {
        **local_hot,
        "keywords": dict(local_hot["keywords"]),
        "aliases": dict(local_hot["aliases"]),
    }
    merged_cold = {
        **local_cold,
        "keywords": dict(local_cold["keywords"]),
        "aliases": dict(local_cold["aliases"]),
    }

    keywords_added = 0
    archived_added = 0
    for key, (_, tier, source, node) in winners.items():
        entry = _sanitize_node(node, source, visible_keys=visible_keys, local_keys=local_keys, for_seed=for_seed)
        if tier == "hot":
            merged_hot["keywords"][key] = entry
            keywords_added += 1
        else:
            merged_cold["keywords"][key] = entry
            archived_added += 1

    # Resolve aliases pointing at visible winning keywords.
    for source in sources:
        combined_sessions = {**source.cold.get("sessions", {}), **source.hot.get("sessions", {})}
        for tier in ("cold", "hot"):
            data = source.cold if tier == "cold" else source.hot
            for phrase, target in data.get("aliases", {}).items():
                if target not in visible_keys or phrase in local_aliases or phrase in local_keys:
                    continue
                if not _is_clean_text(phrase):
                    continue
                win_source = winners[target][2]
                win_node = winners[target][3]
                same_source = source is win_source
                ts = yaml_store._latest_ts(win_node, combined_sessions) if same_source else ""
                rank = (
                    same_source,
                    _is_original_node(source.origin_type, win_node),
                    ts,
                    _tier_rank(source.origin_type),
                    source.origin_label,
                )
                current = alias_winners.get(phrase)
                if current is None or rank > current[0]:
                    alias_winners[phrase] = (rank, target)

    aliases_added = 0
    for phrase, (_, target) in alias_winners.items():
        if target in merged_hot["keywords"]:
            merged_hot["aliases"][phrase] = target
        else:
            merged_cold["aliases"][phrase] = target
        aliases_added += 1

    return merged_hot, merged_cold, {
        "sources": contributing_sources,
        "keywords_added": keywords_added,
        "archived_added": archived_added,
        "aliases_added": aliases_added,
    }


def rebalance_pair(hot, cold):
    """Apply KGE hot/cold limits and alias tier consistency before writing seeded snapshots."""
    from . import yaml_store

    if len(hot["keywords"]) > yaml_store.HOT_LIMIT:
        for key, node in list(hot["keywords"].items()):
            if node.get("score", 0) < yaml_store.COLD_SCORE:
                cold["keywords"][key] = hot["keywords"].pop(key)
    if len(hot["keywords"]) > yaml_store.HOT_LIMIT:
        overflow = len(hot["keywords"]) - yaml_store.HOT_LIMIT
        evict = sorted(
            hot["keywords"],
            key=lambda key: (hot["keywords"][key].get("score", 0), yaml_store._latest_ts(hot["keywords"][key], hot["sessions"]), key),
        )[:overflow]
        for key in evict:
            cold["keywords"][key] = hot["keywords"].pop(key)

    if len(cold["keywords"]) > yaml_store.COLD_LIMIT:
        drop = len(cold["keywords"]) - yaml_store.COLD_LIMIT
        oldest = sorted(
            cold["keywords"],
            key=lambda key: (cold["keywords"][key].get("score", 0),
                             yaml_store._latest_ts(cold["keywords"][key], cold["sessions"], hot["sessions"]), key),
        )[:drop]
        for key in oldest:
            cold["keywords"].pop(key, None)

    for phrase, key in list(cold["aliases"].items()):
        if key in hot["keywords"]:
            hot["aliases"].setdefault(phrase, key)
            del cold["aliases"][phrase]
        elif key not in cold["keywords"]:
            del cold["aliases"][phrase]
    for phrase, key in list(hot["aliases"].items()):
        if key not in hot["keywords"]:
            if key in cold["keywords"]:
                cold["aliases"][phrase] = hot["aliases"].pop(phrase)
            else:
                del hot["aliases"][phrase]
