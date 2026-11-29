"""Bounded local protocol for the separate policy extraction service.

No source path, application credentials, or database connection crosses the
socket. The worker receives the bytes of one document and returns one JSON
result. The web process treats a missing or malformed worker as unavailable.

Two operations share the socket: "parse" (policy import text spans, the
original version 1 request, which carries no operation field) and
"style_profile" (the look of an ARIA template, DOCX only).
"""
from __future__ import annotations

import json
import socket
import struct
from pathlib import Path


SOCKET_PATH = "/run/themisiq-policy-extract.sock"
MAX_SOURCE = 25 * 1024 * 1024
MAX_HEADER = 4096
MAX_RESULT = 1_500_000
OPERATIONS = ("parse", "style_profile")
REJECTION_CODES = ("INVALID_DOCX", "INVALID_TEMPLATE", "ARCHIVE_TOO_LARGE", "EXTERNAL_RELATIONSHIP",
                   "PROFILE_INVALID")


class ExtractionUnavailable(Exception):
    """The bounded extraction service could not produce a valid result."""


class ExtractionRejected(Exception):
    """The isolated parser rejected the uploaded source. code is one of
    REJECTION_CODES: a fixed word, never text taken from the document."""

    def __init__(self, message: str, code: str = "INVALID_DOCX"):
        super().__init__(message)
        self.code = code if code in REJECTION_CODES else "INVALID_DOCX"


def _read_exact(stream, size: int) -> bytes:
    chunks = []
    while size:
        part = stream.read(size)
        if not part:
            raise ExtractionUnavailable("The extraction service ended early.")
        chunks.append(part)
        size -= len(part)
    return b"".join(chunks)


def _metadata(extension: str, filename: str, size: int, operation: str = "parse") -> bytes:
    if extension not in (".docx", ".pdf") or not isinstance(filename, str) or not 0 < len(filename) <= 255:
        raise ExtractionUnavailable("Invalid extraction request.")
    if operation not in OPERATIONS or (operation == "style_profile" and extension != ".docx"):
        raise ExtractionUnavailable("Invalid extraction request.")
    if not 0 < size <= MAX_SOURCE:
        raise ExtractionUnavailable("Document exceeds the extraction limit.")
    fields = {"version": 1, "extension": extension, "filename": filename, "size": size}
    if operation != "parse":  # a header without an operation is a parse request, as before
        fields["operation"] = operation
    header = json.dumps(fields, ensure_ascii=True).encode("ascii")
    if len(header) > MAX_HEADER:
        raise ExtractionUnavailable("Invalid extraction request.")
    return header


def request(path: Path, extension: str, filename: str, *, socket_path: str = SOCKET_PATH,
            timeout: float = 40, operation: str = "parse") -> dict:
    """Ask the isolated worker to parse one already-staged private file, or to read a template's design."""
    size = path.stat().st_size
    header = _metadata(extension, filename, size, operation)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(socket_path)
            with path.open("rb") as source:
                connection.sendall(struct.pack("!I", len(header)) + header)
                while chunk := source.read(64 * 1024):
                    connection.sendall(chunk)
            connection.shutdown(socket.SHUT_WR)
            with connection.makefile("rb") as response:
                result_size = struct.unpack("!I", _read_exact(response, 4))[0]
                if not 0 < result_size <= MAX_RESULT:
                    raise ExtractionUnavailable("Invalid extraction service response.")
                result = json.loads(_read_exact(response, result_size))
    except (OSError, ValueError, struct.error, json.JSONDecodeError) as exc:
        raise ExtractionUnavailable("The extraction service is unavailable.") from exc
    return check_result(result, operation)


def check_result(result, operation: str) -> dict:
    """Shape check of a worker reply; the caller still validates a style profile in full."""
    if isinstance(result, dict) and result.get("error") == "invalid_document":
        raise ExtractionRejected("The document failed validation.", str(result.get("code") or ""))
    if operation == "style_profile":
        if (not isinstance(result, dict) or not isinstance(result.get("profile"), dict)
                or not isinstance(result.get("issues"), list) or not isinstance(result.get("logos", []), list)):
            raise ExtractionUnavailable("Invalid extraction service response.")
        return result
    if not isinstance(result, dict) or not isinstance(result.get("spans"), list):
        raise ExtractionUnavailable("Invalid extraction service response.")
    return result


def run_operation(payload: bytes, extension: str, filename: str, operation: str) -> dict:
    """Worker side: one operation on untrusted bytes. An error reply carries a fixed code only, never document
    text, so a malformed source stays distinct from a missing worker without leaking content."""
    try:
        if operation == "style_profile":
            from modules.aria.policy_template_profile import extract_profile
            return extract_profile(payload)
        from modules.aria.policy_parser import extract
        return extract(payload, extension, filename)
    except Exception as exc:
        code = getattr(exc, "code", "")
        return {"error": "invalid_document", "code": code if code in REJECTION_CODES else "INVALID_DOCX"}


def serve_once(input_stream, output_stream) -> int:
    """Handle one systemd socket-activated connection; return no details on error."""
    try:
        header_size = struct.unpack("!I", _read_exact(input_stream, 4))[0]
        if not 0 < header_size <= MAX_HEADER:
            return 2
        header = json.loads(_read_exact(input_stream, header_size))
        if not isinstance(header, dict) or header.get("version") != 1:
            return 2
        extension, filename, size = (header.get("extension"), header.get("filename"), header.get("size"))
        operation = header.get("operation", "parse")
        if isinstance(size, bool) or not isinstance(size, int) or not isinstance(operation, str):
            return 2
        _metadata(extension, filename, size, operation)
        payload = _read_exact(input_stream, size)
        extracted = run_operation(payload, extension, filename, operation)
        result = json.dumps(extracted, ensure_ascii=True).encode("ascii")
        if not 0 < len(result) <= MAX_RESULT:
            return 3
        output_stream.write(struct.pack("!I", len(result)) + result)
        output_stream.flush()
        return 0
    except (ExtractionUnavailable, OSError, ValueError, TypeError, struct.error, json.JSONDecodeError):
        return 2
    except Exception:
        # Parser exceptions must not expose document content in the socket reply.
        return 3
