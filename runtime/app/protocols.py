"""In-memory store for uploaded clinical trial protocol PDFs.

Fine for a single-replica demo container. For multiple replicas, move this to
Azure Blob Storage (see docs/PLAN.md).
"""

from __future__ import annotations

import io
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


_docs: dict[str, ProtocolDoc] = {}


def add_pdf(filename: str, content: bytes, doc_id: str | None = None) -> ProtocolDoc:
    if len(content) > MAX_BYTES:
        raise ValueError("PDF is larger than 15 MB")
    reader = PdfReader(io.BytesIO(content))
    text = "\n".join((page.extract_text() or "") for page in reader.pages)
    text = re.sub(r"[ \t]+", " ", text)
    if not text.strip():
        raise ValueError("No extractable text in PDF (scanned documents are not supported)")
    doc = ProtocolDoc(id=doc_id or uuid.uuid4().hex[:12], filename=filename, pages=len(reader.pages), text=text,
                      content=content)
    if len(_docs) >= MAX_DOCS:
        _docs.pop(next(iter(_docs)))
    _docs[doc.id] = doc
    return doc


def get(doc_id: str) -> ProtocolDoc | None:
    return _docs.get(doc_id)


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
