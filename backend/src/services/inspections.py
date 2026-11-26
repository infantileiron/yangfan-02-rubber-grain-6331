"""Wear re-inspection: withdraw archived conclusions and refresh affected runs.

Archived dataset rows are immutable. A wear re-inspection overlays a new
conclusion on top of them, keyed by sample id. Every computation therefore
sees the *effective* inspection state: withdrawing a qualified batch removes
it from both the neighbour pool and the same-substrate coverage line, so the
coverage reference is recomputed from the batches that remain.

Affected runs are retained for the archive. A run is only invalidated when its
material outcome (neighbours, recipe, retest decision) actually moves; an
expired handoff can no longer be downloaded. A changed run is re-queued and
pickup resumes only once the replacement result is signed.
"""

from fastapi import HTTPException
from sqlalchemy import select

from src.business.algorithm import InsufficientArchive, analyze, signature
from src.config.settings import Session
from src.constants.workflow import Invalidation, Stage
from src.models.base import utcnow
from src.models.dataset import Dataset
from src.models.reinspection import Reinspection
from src.models.review import Review
from src.models.revision import Revision
from src.models.run import Run
from src.schemas.resources import reinspection_view
from src.services import runs
from src.services.audit import record
from src.utils.csv_data import digest


def lock_state(db) -> Revision:
    """Serialise state changes against worker result commits."""
    state = db.scalar(select(Revision).where(Revision.id == 1).with_for_update())
    if state is None:
        state = Revision(id=1, number=0)
        db.add(state)
        db.flush()
    return state


def latest_inspections(db) -> dict:
    effective = {}
    for item in db.scalars(select(Reinspection).order_by(Reinspection.revision, Reinspection.created_at, Reinspection.id)):
        effective[item.sample_id] = item.decision
    return effective


def effective_rows(db, dataset) -> list[dict]:
    """Original rows with the latest wear conclusion overlaid by sample id."""
    effective = latest_inspections(db)
    return [
        {**row, "inspection": effective.get(row["sample_id"], row.get("inspection"))}
        for row in dataset.rows
    ]


def generation(db, dataset) -> str:
    """Fingerprint of the effective input a computation was started from."""
    return digest(effective_rows(db, dataset))


def archive(db) -> list[dict]:
    effective = latest_inspections(db)
    seen = {}
    for dataset in db.scalars(select(Dataset).order_by(Dataset.created_at, Dataset.id)):
        for row in dataset.rows:
            if row.get("scope") != "历史归档" or row["sample_id"] in seen:
                continue
            seen[row["sample_id"]] = {
                "sample_id": row["sample_id"],
                "substrate": row["substrate"],
                "inspection": effective.get(row["sample_id"], row.get("inspection")),
                "reinspected": row["sample_id"] in effective,
            }
    return sorted(seen.values(), key=lambda item: item["sample_id"])


def list_archive():
    with Session() as db:
        return archive(db)


def list_reinspections():
    with Session() as db:
        items = db.scalars(
            select(Reinspection).order_by(Reinspection.created_at.desc(), Reinspection.revision.desc())
        )
        return [reinspection_view(item) for item in items]


def record_reinspection(body, reviewer):
    queued = []
    with Session.begin() as db:
        state = lock_state(db)
        historical = _historical_sample(db, body.sample_id)
        if historical is None:
            raise HTTPException(422, "该批次号不在历史归档中，无法登记磨耗复检。")
        previous = latest_inspections(db).get(body.sample_id, historical.get("inspection"))
        changed = previous != body.decision.value
        if changed:
            state.number += 1
            db.flush()
        item = Reinspection(
            sample_id=body.sample_id, decision=body.decision.value, note=body.note,
            reviewer=reviewer, revision=state.number,
        )
        db.add(item)
        db.flush()
        record(db, reviewer, f"reinspection_{body.decision.value}", body.sample_id)
        if changed:
            queued = refresh(db, body.sample_id)
        response = reinspection_view(item)
    runs.wake(queued)
    return response


def _historical_sample(db, sample_id):
    for dataset in db.scalars(select(Dataset)):
        for row in dataset.rows:
            if row["sample_id"] == sample_id and row.get("scope") == "历史归档":
                return row
    return None


