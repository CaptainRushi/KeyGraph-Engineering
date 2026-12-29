"""SQLite storage and shared validation for the KGE engines."""

from contextlib import contextmanager
import json
import math
from pathlib import Path, PurePosixPath
import re
import sqlite3
import time
import zlib

ROOT = Path(__file__).resolve().parents[2]
ANCHOR_LIMIT = 40
MAX_ALIAS_CHARS = 120
KINDS = ("invariant", "decision", "dead_end", "file_log")
INVARIANT_FLOOR = 0.60
SESSION_LIMIT = 50
SHADOW_LIMIT = 500
_maintenance = {}
RELATIONS = ("causes", "fixes", "depends_on", "breaks", "part_of")
SLUG = r"[a-z0-9][a-z0-9_-]*(?::[a-z0-9][a-z0-9_-]*)*"
DIRECTIVE = r"(?:@max_diff_lines:[0-9]{1,6}|@only_files:[A-Za-z0-9_./*?\[\]-]{1,120}|@[a-z][a-z0-9_]*)"
SECRET_NAMES = frozenset({
    ".env", ".netrc", ".npmrc", ".pypirc", "credentials", "credentials.json",
    "id_dsa", "id_ecdsa",
})
SECRET_PREFIXES = (".env.", "id_rsa", "id_ed25519")
SECRET_SUFFIXES = (
    ".jsonl", ".sqlite", ".sqlite-wal", ".sqlite-shm",
    ".pem", ".key", ".p12", ".pfx", ".keystore", ".kdbx",
)
KGE_INTERNAL = frozenset({"memory.yaml", "archive.yaml", "memory.lock", "hook.sock"})
TEST_PATH = re.compile(r"(?:^|/)(?:tests?|__tests__)/|(?:^|/)test_|[._](?:test|spec)\.[^.]+$")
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

MIGRATION_2 = """
ALTER TABLE nodes ADD COLUMN kind TEXT NOT NULL DEFAULT 'decision';
ALTER TABLE nodes ADD COLUMN recall_hits INTEGER NOT NULL DEFAULT 0;
ALTER TABLE nodes ADD COLUMN line_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE nodes ADD COLUMN window_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE nodes ADD COLUMN err_sig TEXT NOT NULL DEFAULT '';
ALTER TABLE nodes ADD COLUMN failures INTEGER NOT NULL DEFAULT 0;
ALTER TABLE nodes ADD COLUMN injected_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE nodes ADD COLUMN helped_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE nodes ADD COLUMN scope TEXT NOT NULL DEFAULT '*';
ALTER TABLE nodes ADD COLUMN archive BLOB;
ALTER TABLE sessions ADD COLUMN scope TEXT NOT NULL DEFAULT '*';
UPDATE nodes SET kind='file_log' WHERE slug LIKE 'file:%' AND substr(ok_note,1,7)='Edited ';
CREATE INDEX nodes_error ON nodes(err_sig, scope) WHERE err_sig <> '';
CREATE TABLE session_cache (
    session_id TEXT PRIMARY KEY, state TEXT NOT NULL, touched REAL NOT NULL
) WITHOUT ROWID;
CREATE TABLE shadow_aliases (
    phrase TEXT NOT NULL, slug TEXT NOT NULL REFERENCES nodes(slug) ON DELETE CASCADE,
    turn_id TEXT NOT NULL, observed REAL NOT NULL, PRIMARY KEY(phrase,slug)
) WITHOUT ROWID;
CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE);
CREATE TABLE cochanges (
    scope TEXT NOT NULL, src INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    dst INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    weight REAL NOT NULL, seen INTEGER NOT NULL, PRIMARY KEY(scope,src,dst)
) WITHOUT ROWID;
CREATE INDEX cochanges_dst ON cochanges(scope,dst);
"""


