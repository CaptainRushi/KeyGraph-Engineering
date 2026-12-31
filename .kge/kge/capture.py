"""Stdlib-only privacy filtering, deduplicated event capture, and secure filesystem helpers."""

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import sys
import time

from . import db

MAX_EVENT_SUMMARY = 400
MAX_PAYLOAD_BYTES = 4096
MAX_PAYLOAD_STR = 400
MAX_PAYLOAD_ITEMS = 32
MAX_PAYLOAD_KEYS = 32
MAX_EVENT_FILES = 64
MAX_EVENT_KEYWORDS = 32
MAX_SESSION_FILES = 200
MAX_SESSION_KEYWORDS = 100
MAX_SCRUB_INPUT = 65536
REDACTED = "[REDACTED]"

_PRIVATE_TAG_NAMES = (
    r"(?:thoughts?|thinking|reasoning(?:[_ -](?:content|summary|details))?|"
    r"chain[_ -]of[_ -]thought|analysis|redacted_thinking|scratchpad)"
)

_PRIVATE_BLOCK_RE = re.compile(
    rf"<(?P<tag>{_PRIVATE_TAG_NAMES})\b[^>]*>.*?(?:</(?P=tag)\s*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_PRIVATE_STRAY_TAG_RE = re.compile(
    rf"</?{_PRIVATE_TAG_NAMES}\b[^>]*>",
    re.IGNORECASE,
)
_PRIVATE_FIELD_RE = re.compile(
    r"\b(?:reasoning[_ -](?:content|summary|details)|redacted_thinking|"
    r"chain[_ -]of[_ -]thought|scratchpad)\s*[\"']?\s*[:=]\s*"
    r"(?:\"[^\"\n]*\"|'[^'\n]*'|[^\n]*)",
    re.IGNORECASE,
)
_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 _-]*PRIVATE KEY-----[\s\S]*?"
    r"(?:-----END [A-Z0-9 _-]*PRIVATE KEY-----|\Z)",
    re.IGNORECASE,
)
_DSN_CRED_RE = re.compile(
    r"([a-z][a-z0-9+.-]*://)[^\s/:@]+:[^\s/@]+@",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"\b([A-Za-z0-9_.-]*(?:token|pass(?:word|wd)?|pwd|secret|"
    r"api[_ -]?key|auth[_ -]?key|access[_ -]?key|private[_ -]?key|"
    r"client[_ -]?secret|credential|aws_secret_access_key|authorization))"
    r"(\s*[:=]\s*)"
    r"(?!\[REDACTED\])"
    r"(?:(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}|\"[^\"\n]*\"|'[^'\n]*'|[^\s,;}\]]+)",
    re.IGNORECASE,
)
_AUTH_SCHEME_RE = re.compile(
    r"\b(Bearer|Basic)\s+(?!\[REDACTED\])[A-Za-z0-9._~+/=-]{8,}",
    re.IGNORECASE,
)
_PROVIDER_TOKEN_RE = re.compile(
    r"\b(?:"
    r"sk-ant-[A-Za-z0-9_-]{12,}"
    r"|sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|hf_[A-Za-z0-9]{20,}"
    r"|npm_[A-Za-z0-9]{20,}"
    r"|pypi-[A-Za-z0-9_-]{20,}"
    r"|(?:AKIA|ASIA|AROA|AIDA)[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|ya29\.[0-9A-Za-z_-]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|xapp-[A-Za-z0-9-]{10,}"
    r"|(?:rk|sk|pk)_(?:live|test)_[0-9A-Za-z]{16,}"
    r"|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r")\b"
)

_SECRET_RULES = (
    (_PRIVATE_BLOCK_RE, REDACTED),
    (_PRIVATE_STRAY_TAG_RE, REDACTED),
    (_PRIVATE_FIELD_RE, REDACTED),
    (_PRIVATE_KEY_BLOCK_RE, REDACTED),
    (_DSN_CRED_RE, r"\1" + REDACTED + "@"),
    (_KV_SECRET_RE, r"\1\2" + REDACTED),
    (_AUTH_SCHEME_RE, r"\1 " + REDACTED),
    (_PROVIDER_TOKEN_RE, REDACTED),
)

