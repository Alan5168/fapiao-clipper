"""Security validators: filename sanitization, magic-byte + ZIP-bomb checks, and SSRF guard."""
from __future__ import annotations

import io
import ipaddress
import re
import socket
import urllib.parse
import zipfile
from pathlib import Path

ALLOWED_EXTENSIONS = {
    ".pdf",
    ".ofd",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".bmp",
    ".tiff",
}

MAX_ZIP_ENTRIES = 500
MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024


def sanitize_filename(filename: str) -> str:
    """Validate and normalize an uploaded filename, rejecting path traversal."""
    raw = (filename or "").strip()
    if not raw:
        raise ValueError("Filename must not be empty")
    if "/" in raw or "\\" in raw or ".." in raw:
        raise ValueError("Invalid filename: path traversal is not allowed")
    name = Path(raw).name
    if not name or name.startswith("."):
        raise ValueError("Invalid filename")
    suffix = Path(name).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Unsupported file extension: {suffix or '(none)'}")
    stem = re.sub(r"[^\w\u4e00-\u9fff.-]", "_", Path(name).stem).strip("._")
    if not stem:
        stem = "invoice"
    return f"{stem[:80]}{suffix}"


def validate_upload_magic(
    filename: str,
    content: bytes,
    max_bytes: int = 10 * 1024 * 1024,
) -> str:
    """
    Validate size, sanitized filename, magic bytes, and ZIP-bomb limits for OFD.
    Ported from weike-office's upload guard.
    """
    if not content:
        raise ValueError("Uploaded file is empty")
    if len(content) > max_bytes:
        raise ValueError(f"File exceeds maximum allowed size ({max_bytes} bytes)")

    safe_name = sanitize_filename(filename)
    ext = Path(safe_name).suffix.lower()

    if ext == ".pdf":
        if not content.startswith(b"%PDF-"):
            raise ValueError("File magic bytes do not match PDF")
    elif ext == ".ofd":
        if not content.startswith(b"PK\x03\x04"):
            raise ValueError("File magic bytes do not match OFD/ZIP")
        try:
            with zipfile.ZipFile(io.BytesIO(content), "r") as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ZIP_ENTRIES:
                    raise ValueError("OFD archive contains too many entries")
                total_uncompressed = sum(info.file_size for info in infos)
                if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise ValueError("OFD archive uncompressed size exceeds limit")
        except zipfile.BadZipFile as exc:
            raise ValueError("Corrupted OFD archive") from exc
    elif ext == ".png":
        if not content.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("File magic bytes do not match PNG")
    elif ext in (".jpg", ".jpeg"):
        if not content.startswith(b"\xff\xd8\xff"):
            raise ValueError("File magic bytes do not match JPEG")
    elif ext == ".webp":
        if not (len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP"):
            raise ValueError("File magic bytes do not match WEBP")
    elif ext == ".bmp":
        if not content.startswith(b"BM"):
            raise ValueError("File magic bytes do not match BMP")
    elif ext == ".tiff":
        if not (content.startswith(b"II*\x00") or content.startswith(b"MM\x00*")):
            raise ValueError("File magic bytes do not match TIFF")

    return safe_name


def _is_disallowed_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_url(url: str) -> str:
    """Reject non-HTTP(S), localhost, .local/.internal, and private/link-local IPs (SSRF guard)."""
    raw = (url or "").strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"Disallowed URL scheme: {parsed.scheme or '(none)'}")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("URL missing hostname")
    if host in ("localhost", "ip6-localhost") or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError(f"Disallowed internal hostname: {host}")

    try:
        if _is_disallowed_ip(host):
            raise ValueError(f"Disallowed IP address: {host}")
        return raw
    except ValueError as exc:
        if "Disallowed IP" in str(exc):
            raise

    try:
        addr_infos = socket.getaddrinfo(host, None)
        for info in addr_infos:
            resolved_ip = info[4][0]
            if _is_disallowed_ip(resolved_ip):
                raise ValueError(f"Hostname resolves to disallowed IP: {resolved_ip}")
    except socket.gaierror:
        # Offline/DNS unavailable: literal-IP and hostname checks above already ran.
        pass

    return raw