MIGRATION_3 = """
DROP TRIGGER IF EXISTS aliases_insert;
DROP TRIGGER IF EXISTS aliases_delete;
DROP TRIGGER IF EXISTS aliases_cleanup;
DROP TABLE IF EXISTS aliases_fts;
CREATE TABLE aliases_v3 (
    phrase TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('kw','out')),
    target TEXT NOT NULL, hits INTEGER NOT NULL DEFAULT 1,
    scope TEXT NOT NULL DEFAULT '*',
    PRIMARY KEY (phrase, scope)
);
INSERT INTO aliases_v3(phrase,kind,target,hits,scope)
SELECT a.phrase, a.kind, a.target, a.hits,
       CASE WHEN a.kind='kw' THEN COALESCE((SELECT n.scope FROM nodes n WHERE n.slug=substr(a.target,2)), '*')
            ELSE '*' END
FROM aliases a;
DROP TABLE aliases;
ALTER TABLE aliases_v3 RENAME TO aliases;
CREATE VIRTUAL TABLE aliases_fts USING
    fts5(phrase, content='aliases', tokenize='trigram');
INSERT INTO aliases_fts(aliases_fts) VALUES ('rebuild');
CREATE TRIGGER aliases_insert AFTER INSERT ON aliases BEGIN
    INSERT INTO aliases_fts(rowid, phrase) VALUES (new.rowid, new.phrase);
END;
CREATE TRIGGER aliases_delete AFTER DELETE ON aliases BEGIN
    INSERT INTO aliases_fts(aliases_fts, rowid, phrase) VALUES ('delete', old.rowid, old.phrase);
END;
CREATE TRIGGER aliases_cleanup AFTER DELETE ON nodes BEGIN
    DELETE FROM aliases WHERE kind = 'kw' AND target = '#' || old.slug;
END;
"""

MIGRATION_4 = """
CREATE TABLE graphify_nodes (
    slug TEXT PRIMARY KEY REFERENCES nodes(slug) ON DELETE CASCADE,
    scope TEXT NOT NULL,
    source TEXT NOT NULL,
    label TEXT NOT NULL,
    symbol TEXT NOT NULL
) WITHOUT ROWID;
CREATE INDEX graphify_source ON graphify_nodes(scope,source);
CREATE INDEX graphify_symbol ON graphify_nodes(scope,symbol);
CREATE TABLE graphify_edges (
    src TEXT NOT NULL REFERENCES graphify_nodes(slug) ON DELETE CASCADE,
    dst TEXT NOT NULL REFERENCES graphify_nodes(slug) ON DELETE CASCADE,
    rel TEXT NOT NULL,
    where_ref TEXT NOT NULL,
    confidence TEXT NOT NULL,
    confidence_score REAL,
    also_seen TEXT NOT NULL,
    PRIMARY KEY (src,dst,rel,where_ref)
) WITHOUT ROWID;
CREATE INDEX graphify_dst ON graphify_edges(dst);
"""

MIGRATION_5 = """
CREATE TABLE work_checkpoints (
    scope TEXT NOT NULL, task TEXT NOT NULL, session_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('open','done')),
    revision INTEGER NOT NULL, state TEXT NOT NULL, updated REAL NOT NULL,
    PRIMARY KEY(scope,task)
) WITHOUT ROWID;
CREATE INDEX work_session ON work_checkpoints(scope,status,session_id,updated);
CREATE TABLE check_receipts (
    scope TEXT NOT NULL, task TEXT NOT NULL, invocation TEXT NOT NULL,
    kind TEXT NOT NULL, label TEXT NOT NULL, result TEXT NOT NULL,
    snapshot TEXT NOT NULL, exit_code INTEGER NOT NULL, finished REAL NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY(scope,task,invocation)
) WITHOUT ROWID;
CREATE INDEX check_recent ON check_receipts(scope,task,finished);
"""


MIGRATION_6 = """
ALTER TABLE nodes ADD COLUMN labels TEXT NOT NULL DEFAULT '[]';
CREATE TABLE IF NOT EXISTS memory_embeddings (
    source TEXT NOT NULL,
    item_key TEXT NOT NULL,
    model_id TEXT NOT NULL,
    dims INTEGER NOT NULL,
    text_hash TEXT NOT NULL,
    vector BLOB NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (source, item_key, model_id)
);
"""


