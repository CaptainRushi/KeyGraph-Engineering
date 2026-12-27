"""Budgeted Micro-DSL rendering. Stored notes are quoted as data."""

import math
import unicodedata


DEFAULT_CAP = 280
MEMORY_CAP = 250
INDEX_CAP = 120


def est_tokens(text):
    return math.ceil(len(text) / 3.6)


def safe_field(text):
    text = "".join(char if unicodedata.category(char)[0] != "C" else " " for char in text)
    return " ".join(text.split()).translate(str.maketrans("|[]", "¦⟦⟧"))


def add_line(lines, line, cap):
    if est_tokens("\n".join((*lines, line))) <= cap:
        lines.append(line)
        return True
    return False


def index_line(anchors, cap=INDEX_CAP):
    parts = ["[KGE-INDEX]"]
    for row in anchors:
        candidate = f'#{row["slug"]}:{row["score"]:.2f}'
        if est_tokens(" ".join((*parts, candidate))) <= min(cap, INDEX_CAP):
            parts.append(candidate)
    return " ".join(parts)


def memory_line(node, details=True):
    fields = [f"{node.score:.2f}", safe_field(node.where_ref) or "-", "h:" + (node.git_hash or "-")]
    if node.stale:
        fields.append("STALE:read_file_first")
    line = f"#{node.slug}(" + "|".join(fields) + ")"
    if details:
        if node.ok_note:
            line += " ok:" + safe_field(node.ok_note)
        if node.fail_note:
            line += " | fail:" + safe_field(node.fail_note)
        if node.links:
            edge = node.links[0]
            other = edge["dst"] if edge["src"] == node.slug else edge["src"]
            direction = ">" if edge["src"] == node.slug else "<"
            line += f' | link:{edge["rel"]}{direction}#{other}'
    return line


def pack(anchors, keywords=(), directives=(), active=(), *, token_cap=DEFAULT_CAP,
         context_window=None, delta=""):
    if context_window is not None:
        token_cap = min(token_cap, int(context_window * 0.15))
    token_cap = max(0, token_cap)
    lines = []
    for label, values in (("[OUT]", directives), ("[TASK]", (f"#{slug}" for slug in keywords))):
        if not add_line(lines, label, token_cap):
            continue
        for value in values:
            proposal = [*lines[:-1], f"{lines[-1]} {value}"]
            if est_tokens("\n".join(proposal)) <= token_cap:
                lines = proposal
        if lines[-1] == label:
            lines.pop()
    memory = []
    memory_cap = min(MEMORY_CAP, token_cap)
    # Leave room for a hydrated record even when the anchor index is full.
    if anchors:
        for allowed in (min(INDEX_CAP, token_cap // 2) if active else INDEX_CAP, 0):
            if add_line(lines, index_line(anchors, allowed), token_cap):
                break
    elif not lines:
        add_line(lines, "[KGE-INDEX]", token_cap)
    if delta:
        add_line(lines, "[LAST] " + safe_field(delta), token_cap)
    if active:
        for node in active[:6]:
            options = (memory_line(node), memory_line(node, details=False))
            previous = memory or ["[MEM]"]
            for option in options:
                if est_tokens("\n".join([*previous, option])) <= memory_cap and est_tokens(
                    "\n".join([*lines, *previous, option])
                ) <= token_cap:
                    memory = [*previous, option]
                    break
    return "\n".join([*lines, *memory])
