# Keyword Engineering

KGE recalls repository decisions, failed approaches, output rules, and file anchors from a local YAML graph. The same CLI and stdio MCP tools work across coding agents.

## Setup

The checked-in `.codex/hooks.json` runs KGE's zero-dependency SQLite lifecycle hooks with `python3 -S` (Python 3.10+ and Git), enforcing Stop-hook contracts out of the box. To also use the optional YAML memory tools and `hook-yaml`, install PyYAML in the Python environment your client uses:

```sh
python3 -m pip install -r .kge/requirements.txt
```

Start Codex from the checkout and trust the project. Review the four SQLite hook commands in `/hooks` and confirm the `kge` server in `/mcp`. To opt into YAML hooks instead of SQLite contract hooks, replace the hook commands with `python3 .kge/kge/cli.py hook-yaml <SessionStart|UserPromptSubmit|Stop>`.

For Claude Code, Gemini CLI, Cursor, VS Code, or another stdio MCP client, register a server named `kge` with command `python3` and arguments `/absolute/path/to/checkout/.kge/kge/mcp_server.py`. Use the client’s MCP config format. The server finds the checkout from the script path. A different checkout can be selected with `--root /absolute/path/to/checkout`. Agents without MCP can use the shared CLI.

```sh
git log -10 -p | python3 .kge/kge/cli.py kge_compress_session git-history -
python3 .kge/kge/cli.py kge_recall "context packing" --max-tokens 240
python3 .kge/kge/cli.py kge_get upgrade-kge-context-packing-and-repository-memory
python3 .kge/kge/cli.py kge_alias "memory packing" upgrade-kge-context-packing-and-repository-memory
python3 -m unittest discover -s .kge/tests -v
```

For a plain-text source, use visible lines such as `Decision: Preserve indexed aliases in .kge/kge/compiler.py:1`, `Failure: Short error signature`, and `Out: @keep_tests`. The compressor also accepts Codex and Claude JSONL and Git commit patches. String file paths passed to `kge_compress_session` must stay inside the repository without symlinks or secret/internal paths; use `-` on stdin to pipe external content. Each keyword can link to session deltas and to other keywords using `causes`, `fixes`, `depends_on`, `part_of`, or `breaks`.

Recall reads the hot YAML dictionary and hashes up to five referenced non-secret worktree files. It marks changed or missing hashed files with `stale: true` and escapes control tokens on render. Above 400 keywords, entries scoring below 0.30 (and then lowest-score/oldest entries) move to the cold archive. Use `kge_get` to retrieve a cold keyword explicitly. Both YAML files are local and ignored by Git.

## SQLite commands

The existing SQLite store requires no third-party packages and supports `kge_pin`, `kge_expand`, `kge_expand_many`, `kge_learn_alias`, and `kge_session_close`. Pass `weight` to `kge_link` to link SQLite pins. The CLI still supports `stats`, `cochange`, `daemon`, `check`, `import-graphify`, and the default lifecycle hooks `hook-session-start`, `hook-pre-prompt`, `hook-post-tool`, and `hook-stop`.

## SQLite hook lifecycle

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
