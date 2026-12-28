"""Extract bounded facts from Git patches and visible coding-agent events."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path, PurePosixPath
import re

from . import db
from .recall import file_hash, file_path, normalize, slug

PRIVATE = (r"(?:thoughts?|thinking|reasoning(?:[_ -](?:content|summary|details))?|"
           r"chain[_ -]of[_ -]thought|analysis|redacted_thinking|scratchpad)")
PRIVATE_TAG = re.compile(rf"<(?P<tag>{PRIVATE})\b[^>]*>.*?(?:</(?P=tag)\s*>|\Z)", re.I | re.S)
PRIVATE_FIELD = re.compile(rf"\b(?:{PRIVATE})[\s\"']*:", re.I)
PRIVATE_MARKER = re.compile(rf"</?{PRIVATE}\b|\b(?:reasoning_content|redacted_thinking|chain[_ -]of[_ -]thought)\b", re.I)
NOISE = re.compile(
    rf"^(?:(?:{PRIVATE}|(?:(?:tool|raw)[ _])?(?:stdout|stderr|output)|terminal output|tool(?: result)?)\b\s*:|"
    r"Traceback \(most recent call last\):|Stack trace:|\+\+\+|---|@@)", re.I
)
SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b"
    r"|\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@"
    r"|(?:token|pass(?:word|wd)?|pwd|secret|api[_ -]?key|auth[_ -]?key|credential)\s*[:=]\s*\S+",
    re.I,
)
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
MAX_FILES = 12


@dataclass
class Facts:
    subject: str = ""
    ok: str = ""
    failed: str = ""
    timestamp: str = ""
    paths: dict = field(default_factory=dict)
    outputs: list = field(default_factory=list)


def _short(text, limit):
    if PRIVATE_MARKER.search(text) or PRIVATE_FIELD.search(text) or SECRET.search(text):
        return ""
    return db.clean_text(text, limit)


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


def _prose(fact, root, text, *, request=False, plain=False):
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
        line = re.sub(r"^\*\*([^*]+)\*\*", r"\1", line)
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
        cue = FACT.match(line)
        if (request and not saw_noise) or (
            not saw_noise and re.match(r"^(?:out|output rules?)\s*:", line, re.I)
        ):
            _outputs(fact, line)
        if request or not cue or not _short(line, 140):
            continue
        for match in PATH_REF.finditer(line):
            _add_path(fact, root, match[1], int(match[2]))
        note = line[cue.end():] if cue["label"] else line
        if FAILURE.match(line):
            fact.failed = _short(note, 120) or fact.failed
        else:
            fact.ok = _short(note, 140) or fact.ok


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


def _git(lines, root):
    facts = []
    fact = Facts()
    path = ""
    header = True
    for line in lines:
        if COMMIT.match(line):
            if fact.subject or fact.paths:
                facts.append(fact)
            fact = Facts()
            path = ""
            header = True
        elif header and line.startswith("Date:"):
            fact.timestamp = line.removeprefix("Date:").strip()
        elif header and (subject := GIT_SUBJECT.fullmatch(line)):
            fact.subject = _short(subject[1], 140)
        elif header and line.startswith("    ") and line.strip() and not fact.subject:
            fact.subject = _short(line.strip(), 140)
        elif line.startswith("diff --git "):
            header = False
            path = ""
        elif line.startswith("+++ b/"):
            path = line.removeprefix("+++ b/").split("\t", 1)[0]
            _add_path(fact, root, path)
        elif path and (hunk := HUNK.match(line)) and fact.paths.get(path) == f"{path}:1":
            _add_path(fact, root, path, max(1, int(hunk[1])))
    if fact.subject or fact.paths:
        facts.append(fact)
    return facts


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


def distill(root, raw, *, final_message="", last_turn=False):
    lines = raw.splitlines()
    first = next((line.lstrip() for line in lines if line.strip()), "")
    if first.startswith("{"):
        facts = _jsonl(lines, root, final_message=final_message, last_turn=last_turn)
    elif COMMIT.match(first) or first.startswith("diff --git "):
        facts = _git(lines, root)
    else:
        fact = Facts()
        _prose(fact, root, raw, plain=True)
        facts = [fact]

    keywords = {}
    aliases = {}
    hashes = {}
    delta = ""
    timestamp = ""
    for fact in facts:
        note = fact.subject or fact.ok
        if not (note or fact.failed or fact.paths or fact.outputs):
            continue
        delta = delta or note or fact.failed or "Recorded file anchors and output rules"
        timestamp = timestamp or fact.timestamp
        paths = list(fact.paths.values()) or [""]
        primary = slug(fact.subject) if fact.subject else ""
        cohort = []
        for index, where in enumerate(paths):
            filename = where.split(":", 1)[0]
            topic = slug(filename) if filename else slug(note or fact.failed)
            key = (primary if index == 0 and primary else topic) or "output-rules"
            cohort.append(key)
            if key in keywords:
                continue
            if filename and filename not in hashes:
                hashes[filename] = file_hash(root, where)
            node = {
                "where": where, "hash": hashes.get(filename, ""),
                "score": 0.65 if note or fact.failed else 0.25,
                "ok": note, "fail": fact.failed, "out": fact.outputs, "links": {}, "sessions": [],
            }
            keywords[key] = node
            if filename:
                aliases.setdefault(normalize(filename), key)
                aliases.setdefault(normalize(PurePosixPath(filename).name), key)
        anchor, *siblings = dict.fromkeys(cohort)
        for key in siblings:
            keywords[key]["links"].setdefault("part_of", []).append(anchor)
            keywords[anchor]["links"].setdefault("part_of", []).append(key)
    return keywords, aliases, _timestamp(timestamp), delta
