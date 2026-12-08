"""Published source directory of an automated deployment.

The hosting plane keeps the files of an application below the web root
(``/var/www``).  A deployment of the automated pipeline keeps its source in
the private workspace of the panel.  This module publishes the source of a
deployment below the web root, so that the file manager shows - and edits -
the files of the application exactly like the files of a website.

The published directory *is* the source of the deployment: the release is
built from it.  A change made in the file manager therefore changes the
application, and it invalidates the approval of the deployment, because the
approval is bound to the digest of the reviewed source tree.
"""
from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import Deployment
from app.services.deployment_source import DeploymentSourceError, hash_source_tree
from app.services.executor import get_node_executor

logger = logging.getLogger(__name__)

#: The owner of a published source tree.  The tree holds the application
#: code - and sometimes the development secrets of the repository - so it
#: stays readable by the panel user alone.
PUBLISHED_OWNER = "nexopanel"
PUBLISHED_GROUP = "nexopanel"
PUBLISHED_MODE = 0o750

#: Every character that is not allowed in the name of a directory.
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class DeploymentPublishError(Exception):
    """The source of a deployment could not be published."""


def published_root() -> Path:
    """The root below which the source of a deployment is published."""
    return Path(settings.WEB_ROOT_BASE)


def sanitize_published_name(value: str) -> str:
    """Turn a name into the name of a safe directory.

    The name is used as a directory below the web root, so it may not carry
    a path separator, a traversal segment or a character that the shell
    would treat in a special way.
    """
    cleaned = _UNSAFE_NAME.sub("-", (value or "").strip()).strip("-._")
    if not cleaned or cleaned in {".", ".."}:
        return ""
    return cleaned[:64]


def published_directory_name(deployment: Deployment) -> str:
    """The name of the directory of a deployment below the web root.

    The name of the application is preferred.  A deployment without a usable
    name falls back to its route, so every deployment owns a directory.
    """
    name = sanitize_published_name(deployment.name or "")
    if not name:
        route = f"{deployment.domain or ''}-{deployment.bind_port or ''}"
        name = sanitize_published_name(route)
    if not name:
        name = f"deployment-{deployment.id}"
    return name


def published_source_path(deployment: Deployment) -> Path:
    """The directory a deployment is published in."""
    return published_root() / published_directory_name(deployment)


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False


def resolve_published_path(deployment: Deployment) -> Path:
    """The directory a deployment is published in.

    A directory that belongs to another deployment - or to a website of the
    hosting plane - is never taken over.  The deployment receives a
    directory of its own instead.
    """
    base = published_source_path(deployment)
    if not base.exists():
        return base
    source = Path(deployment.source_path) if deployment.source_path else None
    if source is not None and _same_path(base, source):
        return base
    return published_root() / f"{base.name}-{deployment.id}"


def is_published(deployment: Deployment) -> bool:
    """True when the source of a deployment lives below the web root."""
    source = (deployment.source_path or "").strip()
    if not source:
        return False
    return is_published_path(Path(source))


def is_published_path(path: Path) -> bool:
    """True when a path lives below the web root."""
    try:
        root = published_root().resolve()
        return path.resolve().is_relative_to(root)
    except OSError:
        return False


