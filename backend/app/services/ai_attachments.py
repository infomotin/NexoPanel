"""Files the operator attaches to an AI prompt.

The assistant has to be able to read what the operator shows it: a screenshot
of an error, a PDF specification, a log file.  This module owns the lifecycle
of those files - validation, private storage, text extraction and the inline
representation that a provider receives.

Security notes:

* The upload is validated twice: the extension picks the expected kind and the
  magic bytes of the content have to match it.  A file named ``report.pdf``
  that is not a PDF is rejected.
* The original name is never used as a path.  A random token names the file
  inside the private attachment directory; a crafted name can not escape it.
* The directory is private to the panel user.  A coding run copies the
  upload into a `0700` staging directory inside its working directory (the
  only tree its own tools may read) and removes it when the run ends; the
  web server of a site cannot walk into that directory.
"""
from __future__ import annotations

import base64
import hashlib
import io
import re
import secrets
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import AIAttachment

# A single upload may not exceed this size.  It is deliberately smaller than
# the archive limit of the deployment module: an attachment is read into the
# memory of the provider call, not extracted on disk.
MAX_FILE_BYTES = 25 * 1024 * 1024
# How many files one message may carry.
MAX_FILES_PER_MESSAGE = 8
# The text of an attachment is cut at a sane size so a large log can not
# exhaust the context window of the model.
MAX_TEXT_CHARS = 20_000
MAX_TOTAL_TEXT_CHARS = 40_000
# Images sent inline are re-encoded to this bound.  A phone screenshot is a
# few megabytes; a provider request should not be.
MAX_IMAGE_DIMENSION = 1600
MAX_INLINE_IMAGE_BYTES = 8 * 1024 * 1024

IMAGE_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}

TEXT_TYPES = {
    ".txt",
    ".text",
    ".md",
    ".markdown",
    ".rst",
    ".csv",
    ".tsv",
    ".log",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".xml",
    ".html",
    ".htm",
    ".css",
    ".scss",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".vue",
    ".py",
    ".php",
    ".rb",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".hpp",
    ".cs",
    ".sh",
    ".bash",
    ".zsh",
    ".sql",
    ".ini",
    ".conf",
    ".cfg",
    ".env",
    ".toml",
    ".properties",
    ".service",
    ".nginx",
}

# Only these provider families accept image content parts.  The local engine
# and an OpenAI-compatible gateway without vision support receive the file
# name and the absolute path instead.
VISION_PROVIDER_KINDS = {"openai", "anthropic"}


class AttachmentError(ValueError):
    """An upload is not accepted (wrong type, too large, empty)."""


@dataclass(frozen=True)
class StoredAttachment:
    """The metadata of one attachment plus the place of its bytes."""

    id: int
    token: str
    filename: str
    stored_name: str
    content_type: str
    kind: str
    size_bytes: int
    sha256: str

    @property
    def path(self) -> Path:
        return settings.AI_ATTACHMENT_DIR / self.stored_name

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "token": self.token,
            "name": self.filename,
            "filename": self.filename,
            "content_type": self.content_type,
            "kind": self.kind,
            "size_bytes": self.size_bytes,
            "size_text": format_size(self.size_bytes),
            "download_url": f"/ai/attachments/{self.id}/download",
        }


def format_size(size: int) -> str:
    """A short human readable size, in the style of the page."""
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(value)}B"
            return f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}GB"


def _safe_filename(name: str) -> str:
    """Reduce a submitted filename to a label that is safe to show."""
    label = Path(name or "").name
    label = label.replace("\\", "/").split("/")[-1]
    # Drop control characters and the separators of a Windows path.
    label = re.sub(r"[\x00-\x1f\x7f<>:\"|?*]", "", label).strip()
    label = re.sub(r"\s+", " ", label)
    if not label:
        label = "attachment"
    if len(label) > 180:
        stem, suffix = label[:180], ""
        if "." in label:
            maybe = label.rsplit(".", 1)
            if len(maybe[1]) <= 12:
                suffix = "." + maybe[1]
                stem = maybe[0][: 180 - len(suffix)]
        label = stem + suffix
    return label


