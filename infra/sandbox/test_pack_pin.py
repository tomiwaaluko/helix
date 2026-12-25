"""The workflow's `PACK_COMMIT` must still be restorable from this checkout.

`packtrust.reviewed_tree` trusts a pack only from an ancestor of HEAD. A squash or rebase
merge of the branch that holds the pinned commit drops it from master's history, so ci.yml
runs this file on every pull request and master push to say so at once.
"""

import re
from pathlib import Path

import packtrust
import pytest

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "sandbox-rehearsal.yml"


def test_workflow_pin_is_reachable_and_holds_the_checked_out_pack() -> None:
    match = re.search(r"(?m)^  PACK_COMMIT: ([0-9a-f]{40})\r?$", WORKFLOW.read_text())
    assert match, "sandbox-rehearsal.yml has no full 40-hex PACK_COMMIT"
    git = packtrust.run_git(REPO)
    head = git(["rev-parse", "HEAD"]).stdout.strip()
    try:
        pinned = packtrust.reviewed_tree(git, match[1], "demo-v1")
        checked_out = packtrust.reviewed_tree(git, head, "demo-v1")
    except packtrust.TrustError as e:
        pytest.fail(
            f"{e}. If a squash or rebase merge dropped the pin, set PACK_COMMIT to the "
            "commit on master that now holds the pack (see infra/sandbox/README.md). "
            "A shallow clone also fails here: fetch full history."
        )
    assert pinned == checked_out, "the pack changed: review it, then move PACK_COMMIT"
