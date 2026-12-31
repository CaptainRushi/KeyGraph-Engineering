# KeyGraph Engineering (KGE) — v2.3.0: Persistent Session Memory

KGE recalls repository decisions, failed approaches, output rules, file anchors, and durable session history from local memory. It also queries source relationships from a local Graphify export. The same CLI and stdio MCP tools work across Codex, Claude Code, Gemini CLI, Antigravity, Cursor, VS Code, and other MCP-capable agents.

## Architecture & Memory Layers

```mermaid
flowchart TD
    Agents["Coding Agents (Codex, Claude Code, Gemini, Antigravity)"] --> Hooks["Lifecycle Hooks (python3 -S / daemon)"]
    Agents --> MCP["stdio MCP Server (kge-mcp / mcp_server.py)"]
    Agents --> CLI["CLI (kge / .kge/kge/cli.py)"]

    Hooks --> Capture["capture.py (Scrubbing, Dedup, Recovery)"]
    MCP --> Recall["recall.py / work.py / search.py"]
    CLI --> Recall
    CLI --> Backup["backup.py (Daily Snapshots, Restore, Doctor)"]
    MCP --> Sessions["sessions.py / db.py"]
    CLI --> Sessions
    Capture --> DB["SQLite Schema v7 (.kge/memory.sqlite, WAL)"]
    Sessions --> DB
    Recall --> DB
    Recall --> YAML["YAML Store (.kge/memory.yaml & archive.yaml)"]
    Backup --> DB
    Backup --> YAML
    Backup --> Snapshots[".kge/backups/ (0o700 / 0o600, .kge archives)"]
```

| Layer | Backing Store | Purpose | Retention & Limits |
| --- | --- | --- | --- |
| **Working memory** | `.kge/memory.sqlite` cache tables (`sessions`, `session_cache`, `work_checkpoints`, `check_receipts`) | Fast hook startup, active task checkpoints, current verification receipts | 50-row `sessions` cache; `<= 280` token recall and handoff budget |
| **Long-term memory** | `.kge/memory.yaml`, `.kge/archive.yaml`, SQLite `nodes`/`edges`/`aliases`/`graphify_*` | Curated decisions, dead ends, aliases, output directives, code graph | 400 hot YAML keywords (`COLD_SCORE=0.30`), 4000 cold archive; evicted/changed entries logged to `memory_revisions` |
| **Session history** | `.kge/memory.sqlite` schema v7 (`session_records`, `session_events`, `checkpoint_revisions`, `verification_history`, `memory_revisions` + FTS5) | Permanent, searchable, cross-agent timeline and audit trail | No 50-session eviction; durable `WAL` + `synchronous=FULL` commits |

## Setup & Installation

### Checkout-local (recommended for hooks)

The checked-in `.codex/hooks.json` runs out of the box with Python 3.10+ and Git. `SessionStart` and `PostToolUse` execute with `python3 -S` (stdlib-only, no PyYAML required) so durable SQLite history, checkpoints, and contract checks remain fast and dependency-free. Install PyYAML to enable YAML session-note capture and combined recall:

```sh
python3 -m pip install -r .kge/requirements.txt
```

Start Codex from the checkout and trust the project. Review the four hook commands in `/hooks` and confirm the `kge` server in `/mcp`.

### Python package (`2.3.0`)

`pyproject.toml` packages `.kge/kge/` as `keyword-engineering` `2.3.0` without moving `.kge/kge/` or breaking `.codex/hooks.json`:

```sh
python3 -m pip install .
kge doctor --root /path/to/repo
kge-mcp --root /path/to/repo
```

> **Note:** When running the installed `kge` or `kge-mcp` entry point from outside a checkout, pass `--root /path/to/repo`. Running `python3 .kge/kge/cli.py` directly inside a checkout detects the repository root automatically.

### Docker (`2.3.0`)

Build and run the minimal non-root container (`python:3.12-slim` with `git` and `PyYAML>=6.0,<7`):

```sh
docker build -t kge:2.3.0 .
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/workspace" kge:2.3.0 doctor --root /workspace
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/workspace" kge:2.3.0 sessions --root /workspace
```

Passing `--user "$(id -u):$(id -g)"` keeps host ownership consistent for `0o700`/`0o600` files inside `.kge/`.

### Registering stdio MCP

