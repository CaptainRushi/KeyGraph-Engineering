"""Acceptance tests for KGE v2.2: semantic search, labels, and instant mnemonic keywords."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import yaml

PACKAGE = Path(__file__).resolve().parents[1]
REPO_ROOT = PACKAGE.parent
CLI = PACKAGE / "kge" / "cli.py"
sys.path.insert(0, str(PACKAGE))

from kge import db, embeddings, labels, mcp_server, onboarding, packer, recall, semantic_index, tools, yaml_store  # noqa: E402


SHORT_FIXTURE = (
    ("limits", "lib/config/limits.ts:12",
     "Enforce hard per-run API spend budget cap of $0.45 and max token ceilings per scan.",
     "Removing per-run budget guards allows runaway OpenRouter spend on retries.",
     ["spend ceiling"]),
    ("proxy", "proxy.ts:28",
     "Allow Clerk middleware preview fallback when NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY is unset.",
     "Throwing hard in middleware crashes preview deployments lacking OAuth env secrets.",
     ["preview auth middleware"]),
    ("ssrf-probe", "lib/clients/website-probe.ts:44",
     "Pin resolved DNS IP and block loopback, private RFC1918, and link-local cloud metadata addresses for SSRF defense.",
     "Naive fetch follows redirects to internal network addresses and leaks instance IAM credentials.",
     ["dns pinned fetch"]),
    ("radar-crawler", "lib/scanners/radar.ts:61",
     "Degrade gracefully when Reddit, X, or Hacker News block anonymous scraping and mark channel partial.",
     "Throwing on upstream 403 aborts the entire multi-source competitor radar scan.",
     ["social scraper"]),
    ("globals-css", "app/globals.css:3",
     "Keep Tailwind utility stylesheet minimal and avoid inlining base64 assets or full icon font bundles.",
     "Inlined data URIs inflated initial document transfer size from 150KB to 500KB.",
     ["landing stylesheet"]),
    ("openrouter", "lib/clients/openrouter.ts:52",
     "Bound LLM HTTP calls with AbortSignal.timeout, exponential backoff with jitter, and Retry-After handling.",
     "Unbounded retries on upstream rate limits stall worker jobs indefinitely.",
     ["llm client backoff"]),
    ("paywall", "lib/entitlements/redact.ts:19",
     "Strip locked recommendations on the server before returning JSON responses to free-tier users.",
     "CSS blur or client-only gating exposes paid report fields in HTTP response bodies.",
     ["server redaction"]),
    ("rls-0026", "supabase/migrations/0026_protect_generated_scan_data.sql:8",
     "Enable Postgres RLS on generated_scans so users can only SELECT rows matching auth.uid().",
     "Leaving anon key read access open lets any signed-in user enumerate other tenants' scans.",
     ["scan row security"]),
    ("pdf-font", "lib/export/pdf-layout.ts:79",
     "Embed JetBrains Mono with { subset: false } in pure-Node PDF export.",
     "Subsetting JetBrains Mono (indexToLocFormat=1) corrupts glyphs into blank spaces.",
     ["blank pdf glyphs"]),
    ("dodo", "lib/clients/payments.ts:34",
     "Verify Dodo Payments webhook HMAC-SHA256 signatures over the raw request body with timingSafeEqual.",
     "Parsing JSON before HMAC verification breaks signature checks and allows forged upgrade events.",
     ["dodo checkout webhooks"]),
    ("next-config", "next.config.ts:14",
     "Declare serverExternalPackages for pdfkit and fontkit so Next.js does not bundle AFM font metrics away.",
     "Bundling pdfkit removes Helvetica.afm at runtime and throws ENOENT during export.",
     ["pdfkit bundling"]),
    ("bridge-py", "services/agent_reach_bridge/main.py:88",
     "Keep Python FastAPI bridge bound to localhost with shared bearer header and strict per-request timeout.",
     "Concurrent Playwright tabs exhausted container RAM and hung bridge health checks.",
     ["python playwright bridge"]),
    ("ai-sdk", "lib/ai/sdk.ts:22",
     "Pass reasoning: { effort: 'low' } for fast extraction passes and disable streaming for structured JSON schemas.",
     "High reasoning effort multiplied latency and broke strict JSON schema truncation budgets.",
     ["model reasoning effort"]),
    ("full-scan", "lib/jobs/full-platform-scan.ts:47",
     "Run fullPlatformScan stages sequentially with checkpointed Supabase progress rows.",
     "Using Promise.all across all six collectors scrambled status updates and hit DB pool exhaustion.",
     ["scan orchestrator"]),
    ("report-cache", "lib/cache/report-cache.ts:15",
     "Key cached scan reports by normalized URL, plan tier, and prompt schema version with 24h TTL.",
     "Omitting plan tier from cache keys served redacted free previews to paying subscribers.",
     ["scan result cache"]),
    ("idempotency", "app/api/webhooks/route.ts:31",
     "Insert webhook event_id into processed_events with UNIQUE constraint before granting credits.",
     "Non-idempotent webhook delivery double-credited users whenever the payment processor retried.",
     ["webhook dedupe"]),
    ("csrf-origin", "lib/security/csrf.ts:18",
     "Validate Origin and Host headers strictly on state-changing POST/DELETE API routes.",
     "Skipping Origin validation allowed cross-site form submissions using ambient session cookies.",
     ["origin check"]),
    ("md-export", "lib/export/markdown.ts:29",
     "Escape untrusted scraped titles and neutralize javascript: URLs before generating downloadable reports.",
     "Interpolating raw crawl text allowed XSS payloads inside rendered report previews.",
     ["report sanitizer"]),
    ("e2e-seed", "lib/testing/e2e-seed.ts:11",
     "Reset synthetic test tenants inside a single transaction and never run seed scripts when NODE_ENV=production.",
     "Running Playwright fixtures against staging wiped real demo accounts.",
     ["test fixture guard"]),
)


def _fastembed_cached() -> bool:
    return embeddings._has_module("fastembed") and embeddings.is_model_cached(embeddings.DEFAULT_MODELS["fastembed"])


class LabelsAndKeywordsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="kge-v22-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / "lib" / "export").mkdir(parents=True)
        (self.root / "lib" / "clients").mkdir(parents=True)
        self.pdf_file = self.root / "lib" / "export" / "pdf-layout.ts"
        self.pdf_file.write_text(
            "\n".join(f"export const LINE_{i} = {i};" for i in range(1, 90)) + "\n",
            encoding="utf-8",
        )
        self.pay_file = self.root / "lib" / "clients" / "payments.ts"
        self.pay_file.write_text(
            "\n".join(f"export const PAY_{i} = {i};" for i in range(1, 45)) + "\n",
            encoding="utf-8",
        )
        self.client = tools.Tools(self.root)

    def _run_cli(self, *args, check=True):
        return subprocess.run(
            [sys.executable, str(CLI), *args, "--root", str(self.root)],
            text=True, capture_output=True, check=check, timeout=15,
        )

    def test_label_auto_labeling_normalization_and_validation(self):
        self.assertIn("migration", labels.auto_label(where="supabase/migrations/0026.sql:1", ok="Enable RLS"))
        self.assertIn("security", labels.auto_label(where="supabase/migrations/0026.sql:1", ok="Enable RLS"))
        self.assertIn("billing", labels.auto_label(ok="Verify Dodo webhook HMAC $10"))
        self.assertIn("security", labels.auto_label(ok="Verify Dodo webhook HMAC $10"))
        self.assertIn("pdf", labels.auto_label(where="lib/export/pdf-layout.ts:79", fail="Avoid subset"))
        self.assertIn("dead_end", labels.auto_label(fail="Avoid subsetting JetBrains Mono"))
        self.assertIn("perf", labels.auto_label(fail="HTTP 429 timeout and 500KB bloat"))
        self.assertIn("test", labels.auto_label(where="src/foo.test.ts:5", ok="Check fixture"))
        self.assertEqual(labels.clean_labels(["Security", "auth_flow", "security", "Billing"]), ["auth-flow", "billing", "security"])
        with self.assertRaises(ValueError):
            labels.clean_labels(["bad$label"])
        with self.assertRaises(ValueError):
            labels.clean_labels([f"tag-{i}" for i in range(9)])
        with self.assertRaises(ValueError):
            labels.clean_labels(["a" * 33])

    def test_label_crud_filtering_inline_tags_and_legacy_yaml_compat(self):
        # Legacy unlabeled v2 YAML still loads unchanged.
        self.client.store.save({"keywords": {"legacy-note": {"where": "a.py:1", "ok": "Old entry", "score": 0.8}}})
        self.assertEqual(self.client.kge_get("legacy-note")["labels"], [])

        saved = self.client.kge_save(
            "dodo", ok="Verify HMAC over raw body.", fail="Parsed JSON breaks check.",
            where="lib/clients/payments.ts:34", label="billing,security", kind="invariant",
        )
        self.assertEqual(saved["labels"], ["billing", "invariant", "security"])

        self.client.kge_save(
            "pdf-font", ok="Use subset: false.", fail="Blank glyphs.",
            where="lib/export/pdf-layout.ts:79", label="pdf,gotcha",
        )
        self.client.kge_save(
            "paywall", ok="Redact locked fields server-side.", fail="Client blur leaks JSON.",
            label="security,api",
        )

        # add / rm / set
        self.assertEqual(self.client.kge_label("pdf-font", "add", ["invariant"])["labels"], ["gotcha", "invariant", "pdf"])
        self.assertEqual(self.client.kge_label("pdf-font", "rm", ["gotcha"])["labels"], ["invariant", "pdf"])
        self.assertEqual(self.client.kge_label("pdf-font", "set", ["pdf", "font"])["labels"], ["font", "pdf"])

        # replace_labels override
        replaced = self.client.kge_save("paywall", ok="Redact server-side.", label="privacy", replace_labels=True)
        self.assertEqual(replaced["labels"], ["privacy"])

        # Multi-label OR vs match_all AND
        or_res = yaml.safe_load(self.client.kge_recall("dodo pdf-font paywall", labels=["billing", "pdf"]))["keywords"]
        self.assertEqual(set(or_res), {"dodo", "pdf-font"})
        and_res = yaml.safe_load(self.client.kge_recall("dodo pdf-font", labels=["billing", "security"], match_all=True))["keywords"]
        self.assertEqual(list(and_res), ["dodo"])

        # Inline label: / tag: filters
        inline = yaml.safe_load(self.client.kge_recall("label:billing"))["keywords"]
        self.assertEqual(list(inline), ["dodo"])
        inline_tag = yaml.safe_load(self.client.kge_recall("tag:pdf font"))["keywords"]
        self.assertIn("pdf-font", inline_tag)

        # Counts breakdown
        counts = self.client.kge_labels()["labels"]
        self.assertEqual(counts["billing"]["hot"], 1)
        self.assertEqual(counts["pdf"]["hot"], 1)
        self.assertEqual(counts["security"]["hot"], 1)

    def test_instant_mnemonic_keywords_order_budget_and_archive(self):
        for key, where, ok, fail, aliases in SHORT_FIXTURE:
            self.client.kge_save(key, ok=ok, fail=fail, where=where, alias=aliases)

        # #kw, @kw, bare keyword, and alias phrase match immediately.
        for prompt, expected in (
            ("Apply #pdf-font before shipping", "pdf-font"),
            ("Check @dodo webhook signing", "dodo"),
            ("Audit rls-0026 policy", "rls-0026"),
            ("Fix the blank pdf glyphs issue", "pdf-font"),
        ):
            with self.subTest(prompt=prompt):
                parsed = yaml.safe_load(self.client.kge_recall(prompt, 240))["keywords"]
                self.assertEqual(next(iter(parsed)), expected)
                self.assertTrue(parsed[expected].get("ok"))
                self.assertTrue(parsed[expected].get("fail"))
                self.assertTrue(parsed[expected].get("labels"))

        # Dual-mention preserves EXACT mention order and BOTH keep ok + fail at b=240.
        raw_ab = self.client.kge_recall("Check #pdf-font and #dodo together", 240)
        self.assertLessEqual(packer.est_tokens(raw_ab), 240)
        ab = yaml.safe_load(raw_ab)["keywords"]
        self.assertEqual(list(ab)[:2], ["pdf-font", "dodo"])
        for k in ("pdf-font", "dodo"):
            self.assertIn("ok", ab[k])
            self.assertIn("fail", ab[k])

        raw_ba = self.client.kge_recall("Check #dodo and #pdf-font together", 240)
        self.assertEqual(list(yaml.safe_load(raw_ba)["keywords"])[:2], ["dodo", "pdf-font"])

        # Explicit mentions past 5 scale up to MAX_EXPLICIT_RESULTS=8.
        six = yaml.safe_load(
            self.client.kge_recall("#limits #proxy #dodo #paywall #pdf-font #rls-0026", 800)
        )["keywords"]
        self.assertEqual(list(six), ["limits", "proxy", "dodo", "paywall", "pdf-font", "rls-0026"])

        # Unknown #kw emits {} cleanly; CLI show exits non-zero with closest suggestion.
        self.assertEqual(self.client.kge_recall("#nonexistent-xyz-999", 240), "{}")
        missing = self._run_cli("show", "pdf-fnt", check=False)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("pdf-font", missing.stderr)

        # Archive past HOT_LIMIT (400) still recalls explicitly by keyword.
        bulk = {f"filler-{i:03d}": {"where": f"src/f{i}.py:1", "ok": f"Filler {i}", "score": 0.5} for i in range(405)}
        self.client.store.save({"keywords": bulk})
        self.client.kge_save("old-cold-kw", ok="Archived rule stays retrievable.", fail="Avoid drift.", score=0.05)
        self.assertIn("old-cold-kw", self.client.store.load(archive=True)["keywords"])
        cold_hit = yaml.safe_load(self.client.kge_recall("Check #old-cold-kw please", 240))["keywords"]
        self.assertIn("old-cold-kw", cold_hit)
        self.assertIn("Archived rule", cold_hit["old-cold-kw"]["ok"])

    def test_compress_session_overrides_mcp_resource_and_setup_outputs(self):
        saved = self.client.kge_compress_session(
            "s1",
            "Decision: Keep subset false in lib/export/pdf-layout.ts:79\n"
            "Failure: Subsetting breaks monospace glyphs in lib/export/pdf-layout.ts:79\n",
            keyword="pdf-rule",
            labels=["pdf", "invariant"],
        )
        self.assertEqual(saved["keywords"], 1)
        node = self.client.kge_get("pdf-rule")
        self.assertEqual(node["labels"], ["invariant", "pdf"])

        # MCP tools & resource kge://keywords
        init = mcp_server.dispatch(None, self.root, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertIn("resources", init["result"]["capabilities"])
        res_list = mcp_server.dispatch(None, self.root, {"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
        self.assertEqual(res_list["result"]["resources"][0]["uri"], "kge://keywords")

        mcp_server.dispatch(None, self.root, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "kge_save", "arguments": {
                "keyword": "dodo", "ok": "Verify HMAC.", "fail": "Never parse JSON first.",
                "labels": ["billing", "security"], "where": "lib/clients/payments.ts:34",
            }},
        })
        res_read = mcp_server.dispatch(None, self.root, {
            "jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "kge://keywords"},
        })
        directory_text = res_read["result"]["contents"][0]["text"]
        self.assertIn("dodo [billing,security] -> lib/clients/payments.ts:34", directory_text)
        self.assertIn("pdf-rule [invariant,pdf] -> lib/export/pdf-layout.ts:79", directory_text)

        # CLI setup targets + doctor fields
        claude_cfg = json.loads(self._run_cli("setup", "claude-hooks").stdout)
        self.assertEqual(set(claude_cfg["hooks"]), {"UserPromptSubmit", "Stop"})
        gemini_cfg = json.loads(self._run_cli("setup", "gemini-hooks").stdout)
        self.assertEqual(set(gemini_cfg["hooks"]), {"BeforeAgent", "AfterAgent"})
        self.assertEqual(gemini_cfg["hooks"]["BeforeAgent"][0]["hooks"][0]["timeout"], 5000)
        rules_text = self._run_cli("setup", "rules").stdout
        self.assertIn("kge_recall", rules_text)
        self.assertIn("kge_save", rules_text)
        doc = json.loads(self._run_cli("doctor").stdout)
        for field in ("semantic_backend", "model_id", "state", "indexed_count", "missing_count"):
            self.assertIn(field, doc)

    def test_security_secrets_remote_refusal_and_anchor_drift(self):
        # reasoning: { effort: 'low' } allowed; secrets blocked on kge_save.
        ok = self.client.kge_save("ai-sdk", ok="Pass reasoning: { effort: 'low' } for extraction.")
        self.assertIn("effort", ok["ok"])
        for bad in ("Use sk-1234567890abcdefghijklmnop here", "token ghp_1234567890abcdefghijkl"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.client.kge_save("bad-secret", ok=bad)

        # Remote OpenAI-compatible backend refuses unsanitized secret text before network call.
        remote = embeddings.OpenAICompatBackend("text-embedding-3-small", api_key="dummy-key")
        with patch("urllib.request.urlopen") as mock_open:
            with self.assertRaises(ValueError):
                remote.embed_documents(["Use sk-1234567890abcdefghijklmnop"])
            mock_open.assert_not_called()

        # Anchor drift: unrelated edit fresh, line shift detected, mutated line stale.
        self.client.kge_save("pdf-font", ok="Keep subset false.", where="lib/export/pdf-layout.ts:79")
        original = self.pdf_file.read_text(encoding="utf-8")
        self.pdf_file.write_text(original + "// unrelated footer\n", encoding="utf-8")
        self.assertFalse(self.client.kge_get("pdf-font")["stale"])

        self.pdf_file.write_text("// header 1\n// header 2\n" + original, encoding="utf-8")
        shifted = self.client.kge_get("pdf-font")
        self.assertTrue(shifted["shifted"])
        self.assertEqual(shifted["where"], "lib/export/pdf-layout.ts:81")

        self.pdf_file.write_text(original.replace("LINE_79 = 79", "MUTATED_79 = 999"), encoding="utf-8")
        self.assertTrue(self.client.kge_get("pdf-font")["stale"])

    def test_semantic_index_incremental_and_model_isolation(self):
        class FakeEmbedder:
            name = "fake"

            def __init__(self, model_id, offset=0.0):
                self.model_id = model_id
                self.offset = offset
                self.calls = 0

            def embed_documents(self, texts):
                self.calls += len(texts)
                return [[1.0, self.offset + i * 0.01, 0.0] for i in range(len(texts))]

            def embed_query(self, text):
                return [1.0, self.offset, 0.0]

        self.client.kge_save("alpha", ok="First note")
        self.client.kge_save("beta", ok="Second note")
        mem = self.client._all_memory()
        e1 = FakeEmbedder("model-a")
        with closing(db.connect(self.root)) as cx:
            r1 = semantic_index.reindex(cx, mem, e1)
            self.assertEqual(r1["indexed"], 2)
            self.assertEqual(e1.calls, 2)
            r2 = semantic_index.reindex(cx, mem, e1)
            self.assertEqual(r2["indexed"], 0)
            self.assertEqual(r2["skipped"], 2)
            self.assertEqual(e1.calls, 2)

            # Switching model_id stores separate vectors without mixing.
            e2 = FakeEmbedder("model-b", offset=0.5)
            r3 = semantic_index.reindex(cx, mem, e2)
            self.assertEqual(r3["indexed"], 2)
            count = cx.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0]
            self.assertEqual(count, 4)

            # Removing an entry deletes its stale row.
            del mem["keywords"]["beta"]
            r4 = semantic_index.reindex(cx, mem, e1)
            self.assertEqual(r4["removed"], 1)

    @unittest.skipUnless(_fastembed_cached(), "fastembed model is not cached locally")
    def test_real_fastembed_semantic_recall_and_negative_guard(self):
        for key, where, ok, fail, aliases in SHORT_FIXTURE:
            self.client.kge_save(key, ok=ok, fail=fail, where=where, alias=aliases)
        info = self.client.kge_reindex(allow_download=False)
        self.assertEqual(info["dims"], 384)
        self.assertEqual(info["indexed"], len(SHORT_FIXTURE))

        # Warm recall check on zero-overlap paraphrases.
        queries = (
            ("How do we stop a run from spending too much money?", "limits"),
            ("What happens to sign-in when env credentials aren't configured in a preview deploy?", "proxy"),
            ("How do we stop attackers from making our server hit localhost or 169.254.169.254?", "ssrf-probe"),
            ("What if a social site rejects our unauthenticated crawler?", "radar-crawler"),
            ("Why did the home page network payload jump from 150KB to 500KB?", "globals-css"),
            ("Provider returned HTTP 429 and our agent hung forever", "openrouter"),
            ("A user inspected DevTools network JSON to read unpaid advice", "paywall"),
            ("How do we prevent one customer from listing another customer's database records?", "rls-0026"),
            ("Why are code blocks showing empty rectangles in the generated document?", "pdf-font"),
            ("Incoming billing callback signature check fails after body parsing", "dodo"),
        )
        hits = 0
        latencies = []
        for prompt, expected in queries:
            t0 = time.perf_counter()
            raw = self.client.kge_recall(prompt, 240, use_semantic=True)
            latencies.append((time.perf_counter() - t0) * 1000)
            keys = list((yaml.safe_load(raw) or {}).get("keywords", {}).keys())[:3]
            if expected in keys:
                hits += 1
        self.assertGreaterEqual(hits, 9, f"Expected >=9/10 zero-overlap semantic hits, got {hits}/10")
        latencies.sort()
        self.assertLess(latencies[int(0.95 * len(latencies)) - 1], 60.0)

        negatives = (
            "how to center a div in React",
            "git rebase onto main syntax",
            "Python list comprehension example",
            "what is the capital of France",
            "write a haiku about autumn rain",
            "how to calculate fibonacci recursively in Rust",
        )
        fps = sum(
            bool((yaml.safe_load(self.client.kge_recall(q, 240, use_semantic=True)) or {}).get("keywords"))
            for q in negatives
        )
        self.assertLessEqual(fps, 1, f"Expected <=1/6 negative false positives, got {fps}/6")


if __name__ == "__main__":
    unittest.main()
