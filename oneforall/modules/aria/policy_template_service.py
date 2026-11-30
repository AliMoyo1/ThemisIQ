"""
ARIA templates and the organization logo library (plans/2026-11-aria-template-build-ledger.md, rework 2026-11-30).

A template's design is read from its file in the isolated worker; from then on it is 'ready' and anyone who can build
policies uses it. design_state NULL is a template uploaded before designs were read: it is read the first time a
document is built with it. Logos live in one library per organization (aria_logos): pictures found in an uploaded
template join it, people with aria.policy.create upload more, and a template names its logo by hash.
"""
from __future__ import annotations

import hashlib
import json
import re as _re
import uuid
from pathlib import Path

from modules.aria.policy_template_profile import (
    ProfileError, canonical, issue_message, profile_sha256, validate_issues, validate_logos, validate_profile,
)

MAX_TEMPLATE_BYTES = 25 * 1024 * 1024  # the isolated worker's source limit
MAX_LIBRARY_LOGOS = 50  # active logos per organization
_REJECTIONS = {
    "EXTERNAL_RELATIONSHIP": "The template links to content outside the file (a linked picture, remote template or "
                             "frame). Save it with that content embedded, or remove the link, and upload it again.",
    "ARCHIVE_TOO_LARGE": "The template is too large or too complex to read. Remove large pictures or pages and "
                         "upload it again.",
}
_UNREADABLE = "This file is not a Word document that can be read safely. Save it again as .docx and upload it."

# Synthetic content for the design preview: a long title, a framework the sample did not name, headings, a table and
# a different organization, so the preview shows the design with content that is plainly not the sample's.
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


# ── Reading a design ─────────────────────────────────────────────────────────────────────────────────────────────

def extract_design(path: Path, filename: str) -> tuple[dict, list, list]:
    """Read the design of a stored template in the isolated worker, then validate it here. Blocking.
    Returns (profile, issues, logos) where logos is [(meta, png bytes)]."""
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
        return (validate_profile(result["profile"]), validate_issues(result["issues"]),
                validate_logos(result.get("logos", [])))
    except ProfileError:
        # A worker reply that fails the schema is a fault of the worker, not of the person's file.
        raise TemplateDesignError(503, "Template reading returned an unusable result. Try again later.") from None


def extract_stored(template_dir: Path, template: dict) -> tuple[dict, list, list]:
    """extract_design for a template already on disk. Blocking."""
    path = (template_dir / (template.get("file_path") or "")).resolve()
    if not path.is_relative_to(template_dir.resolve()) or not path.is_file():
        raise TemplateDesignError(404, "The template's file is missing. Upload the template again.")
    if path.stat().st_size > MAX_TEMPLATE_BYTES:
        raise TemplateDesignError(413, "Templates can be up to 25 MB. Upload a smaller copy.")
    return extract_design(path, template.get("file_name") or "")


def design_columns(db, template_dir: Path, org_id, actor: dict, source_name: str, profile: dict, issues: list,
                   logos: list) -> dict:
    """Columns for a template whose design was just read. Logos found in it join the organization's library and the
    first becomes the template's logo, in the header and on the cover. A template of no organization (shared) carries
    no logo: one organization's logo must never reach another's documents (D12)."""
    from modules.aria.policy_template_profile import EXTRACTOR_VERSION
    profile = dict(profile)
    if org_id is not None:
        for meta, png in logos:
            digest = store_logo(template_dir, png)
            if _library_add(db, org_id, actor.get("id"), digest, f"From {source_name}"[:120], "template",
                            int(meta.get("width_mm") or 40)) and "logo" not in profile:
                profile["logo"] = {"sha256": digest, "width_mm": int(meta.get("width_mm") or 40),
                                   "header": True, "cover": True}
    profile = validate_profile(profile)
    return {"design_state": "ready", "profile_json": canonical(profile), "profile_sha256": profile_sha256(profile),
            "profile_issues_json": json.dumps(issues), "extractor_version": EXTRACTOR_VERSION}


