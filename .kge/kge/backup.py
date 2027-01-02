"""Stdlib-only backup, validation, retention, restore, and diagnostics for KGE."""

from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
import time
from urllib.parse import quote
import zlib

MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 1
SQLITE_NAME = "memory.sqlite"
YAML_NAMES = ("memory.yaml", "archive.yaml")
DATA_NAMES = (SQLITE_NAME, *YAML_NAMES)
ALLOWED_SNAPSHOT_FILES = frozenset({*DATA_NAMES, MANIFEST_NAME})
SQLITE_SIDECARS = ("memory.sqlite-wal", "memory.sqlite-shm", "memory.sqlite-journal")
COUNT_TABLES = (
    "session_records",
    "session_events",
    "checkpoint_revisions",
    "verification_history",
    "memory_revisions",
    "nodes",
    "work_checkpoints",
    "check_receipts",
    "aliases",
    "edges",
)
RETENTION = {"daily": 7, "weekly": 4, "monthly": 3}
PRE_RESTORE_KEEP_MIN = 3
PRE_RESTORE_KEEP_DAYS = 30
LOCK_TIMEOUT = 10.0
DAILY_MARKER_NAME = ".last-daily-backup"
DAILY_LOCK_NAME = ".daily.lock"
SNAPSHOT_PREFIX = "snap-"
STAGING_PREFIX = ".restore-staging-"
CREATING_PREFIX = ".creating-"
SNAPSHOT_ID_RE = re.compile(r"^snap-\d{8}T\d{6}Z-[a-z0-9]{6,16}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
REASON_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_ARCHIVE_MEMBER_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = MAX_ARCHIVE_MEMBER_BYTES * len(ALLOWED_SNAPSHOT_FILES) + 16 * 1024 * 1024
MAX_LABEL_CHARS = 120
COPY_CHUNK_BYTES = 64 * 1024
WAL_WARN_BYTES = 16 * 1024 * 1024
DELETION_POLICY_NOTE = (
    "Deleting a session removes live DB history, while older retained backups "
    "retain prior state until pruned or deleted."
)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def _utc_now(now=None):
    return time.time() if now is None else float(now)


def _utc_dt(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def _utc_iso(ts):
    return _utc_dt(ts).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_compact(ts):
    return _utc_dt(ts).strftime("%Y%m%dT%H%M%SZ")


def _utc_day(ts):
    return _utc_dt(ts).strftime("%Y-%m-%d")


def _kge_dir(root):
    return Path(root) / ".kge"


def _backups_dir(root):
    return _kge_dir(root) / "backups"


def _check_no_symlink_chain(path, root=None):
    if path.is_symlink():
        raise ValueError(f"Refusing to traverse symlink at {path}")
    if root is None:
        return
    base = Path(root).resolve()
    current = path
    while current.parent != current:
        if current.is_symlink():
            raise ValueError(f"Refusing to traverse symlink at {current}")
        try:
            if current.resolve() == base:
                break
        except (OSError, RuntimeError) as error:
            raise ValueError(f"Invalid storage path: {path}") from error
        current = current.parent
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError) as error:
        raise ValueError(f"Invalid storage path: {path}") from error
    if not resolved.is_relative_to(base):
        raise ValueError(f"Storage path escapes repository root: {path}")


def _ensure_secure_dir(path, *, root=None):
    _check_no_symlink_chain(path, root=root)
    path.mkdir(parents=True, exist_ok=True)
    _check_no_symlink_chain(path, root=root)
    if not path.is_dir():
        raise ValueError(f"Expected directory at {path}")
    if os.name == "posix":
        os.chmod(path, 0o700)
    return path


def _secure_file(path):
    if os.name == "posix":
        os.chmod(path, 0o600)


def _fsync_dir(directory):
    if os.name != "posix":
        return
    try:
        fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _remove_tree_safe(path):
    if path.is_symlink():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _open_regular_read(path):
    flags = os.O_RDONLY | _NOFOLLOW | _NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f"Refusing to follow symlink at {path.name}") from error
        raise
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise ValueError(f"Expected regular file at {path.name}")
    return fd, info


def _file_sha256_and_size(path):
    fd, _info = _open_regular_read(path)
    digest = hashlib.sha256()
    size = 0
    with os.fdopen(fd, "rb") as source:
        while True:
            chunk = source.read(COPY_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _atomic_write_bytes(path, data):
    parent = path.parent
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=parent)
    temporary = Path(temp_name)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as target:
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
        _secure_file(path)
        _fsync_dir(parent)
    finally:
        temporary.unlink(missing_ok=True)


def _stream_copy_secure(src, dst):
    src_fd, _info = _open_regular_read(src)
    with os.fdopen(src_fd, "rb") as source:
        fd, temp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=dst.parent)
        temporary = Path(temp_name)
        try:
            if os.name == "posix":
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as target:
                while True:
                    chunk = source.read(COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary, dst)
            _secure_file(dst)
            _fsync_dir(dst.parent)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def _locked_file(path, timeout=LOCK_TIMEOUT, *, blocking=True, probe=False):
    flags = os.O_RDWR | _NOFOLLOW | (0 if probe else os.O_CREAT)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f"Refusing to follow symlink at {path.name}") from error
        raise
    if not probe and os.name == "posix":
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
    with os.fdopen(fd, "r+b") as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise ValueError(f"Expected regular lock file at {path.name}")
        deadline = time.monotonic() + (timeout if blocking else 0.0)
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if not blocking or time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for lock {path.name}")
                    time.sleep(0.05)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not blocking or time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for lock {path.name}")
                    time.sleep(0.05)
        yield


@contextmanager
def _locked_memory(kge_dir, timeout=LOCK_TIMEOUT):
    with _locked_file(kge_dir / "memory.lock", timeout=timeout):
        yield


def _clean_label(label):
    if label is None:
        return ""
    if not isinstance(label, str):
        raise ValueError("Backup label must be a string")
    return " ".join(label.split())[:MAX_LABEL_CHARS]


def _clean_reason(reason):
    if not isinstance(reason, str):
        raise ValueError("Backup reason must be a string")
    cleaned = reason.strip().lower()
    if not REASON_RE.fullmatch(cleaned):
        raise ValueError("Backup reason must match [a-z0-9][a-z0-9_-]{0,31}")
    return cleaned


def _sqlite_ro_uri(path):
    return f"file:{quote(str(path.resolve()))}?mode=ro&immutable=1"


def _connect_readonly(path):
    cx = sqlite3.connect(_sqlite_ro_uri(path), uri=True, timeout=5)
    cx.row_factory = sqlite3.Row
    return cx


