"""Translate prompts into known keyword IDs and output directives."""

from collections import namedtuple
import re

from . import db, scorer, verifier
from .packer import est_tokens


CompiledPrompt = namedtuple("CompiledPrompt", ("keywords", "out_tokens", "raw_tokens_est"))


def phrase_matches(cx, words, scope=""):
    spans = []
    phrases = {}
    for index in range(len(words)):
        span = []
        phrase = ""
        for word in words[index:]:
            phrase = f"{phrase} {word}" if phrase else word
            if len(phrase) > db.MAX_ALIAS_CHARS:
                break
            span.append(phrase)
            phrases[phrase] = None
        spans.append(span)

    candidates = {}
    query_terms = list(phrases)
    # Batch primary-key lookups within SQLite's portable bind-parameter limit.
    for offset in range(0, len(query_terms), 500):
        batch = query_terms[offset:offset + 500]
        placeholders = ",".join("?" for _ in batch)
        rows = cx.execute(f"""
            SELECT a.phrase,a.kind,a.target,a.scope FROM aliases a
            LEFT JOIN nodes n ON a.kind='kw' AND n.slug=substr(a.target,2)
            WHERE a.phrase IN ({placeholders}) AND a.scope IN ('*',?) AND (a.kind='out' OR n.scope IN ('*',?))
            ORDER BY CASE WHEN a.scope='*' THEN 0 ELSE 1 END
        """, (*batch, scope, scope))
        candidates.update((row["phrase"], row) for row in rows)

    occupied = set()
    matches = []
    for index, span in enumerate(spans):
        if index in occupied:
            continue
        for length in range(len(span), 0, -1):
            if row := candidates.get(span[length - 1]):
                matches.append(row)
                occupied.update(range(index, index + length))
                break

    remaining = {word for i, word in enumerate(words) if i not in occupied and len(word) >= 3}
    grams = sorted({word[i:i + 3] for word in remaining for i in range(len(word) - 2)})
    if not grams:
        return matches
    from difflib import SequenceMatcher

    query = " OR ".join(f'"{gram}"' for gram in grams[:128])
    fuzzy = cx.execute("""
        SELECT aliases.phrase, aliases.kind, aliases.target, aliases.scope FROM aliases_fts
        JOIN aliases ON aliases.rowid=aliases_fts.rowid
        LEFT JOIN nodes n ON aliases.kind='kw' AND n.slug=substr(aliases.target,2)
        WHERE aliases_fts MATCH ? AND aliases.scope IN ('*',?) AND (aliases.kind='out' OR n.scope IN ('*',?))
        ORDER BY rank, CASE WHEN aliases.scope='*' THEN 1 ELSE 0 END, aliases.phrase LIMIT 32
    """, (query, scope, scope))
    scores = []
    matched = {row["phrase"] for row in matches}
    for row in fuzzy:
        phrase = row["phrase"]
        if phrase in matched:
            continue
        width = len(phrase.split())
        for start in range(len(words)):
            if start in occupied:
                continue
            if width == 1:
                word = words[start]
                if min(len(phrase), len(word)) >= 5:
                    ratio = SequenceMatcher(None, phrase, word, autojunk=False).ratio()
                    if ratio >= 0.84:
                        scores.append((ratio, start, start + 1, phrase, row))
                continue
            if words[start][:3] != phrase[:3]:
                continue
            for end in range(start + max(2, width - 1), min(len(words), start + width + 1) + 1):
                if occupied.intersection(range(start, end)):
                    continue
                candidate = " ".join(words[start:end])
                ratio = SequenceMatcher(None, phrase, candidate, autojunk=False).ratio()
                if ratio >= 0.82:
                    scores.append((ratio, start, end, phrase, row))
    for _, start, end, phrase, row in sorted(scores, key=lambda item: (-item[0], item[1], item[3])):
        if phrase not in matched and not occupied.intersection(range(start, end)):
            matches.append(row)
            matched.add(phrase)
            occupied.update(range(start, end))
    return matches


def symbol_key(value):
    return re.sub(r"[^a-z0-9/]", "", value.casefold().replace("\\", "/"))


