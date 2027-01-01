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
