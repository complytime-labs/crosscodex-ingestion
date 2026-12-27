"""
security.py — SSRF prevention, format validation, and hash verification.

Ported from OllamaCrosswalker url_fetcher.py and adapted for CrossCodex ingestion service.
Supports pdf, docx, html, txt formats, and json, csv, xlsx for structured sources (read through a mapping).

Security measures:
  - Only http and https schemes are accepted.
  - The hostname is resolved to all its IP addresses before connecting; any address
    in a loopback, link-local, multicast, private, or other non-routable range is
    rejected (SSRF prevention).
  - The address actually connected to is checked again (sock.getpeername()) before any bytes
    are sent, closing the DNS-rebinding window between validate_url and the connection.
  - Redirects are followed manually so each hop is re-validated before connecting.
  - Download size is capped.
  - A per-request timeout is enforced.
  - Content type is determined by byte-sniffing the response body first, then the
    Content-Type header, then the URL path extension.
  - The temp file is always deleted when the context manager exits.
  - Content hash verification (SHA-256) is provided for integrity checking.
  - tenant_id and document_id are validated before use in storage paths and NATS subjects.
"""

import contextlib
import hashlib
import ipaddress
import logging
import re
import socket
import tempfile
import urllib.parse
import uuid
from collections.abc import Iterator
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from crosscodex_ingestion.error_reason import ErrorReason, ReasonedValueError
from crosscodex_ingestion.zipdir import ZipDirectory, ZipDirectoryError, ZipDirectoryTooLarge, read_zip_directory

log = logging.getLogger(__name__)

# Private / non-routable ranges not covered by the stdlib ip_address properties.
# (is_loopback, is_link_local, is_multicast, is_private, is_unspecified cover the rest.)
_EXTRA_BLOCKED = [
    ipaddress.ip_network("100.64.0.0/10"),  # RFC 6598 carrier-grade NAT
    ipaddress.ip_network("fc00::/7"),  # IPv6 unique-local
]

_ALLOWED_SCHEMES = {"https", "http"}

# One message for every host refusal. It reaches the client through GetDocument,
# so it names no address or resolver error, and an unresolvable name reads the same
# as an internal one: otherwise a caller could map internal DNS one request at a
# time (CWE-209). The detail is logged server-side instead.
_NOT_PUBLIC_HOST = (
    "The URL's host is not a public internet address (it does not resolve, or resolves to a private, "
    "loopback, link-local or multicast address). Only documents on public hosts can be fetched; "
    "upload the document's bytes instead."
)
_REDIRECT_CODES = {301, 302, 303, 307, 308}

DEFAULT_MAX_BYTES = 100 * 1024 * 1024  # 100 MB
DEFAULT_TIMEOUT = 30  # seconds per request
DEFAULT_MAX_REDIRECTS = 5


# Platform-wide tenant identifier rule (shared with the Go services): 3-52 chars,
# lowercase letters, digits and hyphens; starts with a letter, does not end with a hyphen.
TENANT_ID_PATTERN = r"^[a-z][a-z0-9-]{1,50}[a-z0-9]$"
_TENANT_ID_RE = re.compile(TENANT_ID_PATTERN)


def validate_tenant_id(tenant_id: str) -> None:
    """Raise ValueError unless *tenant_id* satisfies the platform tenant rule.

    tenant_id is interpolated into filesystem paths and NATS subjects, so characters such as
    '/', '.', '*' and '>' must never pass. fullmatch is used so a trailing newline is rejected.
    """
    if not _TENANT_ID_RE.fullmatch(tenant_id):
        raise ValueError(
            f"tenant_id {tenant_id[:64]!r} is invalid: it must be 3-52 characters of lowercase letters, "
            f"digits and hyphens, start with a letter and not end with a hyphen (pattern {TENANT_ID_PATTERN})."
        )