def _classify(filename: str, content_type: str) -> tuple[str, str]:
    """Return ``(kind, suffix)`` for a filename, or raise."""
    suffix = Path(filename or "").suffix.lower()
    if suffix == ".pdf":
        return "pdf", suffix
    if suffix in IMAGE_TYPES:
        return "image", suffix
    if suffix in TEXT_TYPES:
        return "text", suffix
    # No extension: trust a declared text/image type only with the matching
    # magic bytes, which are checked later.
    declared = (content_type or "").lower().split(";")[0].strip()
    if declared == "application/pdf":
        return "pdf", ".pdf"
    if declared.startswith("image/"):
        for candidate, mime in IMAGE_TYPES.items():
            if mime == declared:
                return "image", candidate
    if declared.startswith("text/"):
        return "text", suffix
    raise AttachmentError(
        "This file type is not supported. Attach an image, a PDF or a text file "
        "(txt, md, csv, json, log, source code)."
    )


def _looks_like(kind: str, data: bytes) -> bool:
    """Check the magic bytes of the content against its kind."""
    if not data:
        return False
    if kind == "pdf":
        return b"%PDF-" in data[:1024]
    if kind == "image":
        if data.startswith(b"\xff\xd8\xff"):
            return True  # JPEG
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return True  # PNG
        if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
            return True  # GIF
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return True  # WebP
        if data.startswith(b"BM"):
            return True  # BMP
        if data.startswith(b"II*\x00") or data.startswith(b"MM\x00*"):
            return True  # TIFF
        return False
    if kind == "text":
        # A text file must be valid UTF-8; a NUL byte in the first block is a
        # reliable sign of a binary format with a misleading extension.
        sample = data[:8192]
        if b"\x00" in sample:
            return False
        try:
            sample.decode("utf-8")
        except UnicodeDecodeError:
            return False
        return True
    return True


def validate_upload(filename: str, content_type: str, data: bytes) -> tuple[str, str]:
    """Validate one upload and return ``(kind, suffix)``.

    Raises :class:`AttachmentError` with a message that is safe to show.
    """
    if not data:
        raise AttachmentError(f"'{filename}' is empty.")
    if len(data) > MAX_FILE_BYTES:
        raise AttachmentError(
            f"'{filename}' is larger than {format_size(MAX_FILE_BYTES)}."
        )
    kind, suffix = _classify(filename, content_type)
    if not _looks_like(kind, data):
        expected = {
            "pdf": "a PDF",
            "image": "an image",
            "text": "a UTF-8 text file",
        }[kind]
        raise AttachmentError(f"'{filename}' is not {expected}.")
    return kind, suffix


def content_type_for(suffix: str, declared: str) -> str:
    """The content type the panel stores for a validated upload."""
    if suffix == ".pdf":
        return "application/pdf"
    if suffix in IMAGE_TYPES:
        return IMAGE_TYPES[suffix]
    declared_type = (declared or "").split(";")[0].strip()
    if declared_type.startswith("text/"):
        return declared_type
    if suffix in {".json"}:
        return "application/json"
    if suffix in {".xml"}:
        return "application/xml"
    if suffix in {".html", ".htm"}:
        return "text/html"
    if suffix in {".csv"}:
        return "text/csv"
    return "text/plain"


def _attachment_from_row(row: AIAttachment) -> StoredAttachment:
    return StoredAttachment(
        id=row.id,
        token=row.token,
        filename=row.filename,
        stored_name=row.stored_name,
        content_type=row.content_type,
        kind=row.kind,
        size_bytes=row.size_bytes,
        sha256=row.sha256,
    )


async def save_upload(
    db: AsyncSession,
    *,
    filename: str,
    content_type: str,
    data: bytes,
    created_by: str = "",
) -> StoredAttachment:
    """Validate, store and record one uploaded file."""
    kind, suffix = validate_upload(filename, content_type, data)
    root = settings.AI_ATTACHMENT_DIR
    root.mkdir(parents=True, exist_ok=True)
    try:
        root.chmod(0o700)
    except OSError:
        pass

    token = secrets.token_hex(16)
    stored_name = f"{token}{suffix}"
    path = root / stored_name
    # "x" refuses to overwrite a file that already exists.
    with open(path, "xb") as handle:
        handle.write(data)
    try:
        path.chmod(0o600)
    except OSError:
        pass

    row = AIAttachment(
        token=token,
        filename=_safe_filename(filename),
        stored_name=stored_name,
        content_type=content_type_for(suffix, content_type),
        kind=kind,
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        created_by=created_by or "",
    )
    db.add(row)
    await db.flush()
    return _attachment_from_row(row)


