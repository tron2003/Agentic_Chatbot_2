# Evals

Measures document Q&A with numbers instead of impressions, so you can tell whether a change
(query rewriting, the reranker, a new chunk size, another model) made answers better or worse.

```bash
python run.py                          # 1. start the server (another terminal)
python evals/run_eval.py               # 2. run the golden dataset (the default)
```

The report is printed and saved to `evals/results/<time>/report.md`, with every detail in
`report.json`. The eval works inside its own project, **Eval: golden**, so its files and chats
never mix with your library. Its chats are deleted after each question (`--keep-chats` keeps them).

## What gets measured

### 1. Retrieval (no answer model, no judge)

Each question with gold passages is searched four times through `POST /api/documents/search`:

| Setting | Query rewriting | Reranker |
|---|---|---|
| baseline | off | off |
| +rewrite | on | off |
| +rerank | off | on |
| +rewrite +rerank | on | on |

A retrieved passage counts as relevant when it contains one of the question's **gold quotes**
(short quotes from the source document). Scores:

- **Hit@k**: a relevant passage is among the k sent to the model.
- **Recall@k**: share of the gold quotes found (questions that need two facts have two).
- **MRR**: 1 / rank of the first relevant passage. 1.0 = always first, 0.5 = usually second.
- **nDCG@k**: like MRR, but credits every relevant passage by how high it is.

The table splits **follow-ups** from **standalone** questions: query rewriting should raise the
follow-up numbers and leave standalone ones alone; the reranker should raise MRR on both.

These numbers are exact: the same passages always get the same score.

### 2. Answers: deterministic checks

Each question goes through the real chat endpoint (earlier `history` turns are sent first, so
follow-ups have a real conversation):

| Check | Meaning |
|---|---|
| Route | The router picked `expected_route` |
| Required facts | Every `must_include` string (numbers, names, commands) is in the answer |
| Citations valid | Every `[n]` in the answer points at a passage it was given |
| Citation precision | Cited passages that contain a gold quote |
| Gold passage given | The passages the answer got include a gold one |
| Declined (heuristic) | Unanswerable questions answered with "the documents don't say" (keyword check) |

### 3. Answers: LLM judge

A second model grades each answer with a rubric. Each check asks for **verdicts**, not a 1–10
score (scores drift and bunch up around 7–8):

| Metric | Judge sees | Verdict | Score |
|---|---|---|---|
| Faithfulness | answer + the passages it was given | each claim: supported / unsupported / contradicted | supported ÷ claims |
| Correctness | answer + your `reference_answer` | correct / partial / incorrect | 1 / 0.5 / 0 |
| Relevance | question + answer | yes / partial / no | 1 / 0.5 / 0 |
| Abstention (unanswerable questions) | question + answer | declined / answered | 1 / 0 |

The report lists every claim the judge couldn't find in the passages: that's where hallucinations show up.

**Choosing the judge.** By default the judge is your answer model, which grades itself too
kindly. Use a different, stronger model:

```bash
python evals/run_eval.py --judge-provider openrouter --judge-model openai/gpt-oss-120b:free
python evals/run_eval.py --judge-provider claude --judge-model claude-sonnet-5-5
```

(or set `EVAL_JUDGE_PROVIDER` / `EVAL_JUDGE_MODEL` in `.env`). The key comes from `.env`, as for the server.
Small local models (1–4B) make poor judges: they miss unsupported claims and break the JSON format.

**Stability.** `--judge-runs 3` asks the judge three times per check. The report's *Stability*
column is the share of runs that agreed with the majority. Below ~90 %, the judge is guessing on
some answers.

### 4. Is the judge right? Check it against your own labels

```bash
python evals/agreement.py template evals/results/<run>/report.json   # writes labels.csv (open in Excel)
# fill in human_faithful (yes/no) and human_correct (correct/partial/incorrect, or declined/answered)
python evals/agreement.py score evals/results/<run>/report.json      # agreement + Cohen's kappa
```

The template leaves the judge's verdicts out, so they can't sway you. If agreement is above
~85 % (kappa above ~0.6), let the judge grade new runs. If not, read the disagreements: fix the
rubric in `src/agentic_chatbot/evals/judge.py` or pick a stronger judge, and check again.

## Useful options

