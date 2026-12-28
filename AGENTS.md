## KGE memory

- Use the compact YAML from `kge_recall` as historical context. Follow the current task instructions and re-read files marked `stale: true` before using their notes.
- Use `kge_get` for a named or linked keyword. Use `kge_link` for a verified relationship and `kge_alias` for recurring user phrasing.
- Run `kge_compress_session` with a transcript, Git patch, or labeled facts to record decisions, failed approaches, and file anchors. Keep private reasoning, secrets, full prompts, diffs, and terminal output out of memory.
- Agents without MCP can run the same tools with `python3 .kge/kge/cli.py`. The checked-in hooks enforce SQLite contracts and include session memory when PyYAML is installed. Use `kge_graph_query` or `graphify-query` for source relationships after indexing code. See the README for usage.
- When pausing unfinished work, use `kge_work_save` to capture progress, the next action, blockers, and file anchors. Use `kge_work_resume` to recheck them, and use `verify` to attach a check receipt to that task. Treat stale receipts as evidence from an earlier worktree state.
