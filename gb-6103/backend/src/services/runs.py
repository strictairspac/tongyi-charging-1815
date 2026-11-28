from time import time

from fastapi import HTTPException
from sqlalchemy import insert, select

from src.constants.job_state import JobState
from src.domain.scenario import CONFIG
from src.models.cases import cases
from src.models.reviews import reviews
from src.models.runs import runs
from . import audit, cases as case_service


def query():
    return select(runs, cases.c.title.label("case_title")).join(cases, cases.c.id == runs.c.case_id)


def find(db, run_id):
    row = db.execute(query().where(runs.c.id == run_id)).mappings().first()
    return dict(row) if row else None


def get(db, run_id):
    run = find(db, run_id)
    if run is None:
        raise HTTPException(404, "执行批次不存在")
    return run


def find_with_review(db, run_id):
    """单条 SQL 取验收结论与签核，二者必然来自同一份库内状态。"""
    statement = (
        query()
        .add_columns(
            reviews.c.actor.label("review_actor"),
            reviews.c.note.label("review_note"),
            reviews.c.created_at.label("review_at"),
        )
        .outerjoin(reviews, reviews.c.run_id == runs.c.id)
        .where(runs.c.id == run_id)
    )
    row = db.execute(statement).mappings().first()
    if row is None:
        return None
    run = dict(row)
    review_actor, review_note, review_at = (run.pop(key) for key in ("review_actor", "review_note", "review_at"))
    run["review"] = None
    if review_actor is not None:
        run["review"] = {"run_id": run_id, "actor": review_actor,
                         "note": review_note, "created_at": review_at}
    return run


def list_entries(db):
    return [dict(row) for row in db.execute(query().order_by(runs.c.id.desc()).limit(100)).mappings()]


def enqueue(db, case_id, parameter, actor):
    if parameter > CONFIG["max_parameter"]:
        raise HTTPException(422, f"参数不能超过 {CONFIG['max_parameter']}")
    case_service.get(db, case_id)
    change = db.execute(insert(runs).values(
        case_id=case_id, status=JobState.QUEUED, parameter=parameter, actor=actor, created_at=int(time())
    ))
    run_id = change.inserted_primary_key[0]
    audit.record(db, "enqueue", actor, "run", run_id)
    return get(db, run_id)
