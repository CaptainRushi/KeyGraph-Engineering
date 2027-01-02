"""Bounded live evidence for JavaScript and TypeScript users of a checkout."""

from pathlib import PurePosixPath
import re
import subprocess

from . import db, git_activity, project, project_sessions


def read_source(root, name):
    """Read only bounded regular files below the selected checkout, never linked paths."""
    from .tools import _read_regular_file

    path = root
    try:
        for part in PurePosixPath(name).parts:
            path /= part
            if project_sessions._linked(path):
                return ""
        if path.resolve() != path or not path.is_file():
            return ""
        text = _read_regular_file(path, max_bytes=256 * 1024)
        return "" if "\0" in text else text
    except (OSError, ValueError, RuntimeError):
        return ""


def scripts(root, *, registration=False):
    """Inspect tracked code only. Prefer conventional entry points and UI sources."""
    try:
        raw = project.git_output(root, "ls-files", "-z", "--", "*.ts", "*.tsx", "*.js", "*.jsx", "*.mjs")
    except (OSError, ValueError, subprocess.SubprocessError):
        return
    paths = [name for name in raw.split("\0") if name and len(name) <= 240
             and not set(PurePosixPath(name).parts).intersection({"node_modules", "vendor", "dist", ".next", ".kge"})]
    if registration:
        paths = [p for p in paths if "inngest" in p.lower() or PurePosixPath(p).stem in ("route", "server", "index")]
        paths.sort(key=lambda p: "inngest" not in p.lower())
    else:
        paths.sort(key=lambda p: not p.endswith(("tsx", "jsx")))
    remaining = 8 * 1024 * 1024
    for name in paths[:512]:
        if db.is_secret_path(name) or not git_activity._safe(name, 240):
            continue
        text = read_source(root, name)
        remaining -= len(text)
        if remaining < 0:
            break
        if text:
            yield name, text


_SERVE = re.compile(r"\bserve\s*\(\s*\{[^{}]*?\bfunctions\s*:\s*\[([^\]]*)\]", re.S)
_JS_NOISE = re.compile(r"""//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`""", re.S)


def registrations(root, symbol):
    """Report direct Inngest function registrations as inferred call sites."""
    if not re.fullmatch(r"[a-zA-Z_$][\w$]*", symbol):
        return
    for path, text in scripts(root, registration=True):
        if symbol not in text or not re.search(r"""from\s*['"]inngest(?:/[^'"]+)?['"]""", text):
            continue
        code = _JS_NOISE.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), text)
        for match in _SERVE.finditer(code):
            for entry in re.finditer(r"[^,]+", match[1]):
                if entry[0].strip() == symbol:
                    pos = match.start(1) + entry.start() + entry[0].index(symbol)
                    yield path, code.count("\n", 0, pos) + 1
