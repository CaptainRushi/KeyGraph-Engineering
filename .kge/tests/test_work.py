"""Exercise checkpoints and verification through the shell and coding-agent hooks."""

from contextlib import closing
import json
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
ENTRY = PACKAGE / "kge" / "cli.py"
sys.path.insert(0, str(PACKAGE))

from kge import cli, db, mcp_server, packer


class WorkTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.git("init", "-qb", "main")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "Work fixture")
        (self.root / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        self.file = self.root / "calc.py"
        self.file.write_text("TAX = 8\n", encoding="utf-8")
        (self.root / "test_calc.py").write_text(
            "import unittest\nfrom calc import TAX\n\n"
            "class TaxTest(unittest.TestCase):\n"
            "    def test_tax(self):\n"
            "        self.assertEqual(TAX, 8)\n", encoding="utf-8"
        )
        self.git("add", ".")
        self.git("commit", "-qm", "Fixture")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def run_cli(self, command, *args, payload=None, check=True):
        return subprocess.run(
            [sys.executable, "-S", str(ENTRY), command, "--root", str(self.root), *args],
            cwd=self.root, input=json.dumps(payload) if payload is not None else "", text=True,
            capture_output=True, check=check,
        )

    def resume(self, **args):
        return mcp_server.call_tool(None, self.root, "kge_work_resume", args)

    def test_checkpoint_survives_a_new_process_and_restores_only_eligible_sessions(self):
        saved = json.loads(self.run_cli("work-save", "invoice", payload={
            "goal": "Fix invoice rounding",
            "progress": ["Reproduced the rounding error"],
            "next_step": "Add a half-cent regression case",
            "blockers": ["Waiting for the rounding rule"],
            "files": ["calc.py:1"],
            "session_id": "agent-a",
        }).stdout)
        self.assertEqual(saved, {"task": "invoice", "status": "open", "revision": 1})
        self.assertEqual(self.resume(task="invoice")["files"], {"calc.py:1": "unchanged"})
        updated = mcp_server.call_tool(None, self.root, "kge_work_save", {
            "task": "invoice", "revision": 1, "next_step": "Add a half-cent test",
        })
        self.assertEqual(updated["revision"], 2)
        with self.assertRaisesRegex(ValueError, "Checkpoint changed"):
            mcp_server.call_tool(None, self.root, "kge_work_save", {
                "task": "invoice", "revision": 1, "next_step": "Overwritten",
            })

        self.file.write_text("TAX = 90\n", encoding="utf-8")
        event = {"session_id": "agent-a", "source": "compact"}
        context = lambda update: json.loads(self.run_cli(
            "hook-session-start", payload={**event, **update}).stdout)["hookSpecificOutput"]["additionalContext"]
        packet = context({})
        self.assertIn("Fix invoice rounding", packet)
        self.assertIn("Add a half-cent test", packet)
        self.assertIn("Waiting for the rounding rule", packet)
        self.assertIn("calc.py:1 changed", packet)
        self.assertLessEqual(packer.est_tokens(packet), packer.DEFAULT_CAP)
        self.assertNotIn("Fix invoice rounding", context({"session_id": "agent-b"}))
        self.assertNotIn("Fix invoice rounding", context({"source": "clear"}))
        self.git("switch", "-qc", "elsewhere")
        self.assertEqual(self.resume(), {"status": "missing"})
        self.assertNotIn("Fix invoice rounding", context({}))
        self.git("switch", "-q", "main")
        self.run_cli("work-save", "invoice", payload={"status": "done", "revision": 2})
        self.assertEqual(self.resume(task="invoice")["status"], "done")
        self.assertNotIn("Fix invoice rounding", context({}))

    def test_verification_receipts_distinguish_fresh_failed_empty_and_obsolete_runs(self):
        self.run_cli("work-save", "invoice", payload={"goal": "Verify invoice", "next_step": "Run the tax test"})
        argv = [sys.executable, "-m", "unittest", "test_calc"]
        passed = self.run_cli("verify", "--task", "invoice", "--", *argv)
        self.assertIn("KGE_VERIFY_RESULT=passed", passed.stdout)
        self.assertEqual(self.resume(task="invoice")["checks"][0]["freshness"], "current")
        with closing(db.connect(self.root)) as cx:
            event = {"session_id": "verify-contract", "turn_id": "1", "prompt": "Verify @keep_tests"}
            cli.pre_prompt(cx, self.root, event, 280, None, 0)
            tool = {**event, "tool_name": "exec_command", "tool_input": {"command": shlex.join(
                [sys.executable, str(ENTRY), "verify", "--root", str(self.root), "--task", "invoice", "--", *argv]
            )}, "tool_response": {"exit_code": 0, "output": passed.stdout}}
            edits, checks = cli.tool_observation(self.root, tool)
            self.assertEqual(checks, {"tests": "passed"})
            cli.post_tool(cx, self.root, tool, edits, checks)
            self.assertEqual(cli.stop(cx, self.root, event), {})
        # A KGE self-write must not invalidate a check, even in a repo that does not ignore .kge.
        (self.root / ".kge" / "memory.yaml").write_text("{}\n", encoding="utf-8")
        receipt = mcp_server.call_tool(None, self.root, "kge_check_status", {"argv": argv, "task": "invoice"})
        self.assertEqual((receipt["result"], receipt["freshness"]), ("passed", "current"))

        self.file.write_text("TAX = 90\n", encoding="utf-8")
        stale = json.loads(self.run_cli("check-status", "--task", "invoice", "--", *argv).stdout)
        self.assertEqual((stale["result"], stale["freshness"]), ("passed", "stale"))
        with closing(db.connect(self.root)) as cx:
            next_turn = {**event, "turn_id": "2"}
            cli.pre_prompt(cx, self.root, next_turn, 280, None, 0)
            cli.post_tool(cx, self.root, {**tool, "turn_id": "2"}, {}, {"tests": "passed"})
            self.assertEqual(cli.stop(cx, self.root, next_turn)["decision"], "block")
        failed = self.run_cli("verify", "--task", "invoice", "--", *argv, check=False)
        self.assertEqual(failed.returncode, 1)
        self.assertIn("KGE_VERIFY_RESULT=failed", failed.stdout)
        failed_receipt = self.resume(task="invoice")["checks"][0]
        self.assertEqual((failed_receipt["result"], failed_receipt["freshness"]), ("failed", "current"))
        self.assertEqual(mcp_server.call_tool(None, self.root, "kge_check_status", {
            "argv": [*argv, "-v"], "task": "invoice",
        }), {"status": "missing"})

        no_tests = [sys.executable, "-m", "unittest", "discover", "-p", "no_tests_here_*.py"]
        empty = self.run_cli("verify", "--", *no_tests, check=False)
        self.assertIn("KGE_VERIFY_RESULT=no_tests", empty.stdout)
        self.assertEqual(cli.tool_observation(self.root, {
            "tool_name": "exec_command",
            "tool_input": {"command": shlex.join([sys.executable, str(ENTRY), "verify", "--", *no_tests])},
            "tool_response": {"exit_code": 0, "output": empty.stdout},
        }), ({}, {}))

        # A runner that returns OK after editing a source file does not issue a passing receipt.
        (self.root / "test_mutation.py").write_text(
            "import unittest\nfrom pathlib import Path\n\n"
            "class MutationTest(unittest.TestCase):\n"
            "    def test_writes(self):\n"
            "        Path('calc.py').write_text('TAX = 10\\n')\n",
            encoding="utf-8",
        )
        mutation = [sys.executable, "-m", "unittest", "test_mutation"]
        result = self.run_cli("verify", "--", *mutation)
        self.assertIn("KGE_VERIFY_RESULT=unverified", result.stdout)
        receipt = json.loads(self.run_cli("check-status", "--", *mutation).stdout)
        self.assertEqual((receipt["result"], receipt["freshness"]), ("unverified", "unknown"))
        with closing(db.connect(self.root)) as cx:
            for line in cx.iterdump():
                if line.startswith("INSERT INTO \"check_receipts\""):
                    for raw in ("test_calc", "test_mutation", "Traceback", "AssertionError"):
                        self.assertNotIn(raw, line)

    def test_open_checkpoint_receipts_survive_ad_hoc_eviction(self):
        self.run_cli("work-save", "invoice", payload={"goal": "Keep open task receipt"})
        argv = [sys.executable, "-m", "unittest", "test_calc"]
        self.run_cli("verify", "--task", "invoice", "--", *argv)
        with closing(db.connect(self.root)) as cx, db.write(cx):
            scope = db.work_scope(self.root)
            for idx in range(55):
                cx.execute(
                    "INSERT INTO check_receipts VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (scope, "", f"adhoc-{idx}", "tests", "pytest", "passed", "snap", 0, float(10000 + idx), ""),
                )
        # Trigger eviction through a real verify invocation.
        self.run_cli("verify", "--", *argv)
        with closing(db.connect(self.root)) as cx:
            scope = db.work_scope(self.root)
            open_count = cx.execute(
                "SELECT count(*) FROM check_receipts WHERE scope=? AND task='invoice'", (scope,)
            ).fetchone()[0]
            adhoc_count = cx.execute(
                "SELECT count(*) FROM check_receipts WHERE scope=? AND task=''", (scope,)
            ).fetchone()[0]
        self.assertEqual(open_count, 1)
        self.assertLessEqual(adhoc_count, 50)

