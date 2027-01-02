# BRIGHT economics evidence

These records support the [BRIGHT economics report](../../bright-economics-control.md).
SHA-256 values cover the bytes stored in Git. The original files are copied
byte for byte, including their original line endings and byte-order marks.
The five personal directory prefixes in `results-verification.json` were
replaced with `<USER_DIR>`. The `.py.txt` suffix preserves the scripts as
archived text outside Python lint and formatting.

| File | Role | SHA-256 |
| --- | --- | --- |
| [protocol.md](protocol.md) | Original protocol, frozen before held-out retrieval. | `7667ca27a562e35db81f013e508bd55278487c6d81940e2fbc55b5e810cb69c6` |
| [amendment-2026-12-31-random-control.md](amendment-2026-12-31-random-control.md) | Control change and execution notes from 2026-12-31. | `880785b6be1709393121e1cca89cc66fceeee1ccedebe054f4452c3e83e8165e` |
| [prepare-economics.py.txt](prepare-economics.py.txt) | Builds the corpus and the deterministic BRIGHT economics split. | `70bf28255e9afabeb64f593307dcdcf5373f85e58830d6cd9addc38f9d488324` |
| [mine_economics.py.txt](mine_economics.py.txt) | Mines failure cases from the training split. | `bb251cc780720d9c8b8feee6c0f6a2d9eee9bdfbbb1eb86e45d185d668a814d5` |
| [run-control-study.py.txt](run-control-study.py.txt) | Builds the original triplet pairs, trains and indexes each arm, and scores retrieval. | `d43196f41fa00f71d9065b65aa0a3477e9def1a725c76630583c7e27e9a3efa2` |
| [run-control-study-cached.py.txt](run-control-study-cached.py.txt) | Runs the amended control, resumable training and cached indexing. | `08f51e6ebc71d9dec8fdc731c85aee0185b8314d5ada89c389f5f45e0b328380` |
| [results.json](results.json) | Per-question recall, paired comparisons, training coverage and index metadata. | `a42bc5b8d66df1a91f532cfd62ad31541df5e5e27703044fa335d2690b51d131` |
| [mined-checkpoint.json](mined-checkpoint.json) | Mined-arm checkpoint input and artifact digests. | `5c111b6f2b209943286ef321e6d1590c1cf88d003f6a6321627f75e36d764306` |
| [control-checkpoint.json](control-checkpoint.json) | Random-control checkpoint input and artifact digests. | `08e626d95fedd0aa4acf9eb880241a54ce652b0177a933ef7683763a9b275b4e` |
| [mined-index.json](mined-index.json) | Mined-arm index input and artifact digests. | `682b77e9b065fd659f30cb3f5891af1359ddfa32b41375857b46b389a607f886` |
| [control-index.json](control-index.json) | Random-control index input and artifact digests. | `9a17c52d2aaa037d4752479a08173d7daf65a361b8a27fe921aa17ab26c7218e` |
| [wrapper.json](wrapper.json) | Wrapper digest and embedding shard and batch sizes. | `32a68987377a5fdfa1107439d395d8c475d264eb2ace21837c9e1497a19fb249` |
| [results-verification.json](results-verification.json) | Independent run verification of scores and artifacts, with personal paths redacted. | `93c4277c526f77ba1def558f7a436b6db7330904fc30a458327bcd77165e0b86` |

In the amendment and results, the 147 distinct negatives per arm are counted
as distinct (training question, passage text) pairs. The three mined negatives
labeled positive for another training question use this same pair count.
In `results.json`, `shared_negatives: 0` is the overlap for the same question.
Before the amendment, the original control entered training setup and stopped with no recorded optimizer step or saved weights.

## Excluded artifacts

Weights, optimizer state, dense and BM25 indexes, the corpus and splits,
mined cases, paired triplets, and raw traces are outside this archive.
The saved recalls support recomputing the statistics from a clean checkout.
Checking those recalls against retrieval hits and labels, verifying the binary
artifacts, or rerunning the exact study requires the omitted materials.

| Source path | Reason | SHA-256 |
| --- | --- | --- |
| `data/bright_corpus.jsonl` | Corpus passages. | `5d1d46dc166195345708848cfbda5acff3ac8cb2cc75d447bed004ecb444f837` |
| `data/bright_economics_train.jsonl` | Training questions and labels. | `5aebb3918c1b3d41733cfbae7b4f109e27d83c96bebc528b8e23fa6cec31e52d` |
| `data/bright_economics_eval.jsonl` | Held-out economics questions and labels. | `0ddff7eeecf0b988716c35a7a4817c4d9fee782a8a16ab50e8440a6239264232` |
| `data/mined-cases.json` | Mined questions and passages. | `de341cd062c0eda15efe744c8c6f0fe0f3533232d1c78bd21ba87751cc909ada` |
| `data/control-study/paired-triplets.json` | Original paired triplets with question and passage text. | `4516f7a37acb9733aa8a1ba49ddc2edf29c503126850fcb5d9f9203b452d619e` |
| `paired-triplets.first-build.json` | Earlier copy of the original paired triplets. | `b8fefa504b597c7d056a9fad242efe1d580f87297689f1fb1960cc16c7e61f52` |
| `data/control-study/study.spans.jsonl` | Retrieval traces with query text. | `7a884446a42022c3500bec53549432edd05ed0db116e7beb3a6c0e7947c70706` |
| `data/mining-20261231T112945888376Z.spans.jsonl` | Mining traces with prompts and retrieved text. | `bb6af512d402ad1b8cd6875af4ec443be3f5dfc4881989325f049bde8618d01f` |
| `handoff-to-codex-1.md` | Operational handoff with personal paths. | `ece3f5d307e390773e1b126e6febc4644612c271aae0b40e1cf1cd8437a8b875` |