def refresh(db, sample_id) -> list[str]:
    """Re-judge every trial run whose dataset contains the re-inspected batch.

    Caller must hold the revision row lock.
    """
    dataset_ids = [
        dataset.id for dataset in db.scalars(select(Dataset))
        if any(row["sample_id"] == sample_id for row in dataset.rows)
    ]
    if not dataset_ids:
        return []
    progress = []
    for run in db.scalars(
        select(Run).where(Run.dataset_id.in_(dataset_ids)).order_by(Run.created_at, Run.id)
    ).all():
        progress.extend(_refresh_run(db, run))
    return progress


def _refresh_run(db, run) -> list[str]:
    if run.status == Stage.RUNNING.value:
        _supersede(db, run, "磨耗复检在计算期间到达，旧结果作废，已重新排队。")
        return [_requeue(db, run)]

    if run.status == Stage.FAILED.value and not (
        run.invalidated_at is not None and run.invalidation == Invalidation.PENDING_RETEST.value
    ):
        # Ordinary failures stay archived; only pending retests are retried.
        return []
    if run.status not in (Stage.SUCCEEDED.value, Stage.FAILED.value):
        # Queued runs read the latest state when claimed.
        return []

    already = run.invalidated_at is not None
    if already and run.invalidation != Invalidation.PENDING_RETEST.value:
        # Already invalidated and re-queued at the time of the change.
        return []

    dataset = db.get(Dataset, run.dataset_id)
    if dataset is None:
        return []
    try:
        result = analyze(effective_rows(db, dataset), run.parameter)
    except InsufficientArchive as exc:
        _hold_for_retest(db, run, f"{exc} 合格批次不足，留待复测。")
        return []
    except ValueError as exc:
        if not already:
            _invalidate(db, run, Invalidation.CHANGED, f"复检后无法得到有效结果：{exc}")
            _expire_review(db, run)
        return []

    if already:
        # A run held for retest is only re-queued from the chain root when the
        # qualified history has recovered enough to compute again.
        if run.invalidation == Invalidation.PENDING_RETEST.value:
            if run.superseded_by is None:
                return [_requeue(db, run)]
            return []
        return []
    if signature(result) == signature(run.result):
        return []
    _invalidate(
        db, run, Invalidation.CHANGED,
        "磨耗复检后近邻、配方或复测判断发生变化，原交接单作废，等待新结果签发。",
    )
    _expire_review(db, run)
    return [_requeue(db, run)]


def _invalidate(db, run, kind: Invalidation, reason: str):
    run.invalidated_at = utcnow()
    run.invalidation = kind.value
    run.invalidation_reason = reason
    record(db, "system", "run_invalidated", run.id)


def _hold_for_retest(db, run, reason: str):
    """Mark a run as blocked on qualified history, keeping it for later retry."""
    if run.invalidated_at is None:
        _invalidate(db, run, Invalidation.PENDING_RETEST, reason)
        _expire_review(db, run)


def hold_for_retest(db, run, reason: str | None = None):
    """Called after a pending-retest failure commits, while still holding the lock."""
    _hold_for_retest(db, run, reason or (run.error or "合格批次不足，留待复测。"))


def _expire_review(db, run):
    review = db.scalar(select(Review).where(Review.run_id == run.id))
    if review is not None and review.expired_at is None:
        review.expired_at = utcnow()
        review.expired_reason = run.invalidation_reason
        record(db, "system", "review_expired", run.id)


def _supersede(db, run, reason: str):
    run.status = Stage.FAILED.value
    run.error = reason
    run.finished_at = utcnow()
    _invalidate(db, run, Invalidation.SUPERSEDED, reason)
    _expire_review(db, run)


def _requeue(db, run) -> str:
    if run.superseded_by:
        return run.superseded_by
    label = f"{run.label} · 复检重算"[:100]
    replacement = Run(
        dataset_id=run.dataset_id, label=label, parameter=run.parameter,
        actor="system", status=Stage.QUEUED.value,
    )
    db.add(replacement)
    db.flush()
    run.superseded_by = replacement.id
    record(db, "system", "run_queued", replacement.id)
    return replacement.id


def resolve_stale(db, run) -> str:
    """Discard a finished calculation whose input snapshot changed mid-flight.

    Called by the worker while holding the revision row lock, for the narrow
    window where a re-inspection committed after this run was claimed but before
    its result was stored. Returns "requeue" when a replacement was created.
    """
    if run.status != Stage.RUNNING.value:
        return "discard"
    reason = "磨耗复检在计算期间到达，先开跑的旧结果作废，不得恢复交接。"
    _supersede(db, run, reason)
    _requeue(db, run)
    return "requeue"
