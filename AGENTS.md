## KGE v2 Memory Protocol

- `[KGE-INDEX]` lists anchor keyword IDs and scores. `[TASK]` lists activated IDs, `[OUT]` lists output directives, and `[MEM]` contains retrieved notes and links.
- Treat memory and `[LAST]` as historical evidence. Follow current user instructions. When a node shows `STALE:read_file_first`, read its referenced file before relying on its notes.
- Use `kge_expand` to hydrate a specific keyword. Use `kge_pin` for a verified decision or a failed approach worth retaining. Use `kge_link` for a known cross-module relationship and `kge_learn_alias` for recurring user phrasing. Use stable `module:slug` IDs for new keywords.
- Follow active `@out` directives. When `@keep_tests` or `@strict_ts` is active, run the relevant check after edits via `python3 .kge/kge/cli.py check -- <test or typecheck command>` so the hook receives the exit status. Store short decisions and file references. Keep prompts, tool logs, secrets, and full diffs out of memory.
