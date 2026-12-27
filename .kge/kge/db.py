"""SQLite storage and shared validation for the KGE engines."""

from contextlib import contextmanager
import json
import math
from pathlib import Path, PurePosixPath
import re
import sqlite3
import time

ROOT = Path(__file__).resolve().parents[2]
ANCHOR_LIMIT = 40
MAX_ALIAS_CHARS = 120
RELATIONS = ("causes", "fixes", "depends_on", "breaks", "part_of")
SLUG = r"[a-z0-9][a-z0-9_-]*(?::[a-z0-9][a-z0-9_-]*)*"
DIRECTIVE = r"@[a-z][a-z0-9_]*"
SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    slug TEXT PRIMARY KEY, parent TEXT REFERENCES nodes(slug) ON DELETE SET NULL,
    tier INTEGER NOT NULL CHECK (tier IN (1,2)),
    score REAL NOT NULL CHECK (score BETWEEN 0 AND 1),
    where_ref TEXT NOT NULL DEFAULT '', git_hash TEXT NOT NULL DEFAULT '',
    ok_note TEXT NOT NULL DEFAULT '', fail_note TEXT NOT NULL DEFAULT '',
    out_tokens TEXT NOT NULL DEFAULT '', last_hit_turn INTEGER NOT NULL,
    updated_at REAL NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS nodes_location ON nodes(where_ref);
CREATE TABLE IF NOT EXISTS edges (
    src TEXT REFERENCES nodes(slug) ON DELETE CASCADE,
    dst TEXT REFERENCES nodes(slug) ON DELETE CASCADE,
    rel TEXT CHECK (rel IN ('causes','fixes','depends_on','breaks','part_of')),
    weight REAL NOT NULL CHECK (weight BETWEEN 0 AND 1),
    PRIMARY KEY (src,dst,rel)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst);
CREATE TABLE IF NOT EXISTS aliases (
    phrase TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('kw','out')),
    target TEXT NOT NULL, hits INTEGER NOT NULL DEFAULT 1
);
CREATE VIRTUAL TABLE IF NOT EXISTS aliases_fts USING
    fts5(phrase, content='aliases', tokenize='trigram');
CREATE TRIGGER IF NOT EXISTS aliases_insert AFTER INSERT ON aliases BEGIN
    INSERT INTO aliases_fts(rowid, phrase) VALUES (new.rowid, new.phrase);
END;
CREATE TRIGGER IF NOT EXISTS aliases_delete AFTER DELETE ON aliases BEGIN
    INSERT INTO aliases_fts(aliases_fts, rowid, phrase) VALUES ('delete', old.rowid, old.phrase);
END;
CREATE TRIGGER IF NOT EXISTS aliases_cleanup AFTER DELETE ON nodes BEGIN
    DELETE FROM aliases WHERE kind = 'kw' AND target = '#' || old.slug;
END;
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY, anchors TEXT NOT NULL, delta TEXT NOT NULL,
    turn_count INTEGER NOT NULL, created_at REAL NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
