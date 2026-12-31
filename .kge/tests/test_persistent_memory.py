"""Persistent session memory tests for KGE v2.3.0 (stdlib unittest, python3 -S safe)."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

PACKAGE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE_DIR))

from kge import capture, db, graph, packer, search, sessions, verification, verifier, work  # noqa: E402

try:
    import yaml  # type: ignore
except ModuleNotFoundError:
    yaml = None


def _all_text_in_history_tables(cx):
    chunks = []
    for table in (
        "session_records",
        "session_events",
        "checkpoint_revisions",
        "verification_history",
        "memory_revisions",
    ):
        for row in cx.execute(f"SELECT * FROM {table}"):
            chunks.append(json.dumps(dict(row), ensure_ascii=True))
    return "\n".join(chunks)


class PersistentMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(dir=os.environ.get("KGE_TEST_TMPDIR", PACKAGE_DIR.parent))
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.cx = db.connect(self.root)
        self.addCleanup(self.cx.close)

    def _init_git(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.name", "KGE Test"], cwd=self.root, check=True)

    def _write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_v5_and_v6_migrations_and_idempotent_legacy_import(self):
        for start_version in (5, 6, 7):
            with self.subTest(start_version=start_version):
                root = self.root / f"mig-v{start_version}"
                db_path = root / ".kge" / "memory.sqlite"
                db_path.parent.mkdir(parents=True)
                with closing(sqlite3.connect(db_path)) as legacy:
                    legacy.executescript(db.SCHEMA)
                    legacy.executescript(db.MIGRATION_2)
                    legacy.executescript(db.MIGRATION_3)
                    legacy.executescript(db.MIGRATION_4)
                    legacy.executescript(db.MIGRATION_5)
                    if start_version == 6:
                        legacy.execute("ALTER TABLE nodes ADD COLUMN labels TEXT NOT NULL DEFAULT '[]'")
                        legacy.executescript(db.MIGRATION_8)
                    elif start_version == 7:
                        legacy.executescript(db.MIGRATION_7)
                    legacy.execute(f"PRAGMA user_version={start_version}")
                    legacy.execute(
                        "INSERT INTO nodes(slug,parent,tier,score,where_ref,git_hash,ok_note,fail_note,"
                        "out_tokens,last_hit_turn,updated_at,scope,kind) VALUES "
                        "('auth:retry',NULL,1,0.95,'src/auth.py:1','','Keep backoff jitter','','',1,1700000010,'*','decision')"
                    )
                    legacy.execute(
                        "INSERT INTO aliases(phrase,kind,target,hits,scope) VALUES ('retry backoff','kw','#auth:retry',2,'*')"
                    )
                    legacy.execute(
                        "INSERT INTO sessions(session_id,anchors,delta,turn_count,created_at,scope) VALUES "
                        "('leg-s1','auth:retry','Started auth retry work',3,1700000020,'*')"
                    )
                    legacy.execute(
                        "INSERT INTO work_checkpoints(scope,task,session_id,status,revision,state,updated) VALUES "
                        "('*','retry-task','leg-s1','open',2,?,1700000030)",
                        (json.dumps({"goal": "Fix retry loop", "progress": ["added jitter"], "next_step": "verify"}),),
                    )
                    legacy.execute(
                        "INSERT INTO check_receipts(scope,task,invocation,kind,label,result,snapshot,exit_code,finished,reason) VALUES "
                        "('*','retry-task','inv-1','tests','pytest','passed','snap-1',0,1700000040,'ok')"
                    )
                    if start_version == 6:
                        legacy.execute("UPDATE nodes SET labels=?", ('["retry"]',))
                    legacy.commit()

                with closing(db.connect(root)) as upgraded:
                    self.assertEqual(upgraded.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
                    self.assertEqual(upgraded.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    labels = upgraded.execute("SELECT labels FROM nodes WHERE slug='auth:retry'").fetchone()[0]
                    self.assertEqual(json.loads(labels), ["retry"] if start_version == 6 else [])
                    self.assertEqual(upgraded.execute("SELECT count(*) FROM memory_embeddings").fetchone()[0], 0)
                    self.assertEqual(upgraded.execute("SELECT count(*) FROM nodes WHERE slug='auth:retry'").fetchone()[0], 1)
                    self.assertEqual(upgraded.execute("SELECT count(*) FROM aliases WHERE phrase='retry backoff'").fetchone()[0], 1)
                    self.assertEqual(upgraded.execute("SELECT count(*) FROM sessions WHERE session_id='leg-s1'").fetchone()[0], 1)
                    self.assertEqual(upgraded.execute("SELECT count(*) FROM work_checkpoints WHERE task='retry-task'").fetchone()[0], 1)
                    self.assertEqual(upgraded.execute("SELECT count(*) FROM check_receipts WHERE invocation='inv-1'").fetchone()[0], 1)

                    first = sessions.import_legacy(upgraded, root, include_yaml=False)
                    self.assertEqual(first["sessions"], 1)
                    self.assertGreaterEqual(first["events"], 1)
                    self.assertEqual(first["checkpoints"], 1)
                    self.assertEqual(first["verifications"], 1)
                    self.assertGreaterEqual(first["revisions"], 1)

                    sr = upgraded.execute(
                        "SELECT started_at, updated_at, incomplete_flag FROM session_records WHERE session_id='leg-s1'"
                    ).fetchone()
                    self.assertIsNotNone(sr)
                    self.assertEqual(sr["started_at"], 1700000020)
                    self.assertEqual(sr["incomplete_flag"], 1)

                    second = sessions.import_legacy(upgraded, root, include_yaml=False)
                    self.assertEqual(second["sessions"], 0)
                    self.assertEqual(second["events"], 0)
                    self.assertEqual(second["checkpoints"], 0)
                    self.assertEqual(second["verifications"], 0)
                    self.assertEqual(second["revisions"], 0)

    def test_crash_recovery_and_interrupted_session_detection(self):
        sessions.start_session(self.cx, self.root, "crash-s1", agent="codex", goal="Persist before crash")
        # Spawn a subprocess that commits 3 events, starts an uncommitted write, then dies via os._exit(1).
        script = (
            "import os, sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(PACKAGE_DIR)!r})\n"
            "from kge import db, capture\n"
            f"root = Path({str(self.root)!r})\n"
            "cx = db.connect(root)\n"
            "for i in range(3):\n"
            "    capture.record_event(cx, root, 'crash-s1', 'decision', summary=f'committed-{i}', tool_use_id=f'c{i}')\n"
            "cx.execute('BEGIN IMMEDIATE')\n"
            "cx.execute(\"INSERT INTO session_events(event_id,dedup_key,session_id,event_type,timestamp,summary_text) "
            "VALUES ('evt_uncommitted','dk_uncommitted','crash-s1','decision',1,'should-rollback')\")\n"
            "os._exit(42)\n"
        )
        proc = subprocess.run([sys.executable, "-S", "-c", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 42, proc.stderr)

        with closing(db.connect(self.root)) as reopened:
            self.assertEqual(reopened.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            summaries = [
                r["summary_text"]
                for r in reopened.execute("SELECT summary_text FROM session_events WHERE session_id='crash-s1'")
            ]
            for i in range(3):
                self.assertIn(f"committed-{i}", summaries)
            self.assertNotIn("should-rollback", summaries)

            # Backdate updated_at so detect_interrupted_sessions treats it as stale active.
            stale_ts = time.time() - 7200
            with db.durable_write(reopened):
                reopened.execute(
                    "UPDATE session_records SET updated_at=?, status='active', ended_at=NULL WHERE session_id='crash-s1'",
                    (stale_ts,),
                )
            affected = capture.detect_interrupted_sessions(reopened, stale_after_seconds=3600)
            self.assertIn("crash-s1", affected)
            row = reopened.execute(
                "SELECT status, incomplete_flag FROM session_records WHERE session_id='crash-s1'"
            ).fetchone()
            self.assertEqual(row["status"], "interrupted")
            self.assertEqual(row["incomplete_flag"], 1)
            self.assertEqual(
                reopened.execute(
                    "SELECT count(*) FROM session_events WHERE session_id='crash-s1' AND event_type='interrupted'"
                ).fetchone()[0],
                1,
            )

    def test_hook_replay_deduplication(self):
        sessions.start_session(self.cx, self.root, "replay-s1", agent="codex", goal="Dedup check")
        results = [
            capture.record_event(
                self.cx,
                self.root,
                "replay-s1",
                "tool_action",
                summary="Ran focused unit tests",
                tool_use_id="tool-xyz-1",
                turn_id="turn-1",
                timestamp=1700000100.0,
            )
            for _ in range(4)
        ]
        self.assertEqual(sum(1 for r in results if r["inserted"]), 1)
        self.assertEqual(len({r["dedup_key"] for r in results}), 1)
        self.assertEqual(
            self.cx.execute(
                "SELECT count(*) FROM session_events WHERE session_id='replay-s1' AND event_type='tool_action'"
            ).fetchone()[0],
            1,
        )

    def test_cross_agent_resume_handoff_budget_and_fields(self):
        self._init_git()
        self._write("src/retry.py", "def retry():\n    return 1\n")
        sessions.start_session(self.cx, self.root, "handoff-s1", agent="claude-code", goal="Fix HTTP retry jitter")
        capture.record_event(
            self.cx, self.root, "handoff-s1", "decision", summary="Use capped exponential backoff with jitter", tool_use_id="d1"
        )
        capture.record_event(
            self.cx, self.root, "handoff-s1", "dead_end", summary="Fixed 50ms sleep caused thundering herd", tool_use_id="f1"
        )
        work.save(
            self.cx,
            self.root,
            "retry-jitter",
            goal="Fix HTTP retry jitter",
            progress=["Added jitter helper"],
            completed=["Reproduced burst failure"],
            failed_attempts=["Fixed 50ms sleep caused thundering herd"],
            pending=["Verify timeout ceiling edge case"],
            next_step="Run retry unit tests",
            files=["src/retry.py:1"],
            references=["auth:retry-policy"],
            session_id="handoff-s1",
            agent="claude-code",
        )
        res = verification.verify(
            self.root, [sys.executable, "-c", "print('ok')"], "tests", task="retry-jitter", session_id="handoff-s1"
        )
        self.assertEqual(res, 0)

        handoff = work.handoff(
            self.cx,
            self.root,
            "retry-jitter",
            session_id="handoff-s1",
            previous_agent="claude-code",
            current_agent="codex",
            max_tokens=280,
        )
        text = handoff["handoff_yaml"]
        self.assertLessEqual(packer.est_tokens(text), 280)
        for field in (
            "session",
            "previous_agent",
            "current_agent",
            "goal",
            "completed",
            "failed_attempts",
            "pending",
            "references",
            "next_action",
        ):
            self.assertIn(field, handoff)
            self.assertIn(f"{field}:", text)
        self.assertEqual(handoff["previous_agent"], "claude-code")
        self.assertEqual(handoff["current_agent"], "codex")
        if yaml is not None:
            parsed = yaml.safe_load(text)
            self.assertEqual(parsed["session"], "handoff-s1")
            self.assertEqual(parsed["next_action"], "Run retry unit tests")

    def test_multiple_checkpoint_revisions_and_historical_retrieval(self):
        self._init_git()
        sessions.start_session(self.cx, self.root, "rev-s1", agent="codex", goal="Multi-rev task")
        r1 = work.save(
            self.cx, self.root, "multi-rev", goal="First goal", progress=["step 1"],
            next_step="Do step 2", session_id="rev-s1", agent="claude-code",
        )
        r2 = work.save(
            self.cx, self.root, "multi-rev", goal="Second goal", progress=["step 1", "step 2"],
            next_step="Do step 3", session_id="rev-s1", agent="codex",
        )
        r3 = work.save(
            self.cx, self.root, "multi-rev", goal="Final goal", progress=["step 1", "step 2", "step 3"],
            next_step="Done", status="done", session_id="rev-s1", agent="codex",
        )
        self.assertEqual([r1["revision"], r2["revision"], r3["revision"]], [1, 2, 3])
        revs = work.list_revisions(self.cx, self.root, "multi-rev")
        self.assertEqual([r["revision"] for r in revs], [3, 2, 1])
        old = work.resume(self.cx, self.root, "multi-rev", revision=1)
        self.assertEqual(old["goal"], "First goal")
        self.assertEqual(old["next_step"], "Do step 2")
        mid = work.resume(self.cx, self.root, "multi-rev", revision=2)
        self.assertEqual(mid["goal"], "Second goal")
        self.assertEqual(mid["revision"], 2)

    def test_file_anchor_revalidation_fresh_shifted_changed_missing_and_moved(self):
        self._init_git()
        lines = [f"line_{i} = {i}" for i in range(40)]
        original_path = self._write("src/anchor.py", "\n".join(lines) + "\n")
        # Store node metadata so shifted-line detection can track window hashes.
        git_hash, line_hash, window_hash = graph.anchor_hashes(self.root, "src/anchor.py:10")
        db.upsert_node(
            self.cx,
            "anchor-node",
            where_ref="src/anchor.py:10",
            git_hash=git_hash,
            line_hash=line_hash,
            window_hash=window_hash,
            score=0.9,
        )
        work.save(
            self.cx, self.root, "anchor-task", goal="Track anchors",
            files=["src/anchor.py:10"], next_step="check", session_id="anchor-s1",
        )
        ref = work.handoff(self.cx, self.root, "anchor-task")["references"][0]
        self.assertEqual(ref["status"], "fresh")

        # Shift lines down by prepending header lines.
        original_path.write_text("# hdr\n" * 5 + "\n".join(lines) + "\n", encoding="utf-8")
        ref_shifted = work.handoff(self.cx, self.root, "anchor-task")["references"][0]
        self.assertEqual(ref_shifted["status"], "shifted")
        self.assertIn(":15", ref_shifted["file"])

        # Modify content completely -> changed.
        original_path.write_text("completely_new_body = True\n", encoding="utf-8")
        ref_changed = work.handoff(self.cx, self.root, "anchor-task")["references"][0]
        self.assertEqual(ref_changed["status"], "changed")

        # Rename/move away -> original path missing.
        moved_path = self.root / "src" / "anchor_moved.py"
        original_path.rename(moved_path)
        ref_missing = work.handoff(self.cx, self.root, "anchor-task")["references"][0]
        self.assertEqual(ref_missing["status"], "missing")

        # Also verify saving new reference to moved file reports fresh, then deleting reports missing.
        work.save(
            self.cx, self.root, "anchor-task", files=["src/anchor_moved.py:1"], session_id="anchor-s1",
        )
        self.assertEqual(work.handoff(self.cx, self.root, "anchor-task")["references"][0]["status"], "fresh")
        moved_path.unlink()
        self.assertEqual(work.handoff(self.cx, self.root, "anchor-task")["references"][0]["status"], "missing")

    def test_concurrent_agents_wal_zero_loss_zero_corruption(self):
        sessions.start_session(self.cx, self.root, "conc-shared", agent="codex", goal="Concurrent stress")

        def worker(idx):
            with closing(db.connect(self.root)) as wcx:
                sid = f"conc-worker-{idx}"
                sessions.start_session(wcx, self.root, sid, agent=f"agent-{idx % 2}", goal=f"Work {idx}")
                for j in range(10):
                    capture.record_event(
                        wcx, self.root, sid, "decision",
                        summary=f"worker-{idx}-ev-{j}", tool_use_id=f"w{idx}-e{j}",
                    )
                work.save(
                    wcx, self.root, f"task-{idx}", goal=f"Goal {idx}",
                    progress=[f"done-{idx}"], session_id=sid, agent=f"agent-{idx % 2}",
                )
            return idx

        workers = 6
        with ThreadPoolExecutor(max_workers=workers) as pool:
            done = list(pool.map(worker, range(workers)))
        self.assertEqual(sorted(done), list(range(workers)))
        self.assertEqual(self.cx.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        for idx in range(workers):
            count = self.cx.execute(
                "SELECT count(*) FROM session_events WHERE session_id=? AND event_type='decision'",
                (f"conc-worker-{idx}",),
            ).fetchone()[0]
            self.assertEqual(count, 10)
            cp = self.cx.execute(
                "SELECT count(*) FROM checkpoint_revisions WHERE task=?", (f"task-{idx}",)
            ).fetchone()[0]
            self.assertEqual(cp, 1)

    def test_search_unfamiliar_wording_exact_priority_punctuation_and_dates(self):
        now = time.time()
        yesterday = now - 86400
        old = now - 86400 * 14
        sessions.start_session(
            self.cx, self.root, "s-exact", goal="General maintenance", keywords=["payment-webhook"], timestamp=old
        )
        sessions.start_session(
            self.cx, self.root, "s-prose",
            goal="Discussed payment webhook retry storm and Stripe charge refund handling",
            keywords=["billing"], timestamp=yesterday,
        )
        sessions.start_session(
            self.cx, self.root, "s-today", goal="Investigated cache invalidation bug",
            keywords=["cache"], timestamp=now,
        )
        # Ensure updated_at matches controlled timestamps for date filter checks.
        with db.durable_write(self.cx):
            self.cx.execute("UPDATE session_records SET updated_at=? WHERE session_id='s-exact'", (old,))
            self.cx.execute("UPDATE session_records SET updated_at=? WHERE session_id='s-prose'", (yesterday,))
            self.cx.execute("UPDATE session_records SET updated_at=? WHERE session_id='s-today'", (now,))

        # Exact keyword ranks ahead of prose FTS match even though older.
        exact_res = search.search_sessions(self.cx, "payment-webhook", limit=5)
        self.assertTrue(exact_res["results"])
        self.assertEqual(exact_res["results"][0]["session_id"], "s-exact")

        # Unfamiliar wording finds Stripe/charge/refund session via synonym/fallback.
        unfamiliar = search.search_sessions(self.cx, "payment refund", limit=5)
        self.assertIn("s-prose", [r["session_id"] for r in unfamiliar["results"]])

        # Punctuation / FTS5 operators never crash.
        for bad_query in (
            'auth:retry" OR (foo*',
            "NEAR(a, b) NOT -c +d",
            "***:::\"'''$$$((()))",
            "SELECT * FROM session_records; --",
        ):
            with self.subTest(query=bad_query):
                res = search.search_sessions(self.cx, bad_query)
                self.assertIn("results", res)

        # Date filters: today, yesterday, 7d.
        today_ids = {r["session_id"] for r in search.search_sessions(self.cx, "", since="today")["results"]}
        self.assertIn("s-today", today_ids)
        self.assertNotIn("s-exact", today_ids)

        yday_start, yday_end = search.parse_date_filter("yesterday", now=now)
        self.assertIsNotNone(yday_start)
        self.assertIsNotNone(yday_end)
        self.assertLess(yday_start, yday_end)

        week_ids = {r["session_id"] for r in search.search_sessions(self.cx, "", since="7d")["results"]}
        self.assertIn("s-today", week_ids)
        self.assertIn("s-prose", week_ids)
        self.assertNotIn("s-exact", week_ids)

        # Literal dotfile queries must not expand via filler-dropped relaxed OR or synonym fallback.
        sessions.start_session(
            self.cx, self.root, "s-cfg",
            goal="Legacy config limits and environment setup in next.config.ts",
            keywords=["note-limits", "note-next-config"], timestamp=now,
        )
        sessions.start_session(
            self.cx, self.root, "s-tw",
            goal="Tailwind astryx design config tweaks",
            keywords=["tailwind-astryx-design"], timestamp=now,
        )
        dot_res = search.search_sessions(self.cx, ".env.local", limit=5)
        self.assertEqual(dot_res["results"], [])

    def test_privacy_and_secret_filtering_across_all_history_tables(self):
        secrets = [
            "sk-ant-api03-SUPERSECRETKEY1234567890",
            "AKIAIOSFODNN7EXAMPLE",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            "s3cr3tPassValue!",
            "PRIVATE_KEY_BODY_MATERIAL",
            "hidden chain of thought",
        ]
        sensitive_paths = [".env", ".env.production", "certs/server.pem", ".kge/backups/snap-1/memory.sqlite"]
        sessions.start_session(self.cx, self.root, "sec-s1", agent="codex", goal="Auth rotation")
        capture.record_event(
            self.cx,
            self.root,
            "sec-s1",
            "decision",
            summary=(
                "Key sk-ant-api03-SUPERSECRETKEY1234567890 and AKIAIOSFODNN7EXAMPLE "
                "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
                "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U password=s3cr3tPassValue! "
                "-----BEGIN RSA PRIVATE KEY-----\nPRIVATE_KEY_BODY_MATERIAL\n-----END RSA PRIVATE KEY----- "
                "<thinking>hidden chain of thought</thinking>"
            ),
            payload={"token": "sk-ant-api03-SUPERSECRETKEY1234567890", "password": "s3cr3tPassValue!", "note": "ok"},
            related_files=sensitive_paths + ["src/ok.py"],
            tool_use_id="sec-ev-1",
        )
        with self.assertRaises(ValueError):
            work.save(
                self.cx,
                self.root,
                "sec-task",
                goal="Rotate creds safely with password=s3cr3tPassValue!",
                session_id="sec-s1",
            )
        work.save(
            self.cx,
            self.root,
            "sec-task",
            goal="Rotate creds safely",
            progress=["Reviewed AKIAIOSFODNN7EXAMPLE"],
            references=sensitive_paths + ["src/ok.py"],
            session_id="sec-s1",
        )
        db.record_memory_revision(
            self.cx,
            "sqlite",
            "auth:secret",
            "update",
            previous={"note": "password=s3cr3tPassValue!"},
            new={"note": "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"},
            reason="<thinking>hidden chain of thought</thinking>",
            session_id="sec-s1",
        )
        verification.verify(self.root, [sys.executable, "-c", "print('ok')"], "tests", task="sec-task", session_id="sec-s1")

        dump = _all_text_in_history_tables(self.cx)
        for secret in secrets:
            self.assertNotIn(secret, dump, f"Secret leaked into history tables: {secret}")
        for path in sensitive_paths:
            self.assertNotIn(path, dump, f"Sensitive path leaked into history tables: {path}")

    def test_explicit_session_deletion_guard_and_fk_behavior(self):
        sessions.start_session(self.cx, self.root, "del-s1", agent="codex", goal="Temp session")
        ev = capture.record_event(self.cx, self.root, "del-s1", "decision", summary="Ephemeral", tool_use_id="d1")
        work.save(self.cx, self.root, "del-task", goal="Linked checkpoint", session_id="del-s1")
        db.record_memory_revision(self.cx, "sqlite", "del:kw", "create", new={"ok": "v"}, session_id="del-s1", event_id=ev["event_id"])
        verification.verify(self.root, [sys.executable, "-c", "print('ok')"], "tests", task="del-task", session_id="del-s1")

        with self.assertRaises(ValueError):
            sessions.delete_session(self.cx, self.root, "del-s1", confirm=False)
        self.assertEqual(self.cx.execute("SELECT count(*) FROM session_records WHERE session_id='del-s1'").fetchone()[0], 1)

        deleted = sessions.delete_session(self.cx, self.root, "del-s1", confirm=True)
        self.assertTrue(deleted["deleted"])
        self.assertGreaterEqual(deleted["events_deleted"], 1)
        self.assertEqual(self.cx.execute("SELECT count(*) FROM session_records WHERE session_id='del-s1'").fetchone()[0], 0)
        self.assertEqual(self.cx.execute("SELECT count(*) FROM session_events WHERE session_id='del-s1'").fetchone()[0], 0)
        # Dependent records persist with session_id nulled out.
        self.assertIsNone(self.cx.execute("SELECT session_id FROM checkpoint_revisions WHERE task='del-task'").fetchone()[0])
        self.assertIsNone(self.cx.execute("SELECT session_id FROM verification_history WHERE task='del-task'").fetchone()[0])
        self.assertIsNone(self.cx.execute("SELECT session_id FROM memory_revisions WHERE keyword='del:kw'").fetchone()[0])

    def test_memory_revisions_and_storage_limit_error_preserves_sqlite_history(self):
        db.upsert_node(self.cx, "rev:node", ok_note="Version 1", score=0.9)
        db.upsert_node(self.cx, "rev:node", ok_note="Version 2", score=0.95)
        hist = search.memory_history(self.cx, "rev:node")
        self.assertGreaterEqual(len(hist["revisions"]), 2)
        self.assertEqual(hist["revisions"][0]["change_type"], "update")
        self.assertEqual(hist["revisions"][-1]["change_type"], "create")

        if yaml is None:
            self.skipTest("PyYAML not installed (running under python3 -S)")

        from kge import tools, yaml_store

        old_limit = yaml_store.MAX_YAML_BYTES
        client = tools.Tools(self.root)
        try:
            client.kge_compress_session("yaml-s1", "Decision: Keep billing retries bounded at src/billing.py:1")
            current_size = (self.root / ".kge" / "memory.yaml").stat().st_size
            yaml_store.MAX_YAML_BYTES = current_size + 40
            result = client.kge_compress_session(
                "yaml-s2",
                "Decision: Overflow billing note " + ("billing-retry " * 40),
            )
            self.assertTrue(result.get("preserved_in_sqlite"))
            self.assertIn("warning", result)
            with closing(db.connect(self.root)) as check_cx:
                rev_count = check_cx.execute("SELECT count(*) FROM memory_revisions WHERE store='yaml'").fetchone()[0]
                self.assertGreaterEqual(rev_count, 1)
                err_count = check_cx.execute(
                    "SELECT count(*) FROM session_events WHERE event_type='capture_error'"
                ).fetchone()[0]
                self.assertGreaterEqual(err_count, 1)
        finally:
            yaml_store.MAX_YAML_BYTES = old_limit


if __name__ == "__main__":
    unittest.main()
