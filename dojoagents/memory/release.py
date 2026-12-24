"""Pure offline release planning. Only the host can authorize and publish a head."""

from dataclasses import dataclass
from typing import Callable

from .knowledge import KnowledgeCandidate
from .interfaces.store import Conflict, digest


@dataclass(frozen=True)
class Review:
    fingerprint: str
    reviewer: str
    decision: str
    reviewed: float


@dataclass(frozen=True)
class ShadowRelease:
    parent: str
    published: float
    members: tuple[KnowledgeCandidate, ...]

    @property
    def head(self):
        return digest([self.parent, self.published, [item.fingerprint for item in self.members]])

    def select(self, *, consumer, purpose, run, cutoff, allowed):
        if self.published > cutoff:
            return ()
        return tuple(
            item
            for item in self.members
            if consumer in item.consumers and item.purpose == purpose and item.run != run and cutoff < item.expires and all(allowed(e) for e in item.evidence)
        )


def plan_release(
    current: ShadowRelease | None,
    expected_head: str,
    candidates: tuple[KnowledgeCandidate, ...],
    reviews: dict[str, Review],
    now: float,
    allowed: Callable,
    admitted: Callable,
) -> ShadowRelease:
    if expected_head != (current.head if current else "") or (current and current.published > now):
        raise Conflict("release changed")
    members = {}
    for item in candidates:
        review = reviews.get(item.fingerprint)
        if not review or not review.reviewer or review.decision != "approve" or review.fingerprint != item.fingerprint:
            continue
        if not review.reviewed <= now < item.expires or not all(e.known <= review.reviewed and allowed(e) for e in item.evidence):
            continue
        if admitted(item, review):
            members[item.fingerprint] = item
    if not members:
        raise PermissionError("no eligible members")
    return ShadowRelease(expected_head, now, tuple(members.values()))
