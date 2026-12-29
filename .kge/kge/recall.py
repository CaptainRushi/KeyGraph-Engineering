"""Match prompt keywords, follow graph edges and render a bounded YAML slice."""

from collections import deque
from functools import lru_cache
from hashlib import sha1
from pathlib import PurePosixPath
import re
import stat
import time

from . import db, graph, packer, yaml_store
from .db import is_secret_path

DEFAULT_BUDGET = 240
MAX_BUDGET = 4096
MAX_RESULTS = 5
TOKEN = re.compile(r"[\w]+(?:[-.:/][\w]+)*")
WORD = re.compile(r"[^\W_]+")
IDENTIFIER = re.compile(r"[a-z0-9]{2,}(?:[._-][a-z0-9]{2,})+", re.I)
IGNORED = frozenset(
    "a about all an and are can choose could did do does for from how i in is it me of on or our please "
    "should still tell the to use was we what when which who why will with would you".split()
)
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


def _terms(text):
    terms = set(IDENTIFIER.findall(text.casefold()))
    for word in set(WORD.findall(text.casefold())) - IGNORED:
        if len(word) > 5 and word.endswith("ies"):
            stem = word[:-3] + "y"
        else:
            stem = word.removesuffix("s") if len(word) > 4 and not word.endswith(("ss", "us", "is")) else word
        for suffix in ("ing", "ed"):
            if len(stem) >= len(suffix) + 4 and stem.endswith(suffix):
                stem = stem.removesuffix(suffix)
                break
        terms.add(CONCEPTS.get(stem, stem))
    return terms


@lru_cache(maxsize=4096)
def _saved_terms(text):
    return frozenset(_terms(text))


def _note_score(words, text):
    if not text or not words:
        return 0
    best = 0
    for passage in text.splitlines():
        shared = words & _saved_terms(passage)
        named = sum(bool(IDENTIFIER.fullmatch(term)) for term in shared)
        if len(shared) >= 2 or named:
            best = max(best, len(shared) + len(shared) / len(words) + 2 * named)
    return best


def _display_notes(node, words):
    notes = {field: node.get(field, "") for field in ("ok", "fail")}
    scores = {field: _note_score(words, text) for field, text in notes.items()}
    anchor = node
    best = max(scores.values())
    for older in node.get("history", ()):
        for field in notes:
            score = _note_score(words, older.get(field, ""))
            if score > scores[field]:
                notes[field], scores[field] = older[field], score
                if score > best and older.get("where"):
                    anchor, best = older, score
    return notes, scores, anchor


def _match(memory, prompt):
    keywords, aliases = memory["keywords"], memory["aliases"]
    prompt = prompt if len(prompt) <= 8192 else prompt[:4096] + "\n" + prompt[-4096:]
    tokens = TOKEN.findall(prompt.casefold())
    max_phrase = min(64, max(4, max((len(phrase.split()) for phrase in aliases), default=0)))
    exact = {}
    for index, token in enumerate(tokens):
        if token in keywords:
            exact[token] = 12
        if ":" in token:
            filename, _, line = token.rpartition(":")
            canonical = aliases.get(filename)
            if line.isdigit() and canonical in keywords:
                exact[canonical] = max(exact.get(canonical, 0), 9)
        for length in range(1, min(max_phrase, len(tokens) - index) + 1):
            phrase = " ".join(tokens[index:index + length])
            canonical = aliases.get(phrase)
            if canonical in keywords:
                exact[canonical] = max(exact.get(canonical, 0), 5 + length)
            candidate = "-".join(tokens[index:index + length])
            if candidate in keywords:
                exact[candidate] = max(exact.get(candidate, 0), 8 + length)

    fuzzy = {}
    if len(exact) < MAX_RESULTS:
        prompt_words = WORD.findall(prompt.casefold())
        words = _terms(prompt)
        trigrams = _trigrams("-".join(prompt_words))
        for mapping in (keywords, aliases):
            for key in mapping:
                target = key if mapping is keywords else aliases[key]
                if target not in keywords or target in exact:
                    continue
                parts = _saved_terms(key)
                overlap = len(words & parts)
                key_trigrams = _trigrams(slug(key))
                resemblance = len(key_trigrams & trigrams) / max(1, len(key_trigrams))
                if overlap >= (2 if exact else 1) or resemblance >= 0.65 and len(key_trigrams) >= 3:
                    score = overlap + overlap / max(1, len(parts)) + resemblance
                    fuzzy[target] = max(fuzzy.get(target, 0), score)
        if len(words) >= 2:
            for key, node in keywords.items():
                if key not in exact:
                    _, scores, _ = _display_notes(node, words)
                    if max(scores.values()):
                        # Matching remembered prose outranks a fuzzy filename.
                        priority = -3 if node.get("superseded") else 0
                        fuzzy[key] = max(fuzzy.get(key, 0), 2 + max(scores.values()) + priority)

    def rank(scores):
        return sorted(scores, key=lambda key: (-scores[key], -keywords[key].get("score", 0), key))

    seeds = rank(exact)
    if len(seeds) < MAX_RESULTS:
        seeds.extend(rank(fuzzy)[:max(0, 3 - len(seeds))])
    return seeds[:MAX_RESULTS]


