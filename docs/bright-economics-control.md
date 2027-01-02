# BRIGHT economics negative-control experiment

On 2026-12-31, the failure-mined arm averaged **4.98 percentage points higher
recall@10** than the length-matched random control (14.56% versus 9.58%).
The study used **one training seed and 51 held-out questions**. The paired
90% interval was +0.44 to +10.36 points and the 95% interval was **−0.27 to
+11.43 points**, crossing zero. Questions `bright_economics_059` and
`bright_economics_080` each went from zero to full recall on their single
labeled gold document. Together they account for 79% of the summed gain.
Removing both leaves **+1.10 points** across the remaining 49 questions.

The control used random, length-matched unlabeled documents. This comparison
shows that the mined negatives gave higher recall than those random negatives
in this run. Ordinary retrieval supplied all of the mined negatives in the
original pairing, so the study cannot establish a benefit over ordinary
retrieval negatives. Both arms used the same failure-selected questions
and positives, so the study leaves the effect of selecting questions by failure
untested. The texts used as negatives were never verified to be irrelevant.
The study used a corrected trainer that differs from Helix's stock trainer,
so its results cannot be compared directly with the
[BRIGHT biology run](bright-full-corpus.md).

## Paired results

Mean recall@10 was **10.53%** for the unchanged base encoder, **14.56%** for
the mined arm, and **9.58%** for the random control. Recall is the fraction of a
question's labeled gold documents retrieved in the top ten, averaged equally
across questions.

| Comparison | Mean difference (percentage points) | 90% interval (points) | Exact sign-test p | Improved / regressed / tied |
| --- | ---: | ---: | ---: | ---: |
| Mined minus random control (primary) | +4.98 | +0.44 to +10.36 | 0.0703 | 7 / 1 / 43 |
| Mined minus base | +4.03 | +1.03 to +7.91 | 0.125 | 6 / 1 / 44 |
| Random control minus base | −0.95 | −4.90 to +2.10 | 1.0 | 2 / 2 / 47 |

Compute each difference from the three `per_example` maps in
[results.json](experiments/bright-economics-control/results.json) by matching
question IDs and subtracting before from after. For both interval widths, use
a percentile bootstrap of the paired mean, sampling 51 question differences
with replacement in each of 10,000 draws with seed 0. The runner uses
Python's `random.Random(0)` with the differences ordered by question ID and
takes the bounds at zero-based ranks 500 and 9,500 for 90%, or 250 and 9,750
for 95%, in the sorted bootstrap means. The two-sided exact sign test excludes
ties. The intervals describe variation across questions for these models
and this seed.

## Inputs and study design

The run used Helix `ee993e6` and BRIGHT revision
`8c3fa985016abc6b0e914d82dd01950e0669c0b7`. The seed-0 group split held out
51 questions and used 52 for mining. The splits shared no question IDs,
question texts, or labeled gold document IDs. All three indexes covered the
same 50,220 economics documents and 54,415 chunks, including the evaluation
gold documents.

Mining scored all 52 training questions with Gemini 2.5 Flash through LiteLLM
and produced 373 cases. Both training arms used 296 matched triplets. The
original control needed as many distinct eligible negatives from the
baseline top ten as each mined triplet had. After excluding the question's
labeled positives and empty passages, the retriever could not supply enough
for `bright_economics_079`, so the pairing rule dropped all 77 of that
question's cases from both arms. The amendment kept that exclusion and
reused the same anchors and positives.

Both runs initialized the encoder from Nomic Embed Text v1.5 and used InfoNCE,
a batch size of 4, three epochs, a learning rate of 2e-5, 10% warmup, up to four
negatives per triplet and seed 0. Evaluation used direct retrieval with the
same BM25 and reranker in all three arms and separate dense indexes.

## Amendment and negative overlap

The original control drew from the same baseline retriever as the miner.
All 1,110 mined negative occurrences were present in their paired control's
negative set. Of the 296 pairs, 283 had identical sets. In the remaining 13,
a repeated mined document left room for a different control document.

The [December 31 amendment](experiments/bright-economics-control/amendment-2026-12-31-random-control.md)
was first written at 13:41 ET. The mined model had already been trained, and
its index completed at 13:19 ET. The original top-ten control entered training
setup at 13:19:37 ET and was stopped with no recorded optimizer step or saved
weights. The overlap and the length mismatch with unrestricted random draws
were already known from training data. At the time of the decision, no arm had
retrieved or scored a held-out question.

The first amended random-control attempt created its checkpoint directory at
13:49:08 ET. The memory guard stopped it at 15:17 ET, before it saved weights,
and the amendment's execution notes were then updated. The completed control
checkpoint and index were recorded at 16:58 and 18:48 ET, respectively. The
first recorded held-out retrieval began at 18:48:29 ET, and the results were
written at 19:23 ET.

For each question, the amended sampler replaced each distinct mined negative
text with one random document from the 200 eligible passages closest in
character length. It excluded empty passages, labeled training positives,
that question's mined negative texts, and any control text already chosen
for that question. It preserved the count, positions, and reuse of negatives
across that question's triplets. Three distinct (question, passage text)
pairs in the mined arm used passages labeled positive for another training
question. The random arm's eligibility rule excluded those passages.

| Training coverage | Mined | Random control |
| --- | ---: | ---: |
| Triplets | 296 | 296 |
| Distinct (training question, passage text) pairs | 147 | 147 |
| Distinct corpus document IDs | 151 | 147 |
| Median negative length across distinct question and text pairs (characters) | 678 | 670 |

No training question's control negatives include that question's own mined
negatives. Across different questions, one corpus document appears in both
arms, in five mined triplets and nine control triplets. Reconstructing the
seed-0 draws reproduced the recorded control digest and let us check overlap
by corpus document ID. The saved `shared_negatives: 0` counts shared
(question, passage text) pairs.

## Evidence and reproducibility

The [evidence archive](experiments/bright-economics-control/README.md) records
the protocols, study scripts, results, and checkpoint and index markers.
During verification, all 153 saved recalls matched the local retrieval
traces and frozen labels. The archived per-question scores are enough to
recompute the comparisons. Rerunning the study or verifying its results
against the original hits requires the source data and artifacts listed in
the archive.