For Claude Code, Gemini CLI, Antigravity, Cursor, VS Code, or another stdio MCP client, register a server named `kge`:

- **From checkout:** command `python3`, args `["/absolute/path/to/checkout/.kge/kge/mcp_server.py"]` (or add `"--root", "/absolute/path/to/checkout"` for another repo).
- **From installed package:** command `kge-mcp`, args `["--root", "/absolute/path/to/checkout"]`.

## Phases 1–5: Persistent Session Memory

### Phase 1 — Permanent SQLite Schema v7 Event History

`.kge/memory.sqlite` upgrades cleanly in place across `0 -> 1 -> 2 -> 3 -> 4 -> 5 -> 6 -> 7` (`MIGRATION_6` is a reserved no-op; `MIGRATION_7` adds the permanent history schema):

- **Tables:** `session_records`, `session_events` (with unique `dedup_key`), `checkpoint_revisions`, `verification_history`, and `memory_revisions` (all standard rowid tables).
- **Search indexes:** External-content FTS5 tables (`session_records_fts`, `session_events_fts`, `memory_revisions_fts`) using `porter unicode61` with `AFTER INSERT`/`UPDATE`/`DELETE` sync triggers.
- **Durability:** Runs in `WAL` mode with `foreign_keys=ON` and `busy_timeout=5000`. Reads and fast hooks keep `synchronous=NORMAL`; durable history writes wrap transactions in `db.durable_write(cx)`, switching to `PRAGMA synchronous=FULL` before `BEGIN IMMEDIATE` and restoring `NORMAL` in `finally`.
- **Compatibility:** Existing cache tables (`sessions`, `session_cache`, `work_checkpoints`, `check_receipts`) keep their exact column layouts and fast bounded limits.

### Phase 2 — Automatic Capture & Crash Recovery

- **Hook capture:** `capture.py` hooks into `hook-session-start`, `hook-pre-prompt`, `hook-post-tool`, and `hook-stop` with idempotent `dedup_key` (SHA-256) inserts. No-op `PostToolUse` events skip SQLite completely to keep hook latency low.
- **Interrupted session recovery:** `detect_interrupted_sessions` runs lazily on `SessionStart`, marking stale `active` sessions (`ended_at IS NULL`) as `interrupted` with `incomplete_flag=1` and logging an `interrupted` event.
- **Failure visibility:** `record_capture_failure` records sanitized `capture_error` events and prints warnings to `stderr` rather than silently discarding failures. Corrupt YAML never aborts committed SQLite captures.
- **Legacy migration:** Run `migrate-legacy` (`--no-yaml` to skip YAML) to idempotently import existing SQLite `sessions`, `work_checkpoints`, `check_receipts`, `nodes`, and (when PyYAML is installed) `.kge/memory.yaml` / `.kge/archive.yaml` entries without creating duplicates.

### Phase 3 — Search, Inspection & CLI Commands

All new CLI commands output JSON on stdout, accept `--root PATH`, and work with both `python3 .kge/kge/cli.py` and the installed `kge` command:

```sh
# Session browsing & full-text search
kge sessions --status interrupted --limit 20
kge search "invoice rounding" --since "last 7d" --file billing/tax.py
kge session-search "auth retry" --agent codex --max-tokens 280

# Resume & chronological timeline
kge resume
kge resume invoice-rounding --handoff --max-tokens 280
kge timeline --yesterday
kge timeline --session-id kge-0123456789ab --event-type checkpoint

# Inspect, expand & explicitly delete sessions
kge session show kge-0123456789ab
kge session expand evt_0123456789ab --max-tokens 280
kge session delete kge-0123456789ab --confirm

# Memory revision history & health diagnostics
kge history invoice-rounding --store yaml
kge health
kge doctor

# Backups, portable .kge archives, validation & restore
kge backup --label before-refactor
kge backup --output ~/kge-export.kge
kge backup list
kge backup validate snap-20261230T120000Z-abcd
kge restore snap-20261230T120000Z-abcd --dry-run
kge restore snap-20261230T120000Z-abcd --confirm

# One-time / repeatable idempotent legacy import
kge migrate-legacy
```

Command aliases: `session-search` (`search`), `session-resume` (`resume`), `session-timeline` (`timeline`), `session-get` (`session show`), `session-expand` (`session expand`), `session-delete` (`session delete`), `memory-history` (`history`), `memory-health` (`health`), `backup-list` (`backup list`), and `backup-validate` (`backup validate`).