def validate_document_id(document_id: str) -> None:
    """Raise ValueError unless *document_id* is a canonical lowercase UUID (server-assigned uuid4)."""
    try:
        canonical: str | None = str(uuid.UUID(document_id))
    except ValueError:
        canonical = None
    if canonical != document_id:
        raise ValueError(
            f"document_id {document_id[:64]!r} is invalid: it must be a UUID as returned by ConvertDocument "
            "(for example 123e4567-e89b-42d3-a456-426614174000)."
        )


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if the IP is in a blocked/private range."""
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return True
    if ip.is_private:
        return True
    return any(ip in net for net in _EXTRA_BLOCKED)


def validate_url_without_dns(url: str) -> urllib.parse.ParseResult:
    """Check the parts of a URL that need no resolver: scheme, host presence, loopback host name, literal IPs.

    Cheap enough to run before a job is accepted. It does not replace validate_url: a name that
    passes here may still resolve to a blocked address.

    Returns the parsed URL. Raises ValueError with a descriptive message on any violation.
    """
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception as exc:
        raise ReasonedValueError(ErrorReason.SOURCE_URL_REFUSED, f"Malformed URL {url!r}: {exc}") from exc

    if parsed.scheme not in _ALLOWED_SCHEMES:
        raise ReasonedValueError(
            ErrorReason.SOURCE_URL_REFUSED, f"URL scheme {parsed.scheme!r} is not allowed; use https (or http)."
        )

    hostname = parsed.hostname
    if not hostname:
        raise ReasonedValueError(ErrorReason.SOURCE_URL_REFUSED, f"URL has no hostname: {url!r}")

    # DevSkim reads "localhost" as leftover debug code (DS162092); here it is the name this guard refuses.
    if hostname.rstrip(".") == "localhost":  # DevSkim: ignore DS162092
        log.warning("Refusing URL host %r: localhost", hostname)  # DevSkim: ignore DS162092
        raise ReasonedValueError(ErrorReason.SOURCE_URL_REFUSED, _NOT_PUBLIC_HOST)

    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        return parsed  # a name: only DNS can say where it points
    if _is_blocked_ip(literal):
        log.warning("Refusing URL host %r: blocked address", hostname)
        raise ReasonedValueError(ErrorReason.SOURCE_URL_REFUSED, _NOT_PUBLIC_HOST)
    return parsed


def validate_url(url: str) -> None:
    """Validate scheme and resolve host IP(s) against blocked ranges.

    Raises ValueError with a descriptive message on any violation.
    """
    parsed = validate_url_without_dns(url)
    hostname = parsed.hostname  # validate_url_without_dns guarantees it is set

    if parsed.scheme == "http":
        log.warning("Fetching over unencrypted HTTP — use https where possible: %s", url)

    try:
        addr_infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as exc:
        log.warning("Refusing URL host %r: cannot resolve: %s", hostname, exc)
        raise ReasonedValueError(ErrorReason.SOURCE_URL_REFUSED, _NOT_PUBLIC_HOST) from exc

    if not addr_infos:
        log.warning("Refusing URL host %r: resolved to no addresses", hostname)
        raise ReasonedValueError(ErrorReason.SOURCE_URL_REFUSED, _NOT_PUBLIC_HOST)

    for _family, _type, _proto, _canon, sockaddr in addr_infos:
        ip_str = sockaddr[0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if _is_blocked_ip(ip):
            log.warning("Refusing URL host %r: resolves to blocked address %s", hostname, ip)
            raise ReasonedValueError(ErrorReason.SOURCE_URL_REFUSED, _NOT_PUBLIC_HOST)


def _check_peer_is_public(sock: socket.socket) -> None:
    """Close *sock* and raise ValueError if it is connected to a blocked address."""
    peer_ip = ipaddress.ip_address(sock.getpeername()[0])
    if _is_blocked_ip(peer_ip):
        sock.close()
        log.warning("Refusing connection: peer %s is a blocked address", peer_ip)
        raise ReasonedValueError(ErrorReason.SOURCE_URL_REFUSED, _NOT_PUBLIC_HOST)


class _CheckedHTTPConnection(HTTPConnection):
    """Checks the TCP peer right after connect, before any request bytes or TLS handshake."""

    def _new_conn(self) -> socket.socket:
        sock = super()._new_conn()
        _check_peer_is_public(sock)
        return sock


class _CheckedHTTPSConnection(HTTPSConnection):
    """As _CheckedHTTPConnection; TLS (SNI, certificate hostname) still uses the original hostname."""

    def _new_conn(self) -> socket.socket:
        sock = super()._new_conn()
        _check_peer_is_public(sock)
        return sock


class _CheckedHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _CheckedHTTPConnection


class _CheckedHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _CheckedHTTPSConnection


class _PublicOnlyAdapter(HTTPAdapter):
    """HTTPAdapter whose connections refuse blocked peer addresses (DNS-rebinding defence)."""

    def init_poolmanager(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _CheckedHTTPConnectionPool,
            "https": _CheckedHTTPSConnectionPool,
        }


_TYPE_SUFFIX = {
    "pdf": ".pdf",
    "html": ".html",
    "docx": ".docx",
    "txt": ".txt",
    "json": ".json",
    "csv": ".csv",
    "xlsx": ".xlsx",
}

# Content-Type → detected type
_CT_MAP = {
    "application/pdf": "pdf",
    "text/html": "html",
    "application/xhtml+xml": "html",
    "text/plain": "txt",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/json": "json",
    "text/csv": "csv",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
}

# URL extension → detected type
_EXT_MAP = {
    ".pdf": "pdf",
    ".html": "html",
    ".htm": "html",
    ".xhtml": "html",
    ".docx": "docx",
    ".txt": "txt",
    ".json": "json",
    ".csv": "csv",
    ".xlsx": "xlsx",
}

# Formats that are read through a mapping (structured.py) instead of Docling.
STRUCTURED_FORMATS = frozenset({"json", "csv", "xlsx"})

# Main part of each OOXML format; its presence in the ZIP directory identifies the format.
_OOXML_PARTS = {"xl/workbook.xml": "xlsx", "word/document.xml": "docx"}

# sniff_format and confirm_structured_format run in the service process, not the resource-limited worker, so a ZIP's
# directory is read with zipdir (never zipfile) and at most this many records of it.
_MAX_SNIFF_ZIP_ENTRIES = 10_000

# JSON's first token: an object (then a key or '}') or an array (then a value or ']'). Bounded,
# unlike parsing, and specific enough that a CSV header such as "[ID],name" does not match.
_JSON_START = re.compile(r'\s*(?:\{\s*["}]|\[\s*[\[{"\-0-9tfn\]])')


def _zip_directory(content: bytes) -> ZipDirectory | str:
    """The ZIP directory of *content*, or a description of the input when it can't be read."""
    try:
        return read_zip_directory(content, _MAX_SNIFF_ZIP_ENTRIES)
    except ZipDirectoryTooLarge as exc:
        return f"a ZIP archive with more than {exc.max_entries} entries"
    except ZipDirectoryError as exc:
        return f"a ZIP archive that is truncated or corrupt: {exc}"


