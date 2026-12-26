"""Subdomain Management API router."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit_event
from app.core.config import settings
from app.core.rbac import require_permission
from app.core.validators import validate_domain
from app.db.models import Subdomain, User, Website
from app.db.session import get_db
from app.drivers.distro import get_distro_driver
from app.drivers.webserver import NginxProvider, VhostConfig
from app.services.executor import get_node_executor

router = APIRouter(prefix="/subdomains", tags=["Subdomains"])


class SubdomainCreate(BaseModel):
    """Request to create a new subdomain."""
    website_id: int
    prefix: str = Field(
        min_length=1, 
        max_length=63, 
        pattern=r"^[a-zA-Z0-9]([a-zA-Z0-9-]*[a-zA-Z0-9])?$"
    )
    auto_dns: bool = False
    runtime_type: str = Field(default="static", pattern="^(static|php|proxy)$")
    php_version: str | None = Field(default="8.2")
    proxy_upstream: str | None = None

    @field_validator("proxy_upstream")
    @classmethod
    def check_upstream(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        # Basic proxy upstream validation
        if not v.startswith(("http://", "https://", "tcp://")):
            raise ValueError("Invalid proxy upstream URL")
        return v


@router.get("")
async def list_subdomains(
    _: User = Depends(require_permission("subdomains:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """List all subdomains in the system."""
    subdomains = (await db.execute(select(Subdomain).order_by(Subdomain.id.desc()))).scalars().all()
    return [
        {
            "id": sub.id,
            "website_id": sub.website_id,
            "fqdn": sub.fqdn,
            "document_root": sub.document_root,
            "runtime_type": sub.runtime_type,
            "php_version": sub.php_version,
            "proxy_upstream": sub.proxy_upstream,
            "dns_record_created": sub.dns_record_created,
            "status": sub.status,
            "created_at": sub.created_at.isoformat() if sub.created_at else None,
        }
        for sub in subdomains
    ]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_subdomain(
    body: SubdomainCreate,
    request: Request,
    actor: User = Depends(require_permission("subdomains:write")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Create a new subdomain for a website."""
    # Get parent website
    parent = (await db.execute(select(Website).where(Website.id == body.website_id))).scalar_one_or_none()
    if not parent:
        raise HTTPException(status_code=404, detail="Parent website not found")
    
    # Validate and construct FQDN
    try:
        prefix = body.prefix.lower()
        fqdn = validate_domain(f"{prefix}.{parent.domain}")
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid subdomain prefix")
    
    # Check for duplicate
    existing = (await db.execute(select(Subdomain).where(Subdomain.fqdn == fqdn))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail=f"Subdomain {fqdn} already exists")
    
    # Create document root
    doc_root = str(settings.WEB_ROOT_BASE / fqdn / "public")
    
    # Setup executor and provider
    distro = get_distro_driver()
    provider = NginxProvider(distro)
    executor = get_node_executor(parent.node_id)
    
    # Create directory structure
    await executor.ensure_directory(doc_root, owner=distro.paths.www_user, group=distro.paths.www_group)
    
    # Create welcome page if none exists
    index_file = doc_root / "index.html"
    if not await executor.path_exists(str(index_file)):
        welcome_content = f"""<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <title>Welcome to {fqdn}</title>
</head>
<body>
    <h1>Welcome to {fqdn}</h1>
    <p>This subdomain was created by NexoPanel.</p>
    <p>Replace this file with your content.</p>
</body>
</html>"""
        await executor.write_privileged_file(str(index_file), welcome_content, mode=0o644)
    
    # Apply NGINX configuration
    try:
        await apply_nginx_vhost_with_rollback(
            provider,
            executor,
            VhostConfig(
                domain=fqdn,
                aliases=[],
                document_root=doc_root,
                runtime_type=body.runtime_type,
                php_version=body.php_version,
                proxy_upstream=body.proxy_upstream,
            ),
        )
    except HTTPException as e:
        # Cleanup on failure
        await executor.remove_file(provider.vhost_config_path(fqdn))
        await executor.remove_file(provider.vhost_enabled_path(fqdn))
        raise e
    
    # Create subdomain record
    subdomain = Subdomain(
        node_id=parent.node_id,
        website_id=parent.id,
        fqdn=fqdn,
        document_root=doc_root,
        runtime_type=body.runtime_type,
        php_version=body.php_version,
        proxy_upstream=body.proxy_upstream,
        dns_record_created=body.auto_dns,
        status="active",
    )
    db.add(subdomain)
    await db.flush()
    
    # Audit event
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="subdomains:write",
        action="create_subdomain",
        target_resource=f"subdomain:{fqdn}",
        after_state={
            "website_id": parent.id,
            "fqdn": fqdn,
            "auto_dns": body.auto_dns,
        },
    )
    await db.commit()
    
    return {
        "id": subdomain.id,
        "fqdn": subdomain.fqdn,
        "document_root": subdomain.document_root,
        "status": subdomain.status,
        "dns_record_created": subdomain.dns_record_created,
    }


@router.delete("/{sub_id}")
async def delete_subdomain(
    sub_id: int,
    request: Request,
    actor: User = Depends(require_permission("subdomains:delete")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete a subdomain."""
    subdomain = (await db.execute(select(Subdomain).where(Subdomain.id == sub_id))).scalar_one_or_none()
    if not subdomain:
        raise HTTPException(status_code=404, detail="Subdomain not found")
    
    # Cleanup NGINX configuration
    distro = get_distro_driver()
    provider = NginxProvider(distro)
    executor = get_node_executor(subdomain.node_id)
    
    await executor.remove_file(provider.vhost_enabled_path(subdomain.fqdn))
    await executor.remove_file(provider.vhost_config_path(subdomain.fqdn))
    await executor.run_command(provider.reload_command())
    
    # Delete from database
    await db.delete(subdomain)
    
    # Audit event
    await record_audit_event(
        db,
        actor=actor,
        request=request,
        permission="subdomains:delete",
        action="delete_subdomain",
        target_resource=f"subdomain:{subdomain.fqdn}",
    )
    await db.commit()
    
    return {"deleted": True, "id": sub_id}


async def apply_nginx_vhost_with_rollback(
    provider: NginxProvider,
    executor,
    cfg: VhostConfig,
    previous_content: str | None = None,
) -> None:
    """Apply NGINX configuration with rollback on failure."""
    conf_path = provider.vhost_config_path(cfg.domain)
    enabled_path = provider.vhost_enabled_path(cfg.domain)
    rendered = provider.render_vhost(cfg)
    
    # Write new configuration
    await executor.write_privileged_file(conf_path, rendered, mode=0o644)
    await executor.create_symlink(conf_path, enabled_path)
    
    # Test configuration
    test_res = await executor.run_command(provider.test_config_command())
    if not test_res.ok:
        # Rollback
        if previous_content is not None:
            await executor.write_privileged_file(conf_path, previous_content, mode=0o644)
        else:
            await executor.remove_file(enabled_path)
            await executor.remove_file(conf_path)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Nginx config validation failed: {test_res.stderr or test_res.stdout}",
        )
    
    # Reload NGINX
    await executor.run_command(provider.reload_command())