"""Budgeted Micro-DSL rendering. Stored notes are quoted as data."""

from functools import lru_cache
from hashlib import blake2s
from heapq import heapify, heappop, heappush
import math
import re
import unicodedata


DEFAULT_CAP = 280
MEMORY_CAP = 250
INDEX_CAP = 120
PREFIX_CAP = 28
ROUTINE_CAP = 56
CHUNKS = re.compile(r"[A-Za-z]+|[0-9]+|[^A-Za-z0-9]", re.ASCII)
PLAIN = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?[,.!?]?")
WORD_OR_SPACE = re.compile(r"\s+|\S+")


def character_classes(text):
    classes = {"prose": 0, "identifier": 0, "digits": 0, "punctuation": 0, "whitespace": 0, "unicode": 0}
    for word in WORD_OR_SPACE.findall(text):
        if word.isspace():
            classes["whitespace"] += len(word)
        elif PLAIN.fullmatch(word):
            letters = sum(char.isalpha() for char in word)
            classes["prose"] += letters
            classes["punctuation"] += len(word) - letters
        else:
            for char in word:
                kind = ("unicode" if not char.isascii() else "identifier" if char.isalpha()
                        else "digits" if char.isdigit() else "punctuation")
                classes[kind] += 1
    return classes


@lru_cache(maxsize=4096)
def _word_cost(word):
    if word.isspace():
        return word.count("\n") + (int(len(word) > 1) if "\n" not in word else 0)
    if PLAIN.fullmatch(word):
        if word.isalpha():
            return math.ceil(len(word) / 4)
        letters = sum(char.isalpha() for char in word)
        return math.ceil(letters / 4) + (len(word) - letters)
    total = 0
    for chunk in CHUNKS.findall(word):
        if chunk.isascii() and chunk.isalnum():
            total += max(1, len(chunk) / 1.9)
        else:
            total += len(chunk.encode("utf-8", errors="replace"))
    return total


def est_tokens(text):
    # Spaces normally merge with words. Separators, digits and code-like runs carry more weight.
    total = 0
    for word in WORD_OR_SPACE.findall(text):
        total += _word_cost(word)
    return math.ceil(total)


CONTEXT_ESCAPES = str.maketrans("|[]@#", "¦⟦⟧＠＃")
FIELD_CONTROL = re.compile(r"[@#]|\[(?:OUT|TASK|MEM|KGE-INDEX|LAST)\]|STALE:read_file_first")


def safe_field(text):
    text = "".join(char if unicodedata.category(char)[0] != "C" else " " for char in text)
    text = " ".join(text.split()).translate(CONTEXT_ESCAPES)
    return text.replace("STALE:read_file_first", "STALE：read_file_first")


def safe_path(path):
    return safe_field(path) if FIELD_CONTROL.search(path) else path


def add_line(lines, line, cap):
    if est_tokens("\n".join((*lines, line))) <= cap:
        lines.append(line)
        return True
    return False


def index_line(anchors, cap=INDEX_CAP):
    parts = ["[KGE-INDEX]"]
    for row in anchors:
        candidate = f'#{row["slug"]}:{row["score"]:.1f}'
        if est_tokens(" ".join((*parts, candidate))) <= min(cap, INDEX_CAP):
            parts.append(candidate)
    return " ".join(parts)


def stable_anchors(anchors, previous):
    live = {row["slug"]: row["score"] for row in anchors}
    result = []
    for slug, shown in previous:
        if slug in live:
            score = live.pop(slug)
            result.append((slug, shown if abs(score - shown) < 0.11 else round(score, 1)))
    result.extend((slug, round(score, 1)) for slug, score in live.items())
    return result


