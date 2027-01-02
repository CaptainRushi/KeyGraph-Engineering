"""Stdlib-only session search, timeline, memory history, and health diagnostics."""

from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import sqlite3
import time

try:
    from . import __version__, packer
except ImportError:  # pragma: no cover - standalone import fallback
    __version__ = None
    packer = None


DEFAULT_LIMIT = 15
MAX_LIMIT = 200
MAX_FTS_TERMS = 24
FTS_CANDIDATE_FLOOR = 200
FALLBACK_SCAN_LIMIT = 250
MAX_MATCHED_EVENTS = 3
SNIPPET_MAX_CHARS = 240

HEALTH_TABLES = (
    "session_records",
    "session_events",
    "checkpoint_revisions",
    "verification_history",
    "memory_revisions",
    "nodes",
    "work_checkpoints",
    "check_receipts",
)

_RELATIVE_UNITS = {
    "s": 1,
    "sec": 1,
    "secs": 1,
    "second": 1,
    "seconds": 1,
    "m": 60,
    "min": 60,
    "mins": 60,
    "minute": 60,
    "minutes": 60,
    "h": 3600,
    "hr": 3600,
    "hrs": 3600,
    "hour": 3600,
    "hours": 3600,
    "d": 86400,
    "day": 86400,
    "days": 86400,
    "w": 604800,
    "wk": 604800,
    "wks": 604800,
    "week": 604800,
    "weeks": 604800,
    "mo": 2592000,
    "month": 2592000,
    "months": 2592000,
    "y": 31536000,
    "yr": 31536000,
    "yrs": 31536000,
    "year": 31536000,
    "years": 31536000,
}

_RELATIVE_RE = re.compile(
    r"^(?:last\s+)?(\d+)\s*([a-z]+)(?:\s+ago)?$",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_ISO_DT_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?"
    r"(Z|[+-]\d{2}:?\d{2})?$",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[a-z0-9]+", re.ASCII)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "do", "for", "from",
    "had", "has", "have", "in", "into", "is", "it", "its", "of", "on", "or",
    "our", "so", "that", "the", "their", "then", "there", "this", "to", "was",
    "we", "were", "what", "when", "where", "which", "who", "will", "with",
})

_FILLER_WORDS = frozenset({
    "python", "state", "limit", "limits", "upgrade", "upgrades", "control", "offset",
    "cache", "cached", "headers", "header", "auto", "group", "groups", "key", "keys",
    "fix", "fixed", "fixing", "add", "added", "update", "updated", "use", "used", "using",
    "run", "running", "file", "files", "data", "check", "checks", "test", "tests",
    "error", "errors", "issue", "issues", "mode", "type", "types", "value", "values",
    "config", "code", "new", "old", "get", "set", "list", "read", "write", "make",
    "build", "load", "save", "call", "calls", "send", "open", "close", "how", "why",
    "long", "many", "stay", "still", "before", "after", "avoid", "avoiding", "keep",
    "keeping", "also", "just", "more", "most", "some", "any", "all", "each", "only",
    "same", "other", "than", "about", "over", "under", "between", "without", "within",
    "system", "service", "module", "helper", "handler", "feature", "change", "changes",
    "changed", "flow", "path", "name", "names", "size", "time", "times", "line", "lines",
    "item", "items", "entry", "entries", "step", "steps", "note", "notes", "task", "work",
    "does", "did", "can", "should", "would", "could", "allow", "handle", "handling",
    "prevent", "preventing", "stop", "stopping", "pass", "passing", "return", "returns",
    "returning", "store", "stored", "stores", "support", "default", "local", "non", "per",
    "via", "not", "yes", "input", "output", "strategy", "choice", "format",
})

FALLBACK_SIM_THRESHOLD = 0.28

_SUFFIXES = (
    ("ications", "y"),
    ("ication", "y"),
    ("ization", "iz"),
    ("ational", "at"),
    ("ations", "at"),
    ("ation", "at"),
    ("ments", ""),
    ("ment", ""),
    ("ness", ""),
    ("ities", "y"),
    ("ity", ""),
    ("ings", ""),
    ("ing", ""),
    ("ies", "y"),
    ("ied", "y"),
    ("ers", ""),
    ("ors", ""),
    ("ed", ""),
    ("es", ""),
    ("ly", ""),
    ("er", ""),
    ("or", ""),
    ("s", ""),
)

_RAW_SYNONYM_GROUPS = (
    ("auth", "login", "signin", "sign-in", "logout", "signout", "oauth", "jwt", "token",
     "sso", "credential", "credentials", "password", "passwd", "authenticate", "authentication",
     "authorize", "authorization", "identity", "rbac", "permission", "permissions", "access"),
    ("payment", "payments", "billing", "bill", "charge", "charges", "invoice", "invoices",
     "webhook", "webhooks", "stripe", "checkout", "refund", "refunds", "subscription",
     "payout", "payouts", "ledger", "receipt", "purchase", "paywall"),
    ("error", "errors", "bug", "bugs", "crash", "crashes", "fail", "failed", "failure",
     "failures", "exception", "exceptions", "traceback", "panic", "fault", "broken",
     "outage", "defect", "regression", "flaky", "timeout", "hang", "hung"),
    ("test", "tests", "testing", "spec", "specs", "verify", "verified", "verification",
     "check", "checks", "assert", "assertion", "pytest", "unittest", "coverage", "suite",
     "mock", "fixture", "lint", "validate", "validation"),
    ("cache", "caching", "memo", "memoize", "memoization", "ttl", "evict", "eviction",
     "invalidate", "invalidation", "redis", "buffer", "lru"),
    ("db", "database", "sqlite", "sqlite3", "sql", "schema", "migration", "migrate",
     "migrated", "table", "tables", "index", "indexes", "postgres", "wal", "fts", "fts5"),
    ("backup", "backups", "restore", "restored", "snapshot", "snapshots", "archive",
     "dump", "rollback", "recovery", "recover", "prune", "retention"),
    ("search", "find", "lookup", "recall", "rank", "ranking", "bm25", "relevance",
     "filter", "query", "discover"),
    ("deploy", "deployment", "release", "build", "ship", "rollout", "docker", "container",
     "config", "configuration", "env", "environment"),
    ("perf", "performance", "slow", "latency", "fast", "speed", "optimize", "optimization",
     "benchmark", "p95", "memory", "leak", "cpu", "profile"),
    ("retry", "retries", "backoff", "rate", "ratelimit", "throttle", "circuit", "breaker",
     "queue", "worker", "async", "job", "background"),
    ("security", "secret", "secrets", "redact", "redacted", "scrub", "scrubbed", "sanitize",
     "vuln", "vulnerability", "chmod", "xss", "sqli", "injection", "csrf", "token"),
    ("git", "branch", "commit", "merge", "rebase", "worktree", "diff", "patch", "stash",
     "conflict"),
    ("hook", "hooks", "event", "events", "capture", "trigger", "listener", "callback",
     "middleware", "handler", "plugin"),
    ("doc", "docs", "readme", "guide", "comment", "changelog", "contract", "design",
     "architecture"),
    ("refactor", "cleanup", "rename", "split", "extract", "simplify", "dedup", "deduplicate"),
    ("api", "endpoint", "route", "request", "response", "http", "rest", "rpc", "mcp",
     "cli", "server", "client", "socket", "daemon"),
    ("lock", "locking", "deadlock", "race", "concurrent", "concurrency", "mutex", "flock",
     "atomic", "sync"),
    ("log", "logging", "debug", "trace", "metric", "metrics", "monitor", "health",
     "doctor", "diagnostic", "diagnostics", "audit"),
    ("checkpoint", "checkpoints", "handoff", "resume", "pause", "paused", "progress",
     "pending", "blocker", "blockers", "task", "todo", "plan"),
    ("history", "timeline", "revision", "revisions", "version", "audit", "chronological"),
    ("file", "files", "path", "paths", "dir", "directory", "symlink", "filesystem"),
)


def _stem(word):
    if len(word) <= 3 or word.isdigit():
        return word
    for suffix, repl in _SUFFIXES:
        if word.endswith(suffix):
            candidate = word[:-len(suffix)] + repl
            if len(candidate) >= 3:
                return candidate
    return word


def _build_synonym_tables():
    term_to_groups = {}
    group_terms = []
    for gid, raw_group in enumerate(_RAW_SYNONYM_GROUPS):
        expanded = set()
        for word in raw_group:
            low = word.lower()
            parts = _WORD_RE.findall(low)
            expanded.add(low)
            expanded.add(_stem(low))
            for part in parts:
                if len(part) >= 2:
                    expanded.add(part)
                    expanded.add(_stem(part))
        frozen_group = frozenset(t for t in expanded if len(t) >= 2)
        group_terms.append(frozen_group)
        for token in frozen_group:
            term_to_groups.setdefault(token, set()).add(gid)
    return (
        {k: frozenset(v) for k, v in term_to_groups.items()},
        tuple(group_terms),
    )


