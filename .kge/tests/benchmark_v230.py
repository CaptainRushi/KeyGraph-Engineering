#!/usr/bin/env python3
"""Reproducible KGE v2.3.0 persistent memory benchmark (Scenario 1 + search/recall/budget).

Usage:
    python3 .kge/tests/benchmark_v230.py [--sessions 10000] [--json]
"""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time

PACKAGE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE_DIR))

from kge import db, packer, search, sessions, work  # noqa: E402


TOPICS = [
    ("auth-oauth", "OAuth token refresh race and login session expiration", "src/auth/oauth.py"),
    ("payment-webhook", "Stripe charge refund webhook retry storm handling", "src/billing/webhook.py"),
    ("cache-evict", "Redis cache invalidation and stale entry eviction", "src/cache/redis.py"),
    ("db-migrate", "SQLite schema migration WAL checkpoint recovery", "src/db/migrate.py"),
    ("rate-limit", "API rate limiter burst throttle exponential backoff", "src/api/limiter.py"),
    ("search-fts", "Full-text FTS5 ranking bm25 tokenizer escaping", "src/search/fts.py"),
    ("ci-flake", "Flaky integration test timeout isolation fixture", "tests/integration/flaky.py"),
    ("deploy-roll", "Blue green deployment rollback health probe", "ops/deploy.py"),
]


