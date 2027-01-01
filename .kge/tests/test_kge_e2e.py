"""Functional tests for SQLite, the KGE pipeline, and the Codex/MCP entry points."""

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

from kge import cli, compiler, db, graph, mcp_server, packer, scorer, verifier  # noqa: E402


DIFF = """diff --git a/src/auth.py b/src/auth.py
--- a/src/auth.py
+++ b/src/auth.py
@@ -1 +1 @@
-before
+after
"""


class KGEEndToEnd(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=os.environ.get("KGE_TEST_TMPDIR", PACKAGE_DIR.parent))
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.cx = db.connect(self.root)
        self.addCleanup(self.cx.close)

    def pin(self, slug, where_ref="", **kwargs):
        return db.upsert_node(self.cx, slug, where_ref=where_ref,
                              git_hash=graph.blob_hash(self.root, where_ref), **kwargs)

    def run_script(self, script, input_text, *args):
        start = time.perf_counter()
        result = subprocess.run(
            [sys.executable, str(PACKAGE_DIR / "kge" / script), *args, "--root", str(self.root)],
            input=input_text, capture_output=True, text=True, timeout=4, check=True,
        )
        elapsed_ms = (time.perf_counter() - start) * 1000
        self.assertLess(elapsed_ms, 150, (script, elapsed_ms, result.stderr))
        print(f"  {script} {' '.join(args)} {elapsed_ms:.1f} ms", file=sys.stderr)
        return result.stdout

    def test_alias_fts_tiers_and_inheritance(self):
        self.pin("auth-module", out_tokens="@keep_tests", score=0.95)
        self.pin("jwt-refresh-race", parent="auth-module", score=0.69)
        self.pin("billing-webhook-401", "src/billing/webhook.ts:42", score=0.92)
        self.assertFalse(self.pin("filler", score=0.39))
        db.learn_alias(self.cx, "login kicks users out", "kw", "#jwt-refresh-race")
        db.learn_alias(self.cx, "billing webhook", "kw", "#billing-webhook-401")
        db.learn_alias(self.cx, "no fluff", "out", "@no_prose")
        db.learn_alias(self.cx, "no fluff just diff", "out", "@diff_only @no_prose")
        prompt = "login kicking users out on billing hook no fluff just diff"
        compiled = compiler.compile_prompt(self.cx, prompt)
        self.assertEqual(set(compiled.keywords), {"jwt-refresh-race", "billing-webhook-401"})
        self.assertEqual(set(compiled.out_tokens), {"@diff_only", "@no_prose"})
        active = graph.activate(self.cx, self.root, compiled.keywords)
        self.assertIn("@keep_tests", {token for node in active for token in node.out_tokens})
        hits = dict(self.cx.execute("SELECT phrase,hits FROM aliases"))
        self.assertEqual(hits["no fluff"], 1)
        self.assertEqual(hits["login kicks users out"], 2)
        self.assertEqual(hits["billing webhook"], 2)
        self.assertEqual(compiler.compile_prompt(self.cx, "check src/billing/webhook.ts").keywords,
                         ("billing-webhook-401",))
        self.assertEqual(scorer.ast_symbols("async def refresh_token():\n    pass"), ("refresh_token",))
        self.assertAlmostEqual(scorer.salience(1, 0.5, 0, 1), 0.65)
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.pin("auth-module", parent="jwt-refresh-race")

    def test_exact_alias_lookup_is_indexed_even_with_a_common_first_word(self):
        self.pin("auth:token")
        with db.write(self.cx):
            self.cx.executemany("INSERT INTO aliases(phrase,kind,target) VALUES (?,'out','@no_prose')",
                                ((f"refresh unrelated alias {i}",) for i in range(10_000)))
            db.learn_alias(self.cx, "refresh", "out", "@no_prose")
            db.learn_alias(self.cx, "refresh credentials", "kw", "#auth:token")
        steps = []
        self.cx.set_progress_handler(lambda: steps.append(1) or 0, 1000)
        try:
            compiled = compiler.compile_prompt(self.cx, "refresh credentials")
        finally:
            self.cx.set_progress_handler(None, 0)
        self.assertEqual(compiled.keywords, ("auth:token",))
        self.assertEqual(compiled.out_tokens, ())
        self.assertLess(len(steps), 5, "Exact alias lookup scanned unrelated aliases")

    def test_partial_pins_preserve_anchor_and_bridge_scores(self):
        for slug, score, tier in (("auth:anchor", 0.95, 1), ("auth:bridge", 0.5, 2)):
            with self.subTest(slug=slug):
                mcp_server.call_tool(self.cx, self.root, "kge_pin", {"slug": slug, "score": score})
                mcp_server.call_tool(self.cx, self.root, "kge_pin", {"slug": slug, "ok_note": "Updated"})
                node = mcp_server.call_tool(self.cx, self.root, "kge_expand", {"slug": slug})
                self.assertEqual((node["stored_score"], node["tier"], node["ok_note"]), (score, tier, "Updated"))
        mcp_server.call_tool(self.cx, self.root, "kge_pin", {"slug": "auth:bridge", "score": 0.9})
        self.assertEqual(graph.expand(self.cx, self.root, "auth:bridge").stored_score, 0.9)

    def test_staleness_and_two_hop_threshold(self):
        path = self.root / "auth.py"
        path.write_text("TOKEN = 1\n", encoding="utf-8")
        self.pin("auth:token", "auth.py:1", score=0.92, ok_note="Keep token parsing local.")
        self.pin("auth:check")
        self.pin("api:read")
        self.pin("api:write")
        self.pin("api:weak")
        db.link(self.cx, "auth:token", "auth:check", "depends_on", 0.65)
        db.link(self.cx, "auth:check", "api:read", "causes", 0.90)
        db.link(self.cx, "api:read", "api:write", "breaks", 0.99)
        db.link(self.cx, "auth:token", "api:weak", "part_of", 0.64)
        current = graph.expand(self.cx, self.root, "#auth:token")
        expected = subprocess.run(["git", "hash-object", str(path)], check=True,
                                  capture_output=True, text=True).stdout[:8]
        self.assertEqual(current.git_hash, expected)
        self.assertFalse(current.stale)
        path.write_text("TOKEN = 2\n", encoding="utf-8")
        activated = {node.slug: node for node in graph.activate(self.cx, self.root, ("auth:token",))}
        self.assertEqual(set(activated), {"auth:token", "auth:check", "api:read"})
        self.assertAlmostEqual(activated["api:read"].activation, 0.65 * 0.90)
        self.assertEqual(activated["auth:token"].score, current.score * 0.5)
        packet = packer.pack(db.anchors(self.cx), active=list(activated.values()))
        self.assertIn(graph.STALE, packet)
        path.unlink()
        self.assertTrue(graph.expand(self.cx, self.root, "auth:token").stale)
        self.assertEqual(graph.activate(self.cx, self.root, ("auth:token",), deadline=0), [])
        with self.assertRaises(ValueError):
            self.pin("escape", "../outside")

    def test_benchmark_60_nodes_five_sessions(self):
        for session in range(5):
            slugs = [f"module-{session}:keyword-{number:02d}" for number in range(12)]
            with db.write(self.cx):
                for slug in slugs:
                    self.pin(slug, score=0.98, ok_note="Verified the module comparison.")
                verifier.save_session(self.cx, f"session-{session}", slugs[:4], "Verified module checks")
                verifier.decay(self.cx, slugs)
        self.assertEqual(self.cx.execute("SELECT count(*) FROM nodes").fetchone()[0], 60)
        self.assertEqual(len(db.anchors(self.cx)), 40)
        self.assertEqual(self.cx.execute("SELECT count(*) FROM sessions").fetchone()[0], 5)
        needles = ("module-4:keyword-00", "module-4:keyword-01")
        packet = packer.pack(db.anchors(self.cx), needles, ("@keep_tests",),
                             graph.activate(self.cx, self.root, needles))
        tokens = packer.est_tokens(packet)
        self.assertLessEqual(tokens, 280)
        index = packet.split("[KGE-INDEX]", 1)[1].splitlines()[0]
        self.assertLessEqual(packer.est_tokens("[KGE-INDEX]" + index), 120)
        self.assertIn("[MEM]", packet)
        saving = 1 - tokens / 5000
        self.assertGreater(saving, 0.8)
        self.cx.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        database = self.root / ".kge" / "memory.sqlite"
        # Schema v7 adds immutable history tables + 3 external-content FTS5 indexes (~205 KB for 60 nodes/5 sessions).
        self.assertLess(database.stat().st_size, 320_000)
        print(f"  benchmark: {tokens} estimated tokens, {saving:.2%} reduction, "
              f"{database.stat().st_size} SQLite bytes", file=sys.stderr)
        self.assertEqual(packer.pack(db.anchors(self.cx), token_cap=2), "")
        self.assertLessEqual(packer.est_tokens(packer.pack(db.anchors(self.cx), needles,
                                                           context_window=100)), 15)

    def test_stop_retries_then_checkpoints_once(self):
        event = {"session_id": "abc", "turn_id": "turn-1", "prompt": "@diff_only @no_prose"}
        cli.pre_prompt(self.cx, self.root, event, 280, None, time.monotonic())
        reply = {**event, "last_assistant_message": "Patch follows.\n" + DIFF}
        denied = cli.stop(self.cx, self.root, reply)
        self.assertEqual(denied["decision"], "block")
        self.assertTrue(denied["reason"].startswith("@no_prose"))
        self.assertEqual(cli.stop(self.cx, self.root, {**reply, "last_assistant_message": DIFF}), {})
        self.assertEqual(self.cx.execute("SELECT turn_count FROM sessions").fetchone()[0], 1)
        cli.stop(self.cx, self.root, reply)
        self.assertEqual(db.get_meta(self.cx, "turn"), 1)

        event["turn_id"] = "turn-2"
        cli.pre_prompt(self.cx, self.root, event, 280, None, time.monotonic())
        reply["turn_id"] = "turn-2"
        self.assertEqual([cli.stop(self.cx, self.root, reply)["decision"] for _ in range(3)],
                         ["block"] * 3)
        final = cli.stop(self.cx, self.root, reply)
        self.assertIn("retry limit reached", final["systemMessage"])
        self.assertEqual(cli.stop(self.cx, self.root, reply), {})
        self.assertEqual(self.cx.execute("SELECT turn_count FROM sessions").fetchone()[0], 2)
        self.assertTrue(verifier.verify(("@diff_only",), "--- a\n+++ b\n", {}))
        self.assertTrue(verifier.verify(("@diff_only",), DIFF.replace("-1 +1", "-1,2 +1"), {}))
        self.assertFalse(verifier.verify(("@diff_only", "@no_prose"), DIFF + DIFF, {}))

    def test_tool_evidence_is_turn_scoped_and_only_paths_are_saved(self):
        subprocess.run(["git", "init", "-q", self.root], check=True)
        event = {"session_id": "abc", "turn_id": "one", "prompt": "@keep_tests @strict_ts"}
        cli.pre_prompt(self.cx, self.root, event, 280, None, time.monotonic())
        shell = {**event, "tool_name": "Bash", "tool_input": {"command": "npm test"},
                 "tool_response": "Process exited with code 0\nOutput:\nRAW-TEST-LOG"}
        edits, checks = cli.tool_observation(self.root, shell)
        self.assertEqual(checks, {"tests": "passed"})
        cli.post_tool(self.cx, self.root, shell, edits, checks)
        (self.root / "code.py").write_text("answer = 42\n", encoding="utf-8")
        patch = {**event, "tool_name": "apply_patch", "cwd": str(self.root),
                 "tool_input": {"command": "*** Begin Patch\n*** Update File: code.py\n-raw private body"},
                 "tool_response": "Success. Updated the following files:\nM code.py"}
        edits, checks = cli.tool_observation(self.root, patch)
        self.assertEqual(edits, {"code.py": "Update File"})
        cli.post_tool(self.cx, self.root, patch, edits, checks)
        state = db.get_meta(self.cx, "pending:abc")
        self.assertNotIn("tests", state["evidence"])
        self.assertNotIn("raw private body", str(state))
        self.assertNotIn("RAW-TEST-LOG", str(state))
        self.assertEqual(len(verifier.verify(state["outputs"], "", state["evidence"])), 2)
        for command in ("npm test", "npx tsc --noEmit"):
            shell["tool_input"]["command"] = command
            cli.post_tool(self.cx, self.root, shell, *cli.tool_observation(self.root, shell))
        self.assertEqual(cli.stop(self.cx, self.root, event), {})
        self.assertIsNone(db.get_meta(self.cx, "pending:abc"))
        row = self.cx.execute("SELECT where_ref,ok_note FROM nodes").fetchone()
        self.assertEqual(row["where_ref"], "code.py")
        self.assertIn("tests passed", row["ok_note"])
        self.assertNotIn("RAW-TEST-LOG", "\n".join(self.cx.iterdump()))

    def test_unreported_shell_edits_invalidate_successful_verification(self):
        subprocess.run(["git", "init", "-q", self.root], check=True)
        (self.root / ".gitignore").write_text("__pycache__/\nignored.log\n", encoding="utf-8")
        (self.root / "calculation.py").write_text("answer = 41\n", encoding="utf-8")
        (self.root / "test_code.py").write_text(
            "import unittest\nfrom calculation import answer\n"
            "class Smoke(unittest.TestCase):\n"
            "    def test_answer(self):\n"
            "        self.assertGreater(answer, 0)\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "calculation.py", "test_code.py"], cwd=self.root, check=True)
        event = {"session_id": "shell-edit", "turn_id": "one", "prompt": "@keep_tests @strict_ts"}
        cli.pre_prompt(self.cx, self.root, event, 280, None, time.monotonic())

        def run_checks():
            result = subprocess.run([sys.executable, "-m", "unittest", "test_code"], cwd=self.root,
                                    check=True, capture_output=True, text=True)
            test_event = {**event, "tool_name": "Bash",
                          "tool_input": {"command": "python3 -m unittest test_code"},
                          "tool_response": {"exit_code": result.returncode, "stderr": result.stderr}}
            cli.post_tool(self.cx, self.root, test_event, *cli.tool_observation(self.root, test_event))
            cli.post_tool(self.cx, self.root, event, {}, {"typecheck": "passed"})

        run_checks()
        (self.root / "ignored.log").write_text("ignored output", encoding="utf-8")
        receipts = db.get_meta(self.cx, "pending:shell-edit")["check_fingerprints"]
        self.assertEqual(set(receipts.values()), {verifier.worktree_fingerprint(self.root)})

        for target in ("calculation.py", "new.py"):
            command = [sys.executable, "-c",
                       f"from pathlib import Path; Path({target!r}).write_text('answer = 42\\n')"]
            result = subprocess.run(command, cwd=self.root, check=True)
            mutation = {**event, "tool_name": "Bash", "tool_input": {"command": " ".join(command)},
                        "tool_response": {"exit_code": result.returncode}}
            self.assertEqual(cli.tool_observation(self.root, mutation), ({}, {}))
            stopped = cli.stop(self.cx, self.root, event)
            self.assertEqual(stopped["decision"], "block")
            self.assertIn("@keep_tests", stopped["reason"])
            self.assertIn("@strict_ts", stopped["reason"])
            self.assertEqual(db.get_meta(self.cx, "pending:shell-edit")["evidence"], {})
            run_checks()
        self.assertEqual(cli.stop(self.cx, self.root, event), {})

    def test_test_runner_listing_and_help_do_not_produce_receipts(self):
        for command in (
            "pytest --collect-only", "python -m unittest --help", "pytest --co",
            "npm test -- --listTests", "yarn test --dry-run", "cargo test --no-run",
            "go test -list .", "pytest --version", "python3 .kge/kge/cli.py check -- pytest --collectonly",
        ):
            with self.subTest(command=command):
                event = {"tool_name": "Bash", "tool_input": {"command": command},
                         "tool_response": {"exit_code": 0}}
                self.assertEqual(cli.tool_observation(self.root, event)[1], {})
        help_run = subprocess.run([sys.executable, "-m", "unittest", "--help"], cwd=self.root,
                                  check=True, capture_output=True, text=True)
        event = {"tool_name": "Bash", "tool_input": {"command": "python3 -m unittest --help"},
                 "tool_response": {"exit_code": help_run.returncode, "stdout": help_run.stdout}}
        self.assertEqual(cli.tool_observation(self.root, event)[1], {})

        observed = subprocess.run([sys.executable, "-m", "unittest"], cwd=self.root,
                                  capture_output=True, text=True)
        self.assertIn("Ran 0 tests", observed.stderr)
        # Older supported Python releases exit successfully when discovery finds no tests.
        event = {"tool_name": "Bash", "tool_input": {"command": "python3 -m unittest"},
                 "tool_response": {"exit_code": 0, "stderr": observed.stderr}}
        self.assertEqual(cli.tool_observation(self.root, event)[1], {})
        for command, empty, executed in (
            ("go test ./...", "ok  \texample/pkg\t0.002s [no tests to run]\n",
             "ok  \texample/real\t0.004s\n"),
            ("cargo test", "test result: ok. 0 passed; 0 failed; 1 ignored;\n",
             "test result: ok. 1 passed; 0 failed; 0 ignored;\n"),
        ):
            event["tool_input"]["command"] = command
            event["tool_response"] = {"exit_code": 0, "stdout": empty}
            self.assertEqual(cli.tool_observation(self.root, event)[1], {})
            event["tool_response"]["stdout"] += executed
            self.assertEqual(cli.tool_observation(self.root, event)[1], {"tests": "passed"})

    def test_native_shell_receipts_preserve_the_exit_status(self):
        runner = str(PACKAGE_DIR / "kge" / "cli.py")
        for code in (0, 7):
            observed = subprocess.run(
                [sys.executable, runner, "check", "--", sys.executable, "-c", f"raise SystemExit({code})"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(observed.returncode, code)
            event = {"tool_name": "Bash", "tool_input": {
                "command": "python3 .kge/kge/cli.py check -- python3 -m unittest"
            }, "tool_response": observed.stdout}
            self.assertEqual(cli.tool_observation(self.root, event)[1],
                             {"tests": "passed" if code == 0 else "failed"})
        event["tool_response"] = "Raw output without a verified status"
        self.assertEqual(cli.tool_observation(self.root, event)[1], {})

    def test_hooks_and_mcp_stdio(self):
        def request(number, method, params=None):
            return {"jsonrpc": "2.0", "id": number, "method": method, "params": params or {}}

        def call(number, name, **arguments):
            return request(number, "tools/call", {"name": name, "arguments": arguments})

        requests = [
            request(1, "initialize", {"protocolVersion": "2025-11-25"}),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            request(2, "tools/list"),
            call(3, "kge_pin", slug="auth:token", ok_note="Verified", score=0.95),
            call(4, "kge_expand", slug="#auth:token"),
            call(5, "kge_pin", slug="auth:refresh", parent="auth:token", out_tokens=["@keep_tests"]),
            call(6, "kge_link", src="auth:refresh", dst="auth:token", rel="fixes", weight=0.8),
            call(7, "kge_learn_alias", phrase="refresh credentials", kind="kw", target="#auth:refresh"),
            call(8, "kge_session_close", session_id="smoke", anchors=["#auth:refresh"], delta="Verified alias"),
            call(9, "kge_pin", slug="wrong", where_ref="../outside.py"),
        ]
        lines = self.run_script("mcp_server.py", "\n".join(map(json.dumps, requests)) + "\n")
        messages = {message["id"]: message["result"] for message in map(json.loads, lines.splitlines())}
        self.assertEqual(messages[1]["protocolVersion"], "2025-11-25")
        self.assertEqual({tool["name"] for tool in messages[2]["tools"]}, {
            "kge_preflight", "kge_init", "kge_expand", "kge_expand_many", "kge_pin", "kge_link", "kge_learn_alias", "kge_session_close",
            "kge_recall", "kge_get", "kge_save", "kge_label", "kge_labels", "kge_reindex",
            "kge_semantic_status", "kge_compress_session", "kge_alias", "kge_graph_query",
            "kge_work_save", "kge_work_resume", "kge_check_status",
            "kge_collect", "kge_project_sessions", "kge_sessions", "kge_session_search", "kge_session_get", "kge_session_resume",
            "kge_session_expand", "kge_session_timeline", "kge_memory_history", "kge_memory_health",
        })
        self.assertEqual(messages[4]["structuredContent"]["ok_note"], "Verified")
        self.assertTrue(messages[9]["isError"])
        for method, event_name, expected in [
            ("hook-session-start", "SessionStart", "[LAST] Verified alias"),
            ("hook-pre-prompt", "UserPromptSubmit", "[OUT] @keep_tests"),
        ]:
            event = {"hook_event_name": event_name, "session_id": "smoke", "turn_id": "one",
                     "cwd": str(self.root), "prompt": "refresh credentials", "source": "compact"}
            hook = json.loads(self.run_script("cli.py", json.dumps(event), method))["hookSpecificOutput"]
            self.assertEqual(hook["hookEventName"], event_name)
            self.assertIn(expected, hook["additionalContext"])

    def test_mcp_workflow_tools_stdio(self):
        def request(number, method, params=None):
            return {"jsonrpc": "2.0", "id": number, "method": method, "params": params or {}}

        def call(number, name, **arguments):
            return request(number, "tools/call", {"name": name, "arguments": arguments})

        requests = [
            request(1, "initialize", {"protocolVersion": "2025-11-25"}),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            call(2, "kge_work_save", task="stdio", goal="Keep the task after the stdio server starts",
                 next_step="Run the focused tests"),
            call(3, "kge_work_resume", task="stdio"),
            call(4, "kge_check_status", argv=["pytest"], task="stdio"),
            call(5, "kge_graph_query", symbol="not_indexed"),
        ]
        lines = self.run_script("mcp_server.py", "\n".join(map(json.dumps, requests)) + "\n")
        messages = {message["id"]: message["result"] for message in map(json.loads, lines.splitlines())}
        self.assertEqual(messages[2]["structuredContent"]["status"], "open")
        self.assertEqual(messages[3]["structuredContent"]["next_step"], "Run the focused tests")
        self.assertEqual(messages[4]["structuredContent"]["status"], "missing")
        self.assertEqual(messages[5]["structuredContent"]["status"], "missing")

    def test_parallel_writes_and_schema_settings(self):
        fresh_root = self.root / "parallel"
        def writer(number):
            with closing(db.connect(fresh_root)) as cx:
                with db.write(cx):
                    db.upsert_node(cx, f"parallel:file-{number}")
                    db.upsert_node(cx, "parallel:shared")
                    db.rebalance(cx)
        with ThreadPoolExecutor(max_workers=6) as workers:
            list(workers.map(writer, range(20)))
        with closing(db.connect(fresh_root)) as cx:
            self.assertEqual(cx.execute("SELECT count(*) FROM nodes").fetchone()[0], 21)
        self.assertEqual(self.cx.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(self.cx.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        self.assertEqual(self.cx.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        with self.assertRaises(sqlite3.IntegrityError):
            db.link(self.cx, "parallel:shared", "absent", "causes", 0.8)


if __name__ == "__main__":
    unittest.main()