def memory_line(node, form="full"):
    location = safe_field(node.where_ref)
    warning = " STALE:read_file_first" if node.stale else " SHIFTED" if node.status == "SHIFTED" else ""
    if node.kind == "dead_end" and node.failures > 1:
        warning += " repeat failure"
    if form == "pointer":
        return f"#{node.slug}" + (f"@{location}" if location else "") + warning
    summary = f"#{node.slug}@{location or '-'} h:{node.git_hash or '-'}" + warning
    note = node.fail_note if node.kind == "dead_end" else node.ok_note
    if form == "terse":
        return summary + ((" fail:" if node.kind == "dead_end" else " ok:") + safe_field(note)[:84] if note else "")
    if node.ok_note:
        summary += " ok:" + safe_field(node.ok_note)
    if node.fail_note:
        summary += " | fail:" + safe_field(node.fail_note)
    if node.links:
        edge = node.links[0]
        other = edge["dst"] if edge["src"] == node.slug else edge["src"]
        direction = ">" if edge["src"] == node.slug else "<"
        summary += f' | link:{edge["rel"]}{direction}#{other}'
    if node.coupled:
        summary += " | co:" + " ".join(safe_field(path) for path in node.coupled)
    return summary


def content_hash(node):
    links = tuple((edge["src"], edge["dst"], edge["rel"]) for edge in node.links)
    content = (node.where_ref, node.ok_note, node.fail_note, node.out_tokens, node.kind, links, node.coupled)
    return blake2s(repr(content).encode(), digest_size=8).hexdigest()


def pack(anchors, keywords=(), directives=(), active=(), *, token_cap=DEFAULT_CAP,
         context_window=None, delta="", seen=None, emitted=None, routine=False):
    if context_window is not None:
        token_cap = min(token_cap, int(context_window * 0.15))
    if routine:
        token_cap = min(token_cap, ROUTINE_CAP)
    token_cap = max(0, token_cap)
    lines = []
    if not add_line(lines, index_line(anchors, min(PREFIX_CAP, token_cap)), token_cap):
        return ""
    for label, values in (("[OUT]", directives), ("[TASK]", (f"#{slug}" for slug in keywords))):
        parts = [label]
        for value in values:
            candidate = " ".join((*parts, value))
            if est_tokens("\n".join((*lines, candidate))) <= token_cap:
                parts.append(value)
        if len(parts) > 1:
            lines.append(" ".join(parts))
    if delta:
        add_line(lines, "[LAST] " + safe_field(delta), token_cap)
    if not active:
        return "\n".join(lines)

    # Start with cheap pointers. Greedily compare new pointers and successive detail upgrades.
    choices = {}
    versions = {}
    for rank, node in enumerate(active):
        digest = content_hash(node)
        known = node.status == "FRESH" and (seen or {}).get(node.slug) == digest
        forms = [(f"#{node.slug} ✓", 1.0)] if known else [
            (memory_line(node, "pointer"), 0.25), (memory_line(node, "terse"), 0.76),
            (memory_line(node), 1.0),
        ]
        freshness = 0.75 if node.stale else 1.0
        importance = node.score * node.activation * freshness
        if node.kind == "dead_end":
            importance *= 1.5
        previous_cost = previous_value = 0
        candidates = []
        for version, (line, value) in enumerate(forms):
            cost = est_tokens(line) + 1
            marginal = max(1, cost - previous_cost)
            candidates.append((-(importance * (value - previous_value) / marginal), rank,
                               version, node.slug, line, digest, known, node.stale, cost))
            previous_cost, previous_value = cost, value
        versions[node.slug] = candidates

    pending = [formats[0] for formats in versions.values()]
    heapify(pending)
    spent = est_tokens("[MEM]")
    available = min(MEMORY_CAP, token_cap - est_tokens("\n".join(lines)) - 1)
    while pending:
        option = heappop(pending)
        _, _, version, slug, _, _, _, _, cost = option
        extra = cost - choices[slug][-1] if slug in choices else cost
        if spent + extra <= available:
            choices[slug] = option
            spent += extra
            if version + 1 < len(versions[slug]):
                heappush(pending, versions[slug][version + 1])
    if choices:
        lines += ["[MEM]", *(item[4] for item in choices.values())]
        if emitted is not None:
            for _, _, version, slug, _, digest, known, stale, _ in choices.values():
                # A first-time pointer does not deliver the note and must not hide it on the next prompt.
                emitted[slug] = digest if (known or version >= 1) and not stale else ""
    return "\n".join(lines)
