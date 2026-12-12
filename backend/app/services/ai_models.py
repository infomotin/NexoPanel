"""Management of the local models of the built-in inference engine.

The panel lets the operator

* see which GGUF models are installed on the host,
* search the Hugging Face catalogue for GGUF models,
* download a model from Hugging Face in the background,
* activate a model (the engine and the OpenCode agent are switched over),
* delete a model that is no longer needed.

The models live in ``/var/lib/nexopanel/llm/models`` and are owned by the
``nexopanel`` user, so the download runs unprivileged. Only the activation
step needs the privileged daemon: it rewrites the engine's environment file
while keeping the shared secret intact.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx

from app.services import ai_local, ai_opencode

# Where the GGUF models are stored.
MODELS_DIR = Path(ai_local.LLM_MODELS_DIR)

# The Hugging Face endpoints.
HF_API = "https://huggingface.co/api/models"
HF_RESOLVE = "https://huggingface.co/{repo}/resolve/main/{filename}"

# A safe model alias: it is passed to llama.cpp as `--alias`.
ALIAS_RE = re.compile(r"[^A-Za-z0-9._-]+")

# The maximum size of a model the panel will download (8 GiB).
MAX_MODEL_BYTES = 8 * 1024 * 1024 * 1024

# How long a freshly started engine gets to load its model before the switch
# is treated as failed and rolled back.
ENGINE_START_TIMEOUT_SECONDS = 90.0
ENGINE_ROLLBACK_TIMEOUT_SECONDS = 120.0

# The download jobs, keyed by their id. The jobs live in the memory of the
# API process; a restart simply forgets the progress of a running download.
_JOBS: dict[str, dict[str, Any]] = {}


class ModelError(RuntimeError):
    """Raised when a model operation fails."""


# ---------------------------------------------------------------------------
# Local models
# ---------------------------------------------------------------------------
def model_alias_for(filename: str) -> str:
    """The alias the engine publishes a model under."""
    stem = Path(filename).stem
    alias = ALIAS_RE.sub("-", stem).strip("-")
    if not alias:
        alias = "nexopanel-model"
    return alias[:64]


def list_local_models() -> list[dict[str, Any]]:
    """The GGUF models installed on this host."""
    models: list[dict[str, Any]] = []
    try:
        entries = sorted(MODELS_DIR.glob("*.gguf"))
    except OSError:
        return models

    active_path = str(ai_local.engine_model_path())
    for entry in entries:
        try:
            info = entry.stat()
        except OSError:
            continue
        models.append(
            {
                "name": entry.name,
                "path": str(entry),
                "alias": model_alias_for(entry.name),
                "size": info.st_size,
                "size_human": human_size(info.st_size),
                "modified_at": info.st_mtime,
                "active": str(entry) == active_path,
            }
        )
    return models


def human_size(size: int) -> str:
    """A readable file size."""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TB"


def find_local_model(name: str) -> Path | None:
    """The path of an installed model, or ``None``."""
    if not name or "/" in name or ".." in name:
        return None
    candidate = Path(name)
    if candidate.is_absolute():
        return None
    candidate = MODELS_DIR / candidate
    if not candidate.name.endswith(".gguf"):
        return None
    try:
        if candidate.is_file():
            return candidate
    except OSError:
        return None
    return None


def delete_model(name: str) -> None:
    """Delete an installed model. The active model cannot be deleted."""
    path = find_local_model(name)
    if path is None:
        raise ModelError(f"Unknown model: {name}")
    if str(path) == str(ai_local.engine_model_path()):
        raise ModelError("The model that is currently running cannot be deleted.")
    try:
        path.unlink()
    except OSError as exc:
        raise ModelError(f"The model could not be deleted: {exc.strerror or exc}") from exc


async def _wait_for_engine(alias: str, timeout: float | None = None) -> bool:
    """Wait until the engine serves *alias*.

    A GGUF model may take a while to load (a large one on CPU takes minutes).
    ``/health`` answers with 503 while the model is loading, so
    :func:`ai_local.probe_engine` reports ``running`` only once the engine is
    ready to serve a request.
    """
    if timeout is None:
        timeout = ENGINE_START_TIMEOUT_SECONDS
    started = time.monotonic()
    while True:
        status = await ai_local.probe_engine(timeout=3.0)
        if status.get("running"):
            models = status.get("models") or []
            if not alias or str(status.get("alias") or "") == alias or alias in models:
                return True
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            return False
        await asyncio.sleep(min(2.0, remaining))


async def activate_model(name: str, executor: Any) -> dict[str, Any]:
    """Switch the engine (and the OpenCode agent) over to another model.

    The switch is verified before it is kept: a model whose architecture the
    installed llama.cpp build cannot load would otherwise leave every AI
    feature answering "ECONNREFUSED" until an operator noticed.  When the
    engine does not come up, the previous model is restored and the caller
    gets a readable error.
    """
    path = find_local_model(name)
    if path is None:
        raise ModelError(f"Unknown model: {name}")

    previous = ai_local.read_engine_env()
    alias = model_alias_for(path.name)
    result = await executor.set_llm_model(str(path), alias)
    if not result.ok:
        raise ModelError(result.stderr or "The engine configuration could not be updated.")

    # Restart the engine so it serves the new model.
    restart = await executor.run_command(
        ["/bin/systemctl", "restart", ai_local.LLM_SERVICE_UNIT], timeout=120
    )
    if not restart.ok:
        raise ModelError(restart.stderr or "The inference engine could not be restarted.")

    if not await _wait_for_engine(alias):
        # The new model did not load.  Put the previous one back so the panel
        # does not stay without a local model.
        previous_path = str(previous.get("LLM_MODEL") or "")
        previous_alias = str(previous.get("LLM_ALIAS") or "")
        restored = False
        if previous_path and previous_alias and previous_path != str(path):
            rollback = await executor.set_llm_model(previous_path, previous_alias)
            if rollback.ok:
                await executor.run_command(
                    ["/bin/systemctl", "restart", ai_local.LLM_SERVICE_UNIT], timeout=120
                )
                await _wait_for_engine(previous_alias, timeout=ENGINE_ROLLBACK_TIMEOUT_SECONDS)
                restored = True
        message = (
            f"The inference engine could not load '{path.name}'. The installed "
            "llama.cpp build may not support this model architecture, or the "
            "file is damaged."
        )
        message += (
            " The previous model was restored."
            if restored
            else " Choose another model."
        )
        raise ModelError(message)

    # The OpenCode agent keeps its own provider configuration: rewrite it so
    # the agent talks to the same model as the panel.
    sync_agent_config()

    return {
        "model": path.name,
        "alias": alias,
        "path": str(path),
        "engine": (restart.stdout or "").strip(),
    }


def sync_agent_config() -> bool:
    """Rewrite the OpenCode configuration for the model that is now active.

    The API-key based providers the operator connected to the coding agent
    are preserved: switching the local model must not disconnect them.

    Returns ``True`` when the configuration changed.
    """
    alias = ai_local.engine_alias()
    model_path = ai_local.engine_model_path()
    model_name = Path(model_path).name if model_path else alias
    base_url = ai_local.engine_base_url()
    context = ai_local.engine_context_size() or 16384
    # A local default follows the active model.  When the local model is
    # replaced, an old "nexopanel-local/<previous>" reference would point at
    # a model the engine no longer serves; let the builder use the new one.
    configured = ai_opencode.configured_agent_model()
    if ai_opencode.model_uses_provider(configured, ai_opencode.LOCAL_PROVIDER_ID):
        configured = ""
    config = ai_opencode.build_agent_config(
        model_id=alias,
        model_name=model_name,
        base_url=base_url,
        context_size=context,
        output_tokens=4096,
        extra_providers=ai_opencode.current_extra_providers(),
        model=configured,
    )
    return ai_opencode.write_agent_config(config)


# ---------------------------------------------------------------------------
# Hugging Face
# ---------------------------------------------------------------------------
async def search_huggingface(query: str, limit: int = 20) -> list[dict[str, Any]]:
    """Search the Hugging Face catalogue for GGUF models."""
    query = (query or "").strip()
    if not query:
        return []
    params = {
        "search": query,
        "filter": "gguf",
        "limit": str(max(1, min(int(limit or 20), 50))),
        "sort": "downloads",
        "direction": "-1",
    }
    url = f"{HF_API}?{httpx.QueryParams(params)}"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0), follow_redirects=True) as client:
            res = await client.get(url, headers={"user-agent": "NexoPanel/1.0"})
        if res.status_code >= 400:
            raise ModelError(f"Hugging Face answered HTTP {res.status_code}.")
        payload = res.json()
    except httpx.HTTPError as exc:
        raise ModelError(f"Hugging Face could not be reached: {exc}") from exc
    except ValueError as exc:
        raise ModelError("Hugging Face did not return a readable answer.") from exc

    results: list[dict[str, Any]] = []
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, dict):
            continue
        repo = str(item.get("id") or item.get("modelId") or "")
        if not repo:
            continue
        results.append(
            {
                "repo": repo,
                "name": repo.split("/")[-1],
                "author": repo.split("/")[0] if "/" in repo else "",
                "downloads": int(item.get("downloads") or 0),
                "likes": int(item.get("likes") or 0),
                "gated": bool(item.get("gated")),
                "private": bool(item.get("private")),
                "tags": [str(tag) for tag in (item.get("tags") or [])][:12],
            }
        )
    return results


async def list_huggingface_files(repo: str) -> list[dict[str, Any]]:
    """The GGUF files of a Hugging Face repository."""
    repo = (repo or "").strip()
    if not repo or repo.count("/") != 1 or ".." in repo:
        raise ModelError("Invalid Hugging Face repository.")
    url = f"{HF_API}/{repo}?blobs=true"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0), follow_redirects=True) as client:
            res = await client.get(url, headers={"user-agent": "NexoPanel/1.0"})
        if res.status_code >= 400:
            raise ModelError(f"Hugging Face answered HTTP {res.status_code}.")
        payload = res.json()
    except httpx.HTTPError as exc:
        raise ModelError(f"Hugging Face could not be reached: {exc}") from exc
    except ValueError as exc:
        raise ModelError("Hugging Face did not return a readable repository listing.") from exc

    files: list[dict[str, Any]] = []
    for sibling in payload.get("siblings") or []:
        if not isinstance(sibling, dict):
            continue
        name = str(sibling.get("rfilename") or "")
        if not name.endswith(".gguf"):
            continue
        files.append({"name": name, "size": int((sibling.get("lfs") or {}).get("size") or 0)})
    files.sort(key=lambda item: item["name"])
    return files


def download_url(repo: str, filename: str) -> str:
    """The direct download URL of a file in a Hugging Face repository."""
    return HF_RESOLVE.format(repo=repo, filename=filename)


def start_download(repo: str, filename: str) -> dict[str, Any]:
    """Start a model download in the background."""
    repo = (repo or "").strip()
    filename = (filename or "").strip()
    if not repo or repo.count("/") != 1 or ".." in repo:
        raise ModelError("Invalid Hugging Face repository.")
    if not filename.endswith(".gguf") or ".." in filename or filename.startswith("/"):
        raise ModelError("Invalid model file name.")

    job_id = f"dl-{int(time.time() * 1000)}"
    job = {
        "id": job_id,
        "repo": repo,
        "filename": filename,
        "status": "queued",
        "downloaded": 0,
        "total": 0,
        "percent": 0.0,
        "detail": "",
        "started_at": time.time(),
        "finished_at": 0.0,
    }
    _JOBS[job_id] = job
    task = asyncio.create_task(_run_download(job))
    job["task"] = task
    return job


def get_job(job_id: str) -> dict[str, Any] | None:
    """The state of a download job."""
    job = _JOBS.get(job_id)
    if job is None:
        return None
    return {key: value for key, value in job.items() if key != "task"}


def list_jobs() -> list[dict[str, Any]]:
    """The download jobs of this process, newest first."""
    jobs = [get_job(job_id) for job_id in _JOBS]
    return sorted(
        [job for job in jobs if job],
        key=lambda job: job.get("started_at") or 0,
        reverse=True,
    )


async def _run_download(job: dict[str, Any]) -> None:
    """Download one model file and report the progress."""
    repo = str(job["repo"])
    filename = str(job["filename"])
    # A file may live in a subdirectory of the repository; the models are kept
    # flat in the model directory.
    target = MODELS_DIR / Path(filename).name
    job["status"] = "downloading"
    url = download_url(repo, filename)

    partial = MODELS_DIR / f".{target.name}.part"
    try:
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0), follow_redirects=True) as client:
            async with client.stream("GET", url, headers={"user-agent": "NexoPanel/1.0"}) as res:
                if res.status_code >= 400:
                    job["status"] = "failed"
                    job["detail"] = f"Hugging Face answered HTTP {res.status_code}."
                    return
                total = int(res.headers.get("content-length") or 0)
                if total and total > MAX_MODEL_BYTES:
                    job["status"] = "failed"
                    job["detail"] = "The model is larger than 8 GiB and was not downloaded."
                    return
                job["total"] = total
                downloaded = 0
                last_update = time.monotonic()
                with open(partial, "wb") as handle:
                    async for chunk in res.aiter_bytes(chunk_size=1024 * 256):
                        if not chunk:
                            continue
                        handle.write(chunk)
                        downloaded += len(chunk)
                        now = time.monotonic()
                        if now - last_update >= 0.5:
                            job["downloaded"] = downloaded
                            if total:
                                job["percent"] = round(downloaded * 100 / total, 1)
                            last_update = now
                job["downloaded"] = downloaded
                if total:
                    job["percent"] = round(downloaded * 100 / total, 1)

        os.replace(partial, target)
        job["status"] = "completed"
        job["detail"] = f"{target.name} was downloaded."
        job["filename"] = filename
        job["local_name"] = target.name
        job["finished_at"] = time.time()
    except Exception as exc:  # noqa: BLE001 - the failure is reported to the UI
        job["status"] = "failed"
        job["detail"] = f"The download failed: {exc}"
        job["finished_at"] = time.time()
        try:
            if partial.exists():
                partial.unlink()
        except OSError:
            pass
