"""Disposition gate — the one inversion (pure, deterministic, imports only contract + stdlib).

The gate order, thresholds and boundary semantics are the published consumer contract:
design/disposition.md, "The review contract".
"""

import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from bridge.classification import is_in_label_space
from contract.enums import Disposition, Gate


@dataclass(frozen=True)
class DispositionThresholds:
    """Thresholds for the disposition gate.

    Invariant: ``0.0 <= resubmit_below <= auto_approve_at <= 1.0`` (NaN refused).
    Equal values are legal: there is then no confidence HITL band, and flags still
    route to HITL. Optional ``max_age_days`` bounds document freshness when set.
    """

    auto_approve_at: float = 0.85
    resubmit_below: float = 0.55
    max_age_days: int | None = None

    def __post_init__(self) -> None:
        # Written as one chained comparison so NaN (never ordered) is refused too.
        if not (0.0 <= self.resubmit_below <= self.auto_approve_at <= 1.0):
            raise ValueError(
                "disposition thresholds must satisfy "
                "0 <= resubmit_below <= auto_approve_at <= 1; got "
                f"auto_approve_at={self.auto_approve_at!r}, "
                f"resubmit_below={self.resubmit_below!r}"
            )
        if self.max_age_days is not None and self.max_age_days < 0:
            raise ValueError(
                f"max_age_days must be non-negative; got {self.max_age_days!r}"
            )


DEFAULT_THRESHOLDS = DispositionThresholds()


# --- Calibration corridor (pure) ---------------------------------------------------
# Each gate-bearing corpus record bounds the thresholds through the gate's own
# precedence; the legal region is the intersection (the corridor). The corpus reading
# lives in ``bridge.calibration``; this is the pure arithmetic beside the gate it mirrors.


@dataclass(frozen=True)
class CorridorPoint:
    """One gate-bearing corpus record, projected onto what the gate reads."""

    record_id: str
    overall_confidence: float
    legible: bool
    in_label_space: bool
    flagged: bool
    expected_gate: Gate


@dataclass(frozen=True)
class Bound:
    """A half-open interval ``gt < value <= le``; ``None`` = unconstrained on that side.

    ``gt_by`` / ``le_by`` name the corpus record that set each edge.
    """

    gt: float | None = None
    gt_by: str | None = None
    le: float | None = None
    le_by: str | None = None

    def contains(self, v: float) -> bool:
        """``v`` lies inside the interval (NaN never does)."""
        if math.isnan(v):
            return False
        if self.gt is not None and not v > self.gt:
            return False
        return self.le is None or v <= self.le

    @property
    def feasible(self) -> bool:
        """The interval is non-empty."""
        return self.gt is None or self.le is None or self.gt < self.le


@dataclass(frozen=True)
class ThresholdCorridor:
    """The feasible threshold region implied by a set of corpus points."""

    resubmit_below: Bound
    auto_approve_at: Bound
    points: int

    def contains(self, t: DispositionThresholds) -> bool:
        """Both thresholds lie inside their bounds (``r <= a`` is the thresholds' own
        invariant, enforced at construction)."""
        return self.resubmit_below.contains(
            t.resubmit_below
        ) and self.auto_approve_at.contains(t.auto_approve_at)

    @property
    def feasible(self) -> bool:
        """Some legal ``DispositionThresholds`` reproduces every point."""
        if not (self.resubmit_below.feasible and self.auto_approve_at.feasible):
            return False
        r_gt, a_le = self.resubmit_below.gt, self.auto_approve_at.le
        return r_gt is None or a_le is None or r_gt < a_le


@dataclass
class _CorridorAcc:
    r_gt: tuple[float, str] | None = None
    r_le: tuple[float, str] | None = None
    a_gt: tuple[float, str] | None = None
    a_le: tuple[float, str] | None = None


def _raise_corridor(p: CorridorPoint, why: str) -> None:
    raise ValueError(
        f"corpus record {p.record_id!r} expects gate {p.expected_gate.value!r} "
        f"but {why} — no thresholds can reproduce it"
    )


def _max_bound(cur: tuple[float, str] | None, p: CorridorPoint) -> tuple[float, str]:
    c = p.overall_confidence
    return (c, p.record_id) if cur is None or c > cur[0] else cur


def _min_bound(cur: tuple[float, str] | None, p: CorridorPoint) -> tuple[float, str]:
    c = p.overall_confidence
    return (c, p.record_id) if cur is None or c < cur[0] else cur


