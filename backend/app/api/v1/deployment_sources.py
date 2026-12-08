"""Published source directory of an automated deployment.

The endpoint publishes the source of a deployment below the web root, so
that the file manager shows the files of the application, and reports the
directory the file manager has to open.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_event
from app.core.rbac import require_permission
from app.db.models import Deployment, User
from app.db.session import get_db
from app.services.deployment_publish import (
    DeploymentPublishError,
    is_published,
    publish_source,
    published_directory_name,
    published_source_path,
)

router = APIRouter(prefix="/deployments", tags=["Deployment Sources"])


async def _get_deployment(db: AsyncSession, deployment_id: int) -> Deployment:
    deployment = (
        await db.execute(select(Deployment).where(Deployment.id == deployment_id))
    ).scalar_one_or_none()
    if deployment is None:
        raise HTTPException(status_code=404, detail="Deployment not found")
    return deployment


@router.get("/{deployment_id}/source")
async def get_deployment_source(
    deployment_id: int,
    _: User = Depends(require_permission("files:read")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """The directory of the source of a deployment."""
    deployment = await _get_deployment(db, deployment_id)
    published = is_published(deployment)
    return {
        "id": deployment.id,
        "name": deployment.name,
        "published": published,
        "directory": published_directory_name(deployment),
        "path": str(published_source_path(deployment)) if published else "",
    }


@router.post("/{deployment_id}/publish-source")
async def publish_deployment_source(
    deployment_id: int,
    request: Request,
    actor: User = Depends(require_permission("deployments:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Publish the source of a deployment below the web root."""
    deployment = await _get_deployment(db, deployment_id)
    try:
        path = await publish_source(db, deployment)
    except DeploymentPublishError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="deployments:write",
        action="publish_deployment_source",
        target_resource=f"deployment:{deployment.id}",
        after_state={"path": str(path)},
    )
    await db.commit()
    return {
        "published": True,
        "path": str(path),
        "directory": published_directory_name(deployment),
    }