def _ooxml_format(content: bytes) -> str | None:
    """'docx' or 'xlsx' from a complete ZIP's directory; None if it is neither, too large, or not a whole ZIP."""
    directory = _zip_directory(content)
    if isinstance(directory, str):
        return None
    return next((fmt for part, fmt in _OOXML_PARTS.items() if part in directory.names), None)


def _looks_like_json(text: str) -> bool:
    return _JSON_START.match(text) is not None


def declared_format(mime_type: str) -> str | None:
    """The format a Content-Type names ('pdf', 'html', ...), or None if it is not one the service knows."""
    return _CT_MAP.get(mime_type.lower().split(";")[0].strip())


def sniff_format(content: bytes, mime_type: str = "", url: str = "") -> str:
    """Return a format string (e.g. 'pdf', 'html', 'docx', 'txt', 'json', 'csv', 'xlsx').

    JSON and CSV are recognised only from the Content-Type or the URL extension, never from the
    bytes alone, so text that happens to look like JSON or CSV is still text.

    Raises ValueError if the type cannot be determined.
    """
    # Byte sniffing is most reliable — check before headers or URL.
    if content.startswith(b"%PDF-"):
        return "pdf"

    # HTML byte sniffing
    stripped = content.lstrip()
    lower_stripped = stripped.lower()
    if lower_stripped.startswith((b"<html", b"<!doctype")):
        return "html"

    # ZIP-based Office formats: the ZIP directory names the main part. A prefix of a download
    # (fetch_url sniffs 512 bytes) has no directory, so the URL extension decides.
    if content[:4] == b"PK\x03\x04":
        url_path = urllib.parse.urlparse(url).path.lower()
        zip_format = _ooxml_format(content) or next(
            (fmt for fmt in ("docx", "xlsx") if url_path.endswith(f".{fmt}")), None
        )
        if zip_format:
            return zip_format
        # Generic ZIP — fall through to Content-Type / extension checks

    # Content-Type header
    ct = mime_type.lower().split(";")[0].strip()
    detected = declared_format(mime_type)
    if detected:
        return detected

    # URL path extension (least reliable)
    url_path = urllib.parse.urlparse(url).path.lower()
    for ext, fmt in _EXT_MAP.items():
        if url_path.endswith(ext):
            return fmt

    # The message reaches the state record, audit stream and logs: describe the input, never quote it.
    source = f" from {url!r}" if url else ""
    raise ReasonedValueError(
        ErrorReason.UNSUPPORTED_FORMAT,
        f"Cannot determine file type{source}. "
        f"Content-Type was {ct!r}; the input is {len(content)} bytes of {_describe_input(content)}. "
        "Supported formats: PDF, HTML, DOCX, plain text. JSON, CSV and XLSX are read through a mapping: set "
        "ConvertDocumentRequest.mapping to a registered mapping, whose format is then expected; without one they "
        "are recognised only by metadata.mime_type or the URL extension.",
    )


