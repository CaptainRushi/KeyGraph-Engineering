"""Compare the upgrade with v1 on temporary worktrees and databases.

Run python3 .kge/tests/benchmark_kge.py from any directory.
"""

import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE))

from kge import cli, compiler, daemon, db, graph, mcp_server, packer, verifier

NOTE = "Preserve the reconciled currency amount before synchronizing payment rows. " * 2
FAIL = "Rounding in the payment callback created duplicated fee records."
TRACE = ('Traceback (most recent call last):\n'
         '  File "/opt/work/project/payment.py", line 31, in reconcile_total\n'
         'ValueError: quantum did not match\n')
PROMPTS = ("invoice pennies drift", "session cookie carousel", "quote subtotal jumps", "account balance flicker")


def database(root, version):
    if version == 2:
        return db.connect(root)
    path = root / ".kge" / "memory.sqlite"
    path.parent.mkdir(parents=True)
    cx = sqlite3.connect(path, isolation_level=None)
    cx.execute("PRAGMA journal_mode=WAL")
    cx.executescript(db.SCHEMA)
    cx.execute("PRAGMA user_version=1")
    return cx


def fixture_nodes(cx, count, version):
    with db.write(cx):
        for n in range(count):
            slug = f"billing:refresh_token-{n:03}"
            location = f"src/payments/pay_{n:03}.py:102"
            if version == 1:
                cx.execute("INSERT INTO nodes VALUES (?,?,1,?,?,?,?,?,?,?,?)",
                           (slug, None, 0.92, location, "42ab9d31", NOTE, FAIL, "", 0, 1))
            else:
                db.upsert_node(cx, slug, where_ref=location, git_hash="42ab9d31", score=0.92,
                               ok_note=NOTE, fail_note=FAIL)
            if version == 1:
                cx.execute("INSERT INTO aliases(phrase,kind,target) VALUES (?,'kw',?)",
                           (f"reconcile invoice item {n:03}", "#" + slug))
            else:
                db.learn_alias(cx, f"reconcile invoice item {n:03}", "kw", slug)
            if n:
                db.link(cx, f"billing:refresh_token-{n - 1:03}", slug, "depends_on", 0.72)
        for n in range(5):
            if version == 1:
                cx.execute("INSERT INTO sessions VALUES (?,?,?,1,?)",
                           (str(n), "", "Recorded a reconciled invoice.", n))
            else:
                verifier.save_session(cx, str(n), (), "Recorded a reconciled invoice.")


def storage(root):
    print("SQLite bytes after WAL checkpoint (same nodes, aliases, edges and summaries)")
    for count in (60, 200, 500):
        sizes = []
        for version in (1, 2):
            folder = root / f"db-{count}-{version}"
            with closing(database(folder, version)) as cx:
                fixture_nodes(cx, count, version)
                if version == 2:
                    db.archive_notes(cx, 10)
                cx.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                sizes.append((folder / ".kge" / "memory.sqlite").stat().st_size)
        print(f"  {count} nodes: {sizes[0]:,} before, {sizes[1]:,} after")


def legacy_estimate(text):
    return math.ceil(len(text) / 3.6)


def legacy_packet(anchors, nodes):
    lines = ["[OUT] @keep_tests", "[TASK] " + " ".join(f"#{node.slug}" for node in nodes[:4])]
    index = "[KGE-INDEX]"
    for row in anchors:
        value = index + f' #{row["slug"]}:{row["score"]:.2f}'
        if legacy_estimate(value) <= 120:
            index = value
    lines += [index, "[MEM]"]
    for node in nodes[:6]:
        starter = f"#{node.slug}({node.score:.2f}|{node.where_ref}|h:{node.git_hash})"
        full = f"{starter} ok:{node.ok_note} | fail:{node.fail_note} | link:depends_on>#{nodes[1].slug}"
        for entry in (full, starter):
            if legacy_estimate("\n".join([*lines, entry])) <= 280:
                lines.append(entry)
                break
    return "\n".join(lines)


def tokens(root):
    with closing(db.connect(root / "token-fixture")) as cx:
        fixture_nodes(cx, 24, 2)
        db.rebalance(cx)
        rows = db.anchors(cx)
        nodes = []
        for row in rows[:12]:
            memory = graph.expand(cx, root, row["slug"])
            nodes.append(memory._replace(score=0.92, stale=False, status="FRESH"))
        old = legacy_packet(rows, nodes)
        upgraded = packer.pack(rows, [node.slug for node in nodes[:4]], ("@keep_tests",), nodes)
        encoding = None
        try:
            import tiktoken
            encoding = tiktoken.get_encoding("cl100k_base")
        except (ImportError, OSError, ValueError):
            pass
        for label, packet in (("Before", old), ("After", upgraded)):
            real = str(len(encoding.encode(packet))) if encoding else "unavailable"
            print(f"{label} dense packet: legacy length estimate={legacy_estimate(packet)}, "
                  f"weighted estimate={packer.est_tokens(packet)}, real cl100k_base={real}")
            print("  Character classes:", json.dumps(packer.character_classes(packet), sort_keys=True))