def run_sql(cx, script):
    statement = ""
    for line in script.splitlines():
        statement += line + "\n"
        if sqlite3.complete_statement(statement):
            cx.execute(statement)
            statement = ""


def migrate(cx):
    version = cx.execute("PRAGMA user_version").fetchone()[0]
    if version == 6:
        return
    with write(cx):
        version = cx.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            cx.execute("PRAGMA auto_vacuum=INCREMENTAL")
            run_sql(cx, SCHEMA)
            version = 1
        if version == 1:
            run_sql(cx, MIGRATION_2)
            version = 2
        if version == 2:
            run_sql(cx, MIGRATION_3)
            version = 3
        if version == 3:
            run_sql(cx, MIGRATION_4)
            version = 4
        if version == 4:
            run_sql(cx, MIGRATION_5)
            version = 5
        if version == 5:
            run_sql(cx, MIGRATION_6)
            cx.execute("PRAGMA user_version=6")
        elif version != 6:
            raise sqlite3.DatabaseError(f"Unsupported KGE database schema version {version}")


def connect(root=ROOT):
    path = Path(root) / ".kge" / "memory.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    cx = sqlite3.connect(path, timeout=5, isolation_level=None)
    cx.row_factory = sqlite3.Row
    try:
        cx.execute("PRAGMA foreign_keys=ON")
        cx.execute("PRAGMA busy_timeout=5000")
        cx.execute("PRAGMA synchronous=NORMAL")
        cx.execute("PRAGMA cache_size=-384")
        if not path.stat().st_size:
            cx.execute("PRAGMA page_size=2048")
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
        migrate(cx)
        if not cx.execute("PRAGMA auto_vacuum").fetchone()[0]:
            try:
                cx.execute("PRAGMA auto_vacuum=INCREMENTAL")
                cx.execute("VACUUM")
            except sqlite3.OperationalError as error:
                if "locked" not in str(error).lower():
                    raise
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
        not isinstance(token, str) or not re.fullmatch(DIRECTIVE, token)
        or len(token) > (132 if token.startswith("@only_files:") else 40)
        or (token.startswith("@only_files:") and (
            token[12:].startswith("/") or ".." in token[12:].split("/")
        ))
        for token in value
    ):
        raise ValueError("Expected space-separated @out directives")
    return tuple(dict.fromkeys(value))


def clean_text(value, limit):
    if not isinstance(value, str):
        raise ValueError("Expected text")
    return " ".join(value[:limit * 4].split())[:limit]


def is_secret_path(path):
    relative = path if isinstance(path, PurePosixPath) else PurePosixPath(str(path).replace("\\", "/"))
    if not relative.parts:
        return False
    name = relative.name.casefold()
    return (
        ".git" in relative.parts
        or name in SECRET_NAMES or name.startswith(SECRET_PREFIXES)
        or name.endswith(SECRET_SUFFIXES)
        or (relative.parts[0] == ".kge" and (
            name.startswith("memory.sqlite") or name in KGE_INTERNAL or name.endswith(".tmp")
        ))
    )


def path_ref(value, *, source=False):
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
        or is_secret_path(path) or (not source and path.parts[0] == ".kge")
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


def git_head(root):
    git = Path(root) / ".git"
    try:
        if git.is_file():
            pointer = git.read_text(encoding="utf-8").strip().removeprefix("gitdir: ")
            git = git.parent / pointer
        return (git / "HEAD").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def branch(root):
    head = git_head(root)
    prefix = "ref: refs/heads/"
    return head[len(prefix):] if head.startswith(prefix) else ""


def work_scope(root):
    """Branch identity for durable work checkpoints, including detached worktrees."""
    ref = git_head(root)
    if ref.startswith("ref: refs/heads/"):
        return ref
    return "detached:" + ref if re.fullmatch(r"[0-9a-f]{40,64}", ref) else "worktree"


