from fastapi import APIRouter, Depends, Response

from src.config import read_router
from src.controllers.access import identity, operator
from src.controllers.workbench import new_case, new_run
from src.schemas.cases import CaseEntry, CaseInput
from src.schemas.runs import RunEntry, RunInput
from src.services import cases

router = APIRouter(prefix="/cases", tags=["Cases"])

mark = Depends(read_router.parse_mark_header)


@router.get("", response_model=list[CaseEntry], dependencies=[Depends(identity)])
def list_cases(response: Response, required: int = mark):
    plan, items = read_router.fetch_all(required, cases.list_entries)
    read_router.stamp_read(response, plan)
    return items


@router.get("/{case_id}", response_model=CaseEntry, dependencies=[Depends(identity)])
def case_detail(case_id: int, response: Response, required: int = mark):
    plan, entry = read_router.fetch_one(
        required, lambda db: cases.find(db, case_id), "资料不存在")
    read_router.stamp_read(response, plan)
    return entry


@router.post("", response_model=CaseEntry, status_code=201)
def register(form: CaseInput, response: Response, user=Depends(operator)):
    entry = new_case(form, user)
    read_router.stamp_write(response)
    return entry


@router.post("/{case_id}/runs", response_model=RunEntry, status_code=202)
def schedule(case_id: int, form: RunInput, response: Response, user=Depends(operator)):
    run = new_run(case_id, form, user)
    read_router.stamp_write(response)
    return run
