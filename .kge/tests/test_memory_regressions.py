"""Regression coverage for bounded recall and persistent session facts."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import yaml

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE))

from kge import mcp_server, packer, tools


class MemoryRegressions(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        source = self.root / "src"
        source.mkdir()
        self.file = source / "billing.py"
        self.file.write_text("UNIT = 'cents'\n" + "\n".join(f"PADDING_{i} = {i}" for i in range(12)) + "\n",
                             encoding="utf-8")
        self.client = tools.Tools(self.root)

    def hook(self, prompt):
        result = subprocess.run([sys.executable, str(PACKAGE / "kge/cli.py"), "hook-pre-prompt",
                                 "--root", str(self.root)], check=True, text=True, capture_output=True,
                                input=json.dumps({"session_id": "fresh", "prompt": prompt}))
        return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]

    def test_full_notes_and_previous_failures_survive_an_update(self):
        long_note = "Use integer currency for this batch. " * 11 + "Keep the weekly settlement cutoff at noon."
        self.client.kge_compress_session("first", f"Decision: {long_note} src/billing.py:1\n"
                                         "Failure: Promise.all broke progress ordering in src/billing.py:1.")
        self.assertIn("weekly settlement cutoff", self.client.kge_get("src-billing-py")["ok"])
        self.client.kge_compress_session("second", "Decision: Rename the amount in src/billing.py:1.\n"
                                         "Failure: Widening the column broke the fixture in src/billing.py:1.")
        node = tools.Tools(self.root).kge_get("src-billing-py")
        self.assertEqual(node["history"][0]["session"], "first")
        self.assertIn(long_note.strip(), node["history"][0]["ok"])
        self.assertIn("Promise.all broke progress ordering", node["history"][0]["fail"])
        recalled = yaml.safe_load(self.client.kge_recall("Should I use Promise.all for all six jobs?"))
        self.assertIn("broke progress ordering", recalled["keywords"]["src-billing-py"]["fail"])

    def test_markdown_sections_capture_labeled_decisions_and_failures(self):
        path = self.root / "decisions.md"
        path.write_text("## ADR-001 — Currency\n\n**Decision:** Use integer cents.\n\n"
                        "## ADR-002 — Worker order\n\n**Decision** Process workers in order.\n"
                        "**Failure:** Parallel execution reordered events.\n\n"
                        "```text\nDecision: FENCED_OUTPUT_MARKER\n```\n", encoding="utf-8")
        saved = self.client.kge_compress_session("decisions", "decisions.md")
        self.assertEqual(saved["keywords"], 2)
        first = self.client.kge_get("adr-001-currency")
        second = self.client.kge_get("adr-002-worker-order")
        self.assertEqual(first["where"], "decisions.md:1")
        self.assertIn("Use integer cents", first["ok"])
        self.assertIn("reordered events", second["fail"])
        self.assertNotIn("FENCED_OUTPUT_MARKER", self.client.store.path.read_text(encoding="utf-8"))

    def test_inline_reasoning_effort_is_visible_but_private_fields_and_credentials_are_filtered(self):
        accepted = self.client.kge_compress_session("settings", "Decision: Pass reasoning: { effort: 'low' } "
                                                    "to the model in src/billing.py:1.")
        self.assertEqual(accepted["keywords"], 1)
        for note in ("Decision: reasoning: private scratch text.",
                     "Decision: config reasoning: { effort: 'low' }, reasoning_content: private text.",
                     "Decision: config reasoning: { effort: 'low' }, api_key=TEST_PRIVATE_VALUE."):
            with self.subTest(note=note):
                self.assertEqual(self.client.kge_compress_session("discard", note)["keywords"], 0)

    def test_budget_prioritizes_decisions_and_failures_over_linked_pointers(self):
        self.client.kge_compress_session("quota", "Decision: Cap invoice retries at 3 attempts in src/billing.py:1.\n"
                                         "Failure: Unbounded retries duplicated invoices in src/billing.py:1.")
        self.client.kge_alias("invoice retry policy", "src-billing-py")
        related = [f"nearly-unrelated-linked-source-symbol-with-a-long-name-{i}" for i in range(4)]
        self.client.store.save({"keywords": {key: {"where": f"src/linked-{i}.py:27", "score": 0.7}
                                            for i, key in enumerate(related)}})
        for key in related:
            self.client.kge_link("src-billing-py", key, "part_of")
        result = self.client.kge_recall("invoice retry policy", 120)
        self.assertLessEqual(packer.est_tokens(result), 120)
        entry = yaml.safe_load(result)["keywords"]["src-billing-py"]
        self.assertIn("3 attempts", entry["ok"])
        self.assertIn("duplicated invoices", entry["fail"])

    def test_excerpt_keeps_the_identifier_that_matched_a_long_note(self):
        details = " Keep the worker response and intermediate logs available until the scan finishes." * 12
        self.client.kge_compress_session("workers", "Decision: Avoid Promise.all at src/billing.py:1." + details)
        response = self.hook("Should I use Promise.all for the scan?")
        self.assertIn("Promise.all", response)
        self.assertLessEqual(packer.est_tokens(response), packer.DEFAULT_CAP)

    def test_hook_keeps_session_text_ahead_of_graph_hints(self):
        self.client.kge_compress_session("quota", "Decision: Cap invoice retries at 3 attempts in src/billing.py:1.\n"
                                         "Failure: Unbounded retries duplicated invoices in src/billing.py:1.")
        graph_file = self.root / "graph.json"
        graph_file.write_text(json.dumps({"nodes": [{"id": "check", "label": "Check", "path": "src/billing.py"}]}),
                              encoding="utf-8")
        subprocess.run([sys.executable, str(PACKAGE / "kge/cli.py"), "import-graphify", str(graph_file),
                        "--root", str(self.root)], check=True, capture_output=True)
        result = self.hook("Check the invoice retry policy @keep_tests")
        self.assertIn("@keep_tests", result)
        self.assertIn("[SESSION MEMORY]", result)
        self.assertIn("duplicated invoices", result)
        self.assertNotIn("#hint:", result)
        self.assertLessEqual(packer.est_tokens(result), packer.DEFAULT_CAP)

    def test_get_and_recall_share_line_freshness_and_include_sqlite_pins(self):
        self.client.kge_compress_session("currency", "Decision: Keep integer cents in src/billing.py:1.")
        self.file.write_text(self.file.read_text(encoding="utf-8") + "# Unrelated footer\n", encoding="utf-8")
        self.assertFalse(self.client.kge_get("src-billing-py")["stale"])
        self.assertNotIn("stale", yaml.safe_load(self.client.kge_recall("src-billing-py"))["keywords"]["src-billing-py"])
        mcp_server.call_tool(None, self.root, "kge_pin", {
            "slug": "weekly-cutoff", "kind": "invariant", "ok_note": "The weekly cutoff is noon UTC.",
            "where_ref": "src/billing.py:1",
        })
        mcp_server.call_tool(None, self.root, "kge_learn_alias", {
            "phrase": "scheduled settlement window", "kind": "kw", "target": "weekly-cutoff",
        })
        self.assertEqual(self.client.kge_get("scheduled settlement window")["source"], "sqlite")
        self.assertIn("noon UTC", self.hook("scheduled settlement window"))
        self.file.write_text(self.file.read_text(encoding="utf-8").replace("cents", "dollars"), encoding="utf-8")
        self.assertTrue(self.client.kge_get("src-billing-py")["stale"])
        self.assertTrue(self.client.kge_get("weekly-cutoff")["stale"])

    def test_cli_streams_git_history_past_the_text_limit(self):
        line = b"+" + b"x" * (tools.MAX_SOURCE_BYTES + 10) + b"\n"
        patch = (b"commit " + b"a" * 40 + b"\n\n    Keep currency in cents\n\n"
                 b"diff --git a/src/billing.py b/src/billing.py\n+++ b/src/billing.py\n@@ -1 +1 @@\n"
                 + line + b"commit " + b"b" * 40 + b"\n\n    Preserve weekly settlement cutoff\n")
        result = subprocess.run([sys.executable, str(PACKAGE / "kge/cli.py"), "kge_compress_session",
                                 "git-history", "-", "--root", str(self.root)],
                                input=patch, check=True, capture_output=True)
        self.assertEqual(json.loads(result.stdout)["keywords"], 2)
        self.assertIn("weekly settlement cutoff", self.client.kge_get("preserve-weekly-settlement-cutoff")["ok"])
