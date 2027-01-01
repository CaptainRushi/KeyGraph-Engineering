"""Exercises Git-only project memory on real local Git worktrees."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE))
from kge import git_activity, mcp_server, project_sessions, tools


def git(root, *args):
    return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                          cwd=root, capture_output=True, text=True, check=True).stdout.strip()


class GitActivityTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve() / "main checkout"
        self.root.mkdir()
        self.other = self.root.parent / "linked checkout"
        git(self.root, "init", "-q", "-b", "main")
        self.path = self.root / ".git/kge/activity.sqlite"

    def link(self):
        (self.root / "billing.py").write_text("raw_text_marker")
        git(self.root, "add", "billing.py")
        git(self.root, "commit", "-qm", "Invoice cents", "-m", "body_marker")
        git(self.root, "worktree", "add", "-qb", "feature", str(self.other))

    def test_no_memory_backfill_incremental_dedup_and_handoff(self):
        self.link()
        for root in (self.root, self.other):
            (root / "unseen tax.txt").write_text("file body")
        index = project_sessions.Index(self.root)
        report = index.activity
        self.assertEqual((report["scanned"], report["without_memory"], report["skipped"]), (2, 2, 0))
        self.assertEqual((report["commits_added"], report["snapshots_added"]), (1, 1))
        self.assertEqual(index.query()["sessions"], [])
        fact, = index.query("invoice")["observations"]
        self.assertEqual(fact["files"], ["billing.py"])
        self.assertEqual(len(index.query(ref=fact["ref"])["observations"][0]["origins"]), 2)
        pending, = index.recall("unseen")
        self.assertEqual(pending["status"], "pending")
        self.assertIn(pending["ref"], project_sessions.resume(self.root, 280)["handoff_yaml"])
        before = self.path.read_bytes()
        with patch.object(git_activity, "_commits", side_effect=AssertionError("unchanged head")):
            self.assertEqual(project_sessions.Index(self.other).activity["changed"], 0)
        self.assertEqual(before, self.path.read_bytes())
        for root in (self.root, self.other):
            self.assertFalse((root / ".kge").exists())
        git(self.other, "add", "unseen tax.txt")
        git(self.other, "commit", "-qm", "Integrate excise")
        updated = project_sessions.Index(self.root)
        self.assertEqual(updated.activity["commits_added"], 1)
        self.assertEqual(updated.query("excise")["observations"][0]["branch"], "feature")
        self.assertIn("excise", tools.for_root(self.root).kge_recall("excise", use_semantic=False))
        git(self.other, "switch", "--detach")
        self.assertEqual(project_sessions.Index(self.root).activity["commits_added"], 0)

    def test_pending_retirement_and_search_after_worktree_removal(self):
        self.link()
        file = self.other / "billing.py"
        file.write_text("amended")
        git(self.other, "add", "billing.py")
        file.write_text("amended again")
        index = project_sessions.Index(self.root)
        item = index.query()["observations"][0]
        self.assertEqual(item["files"], ["MM billing.py"])
        self.assertEqual(item["source"], "git")
        git(self.root, "worktree", "remove", "--force", str(self.other))
        old, = project_sessions.Index(self.root).query(ref=item["ref"])["observations"]
        self.assertEqual(old["status"], "historical")
        self.assertFalse(old["next_action"])

    def test_privacy_and_both_opt_outs(self):
        self.link()
        for key in ("KGE_SHARED_MEMORY", "KGE_GIT_ACTIVITY"):
            with patch.dict(os.environ, {key: "0"}):
                self.assertFalse(project_sessions.Index(self.root).activity["enabled"])
                self.assertFalse(self.path.exists())
                self.assertIsNone(mcp_server._watch(self.root))
        for name in (".env.local", "id_rsa", "credentials.txt", "store.pem"):
            (self.other / name).write_text("dummy")
        git(self.other, "add", ".")
        git(self.other, "commit", "-qm", "token=never_capture_this")
        (self.other / ".env.test").write_text("dummy")
        (self.other / "harmless.txt").write_text("untracked_marker")
        data = project_sessions.Index(self.root).query()
        self.assertEqual(len(data["observations"]), 3)
        for marker in ("never_capture_this", "raw_text_marker", "body_marker", "untracked_marker",
                       ".env", "id_rsa", "credentials.txt", "store.pem", str(self.other)):
            self.assertNotIn(marker.encode(), self.path.read_bytes())
        with patch.dict(os.environ, {"KGE_GIT_ACTIVITY": "0"}):
            self.assertFalse(project_sessions.Index(self.root).query()["observations"])

    def test_unborn_and_linked_database_guard(self):
        self.assertEqual(project_sessions.Index(self.root).activity["scanned"], 1)
        self.assertEqual(project_sessions.Index(self.root).query()["observations"], [])
        external = self.root.parent / "outside"
        external.write_bytes(b"unchanged")
        try:
            self.path.with_name("activity.sqlite-journal").symlink_to(external)
        except OSError:
            self.skipTest("Symlinks unavailable")
        self.assertFalse(project_sessions.Index(self.root).activity["enabled"])
        self.assertEqual(external.read_bytes(), b"unchanged")

    def test_mcp_watcher_discovers_changes_without_another_call(self):
        self.link()
        with patch.dict(os.environ, {"KGE_WATCH_SECONDS": "0"}):
            self.assertIsNone(mcp_server._watch(self.root))
        proc = subprocess.Popen([sys.executable, "-m", "kge.mcp_server", "--root", str(self.root)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                env={**os.environ, "PYTHONPATH": str(PACKAGE), "KGE_WATCH_SECONDS": "1"})
        try:
            request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "kge_init", "arguments": {}}}
            proc.stdin.write(json.dumps(request) + "\n")
            proc.stdin.flush()
            response = json.loads(proc.stdout.readline())["result"]["structuredContent"]
            self.assertEqual(response["git_activity"]["without_memory"], 1)
            (self.other / "newfile.py").write_text("dummy")
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                db = sqlite3.connect(self.path)
                found = db.execute("SELECT 1 FROM facts WHERE files LIKE '%newfile.py%'").fetchone()
                db.close()
                if found:
                    break
                time.sleep(.1)
            self.assertTrue(found)
            self.assertFalse((self.other / ".kge").exists())
        finally:
            proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0)
