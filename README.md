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

Download the wheel from [GitHub Releases](https://github.com/CaptainRushi/KeyGraph-Engineering/releases). From the directory containing the wheel, install it in its own environment with [pipx](https://pipx.pypa.io/) or [uv](https://docs.astral.sh/uv/).

```sh
pipx install ./keyword_engineering-2.2.1-py3-none-any.whl
# Or use uv
uv tool install ./keyword_engineering-2.2.1-py3-none-any.whl
```

From a source checkout, use `pipx install .`, `uv tool install .`, or `python -m pip install .` in an activated virtual environment. Use the corresponding tool's uninstall command with the package name `keyword-engineering` to remove the installed commands. Project memory stays in each repository's `.kge/` directory.

If a Linux non-login shell cannot find KGE after a `uv tool install`, run `export PATH="$(uv tool dir --bin):$PATH"` in that shell or use `"$(uv tool dir --bin)/kge"` directly. The tool environment already includes PyYAML. Source entry points use the Python environment from which you launch them.

### Install with Docker

Pull the public KGE image from GitHub Container Registry. Anyone can pull it without signing in.

```sh
docker pull ghcr.io/captainrushi/keygraph-engineering:2.2.1
```

From the root of a Git project, run `kge doctor` using the container. The bind mount keeps KGE memory in your project directory.

```sh
docker run --rm --user "$(id -u):$(id -g)" \
  --mount "type=bind,source=$PWD,target=/work" \
  ghcr.io/captainrushi/keygraph-engineering:2.2.1 doctor
```

### Connect your coding agent

Open a terminal in the Git project the agent will work on. Run `kge doctor` to check Git, Python, SQLite and PyYAML. Then run the setup command for your client. Setup adds local KGE data paths to Git's local exclude file and prints a configuration snippet. Merge the snippet into the existing settings, then restart or reload the client. Absolute paths in the snippet tie that server to the selected project and Python installation. Run setup again if either moves.

| Client | Generate configuration | Where to put it |
| --- | --- | --- |
| Codex | `kge setup codex` | Project `.codex/config.toml` |
| Claude Code | `kge setup claude` | Project `.mcp.json` |
| Claude Code hooks | `kge setup claude-hooks` | Project `.claude/settings.json` |
| Cursor | `kge setup cursor` | Project `.cursor/mcp.json` |
| Gemini CLI | `kge setup gemini` | Project `.gemini/settings.json` |
| Gemini CLI hooks | `kge setup gemini-hooks` | Project `.gemini/settings.json` |
| VS Code / Copilot | `kge setup vscode` | Project `.vscode/mcp.json` |
| OpenCode | `kge setup opencode` | Project `opencode.json` |
| Agent rules block | `kge setup rules` | `AGENTS.md`, `CLAUDE.md`, or `.cursor/rules/kge.mdc` |
| Other local stdio MCP clients | `kge setup mcp` | Client's MCP settings. Use the command and argument list it prints. |
| Terminal-only agents | `kge setup cli` | No client configuration. Run `kge` commands in the project. |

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
kge kge_recall "label:pdf blank glyphs" --max-tokens 240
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