SECRET_PATTERNS = tuple(pattern for pattern, _ in _SECRET_RULES)

SENSITIVE_PATH_PATTERNS = (
    re.compile(r"(?:^|/)\.git(?:/|$)", re.IGNORECASE),
    re.compile(r"(?:^|/)\.env(?:\.[^/]*)?$", re.IGNORECASE),
    re.compile(r"(?:^|/)[^/]*secret[^/]*$", re.IGNORECASE),
    re.compile(r"(?:^|/)[^/]*credential[^/]*$", re.IGNORECASE),
    re.compile(r"(?:^|/)id_(?:rsa|ed25519|dsa|ecdsa)(?:\.[^/]*)?$", re.IGNORECASE),
    re.compile(r"(?:^|/)(?:\.netrc|\.npmrc|\.pypirc)$", re.IGNORECASE),
    re.compile(r"\.(?:pem|key|p12|pfx|keystore|kdbx|jsonl)$", re.IGNORECASE),
    re.compile(r"^\.kge/backups(?:/|$)", re.IGNORECASE),
    re.compile(r"^\.kge/\.restore-staging-[^/]*(?:/|$)", re.IGNORECASE),
    re.compile(r"^\.kge/memory\.sqlite(?:-wal|-shm|-journal)?$", re.IGNORECASE),
    re.compile(r"^\.kge/(?:memory\.yaml|archive\.yaml|memory\.lock|hook\.sock)$", re.IGNORECASE),
)

_SECRET_KEY_RE = re.compile(
    r"(?:^|[_.-])(?:pass(?:word|wd)?|pwd|secret|token|api[_-]?key|auth[_-]?key|"
    r"access[_-]?key|private[_-]?key|client[_-]?secret|credential|authorization|cookie)$",
    re.IGNORECASE,
)
_BENIGN_KEY_NAMES = frozenset({
    "token_cap", "max_tokens", "token_count", "tokens", "prompt_tokens",
    "completion_tokens", "tokens_used", "index_tokens", "out_tokens",
})
_PRIVATE_KEY_NAME_RE = re.compile(
    r"^(?:thoughts?|thinking|reasoning(?:[_-](?:content|summary|details))?|"
    r"chain[_-]?of[_-]?thought|redacted_thinking|scratchpad)$",
    re.IGNORECASE,
)
_EVENT_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")


def ensure_secure_dir(path) -> Path:
    """Create a directory (rejecting symlinks) and enforce mode 0o700 on POSIX."""
    target = Path(path)
    if target.is_symlink():
        raise ValueError(f"Refusing symlink directory: {target}")
    target.mkdir(parents=True, exist_ok=True)
    if target.is_symlink() or not target.is_dir():
        raise ValueError(f"Expected a non-symlink directory: {target}")
    if os.name == "posix":
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(target, flags)
        except OSError as error:
            raise ValueError(f"Could not secure directory {target}: {error}") from error
        try:
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
    return target


def secure_file(path) -> None:
    """Enforce restrictive mode 0o600 on an existing non-symlink file on POSIX."""
    target = Path(path)
    if target.is_symlink():
        raise ValueError(f"Refusing symlink file: {target}")
    if not target.exists():
        return
    if os.name != "posix":
        return
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except FileNotFoundError:
        return
    except OSError as error:
        raise ValueError(f"Could not secure file {target}: {error}") from error
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def is_sensitive_file(path) -> bool:
    """Return True when a path may hold credentials, private keys, or KGE internals."""
    if not isinstance(path, (str, Path, PurePosixPath)):
        return False
    raw = str(path).replace("\\", "/").strip()
    if not raw:
        return False
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw:
        return False
    if db.is_secret_path(raw):
        return True
    normalized = PurePosixPath(raw).as_posix()
    return any(pattern.search(normalized) for pattern in SENSITIVE_PATH_PATTERNS)