def _read_sqlite_meta(sqlite_path):
    cx = _connect_readonly(sqlite_path)
    try:
        version = int(cx.execute("PRAGMA user_version").fetchone()[0])
        tables = {
            row[0]
            for row in cx.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        counts = {}
        for table in COUNT_TABLES:
            if table in tables:
                counts[table] = int(cx.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            else:
                counts[table] = 0
        return version, counts
    finally:
        cx.close()


def _integrity_check_readonly(sqlite_path, *, quick=False):
    pragma = "quick_check" if quick else "integrity_check"
    try:
        cx = _connect_readonly(sqlite_path)
    except sqlite3.Error as error:
        return False, [str(error)]
    try:
        rows = cx.execute(f"PRAGMA {pragma}").fetchall()
        messages = [str(row[0]) for row in rows]
        ok = messages == ["ok"]
        return ok, messages
    except sqlite3.Error as error:
        return False, [str(error)]
    finally:
        cx.close()


def _backup_sqlite(src_path, dst_path):
    _check_no_symlink_chain(src_path)
    src_cx = sqlite3.connect(str(src_path), timeout=5)
    try:
        src_cx.execute("PRAGMA busy_timeout=5000")
        dst_cx = sqlite3.connect(str(dst_path), timeout=5)
        try:
            src_cx.backup(dst_cx)
            dst_cx.commit()
            # Ensure snapshot is a self-contained single file without WAL sidecars.
            mode = dst_cx.execute("PRAGMA journal_mode").fetchone()[0]
            if str(mode).lower() == "wal":
                dst_cx.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst_cx.close()
    finally:
        src_cx.close()
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(dst_path) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            sidecar.unlink()
    _secure_file(dst_path)


def _write_portable_archive(snapshot_dir, file_names, output_path):
    output_path = Path(output_path)
    if output_path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink at {output_path}")
    output_parent = output_path.parent
    output_parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{output_path.name}.", suffix=".tmp", dir=output_parent)
    temporary = Path(temp_name)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as raw_out:
            with tarfile.open(fileobj=raw_out, mode="w:gz") as tf:
                for rel_name in sorted((*file_names, MANIFEST_NAME)):
                    src = snapshot_dir / rel_name
                    src_fd, info = _open_regular_read(src)
                    with os.fdopen(src_fd, "rb") as src_file:
                        tarinfo = tarfile.TarInfo(name=rel_name)
                        tarinfo.size = info.st_size
                        tarinfo.mode = 0o600
                        tarinfo.mtime = int(info.st_mtime)
                        tarinfo.type = tarfile.REGTYPE
                        tf.addfile(tarinfo, src_file)
            raw_out.flush()
            os.fsync(raw_out.fileno())
        os.replace(temporary, output_path)
        _secure_file(output_path)
        _fsync_dir(output_parent)
    finally:
        temporary.unlink(missing_ok=True)
    return output_path


def _is_valid_snapshot_id(name):
    return isinstance(name, str) and bool(SNAPSHOT_ID_RE.fullmatch(name))


def _resolve_backup_target(backup_path_or_id, root=None):
    raw = str(backup_path_or_id)
    if not raw or "\x00" in raw:
        raise ValueError("Invalid backup identifier or path")
    candidate = Path(backup_path_or_id)
    if candidate.exists() or candidate.is_symlink():
        return candidate
    if root is not None and "/" not in raw and "\\" not in raw and ".." not in raw:
        if not _is_valid_snapshot_id(raw):
            raise ValueError(f"Invalid snapshot id: {raw}")
        backups_dir = _backups_dir(root)
        _check_no_symlink_chain(backups_dir, root=root)
        return backups_dir / raw
    return candidate


def _write_daily_marker(backups_dir, day, snapshot_id):
    marker = backups_dir / DAILY_MARKER_NAME
    _atomic_write_bytes(marker, f"{day} {snapshot_id}\n".encode("utf-8"))


def _read_daily_marker(backups_dir):
    marker = backups_dir / DAILY_MARKER_NAME
    try:
        fd, info = _open_regular_read(marker)
    except (FileNotFoundError, ValueError, OSError):
        return None, None
    if info.st_size > 256:
        os.close(fd)
        return None, None
    with os.fdopen(fd, "rb") as source:
        text = source.read().decode("utf-8", errors="ignore").strip()
    parts = text.split()
    if len(parts) == 2:
        return parts[0], parts[1]
    if len(parts) == 1:
        return parts[0], None
    return None, None


def create_backup(root, *, label="", reason="manual", output=None, prune=True, now=None):
    """Create a consistent local snapshot (and optional portable .kge tar.gz)."""
    root = Path(root)
    kge_dir = _kge_dir(root)
    _check_no_symlink_chain(kge_dir, root=root)
    if not kge_dir.is_dir():
        raise FileNotFoundError(f"KGE directory not found: {kge_dir}")

    clean_label = _clean_label(label)
    clean_reason = _clean_reason(reason)
    ts = _utc_now(now)
    created_at_iso = _utc_iso(ts)
    short_id = secrets.token_hex(4)
    snapshot_id = f"{SNAPSHOT_PREFIX}{_utc_compact(ts)}-{short_id}"

    backups_dir = _ensure_secure_dir(_backups_dir(root), root=root)
    sqlite_path = kge_dir / SQLITE_NAME
    yaml_paths = [kge_dir / name for name in YAML_NAMES if (kge_dir / name).exists() or (kge_dir / name).is_symlink()]
    if not sqlite_path.exists() and not sqlite_path.is_symlink() and not yaml_paths:
        raise FileNotFoundError("No KGE memory files found to back up")

    staging_dir = backups_dir / f"{CREATING_PREFIX}{short_id}"
    final_dir = backups_dir / snapshot_id
    _ensure_secure_dir(staging_dir, root=root)
    copied = []

    try:
        with _locked_memory(kge_dir):
            if sqlite_path.exists() or sqlite_path.is_symlink():
                _backup_sqlite(sqlite_path, staging_dir / SQLITE_NAME)
                copied.append(SQLITE_NAME)
            for name in YAML_NAMES:
                src = kge_dir / name
                if src.exists() or src.is_symlink():
                    _stream_copy_secure(src, staging_dir / name)
                    copied.append(name)

        if not copied:
            raise FileNotFoundError("No KGE memory files found to back up")

        schema_version = 0
        counts = {table: 0 for table in COUNT_TABLES}
        if SQLITE_NAME in copied:
            schema_version, counts = _read_sqlite_meta(staging_dir / SQLITE_NAME)

        files = {}
        for rel_name in copied:
            sha256, size = _file_sha256_and_size(staging_dir / rel_name)
            files[rel_name] = {"size": size, "sha256": sha256}

        manifest = {
            "version": MANIFEST_VERSION,
            "snapshot_id": snapshot_id,
            "created_at": ts,
            "created_at_iso": created_at_iso,
            "schema_version": schema_version,
            "label": clean_label,
            "reason": clean_reason,
            "files": files,
            "counts": counts,
        }
        manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_bytes(staging_dir / MANIFEST_NAME, manifest_bytes)
        os.replace(staging_dir, final_dir)
        if os.name == "posix":
            os.chmod(final_dir, 0o700)
        _fsync_dir(backups_dir)
    finally:
        if staging_dir.exists() or staging_dir.is_symlink():
            _remove_tree_safe(staging_dir)

    if clean_reason == "daily":
        _write_daily_marker(backups_dir, _utc_day(ts), snapshot_id)

    output_path = None
    if output is not None:
        output_path = _write_portable_archive(final_dir, copied, Path(output))

    prune_result = None
    if prune:
        prune_result = _prune_backups_impl(
            root,
            now=ts,
            preserve_manual_day=_utc_day(ts),
        )

    return {
        "snapshot_id": snapshot_id,
        "path": str(final_dir),
        "created_at": ts,
        "created_at_iso": created_at_iso,
        "schema_version": schema_version,
        "label": clean_label,
        "reason": clean_reason,
        "files": files,
        "counts": counts,
        "output": str(output_path) if output_path is not None else None,
        "pruned": prune_result,
    }


def maybe_daily_backup(root, *, now=None):
    """Create at most one daily local snapshot per UTC day. Never raises."""
    try:
        root = Path(root)
        ts = _utc_now(now)
        today = _utc_day(ts)
        kge_dir = _kge_dir(root)
        if not kge_dir.is_dir():
            return None
        has_data = any((kge_dir / name).exists() for name in DATA_NAMES)
        if not has_data:
            return None

        backups_dir = _backups_dir(root)
        if backups_dir.is_dir():
            _check_no_symlink_chain(backups_dir, root=root)
            marker_day, marker_id = _read_daily_marker(backups_dir)
            if marker_day == today and (marker_id is None or (backups_dir / marker_id).is_dir()):
                return None

        backups_dir = _ensure_secure_dir(backups_dir, root=root)
        with _locked_file(backups_dir / DAILY_LOCK_NAME, blocking=False):
            marker_day, marker_id = _read_daily_marker(backups_dir)
            if marker_day == today and (marker_id is None or (backups_dir / marker_id).is_dir()):
                return None
            return create_backup(root, reason="daily", prune=True, now=ts)
    except TimeoutError:
        return None
    except Exception as error:
        sys.stderr.write(f"kge backup warning: daily snapshot failed: {error}\n")
        return None


def _load_manifest_raw(manifest_path):
    fd, info = _open_regular_read(manifest_path)
    if info.st_size > MAX_MANIFEST_BYTES:
        os.close(fd)
        raise ValueError("manifest.json exceeds maximum size")
    with os.fdopen(fd, "rb") as source:
        raw = source.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError("manifest.json exceeds maximum size")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Invalid manifest.json: {error}") from error
    if not isinstance(data, dict):
        raise ValueError("manifest.json must be a JSON object")
    return data


def _validate_manifest_schema(manifest):
    errors = []
    if type(manifest.get("version")) is not int or manifest["version"] != MANIFEST_VERSION:
        errors.append(f"Unsupported manifest version: {manifest.get('version')!r}")
    created_at = manifest.get("created_at")
    if type(created_at) not in (int, float) or not math.isfinite(created_at):
        errors.append("Manifest created_at must be a finite number")
    if not isinstance(manifest.get("created_at_iso"), str) or not manifest["created_at_iso"]:
        errors.append("Manifest created_at_iso must be a non-empty string")
    schema_version = manifest.get("schema_version")
    if type(schema_version) is not int or schema_version < 0:
        errors.append("Manifest schema_version must be a non-negative integer")
    if not isinstance(manifest.get("label", ""), str):
        errors.append("Manifest label must be a string")
    if not isinstance(manifest.get("reason", ""), str):
        errors.append("Manifest reason must be a string")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        errors.append("Manifest files must be a non-empty object")
    else:
        for rel_name, meta in files.items():
            if not isinstance(rel_name, str) or rel_name not in DATA_NAMES:
                errors.append(f"Unexpected file entry in manifest: {rel_name!r}")
                continue
            if not isinstance(meta, dict):
                errors.append(f"Invalid metadata for file {rel_name}")
                continue
            size = meta.get("size")
            sha256 = meta.get("sha256")
            if type(size) is not int or size < 0:
                errors.append(f"Invalid size for file {rel_name}")
            if not isinstance(sha256, str) or not HEX64_RE.fullmatch(sha256):
                errors.append(f"Invalid sha256 for file {rel_name}")
    counts = manifest.get("counts")
    if not isinstance(counts, dict):
        errors.append("Manifest counts must be an object")
    else:
        for key, value in counts.items():
            if not isinstance(key, str) or type(value) is not int or value < 0:
                errors.append(f"Invalid count entry {key!r}")
    return errors


def list_backups(root):
    """Return local snapshots newest first."""
    root = Path(root)
    backups_dir = _backups_dir(root)
    if not backups_dir.exists() and not backups_dir.is_symlink():
        return []
    _check_no_symlink_chain(backups_dir, root=root)
    if not backups_dir.is_dir():
        raise ValueError(f"Expected backups directory at {backups_dir}")

    results = []
    for entry in backups_dir.iterdir():
        if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
            continue
        manifest_path = entry / MANIFEST_NAME
        if not manifest_path.exists() or manifest_path.is_symlink():
            continue
        try:
            manifest = _load_manifest_raw(manifest_path)
            if _validate_manifest_schema(manifest):
                continue
        except (OSError, ValueError):
            continue
        total_bytes = sum(meta["size"] for meta in manifest["files"].values())
        results.append(
            {
                "snapshot_id": manifest.get("snapshot_id") or entry.name,
                "path": str(entry),
                "created_at": float(manifest["created_at"]),
                "created_at_iso": manifest["created_at_iso"],
                "schema_version": manifest["schema_version"],
                "label": manifest.get("label", ""),
                "reason": manifest.get("reason", ""),
                "files": manifest["files"],
                "counts": manifest["counts"],
                "total_bytes": total_bytes,
            }
        )
    results.sort(key=lambda item: (item["created_at"], item["snapshot_id"]), reverse=True)
    return results


def _validate_snapshot_dir(target_dir, *, kind, reported_path):
    errors = []
    warnings = []
    manifest = None
    integrity = "skipped"

    entries = list(target_dir.iterdir())
    actual_data = set()
    has_manifest = False
    for entry in entries:
        if entry.is_symlink():
            errors.append(f"Symlink not allowed inside backup: {entry.name}")
            continue
        if not entry.is_file():
            errors.append(f"Unexpected non-file entry inside backup: {entry.name}")
            continue
        if entry.name not in ALLOWED_SNAPSHOT_FILES:
            errors.append(f"Unexpected file inside backup: {entry.name}")
            continue
        if entry.name == MANIFEST_NAME:
            has_manifest = True
        else:
            actual_data.add(entry.name)

    if not has_manifest:
        errors.append("Missing manifest.json")
        return {
            "valid": False,
            "kind": kind,
            "snapshot_id": target_dir.name if kind == "directory" else "",
            "path": str(reported_path),
            "manifest": None,
            "errors": errors,
            "warnings": warnings,
            "integrity": integrity,
        }

    try:
        manifest = _load_manifest_raw(target_dir / MANIFEST_NAME)
    except (OSError, ValueError) as error:
        errors.append(str(error))
        return {
            "valid": False,
            "kind": kind,
            "snapshot_id": target_dir.name if kind == "directory" else "",
            "path": str(reported_path),
            "manifest": None,
            "errors": errors,
            "warnings": warnings,
            "integrity": integrity,
        }

    schema_errors = _validate_manifest_schema(manifest)
    errors.extend(schema_errors)
    if schema_errors:
        return {
            "valid": False,
            "kind": kind,
            "snapshot_id": str(manifest.get("snapshot_id", "")),
            "path": str(reported_path),
            "manifest": manifest,
            "errors": errors,
            "warnings": warnings,
            "integrity": integrity,
        }

    expected_data = set(manifest["files"].keys())
    for missing in sorted(expected_data - actual_data):
        errors.append(f"Missing listed backup file: {missing}")
    for extra in sorted(actual_data - expected_data):
        errors.append(f"Unlisted extra file in backup: {extra}")

    for rel_name in sorted(expected_data & actual_data):
        meta = manifest["files"][rel_name]
        file_path = target_dir / rel_name
        try:
            actual_sha, actual_size = _file_sha256_and_size(file_path)
        except (OSError, ValueError) as error:
            errors.append(f"Unreadable backup file {rel_name}: {error}")
            continue
        if actual_size != meta["size"]:
            errors.append(
                f"Size mismatch for {rel_name}: expected {meta['size']}, got {actual_size}"
            )
        if actual_sha != meta["sha256"]:
            errors.append(f"SHA-256 mismatch for {rel_name}")

    if SQLITE_NAME in (expected_data & actual_data):
        ok, messages = _integrity_check_readonly(target_dir / SQLITE_NAME, quick=False)
        integrity = "ok" if ok else "failed"
        if not ok:
            errors.append(f"SQLite integrity_check failed: {'; '.join(messages)}")
        else:
            try:
                version, _counts = _read_sqlite_meta(target_dir / SQLITE_NAME)
                if version != manifest["schema_version"]:
                    errors.append(
                        f"Schema version mismatch: manifest {manifest['schema_version']}, sqlite {version}"
                    )
            except sqlite3.Error as error:
                errors.append(f"Failed reading SQLite metadata: {error}")

    return {
        "valid": not errors,
        "kind": kind,
        "snapshot_id": str(manifest.get("snapshot_id") or (target_dir.name if kind == "directory" else "")),
        "path": str(reported_path),
        "manifest": manifest,
        "errors": errors,
        "warnings": warnings,
        "integrity": integrity,
    }


def _check_single_gzip_stream(raw_in, *, max_uncompressed_bytes=MAX_ARCHIVE_TOTAL_BYTES):
    """Reject trailing bytes after gzip EOF, concatenated gzip members, or truncated streams."""
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    total_out = 0
    raw_in.seek(0)
    while True:
        chunk = raw_in.read(COPY_CHUNK_BYTES)
        if not chunk:
            break
        pending = chunk
        while pending:
            out = decomp.decompress(pending, COPY_CHUNK_BYTES)
            total_out += len(out)
            if total_out > max_uncompressed_bytes:
                return "Invalid backup archive: expanded past total size limit"
            if decomp.eof:
                if decomp.unused_data or raw_in.read(1):
                    return "Invalid backup archive: trailing bytes after gzip EOF"
                return None
            pending = decomp.unconsumed_tail
    tail = decomp.flush(COPY_CHUNK_BYTES)
    total_out += len(tail)
    if total_out > max_uncompressed_bytes:
        return "Invalid backup archive: expanded past total size limit"
    if not decomp.eof:
        return "Invalid backup archive: truncated or invalid gzip stream"
    if decomp.unused_data:
        return "Invalid backup archive: trailing bytes after gzip EOF"
    return None


def _safe_extract_archive(archive_path, dest_dir):
    errors = []
    seen = set()
    try:
        fd, _info = _open_regular_read(archive_path)
    except (OSError, ValueError) as error:
        return [f"Cannot open backup archive: {error}"]
    try:
        with os.fdopen(fd, "rb") as raw_in:
            stream_error = _check_single_gzip_stream(raw_in)
            if stream_error:
                return [stream_error]
            raw_in.seek(0)
            with tarfile.open(fileobj=raw_in, mode="r:gz") as tf:
                for member in tf.getmembers():
                    name = member.name
                    if "\\" in name or "\x00" in name or name.startswith("/"):
                        errors.append(f"Unsafe archive member path: {name!r}")
                        continue
                    posix = PurePosixPath(name)
                    if ".." in posix.parts or len(posix.parts) != 1:
                        errors.append(f"Disallowed archive member path: {name!r}")
                        continue
                    clean_name = posix.name
                    if clean_name not in ALLOWED_SNAPSHOT_FILES:
                        errors.append(f"Unexpected archive member: {clean_name!r}")
                        continue
                    if clean_name in seen:
                        errors.append(f"Duplicate archive member: {clean_name!r}")
                        continue
                    if not member.isreg():
                        errors.append(f"Non-regular archive member rejected: {clean_name!r}")
                        continue
                    if member.size < 0 or member.size > MAX_ARCHIVE_MEMBER_BYTES:
                        errors.append(f"Archive member exceeds size limit: {clean_name!r}")
                        continue
                    seen.add(clean_name)
                    extracted = tf.extractfile(member)
                    if extracted is None:
                        errors.append(f"Could not read archive member: {clean_name!r}")
                        continue
                    out_path = dest_dir / clean_name
                    out_fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
                    written = 0
                    with os.fdopen(out_fd, "wb") as target:
                        while True:
                            chunk = extracted.read(COPY_CHUNK_BYTES)
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > MAX_ARCHIVE_MEMBER_BYTES:
                                errors.append(f"Archive member expanded past size limit: {clean_name!r}")
                                break
                            target.write(chunk)
                        target.flush()
                    _secure_file(out_path)
    except (tarfile.TarError, OSError, EOFError, ValueError, zlib.error) as error:
        errors.append(f"Invalid backup archive: {error}")
    return errors


def validate_backup(backup_path_or_id, *, root=None):
    """Validate a local snapshot directory, snapshot id, or portable .kge tar.gz."""
    try:
        target = _resolve_backup_target(backup_path_or_id, root=root)
    except ValueError as error:
        return {
            "valid": False,
            "kind": "unknown",
            "snapshot_id": "",
            "path": str(backup_path_or_id),
            "manifest": None,
            "errors": [str(error)],
            "warnings": [],
            "integrity": "skipped",
        }

    if target.is_symlink():
        return {
            "valid": False,
            "kind": "unknown",
            "snapshot_id": "",
            "path": str(target),
            "manifest": None,
            "errors": [f"Refusing to follow symlink at {target}"],
            "warnings": [],
            "integrity": "skipped",
        }
    if not target.exists():
        return {
            "valid": False,
            "kind": "unknown",
            "snapshot_id": "",
            "path": str(target),
            "manifest": None,
            "errors": [f"Backup not found: {target}"],
            "warnings": [],
            "integrity": "skipped",
        }
    if target.is_dir():
        return _validate_snapshot_dir(target, kind="directory", reported_path=target)

    if not target.is_file():
        return {
            "valid": False,
            "kind": "unknown",
            "snapshot_id": "",
            "path": str(target),
            "manifest": None,
            "errors": [f"Backup path is neither a directory nor regular file: {target}"],
            "warnings": [],
            "integrity": "skipped",
        }

    temp_root = Path(tempfile.mkdtemp(prefix="kge-validate-"))
    try:
        if os.name == "posix":
            os.chmod(temp_root, 0o700)
        extract_errors = _safe_extract_archive(target, temp_root)
        if extract_errors:
            return {
                "valid": False,
                "kind": "archive",
                "snapshot_id": "",
                "path": str(target),
                "manifest": None,
                "errors": extract_errors,
                "warnings": [],
                "integrity": "skipped",
            }
        return _validate_snapshot_dir(temp_root, kind="archive", reported_path=target)
    finally:
        _remove_tree_safe(temp_root)


def _prune_backups_impl(
    root,
    *,
    keep_daily=None,
    keep_weekly=None,
    keep_monthly=None,
    dry_run=False,
    now=None,
    preserve_manual_day=None,
):
    keep_daily = RETENTION["daily"] if keep_daily is None else keep_daily
    keep_weekly = RETENTION["weekly"] if keep_weekly is None else keep_weekly
    keep_monthly = RETENTION["monthly"] if keep_monthly is None else keep_monthly
    for name, value in (("keep_daily", keep_daily), ("keep_weekly", keep_weekly), ("keep_monthly", keep_monthly)):
        if type(value) is not int or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")

    ts = _utc_now(now)
    backups = list_backups(root)
    pre_restore = [b for b in backups if b.get("reason") == "pre-restore"]
    regular = [b for b in backups if b.get("reason") != "pre-restore"]

    kept_ids = set()
    pre_restore_kept = []
    pre_restore_cutoff = ts - (PRE_RESTORE_KEEP_DAYS * 86400)
    for index, item in enumerate(pre_restore):
        if index < PRE_RESTORE_KEEP_MIN or item["created_at"] >= pre_restore_cutoff:
            kept_ids.add(item["snapshot_id"])
            pre_restore_kept.append(item["snapshot_id"])

    if preserve_manual_day is not None:
        for item in regular:
            if item.get("reason") == "manual" and _utc_day(item["created_at"]) == preserve_manual_day:
                kept_ids.add(item["snapshot_id"])

    daily_buckets = {}
    weekly_buckets = {}
    monthly_buckets = {}
    for item in regular:
        dt = _utc_dt(item["created_at"])
        day_key = dt.strftime("%Y-%m-%d")
        iso = dt.isocalendar()
        week_key = f"{iso.year}-W{iso.week:02d}"
        month_key = dt.strftime("%Y-%m")
        if day_key not in daily_buckets and len(daily_buckets) < keep_daily:
            daily_buckets[day_key] = item["snapshot_id"]
        if week_key not in weekly_buckets and len(weekly_buckets) < keep_weekly:
            weekly_buckets[week_key] = item["snapshot_id"]
        if month_key not in monthly_buckets and len(monthly_buckets) < keep_monthly:
            monthly_buckets[month_key] = item["snapshot_id"]

    kept_ids.update(daily_buckets.values())
    kept_ids.update(weekly_buckets.values())
    kept_ids.update(monthly_buckets.values())

    kept = []
    deleted = []
    for item in backups:
        sid = item["snapshot_id"]
        if sid in kept_ids:
            kept.append(sid)
        else:
            deleted.append(sid)
            if not dry_run:
                _remove_tree_safe(Path(item["path"]))

    return {
        "kept": kept,
        "deleted": deleted,
        "pre_restore_kept": pre_restore_kept,
        "dry_run": bool(dry_run),
    }


def prune_backups(root, *, keep_daily=None, keep_weekly=None, keep_monthly=None, dry_run=False, now=None):
    """Apply GFS retention while protecting recent pre-restore snapshots."""
    return _prune_backups_impl(
        root,
        keep_daily=keep_daily,
        keep_weekly=keep_weekly,
        keep_monthly=keep_monthly,
        dry_run=dry_run,
        now=now,
    )


def _stage_backup_files(source_path, kind, staging_dir):
    if kind == "directory":
        for name in DATA_NAMES:
            src = source_path / name
            if src.exists():
                _stream_copy_secure(src, staging_dir / name)
    elif kind == "archive":
        errors = _safe_extract_archive(source_path, staging_dir)
        if errors:
            raise ValueError("Archive extraction failed: " + "; ".join(errors))
        manifest_in_staging = staging_dir / MANIFEST_NAME
        if manifest_in_staging.exists():
            manifest_in_staging.unlink()
    else:
        raise ValueError(f"Unsupported backup kind: {kind}")


def _remove_sqlite_sidecars(kge_dir):
    for name in SQLITE_SIDECARS:
        sidecar = kge_dir / name
        if sidecar.exists() or sidecar.is_symlink():
            sidecar.unlink()


def _rollback_from_snapshot(kge_dir, pre_restore, created_names):
    _remove_sqlite_sidecars(kge_dir)
    if pre_restore is not None:
        pre_dir = Path(pre_restore["path"])
        pre_files = set(pre_restore["files"].keys())
        for name in sorted(pre_files):
            _stream_copy_secure(pre_dir / name, kge_dir / name)
        for name in created_names:
            if name not in pre_files:
                target = kge_dir / name
                if target.exists() or target.is_symlink():
                    target.unlink()
    else:
        for name in created_names:
            target = kge_dir / name
            if target.exists() or target.is_symlink():
                target.unlink()
    _fsync_dir(kge_dir)


def restore_backup(root, backup_id_or_path, *, dry_run=False, confirm=False):
    """Validate and atomically restore a backup with pre-restore safety and rollback."""
    root = Path(root)
    kge_dir = _kge_dir(root)
    _check_no_symlink_chain(kge_dir, root=root)

    validation = validate_backup(backup_id_or_path, root=root)
    if not validation["valid"]:
        raise ValueError("Backup validation failed: " + "; ".join(validation["errors"]))

    manifest = validation["manifest"]
    snapshot_id = validation["snapshot_id"]
    target_files = sorted(manifest["files"].keys())
    existing_files = [
        name for name in DATA_NAMES
        if kge_dir.is_dir() and ((kge_dir / name).exists() or (kge_dir / name).is_symlink())
    ]

    if dry_run:
        return {
            "dry_run": True,
            "restored": False,
            "snapshot_id": snapshot_id,
            "source": validation["path"],
            "kind": validation["kind"],
            "schema_version": manifest["schema_version"],
            "counts": manifest["counts"],
            "target_files": target_files,
            "existing_files": existing_files,
            "clean_checkout": not bool(existing_files),
            "will_create_pre_restore": bool(existing_files),
        }

    if confirm is not True:
        raise ValueError("Restoring a backup requires confirm=True / --confirm")

    _ensure_secure_dir(kge_dir, root=root)
    pre_restore = None
    if existing_files:
        pre_restore = create_backup(
            root,
            label=f"before-{snapshot_id}"[:MAX_LABEL_CHARS],
            reason="pre-restore",
            prune=False,
        )

    staging_dir = kge_dir / f"{STAGING_PREFIX}{secrets.token_hex(4)}"
    _ensure_secure_dir(staging_dir, root=root)
    try:
        _stage_backup_files(Path(validation["path"]), validation["kind"], staging_dir)

        staged_entries = {entry.name for entry in staging_dir.iterdir()}
        if staged_entries != set(target_files):
            raise ValueError("Staged backup file set does not match manifest")
        for rel_name in target_files:
            meta = manifest["files"][rel_name]
            sha256, size = _file_sha256_and_size(staging_dir / rel_name)
            if size != meta["size"] or sha256 != meta["sha256"]:
                raise ValueError(f"Staging checksum verification failed for {rel_name}")
        if SQLITE_NAME in target_files:
            ok, messages = _integrity_check_readonly(staging_dir / SQLITE_NAME, quick=False)
            if not ok:
                raise ValueError(f"Staged SQLite integrity check failed: {'; '.join(messages)}")

        with _locked_memory(kge_dir):
            try:
                _remove_sqlite_sidecars(kge_dir)
                for rel_name in target_files:
                    os.replace(staging_dir / rel_name, kge_dir / rel_name)
                    _secure_file(kge_dir / rel_name)
                _fsync_dir(kge_dir)
                if SQLITE_NAME in target_files:
                    ok, messages = _integrity_check_readonly(kge_dir / SQLITE_NAME, quick=False)
                    if not ok:
                        raise RuntimeError(
                            f"Post-restore SQLite integrity check failed: {'; '.join(messages)}"
                        )
            except BaseException:
                _rollback_from_snapshot(kge_dir, pre_restore, target_files)
                raise
    finally:
        if staging_dir.exists() or staging_dir.is_symlink():
            _remove_tree_safe(staging_dir)

    return {
        "dry_run": False,
        "restored": True,
        "snapshot_id": snapshot_id,
        "source": validation["path"],
        "kind": validation["kind"],
        "schema_version": manifest["schema_version"],
        "counts": manifest["counts"],
        "restored_files": target_files,
        "pre_restore_backup": pre_restore["snapshot_id"] if pre_restore else None,
        "pre_restore_path": pre_restore["path"] if pre_restore else None,
        "integrity": "ok" if SQLITE_NAME in target_files else "n/a",
        "clean_checkout": not bool(existing_files),
    }


def _check_gitignore(root):
    gitignore = Path(root) / ".gitignore"
    if (Path(root) / ".git").exists():
        import subprocess
        from . import project

        try:
            backups, staging = ".kge/backups/", ".kge/.restore-staging-test/"
            ignored = project.ignored_paths(root, backups, staging)
            return {"exists": gitignore.is_file(), "backups_ignored": backups in ignored,
                    "staging_ignored": staging in ignored}
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    if not gitignore.is_file():
        return {"exists": False, "backups_ignored": False, "staging_ignored": False}
    try:
        lines = [
            line.strip()
            for line in gitignore.read_text(encoding="utf-8", errors="ignore").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
    except OSError:
        return {"exists": True, "backups_ignored": False, "staging_ignored": False}
    backups_ignored = any(
        line in {".kge/backups/", ".kge/backups", "/.kge/backups/", "/.kge/backups", ".kge/", ".kge/*"}
        for line in lines
    )
    staging_ignored = any(
        line in {
            ".kge/.restore-staging-*/",
            ".kge/.restore-staging-*",
            "/.kge/.restore-staging-*/",
            "/.kge/.restore-staging-*",
            ".kge/",
            ".kge/*",
        }
        for line in lines
    )
    return {"exists": True, "backups_ignored": backups_ignored, "staging_ignored": staging_ignored}


def _fallback_memory_health(root, cx=None):
    kge_dir = _kge_dir(root)
    sqlite_path = kge_dir / SQLITE_NAME
    wal_path = kge_dir / "memory.sqlite-wal"
    yaml_info = {}
    for name in YAML_NAMES:
        yp = kge_dir / name
        yaml_info[name] = {
            "exists": yp.exists() and not yp.is_symlink(),
            "size_bytes": yp.stat().st_size if yp.is_file() and not yp.is_symlink() else 0,
        }
    if not sqlite_path.is_file() or sqlite_path.is_symlink():
        return {
            "db_exists": False,
            "db_bytes": 0,
            "wal_bytes": 0,
            "schema_version": 0,
            "quick_check": "missing",
            "counts": {t: 0 for t in COUNT_TABLES},
            "yaml": yaml_info,
            "source": "fallback",
        }

    own_cx = None
    active_cx = cx
    if active_cx is None:
        own_cx = sqlite3.connect(f"file:{quote(str(sqlite_path.resolve()))}?mode=ro", uri=True, timeout=5)
        own_cx.row_factory = sqlite3.Row
        active_cx = own_cx
    try:
        version = int(active_cx.execute("PRAGMA user_version").fetchone()[0])
        journal_mode = str(active_cx.execute("PRAGMA journal_mode").fetchone()[0])
        qc_rows = [str(r[0]) for r in active_cx.execute("PRAGMA quick_check").fetchall()]
        qc_ok = qc_rows == ["ok"]
        tables = {
            r[0]
            for r in active_cx.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        counts = {}
        for table in COUNT_TABLES:
            counts[table] = (
                int(active_cx.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
                if table in tables
                else 0
            )
        return {
            "healthy": bool(qc_ok and version >= 7 and journal_mode.lower() == "wal"),
            "db_exists": True,
            "db_bytes": sqlite_path.stat().st_size,
            "wal_bytes": wal_path.stat().st_size if wal_path.is_file() else 0,
            "schema_version": version,
            "journal_mode": journal_mode,
            "quick_check": "ok" if qc_ok else "; ".join(qc_rows),
            "counts": counts,
            "yaml": yaml_info,
            "source": "fallback",
        }
    finally:
        if own_cx is not None:
            own_cx.close()


def _audit_permissions(kge_dir, backups_dir):
    issues = []
    if os.name != "posix":
        return {"supported": False, "issues": issues}

    def check_mode(path, expected_dir):
        try:
            st = path.lstat()
        except OSError:
            return
        if stat.S_ISLNK(st.st_mode):
            issues.append(f"Symlink detected: {path}")
            return
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o077:
            expected = "0700" if expected_dir else "0600"
            issues.append(f"{path.name} has permissive mode {oct(mode)} (expected {expected})")

    if kge_dir.exists():
        for name in (*DATA_NAMES, "memory.lock"):
            check_mode(kge_dir / name, expected_dir=False)
    if backups_dir.exists():
        check_mode(backups_dir, expected_dir=True)
        if backups_dir.is_dir() and not backups_dir.is_symlink():
            for entry in backups_dir.iterdir():
                if entry.name == DAILY_LOCK_NAME or entry.name == DAILY_MARKER_NAME:
                    check_mode(entry, expected_dir=False)
                elif not entry.name.startswith(".") and entry.is_dir():
                    check_mode(entry, expected_dir=True)
                    for child in entry.iterdir():
                        check_mode(child, expected_dir=False)
    return {"supported": True, "issues": issues}


# Only reverse recognizable, lossless Windows-1252 / Latin-1 misdecodings.
_CONTINUATION = r"[\x80-\xbf€‚ƒ„…†‡ˆ‰Š‹ŒŽ‘’“”•–—˜™š›œžŸ]"
_MOJIBAKE = re.compile(r"[ÃÂ]" + _CONTINUATION + "|â" + _CONTINUATION + "{2}")


def _decode_fragment(match):
    for encoding in ("cp1252", "latin1"):
        try:
            return match[0].encode(encoding).decode("utf-8")
        except UnicodeError:
            continue
    return match[0]


def repair_encoding(root):
    """Back up first, then repair only note text through the normal locked store."""
    from . import project_sessions, tools

    client = tools.for_root(root)
    snapshot = create_backup(root, reason="encoding-repair", prune=False)
    revisions = []
    changed = 0
    with client.store.edit(changes_out=revisions) as pair:
        for data in pair:
            for node in data["keywords"].values():
                for note in (node, *node.get("history", ())):
                    for field in ("ok", "fail"):
                        text = note.get(field, "")
                        fixed = _MOJIBAKE.sub(_decode_fragment, text)
                        if fixed != text:
                            note[field] = fixed
                            changed += 1
    if changed:
        client._record_revisions(revisions, default_reason="encoding-repair")
        project_sessions.publish(root)
    return {"backup": snapshot["snapshot_id"], "fields_changed": changed}


def _pending_legacy_summary(root, cx=None):
    kge_dir = _kge_dir(root)
    sqlite_path = kge_dir / SQLITE_NAME
    summary = {
        "legacy_sessions": 0,
        "session_records": 0,
        "work_checkpoints": 0,
        "checkpoint_revisions": 0,
        "check_receipts": 0,
        "verification_history": 0,
        "nodes": 0,
        "memory_revisions": 0,
        "yaml_present": any((kge_dir / name).is_file() for name in YAML_NAMES),
        "pending": False,
    }
    # Initialization creates valid empty stores before the first note.
    yaml_keys, yaml_sessions, suspect = set(), set(), []
    summary["encoding_issues"] = suspect
    yaml_pending = summary["yaml_present"]
    if yaml_pending:
        try:
            from . import yaml_store

            store = yaml_store.Store(kge_dir, root=root)
            for name, data in zip(YAML_NAMES, store.load_pair()):
                yaml_keys.update(data["keywords"])
                yaml_sessions.update(data["sessions"])
                for key, node in data["keywords"].items():
                    for field in ("ok", "fail"):
                        if _MOJIBAKE.search(node.get(field, "")) or "\ufffd" in node.get(field, ""):
                            suspect.append({"file": name, "keyword": key, "field": field})
            yaml_pending = bool(yaml_keys or yaml_sessions)
        except (ImportError, OSError, ValueError):
            pass  # Leave unrecognized legacy data flagged for review.
    if not sqlite_path.is_file() or sqlite_path.is_symlink():
        summary["pending"] = yaml_pending
        return summary
    own_cx = None
    active_cx = cx
    if active_cx is None:
        own_cx = sqlite3.connect(f"file:{quote(str(sqlite_path.resolve()))}?mode=ro", uri=True, timeout=5)
        active_cx = own_cx
    try:
        tables = {
            r[0]
            for r in active_cx.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        def count(table):
            return int(active_cx.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]) if table in tables else 0

        summary["legacy_sessions"] = count("sessions")
        summary["session_records"] = count("session_records")
        summary["work_checkpoints"] = count("work_checkpoints")
        summary["checkpoint_revisions"] = count("checkpoint_revisions")
        summary["check_receipts"] = count("check_receipts")
        summary["verification_history"] = count("verification_history")
        summary["nodes"] = count("nodes")
        summary["memory_revisions"] = count("memory_revisions")

        def missing(old, new, join, condition="1"):
            if old not in tables:
                return False
            if new not in tables:
                return bool(count(old))
            return active_cx.execute(
                f"SELECT 1 FROM {old} a WHERE {condition} AND NOT EXISTS "
                f"(SELECT 1 FROM {new} b WHERE {join}) LIMIT 1"
            ).fetchone() is not None

        if yaml_keys or yaml_sessions:
            if "memory_revisions" in tables:
                yaml_keys.difference_update(r[0] for r in active_cx.execute(
                    "SELECT DISTINCT keyword FROM memory_revisions WHERE store='yaml'"))
            if "session_records" in tables:
                yaml_sessions.difference_update(r[0] for r in active_cx.execute("SELECT session_id FROM session_records"))
            yaml_pending = bool(yaml_keys or yaml_sessions)
        summary["pending"] = (
            yaml_pending or missing("sessions", "session_records", "b.session_id=a.session_id")
            or missing("work_checkpoints", "checkpoint_revisions",
                       "b.scope=a.scope AND b.task=a.task AND b.revision=a.revision")
            or missing("check_receipts", "verification_history",
                       "b.scope=a.scope AND b.task=a.task AND b.invocation=a.invocation AND b.finished=a.finished")
            or missing("nodes", "memory_revisions", "b.keyword=a.slug AND b.store='sqlite'",
                       "a.slug NOT LIKE 'hint:%'")
        )
        return summary
    finally:
        if own_cx is not None:
            own_cx.close()


def _check_artifacts(kge_dir, backups_dir, now):
    staging_dirs = []
    orphan_snapshots = []
    if kge_dir.is_dir():
        for entry in kge_dir.iterdir():
            if entry.name.startswith(STAGING_PREFIX):
                staging_dirs.append(str(entry))
    if backups_dir.is_dir() and not backups_dir.is_symlink():
        for entry in backups_dir.iterdir():
            if entry.name.startswith(CREATING_PREFIX):
                orphan_snapshots.append(str(entry))
            elif not entry.name.startswith(".") and (entry.is_symlink() or (entry.is_dir() and not (entry / MANIFEST_NAME).is_file())):
                orphan_snapshots.append(str(entry))

    lock_path = kge_dir / "memory.lock"
    # Writers reuse the same inode. Neither its age nor an active OS lock
    # indicates an abandoned writer. Never create, chmod or unlink it here.
    lock_info = {"exists": False, "stale": False, "held": None, "age_seconds": 0.0}
    try:
        info = lock_path.lstat()
        if stat.S_ISREG(info.st_mode):
            lock_info.update(exists=True, age_seconds=round(max(0.0, now - info.st_mtime), 2))
            with _locked_file(lock_path, blocking=False, probe=True):
                lock_info["held"] = False
    except TimeoutError:
        lock_info["held"] = True
    except (OSError, ValueError):
        pass

    wal_path = kge_dir / "memory.sqlite-wal"
    shm_path = kge_dir / "memory.sqlite-shm"
    wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0
    return {
        "staging_dirs": staging_dirs,
        "orphan_snapshots": orphan_snapshots,
        "lock": lock_info,
        "wal_bytes": wal_bytes,
        "shm_exists": shm_path.exists(),
    }


def doctor(root, cx=None):
    """Run comprehensive backup, integrity, permission, and hygiene diagnostics."""
    root = Path(root)
    kge_dir = _kge_dir(root)
    backups_dir = _backups_dir(root)
    now = _utc_now()
    recommendations = []

    memory_health = None
    try:
        from . import search  # type: ignore[attr-defined]

        sqlite_path = kge_dir / SQLITE_NAME
        if cx is not None:
            memory_health = search.memory_health(cx, root)
        elif sqlite_path.is_file() and not sqlite_path.is_symlink():
            tmp_cx = sqlite3.connect(f"file:{quote(str(sqlite_path.resolve()))}?mode=ro", uri=True, timeout=5)
            tmp_cx.row_factory = sqlite3.Row
            try:
                memory_health = search.memory_health(tmp_cx, root)
            finally:
                tmp_cx.close()
    except (ImportError, AttributeError, sqlite3.Error):
        memory_health = None
    if memory_health is None:
        memory_health = _fallback_memory_health(root, cx=cx)

    backups = []
    latest_validation = None
    backup_error = None
    try:
        backups = list_backups(root)
        if backups:
            latest_validation = validate_backup(backups[0]["path"])
    except (OSError, ValueError) as error:
        backup_error = str(error)

    permissions = _audit_permissions(kge_dir, backups_dir)
    gitignore = _check_gitignore(root)
    artifacts = _check_artifacts(kge_dir, backups_dir, now)
    legacy = _pending_legacy_summary(root, cx=cx)
    if legacy["encoding_issues"]:
        recommendations.append("Possible UTF-8 mojibake in YAML notes. Review encoding_issues before editing.")

    if backup_error:
        recommendations.append(f"Inspect backup storage error: {backup_error}")
    elif not backups:
        recommendations.append("Create an initial snapshot with 'kge backup'.")
    elif latest_validation is not None and not latest_validation["valid"]:
        recommendations.append(
            f"Latest backup {backups[0]['snapshot_id']} failed validation: "
            + "; ".join(latest_validation["errors"])
        )
    elif backups and (now - backups[0]["created_at"]) > 86400 * 2:
        recommendations.append("Latest backup is more than 2 days old; run 'kge backup'.")

    if not gitignore["backups_ignored"]:
        recommendations.append("Add '.kge/backups/' to .gitignore.")
    if not gitignore["staging_ignored"]:
        recommendations.append("Add '.kge/.restore-staging-*/' to .gitignore.")
    if permissions["issues"]:
        recommendations.append("Tighten KGE backup/storage permissions to 0700 (dirs) and 0600 (files).")
    if artifacts["staging_dirs"]:
        recommendations.append(f"Clean up leftover restore staging dir(s): {', '.join(artifacts['staging_dirs'])}.")
    if artifacts["orphan_snapshots"]:
        recommendations.append(f"Inspect incomplete/orphan backup entries: {', '.join(artifacts['orphan_snapshots'])}.")
    if artifacts["wal_bytes"] > WAL_WARN_BYTES:
        recommendations.append("SQLite WAL file is large; consider checkpointing.")
    qc = memory_health.get("quick_check") if isinstance(memory_health, dict) else None
    if isinstance(qc, dict):
        qc_ok = bool(qc.get("ok"))
    else:
        qc_ok = qc in ("ok", "missing", None)

    db_exists = (
        bool(memory_health["db"].get("exists"))
        if isinstance(memory_health, dict) and isinstance(memory_health.get("db"), dict)
        else (
            bool(memory_health.get("db_exists"))
            if isinstance(memory_health, dict) and "db_exists" in memory_health
            else qc != "missing"
        )
    )
    schema_version = memory_health.get("schema_version") if isinstance(memory_health, dict) else None
    journal_mode = memory_health.get("journal_mode") if isinstance(memory_health, dict) else None
    health_flag = memory_health.get("healthy") if isinstance(memory_health, dict) else None

    db_ok = qc_ok
    db_issue_noted = False
    if not qc_ok:
        recommendations.append("SQLite quick_check failed; restore from a validated backup or inspect memory.sqlite.")
        db_issue_noted = True
    try:
        from . import db as _db  # type: ignore[attr-defined]

        expected_schema = int(_db.SCHEMA_VERSION)
    except Exception:
        expected_schema = 8
    if db_exists and isinstance(schema_version, int) and schema_version < expected_schema:
        db_ok = False
        recommendations.append(
            f"Upgrade schema to v{expected_schema} and import legacy records with 'kge migrate-legacy'."
        )
        db_issue_noted = True
    elif legacy["pending"]:
        recommendations.append("Legacy history/YAML data detected; run 'kge migrate-legacy' to import.")
    if db_exists and isinstance(journal_mode, str) and journal_mode.lower() != "wal":
        db_ok = False
        recommendations.append(
            f"SQLite journal_mode is '{journal_mode}' (expected 'wal'); reopen with KGE to enable WAL."
        )
        db_issue_noted = True
    if health_flag is False:
        db_ok = False
        if not db_issue_noted:
            recommendations.append(
                "Memory health check reported unhealthy state; inspect warnings and run 'kge migrate-legacy' or restore from backup."
            )

    backup_ok = backup_error is None and (latest_validation is None or latest_validation["valid"])
    ok = bool(db_ok and backup_ok and not any("Symlink detected" in i for i in permissions["issues"]))

    return {
        "ok": ok,
        "memory_health": memory_health,
        "backups": {
            "count": len(backups),
            "latest": backups[0] if backups else None,
            "latest_validation": latest_validation,
            "error": backup_error,
        },
        "permissions": permissions,
        "gitignore": gitignore,
        "artifacts": artifacts,
        "encoding_issues": legacy.pop("encoding_issues"),
        "legacy_import": legacy,
        "recommendations": recommendations,
        "deletion_policy_note": DELETION_POLICY_NOTE,
    }
