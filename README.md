# Keyword Engineering

KGE recalls repository decisions, failed approaches, output rules, and file anchors from local memory. It also queries source relationships from a local Graphify export. The same CLI and stdio MCP tools work across coding agents.

## Setup

The checked-in `.codex/hooks.json` enforces SQLite Stop-hook contracts out of the box with Python 3.10+ and Git. Install PyYAML in the Python environment your client uses to enable session-note capture on accepted stops and recall alongside SQLite pins in the same prompt hook:

```sh
python3 -m pip install -r .kge/requirements.txt
```

Start Codex from the checkout and trust the project. Review the four hook commands in `/hooks` and confirm the `kge` server in `/mcp`. Keep the checked-in configuration for combined recall and contract checks. `kge_recall` returns matching session notes and SQLite pins within a shared budget. Direct SQLite tools and contract hooks work when PyYAML is unavailable. The standalone `hook-yaml` interface remains available for clients that only schedule session-note capture and recall.

For Claude Code, Gemini CLI, Cursor, VS Code, or another stdio MCP client, register a server named `kge` with command `python3` and arguments `/absolute/path/to/checkout/.kge/kge/mcp_server.py`. Use the client’s MCP config format. The server finds the checkout from the script path. A different checkout can be selected with `--root /absolute/path/to/checkout`. Agents without MCP can use the shared CLI.

```sh
git log -10 -p | python3 .kge/kge/cli.py kge_compress_session git-history -
python3 .kge/kge/cli.py kge_recall "context packing" --max-tokens 240
python3 .kge/kge/cli.py kge_get upgrade-kge-context-packing-and-repository-memory
python3 .kge/kge/cli.py kge_alias "memory packing" upgrade-kge-context-packing-and-repository-memory
python3 -m unittest discover -s .kge/tests -v
```

For a plain-text source, use visible lines such as `Decision: Preserve indexed aliases in .kge/kge/compiler.py:1`, `Failure: Short error signature`, and `Out: @keep_tests`. The compressor also accepts Codex and Claude JSONL and Git commit patches. String file paths passed to `kge_compress_session` must stay inside the repository without symlinks or secret/internal paths; use `-` on stdin to pipe external content. Each keyword can link to session deltas and to other keywords using `causes`, `fixes`, `depends_on`, `part_of`, or `breaks`.

Recall searches YAML keywords, aliases, decisions, and failed approaches. It hashes up to five referenced non-secret worktree files. A unique matching line window can relocate a new or revalidated anchor and mark it `shifted: true`. Changed or missing anchors without a verified move are marked `stale: true`. Above 400 keywords, entries scoring below 0.30 (and then lowest-score/oldest entries) move to the cold archive. Use `kge_get` to retrieve a cold YAML keyword explicitly or `kge_expand` to look up a SQLite pin. Both YAML files are local and ignored by Git. On write they use JSON-compatible YAML for faster cold loads. Existing block-style YAML remains readable.

## SQLite commands

The existing SQLite store requires no third-party packages and supports `kge_pin`, `kge_expand`, `kge_expand_many`, `kge_learn_alias`, and `kge_session_close`. Pass `weight` to `kge_link` to link SQLite pins. The CLI still supports `stats`, `cochange`, `daemon`, `check`, `import-graphify`, and the default lifecycle hooks `hook-session-start`, `hook-pre-prompt`, `hook-post-tool`, and `hook-stop`.

## SQLite hook lifecycle

- **SessionStart** restores the anchor index and latest visible delta. Compaction and clear reset session recall.
- **UserPromptSubmit** matches aliases, code references, and normalized error signatures. It follows memory links of weight 0.65 or higher for two hops. A stable index precedes new content, and unchanged live memories can use a short confirmation. Routine SQLite packets use up to 56 estimated tokens. Source hints, higher-risk turns, and matching YAML notes can use the shared default budget of 280. Set `--token-cap` and `--context-window` to override the budget and apply the 15% ceiling.
- **PostToolUse** tracks patch paths and check receipts. Failed checks retain normalized signatures and repeated-failure warnings. Pin windows distinguish unchanged anchors, moved lines marked `SHIFTED`, and changed anchors marked `STALE:read_file_first`.
- **Stop** checks unified diff, prose, TypeScript, and test preservation. `@max_diff_lines:20` counts added and removed lines in the submitted patch. `@only_files:src/**` checks worktree changes and patch paths against an allowlist. Stop requests up to three corrections and records a one-line summary. Successful outcomes boost useful memories. Unaliased phrases can become aliases after two distinct turns connect them to the same anchored file.

