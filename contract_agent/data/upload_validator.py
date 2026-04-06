"""
Malicious upload protection — validates files before ingestion pipeline.

Ref: Whitepaper Phase 3 #75
  "Malicious document upload protection: S3 policy (50MB, allowed MIME),
   ClamAV, 30s timeout"

Checks performed IN ORDER (fail fast):
  1. File size — reject if > max_size_mb
  2. Extension whitelist — reject if not in SUPPORTED_EXTENSIONS
  3. Magic bytes — reject if file content doesn't match claimed extension
  4. ZIP bomb detection — reject if uncompressed size > 500MB (.docx, .xlsx)
  5. Filename sanitization — reject if filename contains path separators, null bytes
"""

import os
import re
import zipfile
import logging
from collections import namedtuple

from contract_agent.data.ingest import SUPPORTED_EXTENSIONS

logger = logging.getLogger(__name__)

ValidationResult = namedtuple("ValidationResult", ["valid", "reason", "file_size", "detected_mime"])
ScanResult = namedtuple("ScanResult", ["clean", "threat", "scanner"])

# Magic byte signatures for file type verification
_MAGIC_BYTES = {
    ".pdf": b"%PDF",
    ".docx": b"PK\x03\x04",   # ZIP-based (Office Open XML)
    ".xlsx": b"PK\x03\x04",
    ".doc": b"\xd0\xcf\x11\xe0",  # OLE2 compound document
    ".xls": b"\xd0\xcf\x11\xe0",
}

# Extensions that skip magic byte checks (plain text has no signature)
_TEXT_EXTENSIONS = frozenset({".txt", ".md"})

# Max uncompressed size for ZIP-based formats (ZIP bomb protection)
_MAX_ZIP_UNCOMPRESSED_MB = 500

# M-05: Strict filename allowlist — only safe characters permitted.
# R3-03: Lookahead requires at least one alphanumeric/Cyrillic character
# (rejects whitespace-only filenames like "   .pdf").
_SAFE_FILENAME_RE = re.compile(
    r'^(?=.*[a-zA-Z0-9а-яА-ЯёЁ])[a-zA-Z0-9а-яА-ЯёЁ_\-. ()]{1,255}$', re.UNICODE
)

# L-03: Max entries in a ZIP archive to prevent enumeration DoS
_MAX_ZIP_ENTRIES = 10000


def _check_magic_bytes(filepath, ext, file_size):
    """Verify file content matches claimed extension via magic bytes.
    Returns ValidationResult on failure, None on success."""
    if ext in _TEXT_EXTENSIONS:
        return None
    expected_magic = _MAGIC_BYTES.get(ext)
    if not expected_magic:
        return None
    try:
        with open(filepath, "rb") as f:
            header = f.read(8)
    except OSError as e:
        return ValidationResult(False, f"Cannot read file header: {e}", file_size, "")

    if header.startswith(expected_magic):
        return None

    if header.startswith(b"%PDF"):
        detected_mime = "application/pdf"
    elif header.startswith(b"PK\x03\x04"):
        detected_mime = "application/zip"
    elif header.startswith(b"\xd0\xcf\x11\xe0"):
        detected_mime = "application/x-ole2"
    else:
        detected_mime = "unknown"

    return ValidationResult(
        False,
        f"File content does not match extension {ext} (detected: {detected_mime})",
        file_size, detected_mime,
    )


def _check_zip_bomb(filepath, ext, file_size):
    """Detect ZIP bombs in .docx/.xlsx files.
    Returns ValidationResult on failure, None on success."""
    if ext not in (".docx", ".xlsx"):
        return None
    try:
        if not zipfile.is_zipfile(filepath):
            return ValidationResult(
                False,
                f"File claims to be {ext} but is not a valid ZIP archive",
                file_size, "invalid-zip",
            )
        with zipfile.ZipFile(filepath, "r") as zf:
            entries = zf.infolist()
            if len(entries) > _MAX_ZIP_ENTRIES:
                return ValidationResult(
                    False,
                    f"ZIP archive contains too many entries ({len(entries)} > {_MAX_ZIP_ENTRIES})",
                    file_size, "zip-bomb",
                )
            total_uncompressed = sum(info.file_size for info in entries)
            max_uncompressed = _MAX_ZIP_UNCOMPRESSED_MB * 1024 * 1024
            if total_uncompressed > max_uncompressed:
                return ValidationResult(
                    False,
                    f"Compressed file exceeds decompression limit (potential zip bomb): "
                    f"{total_uncompressed / (1024*1024):.0f}MB uncompressed",
                    file_size, "zip-bomb",
                )
    except zipfile.BadZipFile:
        return ValidationResult(
            False,
            f"File claims to be {ext} but is a corrupted ZIP archive",
            file_size, "bad-zip",
        )
    return None


def validate_upload(filepath, max_size_mb=50):
    """
    Validate an uploaded file before ingestion.

    Returns ValidationResult(valid, reason, file_size, detected_mime).
    Checks run in order — first failure stops further checks.
    """
    filename = os.path.basename(filepath)
    ext = os.path.splitext(filename)[1].lower()

    # ---- 1. File size ----
    try:
        file_size = os.path.getsize(filepath)
    except OSError as e:
        return ValidationResult(False, f"Cannot read file: {e}", 0, "")

    max_bytes = max_size_mb * 1024 * 1024
    if file_size > max_bytes:
        actual_mb = file_size / (1024 * 1024)
        return ValidationResult(
            False,
            f"File exceeds maximum size of {max_size_mb}MB ({actual_mb:.1f}MB)",
            file_size, "",
        )
    if file_size == 0:
        return ValidationResult(False, "File is empty (0 bytes)", 0, "")

    # ---- 2. Extension whitelist ----
    if ext not in SUPPORTED_EXTENSIONS:
        return ValidationResult(False, f"Unsupported file extension: {ext}", file_size, "")

    # ---- 3. Magic bytes ----
    magic_result = _check_magic_bytes(filepath, ext, file_size)
    if magic_result:
        return magic_result

    # ---- 4. ZIP bomb detection (for .docx, .xlsx) ----
    zip_result = _check_zip_bomb(filepath, ext, file_size)
    if zip_result:
        return zip_result

    # ---- 5. Filename sanitization (M-05: strict allowlist) ----
    if not _SAFE_FILENAME_RE.match(filename):
        return ValidationResult(
            False,
            "Filename contains invalid characters",
            file_size, "",
        )

    # C-05: Return empty string on success, not the extension (which isn't a MIME type)
    return ValidationResult(True, "", file_size, "")


def scan_for_malware(filepath):
    """
    Placeholder for ClamAV integration.

    Production deployment: ClamAV runs as a Lambda layer or sidecar.
    The clamdscan binary connects to clamd via Unix socket.
    Infra workstream will provide the Lambda layer with ClamAV DB.

    Current behavior: returns clean=True with note that scanning is not yet active.
    When ClamAV layer is available, this function will shell out to clamdscan.
    """
    logger.debug("ClamAV not configured — malware scan skipped for %s", filepath)
    return ScanResult(clean=True, threat=None, scanner="none")
