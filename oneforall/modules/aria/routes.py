"""
ARIA module -- Governance, Risk & Compliance.

Full routes: dashboard, frameworks, controls, documents, risks,
cross-mapping, export, AI generator, Ask ARIA, audit log.
"""
import io
import asyncio
import json
import logging
import re as _re
import tempfile
from datetime import datetime, timedelta
from core.timeutils import utcnow
from typing import Optional

log = logging.getLogger("oneforall.aria")

from fastapi import APIRouter, Request, Form, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, StreamingResponse
from fastapi.templating import Jinja2Templates

from config import settings
from database import get_db, insert_returning_id
from core.middleware import (
    get_current_user, require_auth, require_module,
    require_capability, log_audit,
    check_ai_rate_limit, record_ai_call,
)
from core.rbac import (
    has_capability, has_role, ROLE_LABELS, ALL_ROLES,
    CAPABILITIES, user_capabilities,
)

from core.shell_context import shell_ctx
from core.framework_service import safe_framework_color
from core.sanitize import sanitize_str as _s
from core.events import (
    emit, ARIA_POLICY_PUBLISHED, ARIA_POLICY_UPDATED,
    ARIA_RISK_CREATED, ARIA_RISK_ESCALATED, ARIA_CONTROL_UPDATED,
)
from core.ai_client import is_configured as ai_is_configured
from modules.aria.policy_access import document_scope_sql, template_scope_sql

router = APIRouter(prefix="/aria", tags=["aria"])
templates = Jinja2Templates(directory=["modules/aria/templates", "templates"])

# Expose helpers to all ARIA templates
templates.env.globals["has_capability"] = has_capability
templates.env.globals["has_role"] = has_role
from core.timeutils import format_dt as _format_dt
from core.sql_like import ci_like, like_pattern
from core.best_effort import swallowed
templates.env.filters["format_dt"] = _format_dt
templates.env.globals["ROLE_LABELS"] = ROLE_LABELS


def _aria_render(request: Request, template: str, context: dict,
                  active_section: str = ""):
    """Render an ARIA template with unified shell context injected."""
    context.setdefault("user", request.state.user)
    context.update(shell_ctx(request, active_module="aria",
                             active_section=active_section))
    return templates.TemplateResponse(request, template, context)


def _publish_form_change(db, entity_type: str, record_id: int, before: dict) -> None:
    """Tell confirmed linked records about material ARIA edits after the form save."""
    table = {"document": "aria_documents", "risk": "aria_risks"}[entity_type]
    try:
        from modules.governance import change_signals
        after = db.execute(f"SELECT * FROM {table} WHERE id=%s", (record_id,)).fetchone()
        if after is not None:
            change_signals.publish_record_change(
                db, ("aria", entity_type), record_id, before, dict(after))
            db.commit()
    except Exception:
        db.rollback()
        swallowed(f"ARIA {entity_type} change signal")

# -- Cross-framework mapping (static reference data) -------------------------

CROSS_MAPPING = {
    "Access Control": {
        "ISO 27001": ["A.5.15", "A.5.16", "A.5.17", "A.5.18", "A.8.2", "A.8.3", "A.8.5"],
        "SOC 2 Type II": ["CC6.1", "CC6.2", "CC6.3", "CC6.4", "CC6.5"],
        "PCI DSS": ["7.1", "7.2", "8.1", "8.2", "8.3", "8.4"],
        "GDPR": ["Art.25", "Art.32"],
        "Zimbabwe CDPA": ["S.11"],
        "HIPAA": ["164.308(a)(4)", "164.312(a)"],
        "ISO 42001": [],
    },
    "Incident Response": {
        "ISO 27001": ["A.5.24", "A.5.25", "A.5.26", "A.5.27", "A.5.28"],
        "SOC 2 Type II": ["CC7.3", "CC7.4", "CC7.5"],
        "PCI DSS": ["12.10"],
        "GDPR": ["Art.33", "Art.34"],
        "Zimbabwe CDPA": ["S.12"],
        "HIPAA": ["164.308(a)(6)", "164.404", "164.406", "164.408"],
        "ISO 42001": ["A.9.2"],
    },
    "Risk Assessment": {
        "ISO 27001": ["6.1.2", "6.1.3"],
        "SOC 2 Type II": ["CC3.1", "CC3.2", "CC3.3", "CC3.4"],
        "PCI DSS": ["12.3"],
        "GDPR": ["Art.35"],
        "Zimbabwe CDPA": ["S.11"],
        "HIPAA": ["164.308(a)(1)"],
        "ISO 42001": ["6.1", "6.1.2", "A.4.3"],
    },
    "Data Classification": {
        "ISO 27001": ["A.5.12", "A.5.13"],
        "SOC 2 Type II": ["C1.1"],
        "PCI DSS": ["3.1", "3.2"],
        "GDPR": ["Art.5", "Art.9"],
        "Zimbabwe CDPA": ["S.6", "S.16"],
        "HIPAA": ["164.514"],
        "ISO 42001": ["A.6.1", "A.6.2"],
    },
    "Third-Party Management": {
        "ISO 27001": ["A.5.19", "A.5.20", "A.5.21", "A.5.22"],
        "SOC 2 Type II": ["CC9.2"],
        "PCI DSS": ["12.8", "12.9"],
        "GDPR": ["Art.28", "Art.29"],
        "Zimbabwe CDPA": ["S.18", "S.19"],
        "HIPAA": ["164.308(b)"],
        "ISO 42001": ["8.7"],
    },
    "Awareness & Training": {
        "ISO 27001": ["7.2", "7.3", "A.6.3"],
        "SOC 2 Type II": ["CC1.4"],
        "PCI DSS": ["12.6"],
        "GDPR": [],
        "Zimbabwe CDPA": [],
        "HIPAA": ["164.308(a)(5)"],
        "ISO 42001": ["7.2", "7.3", "A.2.4", "A.2.5"],
    },
    "Logging & Monitoring": {
        "ISO 27001": ["A.8.15", "A.8.16"],
        "SOC 2 Type II": ["CC4.1", "CC7.1", "CC7.2"],
        "PCI DSS": ["10.1", "10.2", "10.3", "10.4", "10.5"],
        "GDPR": ["Art.30"],
        "Zimbabwe CDPA": [],
        "HIPAA": ["164.312(b)"],
        "ISO 42001": ["A.8.2"],
    },
    "Encryption": {
        "ISO 27001": ["A.8.24"],
        "SOC 2 Type II": ["CC6.7"],
        "PCI DSS": ["3.4", "3.5", "4.1", "4.2"],
        "GDPR": ["Art.32"],
        "Zimbabwe CDPA": ["S.11"],
        "HIPAA": ["164.312(e)"],
        "ISO 42001": [],
    },
}

FRAMEWORK_NAMES = [
    "ISO 27001", "SOC 2 Type II", "PCI DSS",
    "GDPR", "Zimbabwe CDPA", "HIPAA", "ISO 42001",
]


# -- Helpers ------------------------------------------------------------------

def _can_edit_control(user, control=None):
    """Check if user can edit a control."""
    if has_capability(user, "aria.control.update_any"):
        return True
    if has_capability(user, "aria.control.update_own") and control:
        owner = (control.get("owner") or "").strip().lower()
        uname = (user.get("username") or "").strip().lower()
        fname = (user.get("full_name") or "").strip().lower()
        if owner and owner in (uname, fname):
            return True
    return False


def _can_approve_policy(user, doc):
    """Check approval capability with separation-of-duties enforcement.

    PLAN-35 T08: removed the prior `platform.manage_users` override that
    let an admin approve their own document. Section 5.1's confirmed
    decision is "Approval override: None in this release, including for
    super administrators" -- there is deliberately no exception here for
    any capability, matching policy_access.can_decide's own no-override
    rule for the new managed-document approval flow. This function still
    only applies to the legacy, free-text-owner-based path for documents
    that predate/aren't using that flow.
    """
    if not has_capability(user, "aria.policy.approve"):
        return False
    # The account that created the document (owner_user_id) never approves it, whatever the free-text owner says.
    if doc.get("owner_user_id") is not None and int(doc["owner_user_id"]) == int(user["id"]):
        return False
    doc_owner = (doc.get("owner") or "").strip().lower()
    uname = (user.get("username") or "").strip().lower()
    fname = (user.get("full_name") or "").strip().lower()
    if doc_owner and doc_owner in (uname, fname):
        return False
    return True


