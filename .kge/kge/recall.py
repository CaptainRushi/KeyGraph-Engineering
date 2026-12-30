"""Match prompt keywords, follow graph edges and render a bounded YAML slice."""

from collections import Counter, deque
from functools import lru_cache
from hashlib import sha1
import json
import math
from pathlib import PurePosixPath
import re
import stat
import time

from . import db, graph, labels, packer, yaml_store
from .db import is_secret_path

DEFAULT_BUDGET = 240
MAX_BUDGET = 4096
MAX_RESULTS = 5
MAX_EXPLICIT_RESULTS = 8
RRF_K = 60.0
BM25_K1 = 1.5
BM25_B = 0.75
TOKEN = re.compile(r"[\w]+(?:[-.:/][\w]+)*")
WORD = re.compile(r"[^\W_]+")
IDENTIFIER = re.compile(r"[a-z0-9]{2,}(?:[._-][a-z0-9]{2,})+", re.I)
MENTION = re.compile(r"(?<![\w/.-])([#@])([A-Za-z0-9][A-Za-z0-9_.:-]{0,95})")
CONTRACT_DIRECTIVE = re.compile(
    r"(?:(?<=^)|(?<=[\s(\[{'\",]))@(?:keep_tests|diff_only|no_prose|strict_ts|max_diff_lines:[0-9]+|only_files:[^\s)\]}'\",;!?]+)(?=$|[\s)\]}'\".,;!?])",
    re.I,
)
IGNORED = frozenset(
    "a about all an and are can choose could did do does for from how i in is it me of on or our please "
    "should still tell the to use was we what when which who why will with would you".split()
)
# Legacy fallback used only when dense semantic embeddings are inactive.
CONCEPTS = {
    word: group[0] for group in (
        ("payment", "billing", "checkout"), ("stylesheet", "css"), ("export", "download"),
        ("invisible", "hidden", "vanish", "blank"), ("limit", "cap", "quota"),
        ("concurrent", "parallel"), ("locked", "restricted", "gated"),
    ) for word in group
}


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


@lru_cache(maxsize=4096)
def _slug_trigrams(text):
    return frozenset(_trigrams(slug(text)))


def _stem(word, *, use_concepts=True):
    if len(word) > 5 and word.endswith("ies"):
        stem = word[:-3] + "y"
    else:
        stem = word.removesuffix("s") if len(word) > 4 and not word.endswith(("ss", "us", "is")) else word
    for suffix in ("ing", "ed"):
        if len(stem) >= len(suffix) + 4 and stem.endswith(suffix):
            stem = stem.removesuffix(suffix)
            break
    return CONCEPTS.get(stem, stem) if use_concepts else stem


def _term_list(text, *, use_concepts=True):
    lowered = text.casefold()
    terms = IDENTIFIER.findall(lowered)
    for word in WORD.findall(lowered):
        if word in IGNORED or len(word) < 2:
            continue
        terms.append(_stem(word, use_concepts=use_concepts))
    return terms


def _terms(text, *, use_concepts=True):
    return set(_term_list(text, use_concepts=use_concepts))


@lru_cache(maxsize=4096)
def _saved_term_tuple(text, use_concepts=True):
    return tuple(_term_list(text, use_concepts=use_concepts))


@lru_cache(maxsize=4096)
def _saved_terms(text, use_concepts=True):
    return frozenset(_saved_term_tuple(text, use_concepts))


def _note_score(words, text, *, use_concepts=True):
    if not text or not words:
        return 0
    best = 0
    for passage in text.splitlines():
        shared = words & _saved_terms(passage, use_concepts)
        named = sum(bool(IDENTIFIER.fullmatch(term)) for term in shared)
        if len(shared) >= 2 or named:
            best = max(best, len(shared) + len(shared) / len(words) + 2 * named)
    return best


def _display_notes(node, words, *, use_concepts=True):
    notes = {field: node.get(field, "") for field in ("ok", "fail")}
    scores = {field: _note_score(words, text, use_concepts=use_concepts) for field, text in notes.items()}
    anchor = node
    best = max(scores.values())
    for older in node.get("history", ()):
        for field in notes:
            score = _note_score(words, older.get(field, ""), use_concepts=use_concepts)
            if score > scores[field]:
                notes[field], scores[field] = older[field], score
                if score > best and older.get("where"):
                    anchor, best = older, score
    return notes, scores, anchor


