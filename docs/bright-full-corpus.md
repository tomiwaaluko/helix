# BRIGHT biology full-corpus experiment

On 2026-12-29, mean document recall@10 on the 51-question biology canary rose from
**16.405% to 30.899%** after fine-tuning the dense encoder and rebuilding its index
over the full biology corpus.

| Paired result | Value |
| --- | ---: |
| Mean gain | +14.493 percentage points |
| 90% paired bootstrap interval | +9.722 to +19.690 percentage points |
| Improved / regressed / tied | 21 / 0 / 30 |
| Miss to hit / hit to miss | 13 / 0 |
| Two-sided exact sign-test p-value | 9.5367 × 10⁻⁷ |

Recall is the fraction of each question's gold documents retrieved in the
top ten, averaged across questions. The paired bootstrap resampled questions
10,000 times with seed 0. The gate required at least 30 questions, a positive
lower confidence bound, and more improvements than regressions with sign-test
p < 0.10. Hit-to-miss budgets were unset. The run passed and recorded use 1 of 5
in its local database. Embedded Qdrant metadata confirms that the local
`corpus.active` alias moved to the resumed candidate collection.

## Inputs and run procedure

The run used Helix source at `ad4d347`. Use a fresh isolated checkout at that
revision, Python 3.12 with the worker dependencies and Hugging Face `datasets`,
and provider credentials supplied through the environment. Run from the checkout
root with `worker` on `PYTHONPATH`.

```sh
python scripts/prepare_bright.py --max-distractors 0
python -m helix.cli index --corpus data/bright_corpus.jsonl \
  --qdrant-path data/qdrant-default-alias --collection corpus.bright \
  --alias corpus.active --bm25 data/bright_bm25_index.pkl
python -m helix.cli finetune --corpus data/bright_corpus.jsonl \
  --train evals/datasets/bright_biology_train.jsonl \
  --eval evals/datasets/bright_biology_canary.jsonl \
  --scorers retrieval_recall@10 --bm25 data/bright_bm25_index.pkl \
  --qdrant-path data/qdrant-default-alias --collection corpus.bright \
  --promotion-alias corpus.active --model gemini/gemini-2.5-flash \
  --concurrency 1 --spans data/bright-mining.spans.jsonl
```

- The index log recorded 57,359 documents and 57,680 chunks from
  `xlangai/BRIGHT` biology. The committed 52 mining and 51 canary questions
  match the run artifacts byte for byte. The two splits share neither question
  IDs nor labeled gold document IDs. The canary file SHA-256 is
  `eb65bf46a2a5d2f277ad7b8a315f0dcb08c31e64b3466e984022de10e9b31dee`.
- Mining used Gemini 2.5 Flash through LiteLLM. All 52 examples were scored
  with zero skips. The miner produced 96 failure cases and 96 training
  triplets. Nomic Embed Text v1.5 was trained with InfoNCE, three epochs,
  batch size 4, learning rate 2e-5, warmup ratio 0.1 and seed 0. The training
  config allowed up to four negatives per query.
- A replay of the local mining rows and spans found 89 triplets with four
  negatives and seven with three. The trainer used three per triplet and
  dropped 89 of 377 negatives (23.6%). The published recall scores measure
  that checkpoint. The effect of retaining the extra negatives on recall
  remains unmeasured. The source rows are available only in the local run
  artifacts. The June runs were outside this audit.
- Both canary arms used the same corpus, BM25 index and
  `BAAI/bge-reranker-base`. The baseline used the original Nomic encoder and
  `corpus.bright`. The candidate used the saved checkpoint and a fresh dense
  collection. The canary used retrieval directly, without Gemini generation.
  The saved baseline and resumed candidate each contained 57,680 points.
- The original job was interrupted. Recovery reused the completed mining
  rows and spans to train the checkpoint. A second recovery reused that
  checkpoint, rebuilt the candidate collection with the `.resume` suffix,
  and ran the paired canary. The commands above reproduce the intended stages
  in one pass. The recorded run used local SQLite and embedded Qdrant.

The local run directory `data/bright-full-ad4d347` contains the index log,
launcher, recovery scripts, `gemini-finetune-candidate-only.log` and
`gemini-finetune-recovery-result.json` for job
`9ef92876d7e94175a12963789a67b447`.

## Interpretation

The [BRIGHT economics control study](bright-economics-control.md) tested a
separate domain, trainer, and comparison against length-matched random
negatives.

This is a single local comparison on one BRIGHT domain and one training seed.
The questions were held out from this job's mining, but the same canary was
used in earlier Helix experiments. The local reuse counter does not capture
that history. Both arms searched the same full corpus, which includes the
canary gold documents. Disjoint labeled gold IDs do not establish that all
training text was disjoint from canary material.

The comparison measures the combined effect of switching the dense encoder
and rebuilding the dense index within the hybrid retriever. It did not include
an unchanged-model rebuild or a matched alternative to failure-mined triplets,
so it cannot isolate the contribution of the mining strategy. The confidence
interval captures question-level variation for this pair of systems. Dataset
and upstream model identifiers in the recipe are unpinned, and a fresh provider
run may yield different mining traces. The historical sampled-corpus results
remain in the [vertical slice plan](vertical-slice-plan.md#bright-biology-experiment-2026-06-1314).