def _sync_aria_to_vault(db, aria_doc_id, title, framework, control_ref,
                        doc_type, version, stored_name, orig_filename,
                        file_size, user_id):
    """Keep every historical file: each changed upload is a new Vault version."""
    import hashlib as _hl, shutil as _sh, uuid as _uuid, mimetypes as _mt
    from database import insert_returning_id as _ins

    aria_dir = ARIA_UPLOAD_DIR
    ev_dir = Path(os.environ.get("EVIDENCE_DIR", "data/evidence"))
    ev_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    src = (aria_dir / stored_name).resolve()
    if not src.is_relative_to(aria_dir.resolve()) or not src.is_file():
        raise FileNotFoundError("ARIA source file is unavailable or outside its storage root.")
    doc_scope = db.execute("SELECT org_id,business_unit_id FROM aria_documents WHERE id=%s", (aria_doc_id,)).fetchone()
    if not doc_scope:
        raise ValueError("ARIA document does not exist.")
    h = _hl.sha256(src.read_bytes()).hexdigest()
    existing = db.execute(
        "SELECT e.id,e.version,e.file_hash FROM evidence_items e "
        "JOIN evidence_links l ON l.evidence_id=e.id "
        "WHERE l.module='aria' AND l.entity_type='document' AND l.entity_id=%s "
        "AND e.status='current' AND COALESCE(e.org_id,-1)=COALESCE(%s,-1) "
        "ORDER BY e.id DESC LIMIT 1", (aria_doc_id, doc_scope["org_id"])).fetchone()
    if existing and existing["file_hash"] == h:
        return existing["id"]
    ext = src.suffix or ".docx"
    ev_name = f"{_uuid.uuid4().hex}{ext}"
    target = ev_dir / ev_name
    with src.open("rb") as source_file, os.fdopen(
            os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as target_file:
        _sh.copyfileobj(source_file, target_file)
    ev_mime = _mt.guess_type(orig_filename or ev_name)[0] or "application/octet-stream"

    tag = f"aria_doc_id={aria_doc_id}"
    try:
        vault_id = _ins(db,
            "INSERT INTO evidence_items "
            "(title, description, file_path, file_name, file_size, "
            " file_hash, mime_type, category, tags, status, uploaded_by,org_id,business_unit_id,parent_id,version) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                title,
                f"ARIA {doc_type} (framework: {framework}, control: {control_ref}, "
                f"version: {version}).",
                ev_name, orig_filename, file_size, h, ev_mime,
                "policy",
                f"aria,policy,{framework},{control_ref},{tag}",
                "current", user_id, doc_scope["org_id"], doc_scope["business_unit_id"],
                existing["id"] if existing else None, (existing["version"] or 1) + 1 if existing else 1,
            ),
        )
        db.execute(
            "INSERT INTO evidence_links "
            "(evidence_id, module, entity_type, entity_id, linked_by) "
            "VALUES (%s,%s,%s,%s,%s)",
            (vault_id, "aria", "document", aria_doc_id, user_id),
        )
        if existing:
            db.execute("UPDATE evidence_items SET status='superseded',updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                       (existing["id"],))
        return vault_id
    except Exception:
        target.unlink(missing_ok=True)
        raise


# -- Dashboard ----------------------------------------------------------------

@router.get("/", response_class=HTMLResponse)
@require_module("aria")
async def aria_dashboard(request: Request):
    user = request.state.user
    db = get_db()
    try:
        frameworks = db.execute(
            "SELECT * FROM frameworks WHERE is_active = 1 ORDER BY name"
        ).fetchall()
        fw_stats = []
        for fw in frameworks:
            stats = db.execute("""
                SELECT
                    COUNT(*) as total,
                    SUM(CASE WHEN status='Implemented' THEN 1 ELSE 0 END) as implemented,
                    SUM(CASE WHEN status='In Progress' THEN 1 ELSE 0 END) as in_progress,
                    SUM(CASE WHEN status='Not Started' THEN 1 ELSE 0 END) as not_started,
                    SUM(CASE WHEN status='Approved' THEN 1 ELSE 0 END) as approved,
                    SUM(CASE WHEN status='Draft' THEN 1 ELSE 0 END) as draft,
                    SUM(CASE WHEN status='Under Review' THEN 1 ELSE 0 END) as under_review,
                    SUM(CASE WHEN status='Needs Update' THEN 1 ELSE 0 END) as needs_update
                FROM controls WHERE framework_id=%s
            """, (fw["id"],)).fetchone()
            total = stats["total"] or 0
            impl = stats["implemented"] or 0
            pct = round((impl / total * 100) if total > 0 else 0, 1)
            fw_stats.append({
                "id": fw["id"], "name": fw["name"], "color": safe_framework_color(fw["color"]),
                "description": fw["description"],
                "total": total, "implemented": impl,
                "in_progress": stats["in_progress"] or 0,
                "not_started": stats["not_started"] or 0,
                "approved": stats["approved"] or 0,
                "draft": stats["draft"] or 0,
                "under_review": stats["under_review"] or 0,
                "needs_update": stats["needs_update"] or 0,
                "pct": pct,
            })
        totals = {
            "total": sum(f["total"] for f in fw_stats),
            "implemented": sum(f["implemented"] for f in fw_stats),
            "in_progress": sum(f["in_progress"] for f in fw_stats),
            "not_started": sum(f["not_started"] for f in fw_stats),
            "overall_pct": round(
                sum(f["implemented"] for f in fw_stats)
                / max(sum(f["total"] for f in fw_stats), 1) * 100, 1
            ),
        }
        is_super = user.get("is_super_admin")
        caller_org_id = user.get("org_id")
        if is_super or caller_org_id is None:
            recent = db.execute("""
                SELECT al.*, u.full_name FROM audit_log al
                LEFT JOIN users u ON al.user_id = u.id
                WHERE al.module = 'aria'
                ORDER BY al.created_at DESC LIMIT 8
            """).fetchall()
        else:
            recent = db.execute("""
                SELECT al.*, u.full_name FROM audit_log al
                LEFT JOIN users u ON al.user_id = u.id
                WHERE al.module = 'aria' AND al.org_id = %s
                ORDER BY al.created_at DESC LIMIT 8
            """, (caller_org_id,)).fetchall()
    finally:
        db.close()

    return _aria_render(request, "dashboard.html", {
        "user": user,
        "module": "aria",
        "fw_stats": fw_stats,
        "fw_stats_json": json.dumps(fw_stats),
        "totals": totals,
        "totals_json": json.dumps(totals),
        "recent": recent,
    }, active_section="dashboard")


# -- Frameworks List ----------------------------------------------------------

@router.get("/frameworks", response_class=HTMLResponse)
@require_module("aria")
async def frameworks_list(request: Request):
    user = request.state.user
    db = get_db()
    try:
        frameworks = db.execute(
            "SELECT * FROM frameworks WHERE is_active = 1 ORDER BY name"
        ).fetchall()

        # Document coverage per framework
        doc_counts = {}
        try:
            from modules.aria.policy_access import document_scope_sql
            _scope_sql, _scope_params = document_scope_sql(user)
            doc_rows = db.execute(
                f"SELECT framework, COUNT(*) as cnt, "
                f"COUNT(DISTINCT control_ref) as ctrl_covered "
                f"FROM aria_documents WHERE {_scope_sql} GROUP BY framework",
                _scope_params
            ).fetchall()
            for dr in doc_rows:
                doc_counts[dr["framework"]] = {
                    "docs": dr["cnt"], "ctrls_covered": dr["ctrl_covered"]
                }
        except Exception:
            swallowed("frameworks_list (aria_documents)")

        # Evidence counts per framework: current proof the viewer may open, as the Vault counts it
        ev_counts = {}
        try:
            from modules.evidence import proof
            from modules.evidence.scope import evidence_scope_sql
            ev_scope, ev_params = evidence_scope_sql(user)
            ev_rows = db.execute(
                "SELECT c.framework_id, COUNT(DISTINCT el.id) as ev_count "
                "FROM evidence_links el "
                "JOIN evidence_items e ON e.id = el.evidence_id "
                "JOIN controls c ON c.id = el.entity_id "
                "WHERE el.module = 'aria' AND el.entity_type = 'control' "
                f"AND {proof.current_sql()} AND {ev_scope} "
                "GROUP BY c.framework_id", [proof.today(), *ev_params]
            ).fetchall()
            for er in ev_rows:
                ev_counts[er["framework_id"]] = er["ev_count"]
        except Exception:
            swallowed("frameworks_list (evidence_links)")

        # IMS mapping counts per framework (how many controls are mapped to another fw)
        mapped_counts = {}
        try:
            map_rows = db.execute(
                "SELECT c.framework_id, COUNT(DISTINCT c.id) as mapped "
                "FROM controls c "
                "WHERE c.framework_id IN (SELECT id FROM frameworks WHERE is_active=1) "
                "AND (c.id IN (SELECT source_control_id FROM aria_control_mappings "
                "              WHERE mapping_type IN ('equivalent','related','ims_equivalent','covers','partial')) "
                "     OR c.id IN (SELECT target_control_id FROM aria_control_mappings "
                "                 WHERE mapping_type IN ('equivalent','related','ims_equivalent','covers','partial'))) "
                "GROUP BY c.framework_id"
            ).fetchall()
            for mr in map_rows:
                mapped_counts[mr["framework_id"]] = mr["mapped"]
        except Exception:
            swallowed("frameworks_list (controls)")

        fw_list = []
        fw_ids = [fw["id"] for fw in frameworks]
        for fw in frameworks:
            stats = db.execute("""
                SELECT COUNT(*) as total,
                    SUM(CASE WHEN status='Implemented' THEN 1 ELSE 0 END) as implemented,
                    SUM(CASE WHEN status='In Progress' THEN 1 ELSE 0 END) as in_progress,
                    SUM(CASE WHEN status='Not Started' THEN 1 ELSE 0 END) as not_started
                FROM controls WHERE framework_id=%s
            """, (fw["id"],)).fetchone()
            total = stats["total"] or 0
            impl = stats["implemented"] or 0
            pct = round((impl / total * 100) if total > 0 else 0, 1)
            dc = doc_counts.get(fw["name"], {})
            doc_total = dc.get("docs", 0)
            ctrls_with_docs = dc.get("ctrls_covered", 0)
            doc_pct = round((ctrls_with_docs / total * 100) if total > 0 else 0)
            ev_total = ev_counts.get(fw["id"], 0)
            mapped = mapped_counts.get(fw["id"], 0)
            fw_list.append({
                "id": fw["id"], "name": fw["name"], "color": safe_framework_color(fw["color"]),
                "description": fw["description"], "total": total,
                "implemented": impl, "in_progress": stats["in_progress"] or 0,
                "not_started": stats["not_started"] or 0, "pct": pct,
                "doc_total": doc_total, "doc_pct": doc_pct,
                "ctrls_with_docs": ctrls_with_docs,
                "evidence_count": ev_total, "mapped_controls": mapped,
            })

        # IMS summary: cross-framework mapping stats
        ims_summary = None
        if len(fw_ids) >= 2:
            try:
                total_mappings = db.execute(
                    "SELECT COUNT(*) FROM aria_control_mappings "
                    "WHERE mapping_type IN ('equivalent','related','ims_equivalent','covers','partial')"
                ).fetchone()[0]
                total_ctrls = sum(f["total"] for f in fw_list)
                total_mapped = sum(f["mapped_controls"] for f in fw_list)
                ims_summary = {
                    "framework_count": len(fw_ids),
                    "total_mappings": total_mappings,
                    "total_controls": total_ctrls,
                    "mapped_controls": total_mapped,
                }
            except Exception:
                swallowed("frameworks_list (aria_control_mappings)")
    finally:
        db.close()
    return _aria_render(request, "frameworks.html", {
        "user": user, "module": "aria", "fw_list": fw_list,
        "ims_summary": ims_summary,
    }, active_section="frameworks")


# -- Framework Detail ---------------------------------------------------------

@router.get("/framework/{fw_id}", response_class=HTMLResponse)
@require_module("aria")
async def framework_detail(request: Request, fw_id: int,
                           status: str = "", priority: str = "",
                           category: str = "", search: str = ""):
    user = request.state.user
    db = get_db()
    try:
        fw = db.execute(
            "SELECT * FROM frameworks WHERE id=%s", (fw_id,)
        ).fetchone()
        if not fw:
            raise HTTPException(404)

        # Lazy-seed controls if none exist for this framework
        ctrl_count = db.execute(
            "SELECT COUNT(*) FROM controls WHERE framework_id=%s", (fw_id,)
        ).fetchone()[0]
        if ctrl_count == 0:
            try:
                from seeds.framework_controls import FRAMEWORK_CONTROLS
                from core.framework_service import bulk_create_controls
                seed_data = FRAMEWORK_CONTROLS.get(fw["name"])
                if seed_data:
                    db.close()
                    bulk_create_controls(fw_id, seed_data)
                    db = get_db()
            except Exception as exc:
                log.warning("Lazy-seed controls failed for fw %s: %s", fw_id, exc)

        # Current proof the viewer may open, as the Vault counts it: not archived, replaced, expired or turned down.
        from modules.evidence import proof
        from modules.evidence.scope import evidence_scope_sql
        ev_scope, ev_params = evidence_scope_sql(user)
        q = ("SELECT c.*, "
             "(SELECT COUNT(DISTINCT e.id) FROM evidence_links el JOIN evidence_items e ON e.id = el.evidence_id"
             " WHERE el.module='aria' AND el.entity_type='control' AND el.entity_id=c.id"
             f" AND {proof.current_sql()} AND {ev_scope}"
             ") AS evidence_count "
             "FROM controls c WHERE c.framework_id=%s")
        params = [proof.today(), *ev_params, fw_id]
        if status:
            q += " AND c.status=%s"
            params.append(status)
        if priority:
            q += " AND c.priority=%s"
            params.append(priority)
        if category:
            q += " AND c.category=%s"
            params.append(category)
        if search:
            q += f" AND ({ci_like('c.name')} OR {ci_like('c.ref')} OR {ci_like('c.description')})"
            params += [like_pattern(search)] * 3
        q += " ORDER BY c.ref"
        controls = db.execute(q, params).fetchall()

        cats = db.execute(
            "SELECT DISTINCT category FROM controls "
            "WHERE framework_id=%s ORDER BY category",
            (fw_id,),
        ).fetchall()
        stats = db.execute("""
            SELECT
                COUNT(*) as total,
                SUM(CASE WHEN status='Implemented' THEN 1 ELSE 0 END) as implemented,
                SUM(CASE WHEN status='Not Started' THEN 1 ELSE 0 END) as not_started,
                SUM(CASE WHEN status='In Progress' THEN 1 ELSE 0 END) as in_progress,
                SUM(CASE WHEN status='Approved' THEN 1 ELSE 0 END) as approved
            FROM controls WHERE framework_id=%s
        """, (fw_id,)).fetchone()
    finally:
        db.close()

    return _aria_render(request, "framework.html", {
        "user": user, "module": "aria", "fw": {**dict(fw), "color": safe_framework_color(fw["color"])},
        "controls": controls, "stats": stats, "categories": cats,
        "filters": {
            "status": status, "priority": priority,
            "category": category, "search": search,
        },
    }, active_section="frameworks")


# -- Control Update -----------------------------------------------------------

@router.post("/api/controls/bulk-update")
@require_module("aria")
async def bulk_update_controls(request: Request):
    """Apply a bounded set of authorized edits and publish one signal per changed control."""
    from modules.governance.change_signals import publish_record_change

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid request body"}, status_code=400)
    edits = body.get("edits") if isinstance(body, dict) else None
    if not isinstance(edits, list) or not 1 <= len(edits) <= 100:
        return JSONResponse({"error": "Choose 1 to 100 control edits"}, status_code=400)
    user = request.state.user
    allowed = {"status", "owner", "version"}
    db = get_db()
    try:
        seen = set()
        pending = []
        for edit in edits:
            if not isinstance(edit, dict) or type(edit.get("id")) is not int or edit["id"] < 1:
                return JSONResponse({"error": "Every edit needs a valid control ID"}, status_code=400)
            cid = edit["id"]
            changes = {key: value for key, value in edit.items() if key != "id"}
            if cid in seen or not changes or set(changes) - allowed:
                return JSONResponse({"error": "Duplicate control or unsupported edit"}, status_code=400)
            seen.add(cid)
            if any(not isinstance(value, str) or not value.strip() or len(value) > 200
                   for value in changes.values()):
                return JSONResponse({"error": "Edits must be nonempty text of at most 200 characters"}, status_code=400)
            old = db.execute("SELECT * FROM controls WHERE id=%s", (cid,)).fetchone()
            if old is None or not _can_edit_control(user, dict(old)):
                return JSONResponse({"error": "Control not found or not editable"}, status_code=404)
            pending.append((cid, dict(old), {key: _s(value) for key, value in changes.items()}))
        for cid, before, changes in pending:
            fields = list(changes)
            assignments = ", ".join(f"{field}=%s" for field in fields)
            db.execute(f"UPDATE controls SET {assignments},last_updated=%s WHERE id=%s",
                       [*(changes[field] for field in fields), utcnow().strftime("%Y-%m-%d"), cid])
            after = db.execute("SELECT * FROM controls WHERE id=%s", (cid,)).fetchone()
            publish_record_change(db, ("aria", "control"), cid, before, dict(after))
        db.commit()
        return JSONResponse({"updated": len(pending)})
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

@router.post("/control/{ctrl_id}/update")
@require_module("aria")
async def update_control(request: Request, ctrl_id: int,
                         status: str = Form(None), priority: str = Form(None),
                         owner: str = Form(None), target_date: str = Form(None),
                         review_date: str = Form(None), notes: str = Form(None),
                         document_title: str = Form(None),
                         version: str = Form(None),
                         evidence_ref: str = Form(None)):
    user = request.state.user
    status, priority, owner, target_date, review_date = (
        _s(status), _s(priority), _s(owner), _s(target_date), _s(review_date)
    )
    notes, document_title, version, evidence_ref = (
        _s(notes), _s(document_title), _s(version), _s(evidence_ref)
    )
    db = get_db()
    try:
        old = db.execute(
            "SELECT * FROM controls WHERE id=%s", (ctrl_id,)
        ).fetchone()
        if not old:
            return JSONResponse({"error": "Control not found"}, 404)
        if not _can_edit_control(user, dict(old)):
            return JSONResponse(
                {"error": "You do not have permission to update this control."},
                403,
            )
        updates, params = [], []
        for field, val in [
            ("status", status), ("priority", priority), ("owner", owner),
            ("target_date", target_date), ("review_date", review_date),
            ("notes", notes), ("document_title", document_title),
            ("version", version), ("evidence_ref", evidence_ref),
        ]:
            if val is not None:
                updates.append(field + "=%s")
                params.append(val)
        if updates:
            updates.append("last_updated=%s")
            params.append(datetime.now().strftime("%Y-%m-%d"))
            params.append(ctrl_id)
            db.execute(
                "UPDATE controls SET " + ", ".join(updates) + " WHERE id=%s",
                params,
            )
            db.commit()
            old_status = old["status"] or ""
            log_audit(user, "aria", "Updated control to '" + str(status) + "'",
                      "control", ctrl_id, old_status)
            # The records connected to this control are told what changed in it; each owner decides whether it matters.
            from modules.governance import change_signals
            fresh = db.execute("SELECT * FROM controls WHERE id=%s", (ctrl_id,)).fetchone()
            if fresh is not None:
                change_signals.publish_record_change(db, ("aria", "control"), ctrl_id, dict(old), dict(fresh))
                db.commit()

            # Emit control updated event when status changes
            if status and status != old_status:
                emit(
                    ARIA_CONTROL_UPDATED,
                    source_module="aria",
                    entity_type="control",
                    entity_id=ctrl_id,
                    payload={
                        "ref": old["ref"],
                        "name": old["name"],
                        "old_status": old_status,
                        "new_status": status,
                        "framework_id": old["framework_id"],
                    },
                    user_id=user["id"],
                )
    finally:
        db.close()

    return JSONResponse({"ok": True})


# -- Stats API ----------------------------------------------------------------

@router.get("/api/frameworks")
@require_module("aria")
async def api_frameworks_list(request: Request):
    """Return active frameworks as JSON, used by cross-module integrations."""
    db = get_db()
    try:
        rows = db.execute(
            "SELECT id, name, color, description FROM frameworks WHERE is_active=1 ORDER BY name"
        ).fetchall()
    finally:
        db.close()
    return JSONResponse({"items": [{**dict(r), "color": safe_framework_color(r["color"])} for r in rows]})


@router.get("/api/stats")
@require_module("aria")
async def api_stats(request: Request):
    user = request.state.user
    db = get_db()
    try:
        frameworks = db.execute("SELECT * FROM frameworks WHERE is_active = 1").fetchall()
        data = []
        for fw in frameworks:
            stats = db.execute("""
                SELECT
                    SUM(CASE WHEN status='Implemented' THEN 1 ELSE 0 END) as implemented,
                    SUM(CASE WHEN status='In Progress' THEN 1 ELSE 0 END) as in_progress,
                    SUM(CASE WHEN status='Not Started' THEN 1 ELSE 0 END) as not_started,
                    SUM(CASE WHEN status='Approved' THEN 1 ELSE 0 END) as approved,
                    SUM(CASE WHEN status='Draft' THEN 1 ELSE 0 END) as draft,
                    SUM(CASE WHEN status='Needs Update' THEN 1 ELSE 0 END) as needs_update,
                    COUNT(*) as total
                FROM controls WHERE framework_id=%s
            """, (fw["id"],)).fetchone()
            data.append({
                "name": fw["name"], "color": safe_framework_color(fw["color"]),
                "implemented": stats["implemented"] or 0,
                "in_progress": stats["in_progress"] or 0,
                "not_started": stats["not_started"] or 0,
                "approved": stats["approved"] or 0,
                "draft": stats["draft"] or 0,
                "needs_update": stats["needs_update"] or 0,
                "total": stats["total"] or 0,
            })
    finally:
        db.close()
    return JSONResponse(data)


@router.get("/api/dashboard")
@require_module("aria")
async def api_dashboard(request: Request):
    """Dashboard summary used by the live-refresh poll every 5 minutes."""
    db = get_db()
    try:
        row = db.execute(
            "SELECT COUNT(*) as total, "
            "SUM(CASE WHEN status = 'Implemented' THEN 1 ELSE 0 END) as compliant "
            "FROM controls c JOIN frameworks f ON f.id=c.framework_id WHERE f.is_active=1"
        ).fetchone()
        total = row["total"] or 0
        compliant = row["compliant"] or 0
        overall_pct = round(compliant / total * 100) if total else 0
    finally:
        db.close()
    return JSONResponse({"totals": {"overall_pct": overall_pct, "total": total, "compliant": compliant}})


@router.get("/api/controls/{fw_id}")
@require_module("aria")
async def api_controls(request: Request, fw_id: int):
    user = request.state.user
    db = get_db()
    try:
        controls = db.execute(
            "SELECT id, ref, name, description, doc_type, status "
            "FROM controls WHERE framework_id=%s ORDER BY ref",
            (fw_id,),
        ).fetchall()
    finally:
        db.close()

    # Lazy-seed: if no controls found, try to populate from seed data
    if not controls:
        try:
            from core.framework_service import get_framework, bulk_create_controls
            fw = get_framework(fw_id)
            if fw:
                from seeds.framework_controls import FRAMEWORK_CONTROLS
                seed_data = FRAMEWORK_CONTROLS.get(fw["name"])
                if seed_data:
                    bulk_create_controls(fw_id, seed_data)
                    db2 = get_db()
                    try:
                        controls = db2.execute(
                            "SELECT id, ref, name, description, doc_type, status "
                            "FROM controls WHERE framework_id=%s ORDER BY ref",
                            (fw_id,),
                        ).fetchall()
                    finally:
                        db2.close()
        except Exception as exc:
            log.warning("Lazy-seed controls failed for fw %s: %s", fw_id, exc)

    return JSONResponse([dict(c) for c in controls])


@router.post("/api/force-seed-controls/{fw_id}")
@require_module("aria")
async def api_force_seed_controls(request: Request, fw_id: int):
    """Force-seed controls for a specific framework."""
    user = request.state.user
    if not has_capability(user, "aria.control.update_any"):
        return JSONResponse({"error": "Not authorized"}, status_code=403)
    db = get_db()
    try:
        fw = db.execute(
            "SELECT id, name FROM frameworks WHERE id=%s", (fw_id,)
        ).fetchone()
        if not fw:
            return JSONResponse({"error": "Framework not found", "seeded": 0}, 404)

        # Check existing count
        existing = db.execute(
            "SELECT COUNT(*) as c FROM controls WHERE framework_id=%s",
            (fw_id,)
        ).fetchone()["c"]

        if existing > 0:
            return JSONResponse({
                "message": f"Framework already has {existing} controls",
                "seeded": 0,
                "existing": existing,
            })

        from seeds.framework_controls import FRAMEWORK_CONTROLS
        seed_data = FRAMEWORK_CONTROLS.get(fw["name"])
        if not seed_data:
            # Try partial match
            fw_name_lower = fw["name"].lower()
            for key, data in FRAMEWORK_CONTROLS.items():
                if key.lower() in fw_name_lower or fw_name_lower in key.lower():
                    seed_data = data
                    log.info("Force-seed: matched '%s' to seed key '%s'",
                             fw["name"], key)
                    break

        if not seed_data:
            return JSONResponse({
                "error": f"No seed data for '{fw['name']}'",
                "seeded": 0,
                "available_keys": list(FRAMEWORK_CONTROLS.keys()),
            })

        count = 0
        for ctrl in seed_data:
            try:
                changed = db.execute(
                    "INSERT INTO controls "
                    "(framework_id, ref, name, description, category, "
                    "doc_type, priority, last_updated) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (
                        fw_id,
                        ctrl.get("ref", ""),
                        ctrl.get("name", ""),
                        ctrl.get("description", ""),
                        ctrl.get("category", ""),
                        ctrl.get("doc_type", "Policy"),
                        ctrl.get("priority", "High"),
                        utcnow().isoformat(),
                    ),
                )
                count += max(changed.rowcount, 0)
            except Exception as e:
                log.warning("Force-seed insert error: %s", e)

        # Update total
        final_count = db.execute(
            "SELECT COUNT(*) as c FROM controls WHERE framework_id=%s",
            (fw_id,)
        ).fetchone()["c"]
        db.execute(
            "UPDATE frameworks SET total_controls=%s WHERE id=%s",
            (final_count, fw_id),
        )
        from modules.governance.change_signals import publish_record_change
        publish_record_change(db, ("aria", "framework"), fw_id,
                              {"total_controls": existing},
                              {"total_controls": final_count},
                              kind="framework_controls_imported")
        db.commit()

        log.info("Force-seeded %d controls for '%s' (fw_id=%d)",
                 final_count, fw["name"], fw_id)
        return JSONResponse({
            "message": f"Seeded {final_count} controls for {fw['name']}",
            "seeded": final_count,
        })
    except Exception as exc:
        log.exception("Force-seed failed: %s", exc)
        log.exception("Seeding failed")
        return JSONResponse({"error": "Seeding failed", "seeded": 0}, 500)
    finally:
        db.close()


