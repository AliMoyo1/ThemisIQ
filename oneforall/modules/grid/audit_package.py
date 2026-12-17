"""Complete, bounded GRID audit packages. The caller supplies already scoped rows.

Every referenced file is included or the build fails before a response is sent.
No filesystem path, credential or unchecked filename is exposed in the archive.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from core.report_kit.identity import csv_row

MAX_FILES = 1000
MAX_ROWS = 10000
MAX_UNCOMPRESSED = 256 * 1024 * 1024
CHUNK = 1024 * 1024


class PackageUnavailable(ValueError):
    pass


def _csv(headers: list[str], rows: list[list]) -> str:
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(csv_row(row))
        if out.tell() > MAX_UNCOMPRESSED:
            raise PackageUnavailable("Package metadata exceeds the 256 MiB limit; narrow the filters")
    return out.getvalue()


def _utc(value) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value) if value is not None else ""


def build_package(audit: dict, controls: list[dict], findings: list[dict], files: list[dict],
                  checklist: list[dict], *, actor_id: int, filters: dict,
                  resolve_file, created_at: datetime | None = None) -> Path:
    """Return a private completed ZIP path; caller must unlink it after serving.

    resolve_file(file_row) -> (authorized Path, recorded SHA-256 or None).
    A missing/unauthorized file or a hash mismatch aborts the whole package.
    """
    if len(files) > MAX_FILES:
        raise PackageUnavailable(f"Package contains more than {MAX_FILES} files; narrow the filters")
    if sum(map(len, (controls, findings, files, checklist))) > MAX_ROWS:
        raise PackageUnavailable(f"Package contains more than {MAX_ROWS} records; narrow the filters")
    selected_ids = {int(c["id"]) for c in controls}
    controls_by_id = {int(c["id"]): c for c in controls}
    if any(int(f["control_id"]) not in selected_ids for f in files):
        raise PackageUnavailable("Evidence selection does not match the authorized controls")
    if any(int(f["control_id"]) not in selected_ids for f in checklist):
        raise PackageUnavailable("Checklist selection does not match the authorized controls")
    for finding in findings:
        if finding.get("control_id") and int(finding["control_id"]) not in selected_ids:
            raise PackageUnavailable("Finding selection does not match the authorized controls")

    now = created_at or datetime.now(timezone.utc)
    manifest = {"format": "themisiq-grid-audit-package-v1", "audit_id": int(audit["id"]),
                "actor_id": int(actor_id), "created_at_utc": now.astimezone(timezone.utc).isoformat(),
                "filters": filters, "counts": {"controls": len(controls), "findings": len(findings),
                                           "checklist_items": len(checklist), "files": len(files)},
                "files": []}
    target = None
    try:
        handle = tempfile.NamedTemporaryFile(prefix="themisiq-audit-", suffix=".zip", delete=False)
        target = Path(handle.name)
        handle.close()
        os.chmod(target, 0o600)
        index_rows = []
        total = 0
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=False) as archive:
            def add_text(name: str, content: str) -> None:
                nonlocal total
                size = len(content.encode("utf-8"))
                if total + size > MAX_UNCOMPRESSED:
                    raise PackageUnavailable("Package exceeds the 256 MiB limit; narrow the filters")
                archive.writestr(name, content)
                total += size

            for file in files:
                resolved = resolve_file(file)
                if not resolved:
                    raise PackageUnavailable(f"Evidence file {file['id']} is unavailable or outside scope")
                path, expected_hash = resolved
                path = Path(path)
                if not path.is_file() or path.is_symlink():
                    raise PackageUnavailable(f"Evidence file {file['id']} is unavailable")
                size = path.stat().st_size
                if size < 0 or total + size > MAX_UNCOMPRESSED:
                    raise PackageUnavailable("Package exceeds the 256 MiB limit; narrow the filters")
                total += size
                # IDs, not customer filenames, form archive paths. The original name is in index.csv.
                archive_name = f"files/control-{int(file['control_id'])}/evidence-{int(file['id'])}"
                digest = hashlib.sha256()
                written = 0
                with path.open("rb") as source, archive.open(archive_name, "w") as dest:
                    while block := source.read(CHUNK):
                        written += len(block)
                        if written > size or written > MAX_UNCOMPRESSED:
                            raise PackageUnavailable("Evidence changed while packaging")
                        digest.update(block)
                        dest.write(block)
                if written != size or (expected_hash and digest.hexdigest().lower() != expected_hash.lower()):
                    raise PackageUnavailable(f"Evidence file {file['id']} failed integrity verification")
                item = {"id": int(file["id"]), "control_id": int(file["control_id"]),
                        "archive_path": archive_name, "sha256": digest.hexdigest(), "bytes": written,
                        "recorded_sha256_verified": bool(expected_hash), "status": file.get("status") or ""}
                manifest["files"].append(item)
                control = controls_by_id[int(file["control_id"])]
                index_rows.append([file["control_id"], control.get("control_id"), control.get("name"),
                                   file["id"], file.get("original_name"), file.get("status"),
                                   file.get("version"), archive_name, digest.hexdigest(), written])

            # Every control gets one index row even when it has no evidence file.
            with_files = {int(row[0]) for row in index_rows}
            for control in controls:
                if int(control["id"]) not in with_files:
                    index_rows.append([control["id"], control.get("control_id"), control.get("name"),
                                       "", "", "", "", "", "", ""])
            add_text("index.csv", _csv(
                ["control_id", "control_ref", "control_name", "evidence_id", "original_name", "file_status",
                 "version", "archive_path", "sha256", "bytes"], index_rows))
            checklist_by_control = {}
            for item in checklist:
                checklist_by_control.setdefault(int(item["control_id"]), []).append(item)
            add_text("checklist.csv", _csv(
                ["audit_id", "control_id", "control_ref", "control_name", "control_status", "risk_level",
                 "assignee", "due_date", "checklist_item_id", "checklist_item", "checklist_description", "required"],
                [[audit["id"], c["id"], c.get("control_id"), c.get("name"), c.get("status"),
                  c.get("risk_level"), c.get("assignee_name"), _utc(c.get("due_date")),
                  item.get("id") if item else "", item.get("name") if item else "",
                  item.get("description") if item else "",
                  item.get("required") if item else ""]
                 for c in controls for item in (checklist_by_control.get(int(c["id"])) or [None])]))
            add_text("findings.csv", _csv(
                ["finding_id", "reference", "control_id", "title", "severity", "status", "cap_status",
                 "description", "assigned_to", "root_cause", "corrective_action", "preventive_action",
                 "due_date", "target_date", "response_deadline", "mgmt_response", "mgmt_response_status",
                 "mgmt_response_by", "mgmt_response_at", "effectiveness_review", "verification_notes",
                 "verified_by", "verified_at", "closed_at", "source_finding_id", "created_at"],
                [[n.get("id"), n.get("ref_no"), n.get("control_id"), n.get("title"),
                  n.get("severity"), n.get("status"), n.get("cap_status"), n.get("description"),
                  n.get("assigned_name"), n.get("root_cause"), n.get("corrective_action"),
                  n.get("preventive_action"), _utc(n.get("due_date")), _utc(n.get("target_date")),
                  _utc(n.get("response_deadline")), n.get("mgmt_response"), n.get("mgmt_response_status"),
                  n.get("mgmt_response_by_name"), _utc(n.get("mgmt_response_at")),
                  n.get("effectiveness_review"), n.get("verification_notes"), n.get("verified_by_name"),
                  _utc(n.get("verified_at")), _utc(n.get("closed_at")), n.get("source_nc_id"),
                  _utc(n.get("created_at"))]
                 for n in findings]))
            add_text("manifest.json", json.dumps(manifest, sort_keys=True, default=str, indent=2))
            add_text("README.txt", (
                f"ThemisIQ audit review copy\nAudit: {audit.get('name') or audit['id']}\n"
                f"Audit ID: {audit['id']}\nExported at (UTC): {manifest['created_at_utc']}\n"
                f"Exported by user ID: {actor_id}\nFilters: {json.dumps(filters, sort_keys=True)}\n"
                "index.csv includes every selected control and file, including rejected files. "
                "checklist.csv and findings.csv contain the same selected audit scope. "
                "A computed SHA-256 is recorded for each included file. "
                "For Vault files with a recorded hash, that hash was verified while packaging; "
                "legacy GRID files may have no recorded hash. This is a review copy, not an audit sign-off.\n"))
        if target.stat().st_size > MAX_UNCOMPRESSED:
            raise PackageUnavailable("Compressed package exceeds the 256 MiB limit; narrow the filters")
        return target
    except Exception:
        if target is not None:
            target.unlink(missing_ok=True)
        raise
