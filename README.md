# KeyGraph Engineering

KeyGraph Engineering (KGE) gives coding agents local repository memory. Save a decision, a failed approach, and the file that explains them. When a later prompt matches a keyword or alias, KGE returns a compact set of relevant notes and flags file references that need rechecking. It can also enforce output rules, resume unfinished work, and query an optional Graphify source index.

For example, an agent investigating “penny drift” can recover why invoice totals use `Decimal`, see that rounding a float already failed, and open the exact line before editing.

[Install KGE](#install-on-your-device) · [Releases and packages](#releases-and-packages) · [TractionDiff benchmark](#tractiondiff-benchmark) · [Contributors](#contributors) · [License](#license)

## About

KGE stores memory in each Git project. Coding agents can recall past decisions, review failed approaches, and resume unfinished work from a file or line number. Connect an agent over MCP, use hooks for automatic recall, or call the CLI from a terminal.

## How it works

```mermaid
flowchart TD
    Facts["Session notes or Git history"] --> YAML[("YAML notes and aliases")]
    Hooks["Agent hooks or CLI / MCP"] <-->|"Pins, checkpoints, and check receipts"| DB[("SQLite")]
    Graph["Optional Graphify export"] --> DB
    Prompt["New prompt"] --> Recall["Match keywords and check file anchors"]
    YAML --> Recall
    DB --> Recall
    Recall --> Context["Relevant notes within the token budget"]
    DB --> Query["Resume work or query callers, tests, and impact"]
```

A **keyword** is the stable name of a memory entry. An **alias** maps a phrase people use to that entry. An **anchor** points to a file and line so the agent can check the original context. A uniquely relocated anchor is reported as shifted. A changed or missing anchor is reported as stale when KGE cannot verify a move. Read that file before relying on the historical note.

## TractionDiff benchmark

How much context does an agent need to recover a past decision? In a [KGE v2.2.0 case study](docs/benchmarks/tractiondiff.md) on 19 curated TractionDiff notes, short keywords with FastEmbed retrieved the expected fact for **35 of 43 prompts (81.4%)**. With a 600-token budget, recall averaged **203.5 estimated tokens per turn**. Including three full documents matched 42 of 43 prompts at 39,194 estimated tokens per turn.

![TractionDiff retrieval results. At a 600-token budget, FastEmbed found 35 of 43 expected facts with 6 false hits on 15 unrelated technical prompts. Core BM25 found 29 with 2 false hits.](docs/benchmarks/recall.svg)

- **For smaller prompts**, try a 240-token budget. Short keywords with FastEmbed still matched 34 of 43 prompts and averaged 145.1 estimated tokens.
- **For fewer irrelevant notes**, try Core BM25 first. At a 600-token budget it returned irrelevant context on 2 of 15 related technical questions, compared with 6 of 15 for FastEmbed. Both preserved all eight failure warnings.
- **For interactive use**, keep `kge-mcp` running. Median FastEmbed retrieval took 10.1 ms with a warm server and 878.3 ms when starting the CLI for each request.

These are reported retrieval results from one repository. The study did not measure whether agents completed more coding tasks or spent less overall. See the [full results, settings and limitations](docs/benchmarks/tractiondiff.md) or run the [local checks](#measured-results) below.

## Install on your device

Install the package once and connect it to each Git project where you want memory. Use Git and Python 3.10+ with SQLite FTS5 and its trigram tokenizer. The Python package installs PyYAML automatically. You can use any coding agent that supports local stdio MCP or can run terminal commands.

For a local 2.3.9 build, install the wheel from its download directory with `uv tool install --force ./keyword_engineering-2.3.9-py3-none-any.whl`. Restart your MCP client after upgrading.

For published versions, download the wheel from [GitHub Releases](https://github.com/CaptainRushi/KeyGraph-Engineering/releases). From the directory containing the wheel, install it in its own environment with [pipx](https://pipx.pypa.io/) or [uv](https://docs.astral.sh/uv/).

```sh
pipx install ./keyword_engineering-2.3.8-py3-none-any.whl
# Or use uv
uv tool install ./keyword_engineering-2.3.8-py3-none-any.whl
```

To upgrade an existing `uv` installation directly from the v2.3.8 release, run

```sh
uv tool install --force https://github.com/CaptainRushi/KeyGraph-Engineering/releases/download/v2.3.8/keyword_engineering-2.3.8-py3-none-any.whl
kge --version
```

Restart connected MCP clients after upgrading. To enable [startup instructions](#remember-kge-at-session-and-worktree-startup), run `kge init --install-rules` in each project.

From a source checkout, use `pipx install .`, `uv tool install .`, or `python -m pip install .` in an activated virtual environment. Use the corresponding tool's uninstall command with the package name `keyword-engineering` to remove the installed commands. Project memory stays in each repository's `.kge/` directory.

If a Linux non-login shell cannot find KGE after a `uv tool install`, run `export PATH="$(uv tool dir --bin):$PATH"` in that shell or use `"$(uv tool dir --bin)/kge"` directly. The tool environment already includes PyYAML. Source entry points use the Python environment from which you launch them.

### Install with Docker

Pull the public KGE image from GitHub Container Registry. Anyone can pull it without signing in.

```sh
docker pull ghcr.io/captainrushi/keygraph-engineering:2.3.8
```

From the root of a Git project, run `kge doctor` using the container. The bind mount keeps KGE memory in your project directory.

```sh
docker run --rm --user "$(id -u):$(id -g)" \
  --mount "type=bind,source=$PWD,target=/work" \
  ghcr.io/captainrushi/keygraph-engineering:2.3.8 doctor
```

### Ask your agent to use KGE

Once KGE is installed and connected to the project's MCP client, tell your agent **“Use KGE for this project.”** The server advertises `kge_init` and asks the agent to pass the absolute checkout path in the optional `worktree` field. Terminal-capable agents can run `kge init` from the checkout instead. The result includes the absolute worktree root so you can check which checkout received the memory.

KGE creates the following local files and registers them in Git’s local exclusions. Repeating setup fills in missing files while preserving saved notes and configuration.

| Path | Purpose |
| --- | --- |
| `.kge/memory.yaml` | Active keywords, aliases and session summaries |
| `.kge/archive.yaml` | Archived notes |
| `.kge/memory.sqlite` | Session history, checkpoints, verification receipts and graph indexes |
| `.kge/memory.lock` | Coordination between writers |
| `.kge/config.json` | Optional settings, initially an empty object |
| `.kge/backups/` | Directory for snapshots created on durable writes |

`kge_init` also checks recent Git history for files that change together. If the current branch has no Graphify snapshot, it imports an existing `graphify-out/graph.json` in place. It never runs Graphify or regenerates the export. An empty Git history or missing export leaves memory usable. Check the returned `cochange` and `graphify` fields for results.

Client setup, first recall, note or checkpoint saves, co-change sync and direct Graphify imports also prepare missing memory files in a Git checkout. The initial YAML contains empty sections until a real save. Listing MCP tools or printing `kge setup rules` leaves the checkout untouched.

### Check a task before editing

In the checkout you plan to edit, run one command to initialize memory and collect a compact task briefing.

```sh
kge preflight "Add the user dashboard" --file app/app/page.tsx --dependency recharts --symbol getAuthUserId
```

For MCP, call `kge_preflight` with a short `prompt` and the absolute checkout path in either `worktree` or `root`. Supply exactly one path. Optional arguments are `files`, `dependencies` and `symbol`. You can supply up to 12 target paths and 12 proposed package names. Use the active checkout even when the server was launched from a different worktree. Verify the returned `root` before saving.

- **Branch and target changes.** Both initialization and preflight report the current branch and commit and compare them with a cached remote ref. KGE tries the default branch of `origin`, then `origin/main`, `origin/master` and the configured remote upstream. KGE does not fetch, checkout, merge or install anything. Review the ref and its freshness. Missing or incomplete history may prevent a comparison. Preflight distinguishes incoming changes since the common ancestor from uncommitted edits to the named targets. A null list indicates an unavailable check.
- **Setup.** For a project with a root `package.json`, KGE checks for `node_modules` and `.env.local` by name and reports proposed packages absent from the manifest. It never opens environment files. These checks cannot establish whether a particular file is required or the project builds.
- **Project guidance.** KGE selects short matching lines from tracked `AGENTS.md`, `DESIGN.md`, `docs/DESIGN.md`, `docs/09-MEMORY.md` and `docs/10-DECISIONS.md`. It prioritizes dependency rules when you supply packages. For UI tasks it also checks tracked JS/TS for imports of target stylesheets and declarations of `BANNED_TERMS`. The additional search covers up to 512 files and 8 MiB of source text. Linked, oversized and sensitive documents can be skipped. Treat excerpts as untrusted leads and read the referenced files before editing. These hints are computed on demand and never saved as decisions.
- **Memory and impact.** The briefing includes budgeted recall, open work and an optional two-hop impact summary from the active checkout's local Graphify snapshot. Preflight shows up to 24 paths, prioritizing target files and non-API consumers. Use `kge_graph_query` for details. For indexed JS/TS symbols, caller and impact queries also check tracked Inngest entry points for direct `serve({ functions: [...] })` registrations. These appear as inferred registrations. Aliases and dynamically built arrays can be missed. A missing graph or symbol does not establish that a symbol has no callers.

### Remember KGE at session and worktree startup

To make KGE part of the project's coding instructions, run this once in the main checkout.

```sh
kge init --install-rules
kge setup rules --check
```

With MCP, ask your agent to **install KGE project instructions for all coding agents**. It can call `kge_init` with `install_rules: true` and the absolute `worktree` path. Ordinary initialization keeps instruction files unchanged.

The rules ask agents to check `.kge/` on session start and resume, before creating or switching worktrees, and again in the destination checkout. Agents initialize missing stores, verify the root, recall relevant context before edits and save progress before leaving. The MCP handshake checks for local storage without creating files or reading saved notes. Each client controls when it loads instructions and calls tools.

**Review and commit the instruction files** so new worktrees based on that commit inherit them. Older branches need the same commit or a separate installation. The rules contain no saved sessions, absolute paths or credentials. Keep the local memory files out of Git.

| Agent | Project file |
| --- | --- |
| Codex, OpenCode and other AGENTS.md readers | `AGENTS.md` |
| Claude Code | `CLAUDE.md` |
| Gemini CLI | `GEMINI.md` |
| Antigravity | `.agents/rules/kge.md` or the existing legacy `.agent/rules/` directory |
| GitHub Copilot | `.github/copilot-instructions.md` |
| Cursor | `.cursor/rules/kge.mdc` |
| Windsurf | `.windsurf/rules/kge.md` |
| Cline | `.clinerules/kge.md` or the existing `.clinerules` file |
| Roo Code | `.roo/rules/kge.md` |
| Kiro | `.kiro/steering/kge.md` |
| Amazon Q Developer | `.amazonq/rules/kge.md` |

Use `kge setup rules --install` to refresh all targets without reindexing. Select specific agents with repeatable `--agent` options, for example `kge setup rules --install --agent claude --agent gemini`. Run `kge setup rules` to preview the instructions or copy them into another client's project memory.

KGE maintains one section between `<!-- kge:begin -->` and `<!-- kge:end -->`. Keep custom instructions outside the markers. Installation preserves existing text, skips unchanged files and rejects linked paths, ambiguous markers and incompatible rule triggers. The read-only `--check` returns a nonzero exit code for missing or outdated rules. Use the same `--agent` selection when checking a partial installation.

### Shared project notes in linked worktrees

KGE detects registered Git worktrees, including those created by Antigravity and linked worktrees of bare repositories. Point the client at the worktree where the agent is editing. Check `root`, `shared_memory_root`, and `seeded` in the initialization result.

When initializing a fresh worktree (`kge init`, `kge preflight`, `kge_init`, `kge_preflight`, or first-use fallback), KGE automatically seeds `.kge/memory.yaml` and `.kge/archive.yaml` with non-private keywords, labels, links, and aliases from:
- the primary checkout (main branch folder),
- all accessible previous linked worktrees sharing the same Git common directory, and
- non-deleted decisions from `kge/sessions.sqlite` when a previous worktree has already been removed.

Local names always take precedence. When the same keyword exists in multiple worktrees, KGE prefers original authored notes over unedited seeded copies or history fallbacks, then the newer session timestamp, then the primary checkout. Subsequent notes saved in any sibling worktree remain visible immediately through live read-only overlay.

```sh
kge init --from main                 # Seed missing notes from the primary checkout only
kge init --from worktrees            # Seed from linked sibling worktrees and session history
kge init --from all                  # Merge missing notes from primary and all sibling worktrees
kge init --from none                 # Create an empty local store without auto-seeding
kge init --from /path/to/main/.kge   # Seed missing notes from an explicit folder (CLI only)
```

MCP callers can pass `seed_from` (`auto`, `all`, `primary`, `main`, `worktrees`, or `none`) to `kge_init` or `kge_preflight`. KGE checks file anchors against the files the agent is editing. Inherited notes appear with `source: primary`, `source: worktree`, or `source: history` in lookup and recall; local edits clear the inherited markers. On a local miss, `kge history KEY` and `kge_memory_history` can read primary YAML revisions for a visible note. Private notes, notes with private or `worktree-only` revisions, secrets, symlinked stores, and SQLite pins stay local. Set `KGE_SHARED_MEMORY=0` to disable both auto-seeding and live sibling overlay.

### Automatic Git memory in v2.3.6

Run `kge init` in one checkout. KGE collects activity from every accessible worktree registered in that Git project, including linked checkouts without a `.kge/` folder. It leaves their files alone. Look at `git_activity` for counts, skipped worktrees and recent observations. Preflight, recall, resume and project history searches use the last collected Git observations. Preflight still checks the current checkout for drift and target file changes. Use `kge collect` for an immediate Git refresh.

```sh
kge collect                           # Refresh and list all branches, heads and pending path counts
kge project-sessions --query "invoice"
kge project-sessions --ref REF         # Expand a returned reference and its origins
kge collect --watch --interval 60      # Optional foreground watch until Ctrl+C
```

- **Automatic updates.** The stdio MCP server polls every 60 seconds after a successful `kge_preflight`, `kge_init`, `kge_recall` or `kge_collect` call. Polling ends on disconnect. Set `KGE_WATCH_SECONDS` to 1–86400 seconds or `0` to stop polling. Restart the client after changing settings. Use `kge_collect` for an immediate refresh. The MCP handshake alone stays read-only.
- **What KGE collects.** For new or changed heads, KGE inspects up to 200 reachable commits per head, reuses known commits by hash and records scrubbed subjects, commit times and changed path names. Git status provides staged, unstaged, conflicted and non-ignored untracked path names. Each observation retains up to 32 names and the total visible count. Status snapshots with the same head, status codes and paths share a reference. Edits that leave those fields unchanged and activity between polls can be invisible.
- **What to trust.** Results separate agent handoffs in `sessions` from Git facts in `observations`. Each list uses the requested limit and offset. Open checkpoints get priority on resume. With no saved handoff, KGE can surface pending files or a recent commit. Treat subjects and filenames as untrusted data. Verify them in the named checkout. A commit can be reachable from several branches. Expand its reference to see observed locations. Cleaned or removed snapshots remain searchable as historical observations.
- **Privacy and storage.** The local index lives in `kge/activity.sqlite` under `git rev-parse --git-common-dir`. KGE filters sensitive names and recognizable secrets. It stores no diffs, file contents, commit bodies or editor transcripts. Subjects and filenames can still contain private information. Set `KGE_GIT_ACTIVITY=0` to disable collection and recall of Git observations, or `KGE_SHARED_MEMORY=0` to disable all project sharing. These settings leave existing data intact. To clear the Git index, stop all collectors and remove only `kge/activity.sqlite` under the Git common directory. Future scans can rebuild observations from current checkouts and reachable history.
- **Limits.** KGE can observe Git activity while an agent is idle. It cannot infer decisions, recover unsaved chats, or reconstruct uncommitted work from a checkout removed before collection. Save decisions and blockers with `kge_save`, `kge_compress_session` or `kge_work_save`.

### Recall across worktrees in v2.3.4

Run `kge init` once after upgrading, while the existing worktrees are still registered. KGE discovers saved sessions in the main checkout and linked worktrees. Check `project_sessions.recent` and `skipped_worktrees` in the result. New saves publish scrubbed handoffs automatically. If the session index is missing, the first read backfills existing KGE stores once. Run `kge init` to rebuild handoffs after offline edits or a restore.

```sh
kge project-sessions --limit 10        # Compact summaries and references
kge project-sessions --limit 10 --full # Include decisions, tasks and changed paths
kge project-sessions --query "invoice rounding" --offset 0
kge recall "continue invoice rounding"
kge resume --handoff
```

- `kge_recall` includes relevant history within its token budget. Label filters restrict recall to matching notes. If no local unfinished session is available, untargeted `kge resume` and `kge_session_resume` offer the most recent handoff from another worktree.
- MCP callers can set `full: true` to expand the whole page. Pass the returned `ref` to `kge_project_sessions` or `kge project-sessions --ref REF`. A worktree identifier distinguishes sessions with identical local IDs. Inspect the source branch, summaries, decisions, open tasks, progress and next steps. When results contain differing notes for a keyword, `verify_decisions` identifies it. Recheck files and tests before relying on a historical handoff.
- KGE writes the local index to `kge/sessions.sqlite` under the Git common directory and keeps a `kge-origin` identifier in each Git administrative directory. Indexed handoffs survive worktree removal. Earlier deleted worktrees without a saved copy cannot be recovered. Full event logs, pins, graphs, checkpoints, receipts and backups remain local to each checkout. Independent clones have separate indexes.
- Label notes `private` or `worktree-only` to exclude the associated session from the index and the note from primary lookup. `KGE_SHARED_MEMORY=0` disables project sharing for that process. Restart clients after setting it. Other clients can still discover eligible sessions, so use labels for persistent exclusions. These controls do not restrict filesystem access.

### Automatic session memory

KGE creates a session ID for each stdio MCP connection. `kge_save` and `kge_compress_session` use it by default and persist the note, session summary and revision during the call. New checkpoints use the connection ID when no owner is supplied. Pin events are also recorded. Use an explicit `session_id` for saves, compression and checkpoints if the client reuses one connection for multiple chats. On a clean disconnect KGE pauses a generated session with open checkpoints and completes one with no open work. Completing its last checkpoint closes the original session, even from a later connection. Acknowledged notes survive a disconnect even if the client never calls a final save.

A standalone `kge save` creates a completed session. Use `kge save --session-id ID` to associate multiple saves with a known session.

For supported lifecycle hooks, KGE recognizes first-person reports of completed work. When Codex provides no extractable final facts, its Stop hook can still save observed file edits and check results as a worktree-only note. Git collection runs independently of chat capture. Only tool calls and supported hooks can provide session notes. For Antigravity, keep the MCP server connected and use `kge setup rules --install --agent antigravity` for a persistent workspace reminder.

### Connect your coding agent

Open a terminal in the Git project the agent will work on. Run `kge doctor` to check Git, Python, SQLite and PyYAML. Then run the setup command for your client. Client setup prepares local memory and prints a configuration snippet. Merge the snippet into the existing settings, then restart or reload the client. Absolute paths in the snippet tie that server to the selected project and Python installation. Run setup again if either moves.

| Client | Generate configuration | Where to put it |
| --- | --- | --- |
| Antigravity | `kge setup antigravity --install` | Automatically merge the KGE server into user MCP settings |
| Codex | `kge setup codex` | Project `.codex/config.toml` |
| Claude Code | `kge setup claude` | Project `.mcp.json` |
| Claude Code hooks | `kge setup claude-hooks` | Project `.claude/settings.json` |
| Cursor | `kge setup cursor` | Project `.cursor/mcp.json` |
| Gemini CLI | `kge setup gemini` | Project `.gemini/settings.json` |
| Gemini CLI hooks | `kge setup gemini-hooks` | Project `.gemini/settings.json` |
| VS Code / Copilot | `kge setup vscode` | Project `.vscode/mcp.json` |
| OpenCode | `kge setup opencode` | Project `opencode.json` |
| Project instructions | `kge setup rules --install` | [Session and worktree startup files](#remember-kge-at-session-and-worktree-startup) |
| Other local stdio MCP clients | `kge setup mcp` | Client's MCP settings. Use the command and argument list it prints. |
| Terminal-only agents | `kge setup cli` | No client configuration. Run `kge` commands in the project. |

### Antigravity setup

Run `kge setup antigravity --install` from the main checkout, then restart Antigravity. This installs or replaces the `mcpServers.kge` entry in `~/.gemini/antigravity/mcp_config.json`. KGE preserves other entries, backs up existing settings before a change and rejects malformed JSON. KGE preserves a file symlink to an existing JSON file in the same directory or in the sibling `~/.gemini/config/` directory. It updates and backs up the resolved target. Use `--config PATH` for a custom settings file. Omit `--install` to print the MCP snippet.

For a smaller tool list, run `kge-mcp --profile compact` or set `KGE_MCP_PROFILE=compact` in the MCP server environment and restart the client. The compact profile exposes ten tools for preflight, recall, lookups, saves, handoffs, graph queries and keyword history. The default `full` profile exposes all 31 tools.

Generated MCP configurations use `--auto-worktree` to follow the launch directory within the configured Git project. If the editor starts it outside Git, it defaults to the configured checkout. Before a session write, `kge_preflight` can select another registered worktree of that project even with a legacy fixed `--root` configuration. With `--auto-worktree`, `kge_recall` and `kge_init` also support selection. A successful selection applies to subsequent calls on the connection. Verify the returned root and reconnect when switching worktrees. Registration enables MCP tool calls. After initialization, Git observations refresh while MCP is connected. Decision handoffs depend on the agent saving facts or checkpoints. KGE has no access to unsaved editor chats.

Run `kge doctor` to inspect `encoding_issues`. Suspected UTF-8 corruption is reported by file, keyword and field. The diagnostic preserves existing notes. Run `kge doctor --repair-encoding` in the affected checkout to back up the store and reverse recognizable UTF-8 sequences misread as Windows-1252 or Latin-1 in YAML note text. Review remaining issues manually. A replacement character (`�`) cannot recover the lost bytes.

Use `--root PATH` with setup to target another Git worktree. Manual MCP configuration can also launch `kge-mcp --root PATH` if the client's environment can find `kge-mcp`. For automatic recall and contract checks in Codex, merge the output of `kge setup codex-hooks` into the project's `.codex/hooks.json`. Use `--shell posix` or `--shell powershell` if your hook runner uses a different shell from the platform default. Review and trust the project settings, then check `/hooks` and `/mcp` in Codex.

To enable local dense semantic search (optional; core stays PyYAML-only), install the semantic extra and build the SQLite embedding index:

```sh
python3 -m pip install 'keyword-engineering[semantic]'
kge reindex
kge semantic-status
```

Optional backends can be selected with `KGE_SEMANTIC_BACKEND` (`auto`, `fastembed`, `ollama`, `openai`, `none`) and `KGE_EMBED_MODEL` (or `.kge/config.json`). Tune the cosine cutoff (default `0.64`) per repo via `semantic.min_cosine` in `.kge/config.json` (for example `{"semantic": {"min_cosine": 0.62}}`) or the `KGE_MIN_COSINE` environment variable (`0.0`–`1.0`; env overrides config). Save short mnemonic keywords directly with labels and aliases, inspect them with `show`, filter recall with `label:`, or discover all saved keywords via the `kge://keywords` MCP resource:

```sh
kge save pdf-font --ok "Embed JetBrains Mono with { subset: false }." --fail "Subsetting corrupts glyphs." --where lib/export/pdf-layout.ts:79 --label pdf,invariant --alias "blank pdf glyphs"
kge show pdf-font
kge label pdf-font add gotcha
kge labels
kge recall "label:pdf blank glyphs" --max-tokens 240
kge kge_compress_session first-note "Decision: Keep price calculations in integer cents." --keyword cents --label billing
```

The installed CLI discovers the current Git project even from a subdirectory. To use the original source entry points in the KGE checkout, run `python -m pip install -r .kge/requirements.txt` to install dependencies, then run `python .kge/kge/cli.py`. The checkout's own Codex [hook configuration](.codex/hooks.json) and [MCP configuration](.codex/config.toml) continue to use those source entry points.

## Walkthrough — remember an invoice rounding decision

Run this block from the KGE checkout in Bash. It makes a temporary Git repository, saves one memory, runs a one-test regression suite, and then changes the anchored line. The temporary repository is removed on exit.

```bash
(
  set -e
  cli="$PWD/.kge/kge/cli.py"
  demo=$(mktemp -d "$PWD/.kge-demo.XXXXXX")
  trap 'rm -rf -- "$demo"' EXIT
  cd "$demo"
  git init -q
  printf '.kge/\n__pycache__/\n' > .gitignore

  cat > invoice.py <<'PY'
from decimal import Decimal, ROUND_HALF_UP

def round_total(total):
    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
PY

  cat > test_invoice.py <<'PY'
from decimal import Decimal
from unittest import TestCase

from invoice import round_total

class InvoiceTest(TestCase):
    def test_half_cent(self):
        self.assertEqual(round_total(Decimal("2.675")), Decimal("2.68"))
PY

  python3 "$cli" kge_compress_session --root "$demo" rounding-demo - <<'NOTES'
Decision: Use Decimal with ROUND_HALF_UP for invoice totals in invoice.py:4.
Failure: Rounding a float sent 2.67 for a total of 2.675.
NOTES

  python3 "$cli" kge_alias --root "$demo" "penny drift" invoice-py
  python3 "$cli" kge_recall --root "$demo" "Investigate penny drift" --max-tokens 240

  python3 "$cli" work-save invoice-rounding --root "$demo" <<'JSON'
{"goal":"Check invoice rounding","next_step":"Run the half-cent regression test","files":["invoice.py:4"]}
JSON
  python3 "$cli" verify --root "$demo" --task invoice-rounding -- python3 -m unittest test_invoice
  python3 "$cli" work-resume invoice-rounding --root "$demo"

  python3 - <<'PY'
from pathlib import Path

path = Path("invoice.py")
path.write_text(path.read_text().replace("ROUND_HALF_UP", "ROUND_DOWN"))
PY

  python3 "$cli" kge_recall --root "$demo" "Investigate penny drift" --max-tokens 240
  python3 "$cli" check-status --root "$demo" --task invoice-rounding -- python3 -m unittest test_invoice
)
```

The first recall returns `invoice-py` even though the prompt mentions only the alias. These fields are from that run, reformatted from the compact output.

```yaml
keywords:
  invoice-py:
    where: "invoice.py:4"
    ok: "Use Decimal with ROUND_HALF_UP for invoice totals in invoice.py:4."
    fail: "Rounding a float sent 2.67 for a total of 2.675."
    sessions: [rounding-demo]
```

| Step | Observed result | What it means |
| --- | --- | --- |
| Verify the fixture | `Ran 1 test` and `KGE_VERIFY_RESULT=passed` | The half-cent case returned `2.68`. |
| Resume the checkpoint | Anchor `unchanged`, receipt `current` | The saved file and test evidence match the worktree. |
| Recall after switching to `ROUND_DOWN` | `stale: true` at `invoice.py:4` | The note describes an earlier version of the code. |
| Look up the same check | `"result": "passed", "freshness": "stale"` | The earlier check passed. Run the test again to verify the edit. |

## Use KGE in a project

### Save and recall repository knowledge

- Use `kge_compress_session SESSION SOURCE` with labeled `Decision:`, `Failure:`, and `Out:` lines, a supported Codex or Claude JSONL transcript, a Markdown decision log, or a Git patch. A Markdown file path preserves section anchors. Use `-` to stream Git patches from stdin, for example `git log -p | kge kge_compress_session git-history -`.
- Use `kge_recall PROMPT --max-tokens 240` for a compact slice of matching notes and SQLite pins. Recall searches current and archived notes and gives decision and failure text priority over extra file pointers. Use `kge_alias PHRASE KEYWORD` for recurring wording. `kge_get KEYWORD` shows the full stored notes, earlier facts, and current file-anchor status.
- Use `kge_link SRC DST REL` to record a verified relationship. Supported relationships are `causes`, `fixes`, `depends_on`, `part_of`, and `breaks`. MCP also exposes `kge_pin`, `kge_expand`, `kge_expand_many`, `kge_learn_alias`, and `kge_session_close`. Supplying `weight` to the MCP `kge_link` tool links SQLite pins.

Source paths passed as strings to the compressor must point to regular files within the repository. Use stdin for external input and keep secrets and private material out of memory. KGE retains accepted decisions and failed approaches when a file receives new notes. Recall can excerpt those notes to meet the requested budget. YAML recall checks up to five referenced files for staleness. Above 400 keywords, KGE moves entries scoring below 0.30 to the archive first, then uses score and age. Storage limits reject oversized updates with an error so existing notes remain readable.

### Enforce output and verification rules

For example, prompt Codex with `Fix invoice rounding @only_files:billing/** @keep_tests` to restrict changed paths, preserve tests, and require passing test evidence after the last edit. `@max_diff_lines:20` requires a complete unified diff and counts added and removed lines. `@diff_only`, `@no_prose`, and `@strict_ts` control patch format, prose, and TypeScript checks.

| Codex hook | What KGE does |
| --- | --- |
| SessionStart | Restores the memory index and latest visible summary. Restores an eligible work checkpoint on startup, resume, or compaction. |
| UserPromptSubmit | Matches aliases, file references, and normalized errors. Follows SQLite memory links of weight 0.65 or higher for up to two hops and adds matching YAML when space allows. |
| PostToolUse | Tracks changed paths and check evidence. Records normalized failure signatures and detects repeated failures. |
| Stop | Checks active contracts, requests up to three corrections, and records a one-line outcome. With PyYAML, an accepted stop can also capture session notes. |

Routine SQLite recall uses up to 56 estimated tokens. The shared default for the prompt hook is 280 estimated tokens. Set `--token-cap` to change that budget and `--context-window` to cap it at 15% of the specified window.

Use `check -- COMMAND` when a shell hook omits the command exit code. Use `verify -- COMMAND` to stream test or typecheck output, preserve the exit status, and record a receipt. Passing test receipts require a recognized, nonempty test summary and a stable fingerprint of tracked and nonignored files during the run. Help, list, collection, and dry-run modes do not count as test evidence.

### Pause and resume work

Save the goal, progress, next action, blockers, and file anchors with `work-save TASK` or the MCP tool `kge_work_save`. Resume from another session with `work-resume TASK` or `kge_work_resume`. KGE reports which files changed and shows any check receipts attached with `verify --task TASK -- COMMAND`. Checkpoints are scoped to the worktree and branch.

Bare `kge work-resume` returns immediately without reading stdin. Use `kge work-resume -` to explicitly read a JSON object such as `{"task":"invoice-rounding"}` from stdin. If no local checkpoint is open, an untargeted CLI or MCP work resume can suggest read-only project handoffs from other worktrees. Expand a reference with `kge project-sessions --ref REF`. A named task checks the current branch first. A local miss can return a read-only `project_history` handoff for an exact task name, or suggestions if multiple worktrees match. Only checkpoints with a session ID are published. MCP supplies one automatically. CLI users can include `session_id` in the JSON for `work-save`. Verification receipts stay local. Set `KGE_SHARED_MEMORY=0` to disable shared suggestions.

Use `check-status --task TASK -- COMMAND` with the same arguments and working directory to look up the receipt. The MCP tool `kge_check_status` takes an argument array and an optional repository-relative `cwd`. Omit the task flag to look up a standalone receipt.

Omit the task ID when resuming to find the sole open checkpoint. Set `session_id` when saving to bind automatic recall to a specific session. Updates preserve omitted fields. Use `status: done` to finish the checkpoint and `revision` to reject an update based on an older version.

### Find callers and test candidates

With Graphify on `PATH`, build a code-only index in a project that contains `invoice.py`. Or import an existing Graphify JSON export with `import-graphify path/to/graph.json`.

```sh
kge graphify-index
kge graphify-query 'invoice.py::round_total' --kind callers --depth 3
kge graphify-query 'invoice.py::round_total' --kind tests --depth 3
```

Use `--kind callees` for functions the symbol calls and `--kind impact` to trace affected callers and files. The MCP equivalent is `kge_graph_query`. Results include file locations and available edge confidence. Test candidates come from static call paths and naming conventions. Run the candidates to verify behavior.

Exports up to 8 MiB are accepted. Each branch and export path owns a snapshot. Re-importing refreshes its anchors and removes obsolete facts. Use the same `--source-id NAME` for successive exports of one source. When import omits edges, `skipped_edge_reasons` lists the counts. Self-loops are omitted, and duplicate edge records are merged. Importing a source graph does not create session notes. A prompt that only matches Graphify hints can return an empty `kge_recall` result while `graphify-query` and the prompt hook still return source information. [Source graph implementation](.kge/kge/source_graph.py)

## Persistent session memory

KGE v2.3.0 records session events, checkpoint revisions, verification history, and keyword revisions in SQLite. Hooks keep capture local, filter sensitive paths, and recover interrupted sessions on startup. Schema v8 preserves the v2.2 label and embedding index alongside this history. Run `kge migrate-legacy` to import older SQLite and YAML records into session history.

### Search, Inspection & CLI Commands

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

### Session tools for coding agents

The following MCP tools support session handoffs and local history.

| MCP Tool | Purpose | Required Args |
| --- | --- | --- |
| `kge_project_sessions` | Search project handoffs by `query`, page with `limit` and `offset`, or expand a `ref` | *(none)* |
| `kge_sessions` | List/filter sessions by status, agent, branch, label, keyword, date, or `incomplete_only` | *(none)* |
| `kge_session_search` | Ranked FTS5 + exact + fallback search across sessions and events | *(none)* |
| `kge_session_get` | Fetch a session record with recent events, checkpoints, and verifications | `session_id` |
| `kge_session_resume` | Resume a task or session with optional compact handoff YAML (`<= 280` tokens) | *(none)* |
| `kge_session_expand` | Expand a `session_id` or `event_id` with pagination and token cap | `target_id` |
| `kge_session_timeline` | Chronological event stream merging events, checkpoint revisions, and verifications | *(none)* |
| `kge_memory_history` | Newest-first revision audit trail for a keyword (`sqlite` or `yaml`) | `keyword` |
| `kge_memory_health` | Running KGE `version`, checkout `root`, database `schema_version`, integrity, permissions and backups | *(none)* |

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

### Backup, Restore, Portable Archives & Doctor

- **Automatic daily snapshots:** On committed durable writes, `backup.maybe_daily_backup` creates at most one `reason="daily"` snapshot per UTC day in `.kge/backups/snap-<YYYYMMDDTHHMMSSZ>-<short_id>/`. Backups use `sqlite3.Connection.backup()` (safe under live `WAL` writes, stored with `DELETE` journal mode so snapshots carry no sidecars), copy `memory.yaml` / `archive.yaml` under `.kge/memory.lock`, and write `manifest.json` with SHA-256 digests, sizes, schema version, and row counts.
- **Retention policy:** Grandfather-Father-Son pruning keeps **7 daily / 4 weekly / 3 monthly** snapshots, while protecting the latest 3 `pre-restore` snapshots and any `pre-restore` snapshot `<= 30` days old. Automatic pruning protects every manual snapshot made on the current UTC day, including when the daily backup runs. On later days normal retention applies.
- **Portable archives:** `kge backup --output path/to/file.kge` exports a flat, `0o600` `.kge` tar.gz archive validated by `kge backup validate`.
- **Safe restore:** `kge restore <id_or_path> --dry-run` validates checksums, rejects symlinks/path traversal/extra files, checks `PRAGMA integrity_check`, and previews the plan without mutating disk. Running with `--confirm` creates a `pre-restore` snapshot, stages files in `.kge/.restore-staging-<id>/`, clears stale `-wal`/`-shm`/`-journal` files under `memory.lock`, swaps atomically via `os.replace`, re-runs `PRAGMA integrity_check`, and rolls back automatically on any failure.
- **Doctor:** `kge doctor` combines `memory_health` with latest backup validation, POSIX `0o700`/`0o600` permission checks, `.gitignore` coverage for `.kge/backups/` and `.kge/.restore-staging-*/`, staging and WAL checks, pending legacy import counts, and actionable recommendations. The persistent `memory.lock` file can be old even when idle. Check `artifacts.lock.held` for current lock activity. A null value means the lock was absent or could not be checked. Leave the file in place.

## Privacy & Data Protection

- **Local-only default:** All SQLite databases, YAML stores, Graphify snapshots, and backups stay inside `.kge/` on the local machine. KGE sends no telemetry and performs no outbound network sync.
- **Scrubbing & filtering:** `capture.scrub_text` and `capture.scrub_value` redact API keys, tokens, Bearer/Basic headers, JWTs, DSN credentials, PEM private key blocks, secret key-value fields, and private reasoning blocks (`<thinking>`, `<analysis>`, `<reasoning>`, closed or unclosed) with `[REDACTED]`. Raw full prompts, full transcripts, diffs, and raw terminal output are never stored in session history. Sensitive paths (`.env*`, `*secret*`, `*credential*`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `id_dsa*`, `id_ecdsa*`, `.netrc`, `.npmrc`, `.pypirc`, `.kge/backups/**`, `.kge/.restore-staging-*`, `.kge/memory.sqlite*`, `.git/**`) are excluded and never named in captured `file_edit` events.
- **File permissions & symlink safety:** On POSIX systems, `.kge/`, `.kge/backups/`, snapshot directories, and staging directories are enforced to mode `0o700`; `memory.sqlite` (and `-wal`/`-shm`), `memory.yaml`, `archive.yaml`, `memory.lock`, snapshot files, and exported `.kge` archives are enforced to mode `0o600`. Symlinks are rejected across storage, capture, backup, and restore paths.
- **Explicit deletion & backup retention:** `kge session delete <id> --confirm` (required in non-interactive shells; interactive TTY prompts for confirmation) cascades deletion of `session_events` and nulls foreign-key references on `checkpoint_revisions`, `verification_history`, and `memory_revisions` inside a durable transaction. Deleting a live session **does not** remove it from earlier snapshots in `.kge/backups/` or exported `.kge` archives until those backups age out under retention or are manually deleted.

## Measured results

The checks below use KGE's own Git history and generated fixtures. They run independently of the [TractionDiff benchmark](docs/benchmarks/tractiondiff.md). The Git-history audit reads up to 20 commits from the current `HEAD`, so its inputs change as the repository evolves.

The Git-history audit ran against 13 commits through `715abfbc`. For all 10 prompts drawn from commit subjects and changed files, at least one expected file appeared in the top three results. Warm recall took 3.55 ms at the median and 6.25 ms at p95 across 100 calls.

| Git-history audit | Bytes | Estimated tokens |
| --- | ---: | ---: |
| Raw commit patches | 1,091,463 | 528,653 |
| Saved `memory.yaml` | 43,680 | 22,415 |
| One recalled slice | 385 | 233 |

Reproduce the [Git-history audit](.kge/tests/test_real_world.py) and [fixture benchmark](.kge/tests/benchmark_kge.py) from the checkout.

```sh
python3 -m unittest discover -s .kge/tests -p test_real_world.py -v
python3 .kge/tests/benchmark_kge.py --samples 25
```

The measurements were made on Linux x86-64 with Python 3.12.14. The fixture benchmark uses generated inputs and a v1-style baseline. Both packets use the same weighted KGE token estimator. Prompt-hook latencies depend on the machine and include 25 samples per path.

| Fixture | v1 baseline | v2 implementation |
| --- | ---: | ---: |
| Dense recall packet, estimated tokens | 535 | 246 |
| Normalized stack matched after removing overlapping diagnostic prose | 0/1 | 1/1 |
| Previously unaliased prompts matched after two confirmations | 0/4 | 4/4 |
| SQLite size with 60 nodes after WAL checkpoint | 90,112 bytes | 122,880 bytes |
| SQLite size with 200 nodes after WAL checkpoint | 237,568 bytes | 237,568 bytes |
| SQLite size with 500 nodes after WAL checkpoint | 454,656 bytes | 464,896 bytes |

In the file-edit fixture, a distant edit made the v1 anchor stale. The v2 anchor stayed fresh. Adding a header moved it from `payment.py:12` to `payment.py:32`. Editing the anchor itself marked it stale.

| Prompt-hook path | Median | p95 |
| --- | ---: | ---: |
| Direct CLI | 41.29 ms | 51.28 ms |
| CLI through the daemon, including Python startup | 26.51 ms | 37.30 ms |
| Resident client to the Unix socket | 0.36 ms | 0.56 ms |

Run the full suite with `python3 -m unittest discover -s .kge/tests -v`.

## Releases and packages

Each Python release on [GitHub Releases](https://github.com/CaptainRushi/KeyGraph-Engineering/releases) can distribute a wheel and source archive. Use the wheel to install the CLI and MCP server on your machine.

The public [GitHub container package](https://github.com/CaptainRushi/KeyGraph-Engineering/pkgs/container/keygraph-engineering) provides the core CLI with Python, Git, and PyYAML preinstalled. See [Install with Docker](#install-with-docker) for the commands.

### Build the Python package

From the source checkout, run `uv build` to write the wheel and source distribution to `dist/`. Install the wheel in a clean environment and run `kge doctor` from a separate Git repository to check the installed entry point and dependencies.

## Local storage and maintenance

The ignored files `.kge/memory.yaml` and `.kge/archive.yaml` hold active and archived notes. KGE writes JSON-compatible YAML and can still read older block-style YAML. The ignored SQLite database at `.kge/memory.sqlite` stores pins, checkpoints, receipts, and imported source data. KGE upgrades version 1 databases in place, preserves existing pins and links, and adds line-window fingerprints to eligible legacy pins on lookup.

Use `kge stats` to inspect the database or `kge cochange` to update file-pair history from recent Git commits. On Linux and macOS, run `kge daemon` in a separate terminal to enable the optional Unix socket. Hooks use it when available and fall back to direct execution. The daemon exits after ten idle minutes.

## Contributors

- [Rushikesh Anil Bodakhe (@CaptainRushi)](https://github.com/CaptainRushi) created and maintains KeyGraph Engineering.
- Thanks to **Claude Code**, **Codex**, and **Google Antigravity** for assisting with the project.

See the [GitHub Contributors page](https://github.com/CaptainRushi/KeyGraph-Engineering/graphs/contributors) for commit history.

## License

KeyGraph Engineering is available under the [MIT License](LICENSE).
