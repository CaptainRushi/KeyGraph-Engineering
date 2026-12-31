"""SQLite-backed vector index for YAML keywords and SQLite pins."""

from __future__ import annotations

from hashlib import sha256
import time

from . import embeddings, memory_text

SCHEMA_SQL = """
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


def ensure_table(cx) -> None:
    cx.execute(SCHEMA_SQL)


def _safe_piece(text: str) -> str:
    if not text:
        return ""
    if memory_text.SECRET.search(text) or memory_text.PRIVATE_MARKER.search(text) or memory_text.PRIVATE_FIELD.search(text):
        return ""
    return " ".join(text.split())


def build_text(key: str, node: dict, aliases: tuple[str, ...] | list[str] = ()) -> str:
    # Keep dense embeddings focused on natural prose and aliases; slugs, labels, and file paths
    # compress unrelated notes toward a generic centroid (hubbing) and are handled by BM25/Tier 0.
    parts = []
    ok = _safe_piece(node.get("ok", ""))
    if ok:
        parts.append(ok)
    fail = _safe_piece(node.get("fail", ""))
    if fail:
        parts.append(fail)
    history_bits = []
    for entry in node.get("history", ())[:4]:
        for field in ("ok", "fail"):
            bit = _safe_piece(entry.get(field, ""))
            if bit and bit not in parts and bit not in history_bits:
                history_bits.append(bit)
    parts.extend(history_bits)
    safe_aliases = [_safe_piece(a) for a in aliases if a]
    safe_aliases = [a for a in safe_aliases if a]
    if safe_aliases:
        parts.append(", ".join(safe_aliases))
    if not parts:
        # Pointer-only entries still get indexed from their keyword/anchor text.
        if key:
            parts.append(key.replace("-", " "))
        where = _safe_piece(node.get("where", ""))
        if where:
            parts.append(where)
    return " ".join(parts)


def text_hash(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _alias_map(memory: dict) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for phrase, target in memory.get("aliases", {}).items():
        grouped.setdefault(target, []).append(phrase)
    return grouped


def reindex(cx, memory: dict, embedder, *, pins: dict | None = None) -> dict:
    ensure_table(cx)
    model_id = embedder.model_id
    alias_lookup = _alias_map(memory)
    desired: list[tuple[str, str, str, str]] = []
    for key, node in memory.get("keywords", {}).items():
        text = build_text(key, node, alias_lookup.get(key, ()))
        desired.append(("yaml", key, text, text_hash(text)))
    for key, node in (pins or {}).items():
        text = build_text(key, node)
        desired.append(("sqlite", key, text, text_hash(text)))

    existing = {
        (row["source"], row["item_key"]): (row["text_hash"], row["dims"])
        for row in cx.execute(
            "SELECT source, item_key, text_hash, dims FROM memory_embeddings WHERE model_id=?",
            (model_id,),
        ).fetchall()
    }
    desired_keys = {(src, key) for src, key, _, _ in desired}
    removed = [pair for pair in existing if pair not in desired_keys]
    to_embed = [item for item in desired if existing.get((item[0], item[1]), (None, None))[0] != item[3]]
    skipped = len(desired) - len(to_embed)
    dims = next((d for _, d in existing.values() if d), 0)

    if to_embed:
        vectors = embedder.embed_documents([item[2] for item in to_embed])
        now = time.time()
        rows = []
        for (src, key, _, digest), vec in zip(to_embed, vectors):
            dims = len(vec)
            rows.append((src, key, model_id, dims, digest, embeddings.pack_vector(vec), now))
        cx.executemany(
            """INSERT INTO memory_embeddings(source, item_key, model_id, dims, text_hash, vector, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(source, item_key, model_id) DO UPDATE SET
                   dims=excluded.dims, text_hash=excluded.text_hash,
                   vector=excluded.vector, updated_at=excluded.updated_at""",
            rows,
        )
    if removed:
        cx.executemany(
            "DELETE FROM memory_embeddings WHERE source=? AND item_key=? AND model_id=?",
            [(src, key, model_id) for src, key in removed],
        )
    return {
        "backend": embedder.name,
        "model_id": model_id,
        "dims": dims,
        "indexed": len(to_embed),
        "skipped": skipped,
        "removed": len(removed),
        "total": len(desired),
    }


def upsert_single(cx, source: str, item_key: str, text: str, embedder) -> bool:
    ensure_table(cx)
    digest = text_hash(text)
    row = cx.execute(
        "SELECT text_hash FROM memory_embeddings WHERE source=? AND item_key=? AND model_id=?",
        (source, item_key, embedder.model_id),
    ).fetchone()
    if row and row["text_hash"] == digest:
        return False
    vec = embedder.embed_documents([text])[0]
    cx.execute(
        """INSERT INTO memory_embeddings(source, item_key, model_id, dims, text_hash, vector, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(source, item_key, model_id) DO UPDATE SET
               dims=excluded.dims, text_hash=excluded.text_hash,
               vector=excluded.vector, updated_at=excluded.updated_at""",
        (source, item_key, embedder.model_id, len(vec), digest, embeddings.pack_vector(vec), time.time()),
    )
    return True


def search(
    cx,
    query: str,
    embedder,
    *,
    source: str | None = "yaml",
    limit: int = 10,
    min_cosine: float = embeddings.DEFAULT_MIN_COSINE,
    allowed_keys: set[str] | None = None,
) -> list[tuple[str, float]]:
    if not query.strip():
        return []
    try:
        if source is not None:
            rows = cx.execute(
                "SELECT source, item_key, dims, vector FROM memory_embeddings WHERE model_id=? AND source=?",
                (embedder.model_id, source),
            ).fetchall()
        else:
            rows = cx.execute(
                "SELECT source, item_key, dims, vector FROM memory_embeddings WHERE model_id=?",
                (embedder.model_id,),
            ).fetchall()
    except Exception:
        return []
    if allowed_keys is not None:
        rows = [row for row in rows if row["item_key"] in allowed_keys]
    if not rows:
        return []
    query_vec = embedder.embed_query(query)
    items = [(row["source"], row["item_key"], row["dims"], row["vector"]) for row in rows]
    scored = embeddings.batch_cosine(query_vec, items)
    filtered = [(key, score) for _, key, score in scored if score >= min_cosine]
    filtered.sort(key=lambda pair: (-pair[1], pair[0]))
    return filtered[:limit]


def status(cx, root, memory: dict, *, pins: dict | None = None) -> dict:
    backend, model_id = embeddings.configured(root)
    alias_lookup = _alias_map(memory)
    total = len(memory.get("keywords", {})) + len(pins or {})
    indexed_rows: dict[tuple[str, str], tuple[str, int]] = {}
    if cx is not None and model_id:
        try:
            for row in cx.execute(
                "SELECT source, item_key, text_hash, dims FROM memory_embeddings WHERE model_id=?",
                (model_id,),
            ).fetchall():
                indexed_rows[(row["source"], row["item_key"])] = (row["text_hash"], row["dims"])
        except Exception:
            indexed_rows = {}
    missing = 0
    for key, node in memory.get("keywords", {}).items():
        h = text_hash(build_text(key, node, alias_lookup.get(key, ())))
        if indexed_rows.get(("yaml", key), (None, None))[0] != h:
            missing += 1
    for key, node in (pins or {}).items():
        h = text_hash(build_text(key, node))
        if indexed_rows.get(("sqlite", key), (None, None))[0] != h:
            missing += 1
    dims = next((d for _, d in indexed_rows.values() if d), 0)
    if backend == "none":
        state = "disabled"
    elif backend == "fastembed":
        if not embeddings._has_module("fastembed"):
            state = "not_installed"
        elif embeddings.is_warm(backend, model_id):
            state = "warm-ready"
        elif embeddings.is_model_cached(model_id):
            state = "cold-only"
        else:
            state = "not_downloaded"
    elif backend == "openai":
        import os

        if embeddings.is_warm(backend, model_id):
            state = "warm-ready"
        elif not (os.environ.get("KGE_EMBED_API_KEY") or os.environ.get("OPENAI_API_KEY")):
            state = "missing_api_key"
        else:
            state = "configured"
    elif embeddings.is_warm(backend, model_id):
        state = "warm-ready"
    else:
        state = "configured"
    return {
        "semantic_backend": backend,
        "model_id": model_id,
        "state": state,
        "dims": dims,
        "min_cosine": embeddings.configured_min_cosine(root),
        "indexed_count": len(indexed_rows),
        "missing_count": missing,
        "total_items": total,
    }