Some Codex shell hook payloads omit the exit code. Use `python3 .kge/kge/cli.py check -- <command>` to report it. For example, run `python3 .kge/kge/cli.py check -- npm test` or `python3 .kge/kge/cli.py check -- npx tsc --noEmit` after the last edit when a corresponding contract is active. Passing checks are tied to the contents of tracked and nonignored files. Help, list, collection, and dry-run modes provide no test evidence.

KGE recognizes a leading `cd` into a safe relative path, output merging with `2>&1`, and a bounded `head` or `tail` filter. Piped checks need a runner receipt or a recognizable result in the retained output.

## Storage and optional acceleration

The database at `.kge/memory.sqlite` upgrades schema version 1 in place. It preserves existing pins, notes, links, and aliases. Existing automatically generated edit records become `file_log` nodes. Legacy line pins gain window fingerprints on the first lookup where the stored Git blob still matches. SQLite uses WAL, incremental vacuum, and bounded session and shadow-alias histories.

`cochange` syncs recent Git file pairs and then tracks the last processed commit by branch.

Run `python3 .kge/kge/cli.py daemon` in a separate terminal to enable the local Unix socket. Hook commands automatically use it when available and execute directly otherwise. The daemon exits after ten idle minutes. The benchmark reports resident socket latency and end-to-end hook timing separately because the latter includes each Python client launch.

## Source graph

With Graphify on `PATH`, build a local code-only index and query it from an empty memory store:

```sh
python3 .kge/kge/cli.py graphify-index
python3 .kge/kge/cli.py graphify-query calculate_tax --kind callers --depth 3
python3 .kge/kge/cli.py graphify-query billing/tax.py::calculate_tax --kind tests --depth 3
```

For an existing export, run `python3 .kge/kge/cli.py import-graphify path/to/graph.json`. The export stays read-only. Each branch and export path owns a snapshot. Re-importing that snapshot refreshes anchors and replaces removed source facts. Use `--source-id NAME` consistently when receiving successive versions at different paths. Exports up to 8 MiB are accepted without a row-count cutoff. Skipped invalid, self-referential, or duplicate entries are reported when present. The first refresh retires generated hints from older imports that lacked source ownership on the current branch.

`graphify-query` and the `kge_graph_query` MCP tool use the stored snapshot for callers, callees, affected files, and test candidates. Results include source locations and edge confidence when present. Test candidates come from static call paths and test naming, so run the relevant tests to verify behavior. The low-weight source links remain available for inspection while ordinary memory activation continues to use trusted memory links.

## Resume an unfinished task

Record a short checkpoint before switching tasks or handing off work. Capture the goal, progress, next step, blockers, and files to revisit. Use `kge_work_save` from MCP or save the same data from the CLI.

```sh
python3 .kge/kge/cli.py work-save invoice-rounding <<'JSON'
{"goal":"Fix invoice rounding","progress":["Reproduced the half-cent case"],"next_step":"Add the regression test","files":["billing/tax.py"]}
JSON
python3 .kge/kge/cli.py work-resume invoice-rounding
```

`work-resume` and `kge_work_resume` compare saved file anchors with the current worktree and show verification receipts linked to the task. Omitting the task ID shows the sole open checkpoint or lets the agent choose among multiple checkpoints. The Codex SessionStart hook restores a checkpoint on startup, resume, and compaction when the match is unambiguous. Set `session_id` in the checkpoint to bind automatic recall to a specific session. Checkpoints are local to the current worktree and branch. Updates preserve omitted fields. Set `status` to `done` to finish a task, or supply the last `revision` when updating to detect a concurrent edit.

## Verify and reuse test evidence

Run a supported test or typecheck from the directory where it normally runs. Optionally link it to an existing checkpoint.

```sh
python3 .kge/kge/cli.py verify --task invoice-rounding -- python3 -m unittest discover -s tests
python3 .kge/kge/cli.py check-status --task invoice-rounding -- python3 -m unittest discover -s tests
```

`verify` streams the runner's output and preserves its exit status. A receipt is current only when the tracked and nonignored worktree matches the fingerprint recorded before and after the run. Passing test receipts require a recognized nonempty test summary. An empty run, a run that changes the worktree, or a run without a recognized summary produces no passing receipt. Within a turn, the Codex Stop contract accepts verified passing output only when its local receipt still matches the worktree. A matching check that previously failed is visible in the checkpoint on resume.

`check-status` and `kge_check_status` look up an existing receipt for the exact arguments, working directory, launcher, and optional task. Use an argument array in MCP and provide a repo-relative `cwd` when it differs from the root. Receipts retain the outcome, exit code, runner label, and worktree fingerprint. Ignored setup, external dependencies, and ambient services can affect future runs.
