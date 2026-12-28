"""Match prompt keywords, follow graph edges and render a bounded YAML slice."""

from collections import deque
from hashlib import sha1
from math import ceil
from pathlib import PurePosixPath
import re
import stat

from . import yaml_store

DEFAULT_BUDGET = 240
MAX_BUDGET = 4096
MAX_RESULTS = 5
TOKEN = re.compile(r"[\w]+(?:[-.:/][\w]+)*")
WORD = re.compile(r"[^\W_]+")
IGNORED = frozenset("a an and are for from how i in is it of on or the to use was with".split())


def normalize(text):
    return " ".join(TOKEN.findall(text.casefold()))


def slug(text):
    return "-".join(re.findall(r"[a-z0-9]+", text.casefold()))[:96].rstrip("-")


def file_path(root, where):
    relative = PurePosixPath(where.split(":", 1)[0])
    if (relative.is_absolute() or not relative.parts or ".." in relative.parts or
            relative.parts[0] == ".git" or relative.suffix in (".jsonl", ".sqlite") or
            (relative.parts[0] == ".kge" and relative.name in (
                "memory.yaml", "archive.yaml", "memory.lock", "memory.yaml.tmp", "archive.yaml.tmp"
            ))):
        return None
    try:
        path = (root / relative).resolve()
        if (path.is_relative_to(root) and path.suffix not in (".jsonl", ".sqlite") and
                not path.is_relative_to(root / ".git") and
                path not in (root / ".kge" / "memory.yaml", root / ".kge" / "archive.yaml") and
                stat.S_ISREG(path.stat().st_mode)):
            return path
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def file_hash(root, where):
    path = file_path(root, where)
    if path is None:
        return ""
    digest = sha1(usedforsecurity=False)
    try:
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(128 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()[:8]


def estimated_tokens(text):
    return ceil(len(text) / 3.6)


def _trigrams(text):
    return {text[i:i + 3] for i in range(len(text) - 2)}


def _match(memory, prompt):
    keywords, aliases = memory["keywords"], memory["aliases"]
    tokens = TOKEN.findall(prompt.casefold())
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
        words = set(WORD.findall(prompt.casefold())) - IGNORED
        trigrams = _trigrams("-".join(WORD.findall(prompt.casefold())))
        for mapping in (keywords, aliases):
            for key in mapping:
                target = key if mapping is keywords else aliases[key]
                if target not in keywords or target in exact:
                    continue
                parts = set(WORD.findall(key)) - IGNORED
                overlap = len(words & parts)
                key_trigrams = _trigrams(slug(key))
                resemblance = len(key_trigrams & trigrams) / max(1, len(key_trigrams))
                if overlap or resemblance >= 0.65 and len(key_trigrams) >= 3:
                    score = overlap + overlap / max(1, len(parts)) + resemblance
                    fuzzy[target] = max(fuzzy.get(target, 0), score)

    def rank(scores):
        return sorted(scores, key=lambda key: (-scores[key], -keywords[key].get("score", 0), key))

    seeds = rank(exact)
    if len(seeds) < 2:
        seeds.extend(rank(fuzzy)[:2 - len(seeds)])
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


def recall(memory, prompt, root, max_tokens=DEFAULT_BUDGET):
    if not isinstance(prompt, str):
        raise ValueError("Expected a text prompt")
    if type(max_tokens) is not int or not 1 <= max_tokens <= MAX_BUDGET:
        raise ValueError(f"Expected max_tokens between 1 and {MAX_BUDGET}")
    keywords, sessions = memory["keywords"], memory["sessions"]
    found = _traverse(keywords, _match(memory, prompt))
    if not found:
        return "{}"

    packet = {"keywords": {}}
    hashes = {}

    def fits():
        return estimated_tokens(yaml_store.dump(packet, compact=True)) <= max_tokens

    for key in found:
        node = keywords[key]
        where = node.get("where", "")
        entry = {"where": where} if where else {}
        if where and node.get("hash"):
            filename = where.split(":", 1)[0]
            if filename not in hashes:
                hashes[filename] = file_hash(root, where)
            if hashes[filename] != node["hash"]:
                entry["stale"] = True
        packet["keywords"][key] = entry
        if not fits():
            del packet["keywords"][key]

    for field in ("out", "ok", "fail", "links"):
        for key, entry in packet["keywords"].items():
            value = keywords[key].get(field)
            if value:
                entry[field] = value
                if not fits():
                    del entry[field]
    for key, entry in packet["keywords"].items():
        for sid in keywords[key].get("sessions", ()):
            delta = sessions.get(sid, {}).get("delta")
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
    return yaml_store.dump(packet, compact=True) if packet["keywords"] else "{}"