def check_scope(scope):
    if not isinstance(scope, str) or not re.fullmatch(r"\*|[^\s\x00-\x1f*]{1,128}", scope):
        raise ValueError("Expected a branch scope or *")
    return scope


def anchors(cx, scope=""):
    return cx.execute(
        """WITH chosen AS (
               SELECT slug,score,scope FROM nodes WHERE tier=1 AND scope IN ('*',?)
               ORDER BY score DESC, last_hit_turn DESC, CASE WHEN scope='*' THEN 1 ELSE 0 END, slug
               LIMIT ?
           )
           SELECT slug,score FROM chosen
           ORDER BY CASE WHEN scope='*' THEN 0 ELSE 1 END, slug""",
        (scope, ANCHOR_LIMIT),
    ).fetchall()


def rebalance(cx):
    cx.execute("""
        WITH ranked AS (
            SELECT slug, row_number() OVER (
                PARTITION BY scope ORDER BY score + CASE tier WHEN 1 THEN 0.025 ELSE 0 END DESC, slug
            ) AS position FROM nodes WHERE score >= 0.80 OR (tier=1 AND score >= 0.77)
        )
        UPDATE nodes SET tier=CASE WHEN slug IN (SELECT slug FROM ranked WHERE position<=?) THEN 1 ELSE 2 END
        WHERE tier=1 OR score >= 0.80
    """, (ANCHOR_LIMIT,))


def upsert_node(cx, slug, *, parent=None, where_ref="", git_hash="", ok_note="",
                fail_note="", out_tokens=(), score=0.8, kind="decision", scope="*",
                line_hash="", window_hash="", err_sig="", source_ref=False):
    slug = slug_id(slug)
    if kind not in KINDS:
        raise ValueError("Invalid memory kind")
    scope = check_scope(scope)
    parent = slug_id(parent) if parent else None
    if parent:
        exists = cx.execute("SELECT 1 FROM nodes WHERE slug=? AND scope IN ('*',?)", (parent, scope)).fetchone()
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
    if kind == "invariant":
        score = max(score, INVARIANT_FLOOR)
    if score < 0.4:
        return False
    cx.execute("""
        INSERT INTO nodes(slug,parent,tier,score,where_ref,git_hash,ok_note,fail_note,out_tokens,last_hit_turn,
                          updated_at,kind,scope,line_hash,window_hash,err_sig)
        VALUES (?,?,2,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(slug) DO UPDATE SET parent=excluded.parent, score=excluded.score,
            where_ref=excluded.where_ref, git_hash=excluded.git_hash, ok_note=excluded.ok_note,
            fail_note=excluded.fail_note, out_tokens=excluded.out_tokens,
            last_hit_turn=excluded.last_hit_turn, updated_at=excluded.updated_at,
            kind=excluded.kind, scope=excluded.scope, line_hash=excluded.line_hash,
            window_hash=excluded.window_hash, err_sig=excluded.err_sig, archive=NULL
    """, (slug, parent, score, path_ref(where_ref, source=source_ref) if where_ref else "", git_hash,
          clean_text(ok_note, 240), clean_text(fail_note, 180), " ".join(directives(out_tokens)),
          get_meta(cx, "turn", 0), time.time(), kind, scope, line_hash, window_hash, err_sig))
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


def learn_alias(cx, phrase, kind, target, scope=None):
    phrase = normalize_phrase(phrase)
    if not phrase or len(phrase) > MAX_ALIAS_CHARS:
        raise ValueError(f"Alias phrase must contain 1–{MAX_ALIAS_CHARS} characters")
    if scope is not None:
        scope = check_scope(scope or "*")
    if kind == "kw":
        slug = slug_id(target)
        if scope is None:
            row = cx.execute("SELECT scope FROM nodes WHERE slug=?", (slug,)).fetchone()
            if not row:
                raise ValueError("Alias target keyword was not found")
            scope = row["scope"]
        elif not cx.execute("SELECT 1 FROM nodes WHERE slug=? AND scope IN ('*',?)", (slug, scope)).fetchone():
            raise ValueError("Alias target keyword was not found")
        target = "#" + slug
    elif kind == "out":
        tokens = directives(target)
        if not tokens:
            raise ValueError("Alias needs at least one directive")
        target = " ".join(tokens)
        scope = scope or "*"
    else:
        raise ValueError("Invalid alias kind")
    cx.execute("""
        INSERT INTO aliases(phrase,kind,target,scope) VALUES (?,?,?,?)
        ON CONFLICT(phrase,scope) DO UPDATE SET kind=excluded.kind, target=excluded.target
    """, (phrase, kind, target, scope))
    return phrase


