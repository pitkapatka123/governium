"""
Tests for upload_validator.py — malicious upload protection.

Ref: Whitepaper Phase 3 #75

Run from project root:
    python -m pytest tests/test_upload_validator.py -v
"""

import os
import struct
import zipfile
import pytest


class TestValidateUploadSize:
    """File size validation tests."""

    def test_valid_pdf(self, tmp_path):
        """A PDF file under the size limit passes."""
        from contract_agent.data.upload_validator import validate_upload

        f = tmp_path / "doc.pdf"
        f.write_bytes(b"%PDF-1.4 some content here" + b"x" * 1000)
        result = validate_upload(str(f))
        assert result.valid is True

    def test_oversized_file_rejected(self, tmp_path):
        """File exceeding max_size_mb is rejected."""
        from contract_agent.data.upload_validator import validate_upload

        f = tmp_path / "big.pdf"
        # Create a sparse-ish file just over 1MB
        with open(f, "wb") as fh:
            fh.seek(1024 * 1024 + 1)
            fh.write(b"%PDF")
        result = validate_upload(str(f), max_size_mb=1)
        assert result.valid is False
        assert "exceeds maximum size" in result.reason

    def test_custom_max_size(self, tmp_path):
        """Custom max_size_mb is respected."""
        from contract_agent.data.upload_validator import validate_upload

        f = tmp_path / "small.pdf"
        f.write_bytes(b"%PDF" + b"x" * 2000)
        # 2KB file should pass with 1MB limit
        result = validate_upload(str(f), max_size_mb=1)
        assert result.valid is True

    def test_empty_file_rejected(self, tmp_path):
        """Zero-byte file is rejected."""
        from contract_agent.data.upload_validator import validate_upload

        f = tmp_path / "empty.pdf"
        f.write_bytes(b"")
        result = validate_upload(str(f))
        assert result.valid is False
        assert "empty" in result.reason.lower()


class TestExtensionWhitelist:
    """Extension whitelist enforcement."""

    def test_unsupported_extension_rejected(self, tmp_path):
        """Files with unsupported extensions are rejected."""
        from contract_agent.data.upload_validator import validate_upload

        f = tmp_path / "malware.exe"
        f.write_bytes(b"MZ" + b"\x00" * 100)
        result = validate_upload(str(f))
        assert result.valid is False
        assert ".exe" in result.reason

    def test_all_supported_extensions_pass_basics(self, tmp_path):
        """All supported extensions pass the extension check (magic bytes vary)."""
        from contract_agent.data.upload_validator import validate_upload

        # TXT and MD skip magic checks so they always pass
        for ext in (".txt", ".md"):
            f = tmp_path / f"test{ext}"
            f.write_text("some text content")
            result = validate_upload(str(f))
            assert result.valid is True, f"{ext} should be valid"


class TestMagicBytes:
    """Magic byte signature validation."""

    def test_magic_bytes_mismatch_pdf(self, tmp_path):
        """.pdf extension but PK (ZIP) magic bytes → rejected."""
        from contract_agent.data.upload_validator import validate_upload

        f = tmp_path / "fake.pdf"
        f.write_bytes(b"PK\x03\x04" + b"\x00" * 100)
        result = validate_upload(str(f))
        assert result.valid is False
        assert "does not match" in result.reason

    def test_magic_bytes_mismatch_docx(self, tmp_path):
        """.docx extension but PDF magic bytes → rejected."""
        from contract_agent.data.upload_validator import validate_upload

        f = tmp_path / "fake.docx"
        f.write_bytes(b"%PDF-1.4 not a docx")
        result = validate_upload(str(f))
        assert result.valid is False
        assert "does not match" in result.reason

    def test_txt_md_skip_magic_check(self, tmp_path):
        """.txt and .md files don't need magic bytes validation."""
        from contract_agent.data.upload_validator import validate_upload

        for ext in (".txt", ".md"):
            f = tmp_path / f"notes{ext}"
            f.write_bytes(b"\xd0\xcf\x11\xe0 random binary in text file")
            result = validate_upload(str(f))
            assert result.valid is True, f"{ext} should skip magic check"

    def test_xls_ole2_magic_valid(self, tmp_path):
        """.xls file starting with OLE2 magic → valid."""
        from contract_agent.data.upload_validator import validate_upload

        f = tmp_path / "data.xls"
        f.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 200)
        result = validate_upload(str(f))
        assert result.valid is True