def features(root):
    folder = root / "features"
    with closing(db.connect(folder)) as cx:
        for kind in ("invariant", "file_log"):
            db.upsert_node(cx, kind, kind=kind, score=1.0)
        expiry = 0
        for turn in range(1, 36):
            verifier.decay(cx, ())
            if not expiry and not cx.execute("SELECT 1 FROM nodes WHERE slug='file_log'").fetchone():
                expiry = turn
        score = cx.execute("SELECT score FROM nodes WHERE slug='invariant'").fetchone()[0]
        print(f"Idle retention: v1 score 1.0 expired at turn "
              f"{next(n for n in range(1,40) if math.exp(-0.04*n)<0.40)}, "
              f"v2 invariant score {score:.2f} after 35 turns, file_log expired at turn {expiry}")

        path = folder / "payment.py"
        lines = [f"line {index}" for index in range(1000)]
        path.write_text("\n".join(lines) + "\n")
        mcp_server.call_tool(cx, folder, "kge_pin", {"slug": "billing", "where_ref": "payment.py:12"})
        before_hash = graph.blob_hash(folder, "payment.py")
        lines[900] = "edit far from the anchor"
        path.write_text("\n".join(lines) + "\n")
        before = "STALE" if graph.blob_hash(folder, "payment.py") != before_hash else "FRESH"
        fresh = graph.expand(cx, folder, "billing").status
        path.write_text("added header\n" * 20 + "\n".join(lines) + "\n")
        shifted = graph.expand(cx, folder, "billing")
        lines[11] = "changed actual anchor"
        path.write_text("added header\n" * 20 + "\n".join(lines) + "\n")
        stale = graph.expand(cx, folder, "billing").status
        print(f"File edits: v1 distant edit {before}; v2 distant edit {fresh}, relocation "
              f"{shifted.status} at {shifted.where_ref}, changed anchor {stale}")

        state = {"edits": {"payment.py": "Update File"}}
        slug, _ = verifier.remember_failure(cx, folder, state, TRACE, "tests", 1)
        paste = TRACE.replace("/opt/work/project", "/elsewhere").replace("31", "777").replace(
            "quantum did not match", "unrelated diagnostic prose")
        found = compiler.compile_prompt(cx, paste).keywords
        print(f"Stack without overlapping diagnostic prose: v1 0/1, v2 {int(slug in found)}/1")
        for turn in (1, 2):
            for index, prompt in enumerate(PROMPTS):
                slug = f"semantic-{index}"
                if turn == 1:
                    db.upsert_node(cx, slug)
                db.observe_shadows(cx, slug, compiler.shadow_phrases(prompt), str(turn))
        hits = sum(f"semantic-{index}" in compiler.compile_prompt(cx, phrase).keywords
                   for index, phrase in enumerate(PROMPTS))
        print(f"Unaliased semantic prompts after two confirmations: before 0/{len(PROMPTS)}, after {hits}/{len(PROMPTS)}")


def summarize(name, samples):
    ordered = sorted(samples)
    print(f"  {name}: median {statistics.median(ordered):.2f} ms, "
          f"p95 {ordered[math.ceil(len(ordered)*0.95)-1]:.2f} ms ({len(samples)} samples)")


def latency(root, count):
    folder = root / "hook-fixture"
    shutil.copytree(PACKAGE / "kge", folder / ".kge" / "kge", ignore=shutil.ignore_patterns("__pycache__"))
    with closing(db.connect(folder)) as cx:
        db.upsert_node(cx, "latency", score=0.96, ok_note="Check invoice totals.")
        db.rebalance(cx)
    path = folder / ".kge" / "kge" / "cli.py"
    command = [sys.executable, "-S", str(path)]
    payload = {"session_id": "benchmark", "prompt": "#latency"}

    def spawned():
        timings = []
        for index in range(count):
            event = {**payload, "turn_id": str(index)}
            start = time.perf_counter()
            response = subprocess.run([*command, "hook-pre-prompt"], input=json.dumps(event), text=True,
                                      capture_output=True, check=True, timeout=5)
            timings.append((time.perf_counter() - start) * 1000)
            assert "[KGE-INDEX]" in response.stdout
        return timings

    print("Prompt-hook latency")
    summarize("direct CLI", spawned())
    if not hasattr(daemon.socket, "AF_UNIX"):
        print("  Unix-domain sockets unavailable")
        return
    server = subprocess.Popen([*command, "daemon"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 4
        while (client := daemon.connect(folder)) is None:
            if time.monotonic() >= deadline or server.poll() is not None:
                raise RuntimeError("Unable to start KGE daemon")
            time.sleep(0.005)
        client.close()
        summarize("CLI forwarding to daemon (includes interpreter startup)", spawned())
        timings = []
        for index in range(count):
            event = {**payload, "turn_id": f"socket-{index}"}
            wire = json.dumps(["hook-pre-prompt", 280, None, event]).encode()
            start = time.perf_counter()
            client = daemon.connect(folder)
            assert client is not None
            response = daemon.request(client, wire)
            timings.append((time.perf_counter() - start) * 1000)
            assert "result" in response
        summarize("resident client to Unix socket", timings)
        try:
            profile = (Path("/proc") / str(server.pid) / "smaps_rollup").read_text()
        except OSError:
            print("  Daemon RSS/private memory unavailable on this platform")
        else:
            measures = {line.split(":")[0]: int(line.split()[1]) for line in profile.splitlines()
                        if line.startswith(("Rss:", "Private_Clean:", "Private_Dirty:"))}
            private = measures["Private_Clean"] + measures["Private_Dirty"]
            print(f"  Daemon resident memory: {measures['Rss']/1024:.2f} MiB RSS, {private/1024:.2f} MiB private")
    finally:
        if server.poll() is None:
            server.terminate()
        _, error = server.communicate(timeout=5)
        if server.returncode != 0 and error:
            print(error, file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=25)
    args = parser.parse_args()
    if not 2 <= args.samples <= 100:
        parser.error("--samples must be between 2 and 100")
    with tempfile.TemporaryDirectory(dir=PACKAGE.parent) as directory:
        root = Path(directory)
        tokens(root)
        features(root)
        storage(root)
        latency(root, args.samples)


if __name__ == "__main__":
    main()
