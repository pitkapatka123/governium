"""
Document ingestion pipeline for the Governium contract agent.
Extracts text from PDFs and DOCX files, chunks intelligently, stores in ChromaDB.

Handles two document types:
  Type A — Prose (contracts, technical descriptions, contract clauses)
           Split on section/clause boundaries with overlap.
  Type B — Tabular (BOMs, quantity surveys)
           Keep table sections together with context headers.

Type C (scanned docs with garbage OCR) are detected and blocked.
Drawings are detected by filename, text-extracted, and tagged for future vision enrichment.

v1.1 additions:
  - merge_small_chunks() — merge adjacent chunks < 200 chars
  - PII detection + pseudonymization via pii.py
  - Metadata fields: book_type, document_type, edition_year, design_part,
    copyright_consent_ref, data_subject_ids, sensitivity_level (ADR #12)
  - Document type routing: DESIGN → consent check, COST → metadata tagging
  - Tenant-scoped collection naming: tenant_{id}_level_{n}

Usage:
    python3 -m contract_agent.data.ingest /path/to/documents/
    python3 -m contract_agent.data.ingest /path/to/single_file.pdf
    python3 -m contract_agent.data.ingest /path/to/documents/ --dry-run
"""

import os
import re
import sys
import json
import hashlib
import logging
from pathlib import Path
from . import get_embedding_function
from ..logging_utils import hash_filename

logger = logging.getLogger(__name__)

# P04 fix: pre-compiled section-boundary regexes (were inside function
# bodies, recompiled on every call). Moved to module level to avoid
# per-invocation overhead.

# Used by _chunk_prose_document() for contract clause/section splitting.
_PROSE_SECTION_RE = re.compile(
    r'\n\s*('
    r'(?:Sub-[Cc]lause\s+)?\d{1,2}\.\d{1,2}(?:\.\d{1,2})?\.?\s'  # numbered clauses
    r'|Чл\.\s?\d+\.?\s'                                            # Bulgarian articles
    r'|\d{1,2}\.\s+[А-ЯA-Z]'                                      # numbered sections
    r'|[ІIIVXVL]{1,4}\.\s+[А-ЯA-Z]'                               # Roman numerals
    r')',
    re.MULTILINE,
)

# Used by _chunk_tabular_document() for Roman numeral section splitting.
_TABULAR_SECTION_RE = re.compile(
    r'\n\s*([ІIIVXVL]{1,4})\s*\n',
    re.MULTILINE,
)

# Default boilerplate patterns — can be overridden per-tenant
DEFAULT_BOILERPLATE_PATTERNS = [
    r'^\s*\d+\s*$',  # standalone page numbers
    r'^[\s≈]+$',     # drawing border/frame characters
]

# Filename patterns that indicate engineering drawings — extract text but tag as drawing
DRAWING_PATTERNS = [
    r'^E-\d{2}[_\s]',              # E-01, E-02, ... E-38
    r'^A-\d{2}[_\s-]',             # A-00, A-01, ... A-04
    r'MASTER\s*LAYOUT',
    r'SUPPORT\s*STRUCTURE',
    r'FOUNDATION\s*TS',
    r'FENCE\+?ROADS',
    r'General\s*plan',
    r'\.dwg$',
]

def is_drawing(filename: str) -> bool:
    """Detect engineering drawings by filename pattern."""
    for pattern in DRAWING_PATTERNS:
        if re.search(pattern, filename, re.IGNORECASE):
            return True
    return False

def strip_boilerplate(text: str, patterns: list = None) -> str:
    """Remove repeated headers, footers, and page numbers."""
    if patterns is None:
        patterns = DEFAULT_BOILERPLATE_PATTERNS
    lines = text.split("\n")
    cleaned = []
    for line in lines:
        stripped = line.strip()
        is_boilerplate = False
        for pattern in patterns:
            if re.match(pattern, stripped, re.IGNORECASE):
                is_boilerplate = True
                break
        if not is_boilerplate:
            cleaned.append(line)
    return "\n".join(cleaned)

def strip_toc_from_page(text: str) -> tuple[str, bool]:
    """
    Check if page is TOC. If mostly TOC, return only the non-TOC lines.
    Returns (cleaned_text, was_toc_page).
    """
    lines = text.strip().split("\n")
    non_empty = [l for l in lines if l.strip()]

    if len(non_empty) < 3:
        return text, False

    keep_lines = []
    toc_count = 0

    for line in lines:
        stripped = line.strip()
        is_toc_line = False

        if re.search(r'\.{3,}\s*\d+\s*$', stripped):
            is_toc_line = True
        elif re.match(r'^\d{1,2}\.\d{0,2}\.?\d{0,2}\.?\s*$', stripped):
            is_toc_line = True

        if is_toc_line:
            toc_count += 1
        else:
            keep_lines.append(line)

    if len(non_empty) > 0 and toc_count / len(non_empty) > 0.5:
        cleaned = "\n".join(keep_lines).strip()
        return cleaned, True

    return text, False