def _describe_input(content: bytes) -> str:
    """Name what *content* is, for a format-mismatch message."""
    if content.startswith(b"%PDF-"):
        return "pdf"
    if content[:4] == b"PK\x03\x04":
        directory = _zip_directory(content)
        if isinstance(directory, str):
            return directory
        ooxml = next((fmt for part, fmt in _OOXML_PARTS.items() if part in directory.names), None)
        return ooxml or f"a ZIP archive without {' or '.join(_OOXML_PARTS)}"
    try:
        text: str | None = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = None
    if text is None or "\0" in text:
        return "binary data"
    if _looks_like_json(text):
        return "json"
    return "html" if text.lstrip().lower().startswith(("<html", "<!doctype")) else "text"


def confirm_structured_format(content: bytes, mapping_id: str, expected: str) -> str:
    """Return *expected* if *content* is a file of that format; raise ValueError naming both otherwise.

    The mapping says what the input must be, so this confirms rather than guesses:
      - json: the first non-whitespace character after an optional UTF-8 BOM is '{' or '['
      - xlsx: a ZIP whose directory lists xl/workbook.xml (a DOCX lists word/document.xml)
      - csv: valid UTF-8 (BOM allowed) without NUL characters, and not starting like JSON
    """
    if expected == "xlsx":
        confirmed = content[:4] == b"PK\x03\x04" and _ooxml_format(content) == "xlsx"
    else:
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = None
        if expected == "json":
            confirmed = text is not None and text.lstrip()[:1] in ("{", "[")
        else:
            confirmed = text is not None and "\0" not in text and not _looks_like_json(text)
    if not confirmed:
        raise ReasonedValueError(
            ErrorReason.MAPPING_FORMAT_MISMATCH,
            f"Mapping {mapping_id!r} reads {expected}, but the input is {_describe_input(content)}.",
        )
    return expected


def validate_format(
    content: bytes,
    declared_format: str,
    allowed_formats: set[str],
    mime_type: str = "",
    url: str = "",
) -> str:
    """Validate format against allowlist and detect actual format.

    Returns the detected format string.
    Raises ValueError if format is not allowed or mismatches declared format.
    """
    detected = sniff_format(content, mime_type, url)

    if detected not in allowed_formats:
        raise ReasonedValueError(
            ErrorReason.UNSUPPORTED_FORMAT,
            f"Detected format {detected!r} is not in allowed formats: {sorted(allowed_formats)}",
        )

    if detected != declared_format:
        raise ReasonedValueError(
            ErrorReason.UNSUPPORTED_FORMAT,
            f"Format mismatch: detected {detected!r} but declared as {declared_format!r}",
        )

    return detected


def validate_content_hash(content: bytes, declared_sha256: str) -> None:
    """Verify SHA-256 hash of content.

    Raises ValueError on mismatch. Does nothing if declared_sha256 is empty.
    """
    if not declared_sha256:
        return

    actual_hash = hashlib.sha256(content).hexdigest()
    if actual_hash != declared_sha256.lower():
        raise ReasonedValueError(
            ErrorReason.HASH_MISMATCH, f"SHA-256 mismatch: expected {declared_sha256!r}, got {actual_hash!r}"
        )


