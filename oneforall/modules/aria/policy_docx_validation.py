"""Dependency-free OOXML guard shared by policy storage and the isolated parser."""
from __future__ import annotations

import zipfile
from pathlib import Path
from typing import BinaryIO


MAX_DOCX_TOTAL_UNCOMPRESSED = 100 * 1024 * 1024
MAX_DOCX_ENTRIES = 2000
MAX_DOCX_EXPANSION_RATIO = 200
_REQUIRED_OOXML_MEMBERS = {"[Content_Types].xml", "word/document.xml"}
_DISALLOWED_MEMBER_PREFIXES = ("word/vbaProject", "word/embeddings/", "word/activeX/")


class DocxValidationError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def validate_docx_stream(source: BinaryIO, filename: str) -> None:
    """Reject untrusted OOXML packages before any document library opens them.

    The caller controls where this code executes. The intake path calls it
    only inside the isolated worker, before parsing document content.
    """
    if Path(filename).suffix.lower() != ".docx":
        raise DocxValidationError("INVALID_TEMPLATE", "File must have a .docx extension.")
    if source.read(4) not in (b"PK\x03\x04", b"PK\x05\x06"):
        raise DocxValidationError("INVALID_TEMPLATE", "File is not a valid ZIP/OOXML package.")
    source.seek(0)
    try:
        archive = zipfile.ZipFile(source)
    except zipfile.BadZipFile as exc:
        raise DocxValidationError("INVALID_TEMPLATE", "File is not a valid ZIP archive.") from exc
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_DOCX_ENTRIES:
            raise DocxValidationError("ARCHIVE_TOO_LARGE", f"Archive has {len(infos)} entries, maximum {MAX_DOCX_ENTRIES}.")
        total_uncompressed = 0
        names, lowered = set(), set()
        for info in infos:
            if info.flag_bits & 0x1:
                raise DocxValidationError("INVALID_TEMPLATE", "Encrypted archive entries are not allowed.")
            name = info.filename
            if name.lower() in lowered:
                # Two entries with one name: readers disagree on which one counts, so what is checked may not be
                # what is opened.
                raise DocxValidationError("INVALID_TEMPLATE", f"Duplicate archive entry: {name!r}")
            lowered.add(name.lower())
            names.add(name)
            if name.startswith(("/", "\\")) or ".." in Path(name).parts:
                raise DocxValidationError("INVALID_TEMPLATE", f"Unsafe archive entry path: {name!r}")
            total_uncompressed += info.file_size
            if total_uncompressed > MAX_DOCX_TOTAL_UNCOMPRESSED:
                raise DocxValidationError("ARCHIVE_TOO_LARGE", f"Uncompressed content exceeds {MAX_DOCX_TOTAL_UNCOMPRESSED} bytes.")
            if info.compress_size > 0 and info.file_size / info.compress_size > MAX_DOCX_EXPANSION_RATIO:
                ratio = info.file_size / info.compress_size
                raise DocxValidationError("ARCHIVE_TOO_LARGE", f"Entry {name!r} has a suspicious {ratio:.0f}x expansion ratio.")
            for prefix in _DISALLOWED_MEMBER_PREFIXES:
                if name.startswith(prefix):
                    raise DocxValidationError("INVALID_TEMPLATE", f"Disallowed content found ({name!r}): macros, OLE objects and ActiveX controls are not accepted.")
        missing = _REQUIRED_OOXML_MEMBERS - names
        if missing:
            raise DocxValidationError("INVALID_TEMPLATE", f"Not a valid Word document (missing {sorted(missing)}).")


_MAX_RELS_PART = 1024 * 1024
_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"


def reject_external_parts(source: BinaryIO) -> None:
    """Refuse a template whose package points outside itself: linked pictures, a remote attached template, frames,
    sub-documents or linked objects. Opening such a file in Word or a converter can fetch from the network, so a
    template that only lends its look has no reason to carry one. Ordinary hyperlinks stay allowed: they are text
    until someone clicks them. Run after validate_docx_stream, in the isolated worker."""
    from lxml import etree
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, load_dtd=False)
    source.seek(0)
    with zipfile.ZipFile(source) as archive:
        for info in archive.infolist():
            if not info.filename.lower().endswith(".rels"):
                continue
            if info.file_size > _MAX_RELS_PART:
                raise DocxValidationError("ARCHIVE_TOO_LARGE", f"Relationship part {info.filename!r} is too large.")
            try:
                root = etree.fromstring(archive.read(info), parser)
            except etree.XMLSyntaxError as exc:
                raise DocxValidationError("INVALID_TEMPLATE", "A relationship part is not well formed.") from exc
            for rel in root.iter(_REL_NS):
                external = (rel.get("TargetMode") or "").lower() == "external"
                target = (rel.get("Target") or "").strip().lower()
                if (external or target.startswith(("http:", "https:", "file:", "\\\\", "//"))) \
                        and not (rel.get("Type") or "").endswith("/hyperlink"):
                    raise DocxValidationError(
                        "EXTERNAL_RELATIONSHIP",
                        "The template links to content outside the file (a linked picture, remote template or "
                        "frame). Save it with the content embedded, or remove the link, and upload it again.")
