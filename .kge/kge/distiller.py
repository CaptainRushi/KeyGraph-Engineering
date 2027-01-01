"""Extract bounded facts from Git patches and visible coding-agent events."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
import json
from pathlib import Path, PurePosixPath
import re

from . import db, graph, labels
from .recall import file_snapshot, file_path, normalize, slug

from .memory_text import NOISE, PRIVATE_FIELD, PRIVATE_MARKER, PRIVATE_TAG, short as _short

FACT = re.compile(
    r"^(?:(?P<label>decision|fix|result|outcome|failed|failure|dead end|rejected|avoid|error)\s*:\s*|"
    r"(?P<action>added|built|changed|chose|confirmed|fixed|implemented|kept|rejected|removed|"
    r"replaced|resolved|restored|shipped|updated|used|verified|failed|avoided|"
    r"tests passed|tests failed)\b\s*)", re.I
)
FAILURE = re.compile(r"^(?:failed|failure|dead end|rejected|avoid|error|tests failed)", re.I)
PATH_REF = re.compile(r"(?<![\w/.:\\-])([\w./-]+\.[\w-]+):([1-9]\d*)")
PATCH_PATH = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.M)
COMMIT = re.compile(r"^commit [0-9a-f]{7,64}(?:\s|$)")
HUNK = re.compile(r"^@@ .* \+(\d+)(?:,\d+)? @@")
GIT_SUBJECT = re.compile(r"^Subject:\s*(.+)$")
HEADING = re.compile(r"^ {0,3}#{1,6}\s+(.+?)\s*$")
SUPERSEDED = re.compile(r"^\s*(?:\*\*Status:?\*\*\s*:?|Status\s*:)\s*(?:Superseded|Deprecated|Rejected)\b", re.I)
MAX_FILES = 12


@dataclass
class Facts:
    subject: str = ""
    heading: str = ""
    ok: list = field(default_factory=list)
    failed: list = field(default_factory=list)
    timestamp: str = ""
    superseded: bool = False
    paths: dict = field(default_factory=dict)
    outputs: list = field(default_factory=list)


def _anchor(root, raw, line=1):
    if not isinstance(raw, str) or not raw or any(ord(char) < 32 for char in raw):
        return ""
    path = Path(raw)
    if path.is_absolute():
        try:
            path = path.relative_to(root)
        except ValueError:
            return ""
    where = path.as_posix()
    if ":" in where or not file_path(root, where):
        return ""
    return f"{where}:{line}"


def _add_path(fact, root, path, line=1):
    where = _anchor(root, path, line)
    if where:
        relative = where.split(":", 1)[0]
        if len(fact.paths) < MAX_FILES or relative in fact.paths:
            fact.paths[relative] = where


def _outputs(fact, text):
    for token in re.findall(db.DIRECTIVE, text):
        try:
            rule, = db.directives([token])
        except ValueError:
            continue
        if rule not in fact.outputs and len(fact.outputs) < 8:
            fact.outputs.append(rule)


def _prose(fact, root, text, *, request=False, plain=False, document=False):
    if not isinstance(text, str):
        return
    text = PRIVATE_TAG.sub("", text)
    fence = None
    skip = False
    saw_noise = False
    for raw in text.splitlines():
        line = raw.strip()
        if fence:
            if line.startswith(fence):
                fence = None
            continue
        if line.startswith(("```", "~~~")):
            fence = line[:3]
            continue
        if raw.startswith(("    ", "\t")):
            continue
        line = re.sub(r"^(?:[-*]\s+|\d+\.\s+)", "", line).lstrip("# ")
        bold = re.match(r"^\*\*([^*]+)\*\*\s*", line)
        if bold:
            label = bold[1].rstrip(":")
            remainder = line[bold.end():].lstrip(": ")
            line = f"{label}: {remainder}" if FACT.match(label + ":") else f"{label} {remainder}"
        visible = re.match(r"^(?:assistant(?: final)?|final|user)\s*:\s*(.*)$", line, re.I)
        if plain and visible:
            skip = False
            request = line.casefold().startswith("user")
            line = visible[1]
            if saw_noise and (request or re.match(
                r"^(?:decision|fix|result|outcome|failed|failure|dead end|rejected|avoid|error|out|output rules?)\s*:",
                line, re.I,
            )):
                skip = True
                continue
        if NOISE.match(line) or PRIVATE_FIELD.search(line) or PRIVATE_MARKER.search(line):
            skip = True
            saw_noise = True
        if skip:
            continue
        # Agents frequently report completed work in the first person.
        line = re.sub(r"^(?:I|we)(?:['’]ve| have)? +", "", line, flags=re.I)
        cue = FACT.match(line)
        if (request and not saw_noise) or (
            not saw_noise and re.match(r"^(?:out|output rules?)\s*:", line, re.I)
        ):
            _outputs(fact, line)
        if request or (not cue and not document) or not _short(line):
            continue
        for match in PATH_REF.finditer(line):
            _add_path(fact, root, match[1], int(match[2]))
        note = _short(line[cue.end():] if cue and cue["label"] else line)
        target = fact.failed if FAILURE.match(line) else fact.ok
        if note and note not in target:
            target.append(note)


def _tool_paths(fact, root, name, arguments):
    if name == "apply_patch":
        if isinstance(arguments, dict):
            arguments = arguments.get("patch", arguments.get("input", ""))
        if isinstance(arguments, str):
            for match in PATCH_PATH.finditer(arguments):
                _add_path(fact, root, match[1])
    elif name in ("Edit", "MultiEdit", "Write", "NotebookEdit") and isinstance(arguments, dict):
        _add_path(fact, root, arguments.get("file_path", arguments.get("notebook_path")))


def _message(fact, root, message):
    role = message.get("role")
    if role not in ("user", "assistant") or message.get("phase") not in (None, "final", "final_answer"):
        return
    content = message.get("content", [])
    if isinstance(content, str):
        _prose(fact, root, content, request=role == "user")
    elif isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            if role == "user" and item.get("type") == "input_text":
                _prose(fact, root, item.get("text"), request=True)
            elif role == "assistant":
                if item.get("type") in ("text", "output_text"):
                    _prose(fact, root, item.get("text"))
                elif item.get("type") == "tool_use":
                    _tool_paths(fact, root, item.get("name"), item.get("input"))


def _jsonl(lines, root, *, final_message="", last_turn=False):
    fact = Facts()
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        payload = record.get("payload")
        kind = record.get("type")
        if kind == "event_msg" and isinstance(payload, dict):
            event = payload.get("type")
            if last_turn and event in ("task_started", "turn_started"):
                fact = Facts()
            if event == "user_message":
                _prose(fact, root, payload.get("message"), request=True)
            elif event == "agent_message" and payload.get("phase") in (None, "final", "final_answer"):
                _prose(fact, root, payload.get("message"))
        elif kind == "response_item" and isinstance(payload, dict):
            if payload.get("type") == "message":
                _message(fact, root, payload)
            elif payload.get("type") in ("function_call", "custom_tool_call"):
                arguments = payload.get("input", payload.get("arguments"))
                if payload.get("type") == "function_call" and isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except ValueError:
                        continue
                _tool_paths(fact, root, payload.get("name"), arguments)
        elif kind in ("assistant", "user", "message"):
            message = record.get("message", record)
            if isinstance(message, dict):
                _message(fact, root, message)
        if not fact.timestamp and isinstance(record.get("timestamp"), str):
            fact.timestamp = record["timestamp"]
    _prose(fact, root, final_message)
    return [fact]


def is_git_header(line):
    return bool(COMMIT.match(line) or line.startswith(("diff --git ", "diff --cc ", "diff --combined ")))


def _git(lines, root):
    fact = Facts()
    body = []
    path = ""
    header = True
    for line in lines:
        if COMMIT.match(line):
            if fact.subject or fact.paths:
                _prose(fact, root, "\n".join(body), plain=True, document=True)
                yield fact
            fact, body = Facts(), []
            path = ""
            header = True
        elif header and line.startswith("Date:"):
            fact.timestamp = line.removeprefix("Date:").strip()
        elif header and (subject := GIT_SUBJECT.fullmatch(line)):
            fact.subject = _short(subject[1])
        elif header and line.startswith("    ") and line.strip():
            if not fact.subject:
                fact.subject = _short(line.strip())
            else:
                body.append(line[4:])
        elif is_git_header(line):
            header = False
            path = ""
        elif line.startswith("+++ b/"):
            path = line.removeprefix("+++ b/").split("\t", 1)[0]
            _add_path(fact, root, path)
        elif path and (hunk := HUNK.match(line)) and fact.paths.get(path) == f"{path}:1":
            _add_path(fact, root, path, max(1, int(hunk[1])))
            path = ""
    if fact.subject or fact.paths:
        _prose(fact, root, "\n".join(body), plain=True, document=True)
        yield fact


def _markdown(lines, root, source):
    fact = Facts()
    body = []
    fence = ""
    for number, line in enumerate(lines, 1):
        stripped = line.lstrip()
        if fence:
            if stripped.startswith(fence):
                fence = ""
            continue
        if stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
            continue
        heading = HEADING.match(line)
        if heading:
            _prose(fact, root, "\n".join(body), plain=True, document=True)
            if fact.ok or fact.failed or fact.outputs:
                yield fact
            fact, body = Facts(heading=_short(heading[1])), []
            if source:
                _add_path(fact, root, source, number)
        elif not stripped.startswith((">", "|")):
            if SUPERSEDED.match(line):
                fact.superseded = True
            body.append(line)
    _prose(fact, root, "\n".join(body), plain=True, document=True)
    if fact.ok or fact.failed or fact.outputs:
        yield fact


def _timestamp(value):
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            timestamp = datetime.strptime(value, "%a %b %d %H:%M:%S %Y %z")
        except ValueError:
            timestamp = datetime.now(timezone.utc)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def distill(root, raw, *, final_message="", last_turn=False, source="", keyword=None, explicit_labels=None):
    lines = raw.splitlines()
    first = next((line.lstrip() for line in lines if line.strip()), "")
    if first.startswith("{"):
        facts = _jsonl(lines, root, final_message=final_message, last_turn=last_turn)
    elif is_git_header(first):
        facts = _git(lines, root)
    elif not last_turn and (source.lower().endswith(".md") or sum(bool(HEADING.match(line)) for line in lines) >= 2):
        facts = _markdown(lines, root, source)
    else:
        fact = Facts()
        _prose(fact, root, raw, plain=True)
        facts = [fact]

    return _nodes(root, facts, keyword=keyword, explicit_labels=explicit_labels)


def distill_git(root, lines, *, keyword=None, explicit_labels=None):
    return _nodes(root, _git(lines, root), keyword=keyword, explicit_labels=explicit_labels)


def retain_notes(node, previous):
    """Preserve superseded facts while keeping the latest fields available to existing clients."""
    history = [*previous.get("history", ()), *node.get("history", ())]
    changed = any(node.get(field) and node[field] != previous.get(field) for field in ("ok", "fail", "where"))
    older = {field: previous[field] for field in ("ok", "fail") if changed and previous.get(field)}
    if older:
        if previous.get("where"):
            older["where"] = previous["where"]
        older.update({field: previous[field] for field in ("hash", "line_hash", "window_hash") if previous.get(field)})
        if previous.get("sessions"):
            older["session"] = previous["sessions"][0]
        if older not in history:
            history.insert(0, older)
    if history:
        node["history"] = history
    for field in ("ok", "fail"):
        node[field] = node.get(field) or previous.get(field, "")


def _nodes(root, facts, *, keyword=None, explicit_labels=None):
    keywords = {}
    aliases = {}
    forced_key = db.slug_id(keyword) if keyword else ""
    cleaned_explicit = labels.clean_labels(explicit_labels) if explicit_labels else []

    @lru_cache(maxsize=4)
    def snapshot(filename):
        return file_snapshot(root, filename, lines_needed=True)

    delta = ""
    timestamp = ""
    used_forced = False
    for fact in facts:
        note = "\n".join(filter(None, (fact.subject, *fact.ok)))
        failure = "\n".join(fact.failed)
        if not (note or failure or fact.paths or fact.outputs):
            continue
        delta = delta or note or failure or "Recorded file anchors and output rules"
        timestamp = timestamp or fact.timestamp
        paths = list(fact.paths.values()) or [""]
        primary = slug(fact.subject or fact.heading)
        cohort = []
        for index, where in enumerate(paths):
            filename = where.split(":", 1)[0]
            topic = slug(filename) if filename else slug(note or failure)
            if forced_key and index == 0 and not used_forced:
                key = forced_key
                used_forced = True
            else:
                key = (primary if index == 0 and primary else topic) or "output-rules"
                if fact.heading and key in keywords and index == 0:
                    # Preserve sections with the same heading, including repeated ADR numbers.
                    suffix = f"-{graph.line_number(where) or len(keywords) + 1}"
                    key = key[:96 - len(suffix)].rstrip("-") + suffix
            cohort.append(key)
            digest, code = snapshot(filename) if filename else ("", [])
            line, window = graph.line_hashes(code, graph.line_number(where) - 1)
            node_labels = cleaned_explicit or labels.auto_label(where=where, ok=note, fail=failure)
            node = {
                "where": where, "hash": digest,
                "score": 0.65 if note or failure else 0.25,
                "ok": note, "fail": failure, "out": fact.outputs, "links": {}, "sessions": [],
            }
            if node_labels:
                node["labels"] = list(node_labels)
            if line:
                node.update(line_hash=line, window_hash=window)
            if fact.superseded:
                node["superseded"] = True
            previous = keywords.get(key, {})
            retain_notes(node, previous)
            node["score"] = max(node["score"], previous.get("score", 0))
            node["links"] = previous.get("links", {})
            node["out"] = list(dict.fromkeys([*node["out"], *previous.get("out", ())]))
            if cleaned_explicit:
                merged_labels = sorted(list(dict.fromkeys([*cleaned_explicit, *previous.get("labels", ())]))[:labels.MAX_LABELS])
            else:
                merged_labels = sorted({*previous.get("labels", ()), *node.get("labels", ())})[:labels.MAX_LABELS]
            if merged_labels:
                node["labels"] = merged_labels
            keywords[key] = node
            if filename:
                aliases.setdefault(normalize(filename), key)
                aliases.setdefault(normalize(PurePosixPath(filename).name), key)
        anchor, *siblings = dict.fromkeys(cohort)
        for key in siblings:
            keywords[key]["links"].setdefault("part_of", []).append(anchor)
            keywords[anchor]["links"].setdefault("part_of", []).append(key)
    return keywords, aliases, _timestamp(timestamp), delta
