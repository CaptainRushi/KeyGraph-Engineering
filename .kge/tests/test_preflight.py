"""Reproduce task startup from a different checkout and a noninteractive shell."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE))
from kge import __version__, mcp_server, preflight


class PreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "main project"
        self.linked = self.root.parent / "dashboard checkout"
        self.root.mkdir()
        self.env = {**os.environ, "PYTHONPATH": str(PACKAGE)}
        self.git("init", "-qb", "main")
        for name, text in {
            "app/app/page.tsx": "export default function Dashboard() {}",
            "app/app/layout.tsx": 'import "../astryx.css"',
            "app/astryx.css": ".app {}",
            "DESIGN.md": "# Design\nUse warm ivory for dashboard panels.",
            "docs/09-MEMORY.md": "Keep Astryx CSS scoped to the authenticated layout.",
            "AGENTS.md": "Record new dependencies in the decisions log.",
            "package.json": '{"dependencies":{"react":"1"}}',
        }.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", ".")
        self.git("commit", "-qm", "Base")
        self.git("worktree", "add", "-qb", "dashboard", str(self.linked))

    def git(self, *args, cwd=None):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                        *args], text=True, cwd=cwd or self.root).strip()

    def cli(self, *args, cwd=None, payload=""):
        r = subprocess.run([sys.executable, "-m", "kge.cli", *args], cwd=cwd or self.linked,
                           text=True, input=payload, capture_output=True, timeout=15, check=True, env=self.env)
        return json.loads(r.stdout)

    def rpc(self, calls, *, auto=True):
        data = "".join(json.dumps({"id": i, "jsonrpc": "2.0", "method": "tools/call",
                                   "params": {"name": name, "arguments": args}}) + "\n"
                       for i, (name, args) in enumerate(calls))
        flags = ["--auto-worktree"] if auto else []
        r = subprocess.run([sys.executable, "-m", "kge.mcp_server", *flags, "--root", str(self.root)],
                           cwd=self.root, text=True, input=data, capture_output=True, timeout=15,
                           check=True, env=self.env)
        return [json.loads(line)["result"] for line in r.stdout.splitlines()]

    def test_dashboard_preflight(self):
        (self.root / "app/app/page.tsx").write_text("updated dashboard")
        self.git("commit", "-qam", "Update page")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        (self.linked / "app/astryx.css").write_text(".new {}")
        self.git("commit", "-qam", "Local CSS", cwd=self.linked)
        (self.linked / "app/astryx.css").write_text(".local {}")
        graph = self.linked / "graphify-out/graph.json"
        graph.parent.mkdir()
        graph.write_text(json.dumps({
            "nodes": [{"id": "a", "label": "getUser", "path": "lib/auth.ts"},
                      {"id": "b", "label": "Page", "path": "app/app/page.tsx"}],
            "links": [{"source": "b", "target": "a", "relation": "calls"}]}))
        result = self.cli("preflight", "Build the user dashboard", "--file", "app/app/page.tsx",
                          "--file", "app/astryx.css", "--dependency", "react", "--dependency", "@heroicons/react",
                          "--symbol", "getUser")
        self.assertEqual(result["root"], str(self.linked))
        checkout = result["checkout"]
        self.assertEqual((checkout["comparison"], checkout["ahead"], checkout["behind"]), ("diverged", 1, 1))
        self.assertEqual(checkout["local_changes"], ["app/astryx.css"])
        self.assertEqual(checkout["incoming_files"], ["app/app/page.tsx"])
        self.assertEqual(result["readiness"], {"node_modules": False, "env_local_present": False,
                                               "undeclared": ["@heroicons/react"]})
        self.assertEqual(result["impact"]["files"], ["app/app/page.tsx"])
        guidance = result["guidance"]
        self.assertEqual(guidance["css_imports"], [{"where": "app/app/layout.tsx:1", "imports": "../astryx.css"}])
        self.assertEqual({item["where"] for item in guidance["hints"]},
                         {"AGENTS.md:1", "DESIGN.md:2", "docs/09-MEMORY.md:1"})
        self.assertFalse((self.root / ".kge").exists())
        self.assertTrue((self.linked / ".kge/memory.yaml").exists())
        self.assertNotIn("warm ivory", (self.linked / ".kge/memory.yaml").read_text())

    def test_mcp_binding_then_write_lock_and_shared_suggestions(self):
        self.cli("work-save", "invoice", payload=json.dumps({"goal": "Dashboard integration",
                 "next_step": "Verify mobile layout", "session_id": "main-ui"}), cwd=self.root)
        target = {"worktree": str(self.linked), "prompt": "Dashboard"}
        outside = {"worktree": str(self.root.parent), "prompt": "Dashboard"}
        invalid, brief, health, suggested, named, saved, locked = self.rpc([
            ("kge_preflight", outside), ("kge_preflight", target), ("kge_memory_health", {}),
            ("kge_work_resume", {}), ("kge_work_resume", {"task": "invoice"}),
            ("kge_save", {"keyword": "units", "ok": "Use cents"}),
            ("kge_recall", dict(target, worktree=str(self.root)))])
        self.assertTrue(invalid["isError"])
        self.assertFalse((self.root.parent / ".kge").exists())
        for result in (brief, health):
            self.assertEqual(result["structuredContent"]["root"], str(self.linked))
        self.assertEqual(brief["structuredContent"]["work"]["status"], "project_history")
        self.assertEqual(suggested["structuredContent"]["suggestions"][0]["next"], "Verify mobile layout")
        self.assertEqual(named["structuredContent"]["status"], "project_history")
        self.assertEqual(named["structuredContent"]["goal"], "Dashboard integration")
        self.assertFalse(saved.get("isError"))
        self.assertTrue(locked["isError"])
        self.assertIn("units", (self.linked / ".kge/memory.yaml").read_text())
        with patch.dict(os.environ, {"KGE_SHARED_MEMORY": "0"}):
            self.assertEqual(mcp_server.call_tool(None, self.linked, "kge_work_resume", {}), {"status": "missing"})

    def test_legacy_root_preflight_and_running_version(self):
        other = self.root.parent / "foreign"
        other.mkdir()
        self.git("init", "-q", cwd=other)
        def call(**args):
            return "kge_preflight", {"prompt": "Dashboard", **args}

        results = self.rpc([
            call(), call(root="."), call(root=str(other)),
            call(root=str(self.root), worktree=str(self.linked)),
            call(root=str(self.linked)), ("kge_memory_health", {}),
            call(worktree=str(self.root)), ("kge_save", {"keyword": "test", "ok": "Use cents"}),
            call(root=str(self.linked)), ("kge_memory_health", {}),
        ], auto=False)
        self.assertTrue(all(row["isError"] for row in results[:4]))
        self.assertFalse((other / ".kge").exists())
        self.assertEqual(results[4]["structuredContent"]["root"], str(self.linked))
        health = results[5]["structuredContent"]
        self.assertEqual(health["version"], __version__)
        self.assertIsInstance(health["schema_version"], int)
        self.assertEqual(health["root"], str(self.linked))
        self.assertEqual(self.cli("health")["version"], __version__)
        self.assertEqual(results[6]["structuredContent"]["root"], str(self.root))
        self.assertTrue(results[8]["isError"])
        self.assertEqual(results[9]["structuredContent"]["root"], str(self.root))

    def test_work_resume_with_open_stdin_and_explicit_json(self):
        self.cli("work-save", "invoice", payload=json.dumps({"goal": "Use cents", "next_step": "Check invoice"}))
        with subprocess.Popen([sys.executable, "-m", "kge.cli", "work-resume"], cwd=self.linked,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=self.env) as proc:
            try:
                self.assertEqual(proc.wait(timeout=5), 0)
                self.assertEqual(json.load(proc.stdout)["task"], "invoice")
            finally:
                if proc.poll() is None:
                    proc.kill()
        self.assertEqual(self.cli("work-resume", "-", payload='{"task":"other"}')["status"], "missing")

    def test_private_text_and_invalid_targets(self):
        for name in (".env.local", "../outside", ":(glob)*", "keys/key.pem"):
            with self.assertRaises(ValueError):
                preflight.run(self.root, "Dashboard", [name])
        self.assertFalse((self.root / ".kge").exists())
        (self.root / "DESIGN.md").write_text("Dashboard token=never_publish_this")
        (self.root / "docs/09-MEMORY.md").write_text("<thinking>\nDashboard confidential\n</thinking>")
        result = preflight.run(self.root, "Dashboard")
        self.assertEqual(result["checkout"]["comparison"], "unavailable")
        self.assertNotIn("never_publish_this", str(result))
        self.assertNotIn("confidential", str(result))
        self.assertFalse(result["guidance"]["hints"])

    def test_linked_guidance_is_skipped(self):
        design = self.linked / "DESIGN.md"
        design.unlink()
        try:
            design.symlink_to(self.root / "DESIGN.md")
        except OSError:
            self.skipTest("Symlinks unavailable")
        self.assertNotIn("warm ivory", str(preflight.run(self.linked, "Dashboard")))

    def test_cached_reads_no_git_collection_or_sibling_sync(self):
        self.cli("init", cwd=self.root)
        self.cli("save", "invoice", "--ok", "Use integer cents", cwd=self.root)
        with patch("kge.git_activity.collect", side_effect=AssertionError("unexpected Git scan")), \
             patch("kge.project_sessions._sync", side_effect=AssertionError("unexpected backfill")):
            brief = preflight.run(self.linked, "Continue invoice")
            self.assertTrue(brief["git_activity"]["cached"])
            self.assertIn("integer cents", brief["recall"])
            for name in ("kge_work_resume", "kge_session_resume", "kge_project_sessions"):
                result = mcp_server.call_tool(None, self.linked, name, {})
                if name == "kge_project_sessions":
                    self.assertNotIn("decisions", result["sessions"][0])
                    self.assertNotIn("files", result["observations"][0])
                    ref = result["sessions"][0]["ref"]
                    expanded = mcp_server.call_tool(None, self.linked, name, {"ref": ref})
                    self.assertIn("decisions", expanded["sessions"][0])

    def test_primary_history_respects_local_override_and_privacy(self):
        def history(keyword, **kwargs):
            return mcp_server.call_tool(None, self.linked, "kge_memory_history", {"keyword": keyword, **kwargs})

        self.cli("save", "cents", "--ok", "Old rule", cwd=self.root)
        self.cli("save", "cents", "--ok", "New rule", cwd=self.root)
        inherited = history("cents", offset=1, limit=1)
        self.assertEqual(inherited["source"], "primary")
        self.assertEqual(inherited["total"], 2)
        self.assertEqual(inherited["revisions"][0]["new"]["ok"], "Old rule")
        self.assertNotIn("sessions", inherited["revisions"][0]["new"])
        self.assertEqual(history("cents", store="sqlite")["total"], 0)
        with patch.dict(os.environ, {"KGE_SHARED_MEMORY": "0"}):
            self.assertEqual(history("cents")["total"], 0)
        for label in ("private", "worktree-only"):
            self.cli("save", label, "--ok", "Hidden", "--label", label, cwd=self.root)
            self.assertEqual(history(label)["total"], 0)
            self.cli("label", label, "rm", label, cwd=self.root)
            self.assertEqual(history(label)["total"], 0)
        self.cli("save", "cents", "--ok", "Use a local rule")
        self.assertEqual(self.cli("history", "cents")["total"], 1)
        self.assertNotIn("Old rule", str(history("cents")))

    def test_targeted_guidance_and_registration_impact(self):
        for name, text in {
            "AGENTS.md": "Dashboard layout styles and theme\n" * 17 + "Ask before adding a dep.",
            "components/scan-telemetry-section.tsx": "\n" * 24 + 'import "@/app/astryx.css";',
            "lib/copy.ts": 'export const BANNED_TERMS = ["example"]',
            "app/api/inngest/route.ts": (
                'import { serve } from "inngest/next";\n'
                'serve({ client, functions: [\n  fullPlatformScan, regenerateBlock,\n'
                '  /* commentedOut, */ otherTask, "commentedOut"\n] });'),
        }.items():
            path = self.linked / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", ".", cwd=self.linked)
        graph = self.linked / "graphify-out/graph.json"
        graph.parent.mkdir()
        symbols = ["fullPlatformScan", "regenerateBlock", "commentedOut"]
        nodes = [{"id": k, "label": k, "path": "lib/jobs.ts"} for k in symbols]
        routes = [f"app/api/{i}/route.ts" for i in range(12)] + ["components/view.tsx"]
        nodes.extend({"id": path, "label": path, "path": path} for path in routes)
        graph.write_text(json.dumps({"nodes": nodes, "links": [
            {"source": path, "target": symbols[0], "relation": "calls"} for path in routes]}))
        self.cli("save", "tractiondiff-blockers", "--ok", "Check billing first", cwd=self.root)
        brief = preflight.run(self.linked, "Add dashboard layout styles", ["app/astryx.css"], ["charts"], symbols[0])
        self.assertIn("tractiondiff-blockers", brief["recall"])
        self.assertIn("AGENTS.md:18", str(brief["guidance"]["hints"]))
        self.assertIn("BANNED_TERMS", str(brief["guidance"]["hints"]))
        self.assertIn("scan-telemetry-section.tsx:25", str(brief["guidance"]["css_imports"]))
        self.assertEqual(brief["impact"]["files"][0], routes[-1])
        self.assertEqual(len(brief["impact"]["files"]), 14)

        def query(name):
            return mcp_server.call_tool(None, self.linked, "kge_graph_query", {"symbol": name})

        self.assertEqual(query(symbols[1])["related"][0]["call_site"], "app/api/inngest/route.ts:3")
        self.assertFalse(query(symbols[2])["related"])

    def test_named_shared_checkpoint_by_exact_name_and_local_precedence(self):
        self.cli("work-save", "tax", payload='{"goal":"Calculate tax","session_id":"tax-a"}', cwd=self.root)
        self.cli("work-save", "tax-rates", payload='{"goal":"Collect rates","session_id":"tax-b"}', cwd=self.root)
        self.assertEqual(self.cli("work-resume", "tax")["goal"], "Calculate tax")
        self.assertEqual(self.cli("work-resume", "rate")["status"], "missing")
        with patch.dict(os.environ, {"KGE_SHARED_MEMORY": "0"}):
            result = mcp_server.call_tool(None, self.linked, "kge_work_resume", {"task": "tax"})
            self.assertEqual(result["status"], "missing")
        self.cli("work-save", "tax", payload='{"goal":"Test tax locally"}')
        self.assertEqual(self.cli("work-resume", "tax")["goal"], "Test tax locally")