def _traverse(keywords, seeds):
    found = dict.fromkeys(seeds)
    queue = deque((key, 0) for key in seeds)
    while queue and len(found) < MAX_RESULTS:
        key, depth = queue.popleft()
        if depth == 2:
            continue
        for destinations in keywords[key].get("links", {}).values():
            for target in destinations:
                if target not in keywords or target in found:
                    continue
                found[target] = None
                queue.append((target, depth + 1))
                if len(found) == MAX_RESULTS:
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


def recall(memory, prompt, root, max_tokens=DEFAULT_BUDGET, *, pins=None):
    if not isinstance(prompt, str):
        raise ValueError("Expected a text prompt")
    if type(max_tokens) is not int or not 1 <= max_tokens <= MAX_BUDGET:
        raise ValueError(f"Expected max_tokens between 1 and {MAX_BUDGET}")
    empty = "{}"
    if max_tokens < estimated_tokens(empty):
        return ""
    keywords, sessions = memory["keywords"], memory["sessions"]
    seeds = _match(memory, prompt)
    found = _traverse(keywords, seeds)
    if pins:
        pin_entries = {}
        for key, node in pins.items():
            while key in keywords or key in pin_entries:
                key = "sqlite:" + key
            pin_entries[key] = node
        yaml_keep = min(len(seeds), 2)
        pin_keep = max(0, MAX_RESULTS - yaml_keep)
        pin_keys = tuple(pin_entries)
        merged = (*seeds[:yaml_keep], *pin_keys[:pin_keep], *found, *pin_keys[pin_keep:])
        found = tuple(dict.fromkeys(merged))[:MAX_RESULTS]
        keywords = keywords | pin_entries
    if not found:
        return empty

    packet = {"keywords": {}}
    hashes = {}

    def fits():
        return estimated_tokens(yaml_store.dump(packet, compact=True)) <= max_tokens

    words = _terms(prompt[:8192])
    selected = {key: _display_notes(keywords[key], words) for key in found}
    anchored_files = {db.file_part(node["where"]) for _, _, node in selected.values()
                      if node.get("where") and node.get("window_hash")}
    pointers = {}
    for key in found:
        notes, scores, node = selected[key]
        entry = anchor_status(node, root, hashes=hashes, anchored_files=anchored_files)
        excerpts = {field: packer.safe_field(max(value.splitlines(), key=lambda line: _note_score(words, line)))
                    for field, value in notes.items() if value}
        notes = {field: packer.safe_field(value) for field, value in notes.items() if value}
        if not notes:
            pointers[key] = entry
            continue
        packet["keywords"][key] = entry
        fields = sorted(notes, key=lambda field: (-scores[field], field != "ok"))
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
    return yaml_store.dump(packet, compact=True) if packet["keywords"] else empty
