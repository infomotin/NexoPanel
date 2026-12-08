"""The published source directory of an automated deployment.

The hosting plane keeps the files of an application below the web root.  A
deployment of the automated pipeline keeps its source in the private
workspace of the panel.  The source is published below the web root, so that
the file manager shows - and edits - the files of the application, and a
change in the file manager returns the deployment to the review state,
because the approval is bound to the digest of the reviewed source tree.
"""
from __future__ import annotations

import io
import json
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import Deployment
from app.db.session import get_db
from app.services.deployment_publish import (
    is_published,
    note_source_change,
    publish_source,
    published_directory_name,
    published_source_path,
    sanitize_published_name,
)


@asynccontextmanager
async def _session(test_app):
    """A session on the database of the test application."""
    override = test_app.dependency_overrides[get_db]
    generator = override()
    session = await generator.__anext__()
    try:
        yield session
    finally:
        await generator.aclose()


@pytest_asyncio.fixture
async def db_session(test_app) -> AsyncSession:
    """A session on the database of the test application."""
    async with _session(test_app) as session:
        yield session


def _application_archive() -> bytes:
    manifest = json.dumps(
        {
            "name": "sample-app",
            "scripts": {"build": "vite build", "start": "node server.js"},
            "engines": {"node": ">=20.11"},
            "dependencies": {"express": "^4.0.0"},
        }
    ).encode("utf-8")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("package.json", manifest)
        archive.writestr("server.js", "console.log('ready')")
    return output.getvalue()


def _deployment_row(**overrides) -> Deployment:
    """A deployment row with the fields the publisher reads."""
    values = {
        "node_id": "local-node-01",
        "name": "Sample App",
        "domain": "127.0.0.1",
        "binding_type": "ip_port",
        "bind_port": 45890,
        "source_type": "archive",
        "source_reference": "archive upload",
        "source_path": "",
        "source_digest": "",
        "status": "review",
        "runtime": "nodejs",
        "runtime_version": "20.11.0",
        "detected_plan": {},
        "plan": {},
    }
    values.update(overrides)
    return Deployment(**values)


def test_the_name_of_a_published_directory_is_safe() -> None:
    """The name of the directory may not carry a path or a traversal."""
    assert sanitize_published_name("Sample App") == "Sample-App"
    assert sanitize_published_name("../../etc") == "etc"
    assert sanitize_published_name("..") == ""
    assert sanitize_published_name("") == ""
    assert "/" not in sanitize_published_name("a/b")
    assert len(sanitize_published_name("x" * 200)) == 64


def test_a_deployment_owns_the_directory_of_its_name() -> None:
    """The directory of a deployment carries the name of the application."""
    deployment = _deployment_row(name="LaravelRust")
    assert published_directory_name(deployment) == "LaravelRust"
    assert published_source_path(deployment).name == "LaravelRust"


def test_a_deployment_without_a_name_uses_its_route() -> None:
    """Every deployment owns a directory, even without a usable name."""
    deployment = _deployment_row(name="///", domain="129.121.128.122", bind_port=8087)
    assert published_directory_name(deployment) == "129.121.128.122-8087"