async def publish_source(db: AsyncSession, deployment: Deployment) -> Path:
    """Publish the source of a deployment below the web root.

    The source tree is moved, not copied: the published directory is the
    source of the deployment and the release is built from it.
    """
    source = Path(deployment.source_path) if deployment.source_path else None
    if source is None or not source.is_dir():
        raise DeploymentPublishError("The deployment has no source tree")
    target = resolve_published_path(deployment)
    if _same_path(source, target):
        return target

    # The web root belongs to the web server, so the panel user cannot
    # create the directory itself; the privileged daemon does it.
    result = await get_node_executor().ensure_directory(
        str(target),
        owner=PUBLISHED_OWNER,
        group=PUBLISHED_GROUP,
        mode=PUBLISHED_MODE,
    )
    if not result.ok:
        detail = (result.stderr or result.stdout or "").strip()
        raise DeploymentPublishError(
            f"The published directory could not be created: {detail or 'unknown error'}"
        )
    try:
        # The directory exists already when the daemon created it; the call
        # only matters when the panel owns the web root itself.
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DeploymentPublishError(
            f"The published directory could not be created: {exc.strerror or exc}"
        ) from exc

    try:
        moved: list[tuple[Path, Path]] = []
        for entry in sorted(source.iterdir()):
            destination = target / entry.name
            if destination.is_symlink() or destination.is_file():
                destination.unlink()
            elif destination.is_dir():
                shutil.rmtree(destination)
            shutil.move(str(entry), str(destination))
            moved.append((entry, destination))
    except OSError as exc:
        # The tree is put back where it was, so the deployment keeps a
        # complete source tree.
        for entry, destination in reversed(moved):
            try:
                shutil.move(str(destination), str(entry))
            except OSError:
                logger.warning("The source of a deployment could not be restored: %s", entry)
        raise DeploymentPublishError(
            f"The source could not be published: {exc.strerror or exc}"
        ) from exc

    # The emptied source directory and its ingest directory are removed; the
    # release is built from the published directory from now on.
    shutil.rmtree(source, ignore_errors=True)
    parent = source.parent
    if parent != source and parent.name.startswith("ingest-"):
        shutil.rmtree(parent, ignore_errors=True)

    deployment.source_path = str(target)
    await _sync_agent_working_dir(db, source, target)
    return target


async def publish_source_best_effort(db: AsyncSession, deployment: Deployment) -> bool:
    """Publish the source of a deployment and report whether it worked.

    A deployment whose source could not be published stays usable: the
    source is published again when it is opened with the file manager.
    """
    try:
        await publish_source(db, deployment)
    except DeploymentPublishError as exc:
        logger.warning(
            "The source of deployment %s was not published: %s", deployment.id, exc
        )
        return False
    return True


async def remove_published_source(source: Path | None) -> None:
    """Remove the published source of a deployment."""
    if source is None or not is_published_path(source):
        return
    try:
        shutil.rmtree(source)
    except FileNotFoundError:
        return
    except OSError:
        # The panel user may not own the directory; the privileged daemon
        # removes it instead.
        result = await get_node_executor().remove_item(str(source))
        if not result.ok:
            return


async def deployment_for_path(db: AsyncSession, path: Path) -> Deployment | None:
    """The deployment whose source tree contains *path*."""
    rows = (await db.execute(select(Deployment))).scalars().all()
    for row in rows:
        source = (row.source_path or "").strip()
        if not source:
            continue
        root = Path(source)
        if path == root or root in path.parents:
            return row
    return None


async def note_source_change(db: AsyncSession, path: Path) -> Deployment | None:
    """Record a change of a published source tree.

    The approval of a deployment is bound to the digest of the reviewed
    source tree.  A change in the file manager therefore returns the
    deployment to the review state: the operator reviews the application
    again before it is released.
    """
    deployment = await deployment_for_path(db, path)
    if deployment is None or deployment.status == "deploying":
        return deployment
    source = Path(deployment.source_path)
    try:
        deployment.source_digest = hash_source_tree(source)
    except DeploymentSourceError:
        # The tree is not deployable any more (a link or a special file).
        # The approval is dropped either way.
        deployment.source_digest = ""
    deployment.status = "review"
    deployment.approved_plan = None
    deployment.approved_plan_hash = ""
    deployment.approved_by_id = None
    deployment.approved_at = None
    deployment.error = None
    deployment.plan_hash = await _effective_plan_hash(db, deployment)
    return deployment


async def _effective_plan_hash(db: AsyncSession, deployment: Deployment) -> str:
    """The hash of the plan of a deployment, bound to its identity.

    The helper lives in the deployment API; it is imported here lazily, so
    that the service stays free of an import cycle.
    """
    from app.api.v1.deployments import _effective_plan_hash as effective_plan_hash

    return await effective_plan_hash(db, deployment, deployment.plan or {})


async def _sync_agent_working_dir(db: AsyncSession, old: Path, new: Path) -> None:
    """Keep the working directory of the coding agent in sync.

    The agent works in the source of the application.  When the source is
    published, the agent follows it.
    """
    from app.services.ai_agent import get_settings_row

    row = await get_settings_row(db)
    current = (row.agent_working_dir or "").strip()
    if not current:
        return
    if _same_path(Path(current), old):
        row.agent_working_dir = str(new)
