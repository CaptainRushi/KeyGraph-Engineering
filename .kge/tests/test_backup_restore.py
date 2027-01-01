"""Backup, restore, tamper rejection, retention, and doctor tests (stdlib unittest)."""

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest

PACKAGE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE_DIR))

from kge import backup, capture, db, sessions, verification, verifier, work  # noqa: E402

COUNT_TABLES = (
    "nodes",
    "edges",
    "aliases",
    "session_records",
    "session_events",
    "checkpoint_revisions",
    "verification_history",
    "memory_revisions",
    "work_checkpoints",
    "check_receipts",
)


def _table_counts(cx):
    return {t: cx.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in COUNT_TABLES}


def _repack_tar(src_dir, dst_archive, *, extra_symlink=False, traversal=False):
    with tarfile.open(dst_archive, "w:gz") as tf:
        for path in sorted(Path(src_dir).iterdir()):
            tf.add(path, arcname=path.name)
        if extra_symlink:
            info = tarfile.TarInfo(name="evil_link")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tf.addfile(info)
        if traversal:
            info = tarfile.TarInfo(name="../escape.txt")
            data = b"boom"
            info.size = len(data)
            import io
            tf.addfile(info, io.BytesIO(data))


class BackupRestoreTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(dir=os.environ.get("KGE_TEST_TMPDIR", PACKAGE_DIR.parent))
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name) / "repo"
        self.root.mkdir(parents=True)
        (self.root / ".gitignore").write_text(".kge/backups/\n.kge/.restore-staging-*/\n", encoding="utf-8")

    def _seed(self, root):
        with closing(db.connect(root)) as cx:
            db.upsert_node(cx, "auth:policy", ok_note="Require MFA", score=0.95)
            db.learn_alias(cx, "mfa policy", "kw", "#auth:policy")
            sessions.start_session(cx, root, "bk-s1", agent="codex", goal="Backup parity check")
            capture.record_event(cx, root, "bk-s1", "decision", summary="Use SHA-256 manifests", tool_use_id="bk-e1")
            work.save(
                cx, root, "bk-task", goal="Backup parity check", progress=["seeded"],
                next_step="restore", session_id="bk-s1", agent="codex",
            )
            verification.verify(root, [sys.executable, "-c", "print('ok')"], "tests", task="bk-task", session_id="bk-s1")
            counts = _table_counts(cx)
        # Seed YAML files directly (no PyYAML required under python3 -S).
        mem_yaml = root / ".kge" / "memory.yaml"
        arch_yaml = root / ".kge" / "archive.yaml"
        mem_yaml.write_text('{"version": "kge-dict-v2", "keywords": {"bk": {"ok": "kept"}}}\n', encoding="utf-8")
        arch_yaml.write_text('{"version": "kge-dict-v2", "keywords": {}}\n', encoding="utf-8")
        os.chmod(mem_yaml, 0o600)
        os.chmod(arch_yaml, 0o600)
        return counts, mem_yaml.read_text(encoding="utf-8"), arch_yaml.read_text(encoding="utf-8")

    def test_backup_list_validate_export_and_clean_checkout_restore(self):
        expected_counts, expected_mem, expected_arch = self._seed(self.root)
        archive_path = Path(self.tmpdir.name) / "export.kge"
        created = backup.create_backup(self.root, label="parity", reason="manual", output=archive_path, prune=False)
        snap_dir = Path(created["path"])
        self.assertTrue(snap_dir.is_dir())
        self.assertTrue(archive_path.is_file())

        # Restrictive permissions on POSIX.
        self.assertEqual(stat.S_IMODE(snap_dir.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(snap_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((snap_dir / "memory.sqlite").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((snap_dir / "manifest.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(archive_path.stat().st_mode), 0o600)

        listed = backup.list_backups(self.root)
        self.assertTrue(any(b["snapshot_id"] == created["snapshot_id"] for b in listed))
        self.assertTrue(backup.validate_backup(snap_dir)["valid"])
        self.assertTrue(backup.validate_backup(created["snapshot_id"], root=self.root)["valid"])
        self.assertTrue(backup.validate_backup(archive_path)["valid"])

        # Restore into a completely clean checkout from the portable .kge archive.
        clean = Path(self.tmpdir.name) / "clean_checkout"
        clean.mkdir()
        restored = backup.restore_backup(clean, archive_path, dry_run=False, confirm=True)
        self.assertTrue(restored["restored"])
        with closing(db.connect(clean)) as rcx:
            self.assertEqual(_table_counts(rcx), expected_counts)
            self.assertEqual(rcx.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual((clean / ".kge" / "memory.yaml").read_text(encoding="utf-8"), expected_mem)
        self.assertEqual((clean / ".kge" / "archive.yaml").read_text(encoding="utf-8"), expected_arch)

    def test_rejects_corrupted_tampered_extra_symlink_and_traversal_backups(self):
        expected_counts, _, _ = self._seed(self.root)
        created = backup.create_backup(self.root, label="orig", prune=False)
        snap_dir = Path(created["path"])

        cases = {}
        # 1. Tampered manifest
        d1 = Path(self.tmpdir.name) / "tamper_manifest"
        shutil.copytree(snap_dir, d1)
        m = json.loads((d1 / "manifest.json").read_text(encoding="utf-8"))
        m["files"]["memory.sqlite"]["sha256"] = "0" * 64
        (d1 / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
        cases["tampered_manifest"] = d1

        # 2. Tampered SQLite bytes
        d2 = Path(self.tmpdir.name) / "tamper_sqlite"
        shutil.copytree(snap_dir, d2)
        db_file = d2 / "memory.sqlite"
        data = bytearray(db_file.read_bytes())
        data[len(data) // 2] ^= 0xFF
        db_file.write_bytes(bytes(data))
        cases["tampered_sqlite"] = d2

        # 3. Extra unexpected file
        d3 = Path(self.tmpdir.name) / "extra_file"
        shutil.copytree(snap_dir, d3)
        (d3 / "unexpected.txt").write_text("sneaky", encoding="utf-8")
        cases["extra_file"] = d3

        # 4. Symlink inside backup dir
        d4 = Path(self.tmpdir.name) / "symlink_dir"
        shutil.copytree(snap_dir, d4)
        (d4 / "bad_link").symlink_to("/etc/passwd")
        cases["symlink_dir"] = d4

        # 5. Symlink member in .kge archive
        a1 = Path(self.tmpdir.name) / "symlink.kge"
        _repack_tar(snap_dir, a1, extra_symlink=True)
        cases["symlink_archive"] = a1

        # 6. Path traversal member in .kge archive
        a2 = Path(self.tmpdir.name) / "traversal.kge"
        _repack_tar(snap_dir, a2, traversal=True)
        cases["traversal_archive"] = a2

        # 7. Trailing bytes / concatenated gzip member / truncated .kge archive
        import gzip

        clean_archive = Path(self.tmpdir.name) / "clean.kge"
        _repack_tar(snap_dir, clean_archive)
        clean_bytes = clean_archive.read_bytes()

        a3 = Path(self.tmpdir.name) / "trailing_garbage.kge"
        a3.write_bytes(clean_bytes + b"trailing-garbage")
        cases["trailing_garbage_archive"] = a3

        a4 = Path(self.tmpdir.name) / "trailing_null.kge"
        a4.write_bytes(clean_bytes + b"\x00")
        cases["trailing_null_archive"] = a4

        a5 = Path(self.tmpdir.name) / "concat_gzip.kge"
        a5.write_bytes(clean_bytes + gzip.compress(b"sneaky-second-stream"))
        cases["concat_gzip_archive"] = a5

        a6 = Path(self.tmpdir.name) / "truncated.kge"
        a6.write_bytes(clean_bytes[:-8])
        cases["truncated_archive"] = a6

        for name, target in cases.items():
            with self.subTest(case=name):
                val = backup.validate_backup(target)
                self.assertFalse(val["valid"], f"Expected invalid for {name}")
                with self.assertRaises(ValueError):
                    backup.restore_backup(self.root, target, confirm=True)

        # Existing live DB remains completely undamaged.
        with closing(db.connect(self.root)) as cx:
            self.assertEqual(_table_counts(cx), expected_counts)
            self.assertEqual(cx.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_dry_run_confirm_guard_pre_restore_snapshot_and_rollback(self):
        self._seed(self.root)
        bk1 = backup.create_backup(self.root, label="v1", prune=False)
        with closing(db.connect(self.root)) as cx:
            sessions.start_session(cx, self.root, "bk-s2", goal="Added after v1")

        # Dry run leaves live target untouched.
        plan = backup.restore_backup(self.root, bk1["snapshot_id"], dry_run=True, confirm=False)
        self.assertTrue(plan["dry_run"])
        self.assertFalse(plan["restored"])
        with closing(db.connect(self.root)) as cx:
            self.assertEqual(cx.execute("SELECT count(*) FROM session_records WHERE session_id='bk-s2'").fetchone()[0], 1)

        # confirm=False refuses live restore.
        with self.assertRaises(ValueError):
            backup.restore_backup(self.root, bk1["snapshot_id"], dry_run=False, confirm=False)

        # Live restore creates a pre-restore snapshot and restores v1 state.
        res = backup.restore_backup(self.root, bk1["snapshot_id"], dry_run=False, confirm=True)
        self.assertTrue(res["restored"])
        self.assertTrue(res.get("pre_restore_backup"))
        with closing(db.connect(self.root)) as cx:
            self.assertEqual(cx.execute("SELECT count(*) FROM session_records WHERE session_id='bk-s2'").fetchone()[0], 0)

        # Simulate a post-swap integrity check failure and confirm rollback preserves live state.
        bk2 = backup.create_backup(self.root, label="v2", prune=False)
        orig_check = backup._integrity_check_readonly
        calls = {"n": 0}

        def fail_on_post_swap(path, quick=False):
            calls["n"] += 1
            if calls["n"] >= 3:
                return False, ["simulated failure"]
            return orig_check(path, quick=quick)

        backup._integrity_check_readonly = fail_on_post_swap
        try:
            with self.assertRaises((ValueError, RuntimeError, OSError)):
                backup.restore_backup(self.root, bk2["snapshot_id"], dry_run=False, confirm=True)
        finally:
            backup._integrity_check_readonly = orig_check

        with closing(db.connect(self.root)) as cx:
            self.assertEqual(cx.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(cx.execute("SELECT count(*) FROM session_records WHERE session_id='bk-s1'").fetchone()[0], 1)

    def test_daily_pruning_keeps_all_manual_snapshots_for_the_utc_day(self):
        with closing(db.connect(self.root)):
            pass
        start = 1767225600.0
        first = backup.create_backup(self.root, label="pre-init", now=start)
        second = backup.create_backup(self.root, label="pre-import", now=start + 10)
        daily = backup.maybe_daily_backup(self.root, now=start + 21)
        self.assertIsNotNone(daily)
        for item in (first, second, daily):
            self.assertIn(item["snapshot_id"], daily["pruned"]["kept"])
            self.assertTrue(backup.validate_backup(item["snapshot_id"], root=self.root)["valid"])
        self.assertIsNone(backup.maybe_daily_backup(self.root, now=start + 22))

    def test_doctor_distinguishes_idle_and_held_locks_regardless_of_age(self):
        with closing(db.connect(self.root)):
            pass
        path = self.root / ".kge" / "memory.lock"
        self.assertFalse(backup.doctor(self.root)["artifacts"]["lock"]["exists"])
        self.assertFalse(path.exists())
        path.touch(mode=0o600)
        os.utime(path, (1000000000, 1000000000))
        before = path.stat()
        idle = backup.doctor(self.root)
        self.assertFalse(idle["artifacts"]["lock"]["stale"])
        self.assertIs(idle["artifacts"]["lock"]["held"], False)
        self.assertNotIn("Stale lock", str(idle["recommendations"]))
        with backup._locked_file(path):
            held = backup.doctor(self.root)["artifacts"]["lock"]
            self.assertIs(held["held"], True)
            self.assertFalse(held["stale"])
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(path.stat().st_ino, before.st_ino)

    def test_daily_snapshot_once_per_utc_day_and_gfs_retention(self):
        self._seed(self.root)
        t_day1 = 1767225600.0  # 2026-01-01T00:00:00Z
        first = backup.maybe_daily_backup(self.root, now=t_day1)
        second = backup.maybe_daily_backup(self.root, now=t_day1 + 3600)
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        third = backup.maybe_daily_backup(self.root, now=t_day1 + 86400)
        self.assertIsNotNone(third)

        # Create daily snapshots across 120 days + a recent pre-restore snapshot.
        for days_ago in range(2, 120, 4):
            backup.create_backup(
                self.root, label=f"d-{days_ago}", reason="daily", prune=False,
                now=t_day1 + 86400 * 120 - days_ago * 86400,
            )
        pre = backup.create_backup(
            self.root, label="safety", reason="pre-restore", prune=False,
            now=t_day1 + 86400 * 120,
        )
        pruned = backup.prune_backups(
            self.root, keep_daily=7, keep_weekly=4, keep_monthly=3,
            now=t_day1 + 86400 * 120,
        )
        self.assertIn(pre["snapshot_id"], pruned["pre_restore_kept"])
        self.assertTrue(pruned["deleted"])
        self.assertLessEqual(len(pruned["kept"]), 7 + 4 + 3 + 2)

    def test_backups_excluded_from_gitignore_secret_paths_and_fingerprint(self):
        repo_gitignore = (PACKAGE_DIR.parent / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".kge/backups/", repo_gitignore)
        self.assertTrue(db.is_secret_path(".kge/backups/snap-1/memory.sqlite"))
        self.assertTrue(db.is_secret_path(".kge/.restore-staging-abc/memory.sqlite"))

        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=self.root, check=True)
        fp_before = verifier.worktree_fingerprint(self.root)
        self._seed(self.root)
        backup.create_backup(self.root, label="fp-check", prune=False)
        fp_after = verifier.worktree_fingerprint(self.root)
        self.assertEqual(fp_before, fp_after)

    def test_doctor_reports_health_and_deletion_policy_note(self):
        self._seed(self.root)
        backup.create_backup(self.root, label="doc", prune=False)
        report = backup.doctor(self.root)
        self.assertIn("deletion_policy_note", report)
        self.assertTrue(report["deletion_policy_note"])
        self.assertTrue(report["memory_health"]["healthy"])
        self.assertTrue(report["backups"]["latest_validation"]["valid"])
        self.assertTrue(report["gitignore"]["backups_ignored"])
        self.assertEqual(report["permissions"]["issues"], [])
        self.assertTrue(report["ok"], f"Expected doctor ok=True, got: {report['memory_health']['quick_check']}")


if __name__ == "__main__":
    unittest.main()