def extract_pdf_text(filepath: str) -> list[dict]:
    """
    Extract text from PDF, page by page.
    Skips blank pages. Strips TOC lines from TOC-heavy pages.
    Returns list of {"page": int, "text": str}
    """
    import fitz  # PyMuPDF

    doc = fitz.open(filepath)
    pages = []
    for i, page in enumerate(doc):
        text = page.get_text()
        if not text.strip():
            continue

        text, was_toc = strip_toc_from_page(text)
        if was_toc:
            print(f"    Stripped TOC from page {i + 1}")

        text = strip_boilerplate(text)

        if text.strip():
            pages.append({"page": i + 1, "text": text})

    doc.close()
    return pages


def extract_docx_text(filepath: str) -> list[dict]:
    """
    Extract text from DOCX file — both paragraphs AND tables, in document order.
    Uses doc.element.body to iterate children in the order they appear,
    so tables are interleaved with their surrounding context.
    Returns list with single entry (DOCX doesn't have page numbers).
    """
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = docx.Document(filepath)
    parts = []

    for element in doc.element.body:
        # Paragraph
        if element.tag.endswith('}p'):
            para = Paragraph(element, doc)
            if para.text.strip():
                parts.append(para.text)

        # Table
        elif element.tag.endswith('}tbl'):
            table = Table(element, doc)
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells]
                if any(c for c in cells):
                    parts.append(" | ".join(cells))

    full_text = "\n".join(parts)

    if not full_text.strip():
        return []

    return [{"page": 1, "text": full_text}]


def extract_xlsx_text(filepath: str) -> list[dict]:
    """
    Extract text from Excel files (.xlsx).
    Each sheet becomes a separate entry.
    """
    import openpyxl

    wb = openpyxl.load_workbook(filepath, data_only=True)
    sheets = []

    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        rows = []
        for row in ws.iter_rows(values_only=True):
            cells = [str(c) if c is not None else "" for c in row]
            if any(c.strip() for c in cells):
                rows.append(" | ".join(cells))

        if rows:
            text = f"Sheet: {sheet_name}\n" + "\n".join(rows)
            sheets.append({"page": sheet_name, "text": text})

    wb.close()
    return sheets

def extract_xls_text(filepath: str) -> list[dict]:
    """
    Extract text from .xls files (legacy Excel format).
    openpyxl cannot read .xls — requires xlrd.
    Each sheet becomes a separate entry.
    """
    import xlrd

    wb = xlrd.open_workbook(filepath)
    sheets = []

    for sheet_name in wb.sheet_names():
        ws = wb.sheet_by_name(sheet_name)
        rows = []
        for row_idx in range(ws.nrows):
            cells = [str(ws.cell_value(row_idx, col)) if ws.cell_value(row_idx, col) != "" else ""
                     for col in range(ws.ncols)]
            if any(c.strip() for c in cells):
                rows.append(" | ".join(cells))

        if rows:
            text = f"Sheet: {sheet_name}\n" + "\n".join(rows)
            sheets.append({"page": sheet_name, "text": text})

    return sheets

# --- Document Type Detection ---

def extract_doc_text(filepath: str) -> list[dict]:
    """
    Extract text from .doc files (legacy Word format).
    python-docx cannot read .doc — converts via LibreOffice first.
    """
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        result = subprocess.run(
            ["libreoffice", "--headless", "--convert-to", "docx", "--outdir", tmpdir, filepath],
            capture_output=True, timeout=60
        )
        if result.returncode != 0:
            raise RuntimeError(f"LibreOffice conversion failed: {result.stderr.decode()}")

        basename = os.path.splitext(os.path.basename(filepath))[0]
        converted = os.path.join(tmpdir, basename + ".docx")

        if not os.path.exists(converted):
            raise RuntimeError(f"Converted file not found: {converted}")

        return extract_docx_text(converted)

# Patterns that indicate prose with numbered sections
SECTION_PATTERNS = [
    # Clause numbers, e.g. "1.1", "20.2.1", "Sub-clause 18.2"
    r'(?:Sub-[Cc]lause\s+)?\d{1,2}\.\d{1,2}(?:\.\d{1,2})?',
    # Bulgarian numbered sections: "1.", "8.1.", "13.3."
    r'^\d{1,2}\.\d{0,2}\.?\s+[А-ЯA-Z]',
    # Legal articles: "Чл.1.", "Чл.15."
    r'^Чл\.\s?\d+',
    # Roman numeral sections: "І.", "ІІ.", "IV."
    r'^[ІIІIVXVL]+\.\s',
]

# Patterns that indicate tabular/BOM content
TABLE_PATTERNS = [
    r'(?:брой|метра|м\.л\.|м2|пакета|комплект)',  # Bulgarian units
    r'(?:Количество|Мерна единица|Общо количество)',  # BOM headers
    r'(?:Ед\. мярка|К-во|Вид работа)',  # KS headers
]