Search ranking prioritizes (1) exact keyword slug match, (2) exact file path match, (3) FTS5 `bm25()` (safe escaping prevents punctuation syntax errors), (4) pure-stdlib stem/synonym/trigram fallback, and (5) recency tiebreaker. Date filters support `today`, `yesterday`, `last 7d`, `24h`, `YYYY-MM-DD`, ISO 8601 datetimes, and epoch timestamps.

### Phase 4 — Cross-Agent Continuity & 8 New MCP Tools

KGE v2.3.0 adds **8 MCP tools** (stdio, `additionalProperties: false`, stdlib-only lazy imports):

| MCP Tool | Purpose | Required Args |
| --- | --- | --- |
| `kge_sessions` | List/filter sessions by status, agent, branch, label, keyword, date, or `incomplete_only` | *(none)* |
| `kge_session_search` | Ranked FTS5 + exact + fallback search across sessions and events | *(none)* |
| `kge_session_get` | Fetch a session record with recent events, checkpoints, and verifications | `session_id` |
| `kge_session_resume` | Resume a task or session with optional compact handoff YAML (`<= 280` tokens) | *(none)* |
| `kge_session_expand` | Expand a `session_id` or `event_id` with pagination and token cap | `target_id` |
| `kge_session_timeline` | Chronological event stream merging events, checkpoint revisions, and verifications | *(none)* |
| `kge_memory_history` | Newest-first revision audit trail for a keyword (`sqlite` or `yaml`) | `keyword` |
| `kge_memory_health` | Read-only SQLite, WAL, FTS/count, permission, backup, and `.gitignore` diagnostics | *(none)* |

Existing MCP tools remain available: `kge_recall`, `kge_get`, `kge_compress_session`, `kge_alias`, `kge_link`, `kge_pin`, `kge_expand`, `kge_expand_many`, `kge_learn_alias`, `kge_session_close`, `kge_graph_query`, `kge_work_save`, `kge_work_resume`, and `kge_check_status`.

When switching between **Codex**, **Claude Code**, **Gemini CLI**, and **Antigravity**, pass the compact handoff YAML generated by `kge_session_resume` / `kge resume --handoff`. It stays within **280 tokens**, uses pure-stdlib safe YAML emission, revalidates file anchors and test receipts against the current worktree, and includes an `expand` pointer for deeper inspection:

```yaml
session: invoice-rounding
project: billing
previous_agent: codex
current_agent: claude
status: paused
goal: Fix half-cent invoice rounding
completed:
  - Reproduced rounding bug in tax.py
failed_attempts:
  - Global Decimal ROUND_HALF_UP broke VAT tests
pending:
  - Add regression test for half-cent subtotal
references:
  - billing/tax.py: fresh
checks:
  - unittest: stale
next_action: Add test and run kge verify
expand: kge_session_expand kge-0123456789ab
```

`recall.py` also supports `session_pointers` / `include_history` to emit compact `history:` expansion pointers inside the shared `max_tokens` budget.

### Phase 5 — Backup, Restore, Portable Archives & Doctor

- **Automatic daily snapshots:** On committed durable writes, `backup.maybe_daily_backup` creates at most one `reason="daily"` snapshot per UTC day in `.kge/backups/snap-<YYYYMMDDTHHMMSSZ>-<short_id>/`. Backups use `sqlite3.Connection.backup()` (safe under live `WAL` writes, stored with `DELETE` journal mode so snapshots carry no sidecars), copy `memory.yaml` / `archive.yaml` under `.kge/memory.lock`, and write `manifest.json` with SHA-256 digests, sizes, schema version, and row counts.
- **Retention policy:** Grandfather-Father-Son pruning keeps **7 daily / 4 weekly / 3 monthly** snapshots, while protecting the latest 3 `pre-restore` snapshots and any `pre-restore` snapshot `<= 30` days old. Same-day `manual` snapshots are preserved during auto-prune.
- **Portable archives:** `kge backup --output path/to/file.kge` exports a flat, `0o600` `.kge` tar.gz archive validated by `kge backup validate`.
- **Safe restore:** `kge restore <id_or_path> --dry-run` validates checksums, rejects symlinks/path traversal/extra files, checks `PRAGMA integrity_check`, and previews the plan without mutating disk. Running with `--confirm` creates a `pre-restore` snapshot, stages files in `.kge/.restore-staging-<id>/`, clears stale `-wal`/`-shm`/`-journal` files under `memory.lock`, swaps atomically via `os.replace`, re-runs `PRAGMA integrity_check`, and rolls back automatically on any failure.
- **Doctor:** `kge doctor` combines `memory_health` with latest backup validation, POSIX `0o700`/`0o600` permission checks, `.gitignore` coverage for `.kge/backups/` and `.kge/.restore-staging-*/`, leftover staging/lock/WAL checks, pending legacy import counts, and actionable recommendations.