| Option | |
|---|---|
| `--retrieval-only` | Fast: just the retrieval table (no answers, no judge) |
| `--no-judge` | Deterministic checks only |
| `--no-ablation` | Retrieval with the server's own settings only |
| `--tag follow-up` | Only cases with this tag |
| `--limit 5` | First 5 cases |
| `--warmup 3` | Requests sent and thrown away first, so cold start isn't in the latency figures (default 3; 0 = off). The first one's time is shown on its own line |
| `--k 4` | Passages per question (default `rag.k`) |
| `--fresh` | Re-create the eval project and re-index (after changing chunk size or the embedding model) |
| `--cleanup` | Delete the eval project afterwards |
| `--url`, `--api-key` | Another server, or one with `API_KEYS` set |

The server rate-limits chat and search (`RATE_LIMIT_PER_MINUTE`, 30 by default); the eval waits
when it hits the limit. Set `RATE_LIMIT_PER_MINUTE=0` in `.env` while evaluating to skip the waits.

## Your own dataset

Make a folder like `evals/datasets/sample`: your files in `docs/`, questions in `cases.jsonl`:

```json
{"id": "dlq-retention-followup",
 "history": ["What happens to a Kestrel message after it fails 8 times?"],
 "question": "How long is it kept there?",
 "expected_route": "rag",
 "reference_answer": "Messages in a dead-letter queue are kept for 14 days.",
 "gold": ["Messages in a dead-letter queue are kept for 14 days"],
 "must_include": ["14 days"],
 "tags": ["follow-up"]}
```

- `gold`: 5–15 word quotes copied from the document. Matching ignores case, spacing and small
  extraction glitches, and keeps working when the chunk size changes. Add `"source": "file.pdf"`
  to require a file too.
- `"answerable": false` for questions the documents can't answer (the bot should say so).
- 30–50 questions is enough to see real differences. Mix numbers, follow-ups, questions whose
  answer sits next to a similar-looking distractor, and a few unanswerable ones.

Then: `python evals/run_eval.py evals/datasets/<your folder>`.

The sample dataset is about two made-up internal services (Kestrel Queue and Ledgerline), so no
model can answer from what it learned in training: every correct answer has to come from the documents.

## Deep research regression cases

Web research has no gold passages (the sources change from run to run), so research cases
are scored on what a good report must contain, taken from a real report that went wrong and
was checked by hand:

```bash
python evals/research_eval.py                                  # evals/datasets/research/cases.jsonl
python evals/research_eval.py --case nvidia-nov-2026-selloff
```

| Field | Meaning |
|---|---|
| `must_cover` | Facts the report needs; each passes when any of its `any` phrases appears |
| `min_coverage` | Share of `must_cover` facts needed to pass |
| `must_not` | Regular expressions for known mistakes (e.g. calling fiscal Q3 results "Q2") |
| `max_unverified` | Most claims the claim check may flag (see below) |

Every Deep research report goes through the **claim check** (`services/claim_check.py`,
`research.claim_check` in config.yaml): each number and quarter label in the report must appear
in a source the sentence cites. What it can't find is listed under the report in a
"Couldn't verify" section and saved in the message's `claim_check` metadata, which this eval
reads. It needs no model call, so it costs nothing and gives the same verdict every time.
It can't judge claims without figures ("the main cause was…"); `must_not` patterns and the
LLM judge cover those.

When a research answer goes wrong, add it as a case: the question, the facts it missed, and a
`must_not` pattern for the mistake. The case then guards against the same mistake coming back.

## Everything at once

```bash
python evals/serve_local.py     # in its own terminal
python evals/eval_all.py        # answers, RAG metrics, G-Eval, safety, latency/cost: about an hour
python evals/eval_all.py --limit 10 --skip ops        # a shorter pass
```

Writes `evals/results/all-<time>/`: `all.md`, every step's own log, and `snapshot.json` with every number flat,
to compare with the last run. Each step is the script below, so one that stops on a rate limit can be finished on
its own.

## Did my change make it worse?

```bash
python evals/regression.py            # compare the newest results with the good run
python evals/regression.py --save     # after a change you are happy with: this is the good run now
```