def _apply_legible_point(acc: _CorridorAcc, p: CorridorPoint) -> None:
    if p.expected_gate is Gate.resubmit:
        acc.r_gt = _max_bound(acc.r_gt, p)
        return
    acc.r_le = _min_bound(acc.r_le, p)
    if p.expected_gate is Gate.hitl_review:
        if not p.flagged:
            acc.a_gt = _max_bound(acc.a_gt, p)
    elif p.expected_gate is Gate.auto_approve:
        if p.flagged:
            _raise_corridor(p, "it is flagged (a flagged document never auto-approves)")
        acc.a_le = _min_bound(acc.a_le, p)
    else:  # pragma: no cover - Gate has exactly four members
        _raise_corridor(p, "the gate is unknown")


def _apply_corridor_point(acc: _CorridorAcc, p: CorridorPoint) -> None:
    if not p.in_label_space:
        if p.expected_gate is not Gate.unsupported:
            _raise_corridor(p, "its doctype is outside the label space")
        return
    if p.expected_gate is Gate.unsupported:
        _raise_corridor(p, "its doctype is inside the label space")
    if not p.legible:
        if p.expected_gate is not Gate.resubmit:
            _raise_corridor(p, "it is illegible")
        return
    _apply_legible_point(acc, p)


def threshold_corridor(points: Iterable[CorridorPoint]) -> ThresholdCorridor:
    """Intersect the threshold constraints every point imposes, mirroring ``dispose``.

    Rules (first-match precedence, exactly as the gate):
    - out of the label space → must expect ``unsupported``; constrains nothing.
    - illegible → must expect ``resubmit``; constrains nothing.
    - legible + ``resubmit`` → ``resubmit_below > c``.
    - legible + ``hitl_review`` / ``auto_approve`` → ``resubmit_below <= c``.
    - unflagged ``hitl_review`` → ``auto_approve_at > c`` (a flagged one is HITL at any
      ``auto_approve_at``).
    - ``auto_approve`` → must be unflagged; ``auto_approve_at <= c``.

    A record no threshold pair could reproduce raises ``ValueError``. On ties the
    first record id is kept as the binding one.
    """
    acc = _CorridorAcc()
    n = 0
    for p in points:
        n += 1
        _apply_corridor_point(acc, p)

    def _bound(gt: tuple[float, str] | None, le: tuple[float, str] | None) -> Bound:
        return Bound(
            gt=gt[0] if gt else None,
            gt_by=gt[1] if gt else None,
            le=le[0] if le else None,
            le_by=le[1] if le else None,
        )

    return ThresholdCorridor(
        resubmit_below=_bound(acc.r_gt, acc.r_le),
        auto_approve_at=_bound(acc.a_gt, acc.a_le),
        points=n,
    )


class DispositionVerdict(BaseModel, extra="forbid"):
    """A disposition verdict with reason code and human-readable message."""

    disposition: Disposition
    gate: Gate
    reason_code: str
    message: str


def _quality_gate_verdict(
    *,
    legible: bool,
    overall_confidence: float,
    document_age_days: int | None,
    effective_max_age: int | None,
    thresholds: DispositionThresholds,
) -> DispositionVerdict | None:
    if not legible:
        return DispositionVerdict(
            disposition=Disposition.rejected,
            gate=Gate.resubmit,
            reason_code="illegible",
            message="The document was unreadable — please resubmit a clearer copy.",
        )
    if overall_confidence < thresholds.resubmit_below:
        return DispositionVerdict(
            disposition=Disposition.rejected,
            gate=Gate.resubmit,
            reason_code="low_quality",
            message=f"The document quality was too low (confidence: {overall_confidence:.2f}) — please resubmit a clearer copy.",
        )
    if (
        document_age_days is not None
        and effective_max_age is not None
        and document_age_days > effective_max_age
    ):
        return DispositionVerdict(
            disposition=Disposition.rejected,
            gate=Gate.resubmit,
            reason_code="stale_document",
            message=(
                f"The document is {document_age_days} days old "
                f"(maximum allowed: {effective_max_age} days) — please submit a more recent copy."
            ),
        )
    return None


def _review_gate_verdict(
    *,
    flagged: list[str],
    rule_failures: list[str],
    overall_confidence: float,
    thresholds: DispositionThresholds,
) -> DispositionVerdict | None:
    if flagged:
        return DispositionVerdict(
            disposition=Disposition.pending,
            gate=Gate.hitl_review,
            reason_code="flagged_fields",
            message=f"The following fields require human review: {', '.join(flagged)}.",
        )
    if rule_failures:
        return DispositionVerdict(
            disposition=Disposition.pending,
            gate=Gate.hitl_review,
            reason_code="corroboration_required",
            message=(
                f"The document requires corroboration or rule review: "
                f"{', '.join(rule_failures)}."
            ),
        )
    if overall_confidence < thresholds.auto_approve_at:
        return DispositionVerdict(
            disposition=Disposition.pending,
            gate=Gate.hitl_review,
            reason_code="needs_review",
            message=f"The document requires human review (confidence: {overall_confidence:.2f}).",
        )
    return None