def detect_document_type(full_text: str) -> str:
    """
    Detect whether document is Type A (prose) or Type B (tabular).
    Returns 'prose' or 'tabular'.
    """
    section_hits = 0
    table_hits = 0

    for pattern in SECTION_PATTERNS:
        section_hits += len(re.findall(pattern, full_text, re.MULTILINE))

    for pattern in TABLE_PATTERNS:
        table_hits += len(re.findall(pattern, full_text, re.MULTILINE))

    if table_hits > 5 and table_hits > section_hits:
        return "tabular"

    return "prose"


# --- Chunking ---

def _find_word_boundary(text: str, pos: int) -> int:
    """
    Find the nearest word boundary at or before pos.
    Prevents slicing mid-word in overlap regions.
    """
    if pos >= len(text):
        return len(text)
    if pos <= 0:
        return 0
    while pos > 0 and text[pos] not in (' ', '\n', '\t'):
        pos -= 1
    return pos if pos > 0 else 0


def chunk_prose(pages: list[dict], max_chunk_size: int = 800,
                overlap: int = 150) -> list[dict]:
    """
    Chunk prose documents on section/clause boundaries.

    Logic:
    1. Concatenate all pages into one text with page markers.
    2. Split on section heading patterns.
    3. If a section is too long, split on paragraph boundaries.
    4. If a paragraph is too long, hard-split at word boundaries.
    5. Apply overlap between consecutive chunks (word-boundary aware).
    6. Attach metadata: page number(s), section heading if detected.
    """
    # Build full text with page markers
    full_text = ""
    page_map = []  # (char_offset, page_number)

    for p in pages:
        page_map.append((len(full_text), p["page"]))
        full_text += p["text"] + "\n"

    if not full_text.strip():
        return []

    # Use module-level pre-compiled regex for section boundaries (P04 fix)
    section_regex = _PROSE_SECTION_RE

    # Find all section boundaries
    splits = [m.start() for m in section_regex.finditer(full_text)]

    # If no sections found, fall back to paragraph splitting
    if not splits:
        splits = [m.start() for m in re.finditer(r'\n\s*\n', full_text)]

    # If still nothing, split by max_chunk_size
    if not splits:
        splits = list(range(0, len(full_text), max_chunk_size))

    # Always include start
    if splits[0] != 0:
        splits.insert(0, 0)

    # Build raw sections
    raw_sections = []
    for i in range(len(splits)):
        start = splits[i]
        end = splits[i + 1] if i + 1 < len(splits) else len(full_text)
        text = full_text[start:end].strip()
        if text:
            raw_sections.append({"start": start, "end": end, "text": text})

    # Break oversized sections into smaller pieces
    final_sections = []
    for section in raw_sections:
        if len(section["text"]) <= max_chunk_size:
            final_sections.append(section)
        else:
            text = section["text"]
            para_splits = [0] + [m.end() for m in re.finditer(r'\n\s*\n', text)]

            current_chunk = ""
            chunk_start = section["start"]

            for j in range(len(para_splits)):
                p_start = para_splits[j]
                p_end = para_splits[j + 1] if j + 1 < len(para_splits) else len(text)
                paragraph = text[p_start:p_end]

                # Hard-split paragraphs that are themselves too large
                while len(paragraph) > max_chunk_size:
                    cut = _find_word_boundary(paragraph, max_chunk_size)
                    if cut == 0:
                        cut = max_chunk_size  # force cut if no word boundary found
                    if current_chunk:
                        final_sections.append({
                            "start": chunk_start,
                            "end": chunk_start + len(current_chunk),
                            "text": current_chunk.strip()
                        })
                        current_chunk = ""
                    final_sections.append({
                        "start": section["start"] + p_start,
                        "end": section["start"] + p_start + cut,
                        "text": paragraph[:cut].strip()
                    })
                    paragraph = paragraph[cut:]
                    p_start += cut
                    chunk_start = section["start"] + p_start

                if len(current_chunk) + len(paragraph) > max_chunk_size and current_chunk:
                    final_sections.append({
                        "start": chunk_start,
                        "end": chunk_start + len(current_chunk),
                        "text": current_chunk.strip()
                    })
                    chunk_start = section["start"] + p_start
                    current_chunk = paragraph
                else:
                    current_chunk += paragraph

            if current_chunk.strip():
                final_sections.append({
                    "start": chunk_start,
                    "end": chunk_start + len(current_chunk),
                    "text": current_chunk.strip()
                })

    # Apply overlap and build final chunks with metadata
    chunks = []
    for i, section in enumerate(final_sections):
        text = section["text"]

        # Add overlap from previous chunk's tail — word-boundary aware
        if i > 0 and overlap > 0:
            prev_text = final_sections[i - 1]["text"]
            overlap_start = _find_word_boundary(prev_text, len(prev_text) - overlap)
            overlap_text = prev_text[overlap_start:]
            text = "..." + overlap_text + "\n" + text

        # Detect section heading (first line)
        first_line = section["text"].split("\n")[0].strip()
        heading = first_line[:100] if first_line else ""

        # Find pages — overlap range logic
        chunk_pages = set()
        for j, (offset, page_num) in enumerate(page_map):
            next_offset = page_map[j + 1][0] if j + 1 < len(page_map) else len(full_text)
            if offset < section["end"] and next_offset > section["start"]:
                chunk_pages.add(page_num)

        chunks.append({
            "text": text,
            "heading": heading,
            "pages": sorted(chunk_pages),
        })

    return chunks


