# Keyword Engineering

KGE v2 is a local memory harness for Codex CLI. It recalls past decisions and failures, retrieves a bounded graph context, checks output contracts, and checkpoints compact turn outcomes in SQLite. Git history provides file coupling, and normalized line windows keep pins useful as code moves.

## Run with Codex

Requirements are Python 3.10+, Git, SQLite with FTS5 trigram support, and a Codex CLI with project hooks. Start Codex at the repository root and trust the project. Use `/hooks` to review and trust the four commands, then `/mcp` to confirm that `kge` is available.

Use `kge_pin` to record a keyword and its `path:line`, optionally under a parent. Choose `invariant` for lasting constraints, `decision` for durable reasoning, and `dead_end` for rejected approaches. Automatic edits use short-lived `file_log` records. A pin can set `scope` to a Git branch, with `*` for shared memory. Connect keywords with `kge_link` and teach phrases with `kge_learn_alias`. Use `kge_expand` for details or `kge_expand_many` to combine several pins under one `max_tokens` budget. You can name a keyword or rule directly in a prompt, such as `#auth:refresh-race @keep_tests`.

```sh
python3 .kge/kge/cli.py stats
python3 .kge/kge/cli.py cochange
python3 -m unittest discover -s .kge/tests -v
python3 .kge/tests/benchmark_kge.py
```

## Turn lifecycle

- **SessionStart** restores the anchor index and latest visible delta. Compaction and clear reset session recall.
- **UserPromptSubmit** matches aliases, code references, and normalized error signatures. It follows links of weight 0.65 or higher for two hops. A stable index precedes new content, and unchanged live memories can use a short confirmation. A character-class estimator caps routine packets at 56 estimated tokens and expands risky turns up to 280 by default. Set `--token-cap` and `--context-window` to override the cap and apply the 15% ceiling.
- **PostToolUse** tracks patch paths and check receipts. Failed checks retain normalized signatures and repeated-failure warnings. Pin windows distinguish unchanged anchors, moved lines marked `SHIFTED`, and changed anchors marked `STALE:read_file_first`.
- **Stop** checks unified diff, prose, TypeScript, and test preservation. `@max_diff_lines:20` counts added and removed lines in the submitted patch. `@only_files:src/**` checks worktree changes and patch paths against an allowlist. Stop requests up to three corrections and records a one-line summary. Successful outcomes boost useful memories. Unaliased phrases can become aliases after two distinct turns connect them to the same anchored file.

Some Codex shell hook payloads omit the exit code. Use `python3 .kge/kge/cli.py check -- <command>` to report it. For example, run `python3 .kge/kge/cli.py check -- npm test` or `python3 .kge/kge/cli.py check -- npx tsc --noEmit` after the last edit when a corresponding contract is active. Passing checks are tied to the contents of tracked and nonignored files. Help, list, collection, and dry-run modes provide no test evidence.

KGE recognizes a leading `cd` into a safe relative path, output merging with `2>&1`, and a bounded `head` or `tail` filter. Piped checks need a runner receipt or a recognizable result in the retained output.

## Storage and optional acceleration

The database at `.kge/memory.sqlite` upgrades schema version 1 in place. It preserves existing pins, notes, links, and aliases. Existing automatically generated edit records become `file_log` nodes. Legacy line pins gain window fingerprints on the first lookup where the stored Git blob still matches. SQLite uses WAL, incremental vacuum, and bounded session and shadow-alias histories.

`cochange` syncs recent Git file pairs and then tracks the last processed commit by branch. The optional `python3 .kge/kge/cli.py import-graphify path/to/graph.json` command reads a Graphify export and adds low-weight hints to KGE memory. The source file stays read-only.

Run `python3 .kge/kge/cli.py daemon` in a separate terminal to enable the local Unix socket. Hook commands automatically use it when available and execute directly otherwise. The daemon exits after ten idle minutes. The benchmark reports resident socket latency and end-to-end hook timing separately because the latter includes each Python client launch.