@contextlib.contextmanager
def fetch_url(
    url: str,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout: int = DEFAULT_TIMEOUT,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    expected_format: str | None = None,
) -> Iterator[tuple[str, str]]:
    """Download *url* to a temporary file; yield ``(local_path, detected_type)``.

    *detected_type* is a format string such as ``'pdf'``, ``'html'``, ``'docx'``, ``'txt'``.
    With *expected_format* (a structured source's mapping format) the first bytes are not
    sniffed and *expected_format* is yielded: release downloads are often served as
    application/octet-stream from extension-less URLs, and the caller must confirm the complete
    file with confirm_structured_format instead.
    The temp file is deleted when the context manager exits, whether or not an exception occurred.

    Raises ``ValueError`` for:
    - blocked/private hosts (SSRF prevention)
    - disallowed URL schemes
    - HTTP errors
    - responses that exceed *max_bytes*
    - too many redirects
    - unrecognised content type (without *expected_format*)
    - empty response body
    """
    validate_url(url)

    session = requests.Session()
    # Ignore HTTP(S)_PROXY / ALL_PROXY: a proxy connects to the target itself, so the
    # peer check would only ever see the proxy's address and DNS rebinding would be open again.
    session.trust_env = False
    session.mount("http://", _PublicOnlyAdapter())
    session.mount("https://", _PublicOnlyAdapter())
    resp = None
    tmp_path = None

    try:
        current_url = url
        redirects = 0

        while True:
            resp = session.get(
                current_url,
                allow_redirects=False,
                stream=True,
                timeout=timeout,
            )

            if resp.status_code in _REDIRECT_CODES:
                if redirects >= max_redirects:
                    raise ReasonedValueError(
                        ErrorReason.SOURCE_URL_REFUSED, f"Too many redirects (>{max_redirects}) fetching {url!r}."
                    )
                location = resp.headers.get("Location", "")
                if not location:
                    raise ReasonedValueError(
                        ErrorReason.SOURCE_URL_REFUSED,
                        f"Redirect response from {current_url!r} has no Location header.",
                    )
                next_url = urllib.parse.urljoin(current_url, location)
                validate_url(next_url)  # re-validate every redirect hop
                current_url = next_url
                redirects += 1
                resp.close()
                resp = None
                continue

            break  # non-redirect response

        if resp.status_code != 200:
            raise ReasonedValueError(ErrorReason.SOURCE_URL_REFUSED, f"HTTP {resp.status_code} fetching {url!r}.")

        cl_header = resp.headers.get("Content-Length")
        if cl_header:
            try:
                cl = int(cl_header)
                if cl > max_bytes:
                    raise ReasonedValueError(
                        ErrorReason.SOURCE_URL_REFUSED,
                        f"Content-Length ({cl // (1024 * 1024)} MB) exceeds the "
                        f"{max_bytes // (1024 * 1024)} MB download limit.",
                    )
            except ValueError as exc:
                if "exceeds" in str(exc):
                    raise
                # Ignore unparseable Content-Length headers

        # Read first chunk for content-type sniffing
        first_bytes = b""
        for chunk in resp.iter_content(chunk_size=512):
            first_bytes = chunk
            break

        if not first_bytes:
            raise ReasonedValueError(ErrorReason.SOURCE_URL_REFUSED, f"Empty response body from {url!r}.")

        detected_type = expected_format or sniff_format(
            first_bytes,
            resp.headers.get("Content-Type", ""),
            current_url,
        )
        suffix = _TYPE_SUFFIX.get(detected_type, f".{detected_type}")

        bytes_written = 0

        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp_path = tmp.name
            tmp.write(first_bytes)
            bytes_written = len(first_bytes)

            for chunk in resp.iter_content(chunk_size=65536):
                bytes_written += len(chunk)
                if bytes_written > max_bytes:
                    raise ReasonedValueError(
                        ErrorReason.SOURCE_URL_REFUSED, f"Download exceeded the {max_bytes // (1024 * 1024)} MB limit."
                    )
                tmp.write(chunk)

        log.info(
            "Downloaded %d KB (%s) from %s",
            bytes_written // 1024,
            detected_type,
            url,
        )
        yield tmp_path, detected_type

    finally:
        if tmp_path:
            # Cleanup is best-effort
            with contextlib.suppress(OSError):
                Path(tmp_path).unlink(missing_ok=True)
        if resp is not None:
            with contextlib.suppress(Exception):
                resp.close()
        session.close()
