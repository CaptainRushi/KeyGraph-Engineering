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


def primary_worktree(root):
    """Find the primary checkout only for a registered linked Git worktree."""
    root = Path(root).resolve()
    marker = root / ".git"
    if os.environ.get("KGE_SHARED_MEMORY", "1").lower() in ("0", "false", "off"):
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
        if not (primary / ".git").exists() or git_root(primary) != primary:
            return None
        if (primary / git_output(primary, "rev-parse", "--git-common-dir")).resolve() != common:
            return None
        return primary
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None
