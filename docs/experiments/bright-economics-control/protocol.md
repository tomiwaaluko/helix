# BRIGHT economics control protocol

Frozen before running any held-out evaluation. Source xlangai/BRIGHT revision
8c3fa985016abc6b0e914d82dd01950e0669c0b7; Helix ee993e6. All 50,220
economics documents. The deterministic seed-0 group split assigns 52 questions
to training and 51 to evaluation with disjoint question IDs, texts and labeled
gold document IDs. See data/manifest.json for split and corpus digests.

Fit from Nomic Embed Text v1.5 using only mining-split prompts, labels and traces.
Use Gemini 2.5 Flash through LiteLLM, concurrency 1, and require all mining
questions to score. Keep the base encoder and dense index as a reference.
Clone the exact anchors and positives for each usable failure-mined triplet.
For the control, replace each negative with a distinct non-gold document from
the frozen baseline hybrid retriever on the matching anchor without using
failure labels. Choose in rank order, exclude the anchor question's labeled
positives, and allow a failure-mined negative to appear naturally if retrieved.
Match each example's negative count. If the control cannot supply enough
eligible negatives, drop the same example from both arms and report coverage.
Use train-only labels for filtering and no evaluation-label lookups.

Use the same training settings in both arms: InfoNCE, batch 4, 3 epochs,
learning rate 2e-5, warmup 0.1, at most four negatives and seed 0. Rebuild each
dense collection on identical chunks, with identical BM25, reranker and
retrieval settings. Keep baseline and candidate collections separate and avoid
automatic promotion during evaluation. Use direct retrieval for all three arms.

Primary estimand is mean paired recall@10 of the failure-mined model minus the
retrieval-negative control, conditional on matching the failure-selected
anchors/positives and this seed. Also report both versus the baseline, 90%
paired bootstrap intervals (10,000 samples, seed 0), two-sided sign tests
and counts improved/regressed/tied. Label baseline comparisons secondary.
Keep all 51 evaluation cases in every arm. Freeze protocol before scoring;
if any case fails, fix execution and repeat all arms without tuning on scores.