async def load_many(
    db: AsyncSession, attachment_ids: Iterable[int]
) -> list[StoredAttachment]:
    """Load the attachments of one message.

    Raises :class:`AttachmentError` when an id is unknown, so a request can
    not silently send a prompt that references a file which does not exist.
    """
    ids: list[int] = []
    for raw in attachment_ids:
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise AttachmentError("An attachment id is invalid.") from exc
        if value > 0 and value not in ids:
            ids.append(value)
    if not ids:
        return []
    if len(ids) > MAX_FILES_PER_MESSAGE:
        raise AttachmentError(
            f"At most {MAX_FILES_PER_MESSAGE} files may be attached to one message."
        )
    rows = (
        (await db.execute(select(AIAttachment).where(AIAttachment.id.in_(ids))))
        .scalars()
        .all()
    )
    by_id = {row.id: row for row in rows}
    missing = [str(value) for value in ids if value not in by_id]
    if missing:
        raise AttachmentError(
            "The attachment was not found: " + ", ".join(missing)
        )
    return [_attachment_from_row(by_id[value]) for value in ids]


async def delete_attachment(db: AsyncSession, attachment: StoredAttachment) -> None:
    row = await db.get(AIAttachment, attachment.id)
    if row is None:
        return
    await db.delete(row)
    await db.flush()
    try:
        attachment.path.unlink(missing_ok=True)
    except OSError:
        pass


def _read_bytes(attachment: StoredAttachment) -> bytes:
    try:
        return attachment.path.read_bytes()
    except OSError as exc:
        raise AttachmentError(
            f"The content of '{attachment.filename}' is no longer available."
        ) from exc


def extract_text(attachment: StoredAttachment) -> str:
    """The text of a text file or a PDF, cut to a sane size."""
    if attachment.kind not in {"text", "pdf"}:
        return ""
    data = _read_bytes(attachment)
    if attachment.kind == "text":
        text = data.decode("utf-8", errors="replace")
    else:
        text = _extract_pdf_text(data)
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS] + "\n\n[the attachment was truncated]"
    return text


def _extract_pdf_text(data: bytes) -> str:
    """Extract the text layer of a PDF without a system dependency."""
    try:
        from pypdf import PdfReader  # imported lazily: the module is optional
    except Exception:  # noqa: BLE001 - the caller falls back to the path
        return ""
    try:
        reader = PdfReader(io.BytesIO(data))
        pages: list[str] = []
        for page in reader.pages:
            pages.append(page.extract_text() or "")
        return "\n".join(pages).strip()
    except Exception:  # noqa: BLE001 - an unreadable PDF is reported by name
        return ""


def _inline_image(attachment: StoredAttachment) -> dict[str, str] | None:
    """Re-encode an image for a vision provider.

    The returned dictionary carries base64 data and the media type of the
    encoded form.  Pillow is available through ``qrcode[pil]``; if it is not,
    the original bytes are used when they are small enough.
    """
    data = _read_bytes(attachment)
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(data)) as image:
            image = ImageOps.exif_transpose(image)
            if image.mode not in {"RGB", "L"}:
                image = image.convert("RGB")
            if max(image.size) > MAX_IMAGE_DIMENSION:
                image.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION))
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=85, optimize=True)
            encoded = buffer.getvalue()
            if encoded:
                return {
                    "media_type": "image/jpeg",
                    "data": base64.b64encode(encoded).decode("ascii"),
                }
    except Exception:  # noqa: BLE001 - fall back to the original bytes
        pass
    if len(data) <= MAX_INLINE_IMAGE_BYTES and attachment.content_type.startswith("image/"):
        return {
            "media_type": attachment.content_type,
            "data": base64.b64encode(data).decode("ascii"),
        }
    return None


def supports_vision(provider_kind: str) -> bool:
    return (provider_kind or "").lower() in VISION_PROVIDER_KINDS