def chunk_tabular(pages: list[dict], max_chunk_size: int = 1000,
                  overlap: int = 150) -> list[dict]:
    """
    Chunk tabular documents (BOMs, quantity surveys).

    Logic:
    1. Keep table section headers with their rows.
    2. Split on category/section boundaries (Roman numerals, blank lines between groups).
    3. Each chunk gets the document header prepended for context.
    4. Oversized sections are hard-split line by line.
    """
    # Build full text with page map (same pattern as chunk_prose)
    full_text = ""
    page_map = []  # (char_offset, page_identifier)

    for p in pages:
        page_map.append((len(full_text), p["page"]))
        full_text += p["text"] + "\n"

    if not full_text.strip():
        return []

    # Extract document header (first few lines — title, project, etc.)
    lines = full_text.split("\n")
    header_lines = []
    for line in lines[:10]:
        if line.strip():
            header_lines.append(line.strip())

    doc_header = " | ".join(header_lines[:5])

    # Split on Roman numeral sections or large gaps (P04 fix: use module-level regex)
    splits = [m.start() for m in _TABULAR_SECTION_RE.finditer(full_text)]

    if not splits:
        splits = [m.start() for m in re.finditer(r'\n\s*\n', full_text)]

    if not splits:
        splits = list(range(0, len(full_text), max_chunk_size))

    if splits[0] != 0:
        splits.insert(0, 0)

    chunks = []
    for i in range(len(splits)):
        start = splits[i]
        end = splits[i + 1] if i + 1 < len(splits) else len(full_text)
        section_text = full_text[start:end].strip()

        if not section_text:
            continue

        # Prepend document header for context
        text = f"[Документ: {doc_header}]\n{section_text}"

        # Apply overlap — word-boundary aware
        if i > 0 and overlap > 0 and chunks:
            prev_text = chunks[-1]["text"]
            overlap_start = _find_word_boundary(prev_text, len(prev_text) - overlap)
            overlap_text = prev_text[overlap_start:]
            text = "..." + overlap_text + "\n" + text

        # Find pages — overlap range logic
        chunk_pages = set()
        for j, (offset, page_id) in enumerate(page_map):
            next_offset = page_map[j + 1][0] if j + 1 < len(page_map) else len(full_text)
            if offset < end and next_offset > start:
                chunk_pages.add(page_id)

        # Hard-split oversized tabular sections
        if len(text) > max_chunk_size * 2:
            tab_lines = text.split("\n")
            current = ""
            for line in tab_lines:
                if len(current) + len(line) + 1 > max_chunk_size and current:
                    chunks.append({
                        "text": current.strip(),
                        "heading": doc_header[:100],
                        "pages": sorted(chunk_pages, key=lambda x: (isinstance(x, str), x)),
                    })
                    current = f"[Документ: {doc_header}]\n{line}\n"
                else:
                    current += line + "\n"
            if current.strip():
                text = current  # falls through to normal append below

        chunks.append({
            "text": text,
            "heading": doc_header[:100],
            "pages": sorted(chunk_pages, key=lambda x: (isinstance(x, str), x)),
        })

    return chunks


# --- Merge Small Chunks ---
# Ref: Whitepaper Phase 2 task #45
# "202 small chunks (avg 126 chars) = bad search quality"

def merge_small_chunks(chunks: list, min_size: int = 200) -> list:
    """
    Merge adjacent chunks smaller than min_size characters.

    Small chunks produce poor embedding quality — the embedding model
    doesn't have enough context to generate meaningful vectors. Merging
    adjacent small chunks preserves document order while improving
    search relevance.
    """
    if not chunks or len(chunks) <= 1:
        return chunks

    merged = [dict(chunks[0])]  # copy first chunk

    for chunk in chunks[1:]:
        if len(merged[-1]["text"]) < min_size:
            # Merge into previous chunk — update heading to indicate merged content
            merged[-1]["text"] += "\n" + chunk["text"]
            merged[-1]["pages"] = sorted(
                set(merged[-1].get("pages", []) + chunk.get("pages", []))
            )
            next_heading = chunk.get("heading", "")
            if next_heading and next_heading != merged[-1].get("heading", ""):
                merged[-1]["heading"] = merged[-1].get("heading", "") + " + " + next_heading
        else:
            merged.append(dict(chunk))

    # Check if last chunk is too small — merge backward
    if len(merged) > 1 and len(merged[-1]["text"]) < min_size:
        merged[-2]["text"] += "\n" + merged[-1]["text"]
        merged[-2]["pages"] = sorted(
            set(merged[-2].get("pages", []) + merged[-1].get("pages", []))
        )
        merged.pop()

    return merged