def scrub_text(text, limit=MAX_EVENT_SUMMARY) -> tuple[str, int]:
    """Redact secrets and private reasoning blocks, then normalize and bound text."""
    if text is None:
        return "", 0
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return "", 0
    if len(text) > MAX_SCRUB_INPUT:
        text = text[:MAX_SCRUB_INPUT]
    redactions = 0
    cleaned = text
    for pattern, replacement in _SECRET_RULES:
        cleaned, count = pattern.subn(replacement, cleaned)
        redactions += count
    cleaned = " ".join(cleaned.split())
    if limit is not None and limit >= 0 and len(cleaned) > limit:
        cleaned = cleaned[:limit]
    return cleaned, redactions


def _is_sensitive_key(key: str) -> bool:
    lowered = key.strip().casefold()
    if lowered in _BENIGN_KEY_NAMES:
        return False
    return bool(_PRIVATE_KEY_NAME_RE.match(lowered) or _SECRET_KEY_RE.search(lowered))


def _json_bytes(value) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _scrub_inner(value, depth: int):
    if value is None or isinstance(value, (bool, int, float)):
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            return None, 0
        return value, 0
    if isinstance(value, str):
        return scrub_text(value, limit=MAX_PAYLOAD_STR)
    if isinstance(value, bytes):
        return scrub_text(value.decode("utf-8", errors="replace"), limit=MAX_PAYLOAD_STR)
    if depth <= 0:
        return "[TRUNCATED]", 0
    if isinstance(value, dict):
        out = {}
        redactions = 0
        items = list(value.items())
        for raw_key, raw_val in items[:MAX_PAYLOAD_KEYS]:
            key, key_redactions = scrub_text(str(raw_key), limit=64)
            redactions += key_redactions
            if not key:
                continue
            if _is_sensitive_key(key):
                if raw_val not in (None, "", False, REDACTED):
                    out[key] = REDACTED
                    redactions += 1
                else:
                    out[key] = raw_val
                continue
            cleaned_val, val_redactions = _scrub_inner(raw_val, depth - 1)
            redactions += val_redactions
            out[key] = cleaned_val
        if len(items) > MAX_PAYLOAD_KEYS:
            out["_truncated_keys"] = len(items) - MAX_PAYLOAD_KEYS
        return out, redactions
    if isinstance(value, (list, tuple, set, frozenset)):
        seq = list(value)
        out = []
        redactions = 0
        for item in seq[:MAX_PAYLOAD_ITEMS]:
            cleaned_item, item_redactions = _scrub_inner(item, depth - 1)
            redactions += item_redactions
            out.append(cleaned_item)
        if len(seq) > MAX_PAYLOAD_ITEMS:
            out.append(f"[+{len(seq) - MAX_PAYLOAD_ITEMS} more]")
        return out, redactions
    return scrub_text(str(value), limit=MAX_PAYLOAD_STR)


