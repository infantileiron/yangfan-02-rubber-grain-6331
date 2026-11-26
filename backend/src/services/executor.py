import json
import logging
import math
from datetime import timedelta

from sqlalchemy import and_, or_, select, update

from src.business.algorithm import InsufficientArchive, analyze
from src.business.profile import PROFILE
from src.config.settings import ARTIFACTS, Session
from src.constants.workflow import Stage
from src.models.base import new_id, utcnow
from src.models.dataset import Dataset
from src.models.run import Run
from src.services import inspections, runs
from src.services.audit import record
from src.services.exports import result_keys
from src.utils.csv_data import render_csv

log = logging.getLogger(__name__)
LEASE = timedelta(minutes=10)
MAX_ATTEMPTS = 3


def claim():
    expired = utcnow() - LEASE
    stale = and_(Run.status == Stage.RUNNING.value, Run.started_at < expired)
    available = or_(Run.status == Stage.QUEUED.value, stale)
    with Session.begin() as db:
        # Serialise the input snapshot against concurrent re-inspections.
        inspections.lock_state(db)
        exhausted = db.scalars(select(Run).where(stale, Run.attempts >= MAX_ATTEMPTS).with_for_update(skip_locked=True))
        for run in exhausted:
            run.status = Stage.FAILED.value
            run.error = "后台任务多次中断。请提交新的计算单。"
            run.finished_at = utcnow()
            record(db, "worker", "run_failed", run.id)
        run = db.scalar(
            select(Run).where(available, Run.attempts < MAX_ATTEMPTS)
            .order_by(Run.created_at, Run.id).limit(1).with_for_update(skip_locked=True)
        )
        if run is None:
            return None
        run.status = Stage.RUNNING.value
        run.lease = new_id()
        run.started_at = utcnow()
        run.attempts += 1
        dataset = db.get(Dataset, run.dataset_id)
        run.generation = inspections.generation(db, dataset)
        return run.id, run.lease, run.parameter, inspections.effective_rows(db, dataset), run.generation


def verify_result(result):
    if not result["rows"]:
        raise ValueError("当前参数没有得到可交接的结果。请检查数据并调整参数。")
    samples = set()
    chart = PROFILE["chart"]["key"]
    for row in result["rows"]:
        if not set(result_keys()).issubset(row) or row["sample_id"] in samples:
            raise ValueError("算法结果包含重复样本或缺少导出列。")
        if not isinstance(row[chart], (float, int)) or not math.isfinite(row[chart]):
            raise ValueError("算法结果包含无效的图表数值。")
        samples.add(row["sample_id"])
    json.dumps(result, ensure_ascii=False, allow_nan=False)
    return result


def execute(job):
    run_id, lease, parameter, rows, generation = job
    artifact = None
    result = None
    error = None
    pending_retest = False
    try:
        result = verify_result(analyze(rows, parameter))
        artifact = f"{run_id}-{lease}.csv"
        path = ARTIFACTS / artifact
        temporary = path.with_suffix(".tmp")
        temporary.write_text("﻿" + render_csv(result["rows"], result_keys(), protect=True), encoding="utf-8")
        temporary.replace(path)
    except InsufficientArchive as exc:
        pending_retest = True
        error = f"{exc} 合格批次不足，留待复测。"
    except ValueError as exc:
        error = str(exc)
    except Exception:
        log.exception("Run %s failed", run_id)
        error = "计算或导出失败。请检查输入并重新提交。"
    if error:
        result = None
    stage = Stage.FAILED.value if error else Stage.SUCCEEDED.value
    published = False
    wake = []
    with Session.begin() as db:
        # Lock the revision row before publishing: a re-inspection either lands
        # first (this run's input snapshot is then stale) or sees the committed
        # result and re-judges it. Either way an old in-flight calculation can
        # never silently restore a handoff.
        inspections.lock_state(db)
        run = db.get(Run, run_id)
        change = None
        if run is not None and run.lease == lease and run.status == Stage.RUNNING.value:
            dataset = db.get(Dataset, run.dataset_id)
            if run.generation == inspections.generation(db, dataset):
                change = db.execute(update(Run).where(
                    Run.id == run_id, Run.lease == lease, Run.status == Stage.RUNNING.value,
                ).values(
                    status=stage, result=result, artifact=artifact if not error else None,
                    error=error, finished_at=utcnow(),
                ))
                if change.rowcount and pending_retest:
                    inspections.hold_for_retest(db, run, error)
            else:
                inspections.resolve_stale(db, run)
                if run.superseded_by:
                    wake.append(run.superseded_by)
        if change is not None and change.rowcount:
            published = True
            record(db, "worker", f"run_{stage}", run_id)
    if artifact and (error or not published):
        (ARTIFACTS / artifact).unlink(missing_ok=True)
    if wake:
        runs.wake(wake)