def save_read_design(db, template_dir: Path, template: dict, actor: dict, profile: dict, issues: list,
                     logos: list) -> dict:
    """Store the design read from an older template and return the row. When someone else read it first, their
    reading stands (the file is the same). The caller commits."""
    cols = design_columns(db, template_dir, template.get("org_id"), actor, template.get("name") or "template",
                          profile, issues, logos)
    db.execute(
        "UPDATE aria_doc_templates SET design_state=%s, profile_json=%s, profile_sha256=%s, profile_issues_json=%s, "
        "extractor_version=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s AND design_state IS NULL",
        (cols["design_state"], cols["profile_json"], cols["profile_sha256"], cols["profile_issues_json"],
         cols["extractor_version"], template["id"]),
    )
    return dict(db.execute("SELECT * FROM aria_doc_templates WHERE id=%s", (template["id"],)).fetchone())


# ── Logo files ───────────────────────────────────────────────────────────────────────────────────────────────────
# Clean PNGs named by their SHA-256 under <template dir>/logos. A profile names its logo by hash, and every read
# re-checks the bytes against the name.

def _logo_path(template_dir: Path, sha256: str) -> Path:
    if not _re.fullmatch(r"[0-9a-f]{64}", sha256 or ""):
        raise TemplateDesignError(404, "Logo not found.")
    return template_dir / "logos" / f"{sha256}.png"


def store_logo(template_dir: Path, png: bytes) -> str:
    digest = hashlib.sha256(png).hexdigest()
    target = _logo_path(template_dir, digest)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        temp = target.with_suffix(f".{uuid.uuid4().hex}.part")
        temp.write_bytes(png)
        temp.replace(target)
    return digest


def load_logo(template_dir: Path, sha256: str) -> bytes:
    """The logo's bytes, checked against its name; TemplateDesignError when missing or altered."""
    path = _logo_path(template_dir, sha256)
    try:
        data = path.read_bytes()
    except OSError:
        raise TemplateDesignError(409, "The template's logo file is missing. Choose its logo again.") from None
    if hashlib.sha256(data).hexdigest() != sha256:
        raise TemplateDesignError(409, "The template's logo file changed. Choose its logo again.")
    return data


# ── The organization's logo library ──────────────────────────────────────────────────────────────────────────────

def _library_add(db, org_id: int, actor_id, digest: str, name: str, source: str, width_mm: int) -> bool:
    """Put a stored logo file into the organization's library (again, when it was removed). False when the library
    is full."""
    row = db.execute("SELECT id, is_active FROM aria_logos WHERE org_id=%s AND sha256=%s", (org_id, digest)).fetchone()
    if row and row["is_active"]:
        return True
    active = db.execute("SELECT COUNT(*) AS n FROM aria_logos WHERE org_id=%s AND is_active=1", (org_id,)).fetchone()
    if active["n"] >= MAX_LIBRARY_LOGOS:
        return False
    if row:
        db.execute("UPDATE aria_logos SET is_active=1 WHERE id=%s", (row["id"],))
    else:
        db.execute("INSERT INTO aria_logos (org_id, sha256, name, source, width_mm, created_by) "
                   "VALUES (%s,%s,%s,%s,%s,%s)", (org_id, digest, name, source, width_mm, actor_id))
    return True


def list_logos(db, org_id) -> list[dict]:
    if org_id is None:
        return []
    return [dict(r) for r in db.execute(
        "SELECT l.id, l.sha256, l.name, l.source, l.width_mm, l.created_at, u.full_name AS created_by_name "
        "FROM aria_logos l LEFT JOIN users u ON u.id=l.created_by "
        "WHERE l.org_id=%s AND l.is_active=1 ORDER BY l.created_at DESC, l.id DESC", (org_id,)).fetchall()]


def logo_visible(db, org_id, sha256: str) -> bool:
    """A logo file is served only to members of an organization whose library holds it."""
    if org_id is None:
        return False
    return db.execute("SELECT 1 FROM aria_logos WHERE org_id=%s AND sha256=%s", (org_id, sha256)).fetchone() is not None


def add_logo(db, template_dir: Path, org_id, actor: dict, png: bytes | None, name: str) -> dict:
    """Add an uploaded logo, already re-encoded by normalize_logo, to the organization's library."""
    if org_id is None:
        raise TemplateDesignError(400, "Logos belong to an organization. Sign in as a member of one to add a logo.")
    if png is None:
        raise TemplateDesignError(422, "The logo must be a PNG, JPEG or GIF under 2 MB and 2 megapixels.")
    digest = store_logo(template_dir, png)
    if not _library_add(db, org_id, actor.get("id"), digest, (name or "Logo")[:120], "uploaded", 40):
        raise TemplateDesignError(409, f"Your organization already has {MAX_LIBRARY_LOGOS} logos. Remove one first.")
    return dict(db.execute("SELECT id, sha256, name, source, width_mm FROM aria_logos WHERE org_id=%s AND sha256=%s",
                           (org_id, digest)).fetchone())


