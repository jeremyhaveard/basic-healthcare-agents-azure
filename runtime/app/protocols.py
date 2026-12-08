"""Uploaded clinical trial protocol PDFs.

The orchestrator keeps each upload in Azure Blob Storage (``PROTOCOL_BLOB_CONTAINER_URL``), under a path
derived from the uploader's Entra object id, so documents survive restarts and scale-to-zero and a user
can only use their own uploads. Only the orchestrator's identity can read or write that container; the
trials agent receives the PDF as an A2A file part. Parsed documents are cached in memory.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import re
import uuid
from dataclasses import dataclass, field

from pypdf import PdfReader

MAX_DOCS = 20
MAX_BYTES = 15 * 1024 * 1024


@dataclass
class ProtocolDoc:
    id: str
    filename: str
    pages: int
    text: str
    content: bytes = field(default=b"", repr=False)  # original PDF, forwarded to the trials agent over A2A
    owner: str = ""  # uploader's Entra object id ("" for documents received over A2A)


_docs: dict[str, ProtocolDoc] = {}


def add_pdf(filename: str, content: bytes, doc_id: str | None = None, owner: str = "") -> ProtocolDoc:
    if len(content) > MAX_BYTES:
        raise ValueError("PDF is larger than 15 MB")
    reader = PdfReader(io.BytesIO(content))
    text = "\n".join((page.extract_text() or "") for page in reader.pages)
    text = re.sub(r"[ \t]+", " ", text)
    if not text.strip():
        raise ValueError("No extractable text in PDF (scanned documents are not supported)")
    if doc_id and doc_id in _docs:  # the same document arriving again (e.g. over A2A in a one-process setup)
        owner = owner or _docs[doc_id].owner
    doc = ProtocolDoc(id=doc_id or uuid.uuid4().hex[:12], filename=filename, pages=len(reader.pages), text=text,
                      content=content, owner=owner)
    if len(_docs) >= MAX_DOCS:
        _docs.pop(next(iter(_docs)))
    _docs[doc.id] = doc
    return doc


def get(doc_id: str) -> ProtocolDoc | None:
    return _docs.get(doc_id)


# ------------------------------------------------------------- durable copy
DOC_ID = re.compile(r"^[a-f0-9]{12}$")


def _blob_name(owner: str, doc_id: str) -> str:
    return f"{hashlib.sha256(owner.encode()).hexdigest()[:32]}/{doc_id}.pdf"


def _container():
    from azure.identity.aio import ManagedIdentityCredential
    from azure.storage.blob.aio import ContainerClient

    from app.config import get_settings

    credential = ManagedIdentityCredential(client_id=os.environ.get("AZURE_CLIENT_ID") or None)
    return ContainerClient.from_container_url(get_settings().protocol_blob_container_url,
                                              credential=credential), credential


def durable() -> bool:
    from app.config import get_settings

    return bool(get_settings().protocol_blob_container_url)


async def persist(doc: ProtocolDoc) -> None:
    """Save the original PDF to Blob Storage (no-op locally)."""
    if not durable():
        return
    container, credential = _container()
    async with container, credential:
        await container.upload_blob(_blob_name(doc.owner, doc.id), doc.content, overwrite=True,
                                    metadata={"filename": re.sub(r"[^A-Za-z0-9._ -]", "_", doc.filename)[:200]})


async def load(doc_id: str, owner: str) -> ProtocolDoc | None:
    """A document the given user uploaded: from the cache, else from Blob Storage (after a restart)."""
    if not DOC_ID.match(doc_id or ""):
        return None
    doc = _docs.get(doc_id)
    if doc is not None:
        return doc if doc.owner == owner else None
    if not durable():
        return None
    from azure.core.exceptions import ResourceNotFoundError

    container, credential = _container()
    async with container, credential:
        try:
            blob = await container.download_blob(_blob_name(owner, doc_id))
        except ResourceNotFoundError:
            return None
        content = await blob.readall()
        filename = (blob.properties.metadata or {}).get("filename") or "protocol.pdf"
    return await asyncio.to_thread(add_pdf, filename, content, doc_id, owner)


async def delete(doc_id: str, owner: str) -> None:
    remove(doc_id)
    if durable() and DOC_ID.match(doc_id or ""):
        container, credential = _container()
        async with container, credential:
            await container.delete_blob(_blob_name(owner, doc_id), delete_snapshots="include")


SECTION_PATTERNS = {
    "inclusion_criteria": r"inclusion criteria",
    "exclusion_criteria": r"exclusion criteria",
    "objectives": r"(?:study )?objectives?",
    "endpoints": r"(?:primary )?endpoints?|outcome measures?",
    "study_design": r"study design",
    "schedule_of_assessments": r"schedule of (?:assessments|activities|events)",
}


def extract_sections(text: str, max_chars: int = 2500) -> dict[str, str]:
    """Best-effort heading-based section extraction (good enough for mock mode)."""
    lower = text.lower()
    hits = []
    for key, pat in SECTION_PATTERNS.items():
        m = re.search(rf"(?m)^\s*(?:\d+(?:\.\d+)*\.?\s*)?(?:{pat})\b", lower)
        if m:
            hits.append((m.start(), key))
    hits.sort()
    sections = {}
    for i, (start, key) in enumerate(hits):
        end = hits[i + 1][0] if i + 1 < len(hits) else len(text)
        sections[key] = text[start:end].strip()[:max_chars]
    return sections


def remove(doc_id: str) -> None:
    _docs.pop(doc_id, None)
