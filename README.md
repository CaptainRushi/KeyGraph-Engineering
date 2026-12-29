# Keyword Engineering

Keyword Engineering (KGE) gives coding agents local repository memory. Save a decision, a failed approach, and the file that explains them. When a later prompt matches a keyword or alias, KGE returns a compact set of relevant notes and flags file references that need rechecking. It can also enforce output rules, resume unfinished work, and query an optional Graphify source index.

For example, an agent investigating “penny drift” can recover why invoice totals use `Decimal`, see that rounding a float already failed, and open the exact line before editing.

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

## Setup

Use Git and Python 3.10+ with SQLite FTS5 and its trigram tokenizer. The checked-in Codex hooks run SQLite recall and contract checks with the standard library. Install PyYAML in the Python environment your client uses to enable YAML session memory and run the walkthrough below.

```sh
python3 -m pip install -r .kge/requirements.txt
```

- **Codex**. Start from the checkout and trust the project. Review the four commands in `/hooks` and confirm the `kge` server in `/mcp`. The checked-in configuration enables combined recall and contract checks. [Hook configuration](.codex/hooks.json) · [MCP configuration](.codex/config.toml)
- **Other MCP clients**. Register a stdio server named `kge` with command `python3` and argument `/absolute/path/to/checkout/.kge/kge/mcp_server.py`. The script finds its own checkout. Append `--root /absolute/path/to/other/checkout` to select a different one. [MCP implementation](.kge/kge/mcp_server.py)
- **Shell**. Run `python3 .kge/kge/cli.py` from the checkout. The CLI supports explicit recall, work checkpoints, verification, source queries, and standalone `hook-yaml` capture and recall. [CLI implementation](.kge/kge/cli.py)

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

- Use `kge_compress_session SESSION SOURCE` with labeled `Decision:`, `Failure:`, and `Out:` lines, a supported Codex or Claude JSONL transcript, or a Git patch. Use `-` to read stdin. For example, `git log -10 -p | python3 .kge/kge/cli.py kge_compress_session git-history -` extracts notes from recent commits.
- Use `kge_recall PROMPT --max-tokens 240` for a compact slice of matching YAML notes and SQLite pins. Use `kge_alias PHRASE KEYWORD` for wording you expect to recur and `kge_get KEYWORD` for details, including an archived YAML keyword.
- Use `kge_link SRC DST REL` to record a verified relationship. Supported relationships are `causes`, `fixes`, `depends_on`, `part_of`, and `breaks`. MCP also exposes `kge_pin`, `kge_expand`, `kge_expand_many`, `kge_learn_alias`, and `kge_session_close`. Supplying `weight` to the MCP `kge_link` tool links SQLite pins.

Source paths passed as strings to the compressor must point to regular files within the repository. Use stdin for external input and keep secrets and private material out of memory. YAML recall checks up to five referenced files for staleness. Above 400 keywords, KGE moves entries scoring below 0.30 to the archive first, then uses score and age to enforce the limit.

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
python3 .kge/kge/cli.py graphify-index
python3 .kge/kge/cli.py graphify-query 'invoice.py::round_total' --kind callers --depth 3
python3 .kge/kge/cli.py graphify-query 'invoice.py::round_total' --kind tests --depth 3
```

Use `--kind callees` for functions the symbol calls and `--kind impact` to trace affected callers and files. The MCP equivalent is `kge_graph_query`. Results include file locations and available edge confidence. Test candidates come from static call paths and naming conventions. Run the candidates to verify behavior.

Exports up to 8 MiB are accepted. Each branch and export path owns a snapshot. Re-importing refreshes its anchors and removes obsolete facts. Use the same `--source-id NAME` for successive exports of one source. Graphify hints are low-weight relationships. [Source graph implementation](.kge/kge/source_graph.py)

## Measured results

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

## Local storage and maintenance

The ignored files `.kge/memory.yaml` and `.kge/archive.yaml` hold active and archived notes. KGE writes JSON-compatible YAML and can still read older block-style YAML. The ignored SQLite database at `.kge/memory.sqlite` stores pins, checkpoints, receipts, and imported source data. KGE upgrades version 1 databases in place, preserves existing pins and links, and adds line-window fingerprints to eligible legacy pins on lookup.

Use `stats` to inspect the database or `cochange` to update file-pair history from recent Git commits. Run `python3 .kge/kge/cli.py daemon` in a separate terminal to enable the optional Unix socket. Hooks use it when available and fall back to direct execution. The daemon exits after ten idle minutes.