def remove_logo(db, org_id, logo_id: int) -> tuple[dict, int]:
    """Take a logo out of the library and off the organization's templates that use it (D11). Documents already
    built keep theirs. Returns (logo, templates changed). The caller commits."""
    row = db.execute("SELECT * FROM aria_logos WHERE id=%s AND org_id=%s AND is_active=1",
                     (logo_id, org_id)).fetchone() if org_id is not None else None
    if not row:
        raise TemplateDesignError(404, "Logo not found.")
    row = dict(row)
    db.execute("UPDATE aria_logos SET is_active=0 WHERE id=%s", (logo_id,))
    changed = 0
    for tpl in db.execute("SELECT id, profile_json FROM aria_doc_templates WHERE org_id=%s AND profile_json LIKE %s",
                          (org_id, f"%{row['sha256']}%")).fetchall():
        profile = json.loads(tpl["profile_json"])
        if (profile.get("logo") or {}).get("sha256") != row["sha256"]:
            continue
        profile.pop("logo")
        profile = validate_profile(profile)
        db.execute("UPDATE aria_doc_templates SET profile_json=%s, profile_sha256=%s, preview_path=NULL, "
                   "preview_sha256=NULL, updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                   (canonical(profile), profile_sha256(profile), tpl["id"]))
        changed += 1
    return row, changed


def choose_logo(db, template: dict, sha256: str | None, header: bool, cover: bool) -> dict:
    """Give a template one of its organization's logos, and say where it goes; or no logo. The caller commits."""
    if template.get("design_state") != "ready" or not template.get("profile_json"):
        raise TemplateDesignError(409, "Read this template's design first.")
    profile = validate_profile(json.loads(template["profile_json"]))
    if sha256:
        if template.get("org_id") is None:
            raise TemplateDesignError(409, "A shared template cannot carry an organization's logo. Upload a copy of "
                                           "it for your organization instead.")
        logo = db.execute("SELECT width_mm FROM aria_logos WHERE org_id=%s AND sha256=%s AND is_active=1",
                          (template["org_id"], sha256)).fetchone()
        if logo is None:
            raise TemplateDesignError(404, "That logo is not in your organization's logos.")
        if not (header or cover):
            raise TemplateDesignError(400, "Choose where the logo goes: the header, the cover, or both.")
        profile["logo"] = {"sha256": sha256, "width_mm": int(logo["width_mm"]), "header": bool(header),
                           "cover": bool(cover)}
    else:
        profile.pop("logo", None)
    profile = validate_profile(profile)
    updated = db.execute(
        "UPDATE aria_doc_templates SET profile_json=%s, profile_sha256=%s, preview_path=NULL, preview_sha256=NULL, "
        "updated_at=CURRENT_TIMESTAMP WHERE id=%s AND profile_sha256=%s",
        (canonical(profile), profile_sha256(profile), template["id"], template["profile_sha256"]),
    )
    if not getattr(updated, "rowcount", 0):
        raise TemplateDesignError(409, "Someone else changed this template. Reload and try again.")
    return profile


# ── The design panel and its preview ─────────────────────────────────────────────────────────────────────────────

def design_payload(row: dict) -> dict:
    """What the design panel shows: the design, its notes and its logo. No file paths, no sample text."""
    profile = json.loads(row["profile_json"]) if row.get("profile_json") else None
    issues = json.loads(row["profile_issues_json"]) if row.get("profile_issues_json") else []
    return {
        "id": row["id"], "name": row.get("name"), "design_state": row.get("design_state") or "legacy",
        "shared": row.get("org_id") is None, "profile": profile,
        "issues": [{**i, "message": issue_message(i["code"])} for i in issues],
        "has_preview": bool(row.get("preview_path")), "logo": (profile or {}).get("logo"),
    }


def render_preview_pdf(profile: dict, logo_png: bytes | None = None) -> bytes:
    """Lay out the sample content with the profile (and its logo) and convert it with the preview worker. Blocking."""
    import io
    from modules.aria import policy_preview as preview
    from modules.aria.policy_design_renderer import render_policy
    document, _ = render_policy(_SAMPLE_BODY, profile, _SAMPLE_META, logo_png=logo_png)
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
