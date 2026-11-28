from fastapi import APIRouter, Depends, HTTPException, Response

from src.config import read_router
from src.constants.job_state import JobState
from src.controllers.access import identity, reviewer
from src.controllers.workbench import new_review
from src.schemas.reviews import ReviewEntry, ReviewInput
from src.schemas.runs import RunEntry
from src.services import runs
from src.utils.serial import canonical_json

router = APIRouter(prefix="/runs", tags=["Execution"])

mark = Depends(read_router.parse_mark_header)


@router.get("", response_model=list[RunEntry], dependencies=[Depends(identity)])
def list_runs(response: Response, required: int = mark):
    plan, items = read_router.fetch_all(required, runs.list_entries)
    read_router.stamp_read(response, plan)
    return items


@router.get("/{run_id}", response_model=RunEntry, dependencies=[Depends(identity)])
def run_detail(run_id: int, response: Response, required: int = mark):
    plan, run = read_router.fetch_one(
        required, lambda db: runs.find(db, run_id), "执行批次不存在")
    read_router.stamp_read(response, plan)
    return run


@router.get("/{run_id}/review", response_model=ReviewEntry | None, dependencies=[Depends(identity)])
def review_detail(run_id: int, response: Response, required: int = mark):
    plan, run = read_router.fetch_one(
        required, lambda db: runs.find_with_review(db, run_id), "执行批次不存在")
    read_router.stamp_read(response, plan)
    return run["review"]


@router.post("/{run_id}/review", response_model=ReviewEntry, status_code=201)
def sign(run_id: int, form: ReviewInput, response: Response, user=Depends(reviewer)):
    review = new_review(run_id, form, user)
    read_router.stamp_write(response)
    return review


@router.get("/{run_id}/export", dependencies=[Depends(identity)])
def export(run_id: int, required: int = mark):
    plan, run = read_router.fetch_one(
        required, lambda db: runs.find_with_review(db, run_id), "执行批次不存在")
    if run["status"] != JobState.DONE:
        raise HTTPException(409, "没有可导出的执行结果")
    result = Response(canonical_json(run), media_type="application/json", headers={
        "Content-Disposition": f"attachment; filename=evidence-{run_id}.json",
    })
    read_router.stamp_read(result, plan)
    return result
