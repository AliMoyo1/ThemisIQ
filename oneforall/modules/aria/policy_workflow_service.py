"""
PLAN-35 T04: draft lifecycle for the ARIA policy authoring workflow.

Scope of this module as of T04: create/read/list/save/discard/recover a
draft, and the generation persistence path that replaces
api_generate_policy's direct aria_documents upsert. Build (T05, needs the
PDF pipeline), confirm (T06), and submit/decide (T07) are later tasks and
are not implemented here.

Internal helpers take the caller's `db` connection and never commit/close
it themselves unless noted -- callers own the transaction boundary, per
the plan's transaction-algorithm rules (section 9).
"""
from __future__ import annotations

import json
import hashlib
import uuid
from datetime import timedelta

from core.timeutils import utcnow
from database import insert_returning_id
from modules.aria.policy_access import (
    resolve_create_bu, document_read_ok, reserve_document_number, bu_scope_ids,
)

MAX_BODY_CHARS = 50_000
MAX_TITLE_CHARS = 200


def _draft_expiry_timestamp(now) -> str:
    """PLAN-35 T09 (section 7.5): 'a save refreshes draft expiry'. Computed
    fresh at every touch point (create, save, revision-start, recover)
    rather than left NULL -- the retention job's idx_aria_drafts_expiry
    index only helps if this column holds a real, directly comparable
    timestamp instead of always NULL."""
    from config import settings
    return (now + timedelta(days=settings.ARIA_POLICY_DRAFT_EXPIRY_DAYS)).isoformat()


class PolicyWorkflowError(Exception):
    """Base for errors the route layer translates into the plan's error
    envelope. `code` matches section 8's error-code table."""
    def __init__(self, code: str, message: str, http_status: int = 409):
        self.code = code
        self.message = message
        self.http_status = http_status
        super().__init__(message)


class StaleDraftError(PolicyWorkflowError):
    def __init__(self, message="This draft changed since you loaded it. Reload and retry."):
        super().__init__("STALE_DRAFT", message, 409)


class OpenRevisionExistsError(PolicyWorkflowError):
    def __init__(self, message="A draft or candidate is already open for this document."):
        super().__init__("OPEN_REVISION_EXISTS", message, 409)


class NotFoundError(PolicyWorkflowError):
    def __init__(self, message="Not found."):
        super().__init__("NOT_FOUND", message, 404)


class ForbiddenError(PolicyWorkflowError):
    def __init__(self, message="You do not have access to this draft."):
        super().__init__("ACTION_FORBIDDEN", message, 403)


class InvalidInputError(PolicyWorkflowError):
    def __init__(self, message):
        super().__init__("INVALID_INPUT", message, 422)


class ContentTooLargeError(PolicyWorkflowError):
    def __init__(self, message):
        super().__init__("CONTENT_TOO_LARGE", message, 413)


class InvalidTemplateError(PolicyWorkflowError):
    def __init__(self, message):
        super().__init__("INVALID_TEMPLATE", message, 422)


class PreviewUnavailableError(PolicyWorkflowError):
    def __init__(self, message="The document conversion service is currently unavailable."):
        super().__init__("PREVIEW_UNAVAILABLE", message, 503)


class PreviewTimeoutError(PolicyWorkflowError):
    def __init__(self, message="Conversion timed out. You can retry the build."):
        super().__init__("PREVIEW_TIMEOUT", message, 504)


class StaleBaseError(PolicyWorkflowError):
    def __init__(self, message="This document changed since your draft was based on it. Start a new revision."):
        super().__init__("STALE_BASE", message, 409)


class BuildRequiredError(PolicyWorkflowError):
    def __init__(self, message="Build this draft before confirming it."):
        super().__init__("BUILD_REQUIRED", message, 409)


class AlreadyDecidedError(PolicyWorkflowError):
    def __init__(self, message="This approval has already been decided."):
        super().__init__("ALREADY_DECIDED", message, 409)


class ApproverIneligibleError(PolicyWorkflowError):
    def __init__(self, message="That user is not an eligible approver for this document."):
        super().__init__("APPROVER_INELIGIBLE", message, 403)


class InvalidDecisionError(PolicyWorkflowError):
    def __init__(self, message="Decision must be 'approve' or 'reject'."):
        super().__init__("INVALID_DECISION", message, 422)


def _row_to_dict(row):
    return dict(row) if row else None


def _draft_can_read(actor: dict, draft: dict) -> bool:
    if draft.get("owner_user_id") == actor.get("id"):
        return True
    from core.rbac import has_capability
    return has_capability(actor, "aria.policy.edit_any")


def _draft_can_edit(actor: dict, draft: dict) -> bool:
    return _draft_can_read(actor, draft)  # same rule for this module's scope


def _next_preview_version(current_version: str | None) -> tuple[int, int]:
    """Informational only: what version this draft would become if
    confirmed right now. The actual reservation, race-proofed against every
    other reserved draft/candidate number, happens at confirm time (T06),
    which this module does not yet implement."""
    if not current_version:
        return (1, 0)
    try:
        major_s, minor_s = current_version.split(".", 1)
        return (int(major_s), int(minor_s) + 1)
    except (ValueError, IndexError):
        return (1, 0)


def create_draft_from_generation(
    db,
    actor: dict,
    *,
    control: dict,
    generated_content: str,
    org_name: str,
    doc_type: str,
    framework_label: str,
    integrated_controls: list[dict] | None,
    request_id: str | None,
    target_business_unit_id: int | None,
    org_wide: bool = False,
) -> dict:
    """Persist a successful AI generation as an editable draft, replacing
    the old direct aria_documents INSERT/UPDATE. Never raises on a
    duplicate resubmission of the same request_id -- returns the existing
    draft instead (section 8: "a repeated successful generation request_id
    returns the saved draft").
    """
    if len(generated_content) > MAX_BODY_CHARS:
        raise ContentTooLargeError(
            f"Generated content exceeds the {MAX_BODY_CHARS}-character limit."
        )

    org_id = actor.get("org_id")
    if org_id is None:
        raise InvalidInputError("Your account has no organization; cannot create a draft.")

    # Idempotency: a repeated request_id from this same actor returns the
    # draft it already created, rather than raising or duplicating.
    if request_id:
        existing = db.execute(
            "SELECT * FROM aria_policy_drafts WHERE org_id=%s AND created_by=%s "
            "AND generation_request_id=%s",
            (org_id, actor["id"], request_id),
        ).fetchone()
        if existing:
            return _row_to_dict(existing)

    bu_id, bu_error = resolve_create_bu(actor, target_business_unit_id, org_wide)
    if bu_error:
        raise InvalidInputError(bu_error)

    # Match the exact prior lookup (control_ref + framework) to decide
    # whether this generation targets an existing document as a revision,
    # or is a brand-new policy. An existing legacy (unmanaged) match is
    # still recorded as source_document_id -- adoption itself happens at
    # confirm time (T06), not here.
    existing_doc = db.execute(
        "SELECT id, version, business_unit_id, org_id, policy_workflow_managed "
        "FROM aria_documents WHERE control_ref=%s AND framework=%s",
        (control["ref"], control["fw_name"]),
    ).fetchone()

    source_document_id = None
    reserved_doc_id = None
    base_version_id = None
    if existing_doc:
        existing_doc = dict(existing_doc)
        if not document_read_ok(actor, existing_doc):
            raise ForbiddenError("You do not have access to revise this document.")
        source_document_id = existing_doc["id"]
        version_major, version_minor = _next_preview_version(existing_doc.get("version"))
        base_version_id = existing_doc.get("current_policy_version_id")
    else:
        reserved_doc_id = reserve_document_number(db, is_postgres=_is_postgres())
        version_major, version_minor = 1, 0

    metadata = {
        "title": f"{control['name']} -- {doc_type}",
        "doc_type": doc_type,
        "org_name": org_name,
        "control_id": control["id"],
        "control_ref": control["ref"],
        "primary_framework_id": control.get("framework_id"),
        "framework_label": framework_label,
        "integrated_controls": integrated_controls or [],
        "effective_date": None,
        "review_date": None,
    }

    now_dt = utcnow()
    now = now_dt.isoformat()
    draft_id = str(uuid.uuid4())
    try:
        db.execute(
            "INSERT INTO aria_policy_drafts "
            "(id, org_id, business_unit_id, owner_user_id, created_by, last_edited_by, "
            "source_document_id, base_version_id, reserved_doc_id, "
            "version_major, version_minor, content_kind, body, metadata_json, "
            "author_user_ids_json, state, lock_version, generation_request_id, "
            "created_at, updated_at, expires_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'markdown',%s,%s,%s,'editing',1,%s,%s,%s,%s)",
            (draft_id, org_id, bu_id, actor["id"], actor["id"], actor["id"],
             source_document_id, base_version_id, reserved_doc_id,
             version_major, version_minor, generated_content,
             json.dumps(metadata), json.dumps([actor["id"]]), request_id,
             now, now, _draft_expiry_timestamp(now_dt)),
        )
    except Exception as exc:
        if _is_unique_violation(exc):
            # Concurrent duplicate submission of the same request_id raced
            # us; the other request's row is the winner. Read it back on a
            # fresh transaction rather than continuing on the failed one.
            db.rollback()
            if request_id:
                winner = db.execute(
                    "SELECT * FROM aria_policy_drafts WHERE org_id=%s AND created_by=%s "
                    "AND generation_request_id=%s",
                    (org_id, actor["id"], request_id),
                ).fetchone()
                if winner:
                    return _row_to_dict(winner)
            raise OpenRevisionExistsError() from exc
        raise

    db.commit()
    return get_draft(db, actor, draft_id)


