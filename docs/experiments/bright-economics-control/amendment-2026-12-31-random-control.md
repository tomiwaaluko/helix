# Amendment 1: random-document control

Dated 2026-12-31, after the failure-mined model was trained and indexed, and before
the control was trained or any held-out question was retrieved or scored. Approved by
the maintainer. protocol.md is unchanged; this file overrides it only where stated.

## Why

The protocol's control takes the top non-gold documents from the baseline retriever.
Helix's miner takes its negatives from the same retriever, so all 1,110 failure-mined
negatives also appear in the same pair's control, and 283 of 296 pairs have identical sets
(the other 13 differ only where the mined set repeats a document).
The planned primary comparison could not separate the two arms. This was found from
training data only.

## What changes

The control's negatives become random documents. For each anchor question, every distinct
failure-mined negative is replaced everywhere it occurs by one random corpus document:

- eligible documents are non-empty, are not a labeled positive of any training question,
  are not one of that question's failure-mined negatives, and do not repeat a document
  already drawn for that question (all compared by text);
- one is drawn uniformly by document, seed 0 and in pair order, from the 200 eligible
  documents closest in character length to the negative it replaces (ties by document ID).

Length is matched because most of this corpus is short fragments: unmatched random draws
had a median of 101 characters against 678 for the mined negatives, so length alone could
have separated the arms. This too was settled from training data only, before scoring.

Counts, positions and the reuse of negatives across an anchor's pairs therefore match the
failure-mined arm exactly. The 296 pairs, anchors and positives are unchanged, including
the drop of bright_economics_079 (77 cases) caused by the original control's coverage rule.

## What the primary comparison now means

Mean paired recall@10 of the failure-mined model minus the random-document control. It
tests whether mined negatives teach more than arbitrary unlabeled documents of similar length. Both arms share
anchors and positives chosen by failure, so it does not test failure selection of
questions, nor failure-mined against ordinary retrieval negatives. Median
negative lengths are reported with the result. Negatives in both arms are unlabeled rather
than verified irrelevant; 3 of the 147 distinct mined negatives are labeled positives of
another training question, which the random arm excludes.

Statistics, secondary comparisons, training settings, the 51 questions and the stopping
rules stay as in protocol.md.

## Execution notes, same in both arms

- Training uses all available negatives per pair and the cached form of the InfoNCE loss
  (checked: same loss, gradient difference 7.3e-8 relative).
- Passages are embedded in length-sorted batches of 8 instead of unsorted batches of 64
  (checked on 64 passages: minimum cosine 0.9999999).
- The control's training saves its full state every 10 steps and resumes after an
  interruption (checked: final weights identical to an uninterrupted run). A first control
  training attempt was stopped by low memory at 15:17 before any weights were saved; it
  used the same negatives, and nothing was retrieved or scored.