class TestZipBombDetection:
    """ZIP bomb protection for .docx/.xlsx files."""

    def test_zip_bomb_rejected(self, tmp_path):
        """.docx with entries claiming huge uncompressed sizes → rejected."""
        from contract_agent.data.upload_validator import validate_upload

        # Create a ZIP bomb: highly compressible data (zeros) with deflate.
        # On-disk size stays small but uncompressed > 500MB limit.
        f = tmp_path / "bomb.docx"
        with zipfile.ZipFile(f, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            chunk = b"\x00" * (10 * 1024 * 1024)  # 10MB of zeros → compresses very small
            for i in range(55):  # 55 * 10MB = 550MB uncompressed > 500MB limit
                zf.writestr(f"entry_{i}.xml", chunk)

        # Verify on-disk size is under the 50MB file size limit
        file_size = os.path.getsize(str(f))
        assert file_size < 50 * 1024 * 1024, f"Test ZIP too large on disk: {file_size}"

        result = validate_upload(str(f))
        assert result.valid is False
        assert "decompression limit" in result.reason.lower()

    def test_valid_docx_passes(self, tmp_path):
        """Normal-sized .docx (valid ZIP) passes."""
        from contract_agent.data.upload_validator import validate_upload

        f = tmp_path / "normal.docx"
        with zipfile.ZipFile(f, "w") as zf:
            zf.writestr("[Content_Types].xml", "<Types></Types>")
            zf.writestr("word/document.xml", "<document>content</document>")
        result = validate_upload(str(f))
        assert result.valid is True


class TestFilenameSanitization:
    """Filename character validation."""

    def test_filename_with_null_byte_rejected(self, tmp_path):
        """Filename with null byte doesn't match the safe filename allowlist."""
        from contract_agent.data.upload_validator import _SAFE_FILENAME_RE
        assert _SAFE_FILENAME_RE.match("doc\x00.pdf") is None

    def test_filename_with_control_chars_rejected(self, tmp_path):
        """Control characters in filename don't match the safe allowlist."""
        from contract_agent.data.upload_validator import _SAFE_FILENAME_RE
        assert _SAFE_FILENAME_RE.match("doc\x1f.pdf") is None

    def test_shell_metacharacters_rejected(self, tmp_path):
        """M-05: Shell metacharacters ($, backtick, etc.) are rejected by strict allowlist."""
        from contract_agent.data.upload_validator import _SAFE_FILENAME_RE
        assert _SAFE_FILENAME_RE.match("$(whoami).pdf") is None
        assert _SAFE_FILENAME_RE.match("file`id`.pdf") is None
        assert _SAFE_FILENAME_RE.match("file;rm -rf.pdf") is None

    def test_normal_filename_passes(self, tmp_path):
        """Normal filenames with hyphens, underscores, dots, spaces pass."""
        from contract_agent.data.upload_validator import _SAFE_FILENAME_RE
        assert _SAFE_FILENAME_RE.match("contract-v2_final.pdf") is not None
        assert _SAFE_FILENAME_RE.match("Design A1 Fire.docx") is not None
        assert _SAFE_FILENAME_RE.match("Okonch. Dog. ESO SPP.pdf") is not None


class TestScanForMalware:
    """ClamAV stub tests."""

    def test_clamav_stub_returns_clean(self, tmp_path):
        """Current stub always returns clean=True."""
        from contract_agent.data.upload_validator import scan_for_malware

        f = tmp_path / "any.pdf"
        f.write_bytes(b"%PDF content")
        result = scan_for_malware(str(f))
        assert result.clean is True
        assert result.scanner == "none"
