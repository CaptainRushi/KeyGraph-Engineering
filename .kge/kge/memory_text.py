"""Shared validation for short, visible memory facts."""

import re

from . import db

PRIVATE = (r"(?:thoughts?|thinking|reasoning(?:[_ -](?:content|summary|details))?|"
           r"chain[_ -]of[_ -]thought|analysis|redacted_thinking|scratchpad)")
PRIVATE_TAG = re.compile(rf"<(?P<tag>{PRIVATE})\b[^>]*>.*?(?:</(?P=tag)\s*>|\Z)", re.I | re.S)
# An inline effort setting is configuration. Free-form reasoning fields are still rejected.
PRIVATE_FIELD = re.compile(
    rf"\b(?!reasoning\s*:\s*\{{\s*effort\s*:\s*['\"](?:none|minimal|low|medium|high|xhigh)['\"]\s*\}})"
    rf"(?:{PRIVATE})[\s\"']*:", re.I,
)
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

def short(text, limit=None):
    if PRIVATE_MARKER.search(text) or PRIVATE_FIELD.search(text) or SECRET.search(text):
        return ""
    return " ".join(text.split()) if limit is None else db.clean_text(text, limit)
