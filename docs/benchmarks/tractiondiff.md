# KGE v2.2.0 on TractionDiff

[Back to the README](../../README.md) · [Retrieval](#retrieval-results) · [Cost](#context-cost) · [Latency](#latency) · [Cutoff](#semantic-cutoff) · [Verification](#what-you-can-verify)

**Short keywords saved context without losing matches in the 600-token comparison.** FastEmbed found the expected fact on 35 of 43 prompts with both short and long keys. Short keys reduced mean context from 402.5 to 203.5 estimated tokens per turn. Full documents covered more prompts, while Core BM25 returned fewer irrelevant notes than FastEmbed.

This case study measures what an agent receives before it answers. It leaves open whether the agent applies the right fix, passes more tests or uses fewer tokens across a whole task.

## Setup and scope

| Item | Reported setup |
| --- | --- |
| KGE | [`111fb15`](https://github.com/CaptainRushi/KeyGraph-Engineering/commit/111fb15bb79ed2122b9bde4ec6bcf944a3c660ca) · [PR #12](https://github.com/CaptainRushi/KeyGraph-Engineering/pull/12) |
| Target | `CaptainRushi/TractionDiff` at `529adb5`, a Next.js, Supabase and Inngest application |
| Retrieval set | 19 curated notes, 43 positive prompts and 15 related technical prompts with no relevant note |
| Separate history test | 151 commits and 85.4 MB of patches |
| Model | FastEmbed 0.10.0 with `BAAI/bge-small-en-v1.5`, 384 dimensions, ONNX on CPU |
| Host | Ubuntu 24.04, Linux 6.18.65 x86-64, Python 3.12.16, 4 Intel Xeon Platinum 8581C vCPUs at 2.10 GHz, 15 GiB RAM |
| Test suite | The original run reported 82 passes, no skips and 19.0 seconds elapsed. See [verification](#what-you-can-verify) for the separate checkout run. |

The tables and charts present the supplied benchmark report. The original prompt set, scoring script and raw measurements are unavailable in this checkout. Treat the numbers as results for this setup, especially when comparing small differences.

## Retrieval results

**Positive recall** counts prompts where the expected fact appeared. **Unseen** covers 30 paraphrases without direct wording overlap. **Warnings** counts preserved cautions about failed approaches. **False hits** counts prompts where the system supplied context despite having no relevant note. Lower is better for that column.

![Positive recall, mean estimated tokens and false hits for five strategies](recall.svg)

| Method | Budget | Positive recall | Unseen | Warnings | False hits | Mean tokens | Index |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Short keys + FastEmbed** | **600** | **35/43 (81.4%)** | **22/30** | **8/8** | **6/15** | **203.5** | **80.3** |
| Long keys + FastEmbed | 600 | 35/43 (81.4%) | 22/30 | 8/8 | 6/15 | 402.5 | 79.6 |
| Short keys + FastEmbed | 240 | 34/43 (79.1%) | 21/30 | 8/8 | 6/15 | 145.1 | 79.2 |
| Long keys + FastEmbed | 240 | 33/43 (76.7%) | 20/30 | 8/8 | 6/15 | 169.2 | 77.7 |
| Core BM25 | 600 | 29/43 (67.4%) | 16/30 | 8/8 | 2/15 | 346.8 | 76.9 |
| Core BM25 | 240 | 28/43 (65.1%) | 16/30 | 7/8 | 2/15 | 144.7 | 75.1 |
| Full documents | — | 42/43 (97.7%) | 29/30 | 8/8 | 15/15 | 39,194 | 63.7 |
| Naive `ripgrep` | — | 4/43 (9.3%) | 1/30 | 3/8 | 15/15 | 935.3 | 20.6 |
| No memory | — | 0/43 | 0/30 | 0/8 | 0/15 | 0 | 20.0 |

- Short keys are mnemonics such as `pdf-font` and `rls-0026`. The long-key setup used longer slugs and links. Core BM25 uses lexical matching without an embedding model.
- All six KGE configurations matched 5/5 aliases and 8/8 prompts about previous failures. Each preserved explicit `#keyword` order on 6/6 checks. Full documents matched 5/5 aliases and 8/8 failure prompts. The naive search returned the top three files with context and matched 1/5 aliases and 2/8 failure prompts.
- Full documents included `AGENTS.md`, `docs/09-MEMORY.md` and `docs/10-DECISIONS.md` on every turn. They contained all 19 facts. The report attributes the single miss to the scorer expecting “migration 0026” where the document formatted `0026` as code. This example shows how a text match can undercount useful context.

### How the index works

![The benchmark's composite index for nine configurations, led by short keywords with FastEmbed at 80.3](index.svg)

The report's **Agent Memory Quality Index** uses the following weights. All inputs are percentages from 0 to 100.

```text
index = 0.30 × positive recall
      + 0.20 × unseen recall
      + 0.15 × warning retention
      + 0.20 × negative clean rate
      + 0.15 × token efficiency

negative clean rate = 100 × (15 − false hits) / 15
token efficiency = 100 × (1 − min(1, mean tokens per turn / 4,000))
```

The chart and table retain the reported scores. Full documents score 63.6 from the exact counts or 63.7 when the displayed recall percentages are used and the result is rounded half up.

The report assigns zero token efficiency to the no-memory baseline. The index gives extra weight to paraphrases because they also count toward positive recall. Changing the weights can change the ranking. **80.3 is a weighted score**, and the report provides no coding-task success rate.

## Context cost

KGE uses a weighted token estimator. The full documents totaled 92.5 KB, or 39,194 KGE-estimated tokens versus 23,094 using characters divided by four. Use the target model's tokenizer and billing data to estimate actual spend.

For 10,000 turns, multiply the mean estimated tokens by 10,000 and the price per million input tokens, then divide by 1,000,000. These illustrative costs cover injected memory alone and exclude prompt caching, tool results, other input and replies.

| Method | Budget | Mean tokens | $0.25 / million | $1 / million | $3 / million |
| --- | ---: | ---: | ---: | ---: | ---: |
| Full documents | — | 39,194 | $97.99 | $391.94 | $1,175.82 |
| Naive `ripgrep` | — | 935.3 | $2.34 | $9.35 | $28.06 |
| Long keys + FastEmbed | 600 | 402.5 | $1.01 | $4.03 | $12.08 |
| Core BM25 | 600 | 346.8 | $0.87 | $3.47 | $10.40 |
| Short keys + FastEmbed | 600 | 203.5 | $0.51 | $2.04 | $6.11 |
| Long keys + FastEmbed | 240 | 169.2 | $0.42 | $1.69 | $5.08 |
| Short keys + FastEmbed | 240 | 145.1 | $0.36 | $1.45 | $4.35 |
| Core BM25 | 240 | 144.7 | $0.36 | $1.45 | $4.34 |

Amounts use the displayed means and round half up to cents. The short-key configurations used about **0.37–0.52%** of the estimated context of the full documents.

## Latency

![Retrieval latency on a logarithmic scale showing the gap between warm MCP and cold CLI calls](latency.svg)

| Path | Median | 95th percentile |
| --- | ---: | ---: |
| Warm MCP, short keys + FastEmbed, 600 | 10.1 ms | 14.8 ms |
| Warm MCP, Core BM25, 600 | 10.4 ms | 17.9 ms |
| Warm MCP, long keys + FastEmbed, 600 | 18.3 ms | 26.3 ms |
| Warm MCP, short keys + FastEmbed, 240 | 10.3 ms | 17.4 ms |
| Warm MCP, Core BM25, 240 | 11.8 ms | 18.9 ms |
| Warm MCP, long keys + FastEmbed, 240 | 20.9 ms | 32.8 ms |
| Full documents | 0.5 ms | 1.0 ms |
| Naive `ripgrep` subprocess | 27.5 ms | 32.4 ms |
| Prompt hook through `kge daemon` | 84.6 ms | 88.5 ms |
| Cold CLI, Core BM25 | 122.6 ms | 130.4 ms |
| Cold CLI, FastEmbed | 878.3 ms | 915.6 ms |

The warm MCP server reused a running process. The CLI and search subprocess paid startup costs. These timings exclude the agent's time to process the returned text and generate a reply.

## Semantic cutoff

A higher minimum cosine similarity rejects weaker semantic matches. In a **separate sweep**, moving from 0.64 to 0.68 removed six false hits and lost seven unseen matches. The 0.64 row matches the long-key, 240-token results above. The report does not specify the sweep configuration, so compare rows within the sweep.

![As the cutoff rises from 0.64 to 0.68, unseen recall falls from 66.7% to 43.3% and false hits fall from 6 to 0 out of 15](threshold.svg)

| Minimum cosine | Unseen recall | Positive recall | False hits | Mean tokens |
| ---: | ---: | ---: | ---: | ---: |
| 0.50 | 80.0% | 86.0% | 13/15 | 225.3 |
| 0.58 | 80.0% | 86.0% | 9/15 | 201.3 |
| 0.60 | 76.7% | 83.7% | 9/15 | 201.2 |
| 0.62 | 76.7% | 83.7% | 8/15 | 188.9 |
| **0.64** | **66.7%** | **76.7%** | **6/15** | **169.2** |
| 0.66 | 56.7% | 69.8% | 3/15 | 144.7 |
| 0.68 | 43.3% | 58.1% | 0/15 | 116.8 |
| 0.72 | 40.0% | 55.8% | 0/15 | 112.9 |

At 0.64, a Postgres VACUUM question retrieved a row-level security note. DNS record, React fetch and HTTP redirect questions retrieved a server-side request protection note. Kubernetes autoscaling and Go concurrency questions retrieved a rate-limit note. Six more general questions produced no false hits. Zero observed errors in a small sample does not guarantee the same result on future prompts.

At [the tested revision](https://github.com/CaptainRushi/KeyGraph-Engineering/blob/111fb15/.kge/kge/embeddings.py), the default is 0.64. To try a stricter cutoff, set `KGE_MIN_COSINE=0.66` in the MCP server's environment before starting it or set `semantic.min_cosine` in `.kge/config.json`. The environment variable takes precedence. Test against your own paraphrases and nearby topics before adopting a cutoff.

## Additional checks in the report

| Check | Observed result |
| --- | --- |
| Label filters | 8/8 passed, including multi-label OR and `--match-all` |
| File changes | 4/4 passed. A footer edit kept the anchor fresh, a 25-line insertion moved it from line 79 to 104, and a changed line or deleted file made it stale. |
| History | Successive sessions preserved earlier decisions and failures and accepted the `dead-end` label. |
| Secret filtering | 5/5 examples passed across token patterns and safe text. Keep secrets out of memory even with these checks. |
| History compression | 85.4 MB of patches became 567.6 KB in 1.64 s, with 428 keywords across 478.7 KB of active notes and 88.9 KB of archive. This is a lossy summary. |
| Unchanged index | Skipped all 19 notes and embedded none in 871 ms including CLI startup. |
| Storage | 11.4 KB of YAML and 112.6 KB of SQLite for 19 notes with 384-dimensional vectors. |

## What you can verify

From a checkout of `111fb15` with the core dependencies installed, run the bundled suite and fixture benchmark.

```sh
python3 -m unittest discover -s .kge/tests -v
python3 .kge/tests/benchmark_kge.py --samples 25
```

A separate run at that commit with Python 3.12.14 produced **81 passes, one skip and no failures**. The [real FastEmbed test](../../.kge/tests/test_semantic_labels_keywords.py) requires the optional package and a cached model. The [Git-history audit](../../.kge/tests/test_real_world.py) found an expected file among the first three results for 10/10 prompts derived from 20 commits. The [fixture benchmark](../../.kge/tests/benchmark_kge.py) reduced a dense recall packet from 535 to 246 estimated tokens.

### Try the bundled notes without a model

The [test fixture](../../.kge/tests/test_semantic_labels_keywords.py) contains 19 notes. With embeddings disabled and a 240-token budget, the correct note appeared in the first three results for **19/19 explicit keywords and 19/19 saved aliases**. Asking about “empty rectangles” without naming the PDF font returned no notes. Try this from the repository root in a POSIX shell.

```sh
PYTHONPATH=.kge/tests KGE_SEMANTIC_BACKEND=none python3 - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import yaml
from test_semantic_labels_keywords import SHORT_FIXTURE
from kge import tools

with TemporaryDirectory() as root:
    subprocess.run(["git", "init", "-q", root], check=True)
    client = tools.Tools(Path(root))
    for key, where, ok, fail, aliases in SHORT_FIXTURE:
        client.kge_save(key, where=where, ok=ok, fail=fail, alias=aliases)

    def matches(prompt):
        result = yaml.safe_load(client.kge_recall(prompt, 240, use_semantic=False))
        return list(result.get("keywords", {}))[:3]

    print("Keywords", sum(k in matches("#" + k) for k, _, _, _, _ in SHORT_FIXTURE))
    print("Aliases", sum(k in matches(a[0]) for k, _, _, _, a in SHORT_FIXTURE))
    print("Paraphrase", matches("Why are code blocks showing empty rectangles in the generated document?"))
PY
```

This checks exact lookups and one paraphrase in an isolated Git repository. It does not establish general paraphrase accuracy.

### Reproducing the case study

A complete rerun requires the exact note set, labeled prompts, scoring rules and run configuration. The report names `kge_aa_benchmark.py` and `generate_charts.py`. Neither script ships in the tested revision.

For a stronger test, run the same held-out coding tasks with and without KGE, keeping the agent, model, repository state and budgets fixed. Compare passing tests, regressions, total billed tokens and elapsed time across repeated runs. Include tasks where the agent should receive no memory and publish the prompts and per-run results after removing private data.