def dispose(  # noqa: PLR0913  # public 4-signal disposition gate contract
    *,
    doctype: str,
    candidate_doctypes: list[str],
    legible: bool,
    overall_confidence: float,
    flagged_fields: list[str] | None = None,
    failed_rules: list[str] | None = None,
    document_age_days: int | None = None,
    max_age_days: int | None = None,
    thresholds: DispositionThresholds = DEFAULT_THRESHOLDS,
) -> DispositionVerdict:
    """Pure disposition gate implementing the ordered decision logic.

    Precedence (first match wins):
    1. Label-space / type gate (doctype not in candidate_doctypes)
    2. Quality & freshness gate (not legible, overall_confidence < resubmit_below,
       or document_age_days > max_age_days)
    3. Confidence & corroboration gate (flagged_fields non-empty, failed_rules
       non-empty, or overall_confidence < auto_approve_at)
    4. Auto-approve (fell through all gates)

    Args:
        doctype: The extracted document type.
        candidate_doctypes: The accepted document types for this process.
        legible: Whether the document was readable.
        overall_confidence: The extraction confidence score (0.0-1.0).
        flagged_fields: List of field names flagged for review (None treated as []).
        failed_rules: List of declared rule or corroboration checks that failed.
        document_age_days: Observed document age in days when freshness is evaluated.
        max_age_days: Maximum permitted document age in days (overrides thresholds.max_age_days).
        thresholds: Override for policy thresholds (defaults to module constants).

    Returns:
        DispositionVerdict with disposition, gate, reason_code, and message.
    """
    if (
        isinstance(overall_confidence, bool)
        or not math.isfinite(overall_confidence)
        or not (0.0 <= overall_confidence <= 1.0)
    ):
        raise ValueError(
            f"overall_confidence must be a finite float in [0.0, 1.0], got {overall_confidence!r}"
        )

    effective_max_age = (
        max_age_days if max_age_days is not None else thresholds.max_age_days
    )

    if not is_in_label_space(doctype, candidate_doctypes):
        accepted = (
            f"Accepted types: {', '.join(candidate_doctypes)}."
            if candidate_doctypes
            else "This process accepts no document types."
        )
        return DispositionVerdict(
            disposition=Disposition.rejected,
            gate=Gate.unsupported,
            reason_code="unsupported_doctype",
            message=f"The document type '{doctype}' is not supported for this process. {accepted}",
        )

    quality_verdict = _quality_gate_verdict(
        legible=legible,
        overall_confidence=overall_confidence,
        document_age_days=document_age_days,
        effective_max_age=effective_max_age,
        thresholds=thresholds,
    )
    if quality_verdict is not None:
        return quality_verdict

    review_verdict = _review_gate_verdict(
        flagged=flagged_fields or [],
        rule_failures=failed_rules or [],
        overall_confidence=overall_confidence,
        thresholds=thresholds,
    )
    if review_verdict is not None:
        return review_verdict

    return DispositionVerdict(
        disposition=Disposition.accepted,
        gate=Gate.auto_approve,
        reason_code="auto_approved",
        message="The document was automatically approved.",
    )


def run_disposition_gate(  # noqa: PLR0913 - tool-facing disposition gate parameters
    doctype: str,
    candidate_doctypes: list[str],
    legible: bool,
    overall_confidence: float,
    flagged_fields: list[str],
    failed_rules: list[str] | None = None,
    document_age_days: int | None = None,
    max_age_days: int | None = None,
) -> dict[str, Any]:
    """Tool-facing wrapper for the disposition gate.

    This function is exposed as a FunctionTool to the LLM agent. It determines
    whether a document should be accepted, rejected, or sent for human review
    based on extraction signals.

    Args:
        doctype: The extracted document type.
        candidate_doctypes: The accepted document types for this process.
        legible: Whether the document was readable.
        overall_confidence: The extraction confidence score (0.0-1.0).
        flagged_fields: List of field names flagged for review.
        failed_rules: Declarative validation rule IDs that failed, if any.
        document_age_days: Observed document age in days when freshness is evaluated.
        max_age_days: Maximum allowed document age in days from validation rules.

    Returns:
        A dictionary with disposition, gate, reason_code, and message.
    """
    verdict = dispose(
        doctype=doctype,
        candidate_doctypes=candidate_doctypes,
        legible=legible,
        overall_confidence=overall_confidence,
        flagged_fields=flagged_fields,
        failed_rules=failed_rules,
        document_age_days=document_age_days,
        max_age_days=max_age_days,
        thresholds=DEFAULT_THRESHOLDS,
    )
    return verdict.model_dump(mode="json")