def augment_message(
    message: str,
    attachments: list[StoredAttachment],
    *,
    provider_kind: str = "",
) -> tuple[str, list[dict[str, str]]]:
    """Build the text and the inline images of one chat turn.

    Text and PDF attachments are inlined, an image becomes an image content
    part for a vision provider and a path reference for every other provider
    (including the coding agent, whose own file tools can read it).
    """
    if not attachments:
        return message, []

    blocks: list[str] = []
    images: list[dict[str, str]] = []
    vision = supports_vision(provider_kind)
    total_chars = 0
    for attachment in attachments:
        header = (
            f"Attachment: {attachment.filename} "
            f"({attachment.content_type}, {format_size(attachment.size_bytes)})"
        )
        if attachment.kind == "image":
            if vision:
                inline = _inline_image(attachment)
                if inline is not None:
                    images.append(inline)
                    blocks.append(f"[{header} - attached as an image]")
                    continue
            blocks.append(
                f"[{header} - the image is not inlined for this model; "
                f"the file is stored at {attachment.path}]"
            )
            continue
        if attachment.kind in {"text", "pdf"}:
            text = extract_text(attachment)
            if text:
                remaining = max(0, MAX_TOTAL_TEXT_CHARS - total_chars)
                if remaining <= 0:
                    blocks.append(f"[{header}] (omitted: the context is full)")
                    continue
                text = text[:remaining]
                total_chars += len(text)
                label = "PDF" if attachment.kind == "pdf" else "text"
                blocks.append(f"--- {label} attachment: {header} ---\n{text}\n--- end of {attachment.filename} ---")
                continue
            blocks.append(
                f"[{header} - the text layer could not be extracted; "
                f"the file is stored at {attachment.path}]"
            )
            continue
        blocks.append(f"[{header} - saved at {attachment.path}]")

    if not blocks:
        return message, images
    return f"{message.rstrip()}\n\n" + "\n\n".join(blocks), images


def cli_sources(attachments: list[StoredAttachment]) -> list[tuple[str, str]]:
    """The private path and the original name of each coding-run attachment.

    The name is kept so the staged copy keeps the label the operator chose
    (``evidence.log``) instead of the random token of the private store.
    """
    sources: list[tuple[str, str]] = []
    for attachment in attachments:
        path = attachment.path
        if path.is_file():
            sources.append((str(path), attachment.filename))
    return sources


def cleanup_missing_files(attachments: list[StoredAttachment]) -> list[StoredAttachment]:
    """Drop attachments whose bytes disappeared below the panel."""
    return [attachment for attachment in attachments if attachment.path.is_file()]


def _unique_name(name: str, used: set[str]) -> str:
    """Keep two attachments with the same name apart."""
    candidate = name
    if candidate not in used:
        used.add(candidate)
        return candidate
    stem = Path(name).stem
    suffix = Path(name).suffix
    index = 2
    while f"{stem}-{index}{suffix}" in used:
        index += 1
    candidate = f"{stem}-{index}{suffix}"
    used.add(candidate)
    return candidate


def stage_paths(
    items: Iterable[str | tuple[str, str]], working_dir: str | Path
) -> tuple[Path | None, list[str]]:
    """Copy the attachments into a hidden directory of a coding run.

    An item is either a path or ``(path, name)``.  The OpenCode CLI attaches a
    file by its path, and the agent's own tools are bounded by its working
    directory.  The upload therefore has to be *inside* the source the agent
    may read.  The copy is removed again when the run has finished.

    Returns the staging directory (or ``None``) and the POSIX paths relative
    to the working directory.
    """
    sources = list(items)
    if not sources:
        return None, []
    root = Path(working_dir)
    staging = root / ".nexopanel" / "attachments" / secrets.token_hex(6)
    try:
        staging.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        raise AttachmentError(
            "The selected source folder is not writable, so the attached files "
            "could not be staged for the coding agent."
        ) from exc
    # The working directory may be a web root.  The staging tree is private to
    # the panel user, so the web server of the site cannot serve an upload
    # while the agent reads it.
    for directory in (root / ".nexopanel", root / ".nexopanel" / "attachments", staging):
        try:
            directory.chmod(0o700)
        except OSError:
            pass

    staged: list[str] = []
    used: set[str] = set()
    try:
        for item in sources:
            if isinstance(item, tuple):
                raw, label = item
            else:
                raw, label = item, ""
            source = Path(str(raw))
            try:
                data = source.read_bytes()
            except OSError as exc:
                raise AttachmentError(
                    "An attached file is no longer available."
                ) from exc
            name = _unique_name(_safe_filename(label or source.name), used)
            target = staging / name
            try:
                with open(target, "xb") as handle:
                    handle.write(data)
                target.chmod(0o600)
            except OSError as exc:
                raise AttachmentError(
                    "The attached files could not be staged for the coding agent."
                ) from exc
            staged.append(target.relative_to(root).as_posix())
    except AttachmentError:
        cleanup_staging(staging)
        raise
    return staging, staged


def cleanup_staging(staging: Path | None) -> None:
    """Remove the staging directory of a finished coding run."""
    if staging is None:
        return
    try:
        shutil.rmtree(staging, ignore_errors=True)
    except OSError:
        return
    # Remove the empty parents the panel created, without touching a user
    # directory that already existed.
    for parent in (staging.parent, staging.parent.parent):
        try:
            parent.rmdir()
        except OSError:
            break