_TERM_SYNONYM_GROUPS, _SYNONYM_GROUP_TERMS = _build_synonym_tables()


def _now_ts(now=None):
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.timestamp()
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return float(now)
    raise ValueError(f"Invalid reference timestamp: {now!r}")


def parse_date_filter(value, *, now=None):
    """Parse a date/time filter string into a (start_ts, end_ts) UTC epoch tuple.

    Supported formats:
      - None / "" / "all" / "*" -> (None, None)
      - epoch int/float -> (float(value), None)
      - "today", "yesterday", "now"
      - relative durations: "last 7d", "7d", "24h", "last 30d", "2w", "7d ago"
      - ISO date: "YYYY-MM-DD"
      - ISO datetime: "YYYY-MM-DDTHH:MM:SS[Z|+00:00]" (or space separator)
    """
    if value is None:
        return (None, None)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            raise ValueError(f"Invalid date filter: {value!r}")
        return (float(value), None)
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return (dt.timestamp(), None)
    if not isinstance(value, str):
        raise ValueError(f"Invalid date filter: {value!r}")

    text = value.strip()
    if not text or text.lower() in ("all", "*"):
        return (None, None)

    now_val = _now_ts(now)
    now_dt = datetime.fromtimestamp(now_val, tz=timezone.utc)
    day_start = datetime(now_dt.year, now_dt.month, now_dt.day, tzinfo=timezone.utc)
    low = " ".join(text.lower().split())

    if low == "now":
        return (now_val, now_val)
    if low == "today":
        return (day_start.timestamp(), (day_start + timedelta(days=1)).timestamp() - 1e-6)
    if low == "yesterday":
        y_start = day_start - timedelta(days=1)
        return (y_start.timestamp(), day_start.timestamp() - 1e-6)

    rel = _RELATIVE_RE.match(low)
    if rel:
        amount = int(rel.group(1))
        unit = rel.group(2)
        seconds = _RELATIVE_UNITS.get(unit)
        if seconds is None:
            raise ValueError(f"Unsupported relative date unit in {value!r}")
        target = now_val - amount * seconds
        if low.endswith(" ago"):
            return (target, target)
        return (target, now_val)

    iso_date = _ISO_DATE_RE.match(text)
    if iso_date:
        year, month, day = (int(iso_date.group(i)) for i in (1, 2, 3))
        start = datetime(year, month, day, tzinfo=timezone.utc)
        end = start + timedelta(days=1)
        return (start.timestamp(), end.timestamp() - 1e-6)

    iso_dt = _ISO_DT_RE.match(text)
    if iso_dt:
        year, month, day, hour, minute = (int(iso_dt.group(i)) for i in (1, 2, 3, 4, 5))
        second = int(iso_dt.group(6) or 0)
        frac = iso_dt.group(7) or ""
        micro = int(frac.ljust(6, "0")) if frac else 0
        tz_str = iso_dt.group(8)
        if not tz_str or tz_str.upper() == "Z":
            tz = timezone.utc
        else:
            sign = 1 if tz_str[0] == "+" else -1
            digits = tz_str[1:].replace(":", "")
            tz = timezone(timedelta(hours=sign * int(digits[:2]), minutes=sign * int(digits[2:])))
        dt = datetime(year, month, day, hour, minute, second, micro, tzinfo=tz)
        return (dt.timestamp(), None)

    raise ValueError(f"Invalid date filter: {value!r}")


def _resolve_time_bounds(since=None, until=None, *, now=None):
    since_ts = None
    until_ts = None
    if since is not None and since != "":
        since_ts = parse_date_filter(since, now=now)[0]
    if until is not None and until != "":
        u_start, u_end = parse_date_filter(until, now=now)
        until_ts = u_end if u_end is not None else u_start
    return since_ts, until_ts


def _json_list(raw):
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw]
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if isinstance(parsed, list):
        return [str(x) for x in parsed]
    return []


def _json_obj(raw, default=None):
    if raw is None or raw == "":
        return {} if default is None else default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {} if default is None else default


