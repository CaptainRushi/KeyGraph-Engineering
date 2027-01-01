"""Run KGE's verification gate against this checkout and any local agent sessions."""

from contextlib import contextmanager
import json
from math import ceil
import multiprocessing
import os
from pathlib import Path
import re
import shutil
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
import traceback
import unittest
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kge import distiller, recall, tools, yaml_store

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / ".kge/kge/cli.py"
MCP = ROOT / ".kge/kge/mcp_server.py"
FORMAT = "--format=commit %H%nDate: %aI%nSubject: %s"


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True).stdout


@contextmanager
def worktree(directory):
    path = directory / "tree"
    # The shared index outlives worktree removal. Keep fixtures out of developer memory.
    primary = directory / "primary"
    git("clone", "-q", "--no-checkout", "--local", str(ROOT), str(primary))
    git("-C", str(primary), "worktree", "add", "--detach", str(path), "HEAD")
    try:
        yield path
    finally:
        git("-C", str(primary), "worktree", "remove", "--force", str(path))


def local_transcripts():
    codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    candidates = []
    for directory in (codex / "sessions", claude / "projects"):
        for path in directory.rglob("*.jsonl"):
            if path.is_file() and not path.is_symlink():
                info = path.stat()
                if info.st_size:
                    candidates.append((info.st_mtime_ns, info.st_size, path))
    newest = sorted(candidates, reverse=True)[:20]
    return [path for _, _, path in sorted(newest, key=lambda info: info[1], reverse=True)[:2]]


def write_patch(directory, changes, barrier):
    barrier.wait(timeout=15)
    yaml_store.save(directory, changes)


def p95(samples):
    return sorted(samples)[ceil(0.95 * len(samples)) - 1]


def _wire(script, arguments, text, root):
    completed = subprocess.run([sys.executable, str(script), *arguments, "--root", str(root)],
                               input=text, text=True, capture_output=True, timeout=15, check=True)
    return completed.stdout


def _hook_wire(event, root):
    completed = subprocess.run(
        [sys.executable, str(CLI), "hook-yaml", event["hook_event_name"], "--root", str(root)],
        cwd=ROOT / ".kge", input=json.dumps(event), text=True,
        capture_output=True, timeout=15, check=True,
    )
    return json.loads(completed.stdout)