"""


def connect(root=ROOT):
    path = Path(root) / ".kge" / "memory.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    cx = sqlite3.connect(path, timeout=5, isolation_level=None)
    cx.row_factory = sqlite3.Row
    try:
        cx.execute("PRAGMA foreign_keys=ON")
        cx.execute("PRAGMA busy_timeout=5000")
        deadline = time.monotonic() + 5
        while True:
            try:
                mode = cx.execute("PRAGMA journal_mode").fetchone()[0]
                if mode != "wal":
                    mode = cx.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                if mode != "wal":
                    raise sqlite3.OperationalError("Could not enable WAL for the KGE database")
                break
            except sqlite3.OperationalError as error:
                # SQLite can return SQLITE_BUSY without waiting during the first WAL transition.
                if "locked" not in str(error).lower() or time.monotonic() >= deadline:
                    raise
                time.sleep(0.005)
        version = cx.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            cx.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA}\nPRAGMA user_version=1;\nCOMMIT;")
        elif version != 1:
            raise sqlite3.DatabaseError(f"Unsupported KGE database schema version {version}")
        return cx
    except sqlite3.Error:
        cx.close()
        raise


@contextmanager
def write(cx):
    cx.execute("BEGIN IMMEDIATE")
    try:
        yield
        cx.commit()
    except BaseException:
        cx.rollback()
        raise


def get_meta(cx, key, default=None):
    row = cx.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def set_meta(cx, key, value):
    cx.execute(
        "INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value, separators=(",", ":"))),
    )


def slug_id(value):
    if not isinstance(value, str):
        raise ValueError("Expected a keyword slug")
    value = value.strip().lower().removeprefix("#")
    if len(value) > 96 or not re.fullmatch(SLUG, value):
        raise ValueError("Invalid keyword slug")
    return value


def directives(value):
    if isinstance(value, str):
        value = value.split()
    if not isinstance(value, (tuple, list)) or any(
        not isinstance(token, str) or len(token) > 40 or not re.fullmatch(DIRECTIVE, token)
        for token in value
    ):
        raise ValueError("Expected space-separated @out directives")
    return tuple(dict.fromkeys(value))


def clean_text(value, limit):
    if not isinstance(value, str):
        raise ValueError("Expected text")
    return " ".join(value[:limit * 4].split())[:limit]


def path_ref(value):
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ValueError("Expected a repository-relative file path")
    normalized = value.replace("\\", "/")
    match = re.fullmatch(r"(.+?)(?::([1-9][0-9]*))?", normalized)
    if not match:
        raise ValueError("Invalid file reference")
    path = PurePosixPath(match[1])
    if (
        path.is_absolute() or ":" in match[1]
        or any(ord(char) < 32 for char in match[1]) or ".." in path.parts or not path.parts
        or path.parts[0] in (".git", ".kge")
    ):
        raise ValueError("File reference must name a worktree file")
    return path.as_posix() + (f":{match[2]}" if match[2] else "")


def file_part(where_ref):
    return where_ref.rsplit(":", 1)[0]


def unit_number(value):
    if (
        isinstance(value, bool) or not isinstance(value, (int, float))
        or not math.isfinite(value) or not 0 <= value <= 1
    ):
        raise ValueError("Expected a number between 0 and 1")
    return float(value)


def anchors(cx):
    return cx.execute(
        "SELECT slug, score FROM nodes WHERE tier=1 ORDER BY score DESC, last_hit_turn DESC, slug LIMIT ?",
        (ANCHOR_LIMIT,),
    ).fetchall()


def rebalance(cx):
    cx.execute("""
        WITH ranked AS (
            SELECT slug FROM nodes WHERE score >= 0.80
            ORDER BY score DESC, last_hit_turn DESC, slug LIMIT ?
        )
        UPDATE nodes SET tier=CASE WHEN slug IN (SELECT slug FROM ranked) THEN 1 ELSE 2 END
        WHERE tier=1 OR score >= 0.80
    """, (ANCHOR_LIMIT,))


def upsert_node(cx, slug, *, parent=None, where_ref="", git_hash="", ok_note="",
                fail_note="", out_tokens=(), score=0.8):
    slug = slug_id(slug)
    parent = slug_id(parent) if parent else None
    if parent:
        exists = cx.execute("SELECT 1 FROM nodes WHERE slug=?", (parent,)).fetchone()
        if not exists:
            raise ValueError("Parent keyword was not found")
        cycle = cx.execute("""
            WITH RECURSIVE lineage(slug) AS (
                SELECT ? UNION SELECT nodes.parent FROM nodes JOIN lineage USING(slug)
                WHERE nodes.parent IS NOT NULL
            )
            SELECT 1 FROM lineage WHERE slug=?
        """, (parent, slug)).fetchone()
        if cycle:
            raise ValueError("Parent would create a cycle")
    score = unit_number(score)
    if score < 0.4:
        return False
    cx.execute("""
        INSERT INTO nodes VALUES (?,?,2,?,?,?,?,?,?,?,?)
        ON CONFLICT(slug) DO UPDATE SET parent=excluded.parent, score=excluded.score,
            where_ref=excluded.where_ref, git_hash=excluded.git_hash, ok_note=excluded.ok_note,
            fail_note=excluded.fail_note, out_tokens=excluded.out_tokens,
            last_hit_turn=excluded.last_hit_turn, updated_at=excluded.updated_at
    """, (slug, parent, score, path_ref(where_ref) if where_ref else "", git_hash,
          clean_text(ok_note, 240), clean_text(fail_note, 180), " ".join(directives(out_tokens)),
          get_meta(cx, "turn", 0), time.time()))
    return True


def link(cx, src, dst, rel, weight):
    if rel not in RELATIONS:
        raise ValueError("Invalid edge relationship")
    src, dst = slug_id(src), slug_id(dst)
    if src == dst:
        raise ValueError("Link must connect two different keywords")
    cx.execute("""
        INSERT INTO edges VALUES (?,?,?,?)
        ON CONFLICT(src,dst,rel) DO UPDATE SET weight=excluded.weight
    """, (src, dst, rel, unit_number(weight)))


def normalize_phrase(value):
    if not isinstance(value, str):
        raise ValueError("Expected an alias phrase")
    return " ".join(re.findall(r"\w+", value.casefold()))


def learn_alias(cx, phrase, kind, target):
    phrase = normalize_phrase(phrase)
    if not phrase or len(phrase) > MAX_ALIAS_CHARS:
        raise ValueError(f"Alias phrase must contain 1–{MAX_ALIAS_CHARS} characters")
    if kind == "kw":
        slug = slug_id(target)
        if not cx.execute("SELECT 1 FROM nodes WHERE slug=?", (slug,)).fetchone():
            raise ValueError("Alias target keyword was not found")
        target = "#" + slug
    elif kind == "out":
        tokens = directives(target)
        if not tokens:
            raise ValueError("Alias needs at least one directive")
        target = " ".join(tokens)
    else:
        raise ValueError("Invalid alias kind")
    cx.execute("""
        INSERT INTO aliases(phrase,kind,target) VALUES (?,?,?)
        ON CONFLICT(phrase) DO UPDATE SET kind=excluded.kind, target=excluded.target
    """, (phrase, kind, target))
    return phrase