## YAML Memory & Legacy SQLite Commands

```sh
git log -10 -p | python3 .kge/kge/cli.py kge_compress_session git-history -
python3 .kge/kge/cli.py kge_recall "context packing" --max-tokens 240
python3 .kge/kge/cli.py kge_get upgrade-kge-context-packing-and-repository-memory
python3 .kge/kge/cli.py kge_alias "memory packing" upgrade-kge-context-packing-and-repository-memory
python3 -m unittest discover -s .kge/tests -v
```

- For plain-text sources, use visible lines such as `Decision: Preserve indexed aliases in .kge/kge/compiler.py:1`, `Failure: Short error signature`, and `Out: @keep_tests`. The compressor also accepts Codex/Claude JSONL and Git patches. File paths passed to `kge_compress_session` must stay inside the repository without symlinks or secret/internal paths; use `-` on stdin for external content.
- Recall searches YAML keywords, aliases, decisions, and failed approaches, hashing up to five referenced non-secret worktree files (`shifted: true` on verified moves, `stale: true` otherwise). Above 400 keywords, entries scoring below `0.30` (and then lowest-score/oldest) move to `.kge/archive.yaml` (`COLD_LIMIT=4000`). Both YAML files are written as JSON-compatible YAML for fast cold loads, and changes/evictions are recorded in `memory_revisions` (with visible `stderr` warnings on `COLD_LIMIT` or `MAX_YAML_BYTES` overflow).
- SQLite commands requiring no third-party packages: `kge_pin`, `kge_expand`, `kge_expand_many`, `kge_learn_alias`, `kge_session_close`, `stats`, `cochange`, `daemon`, `check`, and `import-graphify`. Pass `weight` to `kge_link` to link SQLite pins.

## SQLite Hook Lifecycle

- **SessionStart:** Restores the anchor index, latest visible delta, and unambiguous checkpoint; lazily marks stale `active` sessions as `interrupted`. Compaction and clear reset session recall.
- **UserPromptSubmit:** Matches aliases, code references, and normalized error signatures, following memory links of weight `>= 0.65` for two hops. Routine SQLite packets use up to 56 estimated tokens; source hints, higher-risk turns, and matching YAML notes share the default `280` budget (`--token-cap` / `--context-window` override with a 15% ceiling). Records a scrubbed `user_intent` summary (never the raw prompt).
- **PostToolUse:** Tracks patch paths and check receipts, flagging repeated failures, `SHIFTED` moves, and `STALE:read_file_first` anchors. Captures bounded `file_edit` / `command_check` / `decision` events while filtering sensitive paths and omitting raw output.
- **Stop:** Checks unified diff, prose, TypeScript, and test preservation (`@max_diff_lines:20`, `@only_files:src/**`), requests up to three corrections, records a one-line summary, boosts useful memories, and promotes recurring unaliased phrases after two distinct turns.
- **Exit-code wrapper & daemon:** Use `python3 .kge/kge/cli.py check -- <command>` when shell hook payloads omit exit codes (supports safe leading `cd`, `2>&1`, and bounded `head`/`tail`). Run `python3 .kge/kge/cli.py daemon` in a separate terminal to serve hooks over `.kge/hook.sock` (exits after ten idle minutes).

## Source Graph

With Graphify on `PATH`, build a local code-only index and query callers, callees, impacted files, or tests:

```sh
python3 .kge/kge/cli.py graphify-index
python3 .kge/kge/cli.py graphify-query calculate_tax --kind callers --depth 3
python3 .kge/kge/cli.py graphify-query billing/tax.py::calculate_tax --kind tests --depth 3
python3 .kge/kge/cli.py import-graphify path/to/graph.json --source-id my-service
```