@router.get("/api/debug/controls-status")
@require_module("aria")
async def api_debug_controls_status(request: Request):
    """Diagnostic endpoint: shows frameworks and control counts."""
    db = get_db()
    try:
        frameworks = db.execute(
            "SELECT id, name, is_active FROM frameworks ORDER BY name"
        ).fetchall()
        result = []
        for fw in frameworks:
            count = db.execute(
                "SELECT COUNT(*) FROM controls WHERE framework_id=%s",
                (fw["id"],),
            ).fetchone()[0]
            result.append({
                "id": fw["id"], "name": fw["name"],
                "is_active": fw["is_active"], "control_count": count,
            })
        total = db.execute("SELECT COUNT(*) FROM controls").fetchone()[0]
        return JSONResponse({
            "total_controls": total,
            "frameworks": result,
        })
    finally:
        db.close()


# -- Documents ----------------------------------------------------------------

@router.get("/documents", response_class=HTMLResponse)
@require_module("aria")
async def documents_page(request: Request,
                         framework: str = "", status: str = "",
                         doc_type: str = "", search: str = ""):
    user = request.state.user
    scope_sql, scope_params = document_scope_sql(user)
    db = get_db()
    try:
        q = ("SELECT id, doc_id, framework, control_ref, title, doc_type, "
             "version, status, owner, approver, effective_date, review_date, "
             "location, comments, created_at, updated_at, "
             # PLAN-35 T10: openEditModal's "download current file" row and
             # the managed-workflow UI both need these -- previously absent
             # from this SELECT, so file_path/branded_file_path/template_id
             # were always undefined on the row handed to the modal and
             # that row never appeared, and the modal had no way to tell a
             # managed document from a legacy one at all.
             "file_path, branded_file_path, template_id, "
             "org_id, business_unit_id, owner_user_id, "
             "policy_workflow_managed, current_policy_version_id "
             f"FROM aria_documents WHERE {scope_sql}")
        params = list(scope_params)
        if framework:
            q += " AND framework LIKE %s"
            params.append("%" + framework + "%")
        if status:
            q += " AND status=%s"
            params.append(status)
        if doc_type:
            q += " AND doc_type=%s"
            params.append(doc_type)
        if search:
            q += f" AND ({ci_like('title')} OR {ci_like('control_ref')} OR {ci_like('owner')})"
            params += [like_pattern(search)] * 3
        q += " ORDER BY framework, doc_id"
        docs = [dict(r) for r in db.execute(q, params).fetchall()]

        frameworks = db.execute(
            "SELECT id, name FROM frameworks WHERE is_active = 1 ORDER BY name"
        ).fetchall()

        total = db.execute(
            f"SELECT COUNT(*) FROM aria_documents WHERE {scope_sql}", scope_params
        ).fetchone()[0]
        approved = db.execute(
            f"SELECT COUNT(*) FROM aria_documents WHERE {scope_sql} AND status='Approved'",
            scope_params,
        ).fetchone()[0]
        draft = db.execute(
            f"SELECT COUNT(*) FROM aria_documents WHERE {scope_sql} AND status='Draft'",
            scope_params,
        ).fetchone()[0]
        ai_gen = db.execute(
            f"SELECT COUNT(*) FROM aria_documents WHERE {scope_sql} "
            "AND comments LIKE %s",
            [*scope_params, "%AI Generated%"],
        ).fetchone()[0]
        in_30 = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
        review_due = db.execute(
            f"SELECT COUNT(*) FROM aria_documents WHERE {scope_sql} "
            "AND review_date IS NOT NULL AND review_date != '' "
            "AND status != 'Retired' AND review_date <= %s",
            [*scope_params, in_30],
        ).fetchone()[0]
    finally:
        db.close()

    from modules.aria.policy_access import policy_authoring_enabled_for
    return _aria_render(request, "documents.html", {
        "user": user, "module": "aria", "docs": docs,
        "policy_intake_enabled": policy_authoring_enabled_for(user.get("org_id")),
        # PostgreSQL may return date objects. Normalize them before Jinja's
        # built-in tojson escapes this data for the script context.
        "docs_for_js": json.loads(json.dumps(docs, default=str)),
        "frameworks": frameworks,
        "filters": {
            "framework": framework, "status": status,
            "doc_type": doc_type, "search": search,
        },
        "stats": {
            "total": total, "approved": approved,
            "draft": draft, "ai_gen": ai_gen, "review_due": review_due,
        },
    }, active_section="documents")


