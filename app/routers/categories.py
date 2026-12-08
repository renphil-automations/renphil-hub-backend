"""Categories router — the categories given to flow blueprints and their tasks.

* `GET    /v2/categories` — list every category.
* `POST   /v2/categories` — create a category.
* `DELETE /v2/categories` — delete categories.

The caller is always the JWT's user. Assigning categories to blueprints and
blueprint tasks: `flow_blueprints` router.
"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db_v2.database import get_db_v2
from app.dependencies import CurrentHubUser, get_current_hub_user, is_hub_admin
from app.schemas.task_flows import (
    CategoryMutationResponse,
    CreateCategoryRequest,
    DeleteCategoriesRequest,
    DeleteCategoriesResponse,
    ListCategoriesResponse,
)
from app.services import flow_category_service
from app.services.task_flow_service import TaskFlowError

router = APIRouter(prefix="/v2/categories", tags=["Categories"])


def _to_http(error: TaskFlowError) -> HTTPException:
    return HTTPException(status_code=error.status_code, detail={"code": error.code, "message": error.message})


@router.get("", response_model=ListCategoriesResponse, summary="List categories")
def list_categories(
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
) -> ListCategoriesResponse:
    return ListCategoriesResponse(
        categories=flow_category_service.list_categories(
            db, caller_id=current.hub_user_id, is_admin=is_hub_admin(db, current)
        )
    )


@router.post(
    "",
    response_model=CategoryMutationResponse,
    status_code=201,
    summary="Create a category",
    description="The caller becomes its creator. Names are unique, case-insensitive.",
    responses={409: {"description": "`CATEGORY_EXISTS`"}, 422: {"description": "Invalid body or empty name"}},
)
def create_category(
    body: CreateCategoryRequest = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
) -> CategoryMutationResponse:
    try:
        category = flow_category_service.create_category(
            db,
            caller_id=current.hub_user_id,
            is_admin=is_hub_admin(db, current),
            name=body.name,
            description=body.description,
        )
    except TaskFlowError as e:
        raise _to_http(e)
    return CategoryMutationResponse(category=category)


@router.delete(
    "",
    response_model=DeleteCategoriesResponse,
    summary="Delete categories",
    description="Each category's creator or an Admin on All Scopes; all or nothing. Each category is revoked "
    "from every flow blueprint and blueprint task first.",
    responses={
        403: {"description": "A category isn't the caller's and the caller isn't an Admin on All Scopes"},
        404: {"description": "`CATEGORY_NOT_FOUND`"},
    },
)
def delete_categories(
    body: DeleteCategoriesRequest = Body(...),
    current: CurrentHubUser = Depends(get_current_hub_user),
    db: Session = Depends(get_db_v2),
) -> DeleteCategoriesResponse:
    try:
        deleted = flow_category_service.delete_categories(
            db, body.category_ids, caller_id=current.hub_user_id, is_admin=is_hub_admin(db, current)
        )
    except TaskFlowError as e:
        raise _to_http(e)
    return DeleteCategoriesResponse(deleted_ids=deleted)