# --- Text Quality Check ---

def is_garbage_text(text: str) -> bool:
    """
    Detect if extracted text is garbage (Type C document).
    Returns True if text is likely from a scanned/OCR-corrupted document.

    Only called on PDF files — spreadsheets, DOCX, MD, TXT have reliable
    text extraction by definition and are never passed to this function.

    NOTE: Latin-Cyrillic mixing check was removed — it produced false positives
    on legitimate bilingual engineering docs (cable journals with Latin identifiers
    like INV.01A-05 mixed with Bulgarian text). Known OCR garbage files are
    handled via KNOWN_TYPE_C explicit list instead.
    """
    if not text.strip():
        return True

    lines = text.strip().split("\n")
    non_empty_lines = [l for l in lines if l.strip()]

    if not non_empty_lines:
        return True

    # Check: average line length too short (scattered numbers/labels)
    avg_length = sum(len(l.strip()) for l in non_empty_lines) / len(non_empty_lines)
    if avg_length < 8 and len(non_empty_lines) > 20:
        return True

    # Check: too many single-number lines
    number_lines = sum(1 for l in non_empty_lines if re.match(r'^\d{1,3}$', l.strip()))
    if len(non_empty_lines) > 20 and number_lines / len(non_empty_lines) > 0.4:
        return True

    # Check: OCR corruption — too many non-standard character sequences
    # NOTE: pipe '|' excluded because our own extractors use pipe-delimited output,
    # and this function only runs on PDFs anyway (not spreadsheet output)
    weird_chars = len(re.findall(r'[{}\[\]\\]', text))
    if len(text) > 100 and weird_chars / len(text) > 0.02:
        return True

    return False


# --- ChromaDB Storage ---

def store_in_chromadb(chunks: list[dict], source_file: str,
                      doc_type: str, vector_store_path: str = None,
                      tenant_id: str = None, sensitivity_level: int = 0,
                      ingestion_meta: dict = None):
    """
    Store chunks in ChromaDB with v1.1 metadata fields.

    Collection naming (ADR #12):
      - tenant_{id}_level_{n}: multi-tenant mode
      - contract_documents: legacy single-collection mode (local dev, no tenant_id)

    ingestion_meta fields (v1.1):
      book_type, document_type, edition_year, design_part,
      copyright_consent_ref, data_subject_ids
    """
    import chromadb

    if vector_store_path is None:
        vector_store_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "vector_store"
        )

    if ingestion_meta is None:
        ingestion_meta = {}

    os.makedirs(vector_store_path, exist_ok=True)

    client = chromadb.PersistentClient(path=vector_store_path)
    embedding_fn = get_embedding_function()

    # Collection naming (ADR #12)
    if tenant_id:
        collection_name = f"tenant_{tenant_id}_level_{sensitivity_level}"
    else:
        collection_name = "contract_documents"

    collection = client.get_or_create_collection(
        name=collection_name,
        metadata={"description": "Contract and engineering documents"},
        embedding_function=embedding_fn
    )

    # Generate unique IDs based on content hash
    filename = os.path.basename(source_file)
    ids = []
    documents = []
    metadatas = []

    for i, chunk in enumerate(chunks):
        chunk_id = hashlib.sha256(
            f"{filename}_{i}_{chunk['text'][:50]}".encode()
        ).hexdigest()

        ids.append(chunk_id)
        documents.append(chunk["text"])

        meta = {
            "source": filename,
            "chunk_index": i,
            "total_chunks": len(chunks),
            "doc_type": doc_type,
            "heading": chunk.get("heading", ""),
            "pages": json.dumps(chunk.get("pages", [])),
            # v1.1 metadata fields (ADR #12)
            "book_type": ingestion_meta.get("book_type", ""),
            "document_type": ingestion_meta.get("document_type", ""),
            "edition_year": ingestion_meta.get("edition_year", ""),
            "design_part": ingestion_meta.get("design_part", ""),
            "copyright_consent_ref": ingestion_meta.get("copyright_consent_ref", ""),
            "sensitivity_level": sensitivity_level,
            # PII tracking — data_subject_ids from chunk-level PII detection
            "data_subject_ids": json.dumps(chunk.get("data_subject_ids", [])),
            # DEC-060: Opus document intelligence metadata.
            # Named "opus_sensitivity" to prevent confusion with the
            # RBAC-controlling "sensitivity_level" field above.
            "opus_sensitivity": chunk.get("opus_sensitivity", "INTERNAL"),
            "language": chunk.get("language", "en"),
            "opus_document_type": chunk.get("opus_document_type", "other"),
        }
        metadatas.append(meta)

    # Upsert in batches of 100
    batch_size = 100
    for start in range(0, len(ids), batch_size):
        end = min(start + batch_size, len(ids))
        collection.upsert(
            ids=ids[start:end],
            documents=documents[start:end],
            metadatas=metadatas[start:end],
        )

    return len(chunks)