@router.post("/documents/add")
@require_module("aria")
async def add_document(request: Request,
                       framework: str = Form(...),
                       control_ref: str = Form(""),
                       title: str = Form(...),
                       doc_type: str = Form("Policy"),
                       version: str = Form("1.0"),
                       status: str = Form("Draft"),
                       owner: str = Form(""),
                       approver: str = Form(""),
                       effective_date: str = Form(""),
                       review_date: str = Form(""),
                       location: str = Form(""),
                       comments: str = Form("")):
    user = request.state.user
    framework, control_ref, title, doc_type, version = (
        _s(framework), _s(control_ref), _s(title), _s(doc_type), _s(version)
    )
    status, owner, approver, location, comments = (
        _s(status), _s(owner), _s(approver), _s(location), _s(comments)
    )
    effective_date, review_date = _s(effective_date), _s(review_date)
    if not has_capability(user, "aria.policy.create"):
        return JSONResponse(
            {"error": "You need policy author or compliance manager role."},
            403,
        )
    # PLAN-35 T08: "Add/import document... create Draft only" (section
    # 10.1). Creating a document as Approved directly, bypassing review
    # entirely, used to be reachable by anyone holding aria.policy.approve;
    # that capability governs DECIDING a submission, not skipping one.
    status = "Draft"

    from modules.aria.policy_access import reserve_document_number
    db = get_db()
    try:
        doc_id = reserve_document_number(db, is_postgres=settings.is_postgres())
        now = datetime.now().isoformat()
        # PLAN-35 T08 (section 10.1): "explicit owner/org/BU" -- a document
        # created here is not policy_workflow_managed (it keeps the old
        # direct-edit behavior), but it must still be scoped to the
        # creator's own org/BU rather than left org_id=NULL, which would
        # make it "legacy" and visible platform-wide to every organization.
        new_id = insert_returning_id(db,"""
            INSERT INTO aria_documents
            (doc_id, framework, control_ref, title, doc_type, version, status,
             owner, approver, effective_date, review_date, location, comments,
             org_id, business_unit_id, owner_user_id, created_at, updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (doc_id, framework, control_ref, title, doc_type, version, status,
              owner, approver, effective_date or None, review_date or None,
              location, comments,
              user.get("org_id"), user.get("business_unit_id"), user["id"],
              now, now))
        db.commit()

        if review_date:
            _schedule_review_reminder(db, new_id, doc_id, title, review_date, user)
            db.commit()

        log_audit(user, "aria", "Added document " + doc_id + ": " + title,
                  "document", new_id, doc_id)

        # Auto-attach to matching GRID controls if a control_ref is set
        if control_ref and control_ref.strip():
            try:
                from oneforall.modules.grid import data_service as _grid_ds
                _grid_ds.auto_attach_aria_policies_for_document(
                    new_id, system_user_id=user["id"], actor=user
                )
            except Exception:
                pass  # Never let GRID auto-attach break ARIA saves

        # No ARIA_POLICY_PUBLISHED emit here: status is always Draft now
        # (see above), so this path never creates an already-approved
        # document. Approval publishes through decide_approval instead.
    finally:
        db.close()

    return JSONResponse({"ok": True, "doc_id": doc_id})


@router.post("/documents/parse-upload")
@require_module("aria")
async def parse_document_upload(request: Request, file: UploadFile = File(...)):
    """Extract metadata from an uploaded file without saving anything."""
    from modules.aria import policy_intake as intake
    if not has_capability(request.state.user, "aria.policy.create"):
        return JSONResponse({"error": "Policy author permission required"}, 403)
    content = await file.read(intake.MAX_FILE + 1)
    if len(content) > intake.MAX_FILE:
        return JSONResponse({"error": "File too large (max 25 MB)"}, 413)
    ext = Path(file.filename or "").suffix.lower()
    if ext not in _ALLOWED_DOC_EXT:
        return JSONResponse({"error": f"File type '{ext}' not allowed"}, 400)
    if ext not in (".docx", ".pdf"):
        return JSONResponse({"error": "Automatic extraction supports DOCX and PDF. Convert this file to DOCX for guided review."}, 422)
    try:
        meta = await asyncio.to_thread(_extract_legacy_upload_sync, content, ext, file.filename or "untitled")
    except intake.IntakeError as exc:
        return JSONResponse({"error": exc.message}, exc.status)
    return JSONResponse({"ok": True, **meta})


def _extract_legacy_upload_sync(content: bytes, ext: str, filename: str) -> dict:
    from modules.aria import policy_intake as intake
    ARIA_UPLOAD_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="policy-parse-", dir=ARIA_UPLOAD_DIR) as folder:
        source = Path(folder) / f"source{ext}"
        source.write_bytes(content)
        parsed = intake._extract_isolated(source, ext, filename)
    result = {"title": "", "version": "", "review_date": "", "effective_date": "",
              "owner": "", "approver": "", "doc_type": "Policy", "provenance": {},
              "text_status": parsed["text_status"]}
    for field, suggestion in parsed["metadata"].items():
        result[field] = suggestion["value"]
        result["provenance"][field] = suggestion["anchor"]
    return result


@router.post("/documents/upload-new")
@require_module("aria")
async def upload_new_document(
    request: Request,
    file: UploadFile = File(None),
    framework: str = Form(...),
    control_ref: str = Form(""),
    title: str = Form(...),
    doc_type: str = Form("Policy"),
    version: str = Form("1.0"),
    status: str = Form("Draft"),
    owner: str = Form(""),
    approver: str = Form(""),
    effective_date: str = Form(""),
    review_date: str = Form(""),
    location: str = Form(""),
    comments: str = Form(""),
):
    """Create a new document record from an uploaded file plus metadata."""
    user = request.state.user
    framework, control_ref, title, doc_type, version = (
        _s(framework), _s(control_ref), _s(title), _s(doc_type), _s(version)
    )
    status, owner, approver, location, comments = (
        _s(status), _s(owner), _s(approver), _s(location), _s(comments)
    )
    effective_date, review_date = _s(effective_date), _s(review_date)
    if not has_capability(user, "aria.policy.create"):
        return JSONResponse(
            {"error": "You need policy author or compliance manager role."}, 403
        )
    # PLAN-35 T08 (section 10.1): "Add/import document ... create Draft
    # only" -- this route used to let anyone holding aria.policy.approve
    # create an already-Approved document straight from a file upload,
    # bypassing review entirely, exactly like add_document did before its
    # own T08 fix. That capability governs DECIDING a submission, not
    # skipping one.
    status = "Draft"

    from modules.aria.policy_access import reserve_document_number
    db = get_db()
    try:
        # PLAN-35 T08: SUBSTRING(doc_id FROM 5) is PostgreSQL-only syntax
        # and raises sqlite3.OperationalError on real SQLite -- this route
        # could never have worked against the dev database. Use the shared,
        # race-safe allocator instead (also used by add_document).
        doc_id = reserve_document_number(db, is_postgres=settings.is_postgres())
        now = datetime.now().isoformat()

        stored_name = None
        orig_filename = None
        file_size = 0
        if file and file.filename:
            content = await file.read()
            if len(content) > ARIA_MAX_FILE:
                return JSONResponse({"error": "File too large (max 50 MB)"}, 413)
            ext = Path(file.filename).suffix.lower()
            if ext not in _ALLOWED_DOC_EXT:
                return JSONResponse({"error": f"File type '{ext}' not allowed"}, 400)
            ARIA_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
            stored_name = f"{uuid.uuid4().hex}{ext}"
            (ARIA_UPLOAD_DIR / stored_name).write_bytes(content)
            orig_filename = file.filename
            file_size = len(content)

        source_tag = "Uploaded" if stored_name else "Manual"
        comments_tagged = (
            (comments + "\n[" + source_tag + "]").strip() if comments
            else "[" + source_tag + "]"
        )

        # PLAN-35 T08 (section 10.1): explicit owner/org/BU, scoped to the
        # creator, instead of leaving org_id NULL (platform-wide legacy
        # visibility) -- mirrors the same fix in add_document.
        new_id = insert_returning_id(db, """
            INSERT INTO aria_documents
            (doc_id, framework, control_ref, title, doc_type, version, status,
             owner, approver, effective_date, review_date, location, comments,
             file_path, file_name, file_size,
             org_id, business_unit_id, owner_user_id, created_at, updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (
            doc_id, framework, control_ref, title, doc_type, version, status,
            owner, approver, effective_date or None, review_date or None,
            location, comments_tagged,
            stored_name, orig_filename, file_size,
            user.get("org_id"), user.get("business_unit_id"), user["id"], now, now,
        ))
        if review_date:
            _schedule_review_reminder(db, new_id, doc_id, title, review_date, user)

        if stored_name:
            _sync_aria_to_vault(
                db, new_id, title, framework, control_ref, doc_type,
                version, stored_name, orig_filename, file_size, user["id"],
            )
        db.commit()
        log_audit(user, "aria", f"Added document {doc_id}: {title}",
                  "document", new_id, doc_id)

        # No ARIA_POLICY_PUBLISHED emit here: status is always Draft now
        # (see above), so this path never creates an already-approved
        # document. Approval publishes through decide_approval instead.
    finally:
        db.close()

    return JSONResponse({"ok": True, "doc_id": doc_id})


@router.post("/documents/update/{doc_id}")
@require_module("aria")
async def update_document(request: Request, doc_id: str,
                          title: str = Form(None),
                          status: str = Form(None),
                          version: str = Form(None),
                          owner: str = Form(None),
                          approver: str = Form(None),
                          effective_date: str = Form(None),
                          review_date: str = Form(None),
                          location: str = Form(None),
                          comments: str = Form(None),
                          control_ref: str = Form(None)):
    user = request.state.user
    title, status, version, owner, approver = (
        _s(title), _s(status), _s(version), _s(owner), _s(approver)
    )
    effective_date, review_date, location, comments, control_ref = (
        _s(effective_date), _s(review_date), _s(location), _s(comments), _s(control_ref)
    )
    db = get_db()
    try:
        existing = db.execute(
            "SELECT * FROM aria_documents WHERE doc_id=%s", (doc_id,)
        ).fetchone()
        if not existing:
            return JSONResponse({"error": "Document not found"}, 404)
        doc = dict(existing)
        # PLAN-35 T08: this route had no org/BU scope check at all.
        from modules.aria.policy_access import document_read_ok
        if not document_read_ok(user, doc):
            return JSONResponse({"error": "Document not found"}, 404)

        # PLAN-35 T08: prefer owner_user_id (a real account) over the
        # free-text owner display field for the actual authorization
        # decision -- a legacy record with no owner_user_id yet still
        # falls back to the free-text comparison. This closes a real gap:
        # free text alone let anyone whose name happened to match the
        # owner string claim ownership, coincidentally or not.
        owner_uid = doc.get("owner_user_id")
        if owner_uid is not None:
            is_own = int(owner_uid) == int(user["id"])
        else:
            is_own = (doc.get("owner") or "").strip().lower() in (
                (user.get("full_name") or "").strip().lower(),
                (user.get("username") or "").strip().lower(),
            )
        can_edit = has_capability(user, "aria.policy.edit_any") or (
            has_capability(user, "aria.policy.edit_own") and is_own
        )
        if not can_edit:
            return JSONResponse(
                {"error": "You do not have permission to edit this document."},
                403,
            )

        # PLAN-35 T08 (section 10.1): a managed document's actual content
        # lifecycle -- status, version, owner, approver -- belongs to the
        # draft/confirm/submit/decide flow exclusively. This generic form
        # only ever touches non-content metadata on a managed record, and
        # only once nothing is pending review.
        is_managed = bool(doc.get("policy_workflow_managed"))
        if is_managed:
            attempted_content_fields = [
                name for name, val in
                (("status", status), ("version", version), ("owner", owner), ("approver", approver))
                if val is not None
            ]
            if attempted_content_fields:
                return JSONResponse({
                    "error": "This document is managed by the policy workflow. "
                             f"{', '.join(attempted_content_fields)} can only change through "
                             "a draft, submission, and approval -- start a revision instead.",
                }, 409)
            pending = db.execute(
                "SELECT id FROM aria_document_approvals WHERE document_id=%s AND status='pending'",
                (doc["id"],),
            ).fetchone()
            if pending:
                return JSONResponse({
                    "error": "This document has a pending approval; metadata is locked until it is decided.",
                }, 409)
        approval_fields = []
        if not is_managed and status == "Approved" and status != doc.get("status"):
            if not _can_approve_policy(user, doc):
                return JSONResponse({
                    "error": "You cannot approve this document. "
                             "Policy authors cannot approve their own drafts."
                }, 403)
            # The approval itself is the record: who approved it and when, not a free-text field anyone can type.
            approver = user.get("full_name") or user.get("username")
            approval_fields = [("reviewed_by=%s", user["id"]), ("reviewed_at=%s", datetime.now().isoformat())]
        else:
            approver = None  # Never typed in: only an approval names the approver.

        updates, params = [], []
        for clause, val in approval_fields:
            updates.append(clause)
            params.append(val)
        for field, val in [
            ("title", title), ("status", status), ("version", version),
            ("owner", owner), ("approver", approver),
            ("effective_date", effective_date), ("review_date", review_date),
            ("location", location), ("comments", comments),
            ("control_ref", control_ref),
        ]:
            if val is not None:
                updates.append(field + "=%s")
                params.append(val)
        if updates:
            updates.append("updated_at=%s")
            params.append(datetime.now().isoformat())
            params.append(doc_id)
            db.execute(
                "UPDATE aria_documents SET " + ", ".join(updates) + " WHERE doc_id=%s",
                params,
            )
            db.commit()

            _publish_form_change(db, "document", doc["id"], doc)

            if review_date and review_date != (doc.get("review_date") or ""):
                _schedule_review_reminder(
                    db, doc["id"], doc_id,
                    title or doc.get("title", ""),
                    review_date, user,
                )
                db.commit()

            log_audit(user, "aria", ("Approved document " if approval_fields else "Updated document ") + doc_id,
                      "document", doc["id"], doc_id)

            # Auto-attach to GRID when control_ref changes or status becomes Approved
            _should_attach = (control_ref is not None) or (status == "Approved")
            if _should_attach:
                try:
                    from oneforall.modules.grid import data_service as _grid_ds
                    _grid_ds.auto_attach_aria_policies_for_document(
                        doc["id"], system_user_id=user["id"], actor=user
                    )
                except Exception:
                    pass

            # Emit policy events on status change
            old_status = doc.get("status", "")
            if status and status != old_status:
                evt = ARIA_POLICY_PUBLISHED if status == "Approved" else ARIA_POLICY_UPDATED
                emit(
                    evt,
                    source_module="aria",
                    entity_type="document",
                    entity_id=doc.get("id", 0),
                    payload={
                        "doc_id": doc_id,
                        "title": title or doc.get("title", ""),
                        "old_status": old_status,
                        "new_status": status,
                        "version": version or doc.get("version", ""),
                    },
                    user_id=user["id"],
                )
    finally:
        db.close()

    return JSONResponse({"ok": True})


@router.post("/documents/delete/{doc_id}")
@require_module("aria")
async def delete_document(request: Request, doc_id: str):
    user = request.state.user
    if not has_capability(user, "aria.policy.delete"):
        return JSONResponse(
            {"error": "You do not have permission to delete documents."},
            403,
        )
    db = get_db()
    try:
        # PLAN-35 T08 (section 10.1): this route had no org/BU scope check
        # at all -- anyone holding the delete capability could hard-delete
        # any organization's document by doc_id.
        existing = db.execute(
            "SELECT * FROM aria_documents WHERE doc_id=%s", (doc_id,)
        ).fetchone()
        if not existing:
            return JSONResponse({"error": "Document not found"}, 404)
        doc = dict(existing)
        from modules.aria.policy_access import document_read_ok
        if not document_read_ok(user, doc):
            return JSONResponse({"error": "Document not found"}, 404)

        # Section 10.1: "Managed records use soft archive and state guards."
        # Soft archive is not implemented yet (tracked separately) -- until
        # it exists, refusing outright is the safe interim state. The old
        # behavior (unconditional hard delete of an approved, audited
        # compliance record) is exactly the bypass this task closes; there
        # is no safe legacy-style fallback to leave open here.
        if doc.get("policy_workflow_managed"):
            return JSONResponse({
                "error": "This document is managed by the policy workflow and "
                         "cannot be deleted here. Archiving is not yet available.",
            }, 409)

        db.execute("DELETE FROM aria_documents WHERE doc_id=%s", (doc_id,))
        db.commit()
        log_audit(user, "aria", "Deleted document " + doc_id,
                  "document", 0, doc_id)
    finally:
        db.close()
    return JSONResponse({"ok": True})


# -- Document Revision Upload + Template Application -------------------------

import os
import uuid
import hashlib
from pathlib import Path

ARIA_UPLOAD_DIR = Path(os.getenv("ARIA_UPLOAD_DIR", "data/aria_uploads"))
ARIA_TEMPLATE_DIR = Path(os.getenv("ARIA_TEMPLATE_DIR", "data/aria_templates"))
ARIA_MAX_FILE = 50 * 1024 * 1024  # 50 MB

_ALLOWED_DOC_EXT = frozenset({".docx", ".doc", ".pdf", ".odt", ".xlsx", ".pptx"})

# ── Document metadata extraction helpers ──────────────────────────────────────

_MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _parse_date_str(raw: str) -> str:
    """Best-effort conversion of a human date string to YYYY-MM-DD."""
    raw = raw.strip()
    m = _re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", raw)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = _re.match(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", raw)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), m.group(3)
        if a > 12:
            return f"{y}-{b:02d}-{a:02d}"
        return f"{y}-{a:02d}-{b:02d}"
    m = _re.match(r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", raw)
    if m:
        day, mon, yr = int(m.group(1)), m.group(2)[:3].lower(), m.group(3)
        if mon in _MONTH_MAP:
            return f"{yr}-{_MONTH_MAP[mon]:02d}-{day:02d}"
    m = _re.match(r"([A-Za-z]+)\s+(\d{4})", raw)
    if m:
        mon, yr = m.group(1)[:3].lower(), m.group(2)
        if mon in _MONTH_MAP:
            return f"{yr}-{_MONTH_MAP[mon]:02d}-01"
    return ""


def _scan_text_for_metadata(text: str) -> dict:
    """Scan document body text for common policy metadata patterns."""
    result: dict = {}
    _date_pat = (
        r"(\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}"
        r"|\d{4}[/-]\d{2}[/-]\d{2}"
        r"|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\.?\s+\d{4}"
        r"|\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\.?\s+\d{4})"
    )
    m = _re.search(r"[Vv]ersion[:\s]+(\d+\.\d+(?:\.\d+)?)", text)
    if m:
        result["version"] = m.group(1)

    m = _re.search(r"(?:Next\s+)?[Rr]eview\s+[Dd]ate[:\s]+" + _date_pat, text)
    if m:
        parsed = _parse_date_str(m.group(1))
        if parsed:
            result["review_date"] = parsed

    m = _re.search(r"[Ee]ffective\s+(?:[Dd]ate|[Ff]rom)[:\s]+" + _date_pat, text)
    if m:
        parsed = _parse_date_str(m.group(1))
        if parsed:
            result["effective_date"] = parsed

    m = _re.search(
        r"(?:[Dd]ocument\s+)?[Oo]wner[:\s]+([A-Z][a-zA-Z ]{2,40}?)(?:\n|,|\|)", text
    )
    if not m:
        m = _re.search(r"[Pp]repared\s+[Bb]y[:\s]+([A-Z][a-zA-Z ]{2,40}?)(?:\n|,|\|)", text)
    if m:
        result["owner"] = m.group(1).strip()

    m = _re.search(r"[Aa]pproved?\s+[Bb]y[:\s]+([A-Z][a-zA-Z ]{2,40}?)(?:\n|,|\|)", text)
    if m:
        result["approver"] = m.group(1).strip()

    for dtype in ("Procedure", "Standard", "Guideline", "Template", "Record", "Plan"):
        if _re.search(r"\b" + dtype + r"\b", text[:800]):
            result["doc_type"] = dtype
            break

    return result


def _schedule_review_reminder(db, doc_int_id: int, doc_id: str, title: str,
                               review_date_str: str, user: dict) -> None:
    """Insert 30-day and 7-day ahead email reminders for a document review date."""
    from datetime import date
    if not review_date_str:
        return
    try:
        rd = date.fromisoformat(review_date_str)
    except (ValueError, TypeError):
        return
    today = date.today()
    if rd <= today:
        return
    email = (user.get("email") or "").strip()
    if not email:
        try:
            row = db.execute(
                "SELECT email FROM users WHERE id=%s", (user["id"],)
            ).fetchone()
            if row:
                email = (row["email"] or "").strip()
        except Exception:
            swallowed("_schedule_review_reminder (users)")
    if not email:
        return
    from datetime import date, timedelta
    for days_before in (30, 7):
        remind_date = rd - timedelta(days=days_before)
        if remind_date <= today:
            continue
        remind_at = remind_date.isoformat() + " 09:00:00"
        existing = db.execute(
            "SELECT id FROM email_reminders "
            "WHERE module='aria' AND entity_type='document' AND entity_id=%s "
            "AND is_sent=0 AND remind_at=%s",
            (doc_int_id, remind_at),
        ).fetchone()
        if existing:
            continue
        db.execute(
            "INSERT INTO email_reminders "
            "(module, entity_type, entity_id, title, message, "
            " recipient_email, remind_at, created_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                "aria", "document", doc_int_id,
                f"Policy Review Due: {title}",
                (
                    f"The document '{title}' ({doc_id}) is due for review in "
                    f"{days_before} days, on {review_date_str}. "
                    f"Please log in to ThemisIQ to review and update the document."
                ),
                email, remind_at, user["id"],
            ),
        )


@router.post("/documents/{doc_id}/upload-revision")
@require_module("aria")
async def upload_document_revision(request: Request, doc_id: str,
                                    file: UploadFile = File(...),
                                    notes: str = Form("")):
    """Upload a revised/edited document file to replace the AI-generated draft."""
    user = request.state.user
    notes = _s(notes)
    if not has_capability(user, "aria.policy.edit_own") and not has_capability(user, "aria.policy.edit_any"):
        return JSONResponse({"error": "Permission denied"}, 403)

    content = await file.read()
    if len(content) > ARIA_MAX_FILE:
        return JSONResponse({"error": "File too large (max 50 MB)"}, 413)

    ext = Path(file.filename or "").suffix.lower()
    if ext not in _ALLOWED_DOC_EXT:
        return JSONResponse({"error": f"File type '{ext}' not allowed"}, 400)

    db = get_db()
    try:
        doc = db.execute("SELECT * FROM aria_documents WHERE doc_id=%s", (doc_id,)).fetchone()
        if not doc:
            return JSONResponse({"error": "Document not found"}, 404)
        doc = dict(doc)
        # PLAN-35 T08: this route had no org/BU scope check at all.
        from modules.aria.policy_access import document_read_ok
        if not document_read_ok(user, doc):
            return JSONResponse({"error": "Document not found"}, 404)

        # Legacy visibility is broader than write authority: check the owner
        # before writing a replacement file to disk.
        from modules.aria.policy_access import document_edit_ok
        if doc.get("org_id") is None and doc.get("owner_user_id") != user.get("id") and not user.get("is_super_admin"):
            return JSONResponse({"error": "Document not found"}, 404)
        if not document_edit_ok(user, doc):
            return JSONResponse({"error": "Document not found"}, 404)

        # PLAN-35 T08 (section 10.1): "Upload revision | Managed document
        # routes to the upload-candidate flow." A managed document's file
        # only ever changes through a draft build + confirm, never a
        # direct file replace -- fail before writing anything to disk.
        if doc.get("policy_workflow_managed"):
            return JSONResponse({
                "error": "This document is managed by the policy workflow. "
                         "Start a revision draft and build it instead of uploading a file directly.",
            }, 409)

        ARIA_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        stored_name = f"{uuid.uuid4().hex}{ext}"
        dest = ARIA_UPLOAD_DIR / stored_name
        dest.write_bytes(content)

        # Save current body as AI draft if this is the first upload
        if doc.get("body") and not doc.get("ai_draft_body"):
            db.execute(
                "UPDATE aria_documents SET ai_draft_body=%s WHERE doc_id=%s",
                (doc["body"], doc_id),
            )

        # Create revision record
        old_version = doc.get("version", "1.0")
        db.execute(
            "INSERT INTO aria_doc_revisions "
            "(document_id, version, file_path, file_name, file_size, "
            " revision_type, notes, uploaded_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (doc["id"], old_version, doc.get("file_path", ""),
             doc.get("file_name", ""), doc.get("file_size", 0),
             "superseded", f"Replaced by upload", user["id"]),
        )

        # Bump version
        try:
            parts = old_version.split(".")
            parts[-1] = str(int(parts[-1]) + 1)
            new_version = ".".join(parts)
        except (ValueError, IndexError):
            new_version = old_version + ".1"

        # Update document record
        db.execute(
            "UPDATE aria_documents SET "
            "file_path=%s, file_name=%s, file_size=%s, version=%s, "
            "status='Under Review', updated_at=CURRENT_TIMESTAMP "
            "WHERE doc_id=%s",
            (str(stored_name), file.filename, len(content),
             new_version, doc_id),
        )
        _sync_aria_to_vault(
            db, doc["id"], doc.get("title", doc_id),
            doc.get("framework", ""), doc.get("control_ref", ""),
            doc.get("doc_type", "Policy"), new_version,
            str(stored_name), file.filename, len(content), user["id"],
        )
        db.commit()
        log_audit(user, "aria", f"Uploaded revision for {doc_id}: {file.filename}",
                  "document", doc["id"], doc_id)

        # Auto-attach to GRID
        if doc.get("control_ref", "").strip():
            try:
                from oneforall.modules.grid import data_service as _grid_ds
                _grid_ds.auto_attach_aria_policies_for_document(
                    doc["id"], system_user_id=user["id"], actor=user
                )
            except Exception:
                pass

        # Emit status change event
        if doc.get("status") != "Under Review":
            emit(
                ARIA_POLICY_UPDATED,
                source_module="aria", entity_type="document",
                entity_id=doc["id"],
                payload={
                    "doc_id": doc_id, "title": doc.get("title", ""),
                    "old_status": doc.get("status", ""),
                    "new_status": "Under Review",
                    "version": new_version,
                },
                user_id=user["id"],
            )
    finally:
        db.close()

    return JSONResponse({
        "success": True, "version": new_version,
        "file_name": file.filename,
    })