def scrub_value(value, *, max_depth=6):
    """Recursively scrub structured values and enforce MAX_PAYLOAD_BYTES."""
    cleaned, redactions = _scrub_inner(value, max(0, int(max_depth)))
    if _json_bytes(cleaned) <= MAX_PAYLOAD_BYTES:
        return cleaned, redactions
    if isinstance(cleaned, dict):
        shrunk = {}
        for key, val in cleaned.items():
            candidate = {**shrunk, key: val}
            if _json_bytes({**candidate, "_truncated": True}) > MAX_PAYLOAD_BYTES:
                if isinstance(val, str):
                    room = max(0, MAX_PAYLOAD_BYTES - _json_bytes({**shrunk, key: "", "_truncated": True}) - 16)
                    if room >= 16:
                        shrunk[key] = val[:room]
                break
            shrunk[key] = val
        shrunk["_truncated"] = True
        return shrunk, redactions
    if isinstance(cleaned, list):
        shrunk = []
        for item in cleaned:
            if _json_bytes([*shrunk, item, "[TRUNCATED]"]) > MAX_PAYLOAD_BYTES:
                break
            shrunk.append(item)
        shrunk.append("[TRUNCATED]")
        return shrunk, redactions
    if isinstance(cleaned, str):
        text = cleaned
        while text and _json_bytes(text) > MAX_PAYLOAD_BYTES:
            text = text[: max(0, len(text) * 3 // 4)]
        return text, redactions
    return "[TRUNCATED]", redactions


def _clean_files(related_files) -> list[str]:
    out = []
    seen = set()
    for raw in related_files or ():
        if not isinstance(raw, (str, Path, PurePosixPath)):
            continue
        text = str(raw).replace("\\", "/").strip()
        while text.startswith("./"):
            text = text[2:]
        if not text or len(text) > 512 or any(ord(ch) < 32 for ch in text):
            continue
        path_part = text.rsplit(":", 1)[0] if re.fullmatch(r".+:[1-9][0-9]*", text) else text
        posix = PurePosixPath(path_part)
        if posix.is_absolute() or ".." in posix.parts or not posix.parts:
            continue
        if is_sensitive_file(path_part):
            continue
        cleaned = posix.as_posix() + (text[len(path_part):] if text != path_part else "")
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
            if len(out) >= MAX_EVENT_FILES:
                break
    return out


def _clean_keywords(keywords) -> tuple[list[str], int]:
    out = []
    seen = set()
    redactions = 0
    for raw in keywords or ():
        if not isinstance(raw, str):
            continue
        cleaned, count = scrub_text(raw, limit=96)
        redactions += count
        cleaned = cleaned.strip().lower().removeprefix("#")
        if not cleaned or cleaned == "[redacted]" or REDACTED.lower() in cleaned:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
            if len(out) >= MAX_EVENT_KEYWORDS:
                break
    return out, redactions


def _merge_bounded(existing_json: str, incoming: list[str], limit: int) -> str:
    try:
        current = json.loads(existing_json) if existing_json else []
        if not isinstance(current, list):
            current = []
    except (ValueError, TypeError):
        current = []
    merged = [item for item in current if isinstance(item, str)]
    seen = set(merged)
    for item in incoming:
        if item in seen:
            merged.remove(item)
        else:
            seen.add(item)
        merged.append(item)
    if len(merged) > limit:
        merged = merged[-limit:]
    return json.dumps(merged, separators=(",", ":"), ensure_ascii=False)


def _durable_write(cx, *, durable: bool = True):
    if cx.in_transaction:
        return nullcontext()
    if durable and hasattr(db, "durable_write"):
        return db.durable_write(cx)
    if durable:
        return _fallback_durable_write(cx)
    return db.write(cx)


class _fallback_durable_write:
    def __init__(self, cx):
        self.cx = cx

    def __enter__(self):
        self.cx.execute("PRAGMA synchronous=FULL")
        self.cx.execute("BEGIN IMMEDIATE")
        return self.cx

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.cx.commit()
            else:
                self.cx.rollback()
        finally:
            try:
                self.cx.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.Error:
                pass
        return False


def _ensure_session(cx, session_id, *, agent="", project="", branch="", scope="*",
                    worktree="", started_at=None):
    if hasattr(db, "ensure_session_row"):
        db.ensure_session_row(
            cx, session_id,
            agent=agent, project=project, branch=branch,
            scope=scope, worktree=worktree, started_at=started_at,
        )
        return
    ts = time.time() if started_at is None else float(started_at)
    cx.execute(
        """INSERT OR IGNORE INTO session_records(
               session_id, agent, project, branch, scope, worktree, status,
               started_at, updated_at
           ) VALUES (?,?,?,?,?,?,?,?,?)""",
        (session_id, agent, project, branch, scope, worktree, "active", ts, ts),
    )


def _maybe_daily_backup(root_path: Path) -> None:
    if not (root_path / ".kge" / "memory.sqlite").is_file():
        return
    try:
        from . import backup
    except ImportError:
        return
    fn = getattr(backup, "maybe_daily_backup", None)
    if callable(fn):
        try:
            fn(root_path)
        except Exception as error:
            print(f"KGE: daily backup failed: {error}", file=sys.stderr)


def compute_dedup_key(
    session_id, event_type, *,
    tool_use_id="", turn_id="", timestamp_bucket=None,
    summary="", related_files=(), payload_hash="",
) -> str:
    """Compute a stable SHA-256 deduplication key for a session event."""
    canonical = {
        "session_id": str(session_id),
        "event_type": str(event_type),
        "tool_use_id": str(tool_use_id or ""),
        "turn_id": str(turn_id or ""),
        "timestamp_bucket": timestamp_bucket,
        "summary": str(summary or ""),
        "related_files": sorted(set(str(item) for item in (related_files or ()))),
        "payload_hash": str(payload_hash or ""),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def record_event(
    cx, root, session_id, event_type, *,
    summary="", payload=None, related_files=(), keywords=(),
    task="", agent="", branch=None, scope=None,
    dedup_key=None, tool_use_id="", turn_id="",
    timestamp=None, durable=True, auto_backup=True,
) -> dict:
    """Persist a privacy-filtered, deduplicated event into session_events."""
    if not isinstance(session_id, str) or not (session_id := session_id.strip()) or len(session_id) > 128:
        raise ValueError("Invalid session_id")
    if not isinstance(event_type, str) or not _EVENT_TYPE_RE.fullmatch(event_type := event_type.strip().lower()):
        raise ValueError(f"Invalid event_type: {event_type!r}")

    root_path = Path(root)
    ts = time.time() if timestamp is None else float(timestamp)
    branch_val = db.branch(root_path) if branch is None else str(branch)[:128]
    scope_val = db.work_scope(root_path) if scope is None else str(scope)[:128]

    clean_summary, redactions = scrub_text(summary, limit=MAX_EVENT_SUMMARY)
    clean_task, task_redactions = scrub_text(task, limit=128)
    clean_agent, agent_redactions = scrub_text(agent, limit=64)
    redactions += task_redactions + agent_redactions

    if payload is None:
        clean_payload = {}
    else:
        scrubbed_payload, payload_redactions = scrub_value(payload)
        redactions += payload_redactions
        clean_payload = scrubbed_payload if isinstance(scrubbed_payload, dict) else {"value": scrubbed_payload}

    clean_files = _clean_files(related_files)
    clean_keywords, kw_redactions = _clean_keywords(keywords)
    redactions += kw_redactions

    payload_json = json.dumps(clean_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    files_json = json.dumps(clean_files, separators=(",", ":"), ensure_ascii=False)
    keywords_json = json.dumps(clean_keywords, separators=(",", ":"), ensure_ascii=False)
    payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()[:16]

    if dedup_key:
        key = str(dedup_key)
    else:
        bucket = None if (tool_use_id or turn_id) else int(ts // 60)
        key = compute_dedup_key(
            session_id, event_type,
            tool_use_id=tool_use_id,
            turn_id=turn_id,
            timestamp_bucket=bucket,
            summary=clean_summary,
            related_files=clean_files,
            payload_hash=payload_hash,
        )
    event_id = "evt_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]

    inserted = False
    with _durable_write(cx, durable=durable):
        _ensure_session(
            cx, session_id,
            agent=clean_agent,
            project=root_path.name,
            branch=branch_val,
            scope=scope_val,
            worktree=str(root_path),
            started_at=ts,
        )
        cursor = cx.execute(
            """INSERT OR IGNORE INTO session_events(
                   event_id, dedup_key, session_id, event_type, timestamp,
                   agent, branch, scope, task, related_files, keywords,
                   payload, summary_text
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                event_id, key, session_id, event_type, ts,
                clean_agent, branch_val, scope_val, clean_task,
                files_json, keywords_json, payload_json, clean_summary,
            ),
        )
        inserted = cursor.rowcount == 1
        if inserted:
            row = cx.execute(
                "SELECT files, keywords FROM session_records WHERE session_id=?",
                (session_id,),
            ).fetchone()
            merged_files = _merge_bounded(row["files"] if row else "[]", clean_files, MAX_SESSION_FILES)
            merged_keywords = _merge_bounded(row["keywords"] if row else "[]", clean_keywords, MAX_SESSION_KEYWORDS)
            cx.execute(
                """UPDATE session_records
                   SET event_count = event_count + 1,
                       updated_at = MAX(updated_at, ?),
                       files = ?,
                       keywords = ?,
                       agent = CASE WHEN agent = '' THEN ? ELSE agent END,
                       branch = CASE WHEN branch = '' THEN ? ELSE branch END
                   WHERE session_id = ?""",
                (ts, merged_files, merged_keywords, clean_agent, branch_val, session_id),
            )
        else:
            existing = cx.execute(
                "SELECT event_id FROM session_events WHERE dedup_key=?",
                (key,),
            ).fetchone()
            if existing:
                event_id = existing["event_id"]

    if auto_backup and inserted and durable and event_type != "capture_error" and not cx.in_transaction:
        _maybe_daily_backup(root_path)

    return {
        "event_id": event_id,
        "dedup_key": key,
        "inserted": inserted,
        "redactions": redactions,
    }


def detect_interrupted_sessions(
    cx, *, stale_after_seconds=3600, exclude_session_id=None, now=None,
) -> list[str]:
    """Mark stale active sessions as interrupted and append an interrupted event."""
    ts = time.time() if now is None else float(now)
    cutoff = ts - float(stale_after_seconds)
    if exclude_session_id:
        rows = cx.execute(
            """SELECT session_id, agent, branch, scope, updated_at
               FROM session_records
               WHERE status='active' AND ended_at IS NULL AND updated_at < ? AND session_id != ?
               ORDER BY updated_at ASC""",
            (cutoff, str(exclude_session_id)),
        ).fetchall()
    else:
        rows = cx.execute(
            """SELECT session_id, agent, branch, scope, updated_at
               FROM session_records
               WHERE status='active' AND ended_at IS NULL AND updated_at < ?
               ORDER BY updated_at ASC""",
            (cutoff,),
        ).fetchall()
    if not rows:
        return []

    affected = []
    with _durable_write(cx, durable=True):
        for row in rows:
            sid = row["session_id"]
            last_seen = float(row["updated_at"])
            updated = cx.execute(
                """UPDATE session_records
                   SET status='interrupted', incomplete_flag=1, updated_at=?
                   WHERE session_id=? AND status='active' AND ended_at IS NULL""",
                (ts, sid),
            )
            if updated.rowcount != 1:
                continue
            summary = f"Session interrupted after inactivity (last update {int(ts - last_seen)}s ago)"
            payload = {"reason": "stale_active", "last_updated_at": last_seen, "detected_at": ts}
            payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
            key = compute_dedup_key(
                sid, "interrupted",
                timestamp_bucket=int(last_seen),
                summary=summary,
            )
            event_id = "evt_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]
            cursor = cx.execute(
                """INSERT OR IGNORE INTO session_events(
                       event_id, dedup_key, session_id, event_type, timestamp,
                       agent, branch, scope, task, related_files, keywords,
                       payload, summary_text
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    event_id, key, sid, "interrupted", ts,
                    row["agent"], row["branch"], row["scope"], "",
                    "[]", "[]", payload_json, summary,
                ),
            )
            if cursor.rowcount == 1:
                cx.execute(
                    "UPDATE session_records SET event_count = event_count + 1 WHERE session_id=?",
                    (sid,),
                )
            affected.append(sid)
    return affected


def record_capture_failure(cx, root, session_id, stage, error) -> None:
    """Best-effort sanitized capture_error event plus visible stderr warning."""
    clean_stage, _ = scrub_text(str(stage or "unknown"), limit=64)
    error_type = type(error).__name__ if isinstance(error, BaseException) else "Error"
    clean_error, _ = scrub_text(str(error), limit=240)
    print(f"KGE: capture failure at {clean_stage}: {error_type}: {clean_error}", file=sys.stderr)
    if cx is None or not isinstance(session_id, str) or not session_id.strip():
        return
    try:
        record_event(
            cx, root, session_id.strip()[:128], "capture_error",
            summary=f"Capture error at {clean_stage}: {error_type}: {clean_error}",
            payload={"stage": clean_stage, "error_type": error_type, "message": clean_error},
            durable=True,
        )
    except Exception:
        pass
