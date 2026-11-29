"""
ARIA template design review (plans/2026-11-aria-template-build-ledger.md).

A template moves through design_state: NULL (uploaded before design review existed) or needs_review (design read
from the file, waiting for review), then approved or rejected. Approval names the exact preview PDF the reviewer saw;
an approved design never changes, and a correction is a new upload. Drafts are built only from approved designs
(policy_workflow_service.approved_profile).
"""
from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path

from core.timeutils import utcnow
from modules.aria.policy_template_profile import (
    ProfileError, canonical, issue_message, profile_sha256, validate_issues, validate_profile,
)

MAX_TEMPLATE_BYTES = 25 * 1024 * 1024  # the isolated worker's source limit
_REJECTIONS = {
    "EXTERNAL_RELATIONSHIP": "The template links to content outside the file (a linked picture, remote template or "
                             "frame). Save it with that content embedded, or remove the link, and upload it again.",
    "ARCHIVE_TOO_LARGE": "The template is too large or too complex to read. Remove large pictures or pages and "
                         "upload it again.",
}
_UNREADABLE = "This file is not a Word document that can be read safely. Save it again as .docx and upload it."

# Synthetic content for the design preview: a long title, a framework the sample did not name, headings, a table and
# a different organization, so the reviewer sees the design with content that is plainly not the sample's.
_SAMPLE_META = {
    "title": "Cardholder Data Protection and Encryption Key Management Policy for Payment Environments",
    "doc_id": "POL-SAMPLE", "version": "1.0", "framework_label": "PCI DSS v4.0", "doc_type": "Policy",
    "org_name": "Sample Organization", "status": "Design preview (sample content)",
}
_SAMPLE_BODY = """# 1. Purpose
This sample text shows how documents built with this template will look. None of it comes from the uploaded file.

# 2. Scope
## 2.1 Systems in scope
Every system that stores, processes or transmits cardholder data.

### 2.1.1 Supporting services
- Key management service
- **Logging** and *monitoring* platforms

| Control | Owner | Review |
|---|---|---|
| Encryption at rest | Security Engineering | Quarterly |
| Key rotation | Platform Operations | Annually |

# 3. Policy statements
1. Cardholder data is encrypted with approved algorithms.
2. Keys are rotated at least once a year.
"""


class TemplateDesignError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(message)


def extract_design(path: Path, filename: str) -> tuple[dict, list]:
    """Read the design of a stored template in the isolated worker, then validate it here. Blocking."""
    from modules.aria.policy_extract_protocol import ExtractionRejected
    from modules.aria.policy_intake import IntakeError, _extract_isolated
    try:
        result = _extract_isolated(path, ".docx", filename or "template.docx", operation="style_profile")
    except ExtractionRejected as exc:
        raise TemplateDesignError(422, _REJECTIONS.get(exc.code, _UNREADABLE)) from None
    except IntakeError as exc:
        if exc.status == 503:
            raise TemplateDesignError(503, "Template reading is unavailable right now. Try again in a few minutes.") from None
        raise TemplateDesignError(422, _UNREADABLE) from None
    try:
        return validate_profile(result["profile"]), validate_issues(result["issues"])
    except ProfileError:
        # A worker reply that fails the schema is a fault of the worker, not of the person's file.
        raise TemplateDesignError(503, "Template reading returned an unusable result. Try again later.") from None


def design_columns(profile: dict, issues: list) -> dict:
    from modules.aria.policy_template_profile import EXTRACTOR_VERSION
    return {"design_state": "needs_review", "profile_json": canonical(profile),
            "profile_sha256": profile_sha256(profile), "profile_issues_json": json.dumps(issues),
            "extractor_version": EXTRACTOR_VERSION}


def design_payload(row: dict) -> dict:
    """What the review panel shows: the design, its notes, and who reviewed it. No file paths, no sample text."""
    profile = json.loads(row["profile_json"]) if row.get("profile_json") else None
    issues = json.loads(row["profile_issues_json"]) if row.get("profile_issues_json") else []
    return {
        "id": row["id"], "name": row.get("name"), "design_state": row.get("design_state") or "legacy",
        "profile": profile, "profile_sha256": row.get("profile_sha256"),
        "issues": [{**i, "message": issue_message(i["code"])} for i in issues],
        "preview_sha256": row.get("preview_sha256"), "created_by": row.get("created_by"),
        "reviewed_by": row.get("reviewed_by"), "reviewed_by_name": row.get("reviewed_by_name"),
        "reviewed_at": row.get("reviewed_at"), "review_note": row.get("review_note"),
    }


def render_preview_pdf(profile: dict) -> bytes:
    """Lay out the sample content with the profile and convert it with the preview worker. Blocking."""
    import io
    from modules.aria import policy_preview as preview
    from modules.aria.policy_design_renderer import render_policy
    document, _ = render_policy(_SAMPLE_BODY, profile, _SAMPLE_META)
    buffer = io.BytesIO()
    document.save(buffer)
    try:
        job_id = preview.submit_conversion_job(buffer.getvalue())
    except Exception:
        raise TemplateDesignError(503, "The preview service is unavailable right now. Try again in a few minutes.") from None
    try:
        return preview.poll_conversion_result(job_id)
    except preview.ConversionTimeoutError:
        raise TemplateDesignError(503, "The preview took too long. Try again.") from None
    except preview.ConversionFailedError:
        raise TemplateDesignError(503, "The preview could not be made. Try again later.") from None
    finally:
        preview.cleanup_job(job_id)


def store_preview(template_dir: Path, pdf: bytes) -> tuple[str, str]:
    """Write a preview PDF under a generated name; return (relative path, sha256)."""
    folder = template_dir / "previews"
    folder.mkdir(parents=True, exist_ok=True)
    name = f"previews/{uuid.uuid4().hex}.pdf"
    target = template_dir / name
    temp = target.with_suffix(".part")
    temp.write_bytes(pdf)
    temp.replace(target)
    return name, hashlib.sha256(pdf).hexdigest()


def decide(db, template: dict, actor: dict, decision: str, preview_sha256: str, note: str) -> None:
    """Approve or reject a design. Raises TemplateDesignError; the caller has checked scope and capability."""
    if decision not in ("approve", "reject"):
        raise TemplateDesignError(400, "Choose approve or reject.")
    if template.get("design_state") != "needs_review":
        raise TemplateDesignError(409, "This template's design is not waiting for review.")
    if template.get("created_by") is not None and int(template["created_by"]) == int(actor["id"]):
        raise TemplateDesignError(403, "The person who uploaded a template cannot approve its design.")
    if not template.get("preview_sha256"):
        raise TemplateDesignError(409, "Make a preview and look at it before deciding.")
    if preview_sha256 != template["preview_sha256"]:
        raise TemplateDesignError(409, "A newer preview exists. Open it and decide again.")
    if decision == "reject" and not (note or "").strip():
        raise TemplateDesignError(400, "Say why the design is rejected.")
    state = "approved" if decision == "approve" else "rejected"
    updated = db.execute(
        "UPDATE aria_doc_templates SET design_state=%s, reviewed_by=%s, reviewed_at=%s, review_note=%s, "
        "updated_at=%s WHERE id=%s AND design_state='needs_review' AND preview_sha256=%s AND profile_sha256=%s",
        (state, actor["id"], utcnow().isoformat(), (note or "").strip()[:1000] or None, utcnow().isoformat(),
         template["id"], preview_sha256, template["profile_sha256"]),
    )
    if not getattr(updated, "rowcount", 0):
        raise TemplateDesignError(409, "Someone else changed this template. Reload and decide again.")