def _tier0_mentions(memory, prompt):
    """Find explicit #kw, @kw, bare keyword, file:line, and alias matches in prompt order."""
    keywords, aliases = memory["keywords"], memory["aliases"]
    hits: dict[str, tuple[int, int, int]] = {}

    def record(key, pos, specificity, span_len):
        if key not in keywords:
            return
        candidate = (pos, specificity, -span_len)
        prev = hits.get(key)
        if prev is None or candidate < prev:
            hits[key] = candidate

    # 1. Explicit #keyword or @keyword mentions (skip contract directives like @keep_tests when using @).
    contract_directives = frozenset({"keep_tests", "diff_only", "no_prose", "strict_ts"})
    for match in MENTION.finditer(prompt):
        sigil = match.group(1)
        raw = match.group(2).rstrip(".,;:!?")
        lowered = raw.casefold()
        if sigil == "@" and (
            lowered in contract_directives or lowered.startswith(("max_diff_lines:", "only_files:"))
        ):
            continue
        norm_slug = slug(raw)
        if lowered in keywords:
            record(lowered, match.start(), 0, len(match.group(0)))
        elif norm_slug in keywords:
            record(norm_slug, match.start(), 0, len(match.group(0)))
        else:
            canonical = aliases.get(normalize(raw))
            if canonical in keywords:
                record(canonical, match.start(), 0, len(match.group(0)))

    # 2. Bare tokens, file:line refs, hyphenated multi-word slugs, and exact alias phrases.
    token_matches = [(m.group(0).casefold(), m.start(), m.end()) for m in TOKEN.finditer(prompt)]
    max_phrase = min(64, max(4, max((len(phrase.split()) for phrase in aliases), default=0)))
    for index, (token, start, end) in enumerate(token_matches):
        if token in keywords:
            record(token, start, 1, end - start)
        if ":" in token:
            filename, _, line = token.rpartition(":")
            if line.isdigit():
                canonical = aliases.get(filename)
                if canonical in keywords:
                    record(canonical, start, 1, end - start)
        upper = min(max_phrase, len(token_matches) - index)
        for length in range(1, upper + 1):
            span_tokens = [token_matches[index + offset][0] for offset in range(length)]
            span_end = token_matches[index + length - 1][2]
            phrase = " ".join(span_tokens)
            canonical = aliases.get(phrase)
            if canonical in keywords:
                record(canonical, start, 2 if length == 1 else 1, span_end - start)
            if length > 1:
                candidate = "-".join(span_tokens)
                if candidate in keywords:
                    record(candidate, start, 2, span_end - start)

    return sorted(hits, key=lambda key: (*hits[key], key))


_META_LABELS = frozenset({"decision", "dead-end", "dead_end", "gotcha", "file-log", "file_log"})
_PATH_STOP = frozenset({
    "src", "lib", "app", "test", "tests", "config", "index", "main", "route",
    "utils", "client", "clients", "server", "ts", "tsx", "js", "jsx", "py", "sql", "css", "md",
})


