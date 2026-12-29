"""Label normalization, taxonomy, deterministic auto-labeling, and filter parsing."""

from __future__ import annotations

import re

CORE_KINDS = ("invariant", "decision", "dead_end", "gotcha", "file_log")
DOMAIN_LABELS = (
    "security", "auth", "billing", "perf", "api", "migration", "ui", "pdf", "infra", "test", "config",
)
KNOWN_LABELS = frozenset((*CORE_KINDS, *DOMAIN_LABELS))
MAX_LABELS = 8
LABEL_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
FILTER_TOKEN = re.compile(
    r"(?:(?<=^)|(?<=[\s(\[{'\",]))(?:label|tag):([A-Za-z0-9][A-Za-z0-9_-]{0,31}(?:,[A-Za-z0-9][A-Za-z0-9_-]{0,31})*)(?=$|[\s)\]}'\".,;!?])",
    re.I,
)

_DECISION_CUE = re.compile(r"(?:^|\b)(?:decision|chose|chosen)\s*:", re.I)
_FAILURE_CUE = re.compile(r"(?:^|\b)(?:failure|failed|avoid|rejected|dead[- ]end|never)\b", re.I)
_MIGRATION_PATH = re.compile(r"(?:^|/)migrations?/|\.sql$", re.I)
_TEST_PATH = re.compile(r"(?:^|/)(?:tests?|__tests__|testing)/|(?:^|/)test_|[._](?:test|spec)\.[^.]+$", re.I)
_CONFIG_PATH = re.compile(r"(?:^|/)config/|(?:^|/)(?:next|vite|tsconfig|eslint|tailwind)\.config\.|\.toml$|\.ya?ml$", re.I)
_UI_PATH = re.compile(r"\.(?:css|scss|sass|less|tsx|jsx)$", re.I)
_API_PATH = re.compile(r"(?:^|/)api/|/route\.[jt]sx?$|\.(?:openapi|graphql)$", re.I)

_TERM_RULES = (
    ("security", re.compile(r"\b(?:hmac|rls|ssrf|csrf|oauth|secrets?|redact(?:ed|ion)?|paywall|xss|timingsafeequal)\b", re.I)),
    ("auth", re.compile(r"\b(?:auth|oauth|sign[- ]?in|login|clerk|jwt|session cookie|middleware)\b", re.I)),
    ("billing", re.compile(r"\b(?:webhooks?|checkout|payments?|billing|pricing|credits?|subscribers?)\b|\$\d", re.I)),
    ("perf", re.compile(r"\b(?:timeouts?|429|latency|bloat(?:ed)?|caches?|bundles?|backoff|throttle[d]?|memory|oom|ram)\b|\b\d+\s*(?:kb|mb)\b", re.I)),
    ("pdf", re.compile(r"\b(?:pdf|pdfkit|fontkit|glyphs?|subset|afm|monospace)\b", re.I)),
    ("migration", re.compile(r"\b(?:migrations?|postgres|rls|row[- ]level security)\b", re.I)),
    ("config", re.compile(r"\b(?:env(?:ironment)?|config(?:uration)?|publishable_key|node_env|feature flag)\b", re.I)),
    ("api", re.compile(r"\b(?:endpoints?|http\s*\d{3}|rest\s+api|fastapi|route handler)\b", re.I)),
    ("ui", re.compile(r"\b(?:css|stylesheet|tailwind|blur|icon font)\b", re.I)),
    ("infra", re.compile(r"\b(?:docker|deploy(?:ments?)?|ci/cd|supabase|playwright|worker jobs?)\b", re.I)),
)


def normalize(label: str, *, strict: bool = True) -> str:
    if not isinstance(label, str):
        if strict:
            raise ValueError("Expected a label string")
        return ""
    raw = label.strip().casefold()
    if strict and re.search(r"[^a-z0-9_ -]", raw):
        raise ValueError(f"Invalid label {label!r}: use lowercase letters, digits, and hyphens")
    cleaned = re.sub(r"[^a-z0-9-]+", "-", raw.replace("_", "-").replace(" ", "-"))
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    if not cleaned or len(cleaned) > 32 or not LABEL_SLUG.fullmatch(cleaned):
        if strict:
            raise ValueError(f"Invalid label {label!r}: expected 1-32 char slug [a-z0-9-]")
        return ""
    return cleaned


def clean_labels(values, *, strict: bool = True) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        items = [part for part in re.split(r"[\s,]+", values.strip()) if part]
    elif isinstance(values, (list, tuple, set, frozenset)):
        items = []
        for entry in values:
            if isinstance(entry, str) and "," in entry:
                items.extend(part for part in entry.split(",") if part.strip())
            else:
                items.append(entry)
    else:
        raise ValueError("Expected labels as a list or comma-separated string")
    deduped = sorted({slug for item in items if (slug := normalize(item, strict=strict))})
    if len(deduped) > MAX_LABELS:
        if strict:
            raise ValueError(f"At most {MAX_LABELS} labels allowed per keyword")
        return deduped[:MAX_LABELS]
    return deduped


def is_valid_label_list(values) -> bool:
    return (
        isinstance(values, list)
        and len(values) <= MAX_LABELS
        and all(isinstance(item, str) and bool(LABEL_SLUG.fullmatch(item)) for item in values)
        and len(set(values)) == len(values)
    )


def auto_label(*, where: str = "", ok: str = "", fail: str = "", text: str = "", kind: str = "") -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def add(tag: str):
        if tag not in seen and len(found) < MAX_LABELS:
            seen.add(tag)
            found.append(tag)

    if kind:
        norm_kind = normalize(kind, strict=False)
        if norm_kind:
            add(norm_kind)

    path = where.split(":", 1)[0] if where else ""
    if path:
        if _MIGRATION_PATH.search(path):
            add("migration")
        if _TEST_PATH.search(path):
            add("test")
        if _API_PATH.search(path):
            add("api")
        if _CONFIG_PATH.search(path):
            add("config")
        if _UI_PATH.search(path):
            add("ui")
        if "pdf" in path.casefold():
            add("pdf")

    combined = "\n".join(part for part in (text, ok, fail) if part)
    if _DECISION_CUE.search(text or ok):
        add("decision")
    if (fail and _FAILURE_CUE.search(fail)) or _FAILURE_CUE.search(text):
        add("dead_end")

    for tag, pattern in _TERM_RULES:
        if pattern.search(combined) or (path and pattern.search(path)):
            add(tag)

    return sorted(found[:MAX_LABELS])


def extract_filters(prompt: str) -> tuple[str, tuple[str, ...]]:
    """Strip inline label:/tag: filters from prompt text and return (cleaned_prompt, labels)."""
    if not prompt or ("label:" not in prompt.casefold() and "tag:" not in prompt.casefold()):
        return prompt, ()
    extracted: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        for part in match.group(1).split(","):
            norm = normalize(part, strict=False)
            if norm and norm not in extracted:
                extracted.append(norm)
        return ""

    cleaned = FILTER_TOKEN.sub(_collect, prompt)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned, tuple(extracted)


def matches(entry_labels, required, *, match_all: bool = False) -> bool:
    if not required:
        return True
    if not entry_labels:
        return False
    available = set(entry_labels)
    needed = set(required)
    return needed <= available if match_all else bool(available & needed)