def _json_maybe(raw):
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def _est_tokens(text):
    if not text:
        return 0
    if packer is not None:
        return packer.est_tokens(text)
    return max(1, (len(text) + 3) // 4)


def _normalize_keyword(value):
    return str(value or "").strip().lower().lstrip("#")


def _normalize_path(value):
    return str(value or "").strip().replace("\\", "/")


def _path_matches(candidate, target_norm):
    if not candidate or not target_norm:
        return False
    cand = _normalize_path(candidate)
    cand_base = cand.rsplit(":", 1)[0] if re.search(r":[1-9][0-9]*$", cand) else cand
    tgt_base = target_norm.rsplit(":", 1)[0] if re.search(r":[1-9][0-9]*$", target_norm) else target_norm
    return (
        cand.casefold() == target_norm.casefold()
        or cand_base.casefold() == tgt_base.casefold()
    )


def _clamp_limit(limit, default=DEFAULT_LIMIT, maximum=MAX_LIMIT):
    if limit is None:
        return default
    return max(1, min(int(limit), maximum))


def _clamp_offset(offset):
    if offset is None:
        return 0
    return max(0, int(offset))


def _fts_quote(term):
    cleaned = _CTRL_RE.sub(" ", str(term)).strip()
    if not cleaned:
        return ""
    return '"' + cleaned.replace('"', '""') + '"'


def _extract_fts_terms(query):
    """Extract safe searchable tokens from raw user query text."""
    cleaned = _CTRL_RE.sub(" ", str(query or ""))
    raw_tokens = []
    sub_tokens = []
    seen_raw = set()
    seen_sub = set()
    for part in cleaned.split():
        # Strip leading/trailing punctuation except preserve internal structure for phrase lookup.
        stripped = part.strip(".,;:!?()[]{}<>\"'`@#$%^&*+=~|\\/").strip()
        # Keep hash-stripped version for keyword slug queries like "#auth:retry"
        if part.startswith("#"):
            stripped = part.lstrip("#").strip(".,;:!?()[]{}<>\"'`@$%^&*+=~|\\/").strip()
        if any(ch.isalnum() for ch in stripped):
            key = stripped.lower()
            if key not in seen_raw:
                seen_raw.add(key)
                raw_tokens.append(stripped)
        for word in _WORD_RE.findall(part.lower()):
            if word and word not in seen_sub:
                seen_sub.add(word)
                sub_tokens.append(word)
    return raw_tokens[:MAX_FTS_TERMS], sub_tokens[:MAX_FTS_TERMS]


def _build_fts_expr(terms, *, op="AND", column=None):
    quoted = []
    seen = set()
    for term in terms:
        q = _fts_quote(term)
        if not q or q in seen:
            continue
        seen.add(q)
        quoted.append(f"{column} : {q}" if column else q)
        if len(quoted) >= MAX_FTS_TERMS:
            break
    if not quoted:
        return ""
    sep = " OR " if op == "OR" else " "
    return sep.join(quoted)


def _safe_fts_query(cx, sql, params):
    try:
        return cx.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []


def _tokenize_for_sim(text):
    words = [w for w in _WORD_RE.findall(str(text or "").lower()) if len(w) >= 2 and w not in _STOPWORDS]
    stems = {_stem(w) for w in words}
    groups = set()
    for w in words:
        groups.update(_TERM_SYNONYM_GROUPS.get(w, ()))
        groups.update(_TERM_SYNONYM_GROUPS.get(_stem(w), ()))
    return set(words), stems, groups


def _char_trigrams(text):
    norm = " " + " ".join(_WORD_RE.findall(str(text or "").lower())) + " "
    if len(norm) < 3:
        return {norm} if norm.strip() else set()
    return {norm[i:i + 3] for i in range(len(norm) - 2)}


def _expand_synonym_terms(sub_tokens, limit=MAX_FTS_TERMS):
    gids = set()
    for tok in sub_tokens:
        if tok in _STOPWORDS or len(tok) < 2:
            continue
        gids.update(_TERM_SYNONYM_GROUPS.get(tok, ()))
        gids.update(_TERM_SYNONYM_GROUPS.get(_stem(tok), ()))
    expanded = []
    seen = set(sub_tokens)
    for gid in sorted(gids):
        for term in sorted(_SYNONYM_GROUP_TERMS[gid]):
            if term not in seen and term.isalnum() and len(term) >= 3:
                seen.add(term)
                expanded.append(term)
                if len(expanded) >= limit:
                    return expanded
    return expanded


def _row_doc_text(row):
    return " ".join((
        row["goal"] or "",
        row["summary"] or "",
        row["next_action"] or "",
        row["pending_work"] or "",
        row["labels"] or "",
        row["keywords"] or "",
        row["files"] or "",
    ))


def _query_eval_terms(text):
    words = [w for w in _WORD_RE.findall(str(text or "").lower()) if len(w) >= 2 and w not in _STOPWORDS]
    all_stems = {_stem(w) for w in words}
    specific_words = [w for w in words if w not in _FILLER_WORDS]
    specific_stems = {_stem(w) for w in specific_words}
    return words, all_stems, specific_words, specific_stems


def _passes_relaxed_or_coverage(q_all_stems, q_specific_stems, doc_text):
    """Require meaningful multi-token coverage on relaxed FTS5 OR hits."""
    if not q_all_stems:
        return False
    d_words, d_stems, d_groups = _tokenize_for_sim(doc_text)
    if not d_stems:
        return False

    eval_stems = q_specific_stems if q_specific_stems else q_all_stems
    exact_hits = len(eval_stems & d_stems)
    covered = exact_hits
    for st in eval_stems:
        if st in d_stems:
            continue
        if _TERM_SYNONYM_GROUPS.get(st, frozenset()) & d_groups:
            covered += 1

    if len(eval_stems) >= 2:
        if exact_hits == 0 and covered < 2:
            return False
        if covered >= 2:
            return True
        return (exact_hits / len(eval_stems)) >= 0.5
    return covered >= 1


def _similarity_score(q_words, q_stems, q_groups, q_trigrams, doc_text, *, q_eval_stems=None):
    d_words, d_stems, d_groups = _tokenize_for_sim(doc_text)
    if not d_words and not q_trigrams:
        return 0.0
    eval_stems = q_eval_stems if q_eval_stems else q_stems
    if not eval_stems:
        return 0.0

    # Score coverage against ALL meaningful query tokens (not only synonym-group members).
    exact_hits = 0
    syn_hits = 0
    shared_groups = q_groups & d_groups
    for st in eval_stems:
        if st in d_stems:
            exact_hits += 1
        elif shared_groups and (_TERM_SYNONYM_GROUPS.get(st, frozenset()) & shared_groups):
            syn_hits += 1

    covered_count = exact_hits + syn_hits
    weighted_cov = (exact_hits + 0.80 * syn_hits) / len(eval_stems)
    word_jaccard = (len(q_words & d_words) / len(q_words | d_words)) if (q_words and d_words) else 0.0
    d_trigrams = _char_trigrams(doc_text[:400])
    tri_jaccard = (len(q_trigrams & d_trigrams) / len(q_trigrams | d_trigrams)) if (q_trigrams and d_trigrams) else 0.0
    tri_cov = (len(q_trigrams & d_trigrams) / len(q_trigrams)) if q_trigrams else 0.0

    # Suppress noise when zero meaningful terms match (except strong single-word typo match).
    if covered_count == 0:
        if len(eval_stems) == 1 and tri_jaccard >= 0.38:
            return min(0.999, tri_jaccard * 0.85 + tri_cov * 0.15)
        return 0.0

    # For 3+ meaningful query terms, never match on a single generic synonym/token alone.
    if len(eval_stems) >= 3 and covered_count < 2 and weighted_cov < 0.45:
        return 0.0

    syn_density = 0.0
    if shared_groups:
        matched_group_terms = set()
        for gid in shared_groups:
            matched_group_terms.update(d_words & _SYNONYM_GROUP_TERMS[gid])
        syn_density = min(1.0, len(matched_group_terms) / 5.0)

    score = max(
        weighted_cov * 0.65 + syn_density * 0.25 + word_jaccard * 0.15,
        weighted_cov * 0.60 + tri_cov * 0.25 + syn_density * 0.15,
    )
    return min(score, 0.999)


def _session_where(
    *,
    since_ts=None,
    until_ts=None,
    agent=None,
    branch=None,
    scope=None,
    file=None,
    keyword=None,
    label=None,
    status=None,
    event_type=None,
    alias="sr",
):
    clauses = []
    params = []
    if since_ts is not None:
        clauses.append(f"{alias}.updated_at >= ?")
        params.append(since_ts)
    if until_ts is not None:
        clauses.append(f"{alias}.updated_at <= ?")
        params.append(until_ts)
    if agent:
        clauses.append(f"LOWER({alias}.agent) = LOWER(?)")
        params.append(str(agent).strip())
    if branch is not None and branch != "":
        clauses.append(f"{alias}.branch = ?")
        params.append(str(branch))
    if scope is not None and scope != "":
        clauses.append(f"{alias}.scope = ?")
        params.append(str(scope))
    if status:
        clauses.append(f"{alias}.status = ?")
        params.append(str(status).strip().lower())
    if keyword:
        kw = _normalize_keyword(keyword)
        clauses.append(
            f"(EXISTS (SELECT 1 FROM json_each({alias}.keywords) WHERE LOWER(LTRIM(value, '#')) = ?) "
            f"OR EXISTS (SELECT 1 FROM session_events se_kw "
            f"WHERE se_kw.session_id = {alias}.session_id "
            f"AND EXISTS (SELECT 1 FROM json_each(se_kw.keywords) WHERE LOWER(LTRIM(value, '#')) = ?)))"
        )
        params.extend([kw, kw])
    if label:
        lb = str(label).strip().lower()
        clauses.append(
            f"EXISTS (SELECT 1 FROM json_each({alias}.labels) WHERE LOWER(value) = ?)"
        )
        params.append(lb)
    if file:
        norm_f = _normalize_path(file)
        clauses.append(
            f"(EXISTS (SELECT 1 FROM json_each({alias}.files) WHERE LOWER(REPLACE(value, '\\', '/')) = LOWER(?) "
            f"OR LOWER(REPLACE(value, '\\', '/')) LIKE LOWER(?)) "
            f"OR EXISTS (SELECT 1 FROM session_events se_fl "
            f"WHERE se_fl.session_id = {alias}.session_id "
            f"AND EXISTS (SELECT 1 FROM json_each(se_fl.related_files) "
            f"WHERE LOWER(REPLACE(value, '\\', '/')) = LOWER(?) "
            f"OR LOWER(REPLACE(value, '\\', '/')) LIKE LOWER(?))))"
        )
        like_line = norm_f + ":%"
        params.extend([norm_f, like_line, norm_f, like_line])
    if event_type:
        ev_clauses = [f"se_et.session_id = {alias}.session_id", "se_et.event_type = ?"]
        params.append(str(event_type).strip())
        if since_ts is not None:
            ev_clauses.append("se_et.timestamp >= ?")
            params.append(since_ts)
        if until_ts is not None:
            ev_clauses.append("se_et.timestamp <= ?")
            params.append(until_ts)
        clauses.append(
            f"EXISTS (SELECT 1 FROM session_events se_et WHERE {' AND '.join(ev_clauses)})"
        )
    return clauses, params


def _session_dict(
    row,
    *,
    score=0.0,
    match_type="filter",
    rank_tier=4,
    snippet="",
    matched_events=None,
    superseded=False,
    superseded_by=None,
):
    if not snippet:
        snippet = (row["summary"] or row["goal"] or row["next_action"] or "")[:SNIPPET_MAX_CHARS]
    return {
        "session_id": row["session_id"],
        "parent_session_id": row["parent_session_id"],
        "agent": row["agent"],
        "project": row["project"],
        "branch": row["branch"],
        "scope": row["scope"],
        "worktree": row["worktree"],
        "status": row["status"],
        "goal": row["goal"],
        "summary": row["summary"],
        "pending_work": _json_list(row["pending_work"]),
        "next_action": row["next_action"],
        "incomplete_flag": bool(row["incomplete_flag"]),
        "labels": _json_list(row["labels"]),
        "keywords": _json_list(row["keywords"]),
        "files": _json_list(row["files"]),
        "event_count": row["event_count"],
        "started_at": row["started_at"],
        "updated_at": row["updated_at"],
        "ended_at": row["ended_at"],
        "score": round(float(score), 4),
        "match_type": match_type,
        "rank_tier": rank_tier,
        "snippet": snippet,
        "matched_events": matched_events or [],
        "superseded": bool(superseded),
        "superseded_by": superseded_by,
    }


def _explicit_superseded(row):
    """Return (is_superseded, superseded_by) from explicit status or labels metadata."""
    labels = _json_list(row["labels"])
    is_sup = row["status"] == "archived"
    sup_by = None
    for lb in labels:
        low = lb.strip().lower()
        if low == "superseded":
            is_sup = True
        elif low.startswith("superseded_by:"):
            is_sup = True
            target = lb.split(":", 1)[1].strip()
            if target:
                sup_by = target
    return is_sup, sup_by


def _detect_superseded(cx, rows):
    """Identify superseded sessions via explicit labels/status, memory_revisions, or low-cardinality decision keywords."""
    if not rows:
        return {}

    result = {}
    kw_to_sids = {}
    for row in rows:
        sid = row["session_id"]
        is_sup, sup_by = _explicit_superseded(row)
        if is_sup:
            result[sid] = (True, sup_by)
        for raw_kw in _json_list(row["keywords"]):
            kw = _normalize_keyword(raw_kw)
            if kw:
                kw_to_sids.setdefault(kw, []).append(sid)

    if not kw_to_sids:
        return result

    all_kws = sorted(kw_to_sids.keys())

    # 1. Batched memory_revisions check (fast indexed lookup on mr_keyword_ts).
    # Only check keywords for candidates not already explicitly superseded.
    try:
        latest_rev = {}
        chunk_size = 200
        for i in range(0, len(all_kws), chunk_size):
            chunk = all_kws[i:i + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rev_rows = cx.execute(
                "SELECT LOWER(LTRIM(keyword, '#')) AS norm_kw, change_type, session_id, timestamp, id "
                "FROM memory_revisions "
                f"WHERE LOWER(LTRIM(keyword, '#')) IN ({placeholders}) "
                "ORDER BY timestamp DESC, id DESC",
                chunk,
            ).fetchall()
            for r in rev_rows:
                nkw = r["norm_kw"]
                if nkw not in latest_rev:
                    latest_rev[nkw] = r
        for row in rows:
            sid = row["session_id"]
            if sid in result:
                continue
            for raw_kw in _json_list(row["keywords"]):
                nkw = _normalize_keyword(raw_kw)
                rev = latest_rev.get(nkw)
                if not rev:
                    continue
                rev_sid = rev["session_id"] or ""
                if rev_sid and rev_sid != sid and (
                    rev["change_type"] in ("update", "delete", "archive", "revive")
                    or float(rev["timestamp"]) > float(row["updated_at"])
                ):
                    result[sid] = (True, rev_sid)
                    break
    except sqlite3.OperationalError:
        pass

    # 2. Implicit per-keyword superseding for low-cardinality scoped decision slugs
    # (avoids marking high-cardinality module tags like "mod:42" or broad words like "billing").
    if len(rows) <= 80:
        checked_kws = set()
        for row in rows:
            sid = row["session_id"]
            if sid in result:
                continue
            for raw_kw in _json_list(row["keywords"]):
                nkw = _normalize_keyword(raw_kw)
                if not nkw or nkw in checked_kws or (":" not in nkw and "-" not in nkw):
                    continue
                checked_kws.add(nkw)
                kw_expr = _build_fts_expr([nkw], column="keywords")
                if not kw_expr:
                    continue
                peers = _safe_fts_query(
                    cx,
                    "SELECT sr.session_id, sr.status, sr.labels, sr.keywords, sr.updated_at "
                    "FROM session_records_fts fts "
                    "JOIN session_records sr ON sr.rowid = fts.rowid "
                    "WHERE session_records_fts MATCH ? "
                    "ORDER BY sr.updated_at DESC, sr.session_id DESC LIMIT 6",
                    [kw_expr],
                )
                exact_peers = [
                    p for p in peers
                    if _has_exact_keyword(_json_list(p["keywords"]), nkw)
                ]
                if not (2 <= len(exact_peers) <= 4):
                    continue
                active_peers = [p for p in exact_peers if not _explicit_superseded(p)[0]]
                if not active_peers:
                    continue
                newest = max(active_peers, key=lambda p: (float(p["updated_at"]), p["session_id"]))
                newest_sid = newest["session_id"]
                for p in exact_peers:
                    psid = p["session_id"]
                    if psid != newest_sid and psid not in result:
                        result[psid] = (True, newest_sid)

    return result


def _has_exact_keyword(keywords, norm_query):
    if not norm_query:
        return False
    for kw in keywords:
        if _normalize_keyword(kw) == norm_query:
            return True
    return False


def _has_exact_file(files, norm_file):
    if not norm_file:
        return False
    for f in files:
        if _path_matches(f, norm_file):
            return True
    return False


def _find_exact_matches(cx, query, filter_clauses, filter_params, *, limit_candidates):
    """Find exact keyword and exact file matches quickly via FTS5 column filters."""
    norm_kw = _normalize_keyword(query)
    norm_file = _normalize_path(query)
    exact_kw_ids = {}
    exact_file_ids = {}
    where_sql = (" AND " + " AND ".join(filter_clauses)) if filter_clauses else ""

    # 1) Exact keyword match on session_records and session_events
    kw_expr = _build_fts_expr([norm_kw], column="keywords") if norm_kw else ""
    if kw_expr:
        sql = (
            "SELECT sr.* FROM session_records_fts fts "
            "JOIN session_records sr ON sr.rowid = fts.rowid "
            f"WHERE session_records_fts MATCH ?{where_sql} "
            "ORDER BY sr.updated_at DESC LIMIT ?"
        )
        for row in _safe_fts_query(cx, sql, [kw_expr, *filter_params, limit_candidates]):
            if _has_exact_keyword(_json_list(row["keywords"]), norm_kw):
                exact_kw_ids[row["session_id"]] = row

        ev_sql = (
            "SELECT se.keywords AS ev_keywords, sr.session_id "
            "FROM session_events_fts fts "
            "JOIN session_events se ON se.rowid = fts.rowid "
            "JOIN session_records sr ON sr.session_id = se.session_id "
            f"WHERE session_events_fts MATCH ?{where_sql} "
            "ORDER BY se.timestamp DESC LIMIT ?"
        )
        for row in _safe_fts_query(cx, ev_sql, [kw_expr, *filter_params, limit_candidates]):
            sid = row["session_id"]
            if sid not in exact_kw_ids and _has_exact_keyword(_json_list(row["ev_keywords"]), norm_kw):
                exact_kw_ids[sid] = None

    # 2) Exact file path match on session_records and session_events
    if norm_file and ("/" in norm_file or "." in norm_file or ":" in norm_file):
        file_expr = _build_fts_expr([norm_file], column="files")
        if file_expr:
            sql = (
                "SELECT sr.* FROM session_records_fts fts "
                "JOIN session_records sr ON sr.rowid = fts.rowid "
                f"WHERE session_records_fts MATCH ?{where_sql} "
                "ORDER BY sr.updated_at DESC LIMIT ?"
            )
            for row in _safe_fts_query(cx, sql, [file_expr, *filter_params, limit_candidates]):
                sid = row["session_id"]
                if sid not in exact_kw_ids and _has_exact_file(_json_list(row["files"]), norm_file):
                    exact_file_ids[sid] = row

        ev_file_expr = _build_fts_expr([norm_file], column="related_files")
        if ev_file_expr:
            ev_sql = (
                "SELECT se.related_files AS ev_files, sr.* "
                "FROM session_events_fts fts "
                "JOIN session_events se ON se.rowid = fts.rowid "
                "JOIN session_records sr ON sr.session_id = se.session_id "
                f"WHERE session_events_fts MATCH ?{where_sql} "
                "ORDER BY se.timestamp DESC LIMIT ?"
            )
            for row in _safe_fts_query(cx, ev_sql, [ev_file_expr, *filter_params, limit_candidates]):
                sid = row["session_id"]
                if sid not in exact_kw_ids and sid not in exact_file_ids:
                    if _has_exact_file(_json_list(row["ev_files"]), norm_file):
                        exact_file_ids[sid] = None

    # Hydrate any session_ids discovered via session_events only.
    missing_ids = [sid for sid, row in {**exact_kw_ids, **exact_file_ids}.items() if row is None]
    if missing_ids:
        placeholders = ",".join("?" for _ in missing_ids)
        rows = cx.execute(
            f"SELECT * FROM session_records WHERE session_id IN ({placeholders})",
            missing_ids,
        ).fetchall()
        by_id = {r["session_id"]: r for r in rows}
        for sid in list(exact_kw_ids):
            if exact_kw_ids[sid] is None:
                if sid in by_id:
                    exact_kw_ids[sid] = by_id[sid]
                else:
                    del exact_kw_ids[sid]
        for sid in list(exact_file_ids):
            if exact_file_ids[sid] is None:
                if sid in by_id:
                    exact_file_ids[sid] = by_id[sid]
                else:
                    del exact_file_ids[sid]

    return exact_kw_ids, exact_file_ids


def _fetch_fts_candidates(cx, expr, filter_clauses, filter_params, *, limit_candidates):
    """Run FTS5 bm25() across session_records_fts and session_events_fts."""
    where_sql = (" AND " + " AND ".join(filter_clauses)) if filter_clauses else ""
    sr_scores = {}
    sr_rows = {}
    ev_scores = {}
    ev_hits = {}

    sr_sql = (
        "SELECT sr.*, bm25(session_records_fts, 4.0, 2.0, 1.5, 1.0, 1.0, 1.5, 3.0, 2.0) AS rank "
        "FROM session_records_fts "
        "JOIN session_records sr ON sr.rowid = session_records_fts.rowid "
        f"WHERE session_records_fts MATCH ?{where_sql} "
        "ORDER BY rank ASC, sr.updated_at DESC LIMIT ?"
    )
    for row in _safe_fts_query(cx, sr_sql, [expr, *filter_params, limit_candidates]):
        sid = row["session_id"]
        bm = max(0.0, -float(row["rank"]))
        sr_scores[sid] = bm
        sr_rows[sid] = row

    ev_sql = (
        "SELECT se.session_id, se.event_id, se.event_type, se.timestamp, se.summary_text, "
        "bm25(session_events_fts, 1.0, 1.0, 1.5, 2.0, 3.0, 1.5) AS rank "
        "FROM session_events_fts "
        "JOIN session_events se ON se.rowid = session_events_fts.rowid "
        "JOIN session_records sr ON sr.session_id = se.session_id "
        f"WHERE session_events_fts MATCH ?{where_sql} "
        "ORDER BY rank ASC, se.timestamp DESC LIMIT ?"
    )
    for row in _safe_fts_query(cx, ev_sql, [expr, *filter_params, limit_candidates * 2]):
        sid = row["session_id"]
        bm = max(0.0, -float(row["rank"]))
        if sid not in ev_scores or bm > ev_scores[sid]:
            ev_scores[sid] = bm
        hits = ev_hits.setdefault(sid, [])
        if len(hits) < MAX_MATCHED_EVENTS:
            hits.append({
                "event_id": row["event_id"],
                "event_type": row["event_type"],
                "timestamp": row["timestamp"],
                "summary": (row["summary_text"] or "")[:SNIPPET_MAX_CHARS],
            })

    missing_ids = [sid for sid in ev_scores if sid not in sr_rows]
    if missing_ids:
        placeholders = ",".join("?" for _ in missing_ids)
        for row in cx.execute(
            f"SELECT * FROM session_records WHERE session_id IN ({placeholders})",
            missing_ids,
        ).fetchall():
            sr_rows[row["session_id"]] = row

    combined = {}
    for sid, row in sr_rows.items():
        s_bm = sr_scores.get(sid, 0.0)
        e_bm = ev_scores.get(sid, 0.0)
        # Reward sessions that match both record and events, keeping bm25 dominance.
        score = max(s_bm, e_bm * 0.9) + 0.15 * min(s_bm, e_bm)
        combined[sid] = (row, score, ev_hits.get(sid, []))
    return combined


def _apply_token_budget(items, max_tokens):
    if max_tokens is None:
        return items, False
    budget = int(max_tokens)
    if budget <= 0:
        return [], bool(items)

    kept = []
    used = 0
    truncated = False
    for idx, item in enumerate(items):
        rendered = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
        cost = _est_tokens(rendered)
        if used + cost <= budget:
            kept.append(item)
            used += cost
            continue
        truncated = True
        if idx == 0 and budget >= 16:
            trimmed = dict(item)
            trimmed["matched_events"] = []
            trimmed["pending_work"] = trimmed["pending_work"][:2]
            trimmed["files"] = trimmed["files"][:3]
            trimmed["keywords"] = trimmed["keywords"][:4]
            trimmed["labels"] = trimmed["labels"][:3]
            max_chars = max(16, (budget - 40) * 2)
            for field in ("summary", "goal", "next_action", "snippet"):
                if trimmed.get(field) and len(trimmed[field]) > max_chars:
                    trimmed[field] = trimmed[field][: max(0, max_chars - 3)] + "..."
            kept.append(trimmed)
        break
    return kept, truncated


def search_sessions(
    cx,
    query="",
    *,
    since=None,
    until=None,
    agent=None,
    branch=None,
    scope=None,
    file=None,
    keyword=None,
    label=None,
    status=None,
    event_type=None,
    include_superseded=False,
    limit=DEFAULT_LIMIT,
    offset=0,
    max_tokens=None,
):
    """Search persistent session records and events with exact, FTS5, and fallback ranking.

    Ranking priority:
      1. Exact keyword slug match (rank_tier=0)
      2. Exact file path match (rank_tier=1)
      3. FTS5 bm25() relevance across session_records_fts & session_events_fts (rank_tier=2)
      4. Pure-stdlib synonym/stem/trigram similarity fallback (rank_tier=3)
      5. Recency tiebreaker (updated_at DESC)

    Superseded sessions (explicitly labeled/archived, replaced in memory_revisions, or
    older low-cardinality scoped-keyword peers) are excluded when include_superseded=False
    and demoted/flagged when include_superseded=True.
    """
    limit = _clamp_limit(limit)
    offset = _clamp_offset(offset)
    since_ts, until_ts = _resolve_time_bounds(since, until)
    filter_clauses, filter_params = _session_where(
        since_ts=since_ts,
        until_ts=until_ts,
        agent=agent,
        branch=branch,
        scope=scope,
        file=file,
        keyword=keyword,
        label=label,
        status=status,
        event_type=event_type,
        alias="sr",
    )
    stripped = str(query or "").strip()

    # Pure filter mode (no search query)
    if not stripped:
        if not include_superseded and not status:
            filter_clauses.append("sr.status != 'archived'")
            filter_clauses.append(
                "NOT EXISTS (SELECT 1 FROM json_each(sr.labels) "
                "WHERE LOWER(value) = 'superseded' OR LOWER(value) LIKE 'superseded_by:%')"
            )
        where_sql = (" WHERE " + " AND ".join(filter_clauses)) if filter_clauses else ""
        total = cx.execute(
            f"SELECT COUNT(*) FROM session_records sr{where_sql}",
            filter_params,
        ).fetchone()[0]
        rows = cx.execute(
            f"SELECT sr.* FROM session_records sr{where_sql} "
            "ORDER BY sr.updated_at DESC, sr.session_id ASC LIMIT ? OFFSET ?",
            [*filter_params, limit, offset],
        ).fetchall()
        sup_map = _detect_superseded(cx, rows) if rows else {}
        results = []
        for row in rows:
            is_sup, sup_by = sup_map.get(row["session_id"], (False, None))
            if is_sup and not include_superseded and not status:
                continue
            results.append(
                _session_dict(
                    row,
                    score=0.0,
                    match_type="filter",
                    rank_tier=4,
                    superseded=is_sup,
                    superseded_by=sup_by,
                )
            )
        results, truncated = _apply_token_budget(results, max_tokens)
        return {
            "query": query,
            "results": results,
            "total": total,
            "mode": "filter",
            "limit": limit,
            "offset": offset,
            "truncated": truncated,
        }

    where_sql = (" WHERE " + " AND ".join(filter_clauses)) if filter_clauses else ""
    cand_limit = max(FTS_CANDIDATE_FLOOR, (offset + limit) * 4)
    raw_tokens, sub_tokens = _extract_fts_terms(stripped)
    q_all_words, q_all_stems, q_specific_words, q_specific_stems = _query_eval_terms(stripped)
    q_eval_stems = q_specific_stems if q_specific_stems else q_all_stems

    # Map session_id -> (rank_tier, score, row, match_type, matched_events)
    ranked = {}
    has_exact = False
    has_fts = False
    has_fallback = False

    # 1 & 2: Exact keyword and exact file matches
    exact_kw, exact_file = _find_exact_matches(
        cx, stripped, filter_clauses, filter_params, limit_candidates=cand_limit
    )
    for sid, row in exact_kw.items():
        ranked[sid] = (0, 100.0, row, "exact_keyword", [])
        has_exact = True
    for sid, row in exact_file.items():
        if sid not in ranked:
            ranked[sid] = (1, 50.0, row, "exact_file", [])
            has_exact = True

    # 3: FTS5 bm25() primary search (AND across terms, then gated relaxed OR if needed)
    and_expr = _build_fts_expr(raw_tokens, op="AND")
    if and_expr:
        fts_hits = _fetch_fts_candidates(
            cx, and_expr, filter_clauses, filter_params, limit_candidates=cand_limit
        )
        for sid, (row, score, ev_hits) in fts_hits.items():
            has_fts = True
            if sid in ranked:
                tier, base_score, r_row, m_type, _ = ranked[sid]
                ranked[sid] = (tier, base_score + score, r_row, m_type, ev_hits)
            else:
                ranked[sid] = (2, score, row, "fts5", ev_hits)

    # Dotfile queries (e.g. ".env.local") are literal filenames; never expand via
    # filler-dropped relaxed OR or synonym fallback (which turns "env" into "config").
    is_dotfile_query = bool(re.match(r"^\.[A-Za-z0-9][A-Za-z0-9._-]*$", stripped))

    # Relaxed FTS5 OR if strict AND returned fewer than requested window
    if not is_dotfile_query and len(ranked) < offset + limit and (len(sub_tokens) > 1 or sub_tokens != [t.lower() for t in raw_tokens]):
        or_terms = q_specific_words if q_specific_words else (sub_tokens or raw_tokens)
        or_expr = _build_fts_expr(or_terms, op="OR")
        if or_expr and or_expr != and_expr:
            fts_or_hits = _fetch_fts_candidates(
                cx, or_expr, filter_clauses, filter_params, limit_candidates=cand_limit
            )
            for sid, (row, score, ev_hits) in fts_or_hits.items():
                if sid in ranked:
                    has_fts = True
                    tier, base_score, r_row, m_type, prev_ev = ranked[sid]
                    ranked[sid] = (
                        tier,
                        max(base_score, base_score if tier < 2 else score * 0.8),
                        r_row,
                        m_type,
                        prev_ev or ev_hits,
                    )
                    continue
                ev_text = " ".join(e.get("summary", "") for e in ev_hits)
                doc_text = _row_doc_text(row) + (" " + ev_text if ev_text else "")
                if _passes_relaxed_or_coverage(q_all_stems, q_specific_stems, doc_text):
                    has_fts = True
                    ranked[sid] = (2, score * 0.8, row, "fts5", ev_hits)

    # 4: Semantic / synonym / stem / char-trigram fallback when fewer than limit hits
    if not is_dotfile_query and len(ranked) < offset + limit:
        q_words, q_stems, q_groups = _tokenize_for_sim(stripped)
        q_trigrams = _char_trigrams(stripped)
        fallback_rows = {}

        # Indexed FTS5 synonym expansion catches unfamiliar wording at any DB size.
        syn_base = q_specific_words if q_specific_words else sub_tokens
        syn_terms = _expand_synonym_terms(syn_base)
        if syn_terms:
            syn_expr = _build_fts_expr(syn_terms, op="OR")
            if syn_expr:
                syn_hits = _fetch_fts_candidates(
                    cx, syn_expr, filter_clauses, filter_params, limit_candidates=cand_limit
                )
                for sid, (row, _bm, _ev) in syn_hits.items():
                    if sid not in ranked:
                        fallback_rows[sid] = row

        # Also inspect a bounded recent window for typos / non-token overlap.
        recent_rows = cx.execute(
            f"SELECT sr.* FROM session_records sr{where_sql} "
            "ORDER BY sr.updated_at DESC LIMIT ?",
            [*filter_params, FALLBACK_SCAN_LIMIT],
        ).fetchall()
        for row in recent_rows:
            sid = row["session_id"]
            if sid not in ranked and sid not in fallback_rows:
                fallback_rows[sid] = row

        for sid, row in fallback_rows.items():
            doc_text = _row_doc_text(row)
            sim = _similarity_score(
                q_words,
                q_stems,
                q_groups,
                q_trigrams,
                doc_text,
                q_eval_stems=q_eval_stems,
            )
            if sim >= FALLBACK_SIM_THRESHOLD:
                ranked[sid] = (3, sim, row, "fallback", [])
                has_fallback = True

    # Detect superseded records across candidates (explicit, memory_revisions, or low-cardinality keyword peers).
    sup_map = _detect_superseded(cx, [item[2] for item in ranked.values()])
    explicit_archived_filter = bool(status and str(status).strip().lower() == "archived")
    filtered_items = []
    for tier, score, row, match_type, ev_hits in ranked.values():
        sid = row["session_id"]
        is_sup, sup_by = sup_map.get(sid, (False, None))
        if is_sup and not include_superseded and not explicit_archived_filter:
            continue
        filtered_items.append((1 if is_sup else 0, tier, score, row, match_type, ev_hits, is_sup, sup_by))

    # Sort: current before superseded, exact kw (0) -> exact file (1) -> FTS5 (2) -> fallback (3), score DESC, updated_at DESC
    ordered = sorted(
        filtered_items,
        key=lambda item: (item[0], item[1], -item[2], -float(item[3]["updated_at"]), item[3]["session_id"]),
    )
    total = len(ordered)
    page = ordered[offset:offset + limit]
    results = []
    for _sup_rank, tier, score, row, match_type, ev_hits, is_sup, sup_by in page:
        snippet = ""
        if ev_hits:
            snippet = ev_hits[0]["summary"]
        results.append(
            _session_dict(
                row,
                score=score,
                match_type=match_type,
                rank_tier=tier,
                snippet=snippet,
                matched_events=ev_hits,
                superseded=is_sup,
                superseded_by=sup_by,
            )
        )

    if has_exact and not has_fts and not has_fallback:
        mode = "exact"
    elif has_fts:
        mode = "fts5"
    elif has_fallback:
        mode = "fallback"
    elif has_exact:
        mode = "exact"
    else:
        mode = "fts5" if and_expr else "fallback"

    results, truncated = _apply_token_budget(results, max_tokens)
    return {
        "query": query,
        "results": results,
        "total": total,
        "mode": mode,
        "limit": limit,
        "offset": offset,
        "truncated": truncated,
    }


def search_memory_revisions(cx, query, *, store=None, limit=DEFAULT_LIMIT, offset=0):
    """Search memory_revisions_fts safely with quoted FTS5 terms."""
    limit = _clamp_limit(limit)
    offset = _clamp_offset(offset)
    clauses = []
    params = []
    if store is not None:
        if store not in ("sqlite", "yaml"):
            raise ValueError(f"Invalid store: {store!r}")
        clauses.append("mr.store = ?")
        params.append(store)

    stripped = str(query or "").strip()
    if not stripped:
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        total = cx.execute(
            f"SELECT COUNT(*) FROM memory_revisions mr{where_sql}",
            params,
        ).fetchone()[0]
        rows = cx.execute(
            f"SELECT mr.* FROM memory_revisions mr{where_sql} "
            "ORDER BY mr.timestamp DESC, mr.id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
    else:
        raw_tokens, _ = _extract_fts_terms(stripped)
        expr = _build_fts_expr(raw_tokens, op="AND")
        if not expr:
            return {"query": query, "revisions": [], "total": 0, "limit": limit, "offset": offset}
        where_sql = (" AND " + " AND ".join(clauses)) if clauses else ""
        rows_all = _safe_fts_query(
            cx,
            "SELECT mr.*, bm25(memory_revisions_fts) AS rank "
            "FROM memory_revisions_fts "
            "JOIN memory_revisions mr ON mr.rowid = memory_revisions_fts.rowid "
            f"WHERE memory_revisions_fts MATCH ?{where_sql} "
            "ORDER BY rank ASC, mr.timestamp DESC, mr.id DESC LIMIT ?",
            [expr, *params, max(FTS_CANDIDATE_FLOOR, (offset + limit) * 2)],
        )
        total = len(rows_all)
        rows = rows_all[offset:offset + limit]

    revisions = [
        {
            "id": row["id"],
            "store": row["store"],
            "keyword": row["keyword"],
            "scope": row["scope"],
            "change_type": row["change_type"],
            "previous": _json_maybe(row["previous_json"]),
            "new": _json_maybe(row["new_json"]),
            "reason": row["reason"],
            "session_id": row["session_id"],
            "event_id": row["event_id"],
            "agent": row["agent"],
            "timestamp": row["timestamp"],
        }
        for row in rows
    ]
    return {"query": query, "revisions": revisions, "total": total, "limit": limit, "offset": offset}


def session_timeline(
    cx,
    *,
    session_id=None,
    branch=None,
    agent=None,
    task=None,
    file=None,
    since=None,
    until=None,
    event_type=None,
    limit=50,
    offset=0,
):
    """Return a chronological stream across session_events, checkpoint_revisions, and verification_history."""
    limit = _clamp_limit(limit, default=50, maximum=500)
    offset = _clamp_offset(offset)
    since_ts, until_ts = _resolve_time_bounds(since, until)
    norm_file = _normalize_path(file) if file else ""
    et_filter = str(event_type).strip() if event_type else ""

    items = []
    # Fetch enough from each source to slice accurately after merge.
    fetch_cap = max(offset + limit, 100)

    # 1. session_events
    ev_clauses = []
    ev_params = []
    if session_id:
        ev_clauses.append("se.session_id = ?")
        ev_params.append(session_id)
    if branch is not None and branch != "":
        ev_clauses.append("se.branch = ?")
        ev_params.append(branch)
    if agent:
        ev_clauses.append("LOWER(se.agent) = LOWER(?)")
        ev_params.append(str(agent).strip())
    if task:
        ev_clauses.append("se.task = ?")
        ev_params.append(task)
    if since_ts is not None:
        ev_clauses.append("se.timestamp >= ?")
        ev_params.append(since_ts)
    if until_ts is not None:
        ev_clauses.append("se.timestamp <= ?")
        ev_params.append(until_ts)
    if et_filter:
        ev_clauses.append("se.event_type = ?")
        ev_params.append(et_filter)
    if norm_file:
        ev_clauses.append(
            "EXISTS (SELECT 1 FROM json_each(se.related_files) "
            "WHERE LOWER(REPLACE(value, '\\', '/')) = LOWER(?) "
            "OR LOWER(REPLACE(value, '\\', '/')) LIKE LOWER(?))"
        )
        ev_params.extend([norm_file, norm_file + ":%"])
    ev_where = (" WHERE " + " AND ".join(ev_clauses)) if ev_clauses else ""
    ev_total = cx.execute(f"SELECT COUNT(*) FROM session_events se{ev_where}", ev_params).fetchone()[0]
    ev_rows = cx.execute(
        f"SELECT se.* FROM session_events se{ev_where} "
        "ORDER BY se.timestamp ASC, se.event_id ASC LIMIT ?",
        [*ev_params, fetch_cap],
    ).fetchall()
    for row in ev_rows:
        items.append((
            float(row["timestamp"]),
            0,
            row["event_id"],
            {
                "source": "event",
                "id": row["event_id"],
                "event_type": row["event_type"],
                "timestamp": row["timestamp"],
                "session_id": row["session_id"],
                "agent": row["agent"],
                "branch": row["branch"],
                "scope": row["scope"],
                "task": row["task"],
                "files": _json_list(row["related_files"]),
                "keywords": _json_list(row["keywords"]),
                "summary": row["summary_text"],
                "payload": _json_obj(row["payload"]),
            },
        ))

    # 2. checkpoint_revisions
    chk_total = 0
    if not et_filter or et_filter == "checkpoint":
        chk_clauses = []
        chk_params = []
        if session_id:
            chk_clauses.append("cr.session_id = ?")
            chk_params.append(session_id)
        if branch is not None and branch != "":
            chk_clauses.append("cr.branch = ?")
            chk_params.append(branch)
        if agent:
            chk_clauses.append("LOWER(cr.agent) = LOWER(?)")
            chk_params.append(str(agent).strip())
        if task:
            chk_clauses.append("cr.task = ?")
            chk_params.append(task)
        if since_ts is not None:
            chk_clauses.append("cr.timestamp >= ?")
            chk_params.append(since_ts)
        if until_ts is not None:
            chk_clauses.append("cr.timestamp <= ?")
            chk_params.append(until_ts)
        if norm_file:
            chk_clauses.append(
                "EXISTS (SELECT 1 FROM json_each(cr.file_refs) "
                "WHERE LOWER(REPLACE(key, '\\', '/')) = LOWER(?) "
                "OR LOWER(REPLACE(key, '\\', '/')) LIKE LOWER(?))"
            )
            chk_params.extend([norm_file, norm_file + ":%"])
        chk_where = (" WHERE " + " AND ".join(chk_clauses)) if chk_clauses else ""
        chk_total = cx.execute(
            f"SELECT COUNT(*) FROM checkpoint_revisions cr{chk_where}",
            chk_params,
        ).fetchone()[0]
        chk_rows = cx.execute(
            f"SELECT cr.* FROM checkpoint_revisions cr{chk_where} "
            "ORDER BY cr.timestamp ASC, cr.id ASC LIMIT ?",
            [*chk_params, fetch_cap],
        ).fetchall()
        for row in chk_rows:
            file_refs = _json_obj(row["file_refs"], {})
            files = sorted(file_refs.keys()) if isinstance(file_refs, dict) else []
            summary_parts = [f"{row['task']} rev {row['revision']} ({row['status']})"]
            if row["goal"]:
                summary_parts.append(row["goal"])
            elif row["next_action"]:
                summary_parts.append(f"next: {row['next_action']}")
            items.append((
                float(row["timestamp"]),
                1,
                f"chk_{row['id']:010d}",
                {
                    "source": "checkpoint",
                    "id": f"chk_{row['id']}",
                    "checkpoint_id": row["id"],
                    "event_type": "checkpoint",
                    "timestamp": row["timestamp"],
                    "session_id": row["session_id"],
                    "agent": row["agent"],
                    "branch": row["branch"],
                    "scope": row["scope"],
                    "task": row["task"],
                    "revision": row["revision"],
                    "status": row["status"],
                    "files": files,
                    "keywords": [],
                    "summary": " - ".join(summary_parts)[:SNIPPET_MAX_CHARS],
                    "goal": row["goal"],
                    "progress": _json_list(row["progress"]),
                    "completed": _json_list(row["completed"]),
                    "failed_attempts": _json_list(row["failed_attempts"]),
                    "pending": _json_list(row["pending"]),
                    "next_action": row["next_action"],
                    "blockers": _json_list(row["blockers"]),
                    "references": _json_list(row["references_json"]),
                },
            ))

    # 3. verification_history
    ver_total = 0
    if not norm_file and (not et_filter or et_filter == "verification"):
        ver_clauses = []
        ver_params = []
        if session_id:
            ver_clauses.append("vh.session_id = ?")
            ver_params.append(session_id)
        if branch is not None and branch != "":
            ver_clauses.append("sr.branch = ?")
            ver_params.append(branch)
        if agent:
            ver_clauses.append("LOWER(COALESCE(sr.agent, '')) = LOWER(?)")
            ver_params.append(str(agent).strip())
        if task:
            ver_clauses.append("vh.task = ?")
            ver_params.append(task)
        if since_ts is not None:
            ver_clauses.append("vh.finished >= ?")
            ver_params.append(since_ts)
        if until_ts is not None:
            ver_clauses.append("vh.finished <= ?")
            ver_params.append(until_ts)
        ver_where = (" WHERE " + " AND ".join(ver_clauses)) if ver_clauses else ""
        ver_join = " LEFT JOIN session_records sr ON sr.session_id = vh.session_id"
        ver_total = cx.execute(
            f"SELECT COUNT(*) FROM verification_history vh{ver_join}{ver_where}",
            ver_params,
        ).fetchone()[0]
        ver_rows = cx.execute(
            "SELECT vh.*, COALESCE(sr.agent, '') AS sr_agent, COALESCE(sr.branch, '') AS sr_branch "
            f"FROM verification_history vh{ver_join}{ver_where} "
            "ORDER BY vh.finished ASC, vh.id ASC LIMIT ?",
            [*ver_params, fetch_cap],
        ).fetchall()
        for row in ver_rows:
            summary = f"{row['kind']} {row['label']}: {row['result']} (exit={row['exit_code']})"
            if row["reason"]:
                summary += f" - {row['reason']}"
            items.append((
                float(row["finished"]),
                2,
                f"ver_{row['id']:010d}",
                {
                    "source": "verification",
                    "id": f"ver_{row['id']}",
                    "verification_id": row["id"],
                    "invocation": row["invocation"],
                    "event_type": "verification",
                    "timestamp": row["finished"],
                    "session_id": row["session_id"],
                    "agent": row["sr_agent"],
                    "branch": row["sr_branch"],
                    "scope": row["scope"],
                    "task": row["task"],
                    "checkpoint_revision_id": row["checkpoint_revision_id"],
                    "kind": row["kind"],
                    "label": row["label"],
                    "result": row["result"],
                    "exit_code": row["exit_code"],
                    "reason": row["reason"],
                    "snapshot": row["snapshot"],
                    "files": [],
                    "keywords": [],
                    "summary": summary[:SNIPPET_MAX_CHARS],
                },
            ))

    items.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
    total = ev_total + chk_total + ver_total
    page = [entry[3] for entry in items[offset:offset + limit]]
    return {
        "events": page,
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def project_memory_history(cx, root, keyword, *, store=None, limit=25, offset=0):
    """Only inherit YAML revisions for a currently visible, unshadowed primary note."""
    from contextlib import closing
    from . import project_sessions

    local = memory_history(cx, keyword, store=store, limit=limit, offset=offset)
    if (local["total"] or store == "sqlite" or not project_sessions.enabled()
            or not (Path(root) / ".git").is_file()):
        return local
    try:
        from . import tools

        client = tools.for_root(root)
        if not client.shared:
            return local
        node = client.kge_get(keyword)
        if not node or node.get("source") != "primary":
            return local
        path = client.shared.directory / "memory.sqlite"
        if not path.is_file():
            return local
        with closing(project_sessions._connect(path)) as primary:
            primary.row_factory = sqlite3.Row
            primary.execute("BEGIN")
            # Never expose a private revision through a later public edit or its previous value.
            if primary.execute("""
                SELECT 1 FROM memory_revisions, json_each(new_json, '$.labels') AS label
                WHERE store='yaml' AND keyword=? AND label.value IN ('private','worktree-only') LIMIT 1
            """, (node["keyword"],)).fetchone():
                return local
            result = memory_history(primary, node["keyword"], store="yaml", limit=limit, offset=offset)
        for rev in result["revisions"]:
            for field in ("previous", "new"):
                value = rev[field]
                if isinstance(value, dict):
                    if project_sessions.PRIVATE.intersection(value.get("labels", ())):
                        return local
                    rev[field] = {k: value[k] for k in ("ok", "fail", "where", "score", "labels") if k in value}
                elif value is not None:
                    return local
            for field in ("session_id", "event_id"):
                rev.pop(field)
        return dict(result, source="primary")
    except (ImportError, OSError, RuntimeError, ValueError, sqlite3.Error):
        return local


def memory_history(cx, keyword, *, store=None, limit=25, offset=0):
    """Return revision history for a keyword (newest first) with parsed JSON dicts."""
    if not isinstance(keyword, str) or not keyword.strip():
        raise ValueError("keyword must be a non-empty string")
    raw_kw = keyword.strip()
    norm_kw = _normalize_keyword(raw_kw)
    limit = _clamp_limit(limit, default=25, maximum=500)
    offset = _clamp_offset(offset)

    clauses = ["(LOWER(LTRIM(keyword, '#')) = ? OR keyword = ?)"]
    params = [norm_kw, raw_kw]
    if store is not None:
        if store not in ("sqlite", "yaml"):
            raise ValueError(f"Invalid store: {store!r}; expected 'sqlite' or 'yaml'")
        clauses.append("store = ?")
        params.append(store)
    where_sql = " WHERE " + " AND ".join(clauses)

    total = cx.execute(
        f"SELECT COUNT(*) FROM memory_revisions{where_sql}",
        params,
    ).fetchone()[0]
    rows = cx.execute(
        f"SELECT * FROM memory_revisions{where_sql} "
        "ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()
    revisions = [
        {
            "id": row["id"],
            "store": row["store"],
            "keyword": row["keyword"],
            "scope": row["scope"],
            "change_type": row["change_type"],
            "previous": _json_maybe(row["previous_json"]),
            "new": _json_maybe(row["new_json"]),
            "reason": row["reason"],
            "session_id": row["session_id"],
            "event_id": row["event_id"],
            "agent": row["agent"],
            "timestamp": row["timestamp"],
        }
        for row in rows
    ]
    return {
        "keyword": norm_kw,
        "revisions": revisions,
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def _file_info(path):
    try:
        st = path.stat()
        return {"path": str(path), "exists": True, "size_bytes": st.st_size, "mtime": st.st_mtime}
    except OSError:
        return {"path": str(path), "exists": False, "size_bytes": 0, "mtime": None}


def _inspect_backups_dir(kge_dir):
    backups_dir = kge_dir / "backups"
    result = {
        "path": str(backups_dir),
        "exists": backups_dir.is_dir(),
        "count": 0,
        "latest_id": None,
        "latest_timestamp": None,
        "latest_age_seconds": None,
    }
    if not backups_dir.is_dir():
        return result

    snapshots = []
    try:
        for entry in backups_dir.iterdir():
            if not entry.is_dir():
                continue
            manifest_path = entry / "manifest.json"
            if not manifest_path.is_file() and not entry.name.startswith("snap-"):
                continue
            ts = None
            if manifest_path.is_file():
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    created = manifest.get("created_at")
                    if isinstance(created, (int, float)) and not isinstance(created, bool):
                        ts = float(created)
                    elif isinstance(created, str):
                        ts = parse_date_filter(created)[0]
                except (OSError, ValueError, TypeError):
                    ts = None
            if ts is None:
                try:
                    ts = entry.stat().st_mtime
                except OSError:
                    ts = 0.0
            snapshots.append((ts, entry.name))
    except OSError:
        return result

    result["count"] = len(snapshots)
    if snapshots:
        snapshots.sort(key=lambda item: (item[0], item[1]), reverse=True)
        latest_ts, latest_id = snapshots[0]
        result["latest_id"] = latest_id
        result["latest_timestamp"] = latest_ts
        result["latest_age_seconds"] = max(0.0, time.time() - latest_ts)
    return result


def _check_gitignore_backups(root_path):
    """Include Git local excludes when checking initialized projects."""
    if (root_path / ".git").exists():
        from . import backup

        return backup._check_gitignore(root_path)["backups_ignored"]
    patterns_root = (
        ".kge/backups",
        ".kge/backups/",
        "/.kge/backups",
        "/.kge/backups/",
        ".kge/backups/**",
        ".kge",
        ".kge/",
        "/.kge",
        "/.kge/",
    )
    candidates = [
        (root_path / ".gitignore", patterns_root),
        (root_path / ".kge" / ".gitignore", ("backups", "backups/", "/backups", "/backups/", "*")),
    ]
    for path, valid_lines in candidates:
        if not path.is_file():
            continue
        try:
            for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or line.startswith("!"):
                    continue
                if line in valid_lines:
                    return True
        except OSError:
            continue
    return False


def memory_health(cx, root):
    """Read-only diagnostics for SQLite integrity, history counts, backups, YAML, and gitignore."""
    root_path = Path(root)
    kge_dir = root_path / ".kge"
    db_path = kge_dir / "memory.sqlite"
    wal_path = kge_dir / "memory.sqlite-wal"
    shm_path = kge_dir / "memory.sqlite-shm"

    schema_version = cx.execute("PRAGMA user_version").fetchone()[0]
    journal_mode = cx.execute("PRAGMA journal_mode").fetchone()[0]
    qc_rows = cx.execute("PRAGMA quick_check").fetchall()
    qc_messages = [str(row[0]) for row in qc_rows]
    qc_ok = qc_messages == ["ok"]

    existing_tables = {
        row[0]
        for row in cx.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    counts = {}
    for table in HEALTH_TABLES:
        if table in existing_tables:
            counts[table] = cx.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        else:
            counts[table] = None

    incomplete_sessions = 0
    interrupted_sessions = 0
    active_sessions = 0
    if "session_records" in existing_tables:
        incomplete_sessions = cx.execute(
            "SELECT COUNT(*) FROM session_records WHERE incomplete_flag = 1"
        ).fetchone()[0]
        interrupted_sessions = cx.execute(
            "SELECT COUNT(*) FROM session_records WHERE status = 'interrupted'"
        ).fetchone()[0]
        active_sessions = cx.execute(
            "SELECT COUNT(*) FROM session_records WHERE status = 'active'"
        ).fetchone()[0]

    capture_error_events = 0
    if "session_events" in existing_tables:
        capture_error_events = cx.execute(
            "SELECT COUNT(*) FROM session_events WHERE event_type = 'capture_error'"
        ).fetchone()[0]

    db_info = _file_info(db_path)
    wal_info = _file_info(wal_path)
    shm_info = _file_info(shm_path)
    backups_info = _inspect_backups_dir(kge_dir)
    yaml_files = {
        "memory.yaml": _file_info(kge_dir / "memory.yaml"),
        "archive.yaml": _file_info(kge_dir / "archive.yaml"),
    }
    gitignore_ok = _check_gitignore_backups(root_path)

    warnings = []
    if not qc_ok:
        warnings.append(f"SQLite quick_check failed: {'; '.join(qc_messages[:3])}")
    if schema_version < 7:
        warnings.append(f"Schema version {schema_version} is older than v7")
    if interrupted_sessions > 0:
        warnings.append(f"{interrupted_sessions} interrupted session(s) recorded")
    if capture_error_events > 0:
        warnings.append(f"{capture_error_events} capture_error event(s) recorded")
    if backups_info["count"] == 0:
        warnings.append("No backups found in .kge/backups/")
    if not gitignore_ok:
        warnings.append(".gitignore does not cover .kge/backups/")
    if wal_info["size_bytes"] > 16 * 1024 * 1024:
        warnings.append(f"WAL file is large ({wal_info['size_bytes']} bytes)")

    return {
        "healthy": qc_ok and schema_version >= 7,
        "version": __version__,
        "schema_version": schema_version,
        "journal_mode": journal_mode,
        "quick_check": {"ok": qc_ok, "messages": qc_messages},
        "db": {
            "path": db_info["path"],
            "exists": db_info["exists"],
            "size_bytes": db_info["size_bytes"],
            "wal_exists": wal_info["exists"],
            "wal_size_bytes": wal_info["size_bytes"],
            "shm_exists": shm_info["exists"],
            "shm_size_bytes": shm_info["size_bytes"],
        },
        "counts": counts,
        "incomplete_sessions": incomplete_sessions,
        "interrupted_sessions": interrupted_sessions,
        "active_sessions": active_sessions,
        "capture_error_events": capture_error_events,
        "backups": backups_info,
        "yaml_files": yaml_files,
        "gitignore": {"backups_covered": gitignore_ok},
        "warnings": warnings,
    }