def get_draft(db, actor: dict, draft_id: str) -> dict:
    row = db.execute(
        "SELECT * FROM aria_policy_drafts WHERE id=%s", (draft_id,)
    ).fetchone()
    if not row:
        raise NotFoundError("Draft not found.")
    draft = _row_to_dict(row)
    if not _draft_can_read(actor, draft):
        raise NotFoundError("Draft not found.")  # 404, not 403: don't confirm existence
    return draft


def list_my_drafts(db, actor: dict) -> list[dict]:
    """Metadata only -- no body -- per the API contract."""
    rows = db.execute(
        "SELECT id, org_id, business_unit_id, owner_user_id, source_document_id, "
        "reserved_doc_id, version_major, version_minor, content_kind, state, "
        "lock_version, metadata_json, created_at, updated_at, expires_at "
        "FROM aria_policy_drafts WHERE org_id=%s AND owner_user_id=%s "
        "AND state IN ('editing','ready') ORDER BY updated_at DESC",
        (actor.get("org_id"), actor["id"]),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def save_draft_body(
    db, actor: dict, draft_id: str, *,
    body: str | None = None, title: str | None = None, doc_type: str | None = None,
    effective_date: str | None = None, review_date: str | None = None,
    diagrams: list | None = None,
    expected_lock_version: int,
) -> dict:
    draft = get_draft(db, actor, draft_id)
    if not _draft_can_edit(actor, draft):
        raise ForbiddenError()
    if draft["state"] not in ("editing", "ready"):
        raise PolicyWorkflowError(
            "INVALID_INPUT", f"Cannot edit a draft in state '{draft['state']}'.", 422,
        )
    if draft["content_kind"] != "markdown":
        raise PolicyWorkflowError(
            "INVALID_INPUT", "This file-based candidate must be edited through a new reviewed composition.", 409,
        )
    if body is not None and len(body) > MAX_BODY_CHARS:
        raise ContentTooLargeError(f"Content exceeds the {MAX_BODY_CHARS}-character limit.")
    if title is not None and len(title) > MAX_TITLE_CHARS:
        raise InvalidInputError(f"Title exceeds {MAX_TITLE_CHARS} characters.")

    metadata = json.loads(draft.get("metadata_json") or "{}")
    if title is not None:
        metadata["title"] = title
    if doc_type is not None:
        metadata["doc_type"] = doc_type
    if effective_date is not None:
        metadata["effective_date"] = effective_date
    if review_date is not None:
        metadata["review_date"] = review_date
    if diagrams is not None:
        from modules.aria.policy_composition import _diagram_image, MAX_DIAGRAMS
        from modules.aria.policy_intake import IntakeError
        if not isinstance(diagrams, list) or len(diagrams) > MAX_DIAGRAMS:
            raise InvalidInputError("Add at most four structured diagrams.")
        clean_diagrams = []
        try:
            for spec in diagrams:
                png, clean = _diagram_image(spec)
                clean_diagrams.append({**clean, "image_sha256": hashlib.sha256(png).hexdigest()})
        except IntakeError as exc:
            raise InvalidInputError(exc.message) from exc
        metadata["diagrams"] = clean_diagrams

    diagram_manifest = ({"kind": "structured_policy_diagrams_v1", "diagrams": metadata["diagrams"]}
                        if metadata.get("diagrams") else None)
    serialized_manifest = json.dumps(diagram_manifest, sort_keys=True) if diagram_manifest else None
    manifest_hash = hashlib.sha256(serialized_manifest.encode()).hexdigest() if serialized_manifest else None

    author_ids = set(json.loads(draft.get("author_user_ids_json") or "[]"))
    author_ids.add(actor["id"])

    now_dt = utcnow()
    now = now_dt.isoformat()
    updated = db.execute(
        "UPDATE aria_policy_drafts SET "
        "body=COALESCE(%s, body), metadata_json=%s, author_user_ids_json=%s, "
        "last_edited_by=%s, state='editing', lock_version=lock_version+1, "
        "updated_at=%s, expires_at=%s, "
        # Editing invalidates any prior successful build (section 6.1).
        "build_id=NULL, build_input_sha256=NULL, template_sha256=NULL, "
        "source_path=NULL, branded_path=NULL, preview_path=NULL, "
        "template_snapshot_path=NULL, source_sha256=NULL, branded_sha256=NULL, "
        "preview_sha256=NULL, renderer_manifest_json=%s, renderer_manifest_sha256=%s "
        "WHERE id=%s AND lock_version=%s",
        (body, json.dumps(metadata), json.dumps(sorted(author_ids)),
         actor["id"], now, _draft_expiry_timestamp(now_dt), serialized_manifest, manifest_hash,
         draft_id, expected_lock_version),
    )
    if getattr(updated, "rowcount", 1) == 0:
        raise StaleDraftError()
    db.commit()
    return get_draft(db, actor, draft_id)


def discard_draft(db, actor: dict, draft_id: str, expected_lock_version: int) -> None:
    draft = get_draft(db, actor, draft_id)
    if not _draft_can_edit(actor, draft):
        raise ForbiddenError()
    now = utcnow().isoformat()
    updated = db.execute(
        "UPDATE aria_policy_drafts SET state='discarded', discarded_at=%s, "
        "lock_version=lock_version+1, updated_at=%s "
        "WHERE id=%s AND lock_version=%s AND state IN ('editing','ready')",
        (now, now, draft_id, expected_lock_version),
    )
    if getattr(updated, "rowcount", 1) == 0:
        raise StaleDraftError()
    db.commit()


# ─────────────────────────────────────────────────────────────────────────
# Retention (PLAN-35 T09, section 7.5)
# ─────────────────────────────────────────────────────────────────────────

_DRAFT_PATH_COLUMNS = (
    "uploaded_source_path", "source_path", "branded_path",
    "preview_path", "template_snapshot_path",
)
_VERSION_PATH_COLUMNS = (
    "source_path", "branded_path", "preview_path", "template_snapshot_path",
)


def gather_referenced_storage_paths(db, org_id: int) -> set[str]:
    """Every relative path a live record still points at, for this org --
    the retention job's caller passes this to policy_storage's cleanup
    functions so a directory is never trashed while anything still
    references it. Committed drafts/versions/legacy revisions are never
    age-deleted by this job (section 7.5) simply because nothing here ever
    clears their path columns; this only reads what each table already
    has, matching whichever rows exist right now regardless of state."""
    referenced: set[str] = set()
    draft_cols = ", ".join(_DRAFT_PATH_COLUMNS)
    for row in db.execute(
        f"SELECT {draft_cols} FROM aria_policy_drafts WHERE org_id=%s", (org_id,)
    ).fetchall():
        row = dict(row)
        for col in _DRAFT_PATH_COLUMNS:
            if row.get(col):
                referenced.add(row[col])
    version_cols = ", ".join(_VERSION_PATH_COLUMNS)
    for row in db.execute(
        f"SELECT {version_cols} FROM aria_policy_versions WHERE org_id=%s", (org_id,)
    ).fetchall():
        row = dict(row)
        for col in _VERSION_PATH_COLUMNS:
            if row.get(col):
                referenced.add(row[col])
    return referenced


def expire_stale_drafts(db, org_id: int) -> int:
    """Section 7.5: a draft untouched (no save) since its own expires_at
    (set at create/save time by _draft_expiry_timestamp -- now +
    ARIA_POLICY_DRAFT_EXPIRY_DAYS, refreshed on every save) moves to
    'expired' and its file references are cleared in this same guarded
    update -- the underlying artifact directory itself becomes an orphan
    for policy_storage's separate move-to-trash pass to find later, once
    its own grace period also passes. Body/metadata are kept for recovery
    (recover_draft), never hard-deleted here. Returns the number expired."""
    now_iso = utcnow().isoformat()
    updated = db.execute(
        "UPDATE aria_policy_drafts SET state='expired', updated_at=%s, "
        "build_id=NULL, build_input_sha256=NULL, template_sha256=NULL, "
        "source_path=NULL, branded_path=NULL, preview_path=NULL, "
        "template_snapshot_path=NULL, source_sha256=NULL, branded_sha256=NULL, "
        "preview_sha256=NULL, renderer_manifest_json=NULL, renderer_manifest_sha256=NULL "
        "WHERE org_id=%s AND state IN ('editing','ready') "
        "AND expires_at IS NOT NULL AND expires_at < %s",
        (now_iso, org_id, now_iso),
    )
    count = getattr(updated, "rowcount", 0) or 0
    db.commit()
    return count


def recover_draft(db, actor: dict, draft_id: str) -> dict:
    """Create a fresh editable draft seeded from a discarded/expired one's
    last saved content. The original record is kept as history, never
    reused or un-discarded in place."""
    source = get_draft(db, actor, draft_id)
    if not _draft_can_edit(actor, source):
        raise ForbiddenError()
    if source["state"] not in ("discarded", "expired"):
        raise PolicyWorkflowError(
            "INVALID_INPUT", "Only a discarded or expired draft can be recovered.", 422,
        )

    new_id = str(uuid.uuid4())
    now_dt = utcnow()
    now = now_dt.isoformat()
    db.execute(
        "INSERT INTO aria_policy_drafts "
        "(id, org_id, business_unit_id, owner_user_id, created_by, last_edited_by, "
        "source_document_id, base_version_id, reserved_doc_id, "
        "version_major, version_minor, content_kind, body, metadata_json, "
        "author_user_ids_json, state, lock_version, created_at, updated_at, expires_at) "
        "SELECT %s, org_id, business_unit_id, owner_user_id, created_by, %s, "
        "source_document_id, base_version_id, reserved_doc_id, "
        "version_major, version_minor, content_kind, body, metadata_json, "
        "author_user_ids_json, 'editing', 1, %s, %s, %s "
        "FROM aria_policy_drafts WHERE id=%s",
        (new_id, actor["id"], now, now, _draft_expiry_timestamp(now_dt), draft_id),
    )
    db.commit()
    return get_draft(db, actor, new_id)


def start_revision_draft(db, actor: dict, doc_id: str, copied_from_version_id: int | None = None,
                         *, commit: bool = True) -> dict:
    """Begin a new draft revising an existing document. Relies on
    aria_policy_drafts' partial unique index (org_id, source_document_id)
    WHERE state IN ('editing','ready') -- PLAN-35 T01 -- to make the
    one-open-revision-per-document rule race-proof at the database level,
    not just checked-then-inserted in application code."""
    doc = db.execute(
        "SELECT id, org_id, business_unit_id, version, body, title, doc_type, "
        "current_policy_version_id, policy_workflow_managed, owner_user_id "
        "FROM aria_documents WHERE doc_id=%s", (doc_id,)
    ).fetchone()
    if not doc:
        raise NotFoundError("Document not found.")
    doc = dict(doc)
    if not document_read_ok(actor, doc):
        raise NotFoundError("Document not found.")
    if not _draft_can_edit_document(actor, doc):
        raise ForbiddenError()

    seed_body = doc.get("body") or ""
    if copied_from_version_id is not None:
        version_row = db.execute(
            "SELECT body FROM aria_policy_versions WHERE id=%s AND document_id=%s",
            (copied_from_version_id, doc["id"]),
        ).fetchone()
        if not version_row:
            raise NotFoundError("Source version not found for this document.")
        seed_body = version_row["body"] or ""

    version_major, version_minor = _next_preview_version(doc.get("version"))
    metadata = {
        "title": doc.get("title") or "Policy Document", "doc_type": doc.get("doc_type"),
        "org_name": "", "control_id": None, "control_ref": None,
        "primary_framework_id": None, "framework_label": "",
        "integrated_controls": [], "effective_date": None, "review_date": None,
    }

    draft_id = str(uuid.uuid4())
    now_dt = utcnow()
    now = now_dt.isoformat()
    try:
        db.execute(
            "INSERT INTO aria_policy_drafts "
            "(id, org_id, business_unit_id, owner_user_id, created_by, last_edited_by, "
            "source_document_id, base_version_id, copied_from_version_id, "
            "version_major, version_minor, content_kind, body, metadata_json, "
            "author_user_ids_json, state, lock_version, created_at, updated_at, expires_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'markdown',%s,%s,%s,'editing',1,%s,%s,%s)",
            (draft_id, doc["org_id"], doc["business_unit_id"], actor["id"], actor["id"], actor["id"],
             doc["id"], doc.get("current_policy_version_id"), copied_from_version_id,
             version_major, version_minor, seed_body, json.dumps(metadata),
             json.dumps([actor["id"]]), now, now, _draft_expiry_timestamp(now_dt)),
        )
    except Exception as exc:
        if _is_unique_violation(exc):
            db.rollback()
            raise OpenRevisionExistsError() from exc
        raise

    if commit:
        db.commit()
    return get_draft(db, actor, draft_id)


def _draft_can_edit_document(actor: dict, document: dict) -> bool:
    from core.rbac import has_capability
    if has_capability(actor, "aria.policy.edit_any"):
        return True
    if not has_capability(actor, "aria.policy.edit_own"):
        return False
    owner_id = document.get("owner_user_id")
    return owner_id is not None and int(owner_id) == int(actor["id"])


BUILDER_FORMAT_VERSION = 2  # uploaded DOCX candidates use their exact composed bytes


def _load_scoped_template(db, actor: dict, template_id: int) -> dict:
    row = db.execute(
        "SELECT * FROM aria_doc_templates WHERE id=%s", (template_id,)
    ).fetchone()
    if not row:
        raise NotFoundError("Template not found.")
    tpl = _row_to_dict(row)
    if not tpl.get("is_active", 1):
        raise InvalidTemplateError("This template has been retired. Choose an active template.")
    tpl_org_id = tpl.get("org_id")
    if tpl_org_id is not None:
        if tpl_org_id != actor.get("org_id"):
            raise NotFoundError("Template not found.")
        scope = bu_scope_ids(actor)
        bu_id = tpl.get("business_unit_id")
        if scope is not None and bu_id is not None and int(bu_id) not in scope:
            raise NotFoundError("Template not found.")
    return tpl


def read_template_design(db, actor: dict, template: dict) -> dict:
    """Read the design of a template uploaded before designs were read (D13), so it can be used at once. Blocking:
    callers run on a worker thread. Returns the template row with its design."""
    if template.get("design_state"):
        return template
    from modules.aria import policy_template_service as tpl_svc
    from modules.aria.routes import ARIA_TEMPLATE_DIR
    try:
        read = tpl_svc.extract_stored(ARIA_TEMPLATE_DIR, template)
        template = tpl_svc.save_read_design(db, ARIA_TEMPLATE_DIR, template, actor, *read)
    except tpl_svc.TemplateDesignError as exc:
        raise InvalidTemplateError(exc.message) from None
    db.commit()
    return template


def template_profile(template: dict) -> dict:
    """The template's design profile, revalidated and rehashed; anything else refuses the build."""
    from modules.aria.policy_template_profile import ProfileError, profile_sha256, validate_profile
    if template.get("design_state") != "ready" or not template.get("profile_json"):
        raise InvalidTemplateError("This template's design has not been read. Upload the template again.")
    try:
        profile = validate_profile(json.loads(template["profile_json"]))
    except (ProfileError, ValueError, TypeError):
        raise InvalidTemplateError("This template's design is unreadable. Upload the template again.") from None
    if profile_sha256(profile) != template.get("profile_sha256"):
        raise InvalidTemplateError("This template's design is damaged. Upload the template again.")
    return profile


def _input_fingerprint(draft: dict, template_sha256: str) -> str:
    """Canonical fingerprint of everything that determines a build's output
    (section 7.3 step 1): unchanged inputs make a retry return the existing
    build instead of reconverting."""
    import hashlib
    parts = [
        draft.get("body") or "",
        draft.get("metadata_json") or "",
        draft.get("reserved_doc_id") or "",
        draft.get("content_kind") or "markdown",
        draft.get("uploaded_source_sha256") or "",
        draft.get("renderer_manifest_sha256") or "",
        str(draft.get("version_major")), str(draft.get("version_minor")),
        str(draft.get("org_id")), str(draft.get("business_unit_id")),
        template_sha256,
        str(BUILDER_FORMAT_VERSION),
    ]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def build_draft(db, actor: dict, draft_id: str, template_id: int, expected_lock_version: int) -> dict:
    """Build sequence (section 7.3): generate source DOCX, brand it, convert
    to PDF, hash everything, atomically attach, then reauthorize and attach
    inside a short transaction. Blocking (file I/O, and poll_conversion_result
    sleeps) -- callers in an async context MUST run this via
    asyncio.to_thread(), never call it directly from an async def body.

    Idempotent: if the draft is already 'ready' with a build whose
    fingerprint matches what these exact inputs would produce, returns
    that existing build rather than reconverting (cheap retries).
    """
    from modules.aria import policy_storage as storage
    from modules.aria import policy_preview as preview
    from modules.aria.branding_engine import build_policy_docx

    draft = get_draft(db, actor, draft_id)
    if not _draft_can_edit(actor, draft):
        raise ForbiddenError()
    if draft["state"] not in ("editing", "ready"):
        raise PolicyWorkflowError("INVALID_INPUT", f"Cannot build a draft in state '{draft['state']}'.", 422)
    uploaded = draft.get("content_kind") == "uploaded_docx"
    if not uploaded and not (draft.get("body") or "").strip():
        raise PolicyWorkflowError("INVALID_INPUT", "Cannot build an empty draft.", 422)
    if draft["lock_version"] != expected_lock_version:
        raise StaleDraftError()

    template = None
    profile = None
    if uploaded:
        if template_id is not None:
            raise PolicyWorkflowError("INVALID_INPUT", "Composed DOCX already has its presentation; omit template_id.", 422)
        try:
            uploaded_path = storage.resolve_stored_path(draft.get("uploaded_source_path") or "")
        except storage.PathContainmentError:
            raise PolicyWorkflowError("INVALID_INPUT", "Composed source path is invalid.", 422) from None
        if not uploaded_path.is_relative_to((storage._org_root(draft["org_id"]) / "compositions").resolve()):
            raise PolicyWorkflowError("INVALID_INPUT", "Composed source belongs to another folder or organization.", 422)
        if (not uploaded_path.is_file() or not draft.get("uploaded_source_sha256")
                or storage.sha256_file(uploaded_path) != draft["uploaded_source_sha256"]):
            raise PolicyWorkflowError("INVALID_INPUT", "Composed source changed or is missing.", 409)
        template_sha256 = "no-template"
    else:
        if template_id is None:
            raise InvalidTemplateError("Choose a template to build the document with.")
        template = read_template_design(db, actor, _load_scoped_template(db, actor, template_id))
        # Only the template's design profile is used; the renderer never opens the uploaded file, so none of its
        # sample text can reach the document (plans/2026-11-aria-template-build-ledger.md).
        profile = template_profile(template)
        from modules.aria.policy_design_renderer import RENDERER_VERSION
        template_sha256 = f"profile:{template['profile_sha256']}:renderer:{RENDERER_VERSION}"

    fingerprint = _input_fingerprint(draft, template_sha256)
    if draft["state"] == "ready" and draft.get("build_input_sha256") == fingerprint:
        try:
            existing_source = storage.resolve_stored_path(draft["source_path"])
            existing_branded = storage.resolve_stored_path(draft["branded_path"])
            existing_preview = storage.resolve_stored_path(draft["preview_path"])
            if existing_source.exists() and existing_branded.exists() and existing_preview.exists():
                return draft  # identical inputs, still-valid build: cheap retry
        except (PolicyWorkflowError, storage.PathContainmentError, KeyError, TypeError):
            pass  # fall through and rebuild

    build_id, staging = storage.new_staging_dir(draft["org_id"])

    reserved_doc_id = draft.get("reserved_doc_id")
    if not reserved_doc_id and draft.get("source_document_id"):
        existing_doc = db.execute(
            "SELECT doc_id FROM aria_documents WHERE id=%s", (draft["source_document_id"],)
        ).fetchone()
        reserved_doc_id = existing_doc["doc_id"] if existing_doc else ""
    version_str = f"{draft['version_major']}.{draft['version_minor']}"
    metadata = json.loads(draft.get("metadata_json") or "{}")

    source_path = staging / "source.docx"
    if uploaded:
        import shutil
        shutil.copyfile(uploaded_path, source_path)
    else:
        try:
            source_doc = build_policy_docx(draft["body"], include_preamble=False)
        except Exception as exc:
            raise PolicyWorkflowError("INVALID_INPUT", f"Could not build source document: {exc}", 422) from exc
        source_doc.save(str(source_path))
    storage.validate_docx(source_path)

    branded_path = staging / "branded.docx"
    if uploaded:
        import shutil
        shutil.copyfile(source_path, branded_path)
    else:
        from modules.aria.policy_design_renderer import render_policy, residue_issues
        from modules.aria.policy_template_profile import canonical
        logo_png = None
        if profile.get("logo"):
            from modules.aria import policy_template_service as tpl_svc
            from modules.aria.routes import ARIA_TEMPLATE_DIR
            try:
                logo_png = tpl_svc.load_logo(ARIA_TEMPLATE_DIR, profile["logo"]["sha256"])
            except tpl_svc.TemplateDesignError as exc:
                raise InvalidTemplateError(exc.message) from None
            (staging / "template_logo.png").write_bytes(logo_png)
        try:
            rendered_doc, issues = render_policy(draft["body"], profile, logo_png=logo_png, meta={
                "title": metadata.get("title", ""), "doc_id": reserved_doc_id or "", "version": version_str,
                "framework_label": metadata.get("framework_label", ""), "doc_type": metadata.get("doc_type", ""),
                "org_name": metadata.get("org_name", ""), "effective_date": metadata.get("effective_date"),
                "review_date": metadata.get("review_date"),
            })
        except Exception as exc:
            raise PolicyWorkflowError("INVALID_INPUT", "The document could not be laid out with this template.", 422) from exc
        known = [r["name"] for r in db.execute("SELECT name FROM frameworks").fetchall()]
        issues += residue_issues(
            rendered_doc, body_text=draft["body"] or "",
            chosen_text=" ".join(str(metadata.get(k) or "") for k in ("framework_label", "title", "org_name", "doc_type")),
            known_labels=known)
        blocking = [i for i in issues if i.get("blocking")]
        if blocking:
            names = ", ".join(i.get("field") or i.get("label") or i["code"] for i in blocking)
            raise PolicyWorkflowError("INVALID_INPUT", f"The document cannot be built yet: {names}.", 422)
        rendered_doc.save(str(branded_path))
        # The exact approved profile travels with the build, so a later change to the template cannot change what
        # this build was made from.
        (staging / "template_profile.json").write_text(canonical(profile), encoding="ascii")
        if metadata.get("diagrams"):
            # Diagrams are added to both output packages after rendering, so the PDF and committed DOCX carry the
            # exact images the reviewer sees.
            import io
            from docx import Document
            from docx.shared import Inches, Pt
            from modules.aria.policy_composition import _diagram_image

            rendered = []
            for spec in metadata["diagrams"]:
                png, clean = _diagram_image(spec)
                if hashlib.sha256(png).hexdigest() != spec.get("image_sha256"):
                    raise PolicyWorkflowError("INVALID_INPUT", "A diagram renderer changed; review and save the diagram again.", 409)
                rendered.append((png, clean))
            for document_path in (source_path, branded_path):
                document = Document(document_path)
                for png, clean in rendered:
                    paragraph = document.add_paragraph()
                    image = paragraph.add_run().add_picture(io.BytesIO(png), width=Inches(6.2))
                    image._inline.docPr.set("descr", clean["alt_text"])
                    caption = document.add_paragraph(clean["caption"])
                    for run in caption.runs:
                        run.font.size = Pt(9)
                document.save(document_path)
            storage.validate_docx(source_path)
    storage.validate_docx(branded_path)

    job_id = preview.submit_conversion_job(branded_path.read_bytes())
    try:
        pdf_bytes = preview.poll_conversion_result(job_id)
    except preview.ConversionTimeoutError as exc:
        raise PreviewTimeoutError(str(exc))
    except preview.ConversionFailedError as exc:
        raise PreviewUnavailableError(exc.message)
    finally:
        preview.cleanup_job(job_id)

    preview_path = staging / "preview.pdf"
    preview_path.write_bytes(pdf_bytes)

    source_sha256 = storage.sha256_file(source_path)
    branded_sha256 = storage.sha256_file(branded_path)
    preview_sha256 = storage.sha256_file(preview_path)

    artifacts = storage.attach_build(draft["org_id"], build_id)
    source_rel = storage.relative_path(artifacts / "source.docx")
    branded_rel = storage.relative_path(artifacts / "branded.docx")
    preview_rel = storage.relative_path(artifacts / "preview.pdf")
    snapshot_rel = None if uploaded else storage.relative_path(artifacts / "template_profile.json")

    now = utcnow().isoformat()
    updated = db.execute(
        "UPDATE aria_policy_drafts SET state='ready', lock_version=lock_version+1, "
        "template_id=%s, build_id=%s, build_input_sha256=%s, template_sha256=%s, "
        "source_path=%s, branded_path=%s, preview_path=%s, template_snapshot_path=%s, "
        "source_sha256=%s, branded_sha256=%s, preview_sha256=%s, updated_at=%s "
        "WHERE id=%s AND lock_version=%s",
        (template_id, build_id, fingerprint, template_sha256,
         source_rel, branded_rel, preview_rel, snapshot_rel,
         source_sha256, branded_sha256, preview_sha256, now,
         draft_id, expected_lock_version),
    )
    if getattr(updated, "rowcount", 1) == 0:
        # Someone edited/discarded concurrently: leave the orphaned
        # artifacts for the cleanup job rather than attach them to a draft
        # state that no longer matches what we authorized against.
        raise StaleDraftError()
    db.commit()
    return get_draft(db, actor, draft_id)


_VERSION_PUBLIC_FIELDS = (
    "id", "document_id", "draft_id", "base_version_id", "version_major",
    "version_minor", "version", "state", "origin", "template_id",
    "created_by", "created_at", "approved_by", "approved_at", "lock_version",
)


def _version_to_public_dict(row: dict) -> dict:
    """Strips filesystem paths and the raw body from a version row for API
    responses (section 8: 'no file paths or bodies by default'). Hashes are
    kept -- they're integrity/audit identifiers, not paths, and section 11
    explicitly wants them visible in a details panel."""
    hash_fields = ("input_sha256", "source_sha256", "branded_sha256",
                   "preview_sha256", "template_sha256", "renderer_manifest_sha256")
    out = {k: row.get(k) for k in _VERSION_PUBLIC_FIELDS}
    out.update({k: row.get(k) for k in hash_fields})
    return out


def confirm_draft(db, actor: dict, draft_id: str, build_id: str, expected_lock_version: int) -> dict:
    """Section 9.1. One commit boundary; no files are regenerated or
    renamed here -- what was previewed (the exact build_id's artifacts) is
    exactly what becomes the immutable version. No Vault/GRID publish
    happens here (that is T07/T09's job, triggered by approval)."""
    draft = get_draft(db, actor, draft_id)
    if not _draft_can_edit(actor, draft):
        raise ForbiddenError()

    # Retry of an already-committed draft: reauthorize (done above) and
    # return the original result. Do not demand the stale pre-confirm
    # token just to hand back what already exists (section 9.1 item 8).
    if draft["state"] == "committed":
        version = db.execute(
            "SELECT * FROM aria_policy_versions WHERE id=%s", (draft["committed_version_id"],)
        ).fetchone()
        if not version:
            raise PolicyWorkflowError("INVALID_INPUT", "Committed draft has no matching version record.", 500)
        version = dict(version)
        doc = db.execute("SELECT doc_id FROM aria_documents WHERE id=%s", (version["document_id"],)).fetchone()
        return {
            "document_id": version["document_id"], "doc_id": doc["doc_id"] if doc else None,
            "version_id": version["id"], "version": version["version"],
        }

    if draft["state"] != "ready":
        raise BuildRequiredError()
    if draft.get("build_id") != build_id:
        raise PolicyWorkflowError(
            "STALE_DRAFT", "That build is no longer current for this draft; rebuild first.", 409,
        )
    if draft["lock_version"] != expected_lock_version:
        raise StaleDraftError()

    # Re-hash every attached file: proves what is about to be committed is
    # byte-identical to what the build recorded, not silently tampered with
    # or replaced on disk since the build completed.
    from modules.aria import policy_storage as storage
    for path_field, hash_field in (
        ("source_path", "source_sha256"), ("branded_path", "branded_sha256"),
        ("preview_path", "preview_sha256"),
    ):
        rel = draft.get(path_field)
        expected_hash = draft.get(hash_field)
        if not rel or not expected_hash:
            raise BuildRequiredError()
        try:
            actual_path = storage.resolve_stored_path(rel)
        except storage.PathContainmentError:
            raise PolicyWorkflowError("INVALID_INPUT", f"Recorded {path_field} is invalid.", 500)
        if not actual_path.exists() or storage.sha256_file(actual_path) != expected_hash:
            raise PolicyWorkflowError(
                "INVALID_INPUT", f"{path_field} has changed or is missing since the build completed.", 409,
            )

    metadata = draft.get("metadata_json") or "{}"
    identity = json.dumps({
        "created_by_id": actor["id"], "created_by_name": actor.get("full_name", ""),
    })
    version_str = f"{draft['version_major']}.{draft['version_minor']}"
    now = utcnow().isoformat()

    if draft.get("source_document_id") is None:
        # New policy: create the document under its reserved number.
        doc_id_str = draft.get("reserved_doc_id")
        if not doc_id_str:
            raise PolicyWorkflowError("INVALID_INPUT", "Draft has no reserved document number.", 500)
        new_doc_pk = insert_returning_id(
            db,
            "INSERT INTO aria_documents "
            "(doc_id, framework, control_ref, title, doc_type, version, status, body, "
            "org_id, business_unit_id, owner_user_id, policy_workflow_managed, "
            "created_at, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,'Draft',%s,%s,%s,%s,1,%s,%s)",
            (doc_id_str, json.loads(metadata).get("framework_label", ""),
             json.loads(metadata).get("control_ref", ""),
             json.loads(metadata).get("title", doc_id_str),
             json.loads(metadata).get("doc_type", "Policy"), version_str, draft["body"],
             draft["org_id"], draft["business_unit_id"], actor["id"], now, now),
        )
        document_id = new_doc_pk
        promote_to_current = True
    else:
        document_id = draft["source_document_id"]
        lock_sql = "SELECT * FROM aria_documents WHERE id=%s"
        if _is_postgres():
            lock_sql += " FOR UPDATE"
        doc = db.execute(lock_sql, (document_id,)).fetchone()
        if not doc:
            raise NotFoundError("Document not found.")
        doc = dict(doc)
        if doc.get("current_policy_version_id") != draft.get("base_version_id"):
            raise StaleBaseError()
        existing_candidate = db.execute(
            "SELECT id FROM aria_policy_versions WHERE document_id=%s AND state IN ('draft','pending') "
            "AND id != COALESCE(%s, -1)",
            (document_id, draft.get("committed_version_id")),
        ).fetchone()
        if existing_candidate:
            raise OpenRevisionExistsError("Another candidate version already exists for this document.")
        promote_to_current = doc.get("current_policy_version_id") is None
        doc_id_str = doc["doc_id"]

    version_pk = insert_returning_id(
        db,
        "INSERT INTO aria_policy_versions "
        "(org_id, business_unit_id, document_id, draft_id, base_version_id, "
        "version_major, version_minor, version, state, origin, body, metadata_json, "
        "identity_json, author_user_ids_json, input_sha256, source_sha256, branded_sha256, "
        "preview_sha256, template_sha256, build_id, source_path, branded_path, preview_path, template_snapshot_path, "
        "template_id, renderer_manifest_json, renderer_manifest_sha256, created_by, created_at, lock_version) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'draft','authored',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1)",
        (draft["org_id"], draft["business_unit_id"], document_id, draft["id"], draft.get("base_version_id"),
         draft["version_major"], draft["version_minor"], version_str, draft["body"], metadata,
         identity, draft.get("author_user_ids_json"), draft.get("input_sha256"),
         draft.get("source_sha256"), draft.get("branded_sha256"), draft.get("preview_sha256"),
         draft.get("template_sha256"), draft.get("build_id"), draft.get("source_path"),
         draft.get("branded_path"), draft.get("preview_path"), draft.get("template_snapshot_path"),
         draft.get("template_id"),
         draft.get("renderer_manifest_json"), draft.get("renderer_manifest_sha256"),
         actor["id"], now),
    )

    if promote_to_current:
        db.execute(
            "UPDATE aria_documents SET current_policy_version_id=%s, version=%s, "
            "body=%s, status='Draft', updated_at=%s WHERE id=%s",
            (version_pk, version_str, draft["body"], now, document_id),
        )
    else:
        db.execute("UPDATE aria_documents SET updated_at=%s WHERE id=%s", (now, document_id))

    db.execute(
        "UPDATE aria_policy_drafts SET state='committed', committed_version_id=%s, "
        "lock_version=lock_version+1, updated_at=%s WHERE id=%s AND lock_version=%s",
        (version_pk, now, draft_id, expected_lock_version),
    )

    # Deliberately NOT core.middleware.log_audit(): it opens its own
    # connection and commits immediately, which would let an audit row
    # exist for a confirmation whose main transaction later failed to
    # commit. Section 9.1 item 7 requires the audit row on the SAME
    # connection, committed once together with everything else above.
    db.execute(
        "INSERT INTO audit_log (user_id, username, module, action, entity_type, "
        "entity_id, details, org_id) VALUES (%s,%s,'aria','confirm','document',%s,%s,%s)",
        (actor["id"], actor.get("username", ""), document_id,
         f"Confirmed policy version {version_str} for {doc_id_str}", draft["org_id"]),
    )

    db.commit()
    return {"document_id": document_id, "doc_id": doc_id_str, "version_id": version_pk, "version": version_str}


def get_version(db, actor: dict, version_id: int) -> dict:
    row = db.execute("SELECT * FROM aria_policy_versions WHERE id=%s", (version_id,)).fetchone()
    if not row:
        raise NotFoundError("Version not found.")
    version = _row_to_dict(row)
    doc = db.execute(
        "SELECT org_id, business_unit_id, policy_workflow_managed FROM aria_documents WHERE id=%s",
        (version["document_id"],),
    ).fetchone()
    if not doc or not document_read_ok(actor, dict(doc)):
        raise NotFoundError("Version not found.")
    return version


def list_document_versions(db, actor: dict, doc_id: str) -> list[dict]:
    doc = db.execute(
        "SELECT id, org_id, business_unit_id, policy_workflow_managed FROM aria_documents WHERE doc_id=%s",
        (doc_id,),
    ).fetchone()
    if not doc or not document_read_ok(actor, dict(doc)):
        raise NotFoundError("Document not found.")
    rows = db.execute(
        "SELECT * FROM aria_policy_versions WHERE document_id=%s ORDER BY created_at DESC",
        (doc["id"],),
    ).fetchall()
    return [_version_to_public_dict(_row_to_dict(r)) for r in rows]


def get_document_workbench_state(db, actor: dict, doc_id: str) -> dict:
    """PLAN-36 P03: one federated read view of a document's whole lifecycle
    (current published version, open working draft, candidate awaiting/mid
    decision plus its approval, and history) for the policy workbench
    screen. Pure aggregation over the existing tables/functions above --
    no new table, no new workflow state, no new lifecycle rule (task_plan.md
    P03 discovery gate: "do not create a second policy workflow, draft
    table, version table, or publication queue"). Every `can_*` flag here
    is a UI hint only, computed with the exact same helper the real mutating
    endpoint itself uses (_draft_can_edit_document, can_decide) -- if a hint
    is ever stale, the mutating call still enforces the real rule server-side."""
    from modules.aria.policy_access import can_decide
    from core.rbac import has_capability

    doc_row = db.execute("SELECT * FROM aria_documents WHERE doc_id=%s", (doc_id,)).fetchone()
    if not doc_row:
        raise NotFoundError("Document not found.")
    doc = dict(doc_row)
    if not document_read_ok(actor, doc):
        raise NotFoundError("Document not found.")

    current_version = None
    if doc.get("current_policy_version_id"):
        row = db.execute(
            "SELECT * FROM aria_policy_versions WHERE id=%s", (doc["current_policy_version_id"],)
        ).fetchone()
        if row:
            current_version = _version_to_public_dict(_row_to_dict(row))

    # At most one open draft per document (I09) -- may belong to someone
    # else; only surfaced (and only ever editable) if this actor can.
    draft = None
    draft_row = db.execute(
        "SELECT * FROM aria_policy_drafts WHERE source_document_id=%s "
        "AND state IN ('editing','ready') ORDER BY updated_at DESC LIMIT 1",
        (doc["id"],),
    ).fetchone()
    if draft_row:
        draft_dict = _row_to_dict(draft_row)
        if _draft_can_read(actor, draft_dict):
            draft = draft_dict
            draft["can_edit"] = _draft_can_edit(actor, draft_dict)

    # At most one open candidate per document (I09): confirmed but not yet
    # submitted ('draft'/'withdrawn'), or submitted and awaiting decision
    # ('pending'). Excludes current_policy_version_id: a brand-new
    # document's first-ever version is promoted to "current" immediately at
    # confirm time, *before* it has been submitted for approval (see
    # confirm_draft's promote_to_current), so it is never also its own
    # separate "candidate" row -- that first version's own submittable
    # state is surfaced below via `submittable_version` instead.
    candidate = None
    candidate_row = db.execute(
        "SELECT * FROM aria_policy_versions WHERE document_id=%s AND state IN ('draft','pending','withdrawn') "
        "AND id != COALESCE(%s, -1) ORDER BY created_at DESC LIMIT 1",
        (doc["id"], doc.get("current_policy_version_id")),
    ).fetchone()
    if candidate_row:
        candidate = _version_to_public_dict(_row_to_dict(candidate_row))

    # The document's one open approval, if any (I09: at most one pending
    # approval at a time). Looked up by document_id, independent of which
    # version slot it targets -- a brand-new document's first approval
    # cycle is attached to current_version (there is no separate candidate
    # row yet in that case; see the comment above), while a revision's
    # approval is attached to candidate. openEditModal's own check only
    # ever looked at current_policy_version_id's state, so it never had a
    # decide/withdraw UI for a revision's candidate approval at all.
    # Visibility matches get_approval's own rule exactly (approver,
    # requester, or edit_any) rather than the broader document-read check,
    # so this endpoint never shows more than the dedicated one does.
    active_approval = None
    approval_row = db.execute(
        "SELECT * FROM aria_document_approvals WHERE document_id=%s AND status='pending' "
        "ORDER BY requested_at DESC LIMIT 1",
        (doc["id"],),
    ).fetchone()
    if approval_row:
        approval = dict(approval_row)
        is_requester = approval["requested_by"] == actor["id"]
        if (approval["approver_id"] == actor["id"] or is_requester
                or has_capability(actor, "aria.policy.edit_any")):
            active_approval = _approval_to_public_dict(approval)
            active_approval["can_decide"] = can_decide(actor, approval)
            active_approval["can_withdraw"] = is_requester

    history = [
        _version_to_public_dict(_row_to_dict(r))
        for r in db.execute(
            "SELECT * FROM aria_policy_versions WHERE document_id=%s ORDER BY created_at DESC",
            (doc["id"],),
        ).fetchall()
    ]

    # Whichever of current_version/candidate is actually awaiting
    # submission (there is at most one, by I09): the same
    # 'draft'/'withdrawn' check openEditModal already uses for a brand-new
    # document's current version, extended to also catch a revision's
    # separate candidate row -- documents.html's modal only ever checked
    # current_policy_version_id, so a revision candidate had no submit
    # trigger anywhere in the UI before this.
    submittable_version = None
    for v in (current_version, candidate):
        if v and v["state"] in ("draft", "withdrawn"):
            submittable_version = dict(v)
            submittable_version["can_submit"] = _draft_can_edit_document(actor, doc)
            break

    return {
        "document": {
            "id": doc["id"], "doc_id": doc["doc_id"], "title": doc.get("title"),
            "doc_type": doc.get("doc_type"), "framework": doc.get("framework"),
            "control_ref": doc.get("control_ref"), "status": doc.get("status"),
            "owner_user_id": doc.get("owner_user_id"),
            # renderVersionHistory (aria_policy_workflow.js) needs this exact
            # field on the `doc` object it's handed to mark the current row.
            "current_policy_version_id": doc.get("current_policy_version_id"),
        },
        "current_version": current_version,
        "draft": draft,
        "candidate": candidate,
        "active_approval": active_approval,
        "submittable_version": submittable_version,
        "history": history,
        # Matches start_revision_draft's *actual* precondition exactly: the
        # DB-level partial unique index blocks a second open row in
        # aria_policy_drafts, not a pending candidate version (confirm_draft
        # is what blocks on an existing candidate, at confirm time) -- a
        # stricter hint here would wrongly hide an action the real endpoint
        # would still allow.
        "can_start_revision": draft is None and _draft_can_edit_document(actor, doc),
    }


def get_version_file_path(db, actor: dict, version_id: int, kind: str):
    """kind is 'preview' or 'branded'. Returns a resolved, contained
    filesystem Path -- never a raw stored string -- or raises NotFoundError/
    PolicyWorkflowError. This is the only function version download/preview
    routes should call; it is what keeps 'no filesystem paths' true at the
    API layer while still letting the route serve the actual file."""
    version = get_version(db, actor, version_id)
    field = "preview_path" if kind == "preview" else "branded_path"
    rel = version.get(field)
    if not rel:
        raise NotFoundError("No file recorded for this version.")
    from modules.aria import policy_storage as storage
    try:
        path = storage.resolve_stored_path(rel)
    except storage.PathContainmentError:
        raise PolicyWorkflowError("PREVIEW_UNAVAILABLE", "Stored file reference is invalid.", 503)
    if not path.exists():
        raise PolicyWorkflowError("PREVIEW_UNAVAILABLE", "File is missing.", 503)
    return path


def _exclusion_set_for_version(version: dict, document: dict) -> set[int]:
    """Owner, all content contributors, and (by convention: caller adds the
    requester separately, since that's only known at submission time, not
    from the version/document rows alone) -- section 5.2's approver
    eligibility exclusion list, applied to super admins too."""
    ids = set()
    owner_id = document.get("owner_user_id")
    if owner_id is not None:
        ids.add(int(owner_id))
    for uid in json.loads(version.get("author_user_ids_json") or "[]"):
        ids.add(int(uid))
    return ids


def list_eligible_approvers_for_version(db, actor: dict, version_id: int) -> list[dict]:
    from modules.aria.policy_access import eligible_approvers
    version = get_version(db, actor, version_id)
    doc = db.execute("SELECT * FROM aria_documents WHERE id=%s", (version["document_id"],)).fetchone()
    if not doc:
        raise NotFoundError("Document not found.")
    doc = dict(doc)
    exclude = _exclusion_set_for_version(version, doc)
    candidates = eligible_approvers(db, doc, exclude)
    return [{"id": c["id"], "username": c["username"], "full_name": c["full_name"]} for c in candidates]


def submit_for_approval(
    db, actor: dict, version_id: int, approver_id: int,
    request_note: str, request_id: str, expected_lock_version: int,
) -> dict:
    """Section 9.2. request_id makes a resubmission with the identical
    payload idempotent; a different payload under the same request_id is a
    client bug, not a race, and is refused."""
    from modules.aria.policy_access import eligible_approvers

    version = get_version(db, actor, version_id)
    doc_row = db.execute("SELECT * FROM aria_documents WHERE id=%s", (version["document_id"],)).fetchone()
    if not doc_row:
        raise NotFoundError("Document not found.")
    doc = dict(doc_row)
    if not _draft_can_edit_document(actor, doc):
        raise ForbiddenError()

    org_id = version["org_id"]
    existing = db.execute(
        "SELECT * FROM aria_document_approvals WHERE org_id=%s AND requested_by=%s AND request_id=%s",
        (org_id, actor["id"], request_id),
    ).fetchone()
    if existing:
        existing = dict(existing)
        if existing["policy_version_id"] != version_id or existing["approver_id"] != approver_id:
            raise PolicyWorkflowError(
                "INVALID_INPUT", "This request_id was already used for a different submission.", 409,
            )
        return _approval_to_public_dict(existing)

    if version["lock_version"] != expected_lock_version:
        raise StaleDraftError()
    if version["state"] == "pending":
        raise OpenRevisionExistsError("This version already has a pending submission.")
    if version["state"] == "withdrawn":
        # Section 6.2: "withdrawn -> Resubmit unchanged -> pending... only
        # if still current candidate and base matches". Two legitimate
        # shapes: a brand-new policy's first version IS current (points at
        # its own id, base_version_id is None since nothing preceded it);
        # a revision candidate is valid only while the document's current
        # pointer still equals what THIS version was based on. Anything
        # else means something else was approved/promoted since.
        current_ptr = doc.get("current_policy_version_id")
        still_valid = current_ptr == version["id"] or current_ptr == version.get("base_version_id")
        if not still_valid:
            raise StaleBaseError()
    elif version["state"] != "draft":
        raise PolicyWorkflowError(
            "INVALID_INPUT", f"Cannot submit a version in state '{version['state']}'.", 422,
        )
    open_pending = db.execute(
        "SELECT id FROM aria_document_approvals WHERE document_id=%s AND status='pending'",
        (doc["id"],),
    ).fetchone()
    if open_pending:
        raise OpenRevisionExistsError("A submission is already pending for this document.")

    exclude = _exclusion_set_for_version(version, doc)
    exclude.add(actor["id"])  # the requester cannot approve their own submission
    eligible_ids = {c["id"] for c in eligible_approvers(db, doc, exclude)}
    if approver_id not in eligible_ids:
        raise ApproverIneligibleError()

    round_number = (db.execute(
        "SELECT COALESCE(MAX(round_number), 0) FROM aria_document_approvals WHERE policy_version_id=%s",
        (version_id,),
    ).fetchone()[0] or 0) + 1

    now = utcnow().isoformat()
    approval_pk = insert_returning_id(
        db,
        "INSERT INTO aria_document_approvals "
        "(org_id, business_unit_id, document_id, policy_version_id, round_number, "
        "approver_id, requested_by, approver_identity_json, requester_identity_json, "
        "status, submitted_version, submitted_input_sha256, submitted_branded_sha256, "
        "submitted_preview_sha256, request_note, requested_at, request_id, lock_version) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s,%s,%s,%s,%s,%s,%s,1)",
        (org_id, doc.get("business_unit_id"), doc["id"], version_id, round_number,
         approver_id, actor["id"], json.dumps({"id": approver_id}),
         json.dumps({"id": actor["id"], "name": actor.get("full_name", "")}),
         version["version"], version.get("input_sha256"), version.get("branded_sha256"),
         version.get("preview_sha256"), request_note or "", now, request_id),
    )

    db.execute("UPDATE aria_policy_versions SET state='pending', lock_version=lock_version+1 WHERE id=%s", (version_id,))
    was_ever_approved = db.execute(
        "SELECT id FROM aria_policy_versions WHERE document_id=%s AND state='approved'", (doc["id"],)
    ).fetchone()
    if not was_ever_approved:
        db.execute("UPDATE aria_documents SET status='Under Review', updated_at=%s WHERE id=%s", (now, doc["id"]))

    db.execute(
        "INSERT INTO notifications (user_id, module, title, message, link) VALUES (%s,'aria',%s,%s,%s)",
        (approver_id, "Policy approval requested",
         f"{actor.get('full_name', 'Someone')} submitted {doc['doc_id']} v{version['version']} for your approval.",
         f"/aria/documents?open={doc['doc_id']}"),
    )
    db.execute(
        "INSERT INTO audit_log (user_id, username, module, action, entity_type, entity_id, details, org_id) "
        "VALUES (%s,%s,'aria','submit','document',%s,%s,%s)",
        (actor["id"], actor.get("username", ""), doc["id"],
         f"Submitted {doc['doc_id']} v{version['version']} for approval", org_id),
    )
    db.commit()
    return get_approval(db, actor, approval_pk)


def get_approval(db, actor: dict, approval_id: int) -> dict:
    row = db.execute("SELECT * FROM aria_document_approvals WHERE id=%s", (approval_id,)).fetchone()
    if not row:
        raise NotFoundError("Approval not found.")
    approval = dict(row)
    doc = db.execute(
        "SELECT org_id, business_unit_id, policy_workflow_managed FROM aria_documents WHERE id=%s",
        (approval["document_id"],),
    ).fetchone()
    if not doc or not document_read_ok(actor, dict(doc)):
        raise NotFoundError("Approval not found.")
    is_approver = approval["approver_id"] == actor["id"]
    is_requester = approval["requested_by"] == actor["id"]
    from core.rbac import has_capability
    if not (is_approver or is_requester or has_capability(actor, "aria.policy.edit_any")):
        raise ForbiddenError()
    return _approval_to_public_dict(approval)


def _approval_to_public_dict(approval: dict) -> dict:
    fields = ("id", "document_id", "policy_version_id", "round_number", "approver_id",
              "requested_by", "status", "submitted_version", "request_note", "requested_at",
              "decision_by", "decided_at", "comments", "lock_version")
    return {k: approval.get(k) for k in fields}


def list_pending_approvals_for(db, actor: dict) -> list[dict]:
    rows = db.execute(
        "SELECT a.* FROM aria_document_approvals a "
        "JOIN aria_documents d ON d.id = a.document_id "
        "WHERE a.approver_id=%s AND a.status='pending' AND d.org_id=%s "
        "ORDER BY a.requested_at",
        (actor["id"], actor.get("org_id")),
    ).fetchall()
    # Re-verify scope per row (a BU/role change can retroactively remove
    # visibility even though the row still names this user as approver).
    out = []
    for row in rows:
        approval = dict(row)
        doc = db.execute(
            "SELECT org_id, business_unit_id, policy_workflow_managed FROM aria_documents WHERE id=%s",
            (approval["document_id"],),
        ).fetchone()
        if doc and document_read_ok(actor, dict(doc)):
            out.append(_approval_to_public_dict(approval))
    return out


def decide_approval(db, actor: dict, approval_id: int, decision: str, comments: str, expected_lock_version: int) -> dict:
    """Section 9.3. Lock order: document, version, approval. The first
    committed decision on a given approval wins; a later request against
    the same (by-then-decided) row is refused, never silently ignored."""
    if decision not in ("approve", "reject"):
        raise InvalidDecisionError()
    if decision == "reject" and not (comments or "").strip():
        raise InvalidDecisionError("A comment is required to reject.")

    approval_row = db.execute("SELECT * FROM aria_document_approvals WHERE id=%s", (approval_id,)).fetchone()
    if not approval_row:
        raise NotFoundError("Approval not found.")
    approval = dict(approval_row)
    document_id = approval["document_id"]

    lock_suffix = " FOR UPDATE" if _is_postgres() else ""
    doc = db.execute(f"SELECT * FROM aria_documents WHERE id=%s{lock_suffix}", (document_id,)).fetchone()
    if not doc:
        raise NotFoundError("Document not found.")
    doc = dict(doc)
    version = db.execute(
        f"SELECT * FROM aria_policy_versions WHERE id=%s{lock_suffix}", (approval["policy_version_id"],)
    ).fetchone()
    if not version:
        raise NotFoundError("Version not found.")
    version = dict(version)
    approval = dict(db.execute(f"SELECT * FROM aria_document_approvals WHERE id=%s{lock_suffix}", (approval_id,)).fetchone())

    if not document_read_ok(actor, doc):
        raise NotFoundError("Approval not found.")
    if approval["status"] != "pending":
        raise AlreadyDecidedError()
    if approval["lock_version"] != expected_lock_version:
        raise StaleDraftError()

    from modules.aria.policy_access import can_decide, eligible_approvers
    if not can_decide(actor, approval):
        raise ForbiddenError()
    # Full re-check, not just "are you the named approver": role, activation,
    # BU, and separation of duties can all have changed since submission.
    exclude = _exclusion_set_for_version(version, doc)
    exclude.add(approval["requested_by"])
    still_eligible = any(c["id"] == actor["id"] for c in eligible_approvers(db, doc, exclude))
    if not still_eligible:
        raise ApproverIneligibleError(
            "You are no longer an eligible approver for this document (role, activation, "
            "or business unit may have changed since submission)."
        )

    # Hash integrity: the file this approver is looking at must be exactly
    # what was submitted, not something rebuilt since. A mismatch is an
    # integrity incident, not an ordinary validation error -- log it and
    # leave the submission pending for a human to investigate/recover,
    # never silently decide against tampered evidence.
    for submitted_field, version_field in (
        ("submitted_branded_sha256", "branded_sha256"), ("submitted_preview_sha256", "preview_sha256"),
    ):
        if approval.get(submitted_field) != version.get(version_field):
            db.execute(
                "INSERT INTO audit_log (user_id, username, module, action, entity_type, entity_id, details, org_id) "
                "VALUES (%s,%s,'aria','integrity_incident','approval',%s,%s,%s)",
                (actor["id"], actor.get("username", ""), approval_id,
                 f"Hash mismatch on {version_field} at decision time for approval {approval_id}",
                 doc.get("org_id")),
            )
            db.commit()
            raise PolicyWorkflowError(
                "INVALID_INPUT",
                "The submitted artifact no longer matches its recorded hash. "
                "This has been logged; the submission remains pending for review.",
                409,
            )

    now = utcnow().isoformat()
    decision_status = "approved" if decision == "approve" else "rejected"
    updated = db.execute(
        "UPDATE aria_document_approvals SET status=%s, decision_by=%s, "
        "decision_identity_json=%s, decided_at=%s, comments=%s, lock_version=lock_version+1 "
        "WHERE id=%s AND status='pending' AND lock_version=%s",
        (decision_status, actor["id"], json.dumps({"id": actor["id"], "name": actor.get("full_name", "")}),
         now, comments or "", approval_id, expected_lock_version),
    )
    if getattr(updated, "rowcount", 1) == 0:
        raise AlreadyDecidedError()  # someone else's decision won the race

    if decision == "approve":
        db.execute(
            "UPDATE aria_policy_versions SET state='approved', approved_by=%s, approved_at=%s WHERE id=%s",
            (actor["id"], now, version["id"]),
        )
        db.execute(
            "UPDATE aria_documents SET current_policy_version_id=%s, version=%s, body=%s, "
            "status='Approved', reviewed_by=%s, reviewed_at=%s, updated_at=%s WHERE id=%s",
            (version["id"], version["version"], version["body"], actor["id"], now, now, doc["id"]),
        )
        # The records connected to this policy are told that a new version is in force; each owner decides whether it matters.
        from modules.governance import change_signals
        change_signals.publish(
            db, source=("aria", "document", doc["id"]), kind="policy_approved",
            before={"version": doc.get("version"), "status": doc.get("status")},
            after={"version": version["version"], "status": "Approved"},
            fields={"version": "Version", "status": "Status"}, actor_id=actor["id"], org_id=doc.get("org_id"))
        publication_key = f"org{doc['org_id']}-version{version['id']}"
        db.execute(
            "INSERT INTO aria_policy_publication_jobs "
            "(org_id, business_unit_id, policy_version_id, document_id, publication_key, state) "
            "VALUES (%s,%s,%s,%s,%s,'pending')",
            (doc["org_id"], doc.get("business_unit_id"), version["id"], doc["id"], publication_key),
        )
    else:
        db.execute("UPDATE aria_policy_versions SET state='rejected' WHERE id=%s", (version["id"],))
        ever_approved = db.execute(
            "SELECT id FROM aria_policy_versions WHERE document_id=%s AND state='approved'", (doc["id"],)
        ).fetchone()
        if not ever_approved:
            # This was the document's first-ever version and it was just
            # rejected: nothing has ever been approved, so there is no
            # projection to preserve. Section 6.3's "reject before first
            # approval: document status = Draft".
            db.execute("UPDATE aria_documents SET status='Draft', updated_at=%s WHERE id=%s", (now, doc["id"]))
        # else: an approved version already exists and stays current
        # untouched (section 6.3: "rejection/withdrawal leaves 1.0 current").

    db.execute(
        "INSERT INTO notifications (user_id, module, title, message, link) VALUES (%s,'aria',%s,%s,%s)",
        (approval["requested_by"], f"Policy {decision_status}",
         f"{doc['doc_id']} v{version['version']} was {decision_status} by {actor.get('full_name', 'the approver')}.",
         f"/aria/documents?open={doc['doc_id']}"),
    )
    db.execute(
        "INSERT INTO audit_log (user_id, username, module, action, entity_type, entity_id, details, org_id) "
        "VALUES (%s,%s,'aria',%s,'document',%s,%s,%s)",
        (actor["id"], actor.get("username", ""), decision, doc["id"],
         f"{decision_status.capitalize()} {doc['doc_id']} v{version['version']}", doc["org_id"]),
    )
    db.commit()
    return get_approval(db, actor, approval_id)


def withdraw_approval(db, actor: dict, approval_id: int, reason: str, expected_lock_version: int) -> dict:
    if not (reason or "").strip():
        raise InvalidInputError("A reason is required to withdraw a submission.")

    approval_row = db.execute("SELECT * FROM aria_document_approvals WHERE id=%s", (approval_id,)).fetchone()
    if not approval_row:
        raise NotFoundError("Approval not found.")
    approval = dict(approval_row)
    doc = db.execute("SELECT * FROM aria_documents WHERE id=%s", (approval["document_id"],)).fetchone()
    if not doc:
        raise NotFoundError("Document not found.")
    doc = dict(doc)
    if not document_read_ok(actor, doc):
        raise NotFoundError("Approval not found.")

    is_requester = approval["requested_by"] == actor["id"]
    from core.rbac import has_capability
    if not (is_requester or has_capability(actor, "aria.policy.edit_any")):
        raise ForbiddenError()
    if approval["status"] != "pending":
        raise AlreadyDecidedError("Only a pending submission can be withdrawn.")
    if approval["lock_version"] != expected_lock_version:
        raise StaleDraftError()

    now = utcnow().isoformat()
    updated = db.execute(
        "UPDATE aria_document_approvals SET status='withdrawn', comments=%s, decided_at=%s, "
        "lock_version=lock_version+1 WHERE id=%s AND status='pending' AND lock_version=%s",
        (reason, now, approval_id, expected_lock_version),
    )
    if getattr(updated, "rowcount", 1) == 0:
        raise AlreadyDecidedError()

    db.execute("UPDATE aria_policy_versions SET state='withdrawn' WHERE id=%s", (approval["policy_version_id"],))
    ever_approved = db.execute(
        "SELECT id FROM aria_policy_versions WHERE document_id=%s AND state='approved'", (doc["id"],)
    ).fetchone()
    if not ever_approved:
        db.execute("UPDATE aria_documents SET status='Draft', updated_at=%s WHERE id=%s", (now, doc["id"]))

    if approval.get("approver_id"):
        db.execute(
            "INSERT INTO notifications (user_id, module, title, message, link) VALUES (%s,'aria',%s,%s,%s)",
            (approval["approver_id"], "Policy submission withdrawn",
             f"{doc['doc_id']} was withdrawn from your approval queue: {reason}",
             f"/aria/documents?open={doc['doc_id']}"),
        )
    db.execute(
        "INSERT INTO audit_log (user_id, username, module, action, entity_type, entity_id, details, org_id) "
        "VALUES (%s,%s,'aria','withdraw','document',%s,%s,%s)",
        (actor["id"], actor.get("username", ""), doc["id"], f"Withdrew submission for {doc['doc_id']}: {reason}",
         doc.get("org_id")),
    )
    db.commit()
    return get_approval(db, actor, approval_id)


def _is_postgres() -> bool:
    from config import settings
    return settings.is_postgres()


def _is_unique_violation(exc: Exception) -> bool:
    name = type(exc).__name__
    return "IntegrityError" in name or "UniqueViolation" in name
