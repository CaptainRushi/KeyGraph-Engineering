"""Exercise the installed entry points from a separate Git project."""

import base64
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

PACKAGE = Path(__file__).resolve().parents[1]


class InstallationTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.directory = Path(workspace.name).resolve()
        self.root = self.directory / "client's project"
        self.root.mkdir()
        self.child = self.root / "src"
        self.child.mkdir()
        self.env = {**os.environ, "PYTHONPATH": str(PACKAGE)}
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        self.example = self.child / "invoice.py"
        self.example.write_text("CENTS = 100\n", encoding="utf-8")

    def run_module(self, module, *args, cwd=None, payload=None, check=True):
        return subprocess.run([sys.executable, "-m", f"kge.{module}", *args], cwd=cwd or self.child,
                              env=self.env, input=payload, capture_output=True, check=check, text=True, timeout=10)

    def cli(self, *args, **options):
        return self.run_module("cli", *args, **options)

    def mcp(self, *requests):
        payload = "".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n"
                          for i, (method, params) in enumerate(requests))
        response = self.run_module("mcp_server", payload=payload)
        return [json.loads(line)["result"] for line in response.stdout.splitlines()]

    def assert_project_memory(self):
        directory = self.root / ".kge"
        for name in ("memory.yaml", "archive.yaml", "memory.sqlite", "config.json", "memory.lock"):
            path = directory / name
            self.assertTrue(path.is_file(), name)
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue((directory / "backups").is_dir())
        self.assertFalse((self.child / ".kge").exists())
        status = subprocess.check_output(["git", "status", "--porcelain", "--", ".kge"], cwd=self.root)
        self.assertEqual(status, b"")

    def test_mcp_agent_init_and_session_round_trip(self):
        hello, tools = self.mcp(("initialize", {}), ("tools/list", {}))
        self.assertIn("kge_init", hello["instructions"])
        self.assertIn("kge_compress_session", hello["instructions"])
        self.assertIn("kge_init", {tool["name"] for tool in tools["tools"]})
        self.assertFalse((self.root / ".kge").exists())
        init, = self.mcp(("tools/call", {"name": "kge_init"}))
        report = init["structuredContent"]
        self.assertEqual(Path(report["root"]), self.root)
        self.assertEqual(report["graphify"]["status"], "missing")
        self.assert_project_memory()
        directory = self.root / ".kge"
        for name in ("memory.yaml", "archive.yaml"):
            data = json.loads((directory / name).read_text())
            self.assertEqual(data["meta"]["turn_count"], 0)
            for section in ("keywords", "aliases", "sessions"):
                self.assertEqual(data[section], {})
        saved, = self.mcp(("tools/call", {"name": "kge_compress_session", "arguments": {
            "session_id": "s1", "keyword": "invoice-rule",
            "source_path_or_text": "Decision: Use integer cents in src/invoice.py:1",
        }}))
        self.assertEqual(saved["structuredContent"]["keywords"], 1)
        before = (directory / "memory.yaml").read_bytes()
        self.cli("init")
        self.assertEqual((directory / "memory.yaml").read_bytes(), before)
        self.assertIn("integer cents", self.cli("kge_recall", "#invoice-rule").stdout)
        self.assert_project_memory()

    def test_rules_are_passive_and_hook_saves_session(self):
        rules = self.cli("setup", "rules").stdout
        self.assertIn("kge_init", rules)
        self.assertIn("kge_compress_session", rules)
        self.assertFalse((self.root / ".kge").exists())
        self.cli("hook-yaml", "Stop", payload=json.dumps({
            "session_id": "hook-test", "last_assistant_message": "Decision: Use integer cents in src/invoice.py:1",
        }))
        self.assert_project_memory()
        data = json.loads((self.root / ".kge" / "memory.yaml").read_text())
        self.assertIn("hook-test", data["sessions"])

    def test_init_indexes_history_and_existing_export_once(self):
        subprocess.run(["git", "add", "src/invoice.py"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "commit", "-qm", "Add invoice"], cwd=self.root, check=True)
        export = self.root / "graphify-out" / "graph.json"
        export.parent.mkdir()
        graph = b'{"nodes":[{"id":"a"},{"id":"b"}],"links":[{"source":"a","target":"b"}]}'
        export.write_bytes(graph)
        result = json.loads(self.cli("init").stdout)
        self.assertEqual(result["cochange"]["commits"], 1)
        self.assertEqual(result["graphify"], {"status": "imported", "nodes": 2, "edges": 1})
        self.assertEqual(export.read_bytes(), graph)
        second = json.loads(self.cli("--root", str(self.root), "init", cwd=self.directory).stdout)
        self.assertEqual(second["cochange"]["commits"], 0)
        self.assertEqual(second["graphify"]["status"], "already_indexed")
        self.assert_project_memory()

    def test_first_recall_repairs_sqlite_only_project(self):
        directory = self.root / ".kge"
        directory.mkdir()
        cx = sqlite3.connect(directory / "memory.sqlite")
        cx.execute("CREATE TABLE prior_state (id INTEGER)")
        cx.close()
        recalled, = self.mcp(("tools/call", {"name": "kge_recall", "arguments": {"prompt": "invoice"}}))
        self.assertIn("memory", recalled["structuredContent"])
        self.assert_project_memory()
        cx = sqlite3.connect(directory / "memory.sqlite")
        self.addCleanup(cx.close)
        self.assertEqual(cx.execute("SELECT count(*) FROM prior_state").fetchone()[0], 0)

    def test_agent_setup_and_direct_graph_import_initialize_memory(self):
        graph = self.root / "existing.json"
        graph.write_text('{"nodes":[]}')
        self.cli("import-graphify", str(graph))
        self.assert_project_memory()
        config = self.root / ".kge" / "config.json"
        settings = b'{"semantic": {"backend": "none"}}'
        config.write_bytes(settings)
        (self.root / ".kge" / "archive.yaml").unlink()
        setup = json.loads(self.cli("setup", "antigravity").stdout)
        self.assertEqual(setup["mcpServers"]["kge"]["args"][-1], str(self.root))
        self.assertEqual(config.read_bytes(), settings)
        self.assert_project_memory()

    def test_init_preserves_invalid_yaml_and_rejects_tracked_notes(self):
        directory = self.root / ".kge"
        directory.mkdir()
        notes = directory / "memory.yaml"
        notes.write_bytes(b"keywords: [")
        result = self.cli("init", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("memory.yaml", result.stderr)
        self.assertEqual(notes.read_bytes(), b"keywords: [")
        self.assertFalse((directory / "archive.yaml").exists())
        notes.write_bytes(b"keywords: {}")
        subprocess.run(["git", "add", "-f", ".kge/memory.yaml"], cwd=self.root, check=True)
        self.assertIn("tracked", self.cli("init", check=False).stderr)

    @unittest.skipIf(os.name == "nt", "Creating symlinks may require elevation")
    def test_init_rejects_linked_storage_and_skips_linked_export(self):
        directory = self.root / ".kge"
        directory.mkdir()
        target = self.directory / "outside"
        target.write_bytes(b"private")
        link = directory / "memory.sqlite"
        link.symlink_to(target)
        self.assertNotEqual(self.cli("init", check=False).returncode, 0)
        self.assertEqual(target.read_bytes(), b"private")
        link.unlink()
        export = self.root / "graphify-out" / "graph.json"
        export.parent.mkdir()
        export.symlink_to(target)
        self.assertEqual(json.loads(self.cli("init").stdout)["graphify"]["status"], "skipped")
        self.assert_project_memory()

    def test_doctor_and_cli_find_git_root_from_a_subdirectory(self):
        report = json.loads(self.cli("doctor").stdout)
        self.assertEqual(Path(report["root"]), self.root)
        self.assertTrue(report["fts5_trigram"])
        self.assertIn(report["version"], self.cli("--version", cwd=self.directory).stdout)
        outside = self.cli("stats", cwd=self.directory, check=False)
        self.assertEqual(outside.returncode, 1)
        self.assertIn("Git worktree", outside.stderr)
        self.assertNotIn("Traceback", outside.stderr)
        self.cli("kge_compress_session", "invoice", "Decision: Keep integer cents in src/invoice.py:1")
        recalled = self.cli("kge_recall", "invoice.py", cwd=self.root)
        self.assertIn("Keep integer cents", recalled.stdout)
        self.assertTrue((self.root / ".kge" / "memory.yaml").is_file())
        self.assertFalse((self.child / ".kge").exists())

    def test_setup_keeps_existing_excludes_and_emits_working_config(self):
        exclude = self.root / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_bytes(b"/private-draft.txt")
        self.cli("setup", "cli")
        self.assert_project_memory()
        report = json.loads(self.cli("doctor").stdout)
        self.assertTrue(report["gitignore"]["backups_ignored"])
        self.assertTrue(report["gitignore"]["staging_ignored"])
        self.assertTrue(report["legacy_import"]["yaml_present"])
        self.assertFalse(report["legacy_import"]["pending"])
        saved = exclude.read_bytes()
        self.assertTrue(saved.startswith(b"/private-draft.txt\n"))
        self.assertIn(b"/.kge/memory.yaml\n", saved)
        self.assertNotIn(b"/.kge/\n", saved)
        config = json.loads(self.cli("setup", "vscode").stdout)
        self.assertEqual(exclude.read_bytes(), saved)
        server = config["servers"]["kge"]
        self.assertEqual(server["type"], "stdio")
        self.assertEqual(server["args"][-2:], ["--root", str(self.root)])
        self.cli("kge_compress_session", "invoice", "Decision: Keep integer cents in src/invoice.py:1")
        events = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {"id": 3, "method": "tools/call", "params": {"name": "kge_recall", "arguments": {
                "prompt": "invoice.py",
            }}},
        ]
        payload = "".join(json.dumps({"jsonrpc": "2.0", **event}) + "\n" for event in events)
        response = subprocess.run([server["command"], *server["args"]], cwd=self.directory, env=self.env,
                                  input=payload, capture_output=True, check=True, text=True, timeout=10)
        initialized, tools, recalled = map(json.loads, response.stdout.splitlines())
        self.assertEqual(initialized["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("kge_recall", {tool["name"] for tool in tools["result"]["tools"]})
        self.assertIn("Keep integer cents", recalled["result"]["structuredContent"]["memory"])
        ignored = subprocess.run(["git", "check-ignore", ".kge/memory.yaml"], cwd=self.root,
                                 capture_output=True, text=True, check=True)
        self.assertEqual(ignored.stdout.strip(), ".kge/memory.yaml")

    def test_installed_verify_receipt_satisfies_generated_codex_hooks(self):
        (self.root / "test_invoice.py").write_text(
            "from unittest import TestCase\n\nclass InvoiceTest(TestCase):\n"
            "    def test_example(self):\n        self.assertTrue(True)\n", encoding="utf-8",
        )
        hooks = json.loads(self.cli("setup", "codex-hooks", "--shell", "posix").stdout)["hooks"]

        def hook(event_name, data):
            command = hooks[event_name][0]["hooks"][0]["command"]
            argv = shlex.split(command)
            self.assertEqual(argv[-2:], ["--root", str(self.root)])
            result = subprocess.run(argv, cwd=self.directory, env=self.env, input=json.dumps(data),
                                    capture_output=True, check=True, text=True, timeout=10)
            return json.loads(result.stdout)

        base = {"session_id": "setup", "turn_id": "one", "cwd": str(self.root)}
        hook("UserPromptSubmit", {**base, "prompt": "Keep the test @keep_tests"})
        self.assertEqual(hook("Stop", base)["decision"], "block")
        check_args = [sys.executable, "-m", "unittest", "test_invoice"]
        passed = self.cli("verify", "--", *check_args, cwd=self.root)
        self.assertIn("KGE_VERIFY_RESULT=passed", passed.stdout)
        hook("PostToolUse", {**base, "tool_name": "exec_command", "tool_input": {
            "command": shlex.join(["kge", "verify", "--", *check_args]),
        }, "tool_response": {"output": passed.stdout, "exit_code": 0}})
        self.assertEqual(hook("Stop", base), {})

    def test_powershell_hooks_launch_an_explicit_shell_and_forward_stdin(self):
        hooks = json.loads(self.cli("setup", "codex-hooks", "--shell", "powershell").stdout)["hooks"]
        for event, groups in hooks.items():
            with self.subTest(event=event):
                entry = groups[0]["hooks"][0]
                argv = shlex.split(entry["command"])
                self.assertIn(argv[0], ("powershell.exe", "pwsh"))
                self.assertEqual(argv[-2], "-EncodedCommand")
                body = base64.b64decode(argv[-1]).decode("utf-16-le")
                self.assertIn("[Console]::In.ReadToEnd() | &", body)
                self.assertIn("'-m' 'kge.cli'", body)
                self.assertIn(str(self.root).replace("'", "''"), body)
                self.assertIn("exit $LASTEXITCODE", body)

    def test_primary_notes_are_live_read_only_and_branch_data_is_local(self):
        def git(*args):
            subprocess.run(["git", *args], cwd=self.root, check=True)

        git("add", "src/invoice.py")
        git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "Initial")
        tree = self.directory / "linked tree"
        git("worktree", "add", "-q", "-b", "feature", str(tree))
        self.cli("save", "rounding", "--ok", "Use cents", "--alias", "invoice amounts",
                 "--where", "src/invoice.py:1", "--label", "billing", "--session-id", "primary-session")
        self.cli("save", "personal", "--ok", "Only here", "--label", "private", "--alias", "local stuff")
        self.cli("save", "progress", "--ok", "Last state", "--label", "worktree-only")
        self.cli("work-save", "main-task", payload=json.dumps({"goal": "Main checkout only"}))
        primary = self.root / ".kge" / "memory.yaml"
        before = primary.read_bytes()
        report = json.loads(self.cli("init", cwd=tree).stdout)
        self.assertEqual(Path(report["shared_memory_root"]), self.root)
        self.assertEqual(report["seeded"]["status"], "seeded")
        self.assertEqual(report["seeded"]["keywords_added"], 1)
        record = json.loads(self.cli("show", "invoice amounts", cwd=tree).stdout)
        self.assertEqual(record["source"], "primary")
        self.assertEqual(record["seeded_from"], "primary")
        self.assertEqual(record["sessions"], {})
        self.assertFalse(record["stale"])
        (tree / "src" / "invoice.py").write_text("CENTS = 10\n", encoding="utf-8")
        self.assertTrue(json.loads(self.cli("show", "rounding", cwd=tree).stdout)["stale"])
        context = self.cli("kge_recall", "label:billing #rounding", cwd=tree).stdout
        self.assertIn("Use cents", context)
        self.assertNotIn("primary-session", context)
        self.assertEqual(json.loads(self.cli("labels", cwd=tree).stdout)["total_keywords"], 1)
        for key in ("personal", "local stuff", "progress"):
            self.assertNotEqual(self.cli("show", key, cwd=tree, check=False).returncode, 0)
        self.assertEqual(json.loads(self.cli("work-resume", "main-task", cwd=tree).stdout)["status"], "missing")
        seeded_yaml = json.loads((tree / ".kge" / "memory.yaml").read_text())["keywords"]
        self.assertIn("rounding", seeded_yaml)
        self.assertNotIn("personal", seeded_yaml)
        self.assertNotIn("progress", seeded_yaml)
        self.cli("save", "rounding", "--ok", "Feature only", cwd=tree)
        self.assertEqual(json.loads(self.cli("show", "rounding", cwd=tree).stdout)["ok"], "Feature only")
        self.assertNotIn("source", json.loads((tree / ".kge" / "memory.yaml").read_text())["keywords"]["rounding"])
        self.assertEqual(primary.read_bytes(), before)
        self.cli("save", "fresh", "--ok", "Later addition")
        self.assertIn("Later addition", self.cli("show", "fresh", cwd=tree).stdout)
        self.env["KGE_SHARED_MEMORY"] = "0"
        self.assertNotEqual(self.cli("show", "fresh", cwd=tree, check=False).returncode, 0)
        self.env.pop("KGE_SHARED_MEMORY")

    def test_mcp_auto_session_grouping_replay_and_explicit_ids(self):
        def tool(name, **args):
            return "tools/call", {"name": name, "arguments": args}

        save = tool("kge_save", keyword="rounding", ok="Use integer cents")
        init, first, repeat, second, other, bad = self.mcp(
            tool("kge_init"), save, save,
            tool("kge_compress_session", source_path_or_text="Decision: Preserve audit history.", keyword="audit"),
            tool("kge_save", keyword="labels", session_id="existing", ok="Keep labels consistent"),
            tool("kge_save", keyword="bad", ok="password=unsafe-value"),
        )
        sid = init["structuredContent"]["session_id"]
        for reply in (first, repeat, second):
            self.assertEqual(reply["structuredContent"]["session_id"], sid)
        self.assertEqual(other["structuredContent"]["session_id"], "existing")
        self.assertTrue(bad["isError"])
        data = json.loads((self.root / ".kge" / "memory.yaml").read_text())
        self.assertEqual(data["meta"]["turn_count"], 2)
        self.assertEqual(set(data["sessions"][sid]["kws"]), {"rounding", "audit"})
        self.assertNotIn("unsafe-value", json.dumps(data))
        cx = sqlite3.connect(self.root / ".kge" / "memory.sqlite")
        self.addCleanup(cx.close)
        row = cx.execute("SELECT summary, status, event_count FROM session_records WHERE session_id=?", (sid,)).fetchone()
        self.assertEqual(row, ("Preserve audit history.", "completed", 2))
        self.assertEqual(cx.execute("SELECT count(*) FROM memory_revisions WHERE session_id=? AND event_id IS NOT NULL",
                                    (sid,)).fetchone()[0], 2)
        new, = self.mcp(tool("kge_save", keyword="other", ok="Separate session"))
        self.assertNotEqual(new["structuredContent"]["session_id"], sid)

    def test_mcp_checkpoints_keep_original_owner_across_connections(self):
        def checkpoint(**args):
            return "tools/call", {"name": "kge_work_save", "arguments": {"task": "open-work", **args}}

        init, saved = self.mcp(("tools/call", {"name": "kge_init"}), checkpoint(goal="Retain progress"))
        self.assertEqual(saved["structuredContent"]["revision"], 1)
        sid = init["structuredContent"]["session_id"]
        self.mcp(checkpoint(revision=1, next_step="Recheck progress"))
        cx = sqlite3.connect(self.root / ".kge" / "memory.sqlite")
        self.addCleanup(cx.close)
        self.assertEqual(cx.execute("SELECT session_id,status FROM session_records").fetchall(), [(sid, "paused")])
        self.assertEqual(cx.execute("SELECT agent,incomplete_flag FROM session_records").fetchone(), ("mcp", 1))
        self.mcp(checkpoint(revision=2, status="done"))
        self.assertEqual(cx.execute("SELECT status,incomplete_flag FROM session_records").fetchone(), ("completed", 0))
        self.assertEqual(cx.execute("SELECT DISTINCT session_id FROM checkpoint_revisions").fetchall(), [(sid,)])

    def test_stop_keeps_observed_progress_without_raw_tool_text(self):
        base = {"session_id": "progress", "turn_id": "turn-1", "cwd": str(self.root)}
        self.cli("hook-pre-prompt", payload=json.dumps(dict(base, prompt="Work on the invoice")))
        self.cli("hook-post-tool", payload=json.dumps(dict(base, tool_name="apply_patch",
                 tool_input={"patch": "*** Update File: src/invoice.py\n*** Update File: .env"},
                 tool_response={"exit_code": 0, "output": "RAW_OUTPUT"})))
        self.cli("hook-stop", payload=json.dumps(dict(base, last_assistant_message="Done.")))
        path = self.root / ".kge" / "memory.yaml"
        data = json.loads(path.read_text())
        self.assertEqual(data["sessions"]["progress"]["delta"], "Edited src/invoice.py")
        self.assertNotIn(".env", path.read_text())
        self.assertNotIn("RAW_OUTPUT", path.read_text())
        self.cli("hook-yaml", "Stop", payload=json.dumps({
            "session_id": "one-more", "last_assistant_message": "I've fixed the invoice rounding."
        }))
        self.assertIn("fixed the invoice rounding", json.loads(path.read_text())["sessions"]["one-more"]["delta"])

    def test_cli_save_persists_a_completed_session(self):
        saved = json.loads(self.cli("save", "pricing", "--ok", "Use integer cents").stdout)
        sid = saved["session_id"]
        self.assertIn(sid, json.loads(self.cli("show", "pricing").stdout)["sessions"])
        cx = sqlite3.connect(self.root / ".kge" / "memory.sqlite")
        self.addCleanup(cx.close)
        self.assertEqual(cx.execute("SELECT status FROM session_records WHERE session_id=?", (sid,)).fetchone(),
                         ("completed",))

    def test_acknowledged_mcp_save_survives_abrupt_exit(self):
        request = {"jsonrpc": "2.0", "method": "tools/call", "id": 1, "params": {
            "name": "kge_save", "arguments": {"keyword": "retry", "ok": "Use bounded retries"}}}
        with subprocess.Popen([sys.executable, "-m", "kge.mcp_server"], cwd=self.child, env=self.env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            try:
                proc.stdin.write(json.dumps(request) + "\n")
                proc.stdin.flush()
                result = json.loads(proc.stdout.readline())["result"]["structuredContent"]
            finally:
                proc.kill()
                proc.wait(timeout=5)
        sid = result["session_id"]
        self.assertIn(sid, json.loads(self.cli("show", "retry").stdout)["sessions"])
        cx = sqlite3.connect(self.root / ".kge" / "memory.sqlite")
        self.addCleanup(cx.close)
        self.assertEqual(cx.execute("SELECT summary FROM session_records WHERE session_id=?", (sid,)).fetchone(),
                         ("Use bounded retries",))

    def linked_projects(self):
        def git(*args):
            subprocess.run(["git", *args], cwd=self.root, check=True)
        git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "--allow-empty", "-qm", "Base")
        first, second = self.directory / "first tree", self.directory / "second tree"
        git("worktree", "add", "-qb", "first", str(first))
        git("worktree", "add", "-qb", "second", str(second))
        return first, second

    def test_project_sessions_survive_removal_and_disambiguate_same_id(self):
        first, second = self.linked_projects()
        self.cli("save", "billing", "--ok", "Use cents", "--session-id", "same", cwd=first)
        self.cli("save", "billing", "--ok", "Use decimal", "--session-id", "same", cwd=second)
        self.cli("work-save", "conversion", cwd=first, payload=json.dumps({
            "session_id": "same", "goal": "Verify conversion", "next_step": "Check exchange rates"}))
        subprocess.run(["git", "worktree", "remove", "--force", str(first)], cwd=self.root, check=True)
        init = json.loads(self.cli("init").stdout)
        self.assertEqual(len(init["project_sessions"]["recent"]), 2)
        history = json.loads(self.cli("project-sessions", "--query", "billing").stdout)
        self.assertEqual(history["skipped_worktrees"], 0)
        rows = history["sessions"]
        self.assertEqual({r["branch"] for r in rows}, {"first", "second"})
        self.assertEqual(len({r["ref"] for r in rows}), 2)
        old = next(r for r in rows if r["branch"] == "first")
        self.assertEqual(old["next_action"], "Check exchange rates")
        self.assertEqual(old["agent"], "cli")
        self.assertEqual(old["verify_decisions"], ["billing"])
        self.assertNotIn("decisions", old)
        full = json.loads(self.cli("project-sessions", "--query", "billing", "--full").stdout)
        self.assertEqual(next(r for r in full["sessions"] if r["ref"] == old["ref"])["decisions"]["billing"]["ok"],
                         "Use cents")
        handoff = json.loads(self.cli("resume", "--handoff").stdout)
        self.assertEqual(handoff["status"], "project_history")
        self.assertIn("exchange rates", handoff["handoff_yaml"])
        self.assertIn("Verify conversion", handoff["handoff_yaml"])
        recalled = self.cli("kge_recall", "continue conversion", cwd=second).stdout
        self.assertIn("Check exchange rates", recalled)
        self.assertIn(old["ref"], recalled)
        expanded, = self.mcp(("tools/call", {"name": "kge_project_sessions", "arguments": {"ref": old["ref"]}}))
        self.assertEqual(expanded["structuredContent"]["sessions"][0]["ref"], old["ref"])
        self.assertEqual(expanded["structuredContent"]["sessions"][0]["next_action"], old["next_action"])
        self.assertEqual(json.loads(self.cli("sessions").stdout)["sessions"], [])
        self.assertEqual(json.loads((self.root / ".kge" / "memory.yaml").read_text())["sessions"], {})
        self.env["KGE_SHARED_MEMORY"] = "0"
        self.assertEqual(json.loads(self.cli("project-sessions").stdout)["sessions"], [])
        self.assertNotIn("exchange rates", self.cli("kge_recall", "continue conversion").stdout)

    def test_project_backfill_privacy_relabel_and_delete(self):
        first, second = self.linked_projects()
        self.env["KGE_SHARED_MEMORY"] = "0"
        self.cli("save", "billing", "--ok", "Unique conversion", "--session-id", "old", cwd=first)
        self.cli("save", "rounding", "--ok", "Forget this", "--session-id", "forget", cwd=first)
        for label in ("private", "worktree-only"):
            self.cli("save", label, "--ok", "Never share this", "--label", label, cwd=first)
        self.env.pop("KGE_SHARED_MEMORY")
        baseline = json.loads(self.cli("project-sessions", cwd=second).stdout)
        self.assertEqual({r["session_id"] for r in baseline["sessions"]}, {"old", "forget"})
        self.assertIn("Unique conversion", self.cli("kge_recall", "conversion", cwd=second).stdout)
        self.cli("label", "billing", "add", "private", cwd=first)
        self.cli("session-delete", "forget", "--confirm", cwd=first)
        self.assertEqual(json.loads(self.cli("project-sessions", cwd=second).stdout)["sessions"], [])
        self.assertNotIn("Never share", self.cli("kge_recall", "resume", cwd=second).stdout)

    def test_antigravity_install_and_worktree_selection(self):
        first, second = self.linked_projects()
        config = self.directory / "mcp_config.json"
        original = b'\xef\xbb\xbf{"other":1,"mcpServers":{"existing":{"command":"keep"}}}'
        config.write_bytes(original)
        args = ("setup", "antigravity", "--install", "--config", str(config))
        result = json.loads(self.cli(*args).stdout)
        self.assertTrue(result["changed"])
        self.assertEqual(Path(result["backup"]).read_bytes(), original)
        installed = json.loads(config.read_bytes())
        self.assertEqual(installed["other"], 1)
        self.assertEqual(installed["mcpServers"]["existing"]["command"], "keep")
        server = installed["mcpServers"]["kge"]
        self.assertIn("--auto-worktree", server["args"])
        self.assertFalse(json.loads(self.cli(*args).stdout)["changed"])
        config.write_text("{invalid")
        self.assertNotEqual(self.cli(*args, check=False).returncode, 0)
        self.assertEqual(config.read_text(), "{invalid")

        def request(name, **args):
            return json.dumps({"id": 1, "jsonrpc": "2.0", "method": "tools/call",
                               "params": {"name": name, "arguments": args}}) + "\n"

        calls = (request("kge_init") + request("kge_init", worktree=str(second)) +
                 request("kge_save", keyword="units", ok="Use cents → decimal") +
                 request("kge_init", worktree=str(first)) + request("kge_init", worktree=str(self.directory)))
        response = self.run_module("mcp_server", "--auto-worktree", "--root", str(self.root), cwd=first, payload=calls)
        one, two, saved, locked, rejected = [json.loads(line)["result"] for line in response.stdout.splitlines()]
        self.assertEqual(one["structuredContent"]["root"], str(first))
        self.assertEqual(two["structuredContent"]["root"], str(second))
        self.assertEqual(saved["structuredContent"]["ok"], "Use cents → decimal")
        self.assertTrue(locked["isError"] and rejected["isError"])
        self.assertFalse((self.directory / ".kge").exists())
        self.assertEqual(json.loads(self.cli("project-sessions").stdout)["sessions"][0]["agent"], "mcp")

    def test_doctor_checks_actual_legacy_data_and_encoding(self):
        self.cli("save", "encoding", "--ok", "Converted â†’ result")
        before = (self.root / ".kge" / "memory.yaml").read_bytes()
        doctor = json.loads(self.cli("doctor").stdout)
        self.assertFalse(doctor["legacy_import"]["pending"])
        self.assertEqual(doctor["encoding_issues"], [{"file": "memory.yaml", "keyword": "encoding", "field": "ok"}])
        self.assertEqual((self.root / ".kge" / "memory.yaml").read_bytes(), before)
        cx = sqlite3.connect(self.root / ".kge" / "memory.sqlite")
        self.addCleanup(cx.close)
        cx.execute("INSERT INTO sessions VALUES ('old', '', 'Old session', 0, 1, '*')")
        cx.commit()
        self.assertTrue(json.loads(self.cli("doctor").stdout)["legacy_import"]["pending"])
        self.cli("migrate-legacy")
        self.assertFalse(json.loads(self.cli("doctor").stdout)["legacy_import"]["pending"])

    def test_rules_install_check_and_update_preserve_other_instructions(self):
        agents = self.root / "AGENTS.md"
        claude = self.root / "CLAUDE.md"
        prior = "\ufeff# Café\r\n\r\nKeep the project conventions.\r\n".encode()
        agents.write_bytes(prior)
        claude.write_bytes(b"# Our guidelines\nNo final newline")
        if os.name == "posix":
            claude.chmod(0o640)
        expected = {
            "AGENTS.md", "CLAUDE.md", "GEMINI.md", ".github/copilot-instructions.md",
            ".cursor/rules/kge.mdc", ".agents/rules/kge.md", ".windsurf/rules/kge.md",
            ".clinerules/kge.md", ".roo/rules/kge.md", ".kiro/steering/kge.md", ".amazonq/rules/kge.md",
        }
        check = self.cli("setup", "rules", "--check", check=False)
        self.assertEqual(check.returncode, 1)
        self.assertEqual(json.loads(check.stdout)["files"]["GEMINI.md"], "missing")
        self.assertFalse((self.root / ".kge").exists())
        self.assertEqual(agents.read_bytes(), prior)
        self.cli("save", "invoice", "--ok", "Keep amounts in integer cents")
        memory = self.root / ".kge/memory.yaml"
        snapshot = memory.read_bytes()
        report = json.loads(self.cli("setup", "rules", "--install").stdout)
        self.assertEqual(report["root"], str(self.root))
        self.assertEqual(set(report["files"]), expected)
        self.assertEqual(report["changed"], len(expected))
        self.assertEqual(report["files"]["CLAUDE.md"], "updated")
        self.assertTrue(agents.read_bytes().startswith(prior))
        self.assertNotIn(b"\n", agents.read_bytes().replace(b"\r\n", b""))
        self.assertTrue(claude.read_bytes().startswith(b"# Our guidelines\nNo final newline\n\n"))
        if os.name == "posix":
            self.assertEqual(claude.stat().st_mode & 0o777, 0o640)
        for name in expected:
            text = (self.root / name).read_text(encoding="utf-8")
            for phrase in (".kge/", "session start", "switching worktrees", "kge_init", "kge_recall",
                           "kge_session_resume", "kge_project_sessions", "kge_work_save", "kge_compress_session"):
                self.assertIn(phrase, text)
            self.assertEqual(text.count("<!-- kge:begin -->"), 1)
            self.assertNotIn(str(self.root), text)
            self.assertNotIn("integer cents", text)
        before = {f: (self.root / f).stat().st_mtime_ns for f in expected}
        self.assertEqual(json.loads(self.cli("init", "--install-rules").stdout)["agent_rules"]["changed"], 0)
        self.cli("setup", "rules", "--check")
        self.assertEqual({f: (self.root / f).stat().st_mtime_ns for f in expected}, before)
        self.assertEqual(memory.read_bytes(), snapshot)
        current = claude.read_bytes()
        claude.write_bytes(current.replace(b"session start", b"older version") + b"\n## Team notes\n")
        self.assertEqual(self.cli("setup", "rules", "--check", check=False).returncode, 1)
        updated = json.loads(self.cli("setup", "rules", "--install").stdout)
        self.assertEqual(updated["changed"], 1)
        self.assertEqual(claude.read_bytes(), current + b"\n## Team notes\n")

    def test_rules_explicit_targets_and_legacy_layouts(self):
        self.cli("init")
        self.assertFalse((self.root / "AGENTS.md").exists())
        (self.root / ".agent/rules").mkdir(parents=True)
        (self.root / ".clinerules").write_text("Existing Cline rule\n")
        args = ("setup", "rules", "--agent", "codex", "--agent", "opencode", "--agent", "cline",
                "--agent", "antigravity", "--agent", "cursor", "--root", str(self.root))
        result = json.loads(self.cli(*args, "--install", cwd=self.directory).stdout)
        self.assertEqual(set(result["files"]), {"AGENTS.md", ".clinerules", ".agent/rules/kge.md",
                                                ".cursor/rules/kge.mdc"})
        self.assertTrue((self.root / ".clinerules").read_text().startswith("Existing Cline rule"))
        self.assertTrue((self.root / ".agent/rules/kge.md").read_text().startswith("---\ntrigger: always_on\n---"))
        self.assertTrue((self.root / ".cursor/rules/kge.mdc").read_text().startswith("---\nalwaysApply: true\n---"))
        self.assertFalse((self.root / "GEMINI.md").exists())
        self.cli(*args, "--check", cwd=self.directory)

    def test_rules_preflight_rejects_invalid_files_before_editing(self):
        gemini = self.root / "GEMINI.md"
        for data in (b"<!-- kge:begin -->\n", b"<!-- kge:end -->\n<!-- kge:begin -->",
                     b"<!-- kge:begin -->\n<!-- kge:begin -->\n<!-- kge:end -->", b"\xff\x00"):
            gemini.write_bytes(data)
            self.assertNotEqual(self.cli("setup", "rules", "--install", check=False).returncode, 0)
            self.assertEqual(gemini.read_bytes(), data)
            self.assertFalse((self.root / "AGENTS.md").exists())
        gemini.write_text("Existing configuration")
        cursor = self.root / ".cursor/rules/kge.mdc"
        cursor.parent.mkdir(parents=True)
        cursor.write_text("---\nalwaysApply: false\n---\nCustom\n")
        self.assertNotEqual(self.cli("init", "--install-rules", check=False).returncode, 0)
        self.assertFalse((self.root / "AGENTS.md").exists())
        self.assertIn("alwaysApply: false", cursor.read_text())

    @unittest.skipIf(os.name == "nt", "Creating symlinks may require elevation")
    def test_rules_refuse_linked_files_and_directories(self):
        outside = self.directory / "outside"
        outside.mkdir()
        file = outside / "rule.md"
        file.write_bytes(b"Private instructions")
        (self.root / "CLAUDE.md").symlink_to(file)
        (self.root / ".cursor").symlink_to(outside, target_is_directory=True)
        for agent in ("claude", "cursor"):
            response = self.cli("setup", "rules", "--install", "--agent", agent, check=False)
            self.assertNotEqual(response.returncode, 0)
            self.assertIn("linked rule path", response.stderr)
        self.assertEqual(file.read_bytes(), b"Private instructions")
        self.assertFalse((outside / "rules").exists())

    def test_rules_mcp_opt_in_and_fresh_checkout_recall(self):
        def init(**options):
            return "tools/call", {"name": "kge_init", "arguments": options}
        hello, normal, invalid = self.mcp(("initialize", {}), init(), init(install_rules="false"))
        self.assertIn(".kge/", hello["instructions"])
        self.assertIn("kge_project_sessions", hello["instructions"])
        self.assertNotIn("agent_rules", normal["structuredContent"])
        self.assertTrue(invalid["isError"])
        self.assertFalse((self.root / "CLAUDE.md").exists())
        installed, = self.mcp(init(install_rules=True))
        files = installed["structuredContent"]["agent_rules"]["files"]
        self.assertIn("CLAUDE.md", files)
        self.cli("save", "billing", "--ok", "Use whole cents for billing")
        subprocess.run(["git", "add", "--", *files], cwd=self.root, check=True)
        first, _ = self.linked_projects()
        self.assertFalse((first / ".kge").exists())
        self.cli("setup", "rules", "--check", cwd=first)
        self.assertFalse((first / ".kge").exists())
        info = json.loads(self.cli("init", cwd=first).stdout)
        self.assertEqual(Path(info["root"]), first)
        self.assertEqual(Path(info["shared_memory_root"]), self.root)
        self.assertTrue((first / ".kge/memory.yaml").is_file())
        self.assertIn("whole cents", self.cli("kge_recall", "billing", cwd=first).stdout)
        self.assertEqual(subprocess.check_output(["git", "status", "--porcelain"], cwd=first), b"")

    def test_startup_probe_is_read_only_and_generated_mcp_follows_checkout(self):
        start = ("initialize", {})
        hello, = self.mcp(start)
        self.assertIn("no .kge/", hello["instructions"])
        store = self.root / ".kge"
        self.assertFalse(store.exists())
        store.mkdir()
        (store / "memory.sqlite").touch()
        hello, = self.mcp(start)
        self.assertIn("incomplete .kge/", hello["instructions"])
        self.assertEqual(list(store.iterdir()), [store / "memory.sqlite"])
        self.assertEqual((store / "memory.sqlite").stat().st_size, 0)
        first, _ = self.linked_projects()
        generated = json.loads(self.cli("setup", "claude").stdout)["mcpServers"]["kge"]
        hello, = self.mcp(start)
        self.assertIn("expected .kge/ files", hello["instructions"])
        events = [start, ("tools/call", {"name": "kge_init", "arguments": {"worktree": str(first)}})]
        wire = "".join(json.dumps(dict(jsonrpc="2.0", method=m, params=p, id=i)) + "\n"
                       for i, (m, p) in enumerate(events))
        response = subprocess.run([generated["command"], *generated["args"]], input=wire, text=True,
                                  env=self.env, cwd=first, check=True, capture_output=True, timeout=10)
        hello, initialized = [json.loads(line)["result"] for line in response.stdout.splitlines()]
        self.assertIn("primary checkout has .kge/", hello["instructions"])
        self.assertEqual(initialized["structuredContent"]["root"], str(first))
        self.assertTrue((first / ".kge/memory.yaml").exists())
        self.assertFalse((first / "CLAUDE.md").exists())

    def test_antigravity_preserves_config_link_and_rejects_escape(self):
        settings = self.directory / ".gemini"
        config = settings / "antigravity/mcp_config.json"
        real = settings / "config/mcp_config.json"
        config.parent.mkdir(parents=True)
        real.parent.mkdir()
        original = b'{"mcpServers":{"existing":{"command":"keep"}}}'
        real.write_bytes(original)
        try:
            config.symlink_to("../config/mcp_config.json")
        except OSError:
            self.skipTest("Symlinks unavailable")
        args = ("setup", "antigravity", "--install", "--config", str(config))
        result = json.loads(self.cli(*args).stdout)
        self.assertTrue(config.is_symlink())
        self.assertEqual(Path(result["backup"]).read_bytes(), original)
        self.assertEqual(set(json.loads(real.read_bytes())["mcpServers"]), {"existing", "kge"})
        self.assertFalse(json.loads(self.cli(*args).stdout)["changed"])
        config.unlink()
        target = self.directory / "outside.json"
        target.write_bytes(original)
        config.symlink_to(target)
        self.assertNotEqual(self.cli(*args, check=False).returncode, 0)
        self.assertEqual(target.read_bytes(), original)

    def test_compact_profile_and_recall_alias(self):
        self.cli("save", "billing", "--ok", "Use cents")
        self.assertEqual(self.cli("recall", "billing").stdout, self.cli("kge_recall", "billing").stdout)
        full, = self.mcp(("tools/list", {}))
        self.env["KGE_MCP_PROFILE"] = "compact"
        hello, compact = self.mcp(("initialize", {}), ("tools/list", {}))
        self.assertIn("kge_preflight", hello["instructions"])
        self.assertLess(len(json.dumps(compact)), len(json.dumps(full)) / 2)
        self.assertIn("kge_project_sessions", {tool["name"] for tool in compact["tools"]})
        self.assertNotIn("kge_pin", {tool["name"] for tool in compact["tools"]})

    def test_encoding_repair_backs_up_and_preserves_unicode(self):
        self.cli("save", "encoding", "--ok", "café â†’ MÃ¼nchen ✓", "--fail", "Unknown �")
        result = json.loads(self.cli("doctor", "--repair-encoding").stdout)
        self.assertEqual(result["encoding_repair"]["fields_changed"], 1)
        self.assertTrue(result["encoding_repair"]["backup"])
        self.assertEqual(result["encoding_issues"], [{"file": "memory.yaml", "keyword": "encoding", "field": "fail"}])
        self.assertIn("café → München ✓", self.cli("recall", "encoding").stdout)
        self.assertEqual(json.loads(self.cli("history", "encoding").stdout)["total"], 2)
