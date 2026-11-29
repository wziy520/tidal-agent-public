"""Read-only workflow catalogue (Spec 13 §7).

The 135 大型科技制造企业 story definitions are the submission contract: the console
browses this catalogue and submits ``workflow_id`` plus params validated by the
definition's ``params_schema``.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from services.apiserver.auth.deps import get_current_user
from services.apiserver.auth.jwt import Principal
from services.apiserver.envelopes import ok, paginated_response
from services.apiserver.template_support import get_workflow_catalog
from tidal.models import TaskType

router = APIRouter(prefix="/workflows", tags=["workflows"])


@router.get(
    "",
    summary="Browse executable workflow definitions",
    description=(
        "Returns the 135 story workflows with their params_schema, clearance "
        "floor, task type and distribution kinds."
    ),
)
async def list_workflows(
    principal: Annotated[Principal, Depends(get_current_user)],
    task_type: Annotated[TaskType | None, Query()] = None,
    clearance: Annotated[str | None, Query(pattern=r"^L[1-4]$")] = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    del principal  # catalogue is tenant-independent; authentication is enough
    catalog = get_workflow_catalog()
    workflows = catalog.list(task_type=task_type, clearance=clearance, q=q)
    total = len(workflows)
    start = (page - 1) * limit
    rows = [catalog.entry(item) for item in workflows[start : start + limit]]
    return paginated_response(rows, total, page, limit)


@router.get(
    "/{workflow_id}",
    summary="Get one workflow definition",
    description="Returns the params_schema and example params for one workflow.",
)
async def get_workflow(
    workflow_id: str,
    principal: Annotated[Principal, Depends(get_current_user)],
):
    del principal
    catalog = get_workflow_catalog()
    workflow = catalog.get(workflow_id)
    return ok(catalog.entry(workflow))