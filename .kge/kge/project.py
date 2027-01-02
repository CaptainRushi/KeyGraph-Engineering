"""Locate the project independently of where KGE was installed."""

import os
from pathlib import Path
import subprocess


def git_output(cwd, *args):
    try:
        result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, timeout=5, check=True)
    except FileNotFoundError as error:
        raise ValueError("Install Git and make sure git is available on PATH") from error
    return os.fsdecode(result.stdout.rstrip(b"\r\n"))


def ignored_paths(root, *paths):
    """Check effective ignore rules, including worktree-local Git exclusions."""
    try:
        return set(git_output(root, "check-ignore", "--", *paths).splitlines())
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:
            return set()
        raise


def git_root(cwd=None):
    directory = Path(cwd or Path.cwd()).resolve()
    if not directory.is_dir():
        raise ValueError(f"Project directory does not exist: {directory}")
    try:
        return Path(git_output(directory, "rev-parse", "--show-toplevel")).resolve()
    except subprocess.CalledProcessError as error:
        raise ValueError("Run KGE inside a Git worktree or select a project with --root") from error
    except subprocess.TimeoutExpired as error:
        raise ValueError("Git timed out while finding the project root") from error


def resolve(explicit=None):
    if explicit is None:
        return git_root()
    root = Path(explicit).resolve()
    if not root.is_dir():
        raise ValueError(f"Project directory does not exist: {root}")
    return root


def shared_enabled():
    return os.environ.get("KGE_SHARED_MEMORY", "1").lower() not in ("0", "false", "off")


def _parse_worktree_list(listing):
    """Yield (path, is_first, fields) for non-bare, non-prunable entries."""
    for index, block in enumerate(listing.split("\0\0")):
        fields = [field for field in block.split("\0") if field]
        if not fields or not fields[0].startswith("worktree "):
            continue
        if "bare" in fields or any(f == "prunable" or f.startswith("prunable ") for f in fields):
            continue
        yield Path(fields[0][9:]), index == 0


def sibling_worktrees(root, *, include_primary=True, include_linked=True, require_kge=False):
    """Return accessible registered worktrees sharing the same Git common dir.

    Returns a list of (path, is_primary) tuples ordered with the primary
    checkout first (when present and requested), followed by linked worktrees.
    Never follows symlinks on .git or infers sibling folders by convention.
    """
    if not shared_enabled():
        return []
    root = Path(root).resolve()
    marker = root / ".git"
    if not marker.exists() or marker.is_symlink():
        return []
    try:
        if git_root(root) != root:
            return []
        common = (root / git_output(root, "rev-parse", "--git-common-dir")).resolve()
        listing = git_output(root, "worktree", "list", "--porcelain", "-z")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return []

    seen = {root}
    result = []
    for raw_path, is_first in _parse_worktree_list(listing):
        try:
            candidate = raw_path.resolve()
            if candidate in seen:
                continue
            cand_marker = candidate / ".git"
            if not cand_marker.exists() or cand_marker.is_symlink():
                continue
            is_primary = is_first and cand_marker.is_dir()
            if is_primary and not include_primary:
                continue
            if not is_primary and not include_linked:
                continue
            if require_kge:
                kge_dir = candidate / ".kge"
                if not kge_dir.is_dir() or kge_dir.is_symlink():
                    continue
            if git_root(candidate) != candidate:
                continue
            if (candidate / git_output(candidate, "rev-parse", "--git-common-dir")).resolve() != common:
                continue
            seen.add(candidate)
            result.append((candidate, is_primary))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            continue
    return result


def primary_worktree(root):
    """Find the primary checkout only for a registered linked Git worktree."""
    root = Path(root).resolve()
    marker = root / ".git"
    if not shared_enabled():
        return None
    if not marker.is_file() or marker.is_symlink():
        return None
    try:
        listing = git_output(root, "worktree", "list", "--porcelain", "-z")
        paths = [Path(field[9:]).resolve() for field in listing.split("\0") if field.startswith("worktree ")]
        if not paths or root not in paths[1:]:
            return None
        primary = paths[0]
        common = (root / git_output(root, "rev-parse", "--git-common-dir")).resolve()
        # A bare repository has no primary checkout. Never infer a sibling
        # directory from a branch name, path convention or project config.
        if not (primary / ".git").exists() or (primary / ".git").is_symlink() or git_root(primary) != primary:
            return None
        if (primary / git_output(primary, "rev-parse", "--git-common-dir")).resolve() != common:
            return None
        return primary
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None
