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
        self.assertIn("dead-end", labels.auto_label(fail="Avoid subsetting JetBrains Mono"))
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
        import os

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

        with patch.dict(os.environ, {"KGE_SEMANTIC_BACKEND": "none"}):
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
                count = cx.execute(
                    "SELECT COUNT(*) FROM memory_embeddings WHERE model_id IN ('model-a', 'model-b')"
                ).fetchone()[0]
                self.assertEqual(count, 4)
                total = cx.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0]
                self.assertEqual(total, 4)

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


class BugFixRegressionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="kge-v22-bugfix-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.client = tools.Tools(self.root)

    def test_label_validation_and_inline_filter_boundaries(self):
        self.assertFalse(labels.is_valid_label_list(["security", "security"]))
        self.assertTrue(labels.is_valid_label_list(["billing", "security"]))
        cleaned, extracted = labels.extract_filters("check (label:security,billing) and tag:pdf!")
        self.assertEqual(extracted, ("security", "billing", "pdf"))
        for tag in ("security", "billing", "pdf"):
            self.assertNotIn(tag, cleaned)

    def test_model_cache_boundary_and_vector_finiteness(self):
        import os

        cache = self.root / "fastembed_cache"
        model_dir = cache / "models--Qdrant--bge-small-en-v1.5-onnx-Q"
        model_dir.mkdir(parents=True)
        (model_dir / "model.onnx").write_bytes(b"fake")
        with patch.dict(os.environ, {"FASTEMBED_CACHE_PATH": str(cache)}):
            self.assertTrue(embeddings.is_model_cached("BAAI/bge-small-en-v1.5"))
            self.assertFalse(embeddings.is_model_cached("BAAI/bge-small-en"))

        for bad_vec in ([float("nan"), 1.0], [float("inf"), 0.0], [float("-inf"), 0.0]):
            with self.assertRaises(ValueError):
                embeddings.pack_vector(bad_vec)

    def test_openai_url_and_response_validation(self):
        for bad_url in ("file:///etc/passwd", "http://api.openai.com/v1/embeddings", "ftp://example.com/emb"):
            with self.assertRaises(ValueError):
                embeddings.OpenAICompatBackend("m", url=bad_url, api_key="dummy")
        local = embeddings.OpenAICompatBackend("m", url="http://127.0.0.1:8080/v1/embeddings", api_key="dummy")
        self.assertEqual(local.url, "http://127.0.0.1:8080/v1/embeddings")

        class FakeResp:
            def __init__(self, payload):
                self._b = json.dumps(payload).encode()

            def read(self):
                return self._b

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

        backend = embeddings.OpenAICompatBackend("m", url="https://example.com/v1/embeddings", api_key="dummy")
        bad_payloads = (
            {"data": []},
            {"data": [{"index": 0, "embedding": [1.0]}, {"index": 1, "embedding": [1.0, 2.0]}]},
            {"data": [{"embedding": [1.0, 2.0]}, {"embedding": [1.0, 2.0]}]},
            {"data": [None, None]},
            {"data": [{"index": True, "embedding": [1.0]}, {"index": 1, "embedding": [1.0]}]},
            {"data": [{"index": 0, "embedding": "nope"}, {"index": 1, "embedding": [1.0]}]},
        )
        for payload in bad_payloads:
            with patch("urllib.request.urlopen", return_value=FakeResp(payload)):
                with self.assertRaises(ValueError):
                    backend.embed_documents(["a", "b"])

    def test_kge_save_and_compress_prioritize_explicit_labels_at_max(self):
        (self.root / "a.py").write_text("x = 1\n", encoding="utf-8")
        self.client.kge_save("overflow-kw", ok="initial", where="a.py:1", labels_list=["l1", "l2", "l3", "l4", "l5", "l6"])
        saved = self.client.kge_save("overflow-kw", ok="updated", labels_list=["exp-a", "exp-b", "exp-c"])
        self.assertEqual(len(saved["labels"]), labels.MAX_LABELS)
        for tag in ("exp-a", "exp-b", "exp-c"):
            self.assertIn(tag, saved["labels"])

        self.client.kge_compress_session(
            "s-overflow",
            "Decision: Keep new explicit tags in a.py:1\n",
            keyword="overflow-kw",
            labels=["new-x", "new-y", "new-z"],
        )
        got = self.client.kge_get("overflow-kw")["labels"]
        self.assertEqual(len(got), labels.MAX_LABELS)
        for tag in ("new-x", "new-y", "new-z"):
            self.assertIn(tag, got)

    def test_long_prompt_tail_mention_pointer_order_and_contract_directives(self):
        self.client.kge_save("tail-kw", ok="Keep tail anchor intact.", fail="Never drop tail.")
        long_prompt = ("filler words " * 800) + " please check #tail-kw"
        self.assertGreater(len(long_prompt), 8192)
        out = self.client.kge_recall(long_prompt, use_semantic=False)
        self.assertIn("tail-kw", out)

        mem = {
            "keywords": {
                "ptr-first": {"where": "a.py:1", "ok": "", "fail": "", "labels": []},
                "note-second": {"where": "b.py:2", "ok": "Use this note.", "fail": "Avoid bad.", "labels": []},
            },
            "aliases": {},
            "sessions": [],
        }
        ordered = recall.recall(mem, "Check #ptr-first then #note-second", self.root, max_tokens=240)
        self.assertLess(ordered.index("ptr-first"), ordered.index("note-second"))

        self.client.kge_save("keep_tests", ok="Should not trigger on directive.")
        self.client.kge_save("real-kw", ok="Real trigger note.")
        res = self.client.hook(
            {"hook_event_name": "BeforeAgent", "prompt": "@keep_tests check #real-kw"},
            "UserPromptSubmit",
        )
        self.assertEqual(res["hookSpecificOutput"]["hookEventName"], "BeforeAgent")
        self.assertIn("real-kw", res["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("keep_tests", res["hookSpecificOutput"]["additionalContext"])

        self.client.hook(
            {
                "hook_event_name": "AfterAgent",
                "session_id": "gem-after",
                "prompt_response": "Decision: Parse Gemini prompt_response.\nAvoid: Dropping prompt_response.",
            },
            "Stop",
        )
        recalled = self.client.kge_recall("Gemini prompt_response", use_semantic=False)
        self.assertIn("prompt_response", recalled)

    def test_v5_readonly_pins_semantic_status_and_label_prefilter(self):
        import os
        import sqlite3

        (self.root / "legacy.py").write_text("legacy = True\n", encoding="utf-8")
        mcp_server.call_tool(None, self.root, "kge_pin", {
            "slug": "legacy-pin",
            "where_ref": "legacy.py:1",
            "ok_note": "Keep legacy behavior.",
            "fail_note": "Do not break v5.",
            "score": 0.9,
        })
        db_path = self.root / ".kge" / "memory.sqlite"
        with closing(sqlite3.connect(db_path)) as cx:
            cx.execute("ALTER TABLE nodes DROP COLUMN labels")
            cx.execute("DROP TABLE memory_embeddings")
            cx.execute("PRAGMA user_version = 5")
            cx.commit()

        self.assertIn("legacy-pin", self.client.kge_recall("check legacy-pin", use_semantic=False))
        self.assertIn("legacy-pin", self.client.kge_directory())
        self.assertEqual(self.client.kge_get("legacy-pin")["ok"], "Keep legacy behavior.")
        with patch.dict(os.environ, {"KGE_SEMANTIC_BACKEND": "openai", "KGE_EMBED_API_KEY": "", "OPENAI_API_KEY": ""}):
            st = self.client.kge_semantic_status()
            self.assertEqual(st["state"], "missing_api_key")
            self.assertEqual(st["total_items"], 1)
        self.assertEqual(onboarding._semantic_report(self.root)["total_items"], 1)
        self.assertIsInstance(self.client.kge_labels(), dict)
        with closing(sqlite3.connect(db_path)) as cx:
            self.assertEqual(cx.execute("PRAGMA user_version").fetchone()[0], 5)
            tbl = cx.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='memory_embeddings'"
            ).fetchone()
            self.assertIsNone(tbl)

        pins = {
            "sec-pin": {"where": "s.py:1", "ok": "Sec pin.", "fail": "", "labels": ["security"]},
            "ui-pin": {"where": "u.py:1", "ok": "UI pin.", "fail": "", "labels": ["ui"]},
        }
        filtered = recall.recall({"keywords": {}, "aliases": {}, "sessions": []}, "label:security check", self.root, pins=pins)
        self.assertIn("sec-pin", filtered)
        self.assertNotIn("ui-pin", filtered)

    def test_inline_label_prefilter_hint_exclusion_alias_sync_show_and_mcp_symlink(self):
        import contextlib
        import io
        from kge import cli

        with closing(db.connect(self.root)) as cx:
            cx.execute(
                "INSERT INTO nodes (slug, tier, score, ok_note, labels, last_hit_turn, updated_at) "
                "VALUES ('hint:foo', 2, 0.5, 'hint', '[\"security\"]', 0, 1.0)"
            )
            cx.commit()
        self.client.kge_save("sec-kw", ok="Validate CSRF.", labels_list=["security"])
        self.client.kge_save("ui-kw", ok="Center modal.", labels_list=["ui"])
        self.assertEqual(self.client.kge_labels()["labels"]["security"]["sqlite"], 0)

        seen = {}

        def fake_sem(prompt, *, allowed_keys=None, **kw):
            seen["allowed"] = allowed_keys
            return []

        with patch.object(self.client, "_semantic_hits", side_effect=fake_sem):
            self.client.kge_recall("check modal label:security", use_semantic=True)
        self.assertEqual(seen["allowed"], {"sec-kw"})

        # Alias displacement syncs embeddings for both old and new owners.
        self.client.kge_save("owner-a", ok="A note.", aliases=["shared phrase"])
        calls = []
        with patch.object(self.client, "_sync_embedding", side_effect=lambda k, n, a: calls.append((k, list(a)))):
            self.client.kge_save("owner-b", ok="B note.", aliases=["shared phrase"])
        self.assertIn(("owner-b", ["shared phrase"]), calls)
        self.assertIn(("owner-a", []), calls)
        calls.clear()
        with patch.object(self.client, "_sync_embedding", side_effect=lambda k, n, a: calls.append((k, list(a)))):
            self.client.kge_alias("shared phrase", "owner-a")
        self.assertIn(("owner-a", ["shared phrase"]), calls)
        self.assertIn(("owner-b", []), calls)

        # CLI show suggests aliases and SQLite pin slugs.
        (self.root / "p.py").write_text("x = 1\n", encoding="utf-8")
        mcp_server.call_tool(None, self.root, "kge_pin", {
            "slug": "sqlite-guard", "where_ref": "p.py:1", "ok_note": "Guard pin.", "score": 0.9,
        })
        self.client.kge_save("pdf-font", ok="Embed full.", aliases=["blank-glyphs"])
        for typo, expected in (("sqlite-gaurd", "sqlite-guard"), ("blank-glyfs", "blank-glyphs")):
            err = io.StringIO()
            with patch.object(sys, "argv", ["kge", "show", typo, "--root", str(self.root)]):
                with contextlib.redirect_stderr(err):
                    rc = cli.yaml_main(self.root)
            self.assertEqual(rc, 1)
            self.assertIn(expected, err.getvalue())

        # MCP resources/read returns JSON-RPC error on symlinked memory.yaml instead of crashing.
        sym_root = self.root / "sym"
        (sym_root / ".kge").mkdir(parents=True)
        outside = self.root / "outside.yaml"
        outside.write_text("version: kge-dict-v2\nkeywords: {}\naliases: {}\nsessions: []\n", encoding="utf-8")
        (sym_root / ".kge" / "memory.yaml").symlink_to(outside)
        with closing(db.connect(sym_root)) as cx:
            resp = mcp_server.dispatch(
                cx, sym_root,
                {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "kge://keywords"}},
            )
        self.assertEqual(resp["error"]["code"], -32603)

    def test_v22_reported_bugs_regressions(self):
        # P0: kge_compress_session with Failure: must never write invalid underscore labels like dead_end.
        (self.root / "pay.ts").write_text("export const pay = 1;\n", encoding="utf-8")
        first = self.client.kge_compress_session(
            "sess-1",
            "Decision: Verify raw HMAC in pay.ts:1\n"
            "Failure: Avoid parsing JSON — breaks billing webhook HMAC verification in pay.ts:1\n",
        )
        self.assertGreaterEqual(first["keywords"], 1)
        loaded = self.client.store.load()
        for node in loaded["keywords"].values():
            self.assertTrue(labels.is_valid_label_list(node.get("labels", [])))
            self.assertNotIn("dead_end", node.get("labels", []))
        self.assertTrue(any("dead-end" in node.get("labels", []) for node in loaded["keywords"].values()))
        # Session 2 must read and update memory.yaml cleanly without rc=1 / ValueError.
        second = self.client.kge_compress_session(
            "sess-2",
            "Decision: Keep timingSafeEqual in pay.ts:1\nFailure: Never skip signature check.\n",
        )
        self.assertGreaterEqual(second["keywords"], 1)

        # MCP exposes kge_semantic_status and matches tools.YAML_TOOLS.
        listed = mcp_server.dispatch(None, self.root, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tool_names = {tool["name"] for tool in listed["result"]["tools"]}
        self.assertTrue(set(tools.YAML_TOOLS) <= tool_names)
        status_resp = mcp_server.dispatch(
            None, self.root,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "kge_semantic_status", "arguments": {}}},
        )
        self.assertFalse(status_resp["result"].get("isError"))
        self.assertIn("semantic_backend", status_resp["result"]["structuredContent"])

        # BM25 lexical fallback recovers rare single-word key/alias hits (even with Tier 0 exclude)
        # and multi-word trigram slug matches, while ignoring generic path tokens and meta-labels.
        mem = {
            "keywords": {
                "lib-auth-clerk-ts": {"where": "lib/auth/clerk.ts:1", "ok": "Preview fallback.", "fail": "", "labels": ["dead-end", "decision"]},
                "rls-0026": {"where": "db/0026.sql:1", "ok": "Row security.", "fail": "", "labels": ["security", "dead-end"]},
                "admin-gate": {"where": "lib/admin.ts:1", "ok": "Guard admin routes.", "fail": "", "labels": ["security"]},
                "vendor-marketingskills-playbooks": {"where": "skills/README.md:1", "ok": "Vendored docs.", "fail": "", "labels": ["decision"]},
                "services-bridge-main-py": {"where": "services/bridge/main.py:1", "ok": "Local FastAPI.", "fail": "", "labels": ["api"]},
            },
            "aliases": {"python playwright bridge": "services-bridge-main-py"},
            "sessions": {},
        }
        lexical_multi = yaml.safe_load(recall.recall(mem, "Check admin-gate and Clerk/RLS setup", self.root, 600))["keywords"]
        self.assertTrue({"admin-gate", "lib-auth-clerk-ts", "rls-0026"} <= set(lexical_multi))
        lexical_skills = yaml.safe_load(recall.recall(mem, "marketingskills vendored playbooks", self.root, 240))["keywords"]
        self.assertIn("vendor-marketingskills-playbooks", lexical_skills)
        # Generic path token "main" and meta-label "dead-end" must not trigger noisy matches.
        self.assertEqual(recall.recall(mem, "git rebase onto main syntax", self.root, 240), "{}")
        self.assertEqual(recall.recall(mem, "what is a dead-end decision here", self.root, 240), "{}")
        # Hybrid mode disables noisy single-word alias admission so "Python list comprehension" stays {}.
        hybrid_python = recall.recall(mem, "Python list comprehension example", self.root, 240, semantic_hits=[])
        self.assertEqual(hybrid_python, "{}")

        # semantic_index.build_text strips slug/label/anchor/boilerplate noise for prose entries
        # and falls back to key/where for pointer-only entries.
        prose_text = semantic_index.build_text(
            "supabase-migrations-0026-protect-generated-scan-data-sql",
            {
                "where": "supabase/migrations/0026_protect_generated_scan_data.sql:8",
                "ok": "Enable Postgres RLS on generated_scans.",
                "fail": "Anon reads expose other tenants.",
                "labels": ["dead-end", "migration", "security"],
            },
            aliases=["scan row security"],
        )
        self.assertNotIn("Labels:", prose_text)
        self.assertNotIn("Anchor:", prose_text)
        self.assertNotIn("Decision:", prose_text)
        self.assertNotIn("supabase-migrations-0026", prose_text)
        self.assertIn("Enable Postgres RLS", prose_text)
        self.assertIn("scan row security", prose_text)
        pointer_text = semantic_index.build_text("pdf-font", {"where": "lib/export/pdf-layout.ts:79"})
        self.assertIn("pdf font", pointer_text)
        self.assertIn("lib/export/pdf-layout.ts:79", pointer_text)

    def test_min_cosine_config_env_override_and_validation(self):
        import os

        # Default value when neither config nor env is set.
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KGE_MIN_COSINE", None)
            self.assertEqual(embeddings.configured_min_cosine(self.root), embeddings.DEFAULT_MIN_COSINE)
            self.assertEqual(self.client.kge_semantic_status()["min_cosine"], embeddings.DEFAULT_MIN_COSINE)

            # .kge/config.json semantic.min_cosine override.
            cfg_path = self.root / ".kge" / "config.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(json.dumps({"semantic": {"min_cosine": 0.58}}), encoding="utf-8")
            self.assertEqual(embeddings.configured_min_cosine(self.root), 0.58)
            self.assertEqual(self.client.kge_semantic_status()["min_cosine"], 0.58)

            # KGE_MIN_COSINE env overrides config; explicit arg overrides both.
            with patch.dict(os.environ, {"KGE_MIN_COSINE": "0.71"}):
                self.assertEqual(embeddings.configured_min_cosine(self.root), 0.71)
                self.assertEqual(embeddings.configured_min_cosine(self.root, min_cosine=0.52), 0.52)
                self.assertEqual(self.client.kge_semantic_status()["min_cosine"], 0.71)

                # _semantic_hits forwards resolved min_cosine to semantic_index.search.
                class FakeEmbedder:
                    name = "fake"
                    model_id = "fake-model"

                with closing(db.connect(self.root)) as cx:
                    semantic_index.ensure_table(cx)
                    cx.execute(
                        "INSERT INTO memory_embeddings(source, item_key, model_id, dims, text_hash, vector, updated_at) "
                        "VALUES ('yaml', 'alpha', 'fake-model', 2, 'h', ?, 1.0)",
                        (embeddings.pack_vector([1.0, 0.0]),),
                    )
                    cx.commit()
                    seen = {}

                    def fake_search(*_args, **kwargs):
                        seen["min_cosine"] = kwargs["min_cosine"]
                        return []

                    with (
                        patch.object(embeddings, "get_backend", return_value=FakeEmbedder()),
                        patch.object(semantic_index, "search", side_effect=fake_search),
                    ):
                        self.client._semantic_hits("hello", cx=cx)
                    self.assertEqual(seen["min_cosine"], 0.71)

            # Invalid values are rejected clearly.
            for bad in ("bad", "-0.1", "1.5", "nan", "inf"):
                with patch.dict(os.environ, {"KGE_MIN_COSINE": bad}):
                    with self.assertRaises(ValueError):
                        embeddings.configured_min_cosine(self.root)
            for bad_cfg in (True, -0.2, 1.1, "nope"):
                cfg_path.write_text(json.dumps({"semantic": {"min_cosine": bad_cfg}}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    embeddings.configured_min_cosine(self.root)


if __name__ == "__main__":
    unittest.main()