def notes(row):
    if row["archive"]:
        return tuple(zlib.decompress(row["archive"]).decode().split("\0", 1))
    return row["ok_note"], row["fail_note"]


def archive_notes(cx, turn):
    rows = cx.execute("""
        SELECT slug,ok_note,fail_note FROM nodes
        WHERE tier=2 AND archive IS NULL AND last_hit_turn<=? AND length(ok_note)+length(fail_note)>=96
        LIMIT 32
    """, (turn - 4,))
    for row in rows.fetchall():
        data = (row["ok_note"] + "\0" + row["fail_note"]).encode()
        archive = zlib.compress(data)
        if len(archive) + 8 < len(data):
            cx.execute("UPDATE nodes SET archive=?,ok_note='',fail_note='' WHERE slug=?", (archive, row["slug"]))


def session_cache(cx, session):
    row = cx.execute("SELECT state FROM session_cache WHERE session_id=?", (session,)).fetchone()
    return json.loads(row["state"]) if row else {}


def save_cache(cx, session, state):
    cx.execute("INSERT OR REPLACE INTO session_cache VALUES (?,?,?)",
               (session, json.dumps(state, separators=(",", ":")), time.time()))
    excess = cx.execute("SELECT session_id FROM session_cache ORDER BY touched DESC,session_id LIMIT -1 OFFSET ?",
                        (SESSION_LIMIT,)).fetchall()
    if excess:
        cx.executemany("DELETE FROM session_cache WHERE session_id=?", excess)
        cx.executemany("DELETE FROM meta WHERE key=?", (("pending:" + row[0],) for row in excess))


def observe_shadows(cx, slug, phrases, turn_id):
    node = cx.execute("SELECT scope FROM nodes WHERE slug=?", (slug,)).fetchone()
    if not node:
        return
    scope = node["scope"]
    for phrase in phrases:
        if cx.execute("SELECT 1 FROM aliases WHERE phrase=? AND scope=?", (phrase, scope)).fetchone():
            continue
        row = cx.execute("SELECT turn_id FROM shadow_aliases WHERE phrase=? AND slug=?", (phrase, slug)).fetchone()
        if row and row[0] != turn_id:
            learn_alias(cx, phrase, "kw", slug, scope=scope)
            cx.execute(
                "DELETE FROM shadow_aliases WHERE phrase=? AND slug IN (SELECT slug FROM nodes WHERE scope=?)",
                (phrase, scope),
            )
        elif not row:
            cx.execute("INSERT INTO shadow_aliases VALUES (?,?,?,?)", (phrase, slug, turn_id, time.time()))
    cx.execute("DELETE FROM shadow_aliases WHERE (phrase,slug) IN "
               "(SELECT phrase,slug FROM shadow_aliases ORDER BY observed DESC,phrase,slug LIMIT -1 OFFSET ?)",
               (SHADOW_LIMIT,))


def maintain(cx, root):
    wal = Path(root) / ".kge" / "memory.sqlite-wal"
    now = time.monotonic()
    if now - _maintenance.get(wal, 0) < 2:
        return
    try:
        large = wal.stat().st_size > 128 * 1024
    except FileNotFoundError:
        return
    if large:
        _maintenance[wal] = now
        if len(_maintenance) > 32:
            _maintenance.pop(next(iter(_maintenance)))
        try:
            cx.execute("PRAGMA incremental_vacuum(8)")
            cx.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.OperationalError as error:
            if "locked" not in str(error).lower():
                raise