@router.get("/documents/{doc_id}/download")
@require_module("aria")
async def download_document(request: Request, doc_id: str):
    """Download the current document file (uploaded revision or branded version)."""
    from fastapi.responses import FileResponse as FR
    from modules.aria.policy_access import document_read_ok
    user = request.state.user
    db = get_db()
    try:
        doc = db.execute(
            "SELECT file_path, file_name, branded_file_path, title, "
            "org_id, business_unit_id, policy_workflow_managed "
            "FROM aria_documents WHERE doc_id=%s", (doc_id,)
        ).fetchone()
        if not doc:
            raise HTTPException(404, "Document not found")
        doc = dict(doc)
        # PLAN-35 T08: this endpoint had no scope check at all -- any
        # authenticated ARIA user could download any document's file
        # regardless of organization or business unit.
        if not document_read_ok(user, doc):
            raise HTTPException(404, "Document not found")

        # Prefer branded version, fall back to uploaded file
        fp_str = doc["branded_file_path"] or doc["file_path"]
        if not fp_str:
            raise HTTPException(404, "No file uploaded for this document yet")

        # PLAN-35 T08: resolve + is_relative_to, not a string prefix check
        # (a string check can be fooled by a sibling directory sharing a
        # prefix, e.g. "aria_uploads_evil" vs "aria_uploads").
        fp = (ARIA_UPLOAD_DIR / fp_str).resolve()
        if not fp.is_relative_to(ARIA_UPLOAD_DIR.resolve()):
            raise HTTPException(403, "Access denied")
        if not fp.exists():
            raise HTTPException(404, "File not found on disk")

        stored = doc["branded_file_path"] or doc["file_path"] or ""
        ext = Path(stored).suffix or ".docx"
        raw_title = (doc["title"] or "").strip()
        if raw_title:
            safe = _re.sub(r'[^\w\s\-]', '', raw_title).strip()
            safe = _re.sub(r'\s+', ' ', safe)
            fname = f"{safe}{ext}"
        else:
            fname = doc["file_name"] or f"document{ext}"
    finally:
        db.close()

    return FR(str(fp), filename=fname, media_type="application/octet-stream")


@router.get("/documents/{doc_id}/revisions")
@require_module("aria")
async def document_revisions(request: Request, doc_id: str):
    """Get revision history for a document."""
    from modules.aria.policy_access import document_read_ok
    user = request.state.user
    db = get_db()
    try:
        doc = db.execute(
            "SELECT id, org_id, business_unit_id, policy_workflow_managed "
            "FROM aria_documents WHERE doc_id=%s", (doc_id,)
        ).fetchone()
        if not doc:
            return JSONResponse({"error": "Document not found"}, 404)
        doc = dict(doc)
        # PLAN-35 T08 (section 10.2, "ARIA ... history"): this endpoint had
        # no scope check -- any authenticated ARIA user could pull another
        # organization's revision history by doc_id alone.
        if not document_read_ok(user, doc):
            return JSONResponse({"error": "Document not found"}, 404)
        rows = db.execute(
            "SELECT r.*, u.full_name AS uploaded_by_name "
            "FROM aria_doc_revisions r "
            "LEFT JOIN users u ON r.uploaded_by=u.id "
            "WHERE r.document_id=%s ORDER BY r.created_at DESC",
            (doc["id"],),
        ).fetchall()
    finally:
        db.close()
    return JSONResponse([dict(r) for r in rows])


# -- Document Templates (Branding) -------------------------------------------

@router.get("/templates", response_class=HTMLResponse)
@require_module("aria")
async def templates_page(request: Request):
    """Template management page. Shows retired templates too (management
    view), unlike api_templates_list's picker."""
    user = request.state.user
    scope_sql, scope_params = template_scope_sql(user, include_inactive=True)
    db = get_db()
    try:
        tpls = [dict(r) for r in db.execute(
            "SELECT t.*, u.full_name AS created_by_name "
            "FROM aria_doc_templates t "
            "LEFT JOIN users u ON t.created_by=u.id "
            f"WHERE {scope_sql} "
            "ORDER BY t.is_default DESC, t.name",
            scope_params,
        ).fetchall()]
        from modules.aria.policy_template_service import list_logos
        logos = list_logos(db, user.get("org_id"))
    finally:
        db.close()
    return _aria_render(request, "templates.html", {
        "user": user, "module": "aria", "templates": tpls, "logos": logos,
    }, active_section="templates")


@router.get("/api/templates")
@require_module("aria")
async def api_templates_list(request: Request):
    """List active, in-scope document templates (the apply-template picker;
    retired or out-of-scope templates are not offered)."""
    scope_sql, scope_params = template_scope_sql(request.state.user)
    db = get_db()
    try:
        rows = db.execute(
            "SELECT t.*, u.full_name AS created_by_name "
            "FROM aria_doc_templates t "
            "LEFT JOIN users u ON t.created_by=u.id "
            f"WHERE {scope_sql} "
            "ORDER BY t.is_default DESC, t.name",
            scope_params,
        ).fetchall()
    finally:
        db.close()
    return JSONResponse([dict(r) for r in rows])


@router.post("/api/templates")
@require_capability("aria.policy.create")
async def api_templates_upload(request: Request,
                                file: UploadFile = File(...),
                                name: str = Form(...),
                                description: str = Form(""),
                                doc_type: str = Form("Policy"),
                                is_default: str = Form("0")):
    """Upload a template (.docx). Its design (page, fonts, colours, tables, logo) is read in the isolated worker and
    the template is ready to use at once; none of its text is ever copied into a document."""
    from modules.aria import policy_template_service as tpl_svc
    user = request.state.user
    name, description, doc_type = _s(name), _s(description), _s(doc_type)
    content = await file.read()
    if len(content) > tpl_svc.MAX_TEMPLATE_BYTES:
        return JSONResponse({"error": "Templates can be up to 25 MB."}, 413)

    ext = Path(file.filename or "").suffix.lower()
    if ext != ".docx":
        return JSONResponse({"error": "Templates must be .docx files"}, 400)

    ARIA_TEMPLATE_DIR.mkdir(parents=True, exist_ok=True)
    stored = f"{uuid.uuid4().hex}.docx"
    stored_path = ARIA_TEMPLATE_DIR / stored
    stored_path.write_bytes(content)
    try:
        profile, issues, logos = await asyncio.to_thread(tpl_svc.extract_design, stored_path, file.filename or "")
    except tpl_svc.TemplateDesignError as exc:
        stored_path.unlink(missing_ok=True)
        return JSONResponse({"error": exc.message}, exc.status)

    db = get_db()
    try:
        # Logos found in the template join the organization's library; the first is the template's logo.
        design = tpl_svc.design_columns(db, ARIA_TEMPLATE_DIR, user.get("org_id"), user, name.strip(),
                                        profile, issues, logos)
        # A new default replaces the default of the same document type in the uploader's own organization and
        # unit only; another organization's (or unit's) default is not theirs to clear.
        if is_default == "1":
            db.execute(
                "UPDATE aria_doc_templates SET is_default=0 WHERE doc_type=%s "
                "AND COALESCE(org_id, -1)=COALESCE(%s, -1) "
                "AND COALESCE(business_unit_id, -1)=COALESCE(%s, -1)",
                (doc_type, user.get("org_id"), user.get("business_unit_id")),
            )
        # PLAN-35 T08 (section 10.1, "Template ... Same organization/BU
        # authorization"): without an explicit org/BU, every new template
        # defaulted to org_id NULL -- template_scope_sql's legacy branch --
        # meaning it stayed visible and usable platform-wide forever.
        tid = insert_returning_id(db,
            "INSERT INTO aria_doc_templates "
            "(name, description, doc_type, file_path, file_name, file_size, "
            " is_default, created_by, org_id, business_unit_id, file_sha256, "
            " design_state, profile_json, profile_sha256, profile_issues_json, extractor_version) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (name.strip(), description.strip(), doc_type, stored,
             file.filename, len(content), int(is_default == "1"),
             user["id"], user.get("org_id"), user.get("business_unit_id"),
             hashlib.sha256(content).hexdigest(), design["design_state"], design["profile_json"],
             design["profile_sha256"], design["profile_issues_json"], design["extractor_version"]),
        )
        db.commit()
        log_audit(user, "aria", f"Uploaded template: {name}", "template", tid)
    except Exception:
        stored_path.unlink(missing_ok=True)
        raise
    finally:
        db.close()
    return JSONResponse({"ok": True, "id": tid, "design_state": design["design_state"]}, status_code=201)


def _scoped_template(db, user, tid, *, include_inactive=True):
    scope_sql, scope_params = template_scope_sql(user, include_inactive=include_inactive)
    row = db.execute(
        f"SELECT t.* FROM aria_doc_templates t WHERE t.id=%s AND {scope_sql}",
        (tid, *scope_params),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Template not found")
    return dict(row)


@router.get("/api/templates/{tid}/design")
@require_module("aria")
async def api_template_design(request: Request, tid: int):
    """The template's design profile, its notes and its logo."""
    from modules.aria import policy_template_service as tpl_svc
    db = get_db()
    try:
        row = _scoped_template(db, request.state.user, tid)
    finally:
        db.close()
    return JSONResponse(tpl_svc.design_payload(row))


@router.post("/api/templates/{tid}/extract")
@require_capability("aria.policy.create")
async def api_template_extract(request: Request, tid: int):
    """Read the design of a template uploaded before designs were read. A build reads it too, the first time."""
    from modules.aria import policy_template_service as tpl_svc
    user = request.state.user
    db = get_db()
    try:
        row = _scoped_template(db, user, tid, include_inactive=False)
    finally:
        db.close()
    if row.get("design_state") is not None:
        return JSONResponse({"ok": True, "design_state": row["design_state"]})
    try:
        read = await asyncio.to_thread(tpl_svc.extract_stored, ARIA_TEMPLATE_DIR, row)
    except tpl_svc.TemplateDesignError as exc:
        return JSONResponse({"error": exc.message}, exc.status)
    db = get_db()
    try:
        row = tpl_svc.save_read_design(db, ARIA_TEMPLATE_DIR, row, user, *read)
        db.commit()
        log_audit(user, "aria", f"Read template design: {row['name']}", "template", tid)
    finally:
        db.close()
    return JSONResponse({"ok": True, "design_state": row["design_state"]})


@router.post("/api/templates/{tid}/preview")
@require_capability("aria.policy.create")
async def api_template_preview(request: Request, tid: int):
    """Lay out sample content with the template's design (and logo), to check the look before using it."""
    from modules.aria import policy_template_service as tpl_svc
    user = request.state.user
    db = get_db()
    try:
        row = _scoped_template(db, user, tid, include_inactive=False)
    finally:
        db.close()
    if row.get("design_state") != "ready":
        return JSONResponse({"error": "Read this template's design first."}, 409)
    profile = json.loads(row["profile_json"])
    try:
        logo = tpl_svc.load_logo(ARIA_TEMPLATE_DIR, profile["logo"]["sha256"]) if profile.get("logo") else None
        pdf = await asyncio.to_thread(tpl_svc.render_preview_pdf, profile, logo)
    except tpl_svc.TemplateDesignError as exc:
        return JSONResponse({"error": exc.message}, exc.status)
    rel, digest = tpl_svc.store_preview(ARIA_TEMPLATE_DIR, pdf)
    db = get_db()
    try:
        updated = db.execute(
            "UPDATE aria_doc_templates SET preview_path=%s, preview_sha256=%s, updated_at=CURRENT_TIMESTAMP "
            "WHERE id=%s AND profile_sha256=%s",
            (rel, digest, tid, row["profile_sha256"]),
        )
        if not getattr(updated, "rowcount", 0):
            (ARIA_TEMPLATE_DIR / rel).unlink(missing_ok=True)
            return JSONResponse({"error": "This template changed while the preview was made. Reload."}, 409)
        db.commit()
    finally:
        db.close()
    if row.get("preview_path"):
        (ARIA_TEMPLATE_DIR / row["preview_path"]).unlink(missing_ok=True)
    return JSONResponse({"ok": True})


@router.get("/api/templates/{tid}/preview.pdf")
@require_module("aria")
async def api_template_preview_pdf(request: Request, tid: int):
    from fastapi.responses import FileResponse as FR
    db = get_db()
    try:
        row = _scoped_template(db, request.state.user, tid)
    finally:
        db.close()
    if not row.get("preview_path"):
        raise HTTPException(404, "No preview yet")
    path = (ARIA_TEMPLATE_DIR / row["preview_path"]).resolve()
    if not path.is_relative_to(ARIA_TEMPLATE_DIR.resolve()) or not path.is_file():
        raise HTTPException(404, "Preview missing")
    return FR(str(path), media_type="application/pdf", filename=f"template-{tid}-design-preview.pdf",
              content_disposition_type="attachment")


@router.post("/api/templates/{tid}/logo")
@require_capability("aria.policy.create")
async def api_template_choose_logo(request: Request, tid: int):
    """Give the template one of the organization's logos and say where it goes, or no logo."""
    from modules.aria import policy_template_service as tpl_svc
    user = request.state.user
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "Send sha256 (or null for no logo), header and cover."}, 400)
    sha = body.get("sha256")
    if sha is not None and not isinstance(sha, str):
        return JSONResponse({"error": "Choose one of your organization's logos."}, 400)
    db = get_db()
    try:
        row = _scoped_template(db, user, tid, include_inactive=False)
        try:
            profile = tpl_svc.choose_logo(db, row, sha or None, body.get("header") is True, body.get("cover") is True)
        except tpl_svc.TemplateDesignError as exc:
            return JSONResponse({"error": exc.message}, exc.status)
        db.commit()
        action = f"Chose logo {sha[:12]}" if sha else "Removed the logo"
        log_audit(user, "aria", f"{action} for template: {row['name']}", "template", tid)
    finally:
        db.close()
    return JSONResponse({"ok": True, "logo": profile.get("logo")})


# -- Organization logo library (D10) ------------------------------------------

@router.get("/api/logos")
@require_module("aria")
async def api_logos_list(request: Request):
    """The organization's logos, for anyone in it."""
    from modules.aria import policy_template_service as tpl_svc
    db = get_db()
    try:
        return JSONResponse(tpl_svc.list_logos(db, request.state.user.get("org_id")))
    finally:
        db.close()


@router.get("/api/logos/{sha256}.png")
@require_module("aria")
async def api_logo_image(request: Request, sha256: str):
    """A logo picture, served only to members of an organization whose library holds it."""
    from modules.aria import policy_template_service as tpl_svc
    from fastapi.responses import Response
    db = get_db()
    try:
        visible = tpl_svc.logo_visible(db, request.state.user.get("org_id"), sha256)
    finally:
        db.close()
    if not visible:
        raise HTTPException(404, "Logo not found")
    try:
        data = tpl_svc.load_logo(ARIA_TEMPLATE_DIR, sha256)
    except tpl_svc.TemplateDesignError:
        raise HTTPException(404, "Logo not found") from None
    return Response(data, media_type="image/png", headers={"Cache-Control": "private, no-store",
                                                            "X-Content-Type-Options": "nosniff"})


@router.post("/api/logos")
@require_capability("aria.policy.create")
async def api_logos_upload(request: Request, file: UploadFile = File(...), name: str = Form("")):
    """Add a PNG, JPEG or GIF logo to the organization's library. It is re-encoded with the same bounded decoder
    (2 MB, 2 megapixels) the policy cover logo uses, so only clean pixels are kept."""
    from modules.aria import policy_template_service as tpl_svc
    from modules.aria.policy_template_profile import normalize_logo
    user = request.state.user
    raw = await file.read(2 * 1024 * 1024 + 1)
    png = await asyncio.to_thread(normalize_logo, raw)
    label = _s(name).strip() or Path(file.filename or "").stem[:120] or "Logo"
    db = get_db()
    try:
        try:
            logo = tpl_svc.add_logo(db, ARIA_TEMPLATE_DIR, user.get("org_id"), user, png, _s(label))
        except tpl_svc.TemplateDesignError as exc:
            return JSONResponse({"error": exc.message}, exc.status)
        db.commit()
        log_audit(user, "aria", f"Added logo: {logo['name']}", "logo", logo["id"])
    finally:
        db.close()
    return JSONResponse({"ok": True, "logo": logo}, status_code=201)


@router.delete("/api/logos/{logo_id}")
@require_capability("aria.policy.create")
async def api_logos_remove(request: Request, logo_id: int):
    """Remove a logo from the library and from the organization's templates that use it (D11)."""
    from modules.aria import policy_template_service as tpl_svc
    user = request.state.user
    db = get_db()
    try:
        try:
            logo, changed = tpl_svc.remove_logo(db, user.get("org_id"), logo_id)
        except tpl_svc.TemplateDesignError as exc:
            return JSONResponse({"error": exc.message}, exc.status)
        db.commit()
        log_audit(user, "aria", f"Removed logo: {logo['name']} (taken off {changed} template(s))", "logo", logo_id)
    finally:
        db.close()
    return JSONResponse({"ok": True, "templates_changed": changed})