# --- Main Ingestion Pipeline ---

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".doc", ".xlsx", ".xls", ".md", ".txt"}
SKIP_PREFIXES = ["~$"]  # Word temp files
SKIP_FILES = {"test1.txt", "sample-docs.tar.gz", "plot.log"}  # Non-project files
KNOWN_TYPE_C = {
    "Okonch. Dоg._ESO_SPP_28.02.2025.pdf",  # Scanned OCR garbage — needs vision pipeline
}

def _should_skip_file(filename, ext):
    """Check if file should be skipped before processing.
    Returns a skip result dict, or None if the file should be processed."""
    for prefix in SKIP_PREFIXES:
        if filename.startswith(prefix):
            return {"file": filename, "status": "skipped", "reason": "temp file"}
    if filename in SKIP_FILES:
        return {"file": filename, "status": "skipped", "reason": "non-project file"}
    if ext not in SUPPORTED_EXTENSIONS:
        return {"file": filename, "status": "skipped", "reason": f"unsupported: {ext}"}
    if filename in KNOWN_TYPE_C:
        return {"file": filename, "status": "skipped_type_c",
                "reason": "known scanned document — needs vision extraction"}
    return None


def _check_design_consent(ingestion_meta, consent_checker, filename):
    """Check copyright consent for DESIGN documents.
    Returns a rejection result dict, or None if consent is OK or not needed."""
    doc_type = ingestion_meta.get("document_type", "")
    if doc_type != "DESIGN":
        return None
    design_part = ingestion_meta.get("design_part", "")
    if not consent_checker or not design_part:
        return None
    if consent_checker(design_part):
        return None
    logger.warning(
        "DESIGN consent missing for specialty '%s', file_hash=%s. "
        "Document stays in S3 but will NOT be chunked/embedded.",
        design_part, hash_filename(filename),
    )
    return {
        "file": filename,
        "status": "rejected_no_consent",
        "reason": f"Copyright consent missing for design specialty '{design_part}'. "
                  f"Upload consent PDF via admin API before re-ingesting.",
    }