async def test_the_source_of_a_deployment_is_published_below_the_web_root(
    test_app, db_session: AsyncSession, tmp_path: Path
) -> None:
    """The published directory holds the files of the application."""
    source = tmp_path / "deployments" / "ingest-abc" / "source"
    source.mkdir(parents=True)
    (source / "server.js").write_text("console.log('ready')", encoding="utf-8")
    (source / "public").mkdir()
    (source / "public" / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")

    deployment = _deployment_row(name="Sample App", source_path=str(source))
    db_session.add(deployment)
    await db_session.flush()
    published = await publish_source(db_session, deployment)
    await db_session.commit()

    assert published == Path(settings.WEB_ROOT_BASE) / "Sample-App"
    assert (published / "server.js").read_text(encoding="utf-8") == "console.log('ready')"
    assert (published / "public" / "index.html").exists()
    # The source is moved, not copied: the workspace does not keep a second
    # copy of the application.
    assert not source.exists()
    assert not source.parent.exists()


async def test_a_published_deployment_is_reported_as_published(
    test_app, db_session: AsyncSession, tmp_path: Path
) -> None:
    """The panel knows that the source of a deployment is published."""
    source = tmp_path / "deployments" / "ingest-abc" / "source"
    source.mkdir(parents=True)
    (source / "server.js").write_text("ready", encoding="utf-8")

    deployment = _deployment_row(source_path=str(source))
    db_session.add(deployment)
    await db_session.flush()
    assert is_published(deployment) is False
    await publish_source(db_session, deployment)
    await db_session.commit()
    assert is_published(deployment) is True


async def test_the_directory_of_another_deployment_is_not_taken_over(
    test_app, db_session: AsyncSession, tmp_path: Path
) -> None:
    """A directory of the hosting plane keeps its content."""
    web_root = Path(settings.WEB_ROOT_BASE)
    (web_root / "Sample-App").mkdir(parents=True, exist_ok=True)
    (web_root / "Sample-App" / "index.html").write_text("mine", encoding="utf-8")

    source = tmp_path / "deployments" / "ingest-abc" / "source"
    source.mkdir(parents=True)
    (source / "server.js").write_text("ready", encoding="utf-8")

    deployment = _deployment_row(source_path=str(source))
    db_session.add(deployment)
    await db_session.flush()
    published = await publish_source(db_session, deployment)
    await db_session.commit()

    assert published.name == "Sample-App-1"
    assert (web_root / "Sample-App" / "index.html").read_text(encoding="utf-8") == "mine"
    assert (published / "server.js").exists()


async def test_a_change_of_the_source_returns_the_deployment_to_the_review(
    test_app, db_session: AsyncSession, tmp_path: Path
) -> None:
    """The approval is bound to the digest of the reviewed source tree."""
    source = tmp_path / "deployments" / "ingest-abc" / "source"
    source.mkdir(parents=True)
    (source / "server.js").write_text("ready", encoding="utf-8")

    deployment = _deployment_row(source_path=str(source), status="succeeded")
    deployment.approved_plan_hash = "abc"
    deployment.approved_plan = {"runtime": "nodejs"}
    db_session.add(deployment)
    await db_session.flush()
    before = deployment.source_digest

    (source / "server.js").write_text("changed", encoding="utf-8")
    changed = await note_source_change(db_session, source / "server.js")
    assert changed is not None
    await db_session.commit()

    assert deployment.source_digest != before
    assert deployment.status == "review"
    assert deployment.approved_plan is None
    assert deployment.approved_plan_hash == ""
    assert deployment.approved_by_id is None


async def test_a_file_outside_of_a_deployment_changes_nothing(
    test_app, db_session: AsyncSession, tmp_path: Path
) -> None:
    """A file of the hosting plane does not touch a deployment."""
    deployment = _deployment_row(status="succeeded")
    db_session.add(deployment)
    await db_session.flush()
    before = deployment.source_digest
    changed = await note_source_change(db_session, tmp_path / "www" / "index.html")
    await db_session.commit()

    assert changed is None
    assert deployment.source_digest == before
    assert deployment.status == "succeeded"


async def test_the_source_of_a_deployment_is_published_by_the_api(
    client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    """The panel publishes the source and reports its directory."""
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "Published Source",
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": "45891",
        },
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()
    deployment_id = deployment["id"]

    source = await client.get(
        f"/api/v1/deployments/{deployment_id}/source", headers=admin_headers
    )
    assert source.status_code == 200, source.text
    report = source.json()
    assert report["published"] is True
    assert report["directory"] == "Published-Source"
    assert report["path"].endswith("/Published-Source")

    # The published directory holds the files of the application and the file
    # manager may open it.
    listing = await client.get(
        "/api/v1/files/list",
        headers=admin_headers,
        params={"path": report["path"]},
    )
    assert listing.status_code == 200, listing.text
    names = {entry["name"] for entry in listing.json()["entries"]}
    assert "package.json" in names
    assert "server.js" in names


async def test_a_change_in_the_file_manager_asks_for_a_new_review(
    client: AsyncClient, admin_headers: dict[str, str], test_app
) -> None:
    """A file that is written into the source invalidates the approval."""
    create = await client.post(
        "/api/v1/deployments/archive",
        headers=admin_headers,
        data={
            "name": "Edited Source",
            "domain": "127.0.0.1",
            "binding_type": "ip_port",
            "bind_port": "45892",
        },
        files={"file": ("sample.zip", _application_archive(), "application/zip")},
    )
    assert create.status_code == 201, create.text
    deployment = create.json()
    deployment_id = deployment["id"]

    source = await client.get(
        f"/api/v1/deployments/{deployment_id}/source", headers=admin_headers
    )
    path = source.json()["path"]
    target = f"{path}/server.js"

    write = await client.post(
        "/api/v1/files/write",
        headers=admin_headers,
        json={"path": target, "content": "console.log('edited')"},
    )
    assert write.status_code == 200, write.text

    override = test_app.dependency_overrides[get_db]
    async with _session(test_app) as session:
        row = (
            await session.execute(select(Deployment).where(Deployment.id == deployment_id))
        ).scalar_one()
        assert row.status == "review"
        assert row.approved_plan is None
        assert row.source_digest != deployment["source_digest"]