Exports up to 8 MiB are accepted per branch and snapshot source; re-importing refreshes anchors and replaces removed source facts.

## Checkpoints & Verification Receipts

```sh
python3 .kge/kge/cli.py work-save invoice-rounding --agent codex --completed "Reproduced bug" --pending "Add test" --ref billing/tax.py <<'JSON'
{"goal":"Fix invoice rounding","next_step":"Add the regression test","files":["billing/tax.py"]}
JSON
python3 .kge/kge/cli.py work-resume invoice-rounding
python3 .kge/kge/cli.py verify --task invoice-rounding --session-id kge-0123456789ab -- python3 -m unittest discover -s tests
python3 .kge/kge/cli.py check-status --task invoice-rounding -- python3 -m unittest discover -s tests
```

Every `work-save` updates `work_checkpoints` (fast cache) and appends an immutable row to `checkpoint_revisions`. Every `verify` updates `check_receipts` (exact 10 columns, no raw test names or tracebacks) and appends an immutable row to `verification_history`. Checkpoints and handoffs stay strictly scoped to the current branch and worktree by default. A passing receipt is current only when the worktree fingerprint (ignoring `.kge/backups/` and `.kge/.restore-staging-*`) matches before and after the run and the runner emitted a recognized nonempty test summary.

## Privacy & Data Protection

- **Local-only default:** All SQLite databases, YAML stores, Graphify snapshots, and backups stay inside `.kge/` on the local machine. KGE sends no telemetry and performs no outbound network sync.
- **Scrubbing & filtering:** `capture.scrub_text` and `capture.scrub_value` redact API keys, tokens, Bearer/Basic headers, JWTs, DSN credentials, PEM private key blocks, secret key-value fields, and private reasoning blocks (`<thinking>`, `<analysis>`, `<reasoning>`, closed or unclosed) with `[REDACTED]`. Raw full prompts, full transcripts, diffs, and raw terminal output are never stored in session history. Sensitive paths (`.env*`, `*secret*`, `*credential*`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `id_dsa*`, `id_ecdsa*`, `.netrc`, `.npmrc`, `.pypirc`, `.kge/backups/**`, `.kge/.restore-staging-*`, `.kge/memory.sqlite*`, `.git/**`) are excluded and never named in captured `file_edit` events.
- **File permissions & symlink safety:** On POSIX systems, `.kge/`, `.kge/backups/`, snapshot directories, and staging directories are enforced to mode `0o700`; `memory.sqlite` (and `-wal`/`-shm`), `memory.yaml`, `archive.yaml`, `memory.lock`, snapshot files, and exported `.kge` archives are enforced to mode `0o600`. Symlinks are rejected across storage, capture, backup, and restore paths.
- **Explicit deletion & backup retention:** `kge session delete <id> --confirm` (required in non-interactive shells; interactive TTY prompts for confirmation) cascades deletion of `session_events` and nulls foreign-key references on `checkpoint_revisions`, `verification_history`, and `memory_revisions` inside a durable transaction. Deleting a live session **does not** remove it from earlier snapshots in `.kge/backups/` or exported `.kge` archives until those backups age out under retention or are manually deleted.

## Benchmarks

Latency, storage, and retrieval targets from the v2.3.0 specification are release goals rather than universal guarantees across hardware and repository sizes. Run the local benchmark scripts to measure performance on your own environment:

```sh
python3 .kge/tests/benchmark_v230.py
python3 .kge/tests/benchmark_kge.py
```

## Assumptions & Limitations

- **Zero-loss scope:** Durability guarantees (`WAL` + `synchronous=FULL` via `durable_write`) apply to **committed** SQLite records. Writes interrupted before `COMMIT`, ungraceful process termination before a hook runs, or filesystem corruption outside SQLite's control are outside that guarantee; failed captures log sanitized `capture_error` records when possible.
- **PyYAML dependency:** Core SQLite history, hooks, search, checkpoints, verification, backups, and MCP server tools run with Python stdlib alone (`python3 -S`). Reading, writing, or importing `.kge/memory.yaml` and `.kge/archive.yaml` requires `PyYAML>=6.0,<7`.
- **Single-machine scope:** Branch/worktree isolation is enforced locally. A web dashboard and live multi-machine team sync are **not** included in v2.3.0 and are planned for future releases.

## License

MIT License.