def shadow_phrases(raw):
    words = db.normalize_phrase(raw[:1024]).split()
    common = scorer.STOP | scorer.VERBS | {
        "could", "please", "can", "need", "want", "look", "make", "help", "some",
        "thing", "should", "would", "change", "still", "there", "using", "about",
    }
    phrases = []
    for size in (3, 2):
        for index in range(len(words) - size + 1):
            parts = words[index:index + size]
            if all(word not in common and re.fullmatch(r"[a-z]{4,20}", word) for word in parts):
                phrases.append(" ".join(parts))
    return tuple(dict.fromkeys(phrases))[:6]


def prompt_directives(text):
    tokens = re.findall(
        r"(?<![\w@])(?:@max_diff_lines:\d+|@only_files:[\w./*?\[\]-]+|@[a-z][\w]*)",
        text, re.IGNORECASE,
    )
    outputs = []
    for token in tokens:
        name, sep, value = token.partition(":")
        candidate = name.lower() + sep + value
        try:
            outputs.extend(db.directives((candidate,)))
        except ValueError:
            continue
    return tuple(dict.fromkeys(outputs))


def compile_prompt(cx, raw, scope="", *, record_hits=True):
    # Bound the lexical pass even when a pasted prompt contains a full log or source file.
    sample = raw if len(raw) <= 8192 else raw[:4096] + "\n" + raw[-4096:]
    words = db.normalize_phrase(sample).split()
    words = words if len(words) <= 256 else words[:128] + words[-128:]
    aliases = phrase_matches(cx, words, scope)
    source_blocks = re.findall(r"```(?:python|py)\s*\n(.*?)```", sample, flags=re.DOTALL)
    terms = tuple(dict.fromkeys((*scorer.extract(sample),
                                 *(symbol for block in source_blocks for symbol in scorer.ast_symbols(block)))))
    nodes = cx.execute("""
        SELECT slug,where_ref,last_hit_turn FROM nodes
        WHERE scope IN ('*',?) AND slug NOT IN (SELECT slug FROM graphify_nodes)
    """, (scope,)).fetchall()
    degrees = dict(cx.execute("""
        SELECT slug,count(*) FROM (
            SELECT e.src AS slug FROM edges e
            JOIN nodes a ON a.slug=e.src JOIN nodes b ON b.slug=e.dst
            WHERE a.scope IN ('*',?) AND b.scope IN ('*',?)
            UNION ALL
            SELECT e.dst AS slug FROM edges e
            JOIN nodes a ON a.slug=e.src JOIN nodes b ON b.slug=e.dst
            WHERE a.scope IN ('*',?) AND b.scope IN ('*',?)
        ) GROUP BY slug
    """, (scope, scope, scope, scope)).fetchall())
    scores = scorer.score_terms(terms, nodes, db.get_meta(cx, "turn", 0), degrees)

    keywords = {}
    outputs = dict.fromkeys(prompt_directives(sample))
    signature, _ = verifier.error_signature(sample)
    if signature:
        hits = cx.execute("SELECT slug FROM nodes WHERE err_sig=? AND scope IN ('*',?) ORDER BY score DESC LIMIT 8",
                          (signature, scope))
        keywords.update(dict.fromkeys(row[0] for row in hits))
    for token in terms:
        if token.startswith("#") and len(token) <= 97 and re.fullmatch(db.SLUG, token[1:].lower()):
            slug = token[1:].lower()
            row = cx.execute("SELECT scope FROM nodes WHERE slug=?", (slug,)).fetchone()
            if not row or row[0] in ("*", scope):
                keywords[slug] = None
    for alias in aliases:
        if alias["kind"] == "kw":
            keywords[alias["target"][1:]] = None
        else:
            outputs.update(dict.fromkeys(alias["target"].split()))
    identities = {}
    for node in nodes:
        slug = node["slug"]
        for value in (slug, slug.split(":")[-1], node["where_ref"], db.file_part(node["where_ref"])):
            if value:
                identities.setdefault(symbol_key(value), []).append(slug)
    for term in sorted(terms, key=lambda term: -scores[term]):
        if scorer.tier(scores[term]) != 3:
            keywords.update(dict.fromkeys(identities.get(symbol_key(term.removeprefix("#")), ())))

    if record_hits:
        cx.executemany("UPDATE aliases SET hits=hits+1 WHERE phrase=? AND scope=?",
                       ((a["phrase"], a["scope"]) for a in aliases))
    return CompiledPrompt(tuple(keywords), tuple(outputs), est_tokens(raw))