def _extract_text(filepath, ext):
    """Extract text from a document file. Returns list of page dicts.
    Raises on extraction failure. Returns None if no extractor available."""
    if ext == ".pdf":
        return extract_pdf_text(filepath)
    if ext == ".docx":
        return extract_docx_text(filepath)
    if ext == ".xlsx":
        return extract_xlsx_text(filepath)
    if ext == ".xls":
        return extract_xls_text(filepath)
    if ext == ".doc":
        return extract_doc_text(filepath)
    if ext in (".md", ".txt"):
        with open(filepath, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        return [{"page": 1, "text": text}] if text.strip() else []
    return None


def _detect_and_chunk(pages, filename, ext, boilerplate_patterns):
    """Strip boilerplate, detect doc type, and chunk pages.
    Returns (doc_type, chunks) or (doc_type, None) if no chunks produced."""
    if ext == ".pdf":
        for p in pages:
            p["text"] = strip_boilerplate(p["text"], boilerplate_patterns)

    full_text = "\n".join(p["text"] for p in pages)
    drawing = is_drawing(filename)

    if not drawing and ext == ".pdf" and is_garbage_text(full_text):
        return "garbage", None

    doc_type = "drawing" if drawing else detect_document_type(full_text)
    chunks = chunk_tabular(pages) if doc_type == "tabular" else chunk_prose(pages)
    if not chunks:
        return doc_type, None

    chunks = merge_small_chunks(chunks, min_size=200)
    return doc_type, chunks


def _run_opus_analysis(chunks, filename, tenant_id):
    """Run DEC-060 Opus document intelligence on chunks.

    Returns a DocumentAnalysisResult (success=True on happy path,
    success=False with safe defaults on any failure). Caller must
    handle both cases — this function never raises.
    """
    try:
        from .pii_llm import analyze_document_with_opus
        return analyze_document_with_opus(chunks, filename, tenant_id or "")
    except Exception as e:
        logger.warning(
            "DEC-060 Opus analysis import/call failed for file_hash=%s: %s. "
            "Falling back to regex-only PII detection.",
            hash_filename(filename), e,
        )
        from .pii_llm import DocumentAnalysisResult
        return DocumentAnalysisResult(success=False, error=str(e))


def _process_pii(chunks, filename, pii_store, dry_run, opus_result=None):
    """Run PII detection + pseudonymization on chunks.

    Merges regex PII detections with Opus PII entities (DEC-060
    defense-in-depth: regex is the deterministic backstop, Opus
    catches context-dependent PII that regex misses).

    Returns mapping count.
    """
    pii_mappings_all = []
    try:
        from .pii import detect_pii, pseudonymize, detect_language
        from .pii_llm import merge_pii_detections

        for i, chunk in enumerate(chunks):
            lang = detect_language(chunk["text"])
            regex_entities = detect_pii(chunk["text"], lang=lang)

            # Merge Opus PII detections for this chunk (DEC-060)
            opus_entities_for_chunk = []
            if opus_result and opus_result.success:
                opus_entities_for_chunk = [
                    e for e in opus_result.pii_entities
                    if e.get("chunk_index") == i
                ]

            entities = merge_pii_detections(regex_entities, opus_entities_for_chunk)

            if entities:
                cleaned_text, mappings = pseudonymize(chunk["text"], entities)
                chunk["text"] = cleaned_text
                chunk["data_subject_ids"] = [m["uuid"] for m in mappings if m["label"] == "PERSON"]
                pii_mappings_all.extend(mappings)
            else:
                chunk["data_subject_ids"] = []
    except Exception as e:
        # ACCEPTED RISK: fail-open for ingestion infra. If PII detection
        # fails, chunks are stored with original text. Instrument CloudWatch
        # alarm on this log pattern for operational alerting.
        logger.warning(
            "PII detection failed for file_hash=%s: %s. Proceeding without pseudonymization.",
            hash_filename(filename), e,
        )
        for chunk in chunks:
            chunk["data_subject_ids"] = []

    if pii_mappings_all and pii_store and not dry_run:
        try:
            pii_store.save_mappings(filename, pii_mappings_all)
        except Exception as e:
            logger.warning(
                "Failed to save PII mappings for file_hash=%s: %s",
                hash_filename(filename), e,
            )

    return len(pii_mappings_all)


def ingest_file(filepath: str, vector_store_path: str = None,
                dry_run: bool = False, tenant_id: str = None,
                sensitivity_level: int = 0, ingestion_meta: dict = None,
                boilerplate_patterns: list = None,
                consent_checker=None, pii_store=None) -> dict:
    """
    Ingest a single file into the vector store.

    Args:
        filepath: Path to document file.
        vector_store_path: ChromaDB storage path.
        dry_run: If True, classify and chunk without storing.
        tenant_id: Tenant ID for collection scoping.
        sensitivity_level: 0-6 per whitepaper Section 4.4.
        ingestion_meta: v1.1 metadata dict (book_type, document_type, etc.)
        boilerplate_patterns: Custom patterns to strip (per-tenant).
        consent_checker: Callable(specialty) -> bool for design doc consent.
        pii_store: PII mapping store instance (LocalPiiStore or DynamoPiiStore).

    Returns status dict with results.
    """
    if ingestion_meta is None:
        ingestion_meta = {}

    filename = os.path.basename(filepath)
    ext = os.path.splitext(filepath)[1].lower()

    skip = _should_skip_file(filename, ext)
    if skip:
        return skip

    logger.info("Processing: file_hash=%s", hash_filename(filename))

    consent_reject = _check_design_consent(ingestion_meta, consent_checker, filename)
    if consent_reject:
        return consent_reject

    # Step 1: Extract text
    try:
        pages = _extract_text(filepath, ext)
    except Exception as e:
        return {"file": filename, "status": "error", "reason": f"extraction failed: {e}"}

    if pages is None:
        return {"file": filename, "status": "skipped", "reason": "no extractor"}
    if not pages:
        return {"file": filename, "status": "skipped", "reason": "no text extracted"}

    # Step 2: Detect type and chunk
    doc_type, chunks = _detect_and_chunk(pages, filename, ext, boilerplate_patterns)

    if doc_type == "garbage":
        full_text = "\n".join(p["text"] for p in pages)
        return {"file": filename, "status": "skipped_type_c",
                "reason": "garbage text — needs vision extraction",
                "text_sample": full_text[:200]}
    if not chunks:
        return {"file": filename, "status": "skipped", "reason": "no chunks produced"}

    # Step 3: DEC-060 Opus document intelligence (PII + sensitivity +
    # doc type + language detection). Runs BEFORE regex PII so Opus
    # entities can be merged with regex entities in _process_pii.
    opus_result = _run_opus_analysis(chunks, filename, tenant_id)

    if not opus_result.is_valid_document:
        logger.warning(
            "DEC-060: Document flagged as invalid for tenant=%s file_hash=%s: %s. "
            "Proceeding with ingestion (admin uploaded intentionally).",
            tenant_id, hash_filename(filename), opus_result.validation_reasoning,
        )

    # Step 4: PII detection + pseudonymization (regex + Opus merge)
    pii_count = _process_pii(chunks, filename, pii_store, dry_run, opus_result)

    # Step 5: Annotate chunks with DEC-060 metadata before ChromaDB storage
    from .pii_llm import get_sensitivity_for_chunk, get_language_for_chunk, SENSITIVITY_DEFAULT
    for i, chunk in enumerate(chunks):
        chunk["opus_sensitivity"] = get_sensitivity_for_chunk(opus_result, i)
        chunk["language"] = get_language_for_chunk(opus_result, i)
        chunk["opus_document_type"] = opus_result.document_type

    # Step 6: Store in ChromaDB (skip in dry run)
    doc_document_type = ingestion_meta.get("document_type", "")
    if not dry_run:
        try:
            count = store_in_chromadb(
                chunks, filepath, doc_type,
                vector_store_path=vector_store_path,
                tenant_id=tenant_id,
                sensitivity_level=sensitivity_level,
                ingestion_meta=ingestion_meta,
            )
        except Exception as e:
            return {"file": filename, "status": "error", "reason": f"storage failed: {e}"}
    else:
        count = len(chunks)

    # Stats
    chunk_sizes = [len(c["text"]) for c in chunks]
    avg_size = sum(chunk_sizes) / len(chunk_sizes) if chunk_sizes else 0

    return {
        "file": filename,
        "status": "ingested",
        "text_sample": chunks[0]["text"][:200] if chunks else "",
        "doc_type": doc_type,
        "document_type": doc_document_type,
        "pages": len(pages),
        "chunks": count,
        "avg_chunk_size": int(avg_size),
        "min_chunk_size": min(chunk_sizes),
        "max_chunk_size": max(chunk_sizes),
        "pii_entities_found": pii_count,
        "opus_analysis_success": opus_result.success,
        "opus_document_type": opus_result.document_type,
        "opus_is_valid_document": opus_result.is_valid_document,
    }


def ingest_directory(dirpath: str, vector_store_path: str = None,
                     dry_run: bool = False, **kwargs) -> list[dict]:
    """
    Ingest all supported files from a directory (recursive).
    Passes **kwargs through to ingest_file (tenant_id, sensitivity_level, etc.)
    """
    results = []

    for root, dirs, files in os.walk(dirpath):
        # Skip hidden directories
        dirs[:] = [d for d in dirs if not d.startswith(".")]

        for fname in sorted(files):
            filepath = os.path.join(root, fname)
            result = ingest_file(filepath, vector_store_path=vector_store_path,
                                 dry_run=dry_run, **kwargs)
            results.append(result)

    return results

# --- CLI Entry Point ---

def main():
    if len(sys.argv) < 2:
        print("Usage: python3 -m contract_agent.data.ingest <path>")
        print("  <path> can be a directory or a single file")
        print("  --dry-run    classify and chunk without storing")
        sys.exit(1)

    target = sys.argv[1]
    vector_store_path = None
    dry_run = "--dry-run" in sys.argv
    if dry_run:
        print("*** DRY RUN — no data will be stored ***\n")

    # Optional: custom vector store path
    args = [a for a in sys.argv[2:] if not a.startswith("--")]
    if args:
        vector_store_path = args[0]

    print(f"\n{'='*60}")
    print(f"Governium Document Ingestion Pipeline")
    print(f"{'='*60}")
    print(f"Target: {target}")
    print()

    if os.path.isfile(target):
        results = [ingest_file(target, vector_store_path=vector_store_path, dry_run=dry_run)]
    elif os.path.isdir(target):
        results = ingest_directory(target, vector_store_path=vector_store_path, dry_run=dry_run)
    else:
        print(f"ERROR: Path not found: {target}")
        sys.exit(1)

    # Print summary
    print(f"\n{'='*60}")
    print(f"INGESTION SUMMARY")
    print(f"{'='*60}")

    ingested = [r for r in results if r["status"] == "ingested"]
    skipped = [r for r in results if r["status"] == "skipped"]
    type_c = [r for r in results if r["status"] == "skipped_type_c"]
    errors = [r for r in results if r["status"] == "error"]

    print(f"\nIngested:   {len(ingested)} files")
    for r in ingested:
        print(f"  ✓ {r['file']} — {r['doc_type']}, {r['chunks']} chunks, avg {r['avg_chunk_size']} chars")
        if dry_run and r.get('text_sample'):
            print(f"    Sample: {r['text_sample'][:150]}")

    if skipped:
        print(f"\nSkipped:    {len(skipped)} files")
        for r in skipped:
            print(f"  - {r['file']} — {r['reason']}")

    if type_c:
        print(f"\nType C (need vision): {len(type_c)} files")
        for r in type_c:
            print(f"  ⚠ {r['file']} — {r['reason']}")

    if errors:
        print(f"\nErrors:     {len(errors)} files")
        for r in errors:
            print(f"  ✗ {r['file']} — {r['reason']}")

    total_chunks = sum(r.get("chunks", 0) for r in ingested)
    print(f"\nTotal chunks in vector store: {total_chunks}")
    print(f"{'='*60}\n")


if __name__ == "__main__":
    main()