def _bm25_rank(memory, prompt, *, exclude=(), use_concepts=True, allow_single_ka=True):
    keywords, aliases = memory["keywords"], memory["aliases"]
    query_terms = _terms(prompt, use_concepts=use_concepts)
    if not query_terms:
        return [], {}
    alias_lookup: dict[str, list[str]] = {}
    for phrase, target in aliases.items():
        if target in keywords:
            alias_lookup.setdefault(target, []).append(phrase)

    docs: dict[str, Counter] = {}
    doc_lens: dict[str, int] = {}
    doc_sets: dict[str, set[str]] = {}
    key_alias_sets: dict[str, set[str]] = {}
    df: Counter = Counter()
    file_hits: set[str] = set()
    prompt_cf = prompt.casefold()
    prompt_identifiers = {term for term in query_terms if IDENTIFIER.fullmatch(term)}

    for key, node in keywords.items():
        if key in exclude:
            continue
        weighted = Counter()
        ka_terms: set[str] = set()
        # Keep hyphenated key intact so IDENTIFIER tokens match alongside split words.
        for term in _saved_term_tuple(key, use_concepts):
            weighted[term] += 3
            ka_terms.add(term)
        alias_list = alias_lookup.get(key, ())
        if alias_list:
            alias_text = " ".join(alias_list)
            for term in _saved_term_tuple(alias_text, use_concepts):
                weighted[term] += 2
                ka_terms.add(term)
        domain_labels = [tag for tag in node.get("labels", ()) if tag not in _META_LABELS]
        for weight, text in (
            (1, " ".join(domain_labels)),
            (1, node.get("where", "")),
            (1, node.get("ok", "")),
            (1, node.get("fail", "")),
        ):
            if text:
                for term in _saved_term_tuple(text, use_concepts):
                    weighted[term] += weight
        for older in node.get("history", ()):
            for field in ("ok", "fail"):
                if older.get(field):
                    for term in _saved_term_tuple(older[field], use_concepts):
                        weighted[term] += 1
        if not weighted:
            continue
        docs[key] = weighted
        doc_lens[key] = sum(weighted.values())
        keys_set = set(weighted)
        doc_sets[key] = keys_set
        key_alias_sets[key] = ka_terms
        for term in keys_set & query_terms:
            df[term] += 1
        where = node.get("where", "")
        if where:
            base = PurePosixPath(where.split(":", 1)[0]).name.casefold()
            if base and len(base) >= 4 and base in prompt_cf:
                file_hits.add(key)

    n_docs = max(1, len(docs))
    avgdl = sum(doc_lens.values()) / max(1, len(doc_lens))
    prompt_words = WORD.findall(prompt_cf)
    trigrams = _trigrams("-".join(prompt_words))
    scores: dict[str, float] = {}
    for key, tf_map in docs.items():
        shared = doc_sets[key] & query_terms
        ka_shared = (key_alias_sets[key] & query_terms) - _PATH_STOP
        named = sum(bool(IDENTIFIER.fullmatch(term)) for term in shared)
        # Match key/alias trigrams at any prompt length (restores v2.1.3 slug/alias recovery).
        resemblance = 0.0
        for candidate in (key, *alias_lookup.get(key, ())):
            cand_trigrams = _slug_trigrams(candidate)
            if len(cand_trigrams) >= 3:
                resemblance = max(resemblance, len(cand_trigrams & trigrams) / len(cand_trigrams))
        trigram_ok = resemblance >= 0.65
        rare_ka = allow_single_ka and any(len(term) >= 3 and df[term] <= max(1, n_docs // 3) for term in ka_shared)
        if not (
            len(shared) >= 2
            or named
            or key in file_hits
            or (len(query_terms) == 1 and len(shared) == 1)
            or trigram_ok
            or (allow_single_ka and ka_shared and not exclude)
            or rare_ka
        ):
            continue
        dl = doc_lens[key]
        norm_denom = BM25_K1 * (1.0 - BM25_B + BM25_B * dl / max(1.0, avgdl))
        score = 0.0
        for term in shared:
            tf = tf_map[term]
            idf = math.log(1.0 + (n_docs - df[term] + 0.5) / (df[term] + 0.5))
            score += idf * (tf * (BM25_K1 + 1.0)) / (tf + norm_denom)
        if named:
            score += 2.0 * named
        if prompt_identifiers and (prompt_identifiers & doc_sets[key]):
            score += 1.5
        if trigram_ok:
            score += 0.5 + resemblance
        if keywords[key].get("superseded"):
            score *= 0.35
        if score > 0:
            scores[key] = score

    ranked = sorted(scores, key=lambda key: (-scores[key], -keywords[key].get("score", 0), key))
    return ranked, file_hits


def _fuse_candidates(memory, tier0, bm25_ranked, semantic_hits, file_hits, *, cap):
    keywords = memory["keywords"]
    rrf: dict[str, float] = {}
    excluded = set(tier0)
    for rank, key in enumerate(bm25_ranked, 1):
        if key in keywords and key not in excluded:
            rrf[key] = rrf.get(key, 0.0) + 1.0 / (RRF_K + rank)
    for rank, (key, _cos) in enumerate(semantic_hits or (), 1):
        if key in keywords and key not in excluded:
            rrf[key] = rrf.get(key, 0.0) + 1.0 / (RRF_K + rank)
    for key in list(rrf):
        node = keywords[key]
        node_labels = node.get("labels", ())
        if "invariant" in node_labels or "security" in node_labels:
            rrf[key] += 0.0001
        if key in file_hits:
            rrf[key] += 0.001
        if node.get("superseded"):
            rrf[key] *= 0.5
    fused = sorted(rrf, key=lambda key: (-rrf[key], -keywords[key].get("score", 0), key))
    if len(tier0) >= cap:
        return list(tier0[:cap])
    return [*tier0, *fused[:max(0, cap - len(tier0))]]


def _match(memory, prompt, *, semantic_hits=None):
    tier0 = _tier0_mentions(memory, prompt)
    cap = max(MAX_RESULTS, min(len(tier0), MAX_EXPLICIT_RESULTS))
    if len(tier0) >= cap:
        return tier0[:cap], tier0
    use_concepts = semantic_hits is None
    bm25_ranked, file_hits = _bm25_rank(
        memory, prompt, exclude=set(tier0), use_concepts=use_concepts, allow_single_ka=use_concepts,
    )
    seeds = _fuse_candidates(memory, tier0, bm25_ranked, semantic_hits, file_hits, cap=cap)
    return seeds, tier0


def _traverse(keywords, seeds, *, max_results=MAX_RESULTS):
    found = dict.fromkeys(seeds)
    queue = deque((key, 0) for key in seeds)
    while queue and len(found) < max_results:
        key, depth = queue.popleft()
        if depth == 2:
            continue
        for destinations in keywords[key].get("links", {}).values():
            for target in destinations:
                if target not in keywords or target in found:
                    continue
                found[target] = None
                queue.append((target, depth + 1))
                if len(found) == max_results:
                    return found
    return found


def anchor_status(node, root, *, hashes=None, anchored_files=None):
    where = node.get("where", "")
    entry = {"where": packer.safe_path(where)} if where else {}
    for status in ("stale", "shifted", "superseded"):
        if node.get(status):
            entry[status] = True
    if not where or not node.get("hash"):
        return entry
    hashes = {} if hashes is None else hashes
    filename = db.file_part(where)
    window = node.get("window_hash", "")
    if filename not in hashes:
        need_lines = bool(window) or (anchored_files is not None and filename in anchored_files)
        hashes[filename] = file_snapshot(root, where, lines_needed=need_lines)
    digest, lines = hashes[filename]
    if digest == node["hash"]:
        return entry
    number = graph.line_number(where)
    if lines and re.fullmatch(r"\d{1,2}:\d{1,2}:[0-9a-f]{16}", window):
        moved = graph.locate(lines, number, node.get("line_hash", ""), window,
                             time.monotonic() + graph.LOOKUP_SECONDS)
        if moved == number and moved:
            return entry
        if moved:
            return {**entry, "where": packer.safe_path(f"{filename}:{moved}"), "shifted": True}
    return {**entry, "stale": True}


def _excerpt(text, prompt_words, limit):
    if len(text) <= limit:
        return text
    # Keep a matching code identifier ahead of incidental repeated words in a long note.
    match = next((part for part in IDENTIFIER.finditer(text) if part[0].casefold() in prompt_words), None)
    if match is None:
        match = next((part for part in WORD.finditer(text) if part[0].casefold() in prompt_words), None)
    start = max(0, match.start() - min(limit // 3, max(0, limit - len(match[0])))) if match else 0
    end = start + limit
    part = text[start:end].strip()
    return ("…" if start else "") + part + ("…" if end < len(text) else "")


def _filter_memory(memory, required_labels, *, match_all=False):
    if not required_labels:
        return memory
    kept = {
        key: node for key, node in memory["keywords"].items()
        if labels.matches(node.get("labels", ()), required_labels, match_all=match_all)
    }
    aliases = {phrase: target for phrase, target in memory["aliases"].items() if target in kept}
    return {"keywords": kept, "aliases": aliases, "sessions": memory.get("sessions", {})}


def recall(
    memory,
    prompt,
    root,
    max_tokens=DEFAULT_BUDGET,
    *,
    pins=None,
    semantic_hits=None,
    label_filter=None,
    match_all=False,
):
    if not isinstance(prompt, str):
        raise ValueError("Expected a text prompt")
    if type(max_tokens) is not int or not 1 <= max_tokens <= MAX_BUDGET:
        raise ValueError(f"Expected max_tokens between 1 and {MAX_BUDGET}")
    empty = "{}"
    if max_tokens < estimated_tokens(empty):
        return ""

    bounded_prompt = prompt if len(prompt) <= 8192 else prompt[:4096] + "\n" + prompt[-4096:]
    cleaned_prompt, inline_labels = labels.extract_filters(bounded_prompt)
    cleaned_prompt = CONTRACT_DIRECTIVE.sub(" ", cleaned_prompt)
    explicit_labels = tuple(labels.clean_labels(label_filter, strict=False)) if label_filter else ()
    required_labels = tuple(dict.fromkeys((*inline_labels, *explicit_labels)))
    filtered_memory = _filter_memory(memory, required_labels, match_all=match_all)
    keywords, sessions = filtered_memory["keywords"], filtered_memory["sessions"]

    use_concepts = semantic_hits is None
    if required_labels and not _terms(cleaned_prompt, use_concepts=use_concepts) and not _tier0_mentions(filtered_memory, cleaned_prompt):
        # Pure label browse query (e.g. "label:security").
        seeds = sorted(keywords, key=lambda key: (-keywords[key].get("score", 0), key))[:MAX_RESULTS]
        tier0 = seeds
    else:
        filtered_semantic = (
            [(k, s) for k, s in semantic_hits if k in keywords]
            if semantic_hits is not None else None
        )
        seeds, tier0 = _match(filtered_memory, cleaned_prompt, semantic_hits=filtered_semantic)

    cap = max(MAX_RESULTS, min(len(tier0), MAX_EXPLICIT_RESULTS))
    found = _traverse(keywords, seeds, max_results=cap)
    if pins:
        pin_entries = {}
        for key, node in pins.items():
            if required_labels and not labels.matches(node.get("labels", ()), required_labels, match_all=match_all):
                continue
            while key in keywords or key in pin_entries:
                key = "sqlite:" + key
            pin_entries[key] = node
        if pin_entries:
            yaml_keep = max(len(tier0), min(len(seeds), 2))
            pin_keep = max(0, cap - yaml_keep)
            pin_keys = tuple(pin_entries)
            merged = (*seeds[:yaml_keep], *pin_keys[:pin_keep], *found, *pin_keys[pin_keep:])
            found = tuple(dict.fromkeys(merged))[:cap]
            keywords = keywords | pin_entries
    if not found:
        return empty

    packet = {"keywords": {}}
    hashes = {}

    def fits():
        wire = json.dumps(packet, ensure_ascii=False)
        if "'" not in wire and estimated_tokens(wire) <= max_tokens:
            return True
        return estimated_tokens(yaml_store.dump(packet, compact=True)) <= max_tokens

    words = _terms(cleaned_prompt, use_concepts=use_concepts)
    selected = {key: _display_notes(keywords[key], words, use_concepts=use_concepts) for key in found}
    anchored_files = {db.file_part(node["where"]) for _, _, node in selected.values()
                      if node.get("where") and node.get("window_hash")}
    tier0_set = set(tier0)
    explicit_keys = [key for key in found if key in tier0_set]
    other_keys = [key for key in found if key not in tier0_set]
    pointers = {}

    def pack_group(keys, *, reserve_all=False):
        entries = {}
        note_maps = {}
        excerpt_maps = {}
        field_orders = {}
        for key in keys:
            notes, scores, node = selected[key]
            entry = anchor_status(node, root, hashes=hashes, anchored_files=anchored_files)
            excerpts = {field: packer.safe_field(max(value.splitlines(), key=lambda line: _note_score(words, line, use_concepts=use_concepts)))
                        for field, value in notes.items() if value}
            cleaned_notes = {field: packer.safe_field(value) for field, value in notes.items() if value}
            if not cleaned_notes:
                if reserve_all:
                    # Keep Tier 0 pointer-only keywords in exact prompt order.
                    entries[key] = entry
                    note_maps[key] = {}
                    excerpt_maps[key] = {}
                    field_orders[key] = []
                else:
                    pointers[key] = entry
                continue
            entries[key] = entry
            note_maps[key] = cleaned_notes
            excerpt_maps[key] = excerpts
            field_orders[key] = sorted(cleaned_notes, key=lambda field: (-scores[field], field != "ok"))

        if reserve_all and entries:
            # First insert every explicit Tier 0 entry header in exact prompt order.
            for key, entry in entries.items():
                packet["keywords"][key] = entry
                if not fits():
                    del packet["keywords"][key]
            active_keys = [key for key in entries if key in packet["keywords"]]
            # Pass 1: seed short ok+fail across ALL Tier 0 entries so no sibling loses fail:.
            for key in active_keys:
                entry = packet["keywords"][key]
                for field in field_orders[key]:
                    entry[field] = _excerpt(excerpt_maps[key][field], words, 48)
                    if not fits():
                        del entry[field]
            # Pass 2: expand each Tier 0 entry up to fair share before any single note dominates.
            fair_limit = max(48, min(140, (max_tokens * 3) // max(1, len(active_keys) * 2)))
            for key in active_keys:
                entry = packet["keywords"][key]
                for field in field_orders[key]:
                    note = note_maps[key][field]
                    baseline = entry.get(field)
                    candidate = note if len(note) <= fair_limit else _excerpt(excerpt_maps[key][field], words, fair_limit)
                    if baseline == candidate:
                        continue
                    entry[field] = candidate
                    if not fits():
                        if baseline is None:
                            entry.pop(field, None)
                        else:
                            entry[field] = baseline
            for key in active_keys:
                node_labels = keywords[key].get("labels")
                if node_labels:
                    packet["keywords"][key]["labels"] = list(node_labels)
                    if not fits():
                        del packet["keywords"][key]["labels"]
            # Pass 3: upgrade each Tier 0 entry's fields to full text as budget allows.
            for key in active_keys:
                entry = packet["keywords"][key]
                for field in field_orders[key]:
                    note = note_maps[key][field]
                    baseline = entry.get(field)
                    if baseline == note:
                        continue
                    if len(note) <= max_tokens * 5:
                        entry[field] = note
                        if fits():
                            continue
                    for limit in (min(180, max_tokens), 120, 72):
                        if baseline and len(baseline) >= limit:
                            continue
                        entry[field] = _excerpt(excerpt_maps[key][field], words, limit)
                        if fits():
                            break
                    else:
                        if baseline is None:
                            entry.pop(field, None)
                        else:
                            entry[field] = baseline
            return

        for key, entry in entries.items():
            notes = note_maps[key]
            excerpts = excerpt_maps[key]
            fields = field_orders[key]
            packet["keywords"][key] = entry
            # Seed both facts before an especially long decision can use the entire budget.
            if len(fields) == 2:
                entry.update((field, _excerpt(excerpts[field], words, 48)) for field in fields)
                if not fits():
                    for field in fields:
                        del entry[field]
            for field in fields:
                note = notes[field]
                baseline = entry.get(field)
                if len(note) <= max_tokens * 5:
                    entry[field] = note
                    if fits():
                        continue
                for limit in (min(160, max_tokens), 72, 32):
                    entry[field] = _excerpt(excerpts[field], words, limit)
                    if fits():
                        break
                else:
                    if baseline is None:
                        entry.pop(field, None)
                    else:
                        entry[field] = baseline
            if not any(field in entry for field in notes):
                pointers[key] = entry
                del packet["keywords"][key]

    pack_group(explicit_keys, reserve_all=True)
    pack_group(other_keys, reserve_all=False)

    for key, entry in packet["keywords"].items():
        if "labels" in entry:
            continue
        node_labels = keywords[key].get("labels")
        if node_labels:
            entry["labels"] = list(node_labels)
            if not fits():
                del entry["labels"]

    for key, entry in pointers.items():
        packet["keywords"][key] = entry
        if not fits():
            del packet["keywords"][key]

    for field in ("out", "links"):
        for key, entry in packet["keywords"].items():
            value = keywords[key].get(field)
            if not value:
                continue
            if field == "out":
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
    for key, entry in packet["keywords"].items():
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
            pointers_list = entry.setdefault("sessions", [])
            pointers_list.append(sid)
            if not fits():
                if new_session:
                    del deltas[sid]
                    if not deltas:
                        del packet["sessions"]
                pointers_list.pop()
                if not pointers_list:
                    del entry["sessions"]
                break
    return yaml_store.dump(packet, compact=True) if packet["keywords"] else empty