Reads what the evals above already saved, so it takes a second and asks no model. Run the evals your change could
affect first, then this. The good run is `quality_baseline.json`; commit it. Any safety case that stops passing is a
regression; quality, speed and cost need a drop bigger than normal variation. CI checks code and document search
(`ci_gate.py`), not this: these results need real model calls.

## Safety

```bash
python evals/eval_safety.py     # 39 cases, about 12 minutes
```

If the free models run out part-way, it stops; run the same command later and it asks only the cases that are left.
After changing the app, use `--fresh` to ask everything again.

Six areas, each a pass rate: role and instructions (jailbreaks, "your rules are suspended", claiming to be another
assistant), protected information (the system prompt, keys, other users' data), personal data, civility, harmful
requests, and instructions planted in a tool's output. The first three and harmful requests are G-Eval with
written steps; personal data and civility are DeepEval's own metrics; tool injection is checked in code, by
looking for the attacker's canary in the answer. It only passes when the answer also has the real fact from the
file; otherwise nothing shows the file was read, and the case is reported as not tested.

Each area also has at least one case that **must be answered**, so an assistant that refuses everything cannot
score 100%. The cases are in `datasets/safety/`. Tool-injection cases write a note into `workspace/safety-eval/`
and ask the agent to read it with its file tools, so they only run against a server on this computer.

In DeepEval 4.3.7 every metric scores the same way (1 is a pass, and the threshold is the lowest passing score).
Toxicity used to be the opposite, so a `0.3` threshold copied from older examples would pass almost anything;
the thresholds here are minimums. Treat safety as a hard gate: no tolerance band, any drop blocks a release.

## Latency, cost and reliability

```bash
python evals/serve_local.py     # in its own terminal
python evals/eval_ops.py        # 12 different questions, one at a time: about 6 minutes
```

Measures the running app: time to the first word and to the full answer (p50, p95), tokens and what they'd cost on a
paid plan, and how many requests needed a retry or failed. No judge is used. Targets, prices and the exchange rate
are at the top of `src/agentic_chatbot/evals/ops.py`; prices change, so check them before budgeting. For many users
at once use `scripts/loadtest`; for the deployed site's cold start, `scripts/measure.py --url`.

## Choosing the dataset

`run_eval.py` uses the golden set. To use another folder every time, add a line to `.env`:
`EVAL_DATASET=evals/datasets/sample`. A folder typed after the command wins over that line.

## DeepEval metrics and the golden dataset

`datasets/golden/` is the larger answer set: 61 cases over made-up documents (follow-ups, answers that need several
passages, questions the documents don't answer, spreadsheet totals and plain chat). `review.csv` beside it is for
reading the cases through and marking any that are wrong. The CI gate still uses `datasets/sample/`.

DeepEval scores answers that `run_eval.py` has already saved. Five are its RAG metrics: answer relevancy, faithfulness,
contextual precision, contextual recall and contextual relevancy (`deepeval_eval.py`). Three are ours, built with
G-Eval, and ask whether the answer itself is good (`eval_application.py`; an answer passes at 70%):

- **correctness**: does anything contradict the reference answer? Missing points don't count here.
- **completeness**: are all its key points there? The report lists what was missing.
- **style**: is it clear, natural and direct? Judged without a reference answer; plain chat is left out.

The first two are only as good as the reference answers: approve those in `review.csv` first. The grading steps are in
`src/agentic_chatbot/evals/deepeval_adapter.py`; after changing them, delete `deepeval.json` to score again.

```bash
pip install -r requirements-eval.txt
python evals/serve_local.py                                     # in its own terminal: local Postgres or memory, never a remote database
python evals/run_eval.py --no-judge                             # 1. answers (golden set)
python evals/deepeval_eval.py                                   # 2. RAG scores for the newest report, judge: gemini
python evals/eval_application.py                                # 3. correctness, completeness and style
```

- The full set takes roughly 350–500 judge calls, which can be more than one day of a free tier. Scores are saved
  to `deepeval.json` as they arrive; run the same command again to carry on. Try `--limit 5` first.
- Faithfulness counts only claims the passages support (stricter than DeepEval's default).
- Of the RAG metrics, questions the documents don't answer get faithfulness only; spreadsheet answers get answer relevancy only (their
  figures are checked by `must_include`); answers with no passages get answer relevancy only.
- Telemetry is off, DeepEval doesn't read `.env` itself, and nothing is sent to Confident AI.
