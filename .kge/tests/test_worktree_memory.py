"""Tests for cross-worktree auto-seeding, live sibling overlay, and --from modes."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE))
from kge import mcp_server, onboarding, preflight, project, tools, worktree_memory


class WorktreeMemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.main = self.base / "main-repo"
        self.main.mkdir()
        self.env = {**os.environ, "PYTHONPATH": str(PACKAGE)}
        self.git("init", "-qb", "main")
        (self.main / "src").mkdir()
        (self.main / "src" / "invoice.py").write_text("TOTAL = 0\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "Initial commit")

    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=cwd or self.main,
            text=True,
        ).strip()

    def add_worktree(self, name, branch=None):
        path = self.base / name
        self.git("worktree", "add", "-q", "-b", branch or name, str(path))
        return path

    def cli(self, *args, cwd=None, check=True):
        return subprocess.run(
            [sys.executable, "-m", "kge.cli", *args],
            cwd=cwd or self.main,
            text=True,
            capture_output=True,
            timeout=30,
            check=check,
            env=self.env,
        )

    def test_auto_seed_merges_primary_and_previous_worktrees_plus_live_overlay(self):
        wt1 = self.add_worktree("wt1", "feature-tax")
        wt2 = self.add_worktree("wt2", "feature-ui")

        onboarding.initialize(self.main)
        tools.Tools(self.main).kge_save(
            "rounding", ok="Use integer cents", where="src/invoice.py:1",
            aliases=["invoice rounding"], labels_list=["billing"], session_id="main-s1",
        )
        tools.Tools(self.main).kge_save(
            "secret-note", ok="Keep local", labels_list=["private"], session_id="main-s2",
        )
        tools.Tools(self.main).kge_save(
            "wip-note", ok="Worktree scratch", labels_list=["worktree-only"], session_id="main-s3",
        )
        # Put an archived note directly in main's archive.yaml
        main_cold = self.main / ".kge" / "archive.yaml"
        cold_data = json.loads(main_cold.read_text(encoding="utf-8"))
        cold_data["keywords"]["legacy-vat"] = {
            "ok": "Old VAT rate was 18 percent", "score": 0.1, "links": {}, "sessions": [], "out": [],
        }
        cold_data["aliases"]["old vat"] = "legacy-vat"
        main_cold.write_text(json.dumps(cold_data), encoding="utf-8")

        onboarding.initialize(wt1, seed_from="none")
        tools.Tools(wt1).kge_save(
            "tax", ok="Apply GST after discount", aliases=["gst order"], labels_list=["tax"], session_id="wt1-s1",
        )
        # Add a link from wt1's local "tax" note to main's "rounding" note to verify
        # cross-worktree links are preserved when seeding wt2.
        wt1_yaml = wt1 / ".kge" / "memory.yaml"
        wt1_data = json.loads(wt1_yaml.read_text(encoding="utf-8"))
        wt1_data["keywords"]["tax"]["links"] = {"depends_on": ["rounding"]}
        wt1_yaml.write_text(json.dumps(wt1_data), encoding="utf-8")

        # Initialize fresh wt2 — should auto-seed from both main and wt1.
        report = onboarding.initialize(wt2, index=True)
        self.assertEqual(report["seeded"]["status"], "seeded")
        self.assertEqual(report["seeded"]["keywords_added"], 2)
        self.assertEqual(report["seeded"]["archived_added"], 1)
        self.assertEqual(report["seeded"]["aliases_added"], 3)
        self.assertIn("primary", report["seeded"]["sources"])
        self.assertIn("feature-tax", report["seeded"]["sources"])

        hot_yaml = json.loads((wt2 / ".kge" / "memory.yaml").read_text(encoding="utf-8"))
        cold_yaml = json.loads((wt2 / ".kge" / "archive.yaml").read_text(encoding="utf-8"))
        self.assertEqual(set(hot_yaml["keywords"]), {"rounding", "tax"})
        self.assertEqual(hot_yaml["keywords"]["rounding"]["source"], "primary")
        self.assertEqual(hot_yaml["keywords"]["rounding"]["seeded_from"], "primary")
        self.assertEqual(hot_yaml["keywords"]["tax"]["source"], "worktree")
        self.assertEqual(hot_yaml["keywords"]["tax"]["seeded_from"], "feature-tax")
        self.assertEqual(hot_yaml["keywords"]["tax"]["links"], {"depends_on": ["rounding"]})
        self.assertIn("legacy-vat", cold_yaml["keywords"])
        self.assertEqual(cold_yaml["aliases"]["old vat"], "legacy-vat")
        # Never leak absolute paths or private/worktree-only entries.
        raw_wt2 = (wt2 / ".kge" / "memory.yaml").read_text(encoding="utf-8")
        self.assertNotIn(str(self.main), raw_wt2)
        self.assertNotIn(str(wt1), raw_wt2)
        self.assertNotIn("secret-note", raw_wt2)
        self.assertNotIn("wip-note", raw_wt2)

        # Save a new note in wt1 AFTER wt2 was initialized -> live overlay sees it in wt2 AND main.
        tools.Tools(wt1).kge_save("shipping", ok="Free shipping over 50", session_id="wt1-s2")
        self.assertEqual(tools.Tools(wt2).kge_get("shipping")["source"], "worktree")
        self.assertEqual(tools.Tools(wt2).kge_get("shipping")["origin"], "feature-tax")
        self.assertEqual(tools.Tools(self.main).kge_get("shipping")["ok"], "Free shipping over 50")
        self.assertIn("shipping (worktree)", tools.Tools(wt2).kge_directory())
        self.assertIn("Free shipping over 50", tools.Tools(wt2).kge_recall("shipping", use_semantic=False))

    def test_conflict_resolution_prefers_original_then_newer_then_primary(self):
        wt1 = self.add_worktree("wt1", "branch-a")
        wt2 = self.add_worktree("wt2", "branch-b")
        wt3 = self.add_worktree("wt3", "branch-c")

        onboarding.initialize(self.main)
        tools.Tools(self.main).kge_save("pricing", ok="Original main v1", session_id="m1")

        # wt1 seeds pricing v1 (unedited seeded copy).
        onboarding.initialize(wt1)
        self.assertEqual(
            json.loads((wt1 / ".kge" / "memory.yaml").read_text())["keywords"]["pricing"]["ok"],
            "Original main v1",
        )

        # Main updates pricing to v2; wt1 still holds unedited v1 seeded copy.
        tools.Tools(self.main).kge_save("pricing", ok="Original main v2", session_id="m2")
        # wt2 starts fresh and saves an original override later in time.
        onboarding.initialize(wt2, seed_from="none")
        time.sleep(0.02)
        tools.Tools(wt2).kge_save("pricing", ok="Wt2 newer override", session_id="w2")

        # wt3 seeds -> wt2's newer original note beats main v2, which beats wt1's seeded v1.
        onboarding.initialize(wt3)
        seeded = json.loads((wt3 / ".kge" / "memory.yaml").read_text())["keywords"]["pricing"]
        self.assertEqual(seeded["ok"], "Wt2 newer override")
        self.assertEqual(seeded["seeded_from"], "branch-b")

        # If wt2's note is updated via kge_label in wt1, wt1 becomes locally customized (drops seeded flags).
        tools.Tools(wt1).kge_label("pricing", "add", ["custom"])
        wt1_node = json.loads((wt1 / ".kge" / "memory.yaml").read_text())["keywords"]["pricing"]
        self.assertNotIn("source", wt1_node)
        self.assertNotIn("seeded_from", wt1_node)

    def test_removed_worktree_decisions_fallback_from_sessions_sqlite(self):
        wt1 = self.add_worktree("wt1", "ephemeral")
        onboarding.initialize(wt1)
        tools.Tools(wt1).kge_save("retry-policy", ok="Use exponential backoff", session_id="eph-1")
        self.git("worktree", "remove", "--force", str(wt1))

        wt2 = self.add_worktree("wt2", "next-feature")
        # startup_instructions reports no live sibling .kge/, wait — wt2 still seeds from sessions.sqlite!
        report = onboarding.initialize(wt2, index=True)
        self.assertEqual(report["seeded"]["status"], "seeded")
        self.assertEqual(report["seeded"]["keywords_added"], 1)
        node = json.loads((wt2 / ".kge" / "memory.yaml").read_text())["keywords"]["retry-policy"]
        self.assertEqual(node["ok"], "Use exponential backoff")
        self.assertEqual(node["source"], "history")
        self.assertEqual(node["seeded_from"], "ephemeral")

    def test_privacy_formerly_private_revisions_secrets_and_symlinks(self):
        wt1 = self.add_worktree("wt1", "feature-sec")
        wt2 = self.add_worktree("wt2", "feature-clean")

        onboarding.initialize(self.main)
        tools.Tools(self.main).kge_save("hidden", ok="Sensitive decision", labels_list=["private"], session_id="p1")
        tools.Tools(self.main).kge_label("hidden", "rm", ["private"])
        tools.Tools(self.main).kge_save("public", ok="Safe decision", session_id="p2")
        # Inject a hand-edited secret into main's memory.yaml.
        main_yaml = self.main / ".kge" / "memory.yaml"
        data = json.loads(main_yaml.read_text(encoding="utf-8"))
        data["keywords"]["leaked"] = {"ok": "token=ghp_1234567890abcdef1234567890", "score": 0.9}
        main_yaml.write_text(json.dumps(data), encoding="utf-8")

        # Put a symlinked memory.yaml in wt1.
        outside = self.base / "outside.yaml"
        outside.write_text(json.dumps({"meta": {"version": "kge-dict-v2", "turn_count": 0},
                                       "keywords": {"evil": {"ok": "Do not read"}}, "aliases": {}, "sessions": {}}))
        (wt1 / ".kge").mkdir()
        try:
            (wt1 / ".kge" / "memory.yaml").symlink_to(outside)
        except OSError:
            self.skipTest("Symlinks unavailable")

        onboarding.initialize(wt2)
        wt2_kws = json.loads((wt2 / ".kge" / "memory.yaml").read_text(encoding="utf-8"))["keywords"]
        self.assertEqual(set(wt2_kws), {"public"})

    def test_seed_from_modes_cli_folder_and_mcp_validation(self):
        wt1 = self.add_worktree("wt1", "feat-1")
        wt2 = self.add_worktree("wt2", "feat-2")
        wt3 = self.add_worktree("wt3", "feat-3")

        onboarding.initialize(self.main)
        tools.Tools(self.main).kge_save("main-only", ok="Main decision", session_id="m1")
        onboarding.initialize(wt1, seed_from="none")
        tools.Tools(wt1).kge_save("wt1-only", ok="WT1 decision", session_id="w1")

        # --from none keeps local memory.yaml empty
        res_none = json.loads(self.cli("init", "--from", "none", cwd=wt2).stdout)
        self.assertNotIn("seeded", res_none)
        self.assertEqual(json.loads((wt2 / ".kge" / "memory.yaml").read_text())["keywords"], {})

        # --from main pulls only main checkout
        res_main = json.loads(self.cli("init", "--from", "main", cwd=wt2).stdout)
        self.assertEqual(res_main["seeded"]["keywords_added"], 1)
        self.assertEqual(set(json.loads((wt2 / ".kge" / "memory.yaml").read_text())["keywords"]), {"main-only"})

        # --from worktrees merges linked worktree note without touching local main-only
        res_wt = json.loads(self.cli("init", "--from", "worktrees", cwd=wt2).stdout)
        self.assertEqual(set(json.loads((wt2 / ".kge" / "memory.yaml").read_text())["keywords"]),
                         {"main-only", "wt1-only"})
        self.assertEqual(res_wt["seeded"]["keywords_added"], 1)

        # CLI --from explicit folder path pointing at main/.kge
        res_path = json.loads(self.cli("init", "--from", str(self.main / ".kge"), cwd=wt3).stdout)
        self.assertEqual(res_path["seeded"]["status"], "seeded")
        self.assertEqual(set(json.loads((wt3 / ".kge" / "memory.yaml").read_text())["keywords"]), {"main-only"})

        # MCP rejects arbitrary filesystem paths for seed_from
        with self.assertRaises(ValueError):
            mcp_server.call_tool(None, wt3, "kge_init", {"seed_from": str(self.main / ".kge")})

        # preflight --from worktrees works cleanly on a fresh worktree
        wt4 = self.add_worktree("wt4", "feat-4")
        brief = preflight.run(wt4, "Check wt1", seed_from="worktrees")
        self.assertEqual(brief["seeded"]["status"], "seeded")
        self.assertIn("wt1-only", json.loads((wt4 / ".kge" / "memory.yaml").read_text())["keywords"])

    def test_shared_memory_disabled_and_startup_instructions_for_linked_only(self):
        wt1 = self.add_worktree("wt1", "only-linked")
        wt2 = self.add_worktree("wt2", "second-linked")

        onboarding.initialize(wt1)
        tools.Tools(wt1).kge_save("wt-rule", ok="From linked tree", session_id="w1")
        self.assertIn("Another worktree has .kge/ memory.", onboarding.startup_instructions(wt2))

        with patch.dict(os.environ, {"KGE_SHARED_MEMORY": "0"}):
            report = onboarding.initialize(wt2, index=True)
            self.assertEqual(report["seeded"]["status"], "disabled")
            self.assertEqual(json.loads((wt2 / ".kge" / "memory.yaml").read_text())["keywords"], {})
            self.assertEqual(tools.Tools(wt2).kge_get("wt-rule"), {})

    def test_bare_repository_linked_worktrees_share_memory(self):
        bare = self.base / "bare.git"
        self.git("clone", "--bare", "-q", str(self.main), str(bare))
        wt_a = self.base / "bare-a"
        wt_b = self.base / "bare-b"
        self.git("worktree", "add", "-q", "-b", "branch-a", str(wt_a), cwd=bare)
        self.git("worktree", "add", "-q", "-b", "branch-b", str(wt_b), cwd=bare)

        self.assertIsNone(project.primary_worktree(wt_a))
        self.assertEqual([p for p, _ in project.sibling_worktrees(wt_a)], [wt_b])

        onboarding.initialize(wt_a)
        tools.Tools(wt_a).kge_save("bare-rule", ok="Shared across bare worktrees", session_id="b1")
        report = onboarding.initialize(wt_b, index=True)
        self.assertEqual(report["seeded"]["status"], "seeded")
        self.assertEqual(report["seeded"]["keywords_added"], 1)
        self.assertEqual(tools.Tools(wt_b).kge_get("bare-rule")["source"], "worktree")


if __name__ == "__main__":
    unittest.main()
