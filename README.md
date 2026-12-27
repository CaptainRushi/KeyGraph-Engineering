# Keyword Engineering

KGE v2 is a local memory harness for Codex CLI. It matches prompts to repository keywords, retrieves a bounded graph context, checks output contracts, and checkpoints compact decisions in SQLite.

## Run with Codex

Requirements are Python 3.10+, Git, SQLite with FTS5 trigram support, and a Codex CLI with project hooks. Start Codex at the repository root and trust the project. Use `/hooks` to review and trust the four commands, then `/mcp` to confirm that `kge` is available.

Use `kge_pin` to record a keyword and its `path:line`, optionally under a parent. Connect related keywords with `kge_link` and teach recurring phrases with `kge_learn_alias`. Use `kge_expand` for details. You can also name a keyword or rule directly in a prompt, such as `#auth:refresh-race @keep_tests`.

```sh
python3 .kge/kge/cli.py stats
python3 -m unittest discover -s .kge/tests -v
```

## Turn lifecycle

- **SessionStart** restores the anchor index and latest delta on startup and compaction.
- **UserPromptSubmit** matches aliases and code references, follows links of weight 0.65 or higher for two hops, and combines user and inherited directives. The default packet cap is 280 estimated tokens, using `ceil(len(text) / 3.6)`. Pass `--token-cap` to change it and `--context-window` to apply the 15% ceiling.
- **PostToolUse** tracks successful patch paths and test or typecheck status. It stores paths and outcomes. Git blob checks use worktree bytes, so edits, deletions, and unavailable hashes mark anchored notes stale even when made outside a tracked tool.
- **Stop** checks unified diff, prose, TypeScript typecheck, and test-preservation contracts. It requests up to three corrections, clears temporary turn state and records a one-line summary. Observed edits can add up to three file records. Explicit pins capture detailed decisions. Untouched nodes decay and scores below 0.40 are evicted. The anchor index is capped at 40.

Some Codex shell hook payloads omit the exit code. Use `python3 .kge/kge/cli.py check -- <command>` to report it. For example, run `python3 .kge/kge/cli.py check -- npm test` or `python3 .kge/kge/cli.py check -- npx tsc --noEmit` after the last edit when a corresponding contract is active. Passing checks are tied to the contents of tracked and nonignored files. Help, list, collection, and dry-run modes provide no test evidence.

The database is created on first use at `.kge/memory.sqlite` and is shared by sessions in the same checkout. KGE retains compact memory and leaves Codex's own transcript retention to Codex. The included hook commands use a POSIX shell.