class RealWorld(unittest.TestCase):
    def audit(self, title, sources, memory_file, sample, *, allow_empty=False):
        raw_bytes = sum(len(source) for source in sources)
        raw_tokens = sum(recall.estimated_tokens(source.decode("utf-8", errors="replace")) for source in sources)
        memory_bytes = memory_file.read_bytes()
        memory = memory_bytes.decode()
        self.assertFalse(distiller.PRIVATE_MARKER.search(memory))
        self.assertFalse(distiller.PRIVATE_FIELD.search(memory))
        self.assertFalse(re.search(r"(?im)(?:tool stdout:|raw stdout:|Traceback \(most recent call last\):)",
                                   memory))
        if not allow_empty:
            self.assertTrue(yaml.safe_load(memory)["keywords"])
        self.assertTrue(raw_bytes and raw_tokens)
        memory_tokens = recall.estimated_tokens(memory)
        sample_tokens = recall.estimated_tokens(sample)
        byte_reduction = 100 * (1 - len(memory_bytes) / raw_bytes)
        token_reduction = 100 * (1 - memory_tokens / raw_tokens)
        self.assertGreaterEqual(byte_reduction, 85)
        self.assertGreaterEqual(token_reduction, 85)
        self.assertLessEqual(sample_tokens, recall.DEFAULT_BUDGET)
        print(f"{title} | Raw {raw_bytes} B / {raw_tokens} est. tokens | "
              f"memory.yaml {len(memory_bytes)} B / {memory_tokens} est. tokens | "
              f"recall slice {len(sample.encode())} B / {sample_tokens} est. tokens | "
              f"reduction {byte_reduction:.2f}% bytes / {token_reduction:.2f}% est. tokens",
              flush=True)

    def test_real_world(self):
        hashes = git("rev-list", "--max-count=20", "HEAD").decode().splitlines()
        self.assertTrue(hashes, "The repository needs real Git history")
        with TemporaryDirectory(prefix="kge-real-", dir=ROOT / ".kge") as temporary:
            directory = Path(temporary)
            with worktree(directory) as root:
                client = tools.Tools(root)
                queries, sources = self.ingest_git(hashes, client)
                sample, hits = self.benchmark(client, queries)
                load_samples = []
                for _ in range(20):
                    start = perf_counter()
                    parsed = yaml_store.load(client.store.directory)
                    load_samples.append((perf_counter() - start) * 1000)
                self.assertTrue(parsed["keywords"])
                print(f"Cold YAML load ({len(load_samples)} calls) | p50 {median(load_samples):.3f} ms | "
                      f"p95 {p95(load_samples):.3f} ms", flush=True)
                self.assertLess(p95(load_samples), 5)
                self.audit(f"Git history ({len(hashes)} commits, {hashes[0][:8]} HEAD)", sources,
                           client.store.path, sample)
                self.assertGreaterEqual(hits, 8)
                self.ingest_transcripts(directory)
                self.staleness_and_escaping(client, queries, sample)
                self.concurrency(client)
                self.smoke(client, queries[0][0])
                print("Verified | 5 parallel writers with no data loss | tracked-file staleness | "
                      "YAML escaping | zero thinking/tool-output markers | Codex hook and stdio MCP smoke",
                      flush=True)

    def ingest_git(self, hashes, client):
        sources = []
        subjects = []
        symbols = {}
        for commit in reversed(hashes):
            source = git("show", "--no-color", "--no-ext-diff", "--diff-merges=first-parent",
                         FORMAT, "--patch", commit)
            sources.append(source)
            paths = git("diff-tree", "--root", "-m", "--first-parent", "--no-commit-id",
                        "--name-only", "-r", "-z", commit).decode().strip("\0").split("\0")
            targets = {path for path in paths if (client.root / path).is_file()}
            subject = git("show", "-s", "--format=%s", commit).decode().strip()
            if targets:
                subjects.append((subject, targets))
                for path in targets:
                    symbols[path] = Path(path).name
            client.kge_compress_session("git-" + commit[:12], source.decode("utf-8", errors="replace"))
        queries = list(reversed(subjects))[:10]
        for path, symbol in sorted(symbols.items()):
            if len(queries) == 10:
                break
            if list(symbols.values()).count(symbol) == 1:
                queries.append((f"Show prior changes to {symbol}", {path}))
        self.assertEqual(len(queries), 10, "Need ten queries from actual commits or changed files")
        return queries, sources

    def benchmark(self, client, queries):
        client.store.load()
        self.assertEqual(client.project_sessions.skipped, 0)  # Complete cold worktree discovery.
        original_open = Path.open
        hashed = set()
        allowed_files = {client.root / node["where"].split(":", 1)[0]
                         for node in client.store.load()["keywords"].values() if node["where"]}
        allowed_files = {path.resolve() for path in allowed_files}

        def record_open(path, *args, **kwargs):
            resolved = path.resolve()
            self.assertIn(resolved, allowed_files, "Unexpected file read during warm recall")
            self.assertNotEqual(resolved.suffix, ".jsonl")
            hashed.add(resolved)
            return original_open(path, *args, **kwargs)

        recalls, gets = [], []
        hits = 0
        sample = None
        with (patch.object(Path, "open", record_open),
              patch.object(os, "scandir", side_effect=AssertionError("Directory scan during recall")),
              patch.object(os, "listdir", side_effect=AssertionError("Directory scan during recall")),
              patch.object(subprocess, "Popen", side_effect=AssertionError("Subprocess during recall"))):
            for prompt, targets in queries:
                for attempt in range(10):
                    hashed.clear()
                    start = perf_counter()
                    result = client.kge_recall(prompt)
                    recalls.append((perf_counter() - start) * 1000)
                    self.assertLessEqual(len(hashed), 5)
                    if attempt == 0:
                        nodes = yaml.safe_load(result).get("keywords", {})
                        top = list(nodes.items())[:3]
                        hits += any(node.get("where", "").split(":", 1)[0] in targets for _, node in top)
                        key = next(iter(nodes), None)
                        sample = sample or result
                    if key:
                        start = perf_counter()
                        entry = client.kge_get(key)
                        gets.append((perf_counter() - start) * 1000)
                        self.assertEqual(entry["keyword"], key)

        self.assertTrue(gets)
        print(f"Warm recall ({len(recalls)} calls) | p50 {median(recalls):.3f} ms | p95 {p95(recalls):.3f} ms",
              flush=True)
        print(f"Warm get ({len(gets)} calls) | p50 {median(gets):.3f} ms | p95 {p95(gets):.3f} ms", flush=True)
        print(f"Top-3 file recall {hits}/{len(queries)} ({100 * hits / len(queries):.0f}%) | "
              "0 raw transcript reads | 0 directory scans | 0 subprocesses", flush=True)
        self.assertLess(p95(recalls), 15)
        self.assertLess(p95(gets), 2)
        return sample, hits

    def ingest_transcripts(self, directory):
        transcripts = local_transcripts()
        if not transcripts:
            print("Local Codex/Claude JSONL | 0 available", flush=True)
            return
        # A second worktree isolates transcript metrics from the Git benchmark.
        transcript_dir = directory / "transcripts"
        transcript_dir.mkdir()
        with worktree(transcript_dir) as root:
            for index, source in enumerate(transcripts, 1):
                copied = transcript_dir / f"source-{index}.jsonl"
                shutil.copyfile(source, copied)
                copied.chmod(0o400)
                copy_client = tools.Tools(root)
                copy_client.store = yaml_store.Store(root / ".kge" / f"transcript-{index}")
                copy_client.kge_compress_session(f"transcript-{index}", copied)
                node = next(iter(copy_client.store.load()["keywords"]), "")
                if not copy_client.store.path.exists():
                    copy_client.store.path.write_text(yaml_store.dump(yaml_store.empty_memory()), encoding="utf-8")
                provider = "Claude" if "projects" in source.parts else "Codex"
                self.audit(f"{provider} JSONL #{index}", [copied.read_bytes()], copy_client.store.path,
                           copy_client.kge_recall(node), allow_empty=True)

    def staleness_and_escaping(self, client, queries, sample):
        keyword, entry = next(iter(yaml.safe_load(sample)["keywords"].items()))
        where = entry["where"]
        target = client.root / where.split(":", 1)[0]
        lines = target.read_bytes().splitlines(keepends=True)
        number = int(where.rsplit(":", 1)[-1])
        if number <= len(lines):
            lines[number - 1] = b"Changed anchor for the test\n"
        else:
            lines.append(b"Changed out-of-range anchor fixture\n")
        target.write_bytes(b"".join(lines))
        result = yaml.safe_load(client.kge_recall(keyword))
        self.assertTrue(result["keywords"][keyword]["stale"])
        try:
            target.with_name(target.name + """ : # " ' \\ .missing""").read_bytes()
        except FileNotFoundError as diagnostic:
            error = str(diagnostic)
            stack = traceback.format_exc().replace(str(client.root) + "/", "")
        else:
            self.fail("Expected a real missing-file diagnostic")
        for special in (":", "#", '"', "'", "\\"):
            self.assertIn(special, error)
        failure = error.replace(str(client.root) + "/", "")
        self.assertLessEqual(len(failure), 120)
        client.kge_compress_session(
            "real-diagnostic", f"Decision: Record file diagnostics at {where}\nFailure: {failure}\n{stack}"
        )
        saved = yaml.safe_load(client.store.path.read_text(encoding="utf-8"))
        self.assertIn(failure, [node["fail"] for node in saved["keywords"].values()])
        self.assertNotIn("Traceback", client.store.path.read_text(encoding="utf-8"))
        for budget in (1, 20, 80, 240):
            self.assertLessEqual(recall.estimated_tokens(client.kge_recall(queries[0][0], budget)), budget)

    def concurrency(self, client):
        before = client.store.load()
        examples = list(before["keywords"].values())[:5]
        self.assertEqual(len(examples), 5)
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(len(examples))
        changes = [{"keywords": {f"parallel-{index}": node}} for index, node in enumerate(examples)]
        processes = [ctx.Process(target=write_patch, args=(client.store.directory, change, barrier))
                     for change in changes]
        try:
            for process in processes:
                process.start()
            for process in processes:
                process.join(timeout=20)
                self.assertEqual(process.exitcode, 0)
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join()
        loaded = yaml.safe_load(client.store.path.read_text(encoding="utf-8"))
        self.assertEqual(loaded["keywords"], before["keywords"] | {
            key: node for change in changes for key, node in change["keywords"].items()
        })
        self.assertEqual(loaded["sessions"], before["sessions"])
        self.assertEqual(loaded["aliases"], before["aliases"])

    def smoke(self, client, prompt):
        root = client.root
        event = {"session_id": "real-world-hook", "cwd": str(root)}
        start = {**event, "hook_event_name": "SessionStart", "source": "startup"}
        self.assertEqual(_hook_wire(start, root), {})
        submit = {**event, "hook_event_name": "UserPromptSubmit", "prompt": prompt}
        hook = _hook_wire(submit, root)
        context = hook["hookSpecificOutput"]
        self.assertEqual(context["hookEventName"], "UserPromptSubmit")
        self.assertEqual(context["additionalContext"], client.kge_recall(prompt))
        self.assertEqual(_wire(CLI, ["kge_recall", prompt], "", root).strip(),
                         context["additionalContext"].strip())
        key = next(iter(yaml.safe_load(context["additionalContext"])["keywords"]))
        where = client.kge_get(key)["where"]
        stop = {**event, "hook_event_name": "Stop", "stop_hook_active": False,
                "last_assistant_message": f"Verified history recall at {where}."}
        self.assertEqual(_hook_wire(stop, root), {})
        self.assertIn("real-world-hook", client.store.load()["sessions"])

        requests = [
            ("initialize", {"protocolVersion": "2025-06-18"}),
            ("tools/list", {}),
            ("tools/call", {"name": "kge_recall", "arguments": {"prompt": prompt}}),
            ("tools/call", {"name": "kge_get", "arguments": {"keyword": key}}),
            ("tools/call", {"name": "kge_alias", "arguments": {"keyword": key, "phrase": "real history smoke"}}),
            ("tools/call", {"name": "kge_link", "arguments": {"src": key, "dst": "parallel-0", "rel": "fixes"}}),
            ("tools/call", {"name": "kge_compress_session", "arguments": {
                "session_id": "mcp-smoke", "source_path_or_text": f"Decision: Verified MCP read at {where}"}}),
        ]
        wire = "".join(json.dumps({"jsonrpc": "2.0", "id": index, "method": method, "params": params}) + "\n"
                       for index, (method, params) in enumerate(requests))
        replies = [json.loads(line) for line in _wire(MCP, [], wire, root).splitlines()]
        self.assertEqual(len(replies), len(requests))
        for index, response in enumerate(replies):
            self.assertEqual(response["id"], index)
            self.assertNotIn("error", response)
            self.assertFalse(response["result"].get("isError"))
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertTrue(set(tools.YAML_TOOLS) <= {tool["name"] for tool in replies[1]["result"]["tools"]})
        self.assertTrue(yaml.safe_load(replies[2]["result"]["content"][0]["text"])["keywords"])
        self.assertEqual(replies[3]["result"]["structuredContent"]["keyword"], key)
        self.assertEqual(client.store.load()["aliases"]["real history smoke"], key)
        self.assertIn("parallel-0", client.kge_get(key)["links"]["fixes"])
        self.assertIn("mcp-smoke", client.store.load()["sessions"])

    def test_transcript_filters_and_graph_archive(self):
        with TemporaryDirectory(prefix="kge-fixture-", dir=ROOT / ".kge") as temporary:
            root = Path(temporary)
            shutil.copyfile(ROOT / "README.md", root / "README.md")
            client = tools.Tools(root)
            codex = [
                {"type": "response_item", "payload": {"type": "reasoning", "summary": ["PRIVATE_TEST_MARKER"]}},
                {"type": "response_item", "payload": {"type": "function_call_output",
                                                     "output": "Decision: RAW_TEST_MARKER"}},
                {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                    "phase": "final_answer", "content": [{"type": "output_text", "text":
                    "<thought>PRIVATE_TEST_MARKER</thought>\nDecision: Reviewed README.md:1"}]}},
            ]
            claude = [
                {"type": "assistant", "message": {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "PRIVATE_TEST_MARKER"},
                    {"type": "redacted_thinking", "data": "PRIVATE_TEST_MARKER"},
                    {"type": "text", "text": "Failure: Review needed a second pass at README.md:1"}]}},
                {"type": "user", "message": {"role": "user", "content": [
                    {"type": "tool_result", "content": "Decision: RAW_TEST_MARKER"}]}},
            ]
            for session, records in (("codex", codex), ("claude", claude)):
                client.kge_compress_session(session, "\n".join(map(json.dumps, records)))
            client.kge_compress_session("plain", "Out: @only_files:example/**\nRaw stdout:\n"
                                        "Decision: RAW_TEST_MARKER\nFinal: Verified the capture at README.md:1")
            result = client.kge_get("readme-md")
            self.assertEqual(set(result["sessions"]), {"codex", "claude", "plain"})
            self.assertEqual(result["out"], ["@only_files:example/**"])
            self.assertEqual(result["fail"], "Review needed a second pass at README.md:1")
            client.kge_alias("project documentation", "readme-md")
            self.assertIn("readme-md", yaml.safe_load(client.kge_recall("project documentation"))["keywords"])
            self.assertNotRegex(client.store.path.read_text(encoding="utf-8"), r"(PRIVATE|RAW)_TEST_MARKER")

            cold_node = {"score": 0.25, "sessions": ["archived-session"]}
            client.store.save({
                "keywords": {"intermediate": {"score": 0.9}, "destination": {"score": 0.9},
                             **{f"cold-{index}": {"score": 0.25} for index in range(400)},
                             "cold-0": cold_node},
                "sessions": {"archived-session": {"kws": ["cold-0"], "delta": "Archive round-trip"}},
                "aliases": {"archived keyword": "cold-0"},
            })
            client.kge_link("readme-md", "intermediate", "causes")
            client.kge_link("intermediate", "destination", "fixes")
            client.kge_link("destination", "readme-md", "part_of")
            client.kge_link("intermediate", "cold-0", "depends_on")
            self.assertEqual(len(client.store.load()["keywords"]), 3)
            self.assertEqual(len(client.store.load(archive=True)["keywords"]), 400)
            self.assertEqual(client.kge_get("archived keyword")["sessions"],
                             {"archived-session": "Archive round-trip"})
            self.assertEqual(list(yaml.safe_load(client.kge_recall("readme-md"))["keywords"]),
                             ["readme-md", "intermediate", "destination", "cold-0"])
            archived = yaml.safe_load(client.kge_recall("archived keyword"))
            self.assertIn("cold-0", archived["keywords"])
        print("Supplemental filters | 0 reasoning/tool-output fixture markers | "
              "400 cold keywords recovered | two-hop cyclic graph bounded", flush=True)


if __name__ == "__main__":
    unittest.main()