@router.delete("/api/templates/{tid}")
@require_capability("aria.policy.delete")
async def api_templates_delete(request: Request, tid: int):
    """Retire a branding template (soft; the file and row are kept so
    documents that already reference this template_id keep their history
    and can still be re-downloaded)."""
    user = request.state.user
    db = get_db()
    try:
        # PLAN-35 T08 (section 10.1): this route had no scope check at all
        # (any user holding aria.policy.delete could remove any
        # organization's template) and hard-deleted the row and file even
        # though existing documents may still reference this template_id
        # for their own history.
        _tpl_scope_sql, _tpl_scope_params = template_scope_sql(user, include_inactive=True)
        row = db.execute(
            f"SELECT t.id FROM aria_doc_templates t WHERE t.id=%s AND {_tpl_scope_sql}",
            (tid, *_tpl_scope_params),
        ).fetchone()
        if not row:
            return JSONResponse({"error": "Template not found"}, 404)
        db.execute("UPDATE aria_doc_templates SET is_active=0 WHERE id=%s", (tid,))
        db.commit()
        log_audit(user, "aria", f"Retired template #{tid}", "template", tid)
    finally:
        db.close()
    return JSONResponse({"ok": True})


@router.get("/api/templates/{tid}/download")
@require_module("aria")
async def api_templates_download(request: Request, tid: int):
    """Download a template file."""
    from fastapi.responses import FileResponse as FR
    # PLAN-35 T08 (section 10.1): this route had no scope check at all.
    _tpl_scope_sql, _tpl_scope_params = template_scope_sql(request.state.user, include_inactive=True)
    db = get_db()
    try:
        row = db.execute(
            f"SELECT t.file_path, t.file_name FROM aria_doc_templates t "
            f"WHERE t.id=%s AND {_tpl_scope_sql}",
            (tid, *_tpl_scope_params),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Template not found")
    finally:
        db.close()
    # PLAN-35 T08: resolve + is_relative_to, not a string prefix check (see
    # the identical fix in download_document).
    fp = (ARIA_TEMPLATE_DIR / row["file_path"]).resolve()
    if not fp.is_relative_to(ARIA_TEMPLATE_DIR.resolve()):
        raise HTTPException(403, "Access denied")
    if not fp.exists():
        raise HTTPException(404, "Template file missing")
    return FR(str(fp), filename=row["file_name"],
              media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document")


# -- Apply Branding Template to Document ------------------------------------

@router.post("/documents/{doc_id}/apply-template")
@require_capability("aria.policy.edit_own", "aria.policy.edit_any")
async def apply_template_to_document(request: Request, doc_id: str,
                                      template_id: int = Form(...)):
    """Apply a branding template to the uploaded document revision."""
    user = request.state.user
    db = get_db()
    try:
        doc = db.execute("SELECT * FROM aria_documents WHERE doc_id=%s", (doc_id,)).fetchone()
        if not doc:
            return JSONResponse({"error": "Document not found"}, 404)
        doc = dict(doc)
        # PLAN-35 T08: this route had no org/BU scope check at all.
        from modules.aria.policy_access import document_read_ok, document_edit_ok
        if not document_read_ok(user, doc):
            return JSONResponse({"error": "Document not found"}, 404)
        # Unscoped legacy rows can be read for migration, but that does not
        # grant another organization the right to rewrite their artifact.
        if doc.get("org_id") is None and doc.get("owner_user_id") != user.get("id") and not user.get("is_super_admin"):
            return JSONResponse({"error": "Document not found"}, 404)
        if not document_edit_ok(user, doc):
            return JSONResponse({"error": "Document not found"}, 404)

        # PLAN-35 T08 (section 10.1): "Apply template | For managed
        # records, operate only on an editable draft/candidate creation
        # flow. Never rebrand approved/pending files in place." Managed
        # documents brand through build_draft; this endpoint would
        # otherwise silently rewrite an approved document's branded file.
        if doc.get("policy_workflow_managed"):
            return JSONResponse({
                "error": "This document is managed by the policy workflow. "
                         "Build a draft with the chosen template instead of applying one directly.",
            }, 409)

        # A released or pending legacy file must keep its exact artifact.
        # Rebranding it requires a new draft/revision with its own review.
        if (doc.get("status") or "").casefold() != "draft":
            return JSONResponse({
                "error": "Only draft documents can be restyled directly. Start a new draft before review to change branding.",
            }, 409)

        if not doc.get("file_path"):
            return JSONResponse({"error": "No uploaded file to apply template to"}, 400)

        # PLAN-35 T08: the template lookup itself had no scope check, so a
        # legacy document owner could apply another organization's private
        # branding template (and its logo) to their own document.
        _tpl_scope_sql, _tpl_scope_params = template_scope_sql(user)
        tpl = db.execute(
            f"SELECT * FROM aria_doc_templates t WHERE t.id=%s AND {_tpl_scope_sql}",
            (template_id, *_tpl_scope_params),
        ).fetchone()
        if not tpl:
            return JSONResponse({"error": "Template not found"}, 404)
        tpl = dict(tpl)

        # The template's design restyles the document's own pages; the template file is not opened and none of its
        # text is added (plans/2026-11-aria-template-build-ledger.md, D8).
        from modules.aria import policy_template_service as tpl_svc
        from modules.aria.policy_workflow_service import PolicyWorkflowError, template_profile
        from modules.aria.policy_design_renderer import apply_profile
        if not tpl.get("design_state"):
            try:
                read = await asyncio.to_thread(tpl_svc.extract_stored, ARIA_TEMPLATE_DIR, tpl)
            except tpl_svc.TemplateDesignError as exc:
                return JSONResponse({"error": exc.message}, exc.status)
            tpl = tpl_svc.save_read_design(db, ARIA_TEMPLATE_DIR, tpl, user, *read)
            db.commit()
        try:
            profile = template_profile(tpl)
        except PolicyWorkflowError as exc:
            return JSONResponse({"error": exc.message}, 409)
        source_path = (ARIA_UPLOAD_DIR / doc["file_path"]).resolve()
        if not source_path.is_relative_to(ARIA_UPLOAD_DIR.resolve()) or not source_path.exists():
            return JSONResponse({"error": "Source document file missing"}, 404)
        if source_path.suffix.lower() != ".docx":
            return JSONResponse({"error": "A template design can be applied to Word documents only."}, 400)

        branded_name = f"branded_{uuid.uuid4().hex}.docx"
        branded_path = ARIA_UPLOAD_DIR / branded_name
        try:
            logo = tpl_svc.load_logo(ARIA_TEMPLATE_DIR, profile["logo"]["sha256"]) if profile.get("logo") else None
        except tpl_svc.TemplateDesignError as exc:
            return JSONResponse({"error": exc.message}, exc.status)
        try:
            from docx import Document as _Docx
            from modules.aria.policy_design_renderer import add_header_logo
            restyled = _Docx(str(source_path))
            apply_profile(restyled, profile)
            # The document keeps its own header when it has one; an empty header gets the template's logo.
            if logo and not any(p.text.strip() or p.runs for s in restyled.sections for p in s.header.paragraphs):
                add_header_logo(restyled, {**profile, "header": {"show_title": False}}, logo)
            restyled.save(str(branded_path))
        except Exception:
            branded_path.unlink(missing_ok=True)
            return JSONResponse({"error": "The design could not be applied to this document."}, 422)

        # Approval, ownership or scope may change while the DOCX is rendered.
        # Recheck the state in the write itself so a reviewed artifact cannot
        # be replaced after the earlier read.
        scope_checks = []
        scope_params = []
        for column in ("org_id", "business_unit_id", "owner_user_id"):
            if doc.get(column) is None:
                scope_checks.append(f"AND {column} IS NULL")
            else:
                scope_checks.append(f"AND {column}=%s")
                scope_params.append(doc[column])
        updated = db.execute(
            "UPDATE aria_documents SET "
            "branded_file_path=%s, template_id=%s, updated_at=CURRENT_TIMESTAMP "
            "WHERE doc_id=%s AND LOWER(status)='draft' AND COALESCE(policy_workflow_managed,0)=0 "
            + " ".join(scope_checks),
            (branded_name, template_id, doc_id, *scope_params),
        )
        if updated.rowcount != 1:
            branded_path.unlink(missing_ok=True)
            return JSONResponse({"error": "The document changed while the template was being applied. Reload and try again."}, 409)
        db.commit()
        log_audit(user, "aria",
                  f"Applied template '{tpl['name']}' to {doc_id}",
                  "document", doc["id"], doc_id)
    finally:
        db.close()

    return JSONResponse({"ok": True, "branded_file": branded_name})


# -- Risks --------------------------------------------------------------------

@router.get("/risks", response_class=HTMLResponse)
@require_module("aria")
async def risks_page(request: Request):
    user = request.state.user
    db = get_db()
    try:
        risks = db.execute(
            "SELECT * FROM aria_risks ORDER BY (likelihood * impact) DESC"
        ).fetchall()
    finally:
        db.close()
    return _aria_render(request, "risks.html", {
        "user": user, "module": "aria", "risks": risks,
    }, active_section="risks")


@router.post("/risks/add")
@require_module("aria")
async def add_risk(request: Request,
                   framework: str = Form(...),
                   control_ref: str = Form(""),
                   description: str = Form(...),
                   category: str = Form(""),
                   likelihood: int = Form(3),
                   impact: int = Form(3),
                   owner: str = Form(""),
                   mitigation: str = Form("")):
    user = request.state.user
    framework, control_ref, description, category, owner, mitigation = (
        _s(framework), _s(control_ref), _s(description), _s(category), _s(owner), _s(mitigation)
    )
    if not has_capability(user, "aria.risk.add"):
        return JSONResponse(
            {"error": "You do not have permission to add risks."}, 403
        )
    db = get_db()
    try:
        count = db.execute("SELECT COUNT(*) FROM aria_risks").fetchone()[0]
        risk_id = "RISK-%04d" % (count + 1)
        new_id = insert_returning_id(db,"""
            INSERT INTO aria_risks
            (risk_id, framework, control_ref, description, category,
             likelihood, impact, owner, mitigation, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'Open')
        """, (risk_id, framework, control_ref, description, category,
              likelihood, impact, owner, mitigation))
        db.commit()
        log_audit(user, "aria", "Added risk " + risk_id,
                  "risk", 0, risk_id)

        # Emit risk created event
        emit(
            ARIA_RISK_CREATED,
            source_module="aria",
            entity_type="risk",
            entity_id=new_id,
            payload={
                "risk_id": risk_id, "description": description,
                "category": category, "framework": framework,
                "control_ref": control_ref,
                "likelihood": likelihood, "impact": impact,
                "risk_score": likelihood * impact,
            },
            user_id=user["id"],
        )
    finally:
        db.close()
    return JSONResponse({"ok": True, "risk_id": risk_id})


# -- Risk Update (status/owner/mitigation) -----------------------------------

@router.post("/risks/update/{risk_id}")
@require_module("aria")
async def update_risk(request: Request, risk_id: int,
                      status: str = Form(None),
                      owner: str = Form(None),
                      mitigation: str = Form(None),
                      likelihood: int = Form(None),
                      impact: int = Form(None)):
    user = request.state.user
    status, owner, mitigation = _s(status), _s(owner), _s(mitigation)
    if not has_capability(user, "aria.risk.add"):
        return JSONResponse({"error": "Insufficient permission."}, 403)
    db = get_db()
    try:
        old = db.execute("SELECT * FROM aria_risks WHERE id=%s", (risk_id,)).fetchone()
        if not old:
            return JSONResponse({"error": "Risk not found"}, 404)
        updates, params = [], []
        for field, val in [
            ("status", status), ("owner", owner),
            ("mitigation", mitigation), ("likelihood", likelihood), ("impact", impact),
        ]:
            if val is not None:
                updates.append(field + "=%s")
                params.append(val)
        if updates:
            params.append(risk_id)
            db.execute("UPDATE aria_risks SET " + ", ".join(updates) + " WHERE id=%s", params)
            db.commit()
            _publish_form_change(db, "risk", risk_id, dict(old))
            log_audit(user, "aria", f"Updated risk #{risk_id} status={status}",
                      "risk", risk_id, old["risk_id"])

            # Emit escalation event when risk status changes to 'Escalated'
            old_status = old["status"] or ""
            if status == "Escalated" and old_status != "Escalated":
                emit(
                    ARIA_RISK_ESCALATED,
                    source_module="aria",
                    entity_type="risk",
                    entity_id=risk_id,
                    payload={
                        "risk_id": old["risk_id"],
                        "description": old["description"],
                        "category": old["category"],
                        "framework": old["framework"],
                        "control_ref": old["control_ref"],
                        "likelihood": likelihood if likelihood is not None else old["likelihood"],
                        "impact": impact if impact is not None else old["impact"],
                        "owner": owner or old["owner"],
                    },
                    user_id=user["id"],
                )
    finally:
        db.close()
    return JSONResponse({"ok": True})


# -- Cross-Framework Mapping (IMS) --------------------------------------------

@router.get("/mapping", response_class=HTMLResponse)
@require_module("aria")
async def mapping_page(request: Request):
    user = request.state.user
    db = get_db()
    try:
        # Active frameworks for the selector
        active_frameworks = db.execute(
            "SELECT id, name, color FROM frameworks WHERE is_active=1 ORDER BY name"
        ).fetchall()
    finally:
        db.close()
    return _aria_render(request, "mapping.html", {
        "user": user, "module": "aria",
        "can_review_mapping": has_capability(user, "aria.control.update_any"),
        "frameworks": [{**dict(r), "color": safe_framework_color(r["color"])} for r in active_frameworks],
        # Legacy static mapping kept for display-only fallback
        "static_mapping": CROSS_MAPPING,
        "framework_names": FRAMEWORK_NAMES,
    }, active_section="mapping")


@router.get("/api/control-mappings")
@require_module("aria")
async def api_list_control_mappings(request: Request):
    """List all control mappings, optionally filtered by framework pair."""
    fw1 = request.query_params.get("fw1")
    fw2 = request.query_params.get("fw2")
    db = get_db()
    try:
        where = ""
        params: list = []
        if fw1 and fw2:
            where = ("WHERE (m.source_framework_id=%s AND m.target_framework_id=%s) "
                     "OR (m.source_framework_id=%s AND m.target_framework_id=%s)")
            params = [fw1, fw2, fw2, fw1]
        elif fw1:
            where = "WHERE m.source_framework_id=%s OR m.target_framework_id=%s"
            params = [fw1, fw1]

        rows = db.execute(f"""
            SELECT m.id, m.mapping_type, m.notes, m.confidence, m.created_at, m.created_by,
                   sf.id AS source_fw_id, sf.name AS source_fw_name,
                   sc.id AS source_ctrl_id, sc.ref AS source_ref, sc.name AS source_name,
                   tf.id AS target_fw_id, tf.name AS target_fw_name,
                   tc.id AS target_ctrl_id, tc.ref AS target_ref, tc.name AS target_name
            FROM aria_control_mappings m
            JOIN frameworks sf ON sf.id = m.source_framework_id
            JOIN controls   sc ON sc.id = m.source_control_id
            JOIN frameworks tf ON tf.id = m.target_framework_id
            JOIN controls   tc ON tc.id = m.target_control_id
            {where}
            ORDER BY sf.name, sc.ref
        """, params).fetchall()
    finally:
        db.close()
    return JSONResponse({"items": [dict(r) for r in rows]})


@router.get("/api/control-mappings/frameworks/{fw_id}/controls")
@require_module("aria")
async def api_framework_controls(request: Request, fw_id: int):
    """Return controls for a given framework (for the mapping UI dropdowns)."""
    db = get_db()
    try:
        rows = db.execute(
            "SELECT id, ref, name, category FROM controls WHERE framework_id=%s ORDER BY ref",
            (fw_id,)
        ).fetchall()
    finally:
        db.close()
    return JSONResponse({"items": [dict(r) for r in rows]})


@router.post("/api/control-mappings")
@require_module("aria")
async def api_create_control_mapping(request: Request):
    """Create a new cross-framework control mapping."""
    user = request.state.user
    if not has_capability(user, "aria.control.update_any"):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    from core.sanitize import sanitize_dict as _sd
    try:
        body = _sd(await request.json())
    except Exception:
        body = {}
    source_ctrl_id = body.get("source_control_id")
    target_ctrl_id = body.get("target_control_id")
    mapping_type   = body.get("mapping_type", "equivalent")
    notes          = body.get("notes", "")

    if mapping_type not in ("equivalent", "related", "covers", "partial"):
        return JSONResponse({"error": "Invalid mapping type"}, status_code=400)
    if not source_ctrl_id or not target_ctrl_id:
        return JSONResponse({"ok": False, "error": "source_control_id and target_control_id are required"}, status_code=400)
    if source_ctrl_id == target_ctrl_id:
        return JSONResponse({"ok": False, "error": "Cannot map a control to itself"}, status_code=400)

    db = get_db()
    try:
        # Look up framework IDs from control IDs
        src = db.execute("SELECT id, framework_id FROM controls WHERE id=%s", (source_ctrl_id,)).fetchone()
        tgt = db.execute("SELECT id, framework_id FROM controls WHERE id=%s", (target_ctrl_id,)).fetchone()
        if not src or not tgt:
            return JSONResponse({"ok": False, "error": "One or both controls not found"}, status_code=404)
        if src["framework_id"] == tgt["framework_id"]:
            return JSONResponse({"ok": False, "error": "Both controls belong to the same framework, cross-framework mapping only"}, status_code=400)

        new_id = insert_returning_id(db,"""
            INSERT INTO aria_control_mappings
            (source_framework_id, source_control_id, target_framework_id, target_control_id,
             mapping_type, notes, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING
        """, (src["framework_id"], source_ctrl_id,
              tgt["framework_id"], target_ctrl_id,
              mapping_type, notes, user["id"]))
        db.commit()
        if new_id is None:
            # ON CONFLICT DO NOTHING fired, mapping already exists
            existing = db.execute(
                "SELECT id FROM aria_control_mappings WHERE source_control_id=%s AND target_control_id=%s",
                (source_ctrl_id, target_ctrl_id)
            ).fetchone()
            return JSONResponse({"ok": True, "id": existing["id"] if existing else None, "already_existed": True})
    finally:
        db.close()
    return JSONResponse({"ok": True, "id": new_id})


@router.delete("/api/control-mappings/{mapping_id}")
@require_module("aria")
async def api_delete_control_mapping(request: Request, mapping_id: int):
    """Delete a control mapping by ID."""
    if not has_capability(request.state.user, "aria.control.update_any"):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    db = get_db()
    try:
        db.execute("DELETE FROM aria_control_mappings WHERE id=%s", (mapping_id,))
        db.commit()
    finally:
        db.close()
    return JSONResponse({"ok": True})


@router.post("/api/control-mappings/{mapping_id}/review")
@require_module("aria")
async def api_review_control_mapping(request: Request, mapping_id: int):
    """A second specialist accepts or rejects a proposed mapping before IMS uses it."""
    user = request.state.user
    if not has_capability(user, "aria.control.update_any"):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid request body"}, status_code=400)
    decision = body.get("decision") if isinstance(body, dict) else None
    reason = str(body.get("reason") or "").strip() if isinstance(body, dict) else ""
    if decision not in ("accept", "reject") or not 10 <= len(reason) <= 500:
        return JSONResponse({"error": "Choose accept or reject and give a reason of 10 to 500 characters"},
                            status_code=400)
    db = get_db()
    try:
        row = db.execute("SELECT mapping_type,notes,created_by FROM aria_control_mappings WHERE id=%s",
                         (mapping_id,)).fetchone()
        if row is None:
            return JSONResponse({"error": "Mapping not found"}, status_code=404)
        if row["mapping_type"] != "proposed":
            return JSONResponse({"error": "Mapping is no longer awaiting review"}, status_code=409)
        if row["created_by"] == user["id"]:
            return JSONResponse({"error": "The proposer cannot review this mapping"}, status_code=403)
        try:
            proposal = json.loads(row["notes"] or "{}")
        except (TypeError, ValueError):
            return JSONResponse({"error": "Mapping proposal is invalid"}, status_code=409)
        suggested = proposal.get("suggested_type")
        if suggested not in ("equivalent", "related"):
            return JSONResponse({"error": "Mapping proposal is invalid"}, status_code=409)
        proposal.update({"decision": decision, "reason": reason, "reviewed_by": user["id"],
                         "reviewed_at": utcnow().isoformat()})
        changed = db.execute(
            "UPDATE aria_control_mappings SET mapping_type=%s,notes=%s "
            "WHERE id=%s AND mapping_type='proposed'",
            (suggested if decision == "accept" else "rejected", json.dumps(proposal), mapping_id),
        ).rowcount
        if changed != 1:
            return JSONResponse({"error": "Mapping changed during review"}, status_code=409)
        db.commit()
    finally:
        db.close()
    log_audit(user, "aria", "control_mapping_review", "control_mapping", mapping_id,
              f"decision={decision}")
    return JSONResponse({"ok": True, "decision": decision})


@router.post("/api/control-mappings/auto-generate")
@require_module("aria")
async def api_auto_generate_mappings(request: Request):
    """Automatically generate control mappings across selected frameworks.

    Body: {"framework_ids": [1, 4, 7], "use_ai": true}
    Returns: {"ok": true, "created": N, "skipped": M, "ai_calls": K}
    """
    try:
        user = request.state.user
        if not has_capability(user, "aria.control.update_any"):
            return JSONResponse({"ok": False, "error": "Forbidden"}, status_code=403)
        try:
            from core.sanitize import sanitize_dict as _sd
            body = _sd(await request.json())
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid request body"}, status_code=400)
        fw_ids = body.get("framework_ids", [])
        use_ai = bool(body.get("use_ai", False))

        if len(fw_ids) < 2:
            return JSONResponse({"ok": False, "error": "Select at least 2 frameworks"}, status_code=400)
        if len(fw_ids) > 6:
            return JSONResponse({"ok": False, "error": "Maximum 6 frameworks per run"}, status_code=400)
        if use_ai and not check_ai_rate_limit(str(user["id"])):
            return JSONResponse({"ok": False, "error": "AI rate limit exceeded. Maximum 60 requests per hour."}, status_code=429)
        if use_ai:
            record_ai_call(str(user["id"]))

        from core.auto_mapper import run_auto_mapping
        db = get_db()
        try:
            result = await run_auto_mapping(
                framework_ids=[int(f) for f in fw_ids],
                user_id=user["id"],
                db=db,
                use_ai=use_ai,
            )
        finally:
            db.close()
        return JSONResponse({"ok": True, **result})
    except Exception as exc:
        log.exception("auto-generate failed: %s", exc)
        return JSONResponse({"ok": False, "error": "Auto-generation failed"}, status_code=500)


@router.get("/api/control-mappings/ims-status")
@require_module("aria")
async def api_ims_status(request: Request):
    """Return IMS classification for all controls across the given frameworks.

    Query param: fw_ids=1,2,3
    Returns three sections: integrated, partial, unique, each a list of control dicts.
    """
    _empty = {"integrated": [], "partial": [], "unique": [], "fw_ids": [], "stats": {
        "total": 0, "integrated": 0, "partial": 0, "unique": 0, "effort_saved_pct": 0}}
    try:
        fw_ids_param = request.query_params.get("fw_ids", "")
        try:
            fw_ids = [int(x) for x in fw_ids_param.split(",") if x.strip().isdigit()]
        except ValueError:
            fw_ids = []

        if len(fw_ids) < 2:
            return JSONResponse({**_empty, "fw_ids": fw_ids})

        # Pre-seed curated mappings from official standard annexes
        try:
            from seeds.framework_controls import seed_curated_mappings
            seed_curated_mappings()
        except Exception:
            pass

        db = get_db()
        try:
            placeholders = ",".join(["%s"] * len(fw_ids))
            rows = db.execute(
                f"SELECT c.id, c.framework_id, c.ref, c.name, c.description, c.category, "
                f"       f.name AS fw_name, f.color AS fw_color "
                f"FROM controls c JOIN frameworks f ON f.id=c.framework_id "
                f"WHERE c.framework_id IN ({placeholders}) ORDER BY f.name, c.ref",
                fw_ids,
            ).fetchall()
            controls = [{**dict(r), "fw_color": safe_framework_color(r["fw_color"])} for r in rows]

            from core.auto_mapper import get_ims_status_bulk
            statuses = get_ims_status_bulk(controls, fw_ids, db)

            doc_refs = set()
            try:
                _scope_sql, _scope_params = document_scope_sql(request.state.user)
                doc_rows = db.execute(
                    f"SELECT DISTINCT framework, control_ref FROM aria_documents "
                    f"WHERE {_scope_sql}",
                    _scope_params
                ).fetchall()
                for dr in doc_rows:
                    doc_refs.add((dr["framework"], dr["control_ref"]))
            except Exception:
                swallowed("api_ims_status (aria_documents)")
        finally:
            db.close()

        integrated, partial, unique = [], [], []
        for ctrl in controls:
            st = statuses.get(ctrl["id"], {})
            ctrl["ims_status"]      = st.get("status", "unique")
            ctrl["mapped_fw_ids"]   = st.get("mapped_fw_ids", [])
            ctrl["mapped_fw_names"] = st.get("mapped_fw_names", [])
            ctrl["has_doc"] = (ctrl.get("fw_name", ""), ctrl.get("ref", "")) in doc_refs
            if ctrl["ims_status"] == "integrated":
                integrated.append(ctrl)
            elif ctrl["ims_status"] == "partial":
                partial.append(ctrl)
            else:
                unique.append(ctrl)

        return JSONResponse({
            "integrated": integrated,
            "partial":    partial,
            "unique":     unique,
            "fw_ids":     fw_ids,
            "stats": {
                "total":      len(controls),
                "integrated": len(integrated),
                "partial":    len(partial),
                "unique":     len(unique),
                "effort_saved_pct": (
                    round((len(integrated) * 100) / len(controls) / 2) if controls else 0
                ),
            },
        })
    except Exception as exc:
        log.exception("ims-status failed: %s", exc)
        return JSONResponse({**_empty, "error": "IMS status check failed"}, status_code=500)


# -- Excel Export -------------------------------------------------------------

@router.get("/export/excel")
@require_module("aria")
async def export_excel(request: Request):
    """The controls register of every active framework as a workbook: a cover, a summary with charts, one sheet per framework."""
    from fastapi.responses import Response
    from starlette.concurrency import run_in_threadpool
    from core.report_kit import identity
    from core.report_kit.identity import download_headers
    from core.report_kit.render_xlsx import render_xlsx
    from modules.aria.export_report import controls_report

    user = request.state.user
    db = get_db()
    try:
        org = db.execute("SELECT name FROM organizations WHERE id = %s", (user.get("org_id"),)).fetchone()
        report = controls_report(db, user, org["name"] if org else "")
    finally:
        db.close()
    body = await run_in_threadpool(render_xlsx, report)
    log_audit(user, "aria", "Exported the controls register to Excel")
    name = identity.safe_filename("ThemisIQ_Governance_controls_register", "xlsx", when=report.meta.generated_at)
    return Response(body, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers=download_headers(name))


# -- Audit Log (ARIA-scoped) -------------------------------------------------

@router.get("/audit-log", response_class=HTMLResponse)
@require_module("aria")
async def audit_log_page(request: Request):
    user = request.state.user
    db = get_db()
    try:
        logs = db.execute("""
            SELECT al.*, u.full_name FROM audit_log al
            LEFT JOIN users u ON al.user_id = u.id
            WHERE al.module = 'aria'
            ORDER BY al.created_at DESC LIMIT 200
        """).fetchall()
    finally:
        db.close()
    return _aria_render(request, "audit_log.html", {
        "user": user, "module": "aria", "logs": logs,
    }, active_section="audit-log")


# -- AI Generator -------------------------------------------------------------

@router.get("/ai-generator", response_class=HTMLResponse)
@require_module("aria")
async def ai_generator_page(request: Request):
    user = request.state.user
    db = get_db()
    try:
        frameworks = db.execute(
            "SELECT * FROM frameworks WHERE is_active = 1 ORDER BY name"
        ).fetchall()
        log.info("AI-Generator: %d active frameworks found", len(frameworks))

        # Import seed data once for this request
        try:
            from seeds.framework_controls import FRAMEWORK_CONTROLS
        except Exception as imp_err:
            log.exception("Cannot import FRAMEWORK_CONTROLS: %s", imp_err)
            FRAMEWORK_CONTROLS = {}

        # Pre-load ALL controls for active frameworks
        controls_by_fw = {}
        for fw in frameworks:
            fw_id = fw["id"]
            fw_name = fw["name"]

            ctrls = db.execute(
                "SELECT id, ref, name, description, doc_type, status "
                "FROM controls WHERE framework_id=%s ORDER BY ref",
                (fw_id,),
            ).fetchall()
            log.info("  Framework '%s' (id=%s): %d controls",
                     fw_name, fw_id, len(ctrls))

            # Lazy-seed if empty, try exact match, then partial match
            if not ctrls:
                seed_data = FRAMEWORK_CONTROLS.get(fw_name)
                if not seed_data:
                    # Try partial/case-insensitive match
                    fw_lower = fw_name.lower()
                    for key, data in FRAMEWORK_CONTROLS.items():
                        if (key.lower() in fw_lower
                                or fw_lower in key.lower()):
                            seed_data = data
                            log.info("  Partial match: '%s' → '%s'",
                                     fw_name, key)
                            break

                if seed_data:
                    log.info("  Lazy-seeding %d controls for '%s'",
                             len(seed_data), fw_name)
                    inserted = 0
                    for ctrl in seed_data:
                        try:
                            changed = db.execute(
                                "INSERT INTO controls "
                                "(framework_id, ref, name, description, "
                                "category, doc_type, priority, last_updated)"
                                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                                (
                                    fw_id,
                                    ctrl.get("ref", ""),
                                    ctrl.get("name", ""),
                                    ctrl.get("description", ""),
                                    ctrl.get("category", ""),
                                    ctrl.get("doc_type", "Policy"),
                                    ctrl.get("priority", "High"),
                                    utcnow().isoformat(),
                                ),
                            )
                            inserted += max(changed.rowcount, 0)
                        except Exception as ins_err:
                            log.warning("  Insert failed ref=%s: %s",
                                        ctrl.get("ref"), ins_err)
                    log.info("  Inserted %d controls", inserted)

                    # Update framework total
                    db.execute(
                        "UPDATE frameworks SET total_controls = "
                        "(SELECT COUNT(*) FROM controls "
                        "WHERE framework_id = %s) WHERE id = %s",
                        (fw_id, fw_id),
                    )
                    final_total = db.execute(
                        "SELECT total_controls FROM frameworks WHERE id=%s", (fw_id,),
                    ).fetchone()[0]
                    from modules.governance.change_signals import publish_record_change
                    publish_record_change(db, ("aria", "framework"), fw_id,
                                          {"total_controls": fw["total_controls"]},
                                          {"total_controls": final_total},
                                          kind="framework_controls_imported")
                    db.commit()

                    # Re-fetch
                    ctrls = db.execute(
                        "SELECT id, ref, name, description, "
                        "doc_type, status "
                        "FROM controls WHERE framework_id=%s "
                        "ORDER BY ref",
                        (fw_id,),
                    ).fetchall()
                    log.info("  After seeding: %d controls", len(ctrls))
                else:
                    log.warning("  No seed data found for '%s'. "
                                "Available keys: %s",
                                fw_name, list(FRAMEWORK_CONTROLS.keys()))

            controls_by_fw[str(fw_id)] = [dict(c) for c in ctrls]

        total_controls = sum(len(v) for v in controls_by_fw.values())
        log.info("AI-Generator: total %d controls across %d frameworks",
                 total_controls, len(controls_by_fw))
    finally:
        db.close()

    # ── Document stats & recent docs ──────────────────────────────────────────
    # PLAN-35 T08 (section 10.2: "Generator recent documents/stats"): none
    # of these queries were scoped -- "recent_docs" in particular showed
    # every organization's 5 most recently updated policy titles to anyone
    # who opened this page.
    _gen_scope_sql, _gen_scope_params = document_scope_sql(user)
    db3 = get_db()
    try:
        doc_rows = db3.execute(
            f"SELECT framework, COUNT(*) as cnt FROM aria_documents "
            f"WHERE {_gen_scope_sql} GROUP BY framework",
            _gen_scope_params
        ).fetchall()
        docs_by_fw_map = {r["framework"]: r["cnt"] for r in doc_rows}
        total_docs = sum(docs_by_fw_map.values())

        controls_with_docs = db3.execute(
            f"SELECT COUNT(DISTINCT control_ref || '|' || framework) FROM aria_documents "
            f"WHERE {_gen_scope_sql}",
            _gen_scope_params
        ).fetchone()[0]

        recent_docs = [dict(r) for r in db3.execute(
            f"SELECT doc_id, title, framework, doc_type, control_ref, updated_at "
            f"FROM aria_documents WHERE {_gen_scope_sql} ORDER BY updated_at DESC LIMIT 5",
            _gen_scope_params
        ).fetchall()]

        # A document saved without a framework or control (an imported policy, for one) covers no control; the count
        # above skips it the same way (NULL in the concatenation).
        doc_ctrl_ref_set = [
            r["framework"] + "|" + r["control_ref"]
            for r in db3.execute(
                f"SELECT DISTINCT framework, control_ref FROM aria_documents "
                f"WHERE ({_gen_scope_sql}) AND framework IS NOT NULL AND control_ref IS NOT NULL",
                _gen_scope_params
            ).fetchall()
        ]
    finally:
        db3.close()

    # ── AI provider label ──────────────────────────────────────────────────────
    _provider_key = (settings.AI_PROVIDER or "anthropic").lower()
    _ollama_model = getattr(settings, "OLLAMA_MODEL", "llama3.2")
    _openrouter_model = getattr(
        settings, "OPENROUTER_MODEL", "z-ai/glm-5.3-flash"
    )
    ai_provider_label = {
        "anthropic":       "Claude (Anthropic)",
        "openrouter":      f"OpenRouter · {_openrouter_model}",
        "openai":          f"GPT-4o (OpenAI)",
        "deepseek":        "DeepSeek Chat",
        "ollama":          f"Ollama · {_ollama_model}",
        "gemini":          "Gemini (Google)",
    }.get(_provider_key, "Claude (Anthropic)")

    api_configured = ai_is_configured()

    return _aria_render(request, "ai_generator.html", {
        "user": user, "module": "aria",
        "frameworks": frameworks,
        "active_frameworks": frameworks,  # alias used by IMS dropdown
        "api_configured": api_configured,
        "controls_by_fw_json":    json.dumps(controls_by_fw, ensure_ascii=True),
        "docs_by_fw_map":         docs_by_fw_map,
        "total_docs":             total_docs,
        "total_controls":         total_controls,
        "controls_with_docs":     controls_with_docs,
        "recent_docs":            recent_docs,
        "doc_ctrl_refs_json":     json.dumps(doc_ctrl_ref_set, ensure_ascii=True),
        "ai_provider_label":      ai_provider_label,
    }, active_section="ai-generator")


@router.post("/api/generate-policy")
@require_module("aria")
async def api_generate_policy(request: Request,
                              control_id: int = Form(...),
                              org_name: str = Form("Your Organisation"),
                              doc_type_override: str = Form(""),
                              integrated_framework_id: str = Form(""),
                              custom_instructions: str = Form(""),
                              request_id: str = Form(""),
                              target_business_unit_id: str = Form(""),
                              org_wide: bool = Form(False)):
    """Generate a governance document for a control.

    Set integrated_framework_id to a framework ID (or comma-separated IDs) to
    generate an Integrated Management System (IMS) document that covers the
    primary control AND all mapped controls from the specified additional framework(s).

    custom_instructions is optional free-text guidance from the requester
    (e.g. "emphasise remote work scenarios") - passed through to the AI as
    user input, cannot override the system prompt's rules.
    """
    user = request.state.user
    org_name, doc_type_override, integrated_framework_id, custom_instructions = (
        _s(org_name), _s(doc_type_override), _s(integrated_framework_id), _s(custom_instructions, max_len=2000)
    )
    if not has_capability(user, "aria.policy.generate_ai"):
        return JSONResponse({
            "error": "You need Policy Author or Compliance Manager role."
        }, 403)
    # PLAN-35 T11: the flag existed since T00 but nothing ever actually read
    # it (confirmed by grepping the whole tree) -- ARIA_POLICY_AUTHORING_ENABLED
    # did not, in fact, disable anything. Gated here at the route rather
    # than inside create_draft_from_generation: this is a tenant-level
    # feature-availability check, the same kind require_capability's own
    # licence check already makes at the route layer, not an object-level
    # authorization rule -- and gating inside the service function broke
    # essentially every one of this workflow's ~350 existing tests, all of
    # which call it directly with no reason to know about a rollout flag.
    from modules.aria.policy_access import policy_authoring_enabled_for
    if not policy_authoring_enabled_for(user.get("org_id")):
        return JSONResponse({
            "error": "In-app policy authoring is not yet enabled for your organization. "
                     "Contact your administrator."
        }, 403)
    if not check_ai_rate_limit(str(user["id"])):
        return JSONResponse({"error": "AI rate limit exceeded. Maximum 60 requests per hour."}, status_code=429)
    record_ai_call(str(user["id"]))

    db = get_db()
    try:
        ctrl = db.execute("""
            SELECT c.*, f.name as fw_name
            FROM controls c
            JOIN frameworks f ON c.framework_id = f.id
            WHERE c.id=%s
        """, (control_id,)).fetchone()

        # IMS: resolve additional mapped controls for extra frameworks
        integrated_frameworks = []
        if integrated_framework_id:
            target_fw_ids = [int(x.strip()) for x in integrated_framework_id.split(",") if x.strip().isdigit()]
            for tfw_id in target_fw_ids:
                mapped = db.execute("""
                    SELECT c.ref, c.name, c.description, f.name AS fw_name
                    FROM aria_control_mappings m
                    JOIN controls c   ON c.id = m.target_control_id
                    JOIN frameworks f ON f.id = m.target_framework_id
                    WHERE m.source_control_id = %s AND m.target_framework_id = %s
                      AND m.mapping_type IN ('equivalent','related','ims_equivalent','covers','partial')
                    UNION
                    SELECT c.ref, c.name, c.description, f.name AS fw_name
                    FROM aria_control_mappings m
                    JOIN controls c   ON c.id = m.source_control_id
                    JOIN frameworks f ON f.id = m.source_framework_id
                    WHERE m.target_control_id = %s AND m.source_framework_id = %s
                      AND m.mapping_type IN ('equivalent','related','ims_equivalent','covers','partial')
                """, (control_id, tfw_id, control_id, tfw_id)).fetchall()
                for row in mapped:
                    integrated_frameworks.append({
                        "framework": row["fw_name"],
                        "ref": row["ref"],
                        "name": row["name"],
                        "description": row["description"] or "",
                    })
    finally:
        db.close()

    if not ctrl:
        return JSONResponse({"error": "Control not found"}, 404)

    # Honour user's doc-type override if provided
    resolved_doc_type = (doc_type_override or "").strip() or ctrl["doc_type"]

    from modules.aria.ai_generator import generate_policy
    result = await generate_policy(
        framework=ctrl["fw_name"],
        control_ref=ctrl["ref"],
        control_name=ctrl["name"],
        control_description=ctrl["description"],
        doc_type=resolved_doc_type,
        org_name=org_name,
        integrated_frameworks=integrated_frameworks if integrated_frameworks else None,
        custom_instructions=custom_instructions,
    )

    if result["success"]:
        log_audit(user, "aria",
                  "Generated AI policy for " + ctrl["fw_name"] + " " + ctrl["ref"],
                  "control", control_id)

        # Build framework label: primary + any integrated frameworks
        fw_names = [ctrl["fw_name"]]
        if integrated_frameworks:
            for extra in integrated_frameworks:
                if extra["framework"] not in fw_names:
                    fw_names.append(extra["framework"])
        fw_label = ", ".join(fw_names)

        from modules.aria import policy_workflow_service as _pws
        bu_id_int = int(target_business_unit_id) if target_business_unit_id.strip().isdigit() else None
        db = get_db()
        try:
            db.execute(
                "UPDATE controls SET last_updated=%s WHERE id=%s",
                (datetime.now().strftime("%Y-%m-%d"), control_id),
            )
            try:
                draft = _pws.create_draft_from_generation(
                    db, user,
                    control=dict(ctrl),
                    generated_content=result.get("content", ""),
                    org_name=org_name,
                    doc_type=resolved_doc_type,
                    framework_label=fw_label,
                    integrated_controls=integrated_frameworks,
                    request_id=request_id.strip() or None,
                    target_business_unit_id=bu_id_int,
                    org_wide=org_wide,
                )
            except _pws.PolicyWorkflowError as exc:
                db.rollback()
                # A successful AI response must not be reported as a
                # successful save if persistence actually failed (section 8).
                return JSONResponse({
                    "success": False,
                    "error": f"Content generated but not saved: {exc.message}",
                    "content": result.get("content", ""),
                }, status_code=exc.http_status)
        finally:
            db.close()

        result["draft_id"] = draft["id"]
        result["state"] = draft["state"]
        result["lock_version"] = draft["lock_version"]
        result["resume_url"] = f"/aria/ai-generator?draft={draft['id']}"

    return JSONResponse(result)


@router.post("/api/generate-gap-analysis")
@require_module("aria")
async def api_gap_analysis(request: Request,
                           framework_id: int = Form(...)):
    user = request.state.user
    if not has_capability(user, "aria.policy.generate_ai"):
        return JSONResponse({
            "error": "You need Policy Author or Compliance Manager role."
        }, 403)

    db = get_db()
    try:
        fw = db.execute(
            "SELECT * FROM frameworks WHERE id=%s", (framework_id,)
        ).fetchone()
        controls = db.execute(
            "SELECT ref, name, status, priority "
            "FROM controls WHERE framework_id=%s",
            (framework_id,),
        ).fetchall()
    finally:
        db.close()

    if not fw:
        return JSONResponse({"error": "Framework not found"}, 404)

    from modules.aria.ai_generator import generate_gap_analysis
    result = await generate_gap_analysis(
        fw["name"], [dict(c) for c in controls]
    )
    if result["success"]:
        log_audit(user, "aria",
                  "Generated gap analysis for " + fw["name"],
                  "framework", framework_id)
    return JSONResponse(result)


@router.post("/api/export-word")
@require_module("aria")
async def export_word(request: Request, control_id: str = Form(""), content: str = Form(...), org_name: str = Form("Your Organisation")):
    """Convert AI-generated policy markdown to a .docx download."""
    control_id, org_name = _s(control_id), _s(org_name)
    import re as _re
    from modules.aria.branding_engine import build_policy_docx

    db = get_db()
    try:
        ctrl_row = db.execute("SELECT ref, name FROM controls WHERE id=%s", (control_id,)).fetchone() if control_id else None
    finally:
        db.close()

    ctrl_label = f"{ctrl_row['ref']} - {ctrl_row['name']}" if ctrl_row else "Policy Document"

    doc = build_policy_docx(content, org_name=org_name, control_label=ctrl_label, include_preamble=True)

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)

    # Use the first heading in the generated content as the filename, falling
    # back to the control name so the download is always human-readable.
    heading_match = _re.search(r'^#{1,2}\s+(.+)', content, _re.MULTILINE)
    raw_title = (
        heading_match.group(1).strip()
        if heading_match
        else (ctrl_row["name"] if ctrl_row else "Policy Document")
    )
    safe_title = _re.sub(r'[^\w\s\-]', '', raw_title).strip()
    safe_title = _re.sub(r'\s+', ' ', safe_title)
    from core.report_kit import identity
    from core.report_kit.identity import download_headers
    filename = identity.safe_filename(safe_title or "Policy Document", "docx")      # \w keeps letters a download header cannot carry
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers=download_headers(filename),
    )


