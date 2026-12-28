## KGE memory

- Use the compact YAML from `kge_recall` as historical context. Follow the current task instructions and re-read files marked `stale: true` before using their notes.
- Use `kge_get` for a named or linked keyword. Use `kge_link` for a verified relationship and `kge_alias` for recurring user phrasing.
- Run `kge_compress_session` with a transcript, Git patch, or labeled facts to record decisions, failed approaches, and file anchors. Keep private reasoning, secrets, full prompts, diffs, and terminal output out of memory.
- Agents without MCP can run the same tools with `python3 .kge/kge/cli.py`. Checked-in Codex hooks use the zero-dependency SQLite lifecycle hooks for contract checks; YAML tools (`kge_recall`, `kge_get`, `kge_compress_session`, `kge_alias`) and `hook-yaml` are optional and require PyYAML. See the README for usage.