def _percentile(samples_ms, pct):
    if not samples_ms:
        return 0.0
    ordered = sorted(samples_ms)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def run_benchmark(session_count):
    tmpdir = tempfile.TemporaryDirectory(dir=os.environ.get("KGE_TEST_TMPDIR", PACKAGE_DIR.parent))
    try:
        root = Path(tmpdir.name)
        with closing(db.connect(root)) as cx:
            base_ts = time.time() - (session_count * 10)
            # Bulk insert sessions + representative events/checkpoints/revisions in batches.
            t_insert_start = time.perf_counter()
            batch_size = 500
            for start in range(0, session_count, batch_size):
                end = min(session_count, start + batch_size)
                sr_rows = []
                se_rows = []
                for i in range(start, end):
                    topic_kw, topic_goal, topic_file = TOPICS[i % len(TOPICS)]
                    sid = f"bench-{i:05d}"
                    ts = base_ts + i * 10
                    if i == 0:
                        kw_list = ["earliest-sentinel", topic_kw]
                        goal = "Earliest sentinel session for persistent retrieval verification"
                    else:
                        kw_list = [topic_kw]
                        goal = f"{topic_goal} iteration {i}"
                    sr_rows.append((
                        sid, None, "codex" if i % 2 == 0 else "claude-code", "bench-proj",
                        "main", "*", str(root), "completed" if i % 5 else "paused",
                        goal, f"Summary for {sid}", json.dumps([]), "follow up",
                        0 if i % 5 else 1, json.dumps(["bench"]), json.dumps(kw_list),
                        json.dumps([topic_file]), 1, ts, ts, ts if i % 5 else None,
                    ))
                    se_rows.append((
                        f"evt_b_{i:05d}", f"dk_b_{i:05d}", sid, "decision", ts,
                        "codex", "main", "*", "", json.dumps([topic_file]),
                        json.dumps(kw_list), "{}", f"Decision note for {topic_kw} #{i}",
                    ))
                with db.durable_write(cx):
                    cx.executemany(
                        "INSERT INTO session_records("
                        "session_id,parent_session_id,agent,project,branch,scope,worktree,status,"
                        "goal,summary,pending_work,next_action,incomplete_flag,labels,keywords,files,"
                        "event_count,started_at,updated_at,ended_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        sr_rows,
                    )
                    cx.executemany(
                        "INSERT INTO session_events("
                        "event_id,dedup_key,session_id,event_type,timestamp,agent,branch,scope,task,"
                        "related_files,keywords,payload,summary_text) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        se_rows,
                    )
            insert_s = time.perf_counter() - t_insert_start

            # Save a realistic checkpoint + handoff to measure token budget.
            work.save(
                cx, root, "handoff-bench",
                goal="Validate persistent session handoff token ceiling",
                progress=["Indexed 10k sessions", "Verified FTS5"],
                completed=["Bulk seed complete"],
                failed_attempts=["Naive scan exceeded 50ms"],
                pending=["Run final report"],
                next_step="Publish benchmark summary",
                session_id=f"bench-{session_count - 1:05d}",
                agent="claude-code",
            )
            handoff = work.handoff(
                cx, root, "handoff-bench",
                session_id=f"bench-{session_count - 1:05d}",
                previous_agent="claude-code",
                current_agent="codex",
                max_tokens=280,
            )
            handoff_tokens = packer.est_tokens(handoff["handoff_yaml"])

            # Scenario 1: retrieve the earliest session by ID and by exact sentinel keyword.
            t0 = time.perf_counter()
            earliest = sessions.get_session(cx, root, "bench-00000")
            earliest_get_ms = (time.perf_counter() - t0) * 1000.0
            earliest_ok = earliest.get("status") == "found" and earliest["session"]["session_id"] == "bench-00000"

            # Warm-up search queries.
            for _ in range(3):
                search.search_sessions(cx, "payment-webhook", limit=5)

            query_specs = [
                ("exact_keyword", "earliest-sentinel", lambda ids: "bench-00000" in ids),
                ("topic_keyword", "payment-webhook", lambda ids: bool(ids)),
                ("file_match", "src/auth/oauth.py", lambda ids: bool(ids)),
                ("unfamiliar_refund", "payment refund", lambda ids: bool(ids)),
                ("unfamiliar_login", "login expiration", lambda ids: bool(ids)),
                ("fts_phrase", "schema migration checkpoint", lambda ids: bool(ids)),
            ]
            latencies_ms = []
            recall_hits = 0
            recall_total = 0
            for _round in range(5):
                for _label, q, check in query_specs:
                    ts0 = time.perf_counter()
                    res = search.search_sessions(cx, q, limit=5)
                    latencies_ms.append((time.perf_counter() - ts0) * 1000.0)
                    ids = [r["session_id"] for r in res["results"]]
                    recall_total += 1
                    if check(ids):
                        recall_hits += 1

            # Hard-negative queries that should return zero hits.
            hard_negatives = [
                "zxqvbnm-nonexistent-qqqq",
                "quantum-potato-capacitor-purple",
                "blorp-wibble-fnord-zephyr",
                "hyperbolic-banjo-widget-fjord",
            ]
            fp_hits = 0
            for q in hard_negatives:
                res = search.search_sessions(cx, q, limit=5)
                if res["results"]:
                    fp_hits += 1

            cx.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db_bytes = (root / ".kge" / "memory.sqlite").stat().st_size
            integrity = cx.execute("PRAGMA integrity_check").fetchone()[0]

        return {
            "sessions": session_count,
            "insert_seconds": round(insert_s, 3),
            "insert_sessions_per_sec": round(session_count / max(insert_s, 1e-6), 1),
            "earliest_session_retrieved": earliest_ok,
            "earliest_get_ms": round(earliest_get_ms, 3),
            "search_p50_ms": _percentile(latencies_ms, 50),
            "search_p95_ms": _percentile(latencies_ms, 95),
            "search_mean_ms": round(statistics.mean(latencies_ms), 3),
            "top5_recall": round(recall_hits / max(recall_total, 1), 4),
            "hard_negative_fpr": round(fp_hits / max(len(hard_negatives), 1), 4),
            "handoff_tokens": handoff_tokens,
            "db_bytes": db_bytes,
            "db_mb": round(db_bytes / (1024 * 1024), 2),
            "integrity": integrity,
        }
    finally:
        tmpdir.cleanup()


def main():
    parser = argparse.ArgumentParser(description="KGE v2.3.0 persistent session memory benchmark")
    parser.add_argument("--sessions", type=int, default=10000, help="Number of sessions to insert (default: 10000)")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    result = run_benchmark(args.sessions)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"KGE v2.3.0 Benchmark ({result['sessions']} sessions)")
        print(f"  Insert throughput : {result['insert_sessions_per_sec']} sessions/s ({result['insert_seconds']}s)")
        print(f"  Earliest session  : {'OK' if result['earliest_session_retrieved'] else 'FAIL'} ({result['earliest_get_ms']} ms)")
        print(f"  Search latency    : p50={result['search_p50_ms']} ms, p95={result['search_p95_ms']} ms, mean={result['search_mean_ms']} ms")
        print(f"  Top-5 recall      : {result['top5_recall'] * 100:.1f}%")
        print(f"  Hard-neg FPR      : {result['hard_negative_fpr'] * 100:.1f}%")
        print(f"  Handoff tokens    : {result['handoff_tokens']} (target <= 280)")
        print(f"  SQLite DB size    : {result['db_mb']} MB ({result['db_bytes']} bytes)")
        print(f"  Integrity check   : {result['integrity']}")


if __name__ == "__main__":
    main()