# -- Ask ARIA -----------------------------------------------------------------

@router.get("/ask", response_class=HTMLResponse)
@require_module("aria")
async def ask_page(request: Request):
    user = request.state.user
    db = get_db()
    try:
        recent = db.execute("""
            SELECT question, answer, covered, citations, created_at
            FROM aria_ask_log
            WHERE username=%s
            ORDER BY id DESC LIMIT 12
        """, (user["username"],)).fetchall()
        # PLAN-35 T08 (section 10.2, "Ask ARIA suggestions"): unscoped, so
        # a suggested question could quote another organization's policy
        # title to any user who opened this page.
        _ask_scope_sql, _ask_scope_params = document_scope_sql(user)
        suggestions_rows = db.execute(f"""
            SELECT title FROM aria_documents
            WHERE body IS NOT NULL AND length(body) > 200 AND {_ask_scope_sql}
            ORDER BY RANDOM() LIMIT 5
        """, _ask_scope_params).fetchall()
    finally:
        db.close()

    suggestions = [
        "What does our " + r["title"] + " say?" for r in suggestions_rows
    ] or [
        "What is our remote working policy?",
        "How do I report a security incident?",
        "Can I use ChatGPT for work?",
        "What counts as confidential information?",
        "How long do we keep customer data?",
    ]

    # ── Stats for the header strip ─────────────────────────────────────────
    db2 = get_db()
    try:
        from modules.aria.ask_service import indexed_count
        total_indexed = indexed_count(user)
        total_asked = db2.execute(
            "SELECT COUNT(*) FROM aria_ask_log WHERE username=%s",
            (user["username"],)
        ).fetchone()[0]
        covered_row = db2.execute(
            "SELECT ROUND(AVG(CASE WHEN covered=1 THEN 100.0 ELSE 0 END),0) "
            "FROM aria_ask_log WHERE username=%s",
            (user["username"],)
        ).fetchone()[0]
        covered_pct = int(covered_row) if covered_row is not None else 0
        helpful_row = db2.execute(
            "SELECT ROUND(AVG(CASE WHEN feedback=1 THEN 100.0 ELSE 0 END),0) "
            "FROM aria_ask_log WHERE username=%s AND feedback IS NOT NULL",
            (user["username"],)
        ).fetchone()[0]
        helpful_pct = int(helpful_row) if helpful_row is not None else None

        frameworks_list = db2.execute(
            "SELECT name FROM frameworks WHERE is_active=1 ORDER BY name"
        ).fetchall()
    except Exception:
        swallowed("ask_page (aria_ask_log)")
        total_indexed = 0; total_asked = 0; covered_pct = 0
        helpful_pct = None; frameworks_list = []
    finally:
        db2.close()

    from config import settings as _cfg
    _provider_key = (getattr(_cfg, 'AI_PROVIDER', '') or 'anthropic').lower()
    _ollama_m = getattr(_cfg, 'OLLAMA_MODEL', 'llama3.2')
    _openrouter_m = getattr(
        _cfg, 'OPENROUTER_MODEL', 'z-ai/glm-5.3-flash'
    )
    ai_provider_label = {
        "anthropic": "Claude",
        "openrouter": f"OpenRouter · {_openrouter_m}",
        "openai":    "GPT-4o",
        "deepseek":  "DeepSeek",
        "ollama":    f"Ollama · {_ollama_m}",
        "gemini":    "Gemini",
    }.get(_provider_key, "Claude")

    return _aria_render(request, "ask.html", {
        "user": user, "module": "aria",
        "recent": recent, "suggestions": suggestions,
        "total_indexed":    total_indexed,
        "total_asked":      total_asked,
        "covered_pct":      covered_pct,
        "helpful_pct":      helpful_pct,
        "frameworks_list":  [r["name"] for r in frameworks_list],
        "ai_provider_label": ai_provider_label,
    }, active_section="ask")


