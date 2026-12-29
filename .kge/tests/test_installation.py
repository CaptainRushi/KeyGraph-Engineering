"""Exercise the installed entry points from a separate Git project."""

import base64
import json
import os
from pathlib import Path
import shlex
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
