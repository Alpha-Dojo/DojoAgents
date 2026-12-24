from dataclasses import replace

import pytest

from dojoagents.memory.knowledge import KnowledgeCandidate, Evidence, ShadowLedger, Verdict
from dojoagents.memory.release import plan_release, Review


def test_shadow_admission_replay_and_rollback():
    proof = Evidence("proof", "rev1", 1, True)
    item = KnowledgeCandidate("E2", "analyst", "run", "research", ("strategy", "analyst"), (proof,), 9)
    with pytest.raises(PermissionError):
        replace(item, evidence=(replace(proof, holdout=True),))
    reviews = {item.fingerprint: Review(item.fingerprint, "reviewer", "approve", 2)}

    def allowed(e):
        return e == proof

    def admit(item, review):
        return True

    with pytest.raises(PermissionError):
        plan_release(None, "", (item,), reviews, 3, allowed, lambda *_: False)
    release = plan_release(None, "", (item,), reviews, 3, allowed, admit)
    args = dict(consumer="strategy", purpose="research", run="new", cutoff=4, allowed=allowed)
    assert release.select(**args) == (item,)
    for patch in [dict(run="run"), dict(consumer="operation"), dict(cutoff=2), dict(allowed=lambda _: False)]:
        assert not release.select(**(args | patch))
    with pytest.raises(PermissionError):
        plan_release(release, release.head, (item,), reviews, 5, lambda _: False, admit)
    assert plan_release(release, release.head, (item,), reviews, 5, allowed, admit).head != release.head


def test_adjudication_correction_replaces_contribution():
    ledger = ShadowLedger()
    v = Verdict("c", 1, 0.7, False, 10)
    ledger.record(v)
    ledger.record(v)
    correction = replace(v, version=2, outcome=True, settled=12)
    ledger.record(correction)
    assert ledger.contributions(11) == {"c": v}
    assert ledger.contributions(12) == {"c": correction}