@router.post("/api/ask")
@require_module("aria")
async def api_ask(request: Request,
                  question: str = Form(...),
                  framework_filter: str = Form(""),
                  history: str = Form("")):
    user = request.state.user
    question, framework_filter = _s(question), _s(framework_filter)
    question = question or ""
    if not question:
        return JSONResponse({"error": "Empty question"}, 400)
    if len(question) > 2000:
        return JSONResponse({"error": "Question too long"}, 400)
    if not check_ai_rate_limit(str(user["id"])):
        return JSONResponse({"error": "AI rate limit exceeded. Maximum 60 requests per hour."}, status_code=429)
    record_ai_call(str(user["id"]))

    conversation_history = None
    if history:
        try:
            parsed = json.loads(history)
            if isinstance(parsed, list):
                conversation_history = parsed[:6]
        except (ValueError, TypeError):
            pass

    from modules.aria.ask_service import ask as ask_policy
    result = await ask_policy(question, user=user,
                               framework_filter=(framework_filter or "").strip(),
                               conversation_history=conversation_history)
    log_audit(user, "aria", "Asked ARIA: " + question[:80], "ask")
    if not result.get("success", True) and "error" in result:
        log.error("ARIA ask failed: %s", result["error"])
    return JSONResponse(result)


@router.post("/api/ask/feedback")
@require_module("aria")
async def api_ask_feedback(request: Request,
                            log_id: int = Form(...),
                            feedback: int = Form(...)):
    """Store thumbs-up (1) or thumbs-down (-1) on a Q&A log entry."""
    if feedback not in (1, -1):
        return JSONResponse({"error": "feedback must be 1 or -1"}, 400)
    user = request.state.user
    db = get_db()
    try:
        db.execute(
            "UPDATE aria_ask_log SET feedback=%s WHERE id=%s AND user_id=%s",
            (feedback, log_id, user["id"]),
        )
        db.commit()
    finally:
        db.close()
    return JSONResponse({"ok": True})


@router.post("/api/ask/rebuild")
@require_module("aria")
async def api_ask_rebuild(request: Request):
    user = request.state.user
    if not has_capability(user, "platform.manage_users"):
        return JSONResponse({"error": "Admin only"}, 403)
    from modules.aria.ask_service import rebuild_all
    try:
        n = rebuild_all()
        log_audit(user, "aria",
                  "Rebuilt Ask ARIA search index (" + str(n) + " chunks)",
                  "ask_index")
        return JSONResponse({"ok": True, "chunks_indexed": n})
    except Exception as e:
        log.exception("Index rebuild failed")
        return JSONResponse({"success": False, "error": "Index rebuild failed"}, status_code=500)
