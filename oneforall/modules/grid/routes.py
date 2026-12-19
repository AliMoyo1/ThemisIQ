"""
GRID module — Audit management routes.

FastAPI router ported from the original Node/Express AuditSphere.
GRID is an SPA: one HTML template serves the UI, everything else is JSON API.
All routes are prefixed with /grid and guarded by capability-based RBAC.
"""
import io
import os
import json
import re
import uuid
import shutil
import zipfile
from starlette.background import BackgroundTask
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, HTTPException, UploadFile, File, Form
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, StreamingResponse
from fastapi.templating import Jinja2Templates

from database import get_db, get_current_tenant, get_current_org, insert_returning_id
from core.middleware import require_auth, require_module, require_capability
from core.sanitize import sanitize_str as _s
from core.shell_context import shell_ctx
from modules.grid import data_service as ds
from modules.grid import ai_service as ai
from modules.grid import team as _team
from modules.governance.data_service import bu_scope_ids
from core.events import (
    emit, GRID_AUDIT_COMPLETED, GRID_FINDING_CREATED, GRID_NC_RAISED,
    GRID_POLICY_REQUESTED,
)
from core.best_effort import swallowed

router = APIRouter(prefix="/grid", tags=["grid"])

# Templates instantiated once at module load — not per-request
_tpl_dir = os.path.join(os.path.dirname(__file__), "templates")
_templates = Jinja2Templates(directory=[_tpl_dir, "templates"])

UPLOAD_DIR = Path(os.getenv("GRID_UPLOAD_DIR", "data/grid_uploads"))
MAX_FILE_SIZE = 50 * 1024 * 1024  # 50 MB


def _vault_reference(evidence_file: dict) -> int | None:
    """Resolve new virtual paths and the older generated Vault marker."""
    path = evidence_file.get("file_path") or ""
    match = re.fullmatch(r"vault://([1-9][0-9]*)", path)
    if match:
        return int(match.group(1))
    note = evidence_file.get("notes") or ""
    match = re.match(r"^From Evidence Vault \(vault_evidence_id=([1-9][0-9]*),", note)
    return int(match.group(1)) if match else None


def _vault_file_for_zip(user: dict, vault_id: int) -> Path | None:
    """Never include a Vault file in a GRID export without current Vault scope."""
    from modules.evidence.scope import evidence_scope_sql, current_library_sql
    scope, params = evidence_scope_sql(user)
    db = get_db()
    try:
        row = db.execute(
            f"SELECT e.file_path FROM evidence_items e WHERE e.id=%s AND {current_library_sql()} AND {scope}",
            [vault_id, *params],
        ).fetchone()
    finally:
        db.close()
    if not row or not row["file_path"]:
        return None
    root = Path(os.getenv("EVIDENCE_DIR", "data/evidence")).resolve()
    candidate = (root / row["file_path"]).resolve()
    if candidate.is_relative_to(root) and candidate.is_file():
        return candidate
    return None


def _vault_file_for_package(user: dict, vault_id: int) -> tuple[Path, str | None] | None:
    """Resolve current Vault bytes and their recorded hash in one scoped read."""
    from modules.evidence.scope import evidence_scope_sql, current_library_sql

    scope, params = evidence_scope_sql(user)
    db = get_db()
    try:
        row = db.execute(
            f"SELECT e.file_path, e.file_hash FROM evidence_items e "
            f"WHERE e.id=%s AND {current_library_sql()} AND {scope}",
            [vault_id, *params],
        ).fetchone()
    finally:
        db.close()
    if not row or not row["file_path"]:
        return None
    root = Path(os.getenv("EVIDENCE_DIR", "data/evidence")).resolve()
    path = (root / row["file_path"]).resolve()
    return (path, row["file_hash"]) if path.is_relative_to(root) and path.is_file() else None


def _legacy_grid_file(file_path: str) -> Path | None:
    """Historical GRID bytes may be served only from the configured upload root."""
    root = UPLOAD_DIR.resolve()
    candidate = Path(file_path).resolve() if file_path else None
    return candidate if candidate and candidate.is_relative_to(root) and candidate.is_file() else None


def _zip_leaf(value: str) -> str:
    return str(value or "file").replace("\\", "/").rsplit("/", 1)[-1].strip() or "file"


# ── Helper ──────────────────────────────────────────────────────────────────

async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    from core.sanitize import sanitize_dict
    return sanitize_dict(body)


def _uid(request: Request) -> int:
    return request.state.user["id"]


def _parse_positive_id(raw_id, field_name: str) -> int:
    if type(raw_id) is int:
        value = raw_id
    elif (isinstance(raw_id, str) and raw_id.isascii()
          and raw_id.isdigit() and len(raw_id) <= 19):
        value = int(raw_id)
    else:
        raise HTTPException(422, f"Valid {field_name} is required")
    if value <= 0 or value > 2**63 - 1:
        raise HTTPException(422, f"Valid {field_name} is required")
    return value


def _parse_audit_id(raw_audit_id) -> int:
    return _parse_positive_id(raw_audit_id, "audit_id")

def _audit_in_scope_or_404(request: Request, audit_id: int) -> None:
    """Hide missing and out-of-scope audits behind the same response. An external auditor reads only the audits they
    are on the team of (owner decision D2)."""
    db = get_db()
    try:
        audit = db.execute(
            "SELECT business_unit_id FROM grid_audits WHERE id=%s", (audit_id,)
        ).fetchone()
    finally:
        db.close()
    scope = bu_scope_ids(request.state.user)
    if audit is None or (
        scope is not None
        and audit["business_unit_id"] is not None
        and audit["business_unit_id"] not in scope
    ) or not _team.may_read(request.state.user, audit_id):
        raise HTTPException(404, "Audit not found")


def _nc_in_scope_or_404(request: Request, nc_id: int) -> dict:
    nc = ds.get_nc(nc_id, bu_scope=bu_scope_ids(request.state.user))
    if nc is None or not _team.may_read(request.state.user, nc.get("audit_id")):
        raise HTTPException(404, "Non-conformance not found")
    return nc


def _control_in_scope_or_404(request: Request, control_id: int) -> dict:
    """The control's audit and assignee, once the caller may read it."""
    db = get_db()
    try:
        row = db.execute(
            "SELECT c.audit_id, c.assignee_id, a.business_unit_id FROM grid_controls c "
            "JOIN grid_audits a ON a.id=c.audit_id WHERE c.id=%s",
            (control_id,),
        ).fetchone()
    finally:
        db.close()
    scope = bu_scope_ids(request.state.user)
    if row is None or (
        scope is not None and row["business_unit_id"] is not None
        and row["business_unit_id"] not in scope
    ) or not _team.may_read(request.state.user, row["audit_id"]):
        raise HTTPException(404, "Control not found")
    return {"audit_id": row["audit_id"], "assignee_id": row["assignee_id"]}


def _work_or_403(request: Request, audit_id, *, assignee_id=None) -> None:
    """Changing an audit's work: a unit-wide Audit Lead, a lead or auditor on the audit's team, or (where the caller
    passes it) the person the control is assigned to."""
    if not _team.may_work_on(request.state.user, audit_id, assignee_id=assignee_id):
        raise HTTPException(403, "Only the audit team can do this. Ask the Audit Lead to add you to the audit's team.")


def _only_visible(request: Request, rows: list, key: str = "audit_id") -> list:
    """Drop the rows of audits an external auditor is not on the team of."""
    visible = _team.visible_audit_ids(request.state.user)
    return rows if visible is None else [r for r in rows if r.get(key) in visible]


def _review_decision_or_422(raw_status, raw_reason) -> tuple[str, str | None]:
    """An evidence review is Approved or Rejected, nothing else; a rejection says why (shown to the uploader)."""
    status = {"approved": "Approved", "rejected": "Rejected"}.get(str(raw_status or "").strip().lower())
    if status is None:
        raise HTTPException(422, "Choose Approved or Rejected")
    if raw_reason is not None and not isinstance(raw_reason, str):
        raise HTTPException(422, "Send the reason as text")
    reason = (raw_reason or "").strip() or None
    if reason and len(reason) > 1000:
        raise HTTPException(422, "Keep the reason under 1,000 characters")
    if status == "Rejected" and not reason:
        raise HTTPException(422, "Say why the file is rejected, so the person who uploaded it can fix it")
    return status, reason


def _org_person_or_422(request: Request, raw, field: str, role: str | None = None) -> int:
    """An active person of the caller's own organization (holding `role` when given)."""
    person_id = _parse_positive_id(raw, field)
    sql = "SELECT 1 FROM users u WHERE u.id=%s AND u.org_id=%s AND u.is_active=1 AND u.deleted_at IS NULL"
    params = [person_id, request.state.user.get("org_id")]
    if role:
        sql += " AND EXISTS (SELECT 1 FROM user_roles r WHERE r.user_id=u.id AND r.role_key=%s)"
        params.append(role)
    db = get_db()
    try:
        found = db.execute(sql, params).fetchone()
    finally:
        db.close()
    if not found:
        raise HTTPException(422, f"Choose an active person of your organization for {field}")
    return person_id

def _control_in_audit_or_404(control_id: int, audit_id: int | None) -> None:
    """A scoped control must also belong to the record's owning audit."""
    if audit_id is None:
        raise HTTPException(404, "Control not found in audit")
    db = get_db()
    try:
        row = db.execute(
            "SELECT 1 FROM grid_controls WHERE id=%s AND audit_id=%s",
            (control_id, audit_id),
        ).fetchone()
    finally:
        db.close()
    if row is None:
        raise HTTPException(404, "Control not found in audit")


def _evidence_file_control_in_scope_or_404(request: Request, evidence_id: int) -> int:
    db = get_db()
    try:
        row = db.execute(
            "SELECT control_id FROM grid_evidence_files WHERE id=%s", (evidence_id,)
        ).fetchone()
    finally:
        db.close()
    if row is None:
        raise HTTPException(404, "Evidence file not found")
    control_id = row["control_id"]
    _control_in_scope_or_404(request, control_id)
    return control_id


def _evidence_item_in_scope_or_404(request: Request, item_id: int) -> dict:
    db = get_db()
    try:
        row = db.execute(
            "SELECT control_id FROM grid_evidence_items WHERE id=%s", (item_id,)
        ).fetchone()
    finally:
        db.close()
    if row is None:
        raise HTTPException(404, "Evidence item not found")
    return _control_in_scope_or_404(request, row["control_id"])


def _remote_session_in_scope_or_404(request: Request, sid: int) -> "int | None":
    db = get_db()
    try:
        row = db.execute(
            "SELECT audit_id FROM grid_remote_sessions WHERE id=%s", (sid,)
        ).fetchone()
    finally:
        db.close()
    if row is None:
        raise HTTPException(404, "Remote session not found")
    audit_id = row["audit_id"]
    if audit_id is not None:
        _audit_in_scope_or_404(request, audit_id)
    return audit_id


def _remote_finding_in_scope_or_404(request: Request, fid: int) -> None:
    db = get_db()
    try:
        row = db.execute(
            "SELECT session_id FROM grid_remote_findings WHERE id=%s", (fid,)
        ).fetchone()
    finally:
        db.close()
    if row is None:
        raise HTTPException(404, "Finding not found")
    _remote_session_in_scope_or_404(request, row["session_id"])


def _timeline_in_scope_or_404(request: Request, tid: int) -> None:
    db = get_db()
    try:
        row = db.execute(
            "SELECT audit_id FROM grid_timeline WHERE id=%s", (tid,)
        ).fetchone()
    finally:
        db.close()
    if row is None:
        raise HTTPException(404, "Timeline entry not found")
    _audit_in_scope_or_404(request, row["audit_id"])


def _approval_in_scope_or_404(request: Request, approval_id: int) -> int:
    db = get_db()
    try:
        row = db.execute(
            "SELECT evidence_id FROM grid_approvals WHERE id=%s", (approval_id,)
        ).fetchone()
    finally:
        db.close()
    if row is None:
        raise HTTPException(404, "Approval not found")
    _evidence_file_control_in_scope_or_404(request, row["evidence_id"])
    return row["evidence_id"]


def _mapping_in_scope_or_404(request: Request, mapping_id: int) -> None:
    db = get_db()
    try:
        row = db.execute(
            "SELECT source_control_id, target_control_id FROM grid_control_mappings WHERE id=%s",
            (mapping_id,),
        ).fetchone()
    finally:
        db.close()
    if row is None:
        raise HTTPException(404, "Mapping not found")
    _control_in_scope_or_404(request, row["source_control_id"])
    _control_in_scope_or_404(request, row["target_control_id"])


def _report_in_scope_or_404(request: Request, rid: int) -> dict:
    rpt = ds.get_report(rid)
    if not rpt:
        raise HTTPException(404, "Report not found")
    if rpt.get("audit_id") is not None:
        _audit_in_scope_or_404(request, rpt["audit_id"])
    elif _team.visible_audit_ids(request.state.user) is not None:
        raise HTTPException(404, "Report not found")
    return rpt


def _report_file_path_or_404(rpt: dict, *, allow_legacy: bool = True) -> Path:
    """Accept only GRID-generated report names inside this tenant's report area."""
    from modules.grid.report_service import REPORTS_DIR

    raw_path = rpt.get("file_path")
    audit_id = rpt.get("audit_id")
    report_type = rpt.get("report_type")
    if not isinstance(raw_path, str) or not raw_path or report_type not in ("pdf", "docx"):
        raise HTTPException(404, "Report file not found")
    try:
        path = Path(raw_path).resolve()
        root = Path(REPORTS_DIR).resolve()
        relative = path.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(404, "Report file not found")
    tenant = get_current_tenant() or "public"
    if not (
        (len(relative.parts) == 2 and relative.parts[0] == tenant)
        or (allow_legacy and len(relative.parts) == 1)
    ):
        raise HTTPException(404, "Report file not found")
    match = re.fullmatch(r"grid-report-(\d+)-\d+\.(pdf|docx)", path.name)
    if (
        match is None
        or path.name != rpt.get("filename")
        or int(match.group(1)) != audit_id
        or match.group(2) != report_type
    ):
        raise HTTPException(404, "Report file not found")
    return path


def _configured_share_origin_or_503() -> str:
    """Only an administrator-configured origin may receive emailed share tokens."""
    configured = os.getenv("APP_URL", "").strip()
    try:
        parsed = urlsplit(configured)
        hostname = parsed.hostname
        parsed.port  # Reject malformed port syntax before building the URL.
        scheme = parsed.scheme.lower()
    except ValueError:
        raise HTTPException(503, "APP_URL must be configured for share-link email")
    if (
        not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or (
            scheme != "https"
            and not (scheme == "http" and hostname in ("localhost", "127.0.0.1"))
        )
    ):
        raise HTTPException(503, "APP_URL must be configured for share-link email")
    return f"{scheme}://{parsed.netloc}"


def _share_link_in_scope_or_404(request: Request, sid: int) -> dict:
    db = get_db()
    try:
        link = db.execute(
            "SELECT * FROM grid_share_links WHERE id=%s", (sid,)
        ).fetchone()
    finally:
        db.close()
    if link is None:
        raise HTTPException(404, "Share link not found")
    _audit_in_scope_or_404(request, link["audit_id"])
    return dict(link)


def _check_locked(fn, *args, **kwargs):
    """Call fn; if audit is locked, raise 423."""
    try:
        return fn(*args, **kwargs)
    except ValueError as exc:
        if "locked" in str(exc).lower():
            raise HTTPException(423, "Audit is locked and cannot be modified")
        raise


# ═════════════════════════════════════════════════════════════════════════════
# SPA INDEX
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/", response_class=HTMLResponse)
@require_module("grid")
async def grid_index(request: Request):
    """Serve the GRID SPA shell."""
    # Determine active section from the URL for sidebar highlighting
    path = request.url.path.rstrip("/")
    section_map = {
        "/grid": "dashboard",
        "/grid/audits": "audits",
        "/grid/controls": "controls",
        "/grid/evidence": "evidence",
        "/grid/findings": "findings",
        "/grid/frameworks": "frameworks",
        "/grid/vendors": "vendors",
        "/grid/reports": "reports",
        "/grid/chat": "chat",
    }
    active_section = section_map.get(path, "dashboard")
    from core.rbac import has_capability
    return _templates.TemplateResponse(request, "index.html", {
        "user": request.state.user,
        "module": "grid",
        "can_assign_grid": has_capability(request.state.user, "grid.control.assign"),
        "can_view_grid_report": has_capability(request.state.user, "grid.report.view"),
        "can_pick_people": (has_capability(request.state.user, "grid.control.assign")
                            or has_capability(request.state.user, "grid.finding.raise")),
        **shell_ctx(request, active_module="grid", active_section=active_section),
    })


# ═════════════════════════════════════════════════════════════════════════════
# FRAMEWORKS
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/frameworks")
@require_capability("module.grid.access")
async def api_frameworks_list(request: Request):
    return JSONResponse(ds.list_frameworks())


@router.post("/api/frameworks")
@require_capability("grid.audit.create")
async def api_frameworks_create(request: Request):
    body = await _json_body(request)
    fid = ds.create_framework(body)
    ds.log_activity(_uid(request), "create_framework", "grid_frameworks", fid)
    return JSONResponse({"id": fid}, status_code=201)


@router.delete("/api/frameworks/{fid}")
@require_capability("grid.audit.delete")
async def api_frameworks_delete(request: Request, fid: int):
    ds.delete_framework(fid)
    ds.log_activity(_uid(request), "delete_framework", "grid_frameworks", fid)
    return JSONResponse({"ok": True})


# ═════════════════════════════════════════════════════════════════════════════
# AUDITS
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/audits")
@require_capability("module.grid.access")
async def api_audits_list(request: Request):
    return JSONResponse(_only_visible(request, ds.list_audits(bu_scope=bu_scope_ids(request.state.user)), "id"))


@router.get("/api/audits/{aid}")
@require_capability("module.grid.access")
async def api_audits_detail(request: Request, aid: int):
    audit = ds.get_audit(aid)
    if not audit:
        raise HTTPException(404, "Audit not found")
    scope = bu_scope_ids(request.state.user)
    if scope is not None and audit.get("business_unit_id") is not None and audit["business_unit_id"] not in scope:
        raise HTTPException(404, "Audit not found")
    if not _team.may_read(request.state.user, aid):
        raise HTTPException(404, "Audit not found")
    return JSONResponse(audit)


@router.post("/api/audits")
@require_capability("grid.audit.create")
async def api_audits_create(request: Request):
    body = await _json_body(request)
    # The lead joins the audit's team; it is the creator unless another Audit Lead of the organization is named.
    raw_lead = body.get("lead_id")
    body["lead_id"] = (_uid(request) if raw_lead in (None, "") or str(raw_lead) == str(_uid(request))
                       else _org_person_or_422(request, raw_lead, "lead_id", "audit_lead"))
    scope = bu_scope_ids(request.state.user)
    business_unit_id = request.state.user.get("business_unit_id")
    if scope is not None and business_unit_id not in scope:
        raise HTTPException(403, "Business unit assignment required")
    body["business_unit_id"] = business_unit_id
    aid = ds.create_audit(body)
    ds.log_activity(_uid(request), "create_audit", "grid_audits", aid, body.get("name"))
    return JSONResponse({"id": aid}, status_code=201)


@router.put("/api/audits/{aid}")
@require_capability("grid.audit.edit")
async def api_audits_update(request: Request, aid: int):
    _audit_in_scope_or_404(request, aid)
    body = await _json_body(request)
    if body.get("lead_id") not in (None, ""):
        body["lead_id"] = _org_person_or_422(request, body["lead_id"], "lead_id", "audit_lead")
    else:
        body.pop("lead_id", None)
    _check_locked(ds.update_audit, aid, body)
    ds.log_activity(_uid(request), "update_audit", "grid_audits", aid)

    # Emit audit completed event when status changes to Completed
    new_status = (body.get("status") or "").lower()
    if new_status in ("completed", "closed"):
        audit = ds.get_audit(aid)
        emit(
            GRID_AUDIT_COMPLETED,
            source_module="grid",
            entity_type="audit",
            entity_id=aid,
            payload={
                "name": audit.get("name", "") if audit else "",
                "audit_type": audit.get("audit_type", "") if audit else "",
                "framework_id": audit.get("framework_id") if audit else None,
                "status": new_status,
            },
            user_id=_uid(request),
        )
    return JSONResponse({"ok": True})


@router.delete("/api/audits/{aid}")
@require_capability("grid.audit.delete")
async def api_audits_delete(request: Request, aid: int):
    _audit_in_scope_or_404(request, aid)
    if ds.audit_is_signed_or_locked(aid):
        raise HTTPException(
            409, "A signed or completed audit is a retained record. Archive it instead of deleting it.")
    try:
        ds.delete_audit(aid)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    ds.log_activity(_uid(request), "delete_audit", "grid_audits", aid)
    return JSONResponse({"ok": True})


@router.get("/api/audits/{aid}/stats")
@require_capability("module.grid.access")
async def api_audits_stats(request: Request, aid: int):
    _audit_in_scope_or_404(request, aid)
    return JSONResponse(ds.get_audit_stats(aid))


@router.get("/api/audits/{aid}/tracking")
@require_capability("module.grid.access")
async def api_audit_tracking(request: Request, aid: int):
    """Ageing, waiting on and tile counts for one audit's controls (audit workflow plan, C2 to C5). Counts over the
    controls of an audit the caller may already open; it adds no access."""
    _audit_in_scope_or_404(request, aid)
    from modules.grid.tracking import audit_tracking
    return JSONResponse(audit_tracking(aid))


@router.post("/api/audits/{aid}/populate-controls")
@require_capability("grid.audit.create")
async def api_populate_audit_controls(request: Request, aid: int):
    """Populate grid_controls from the unified controls table for an audit."""
    _audit_in_scope_or_404(request, aid)
    db = get_db()
    try:
        audit = db.execute(
            "SELECT framework_id FROM grid_audits WHERE id=%s", (aid,)
        ).fetchone()
        if not audit:
            raise HTTPException(404, "Audit not found")

        # Check if controls already exist
        existing = db.execute(
            "SELECT COUNT(*) FROM grid_controls WHERE audit_id=%s", (aid,)
        ).fetchone()[0]
        if existing:
            return JSONResponse({"message": "Controls already loaded", "count": existing})

        grid_fw_id = audit[0]
        if not grid_fw_id:
            return JSONResponse({"message": "No framework assigned to this audit", "count": 0})

        # Match grid_framework name → unified framework → controls
        gf = db.execute(
            "SELECT name FROM grid_frameworks WHERE id=%s", (grid_fw_id,)
        ).fetchone()
        if not gf:
            return JSONResponse({"message": "Framework not found", "count": 0})

        uf_id = ds._find_unified_framework(db, gf[0])
        if not uf_id:
            return JSONResponse({
                "message": f"No unified controls found for '{gf[0]}'", "count": 0
            })

        rows = db.execute(
            "SELECT ref, name, description, priority "
            "FROM controls WHERE framework_id=%s ORDER BY ref",
            (uf_id,),
        ).fetchall()

        for c in rows:
            db.execute(
                "INSERT INTO grid_controls "
                "(audit_id, framework_id, control_id, name, description, risk_level) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (aid, grid_fw_id, c[0], c[1], c[2], c[3] or "Medium"),
            )
        db.commit()
        ds.log_activity(
            _uid(request), "populate_controls", "grid_controls", aid,
            f"{len(rows)} controls from {gf[0]}"
        )
        return JSONResponse({"count": len(rows)}, status_code=201)
    finally:
        db.close()


# ═════════════════════════════════════════════════════════════════════════════
# CONTROLS
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/controls")
@require_capability("module.grid.access")
async def api_controls_list(request: Request):
    import json as _json
    raw_audit_id = request.query_params.get("audit_id")
    audit_id = _parse_audit_id(raw_audit_id) if raw_audit_id else None
    if audit_id is not None:
        _audit_in_scope_or_404(request, audit_id)
    status = request.query_params.get("status")
    risk = request.query_params.get("risk_level")
    controls = ds.list_controls(
        audit_id=audit_id,
        status=status,
        risk_level=risk,
        bu_scope=bu_scope_ids(request.state.user),
    )
    team_only = _team.visible_audit_ids(request.state.user) is not None
    controls = _only_visible(request, controls)

    # When no audit-specific controls exist (no audits created yet),
    # show framework controls from the unified table so the page isn't empty
    if not controls and not audit_id and not team_only:
        db = get_db()
        try:
            rows = db.execute(
                "SELECT c.id, c.ref AS control_id, c.name, c.description, "
                "c.status, c.priority AS risk_level, c.category, "
                "f.name AS framework_name, '' AS assignee_name "
                "FROM controls c "
                "JOIN frameworks f ON c.framework_id = f.id "
                "WHERE f.is_active = 1 AND f.relevant_modules LIKE '%grid%' "
                "ORDER BY f.name, c.ref"
            ).fetchall()
            controls = [dict(r) for r in rows]
        finally:
            db.close()

    # IMS enrichment: for controls belonging to an IMS audit, add ims_status badge
    if audit_id and controls:
        db = get_db()
        try:
            audit = db.execute(
                "SELECT is_integrated, framework_ids FROM grid_audits WHERE id=%s",
                (int(audit_id),)
            ).fetchone()
            if audit and audit["is_integrated"]:
                try:
                    fw_ids = _json.loads(audit["framework_ids"] or "[]")
                except Exception:
                    fw_ids = []
                if len(fw_ids) >= 2:
                    from core.auto_mapper import get_ims_status_bulk
                    # Build ctrl dicts using their grid_controls.framework_id
                    # (we need the unified framework_id from controls table via grid_controls.control_id)
                    ctrl_info = []
                    for c in controls:
                        # Look up the unified controls row for this grid control
                        unified = db.execute(
                            "SELECT c2.id AS uid, c2.framework_id "
                            "FROM controls c2 JOIN grid_controls gc ON gc.control_id=c2.ref "
                            "WHERE gc.id=%s LIMIT 1",
                            (c["id"],)
                        ).fetchone()
                        ctrl_info.append({
                            "id": c["id"],
                            "framework_id": unified["framework_id"] if unified else 0,
                        })
                    # Use grid_control_mappings (ims_equivalent) for status
                    for c in controls:
                        mapped_count = db.execute("""
                            SELECT COUNT(DISTINCT
                                CASE WHEN gcm.source_control_id=%s THEN
                                    (SELECT gc2.framework_id FROM grid_controls gc2 WHERE gc2.id=gcm.target_control_id)
                                ELSE
                                    (SELECT gc2.framework_id FROM grid_controls gc2 WHERE gc2.id=gcm.source_control_id)
                                END)
                            FROM grid_control_mappings gcm
                            WHERE (gcm.source_control_id=%s OR gcm.target_control_id=%s)
                              AND gcm.mapping_type='ims_equivalent'
                        """, (c["id"], c["id"], c["id"])).fetchone()[0] or 0

                        total_other = len(fw_ids) - 1
                        if mapped_count >= total_other:
                            c["ims_status"] = "integrated"
                        elif mapped_count > 0:
                            c["ims_status"] = "partial"
                        else:
                            c["ims_status"] = "unique"
        finally:
            db.close()

    return JSONResponse(controls)


@router.get("/api/controls/{cid}")
@require_capability("module.grid.access")
async def api_controls_detail(request: Request, cid: int):
    _control_in_scope_or_404(request, cid)
    ctrl = ds.get_control(cid)
    if not ctrl:
        raise HTTPException(404, "Control not found")
    return JSONResponse(ctrl)


@router.post("/api/controls")
@require_capability("grid.control.assign")
async def api_controls_create(request: Request):
    body = await _json_body(request)
    audit_id = _parse_audit_id(body.get("audit_id"))
    _audit_in_scope_or_404(request, audit_id)
    body["audit_id"] = audit_id
    cid = ds.create_control(body)
    ds.log_activity(_uid(request), "create_control", "grid_controls", cid)
    return JSONResponse({"id": cid}, status_code=201)


@router.post("/api/controls/bulk")
@require_capability("grid.control.assign")
async def api_controls_bulk_create(request: Request):
    body = await _json_body(request)
    audit_id = body.get("audit_id")
    framework_id = body.get("framework_id")
    controls = body.get("controls", [])
    if not audit_id or not controls:
        raise HTTPException(400, "audit_id and controls required")
    audit_id = _parse_audit_id(audit_id)
    _audit_in_scope_or_404(request, audit_id)
    ids = ds.create_controls_bulk(audit_id, framework_id, controls)
    ds.log_activity(_uid(request), "bulk_create_controls", "grid_controls", audit_id,
                    f"{len(ids)} controls")
    return JSONResponse({"ids": ids, "count": len(ids)}, status_code=201)


@router.get("/api/audits/{audit_id}/eligible-assignees")
@require_capability("grid.control.assign")
async def api_audit_eligible_assignees(request: Request, audit_id: int):
    from modules.grid.bulk_assignment import eligible_people

    _audit_in_scope_or_404(request, audit_id)
    return JSONResponse(eligible_people(request.state.user, audit_id))


@router.post("/api/audits/{audit_id}/control-assignments")
@require_capability("grid.control.assign")
async def api_audit_bulk_assign(request: Request, audit_id: int):
    from modules.grid.bulk_assignment import assign

    _audit_in_scope_or_404(request, audit_id)
    body = await _json_body(request)
    if type(body.get("all_matching")) is not bool:
        raise HTTPException(422, "Choose selected controls or all matching controls")
    assignee_id = _parse_positive_id(body.get("assignee_id"), "assignee_id")
    if body["all_matching"] and body.get("control_ids"):
        raise HTTPException(422, "Choose one assignment mode")
    filters = {}
    for key in ("status", "risk_level"):
        value = body.get(key)
        if value is not None and (not isinstance(value, str) or len(value) > 50):
            raise HTTPException(422, f"Invalid {key} filter")
        filters[key] = value or None
    if not body["all_matching"] and any(filters.values()):
        raise HTTPException(422, "Filters apply only to all matching controls")
    result = assign(request.state.user, audit_id, assignee_id=assignee_id,
                    due_date=body.get("due_date"),
                    control_ids=None if body["all_matching"] else body.get("control_ids"),
                    **filters)
    if result["changed"]:
        ds.log_activity(_uid(request), "bulk_assign_controls", "grid_audits", audit_id,
                        f"matched={result['matched']} changed={result['changed']}")
    return JSONResponse(result)


@router.put("/api/controls/{cid}")
@require_capability("grid.control.update_own")
async def api_controls_update(request: Request, cid: int):
    body = await _json_body(request)
    ctrl = _control_in_scope_or_404(request, cid)
    _work_or_403(request, ctrl["audit_id"], assignee_id=ctrl["assignee_id"])
    if not _team.works_unit_wide(request.state.user):
        # Fieldwork moves the status and adds notes; naming, assigning and dating a control stay with the lead.
        body = {k: body[k] for k in ("status", "notes") if k in body}
    _check_locked(ds.update_control, cid, body)
    ds.log_activity(_uid(request), "update_control", "grid_controls", cid)
    return JSONResponse({"ok": True})


@router.delete("/api/controls/{cid}")
@require_capability("grid.audit.delete")
async def api_controls_delete(request: Request, cid: int):
    _control_in_scope_or_404(request, cid)
    ds.delete_control(cid)
    ds.log_activity(_uid(request), "delete_control", "grid_controls", cid)
    return JSONResponse({"ok": True})


# ═════════════════════════════════════════════════════════════════════════════
# EVIDENCE
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/legacy-evidence")
@require_capability("module.grid.access")
async def api_legacy_evidence_inventory(request: Request):
    from modules.evidence.legacy_migration import grid_inventory
    return JSONResponse({"items": grid_inventory(request.state.user)})


@router.post("/api/legacy-evidence/{eid}/migrate")
@require_capability("grid.evidence.upload")
async def api_legacy_evidence_migrate(request: Request, eid: int):
    from modules.evidence.legacy_migration import migrate_grid_file
    try:
        vault_id = migrate_grid_file(eid, request.state.user)
    except LookupError:
        raise HTTPException(404, "GRID file not found") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    ds.log_activity(_uid(request), "migrate_evidence", "grid_evidence_files", eid,
                    f"Vault item {vault_id}")
    return JSONResponse({"id": eid, "vault_evidence_id": vault_id})


@router.post("/api/legacy-evidence/versions/{version_id}/migrate")
@require_capability("grid.evidence.upload")
async def api_legacy_evidence_version_migrate(request: Request, version_id: int):
    from modules.evidence.legacy_migration import migrate_grid_version
    try:
        vault_id = migrate_grid_version(version_id, request.state.user)
    except LookupError:
        raise HTTPException(404, "GRID version not found") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    ds.log_activity(_uid(request), "migrate_evidence_version", "grid_evidence_versions",
                    version_id, f"Vault item {vault_id}")
    return JSONResponse({"id": version_id, "vault_evidence_id": vault_id})


@router.get("/api/evidence/{control_id}")
@require_capability("module.grid.access")
async def api_evidence_list(request: Request, control_id: int):
    _control_in_scope_or_404(request, control_id)
    evidence = ds.get_evidence(control_id)
    evidence["files"] = [_public_grid_file(item) for item in evidence["files"]]
    return JSONResponse(evidence)


def _public_grid_file(item: dict) -> dict:
    """Storage pointers are internal; clients use authorized download routes."""
    safe = dict(item)
    path = safe.pop("file_path", "") or ""
    safe["storage_state"] = ("vault" if path.startswith("vault://") else
                             "aria_reference" if path.startswith("aria://") else
                             "legacy_needs_migration")
    return safe


@router.post("/api/evidence/{control_id}/upload")
@require_capability("grid.evidence.upload")
async def api_evidence_upload(request: Request, control_id: int,
                              file: UploadFile = File(...),
                              evidence_item_id: int = Form(None),
                              notes: str = Form(None),
                              expires_at: str = Form(None)):
    ctrl = _control_in_scope_or_404(request, control_id)
    _work_or_403(request, ctrl["audit_id"], assignee_id=ctrl["assignee_id"])
    notes = _s(notes)
    content = await file.read(MAX_FILE_SIZE + 1)
    try:
        efid, vault_id = ds.create_vault_backed_evidence_file({
        "control_id": control_id,
        "evidence_item_id": evidence_item_id,
        "original_name": file.filename,
        "mime_type": file.content_type or "",
        "notes": notes,
        "expires_at": _s(expires_at),
        }, content, request.state.user)
    except ValueError as exc:
        raise HTTPException(413 if len(content) > MAX_FILE_SIZE else 400, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    ds.log_activity(_uid(request), "upload_evidence", "grid_evidence_files", efid, file.filename)
    return JSONResponse({"id": efid, "vault_evidence_id": vault_id}, status_code=201)


@router.get("/api/evidence/file/{eid}")
@require_capability("module.grid.access")
async def api_evidence_file_detail(request: Request, eid: int):
    _evidence_file_control_in_scope_or_404(request, eid)
    ef = ds.get_evidence_file(eid)
    if not ef:
        raise HTTPException(404, "Evidence file not found")
    return JSONResponse(_public_grid_file(ef))


@router.put("/api/evidence/file/{eid}/approve")
@require_capability("grid.evidence.approve")
async def api_evidence_approve(request: Request, eid: int):
    """Approve or reject one file. Only Approved or Rejected; never the uploader; a rejection says why."""
    body = await _json_body(request)
    ctrl = _control_in_scope_or_404(request, _evidence_file_control_in_scope_or_404(request, eid))
    _work_or_403(request, ctrl["audit_id"])
    status, reason = _review_decision_or_422(body.get("status"), body.get("comment"))
    try:
        _check_locked(ds.review_evidence, eid, status, _uid(request), reason)
    except ds.ReviewRefused as exc:
        raise HTTPException(409, str(exc)) from None
    ds.log_activity(_uid(request), "approve_evidence", "grid_evidence_files", eid, status)
    return JSONResponse({"ok": True, "status": status})


@router.get("/api/evidence/file/{eid}/versions")
@require_capability("module.grid.access")
async def api_evidence_versions(request: Request, eid: int):
    """Return version history for an evidence file."""
    _evidence_file_control_in_scope_or_404(request, eid)
    return JSONResponse(ds.get_evidence_versions(eid, request.state.user["org_id"]))


@router.post("/api/evidence/{control_id}/replace/{eid}")
@require_capability("grid.evidence.upload")
async def api_evidence_replace(request: Request, control_id: int, eid: int,
                                file: UploadFile = File(...),
                                notes: str = Form(None),
                                expires_at: str = Form(None)):
    """Upload a new version of an existing evidence file."""
    if _evidence_file_control_in_scope_or_404(request, eid) != control_id:
        raise HTTPException(404, "Evidence file not found for this control")
    ctrl = _control_in_scope_or_404(request, control_id)
    _work_or_403(request, ctrl["audit_id"], assignee_id=ctrl["assignee_id"])
    notes, expires_at = _s(notes), _s(expires_at)
    content = await file.read(MAX_FILE_SIZE + 1)
    try:
        fid, vault_id = ds.create_vault_backed_evidence_file({
        "replace_id": eid,
        "control_id": control_id,
        "original_name": file.filename,
        "mime_type": file.content_type or "",
        "notes": notes,
        "expires_at": expires_at,
        }, content, request.state.user)
    except ValueError as exc:
        raise HTTPException(413 if len(content) > MAX_FILE_SIZE else 400, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    ds.log_activity(_uid(request), "replace_evidence", "grid_evidence_files", fid,
                    f"v{ds.get_evidence_file(fid).get('version', '?')} — {file.filename}")
    return JSONResponse({"id": fid, "vault_evidence_id": vault_id}, status_code=201)


@router.delete("/api/evidence/file/{eid}")
@require_capability("grid.evidence.delete")
async def api_evidence_delete(request: Request, eid: int):
    _evidence_file_control_in_scope_or_404(request, eid)
    ef = ds.get_evidence_file(eid)
    try:
        ds.delete_evidence_file(eid)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    # Only remove an unreviewed GRID-owned file after its database record has
    # been deleted. Never unlink a Vault or ARIA artifact through this route.
    if ef and ef.get("file_path"):
        root = UPLOAD_DIR.resolve()
        p = Path(ef["file_path"]).resolve()
        try:
            if p.is_relative_to(root) and p.is_file():
                p.unlink()
        except OSError:
            pass  # the database action succeeded; an orphan can be swept later
    ds.log_activity(_uid(request), "delete_evidence", "grid_evidence_files", eid)
    return JSONResponse({"ok": True})


# ═════════════════════════════════════════════════════════════════════════════
# EVIDENCE DOWNLOAD
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/evidence/file/{eid}/download")
@require_capability("module.grid.access")
async def api_evidence_download(request: Request, eid: int):
    """Download a single evidence file.
    ARIA-linked evidence (file_path starts with aria://) redirects to the
    ARIA document download endpoint instead of serving a local file.
    """
    from fastapi.responses import RedirectResponse
    _evidence_file_control_in_scope_or_404(request, eid)
    ef = ds.get_evidence_file(eid)
    if not ef:
        raise HTTPException(404, "Evidence file not found")
    fp_str = ef.get("file_path") or ""
    vault_id = _vault_reference(ef)
    if vault_id is not None:
        # The Vault endpoint checks current tenant and unit access before serving bytes.
        return RedirectResponse(url=f"/evidence/api/items/{vault_id}/download", status_code=302)
    # PLAN-35 T09 (section 10.3): "Update GRID policy-reference resolution
    # to authorize both the GRID record and the ARIA version before
    # serving the file." A version-keyed evidence file (created by
    # policy_publication.py) stores this virtual path rather than a real
    # one, so downloading it always re-enters ARIA's own scope check
    # (api_download_policy_version) instead of serving bytes straight from
    # whatever path happens to be on the row.
    if fp_str.startswith("aria://policy-versions/"):
        version_id = fp_str.rsplit("/", 1)[-1]
        return RedirectResponse(url=f"/aria/api/policy-versions/{version_id}/download", status_code=302)
    if fp_str.startswith("aria://documents/"):
        # Extract the ARIA document id from the virtual path and redirect
        aria_doc_id = fp_str.split("/")[-1]
        # Resolve to doc_id string via DB for the ARIA download URL
        from oneforall.database import get_db as _gdb
        db2 = _gdb()
        try:
            row = db2.execute(
                "SELECT doc_id FROM aria_documents WHERE id=%s", (aria_doc_id,)
            ).fetchone()
        finally:
            db2.close()
        if not row:
            raise HTTPException(404, "Linked ARIA document not found")
        return RedirectResponse(url=f"/aria/documents/{row[0]}/download", status_code=302)
    fp = _legacy_grid_file(fp_str)
    if fp is None:
        raise HTTPException(404, "Physical file missing")
    safe_orig = _zip_leaf(ef.get("original_name") or ef.get("filename") or "file").replace('"', "'")
    return FileResponse(
        path=str(fp),
        filename=safe_orig,
        media_type=ef.get("mime_type") or "application/octet-stream",
    )


@router.get("/api/evidence/{control_id}/download-all")
@require_capability("module.grid.access")
async def api_evidence_download_all(request: Request, control_id: int):
    """Download all evidence files for a control as a ZIP archive."""
    _control_in_scope_or_404(request, control_id)
    ev = ds.get_evidence(control_id)
    files = ev.get("files", []) if ev else []
    if not files:
        raise HTTPException(404, "No evidence files for this control")

    buf = io.BytesIO()
    aria_links: list[str] = []
    unavailable_vault = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        seen_names: dict[str, int] = {}
        for f in files:
            fp_str = f.get("file_path") or ""
            if fp_str.startswith("aria://"):
                # Collect ARIA-linked document titles for the index file
                aria_links.append(
                    f"{f.get('original_name','Untitled')} — download from ARIA Policy Library"
                )
                continue
            vault_id = _vault_reference(f)
            if vault_id is not None:
                fp = _vault_file_for_zip(request.state.user, vault_id)
                if fp is None:
                    unavailable_vault += 1
                    continue
            else:
                fp = _legacy_grid_file(fp_str)
            if fp is None:
                continue
            orig = _zip_leaf(f.get("original_name") or f.get("filename") or "file")
            # De-duplicate names inside the ZIP
            if orig in seen_names:
                seen_names[orig] += 1
                base, ext = os.path.splitext(orig)
                orig = f"{base}_{seen_names[orig]}{ext}"
            else:
                seen_names[orig] = 0
            zf.write(fp, orig)
        if aria_links:
            zf.writestr(
                "ARIA_Policy_Documents.txt",
                "The following policies are linked from the ARIA library.\n"
                "Download them individually from ARIA > Documents.\n\n"
                + "\n".join(f"- {ln}" for ln in aria_links),
            )
        if unavailable_vault:
            zf.writestr("Vault_Items_Unavailable.txt",
                        f"{unavailable_vault} linked Vault item(s) were not included because "
                        "their current file or access was unavailable. Review them in the Vault.")
    buf.seek(0)

    ctrl = ds.get_control(control_id)
    ctrl_label = (ctrl.get("control_id") or ctrl.get("name") or str(control_id)) if ctrl else str(control_id)
    from core.report_kit import identity
    from core.report_kit.identity import download_headers
    zip_name = identity.safe_filename(f"evidence_{ctrl_label}", "zip")      # a control name may hold a quote or a non Latin letter

    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers=download_headers(zip_name),
    )


# ═════════════════════════════════════════════════════════════════════════════
# BULK EVIDENCE OPERATIONS
# ═════════════════════════════════════════════════════════════════════════════

@router.put("/api/evidence/bulk-approve")
@require_capability("grid.evidence.approve")
async def api_evidence_bulk_approve(request: Request):
    """Approve or reject multiple evidence files at once."""
    body = await _json_body(request)
    eids = body.get("ids", [])
    if not eids or not isinstance(eids, list) or len(eids) > 500:
        raise HTTPException(400, "ids (a list of up to 500 evidence file IDs) required")
    if not all(type(e) is int and e > 0 for e in eids):
        raise HTTPException(422, "ids must be whole numbers")
    status, reason = _review_decision_or_422(body.get("status"), body.get("comment"))
    user = request.state.user
    count, skipped = ds.bulk_approve_evidence(
        eids, status, _uid(request), bu_scope=bu_scope_ids(user), reason=reason,
        may_review=lambda audit_id: _team.may_work_on(user, audit_id) and _team.may_read(user, audit_id))
    ds.log_activity(_uid(request), "bulk_approve_evidence", "grid_evidence_files", 0,
                    f"{count} files → {status}")
    return JSONResponse({"ok": True, "count": count, "skipped": skipped})


@router.get("/api/evidence-all")
@require_capability("module.grid.access")
async def api_evidence_all(request: Request):
    """List all evidence files across audits with optional filters."""
    raw_audit_id = request.query_params.get("audit_id")
    audit_id = _parse_audit_id(raw_audit_id) if raw_audit_id else None
    if audit_id is not None:
        _audit_in_scope_or_404(request, audit_id)
    status = request.query_params.get("status")
    mime_type = request.query_params.get("mime_type")
    return JSONResponse([_public_grid_file(item) for item in ds.get_all_evidence(
        audit_id=audit_id,
        status=status or None,
        mime_type=mime_type or None,
        user=request.state.user,
    )])


@router.get("/api/evidence-completeness/{audit_id}")
@require_capability("module.grid.access")
async def api_evidence_completeness(request: Request, audit_id: int):
    """Return evidence completeness stats for an audit."""
    _audit_in_scope_or_404(request, audit_id)
    return JSONResponse(ds.get_evidence_completeness(audit_id))


@router.get("/api/evidence/audit/{audit_id}/download-all")
@require_capability("grid.report.view")
async def api_evidence_audit_download_all(request: Request, audit_id: int):
    """Compatibility URL; now returns the complete, verified audit package."""
    return await api_audit_package(request, audit_id)


@router.get("/api/audits/{audit_id}/package")
@require_capability("grid.report.view")
async def api_audit_package(request: Request, audit_id: int):
    """Export the authorized audit slice as a complete, verified review copy."""
    from modules.grid.audit_package import PackageUnavailable, build_package
    from core.report_kit.identity import download_headers, safe_filename

    _audit_in_scope_or_404(request, audit_id)
    if not _report_readable(request, audit_id):
        raise HTTPException(404, "Audit package not available")
    audit = ds.get_audit(audit_id)
    if not audit:
        raise HTTPException(404, "Audit not found")
    filters = {key: request.query_params.get(key, "").strip() for key in
               ("control_status", "risk_level", "finding_status")}
    if any(len(value) > 50 for value in filters.values()):
        raise HTTPException(422, "Audit package filter is too long")
    controls = ds.list_controls(audit_id=audit_id, status=filters["control_status"] or None,
                                risk_level=filters["risk_level"] or None,
                                bu_scope=bu_scope_ids(request.state.user))
    controls = _only_visible(request, controls)
    selected = {int(c["id"]) for c in controls}
    files = [f for f in ds.get_all_evidence(audit_id=audit_id, user=request.state.user)
             if int(f["control_id"]) in selected]
    findings = [f for f in _only_visible(request, ds.list_ncs(
        audit_id=audit_id, status=filters["finding_status"] or None,
        bu_scope=bu_scope_ids(request.state.user)))
        if not f.get("control_id") or int(f["control_id"]) in selected]
    if filters["control_status"] or filters["risk_level"]:
        findings = [f for f in findings if f.get("control_id") and int(f["control_id"]) in selected]
    db = get_db()
    try:
        checklist = [dict(r) for r in db.execute(
            "SELECT ei.id, ei.control_id, ei.name, ei.description, ei.required FROM grid_evidence_items ei "
            "JOIN grid_controls c ON c.id=ei.control_id WHERE c.audit_id=%s ORDER BY ei.control_id, ei.id",
            (audit_id,),
        ).fetchall() if int(r["control_id"]) in selected]
    finally:
        db.close()

    def resolve_file(file):
        vault_id = _vault_reference(file)
        if vault_id is not None:
            return _vault_file_for_package(request.state.user, vault_id)
        path = _legacy_grid_file(file.get("file_path") or "")
        return (path, None) if path else None

    # Reading, hashing and zipping up to 256 MiB must not hold the event loop: other requests keep being served.
    from functools import partial
    from starlette.concurrency import run_in_threadpool
    try:
        package = await run_in_threadpool(partial(
            build_package, audit, controls, findings, files, checklist,
            actor_id=_uid(request), filters=filters, resolve_file=resolve_file))
    except PackageUnavailable as exc:
        raise HTTPException(409, str(exc)) from exc
    try:
        ds.log_activity(_uid(request), "download_audit_package", "grid_audits", audit_id,
                        f"controls={len(controls)} files={len(files)} findings={len(findings)}")
    except Exception:
        package.unlink(missing_ok=True)
        raise
    return FileResponse(
        str(package),
        media_type="application/zip",
        headers=download_headers(safe_filename(f"audit_{audit_id}_package", "zip")),
        background=BackgroundTask(package.unlink, missing_ok=True),
    )


@router.get("/api/audits/{audit_id}/finding-heatmap")
@require_capability("grid.finding.view")
async def api_audit_finding_heatmap(request: Request, audit_id: int):
    """Count only records from the same scoped lists used by GRID drilldowns."""
    _audit_in_scope_or_404(request, audit_id)
    controls = _only_visible(request, ds.list_controls(
        audit_id=audit_id, bu_scope=bu_scope_ids(request.state.user)))
    findings = _only_visible(request, ds.list_ncs(
        audit_id=audit_id, bu_scope=bu_scope_ids(request.state.user)))
    severities = ("minor", "major", "critical")
    stages = ("Open", "RCA", "CAP Submitted", "Approved", "Implementation", "Verification", "Closed")
    cells = [{"severity": severity, "stage": stage,
              "count": sum(1 for row in findings if row.get("severity") == severity
                           and row.get("cap_status") == stage)}
             for severity in severities for stage in stages]
    other = sum(1 for row in findings if row.get("severity") not in severities
                or row.get("cap_status") not in stages)
    return JSONResponse({"audit_id": audit_id, "controls": len(controls),
                         "finding_total": len(findings), "cells": cells, "unclassified": other,
                         "coverage": "complete", "empty_label": "No findings recorded"})


# ═════════════════════════════════════════════════════════════════════════════
# EVIDENCE CHECKLIST ITEMS CRUD
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/evidence-items/{control_id}")
@require_capability("module.grid.access")
async def api_evidence_items_list(request: Request, control_id: int):
    """List evidence checklist items for a control, including approved-file counts."""
    _control_in_scope_or_404(request, control_id)
    return JSONResponse(ds.get_evidence_items(control_id))


@router.post("/api/evidence-items/{control_id}")
@require_capability("grid.evidence.upload")
async def api_evidence_items_create(request: Request, control_id: int):
    body = await _json_body(request)
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Item name is required")
    desc = (body.get("description") or "").strip()
    required = body.get("required", 1)
    ctrl = _control_in_scope_or_404(request, control_id)
    _work_or_403(request, ctrl["audit_id"], assignee_id=ctrl["assignee_id"])
    iid = ds.create_evidence_item(control_id, name, desc, required)
    ds.log_activity(_uid(request), "create_evidence_item", "grid_evidence_items", iid, name)
    return JSONResponse({"id": iid}, status_code=201)


@router.delete("/api/evidence-items/{item_id}")
@require_capability("grid.evidence.upload")
async def api_evidence_items_delete(request: Request, item_id: int):
    ctrl = _evidence_item_in_scope_or_404(request, item_id)
    _work_or_403(request, ctrl["audit_id"], assignee_id=ctrl["assignee_id"])
    ds.delete_evidence_item(item_id)
    ds.log_activity(_uid(request), "delete_evidence_item", "grid_evidence_items", item_id)
    return JSONResponse({"ok": True})


# ═════════════════════════════════════════════════════════════════════════════
# COMMENTS
# ═════════════════════════════════════════════════════════════════════════════

@router.post("/api/controls/{cid}/comments")
@require_capability("grid.control.comment")
async def api_comments_add(request: Request, cid: int):
    body = await _json_body(request)
    content = body.get("content", "").strip()
    if not content:
        raise HTTPException(400, "Comment content required")
    _control_in_scope_or_404(request, cid)
    cmid = ds.add_comment(cid, _uid(request), content)
    ds.log_activity(_uid(request), "add_comment", "grid_control_comments", cmid, f"control {cid}")
    return JSONResponse({"id": cmid}, status_code=201)


# ═════════════════════════════════════════════════════════════════════════════
# USERS (for assignee dropdown)
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/users")
@require_capability("module.grid.access")
async def api_users_list(request: Request):
    """Audit-scoped people picker; no email or organization directory exposure."""
    from core.rbac import has_capability
    from modules.grid.bulk_assignment import eligible_people

    if not (has_capability(request.state.user, "grid.control.assign")
            or has_capability(request.state.user, "grid.finding.raise")):
        raise HTTPException(403, "Audit editing access required")
    audit_id = _parse_audit_id(request.query_params.get("audit_id"))
    _audit_in_scope_or_404(request, audit_id)
    return JSONResponse(eligible_people(request.state.user, audit_id))


# ═════════════════════════════════════════════════════════════════════════════
# REMINDERS
# ═════════════════════════════════════════════════════════════════════════════

@router.post("/api/reminders")
@require_capability("grid.reminder.manage")
async def api_reminders_create(request: Request):
    body = await _json_body(request)
    body["user_id"] = _uid(request)
    raw_audit_id = body.get("audit_id")
    if raw_audit_id not in (None, ""):
        audit_id = _parse_positive_id(raw_audit_id, "audit_id")
        _audit_in_scope_or_404(request, audit_id)
        body["audit_id"] = audit_id
    raw_control_id = body.get("control_id")
    if raw_control_id not in (None, ""):
        control_id = _parse_positive_id(raw_control_id, "control_id")
        _control_in_scope_or_404(request, control_id)
        if raw_audit_id not in (None, ""):
            _control_in_audit_or_404(control_id, audit_id)
        body["control_id"] = control_id
    rid = ds.create_reminder(body)
    ds.log_activity(_uid(request), "create_reminder", "grid_reminders", rid)
    return JSONResponse({"id": rid}, status_code=201)


@router.get("/api/reminders/{audit_id}/pending")
@require_capability("grid.reminder.manage")
async def api_reminders_pending(request: Request, audit_id: int):
    _audit_in_scope_or_404(request, audit_id)
    return JSONResponse(ds.get_pending_reminders(audit_id))


# ═════════════════════════════════════════════════════════════════════════════
# NON-CONFORMANCES
# ═════════════════════════════════════════════════════════════════════════════

def _ask_nc_assignment_email(ncid: int) -> None:
    """Ask the email outbox to tell the assignee of a finding (template audit.finding: the audit reference, the due date
    and a link, not the title). Best effort: a mail problem never blocks the API response, and the finding is in the
    person's work list either way. The outbox checks at the moment of sending that the person is active, may open the
    finding and is still its assignee."""
    try:
        from core import email_outbox
        from core.email_templates import iso_or_none
        from core.timeutils import utcnow
        nc = ds.get_nc(ncid)
        if not nc or not nc.get("assigned_to"):
            return
        due = iso_or_none(nc.get("due_date") or nc.get("response_deadline"))
        db = get_db()
        try:
            email_outbox.enqueue_safely(
                db, "audit.finding", recipient_user_id=nc["assigned_to"], org_id=get_current_org(),
                route=f"/grid/?open=nc:{ncid}", fields={"reference": f"AU-{nc['audit_id']}", "due": due},
                source=("grid", "nc", ncid), purpose="assigned",
                threshold=f"{nc['assigned_to']}|{due or ''}|{utcnow():%Y%m%d%H%M}")
            db.commit()
        finally:
            db.close()
    except Exception:
        swallowed("_ask_nc_assignment_email")  # Email is best-effort; never block the API response


@router.get("/api/ncs")
@require_capability("grid.finding.view")
async def api_ncs_list(request: Request):
    raw_audit_id = request.query_params.get("audit_id")
    audit_id = _parse_audit_id(raw_audit_id) if raw_audit_id else None
    if audit_id is not None:
        _audit_in_scope_or_404(request, audit_id)
    status = request.query_params.get("status")
    cap_status = request.query_params.get("cap_status")
    return JSONResponse(_only_visible(request, ds.list_ncs(
        audit_id=audit_id,
        status=status,
        cap_status=cap_status,
        bu_scope=bu_scope_ids(request.state.user),
    )))


@router.get("/api/ncs/{ncid}")
@require_capability("grid.finding.view")
async def api_ncs_detail(request: Request, ncid: int):
    return JSONResponse(_nc_in_scope_or_404(request, ncid))


@router.post("/api/ncs")
@require_capability("grid.finding.raise")
async def api_ncs_create(request: Request):
    body = await _json_body(request)
    audit_id = _parse_audit_id(body.get("audit_id"))
    _audit_in_scope_or_404(request, audit_id)
    _work_or_403(request, audit_id)
    body["audit_id"] = audit_id
    if body.get("assigned_to") not in (None, ""):
        body["assigned_to"] = _org_person_or_422(request, body["assigned_to"], "assigned_to")
    else:
        body["assigned_to"] = None
    raw_control_id = body.get("control_id")
    if raw_control_id not in (None, ""):
        if type(raw_control_id) is int:
            control_id = raw_control_id
        elif (isinstance(raw_control_id, str) and raw_control_id.isascii()
              and raw_control_id.isdigit() and len(raw_control_id) <= 19):
            control_id = int(raw_control_id)
        else:
            raise HTTPException(422, "Valid control_id is required")
        if control_id <= 0 or control_id > 2**63 - 1:
            raise HTTPException(422, "Valid control_id is required")
        db = get_db()
        try:
            control = db.execute(
                "SELECT audit_id FROM grid_controls WHERE id=%s", (control_id,)
            ).fetchone()
        finally:
            db.close()
        if control is None or control["audit_id"] != audit_id:
            raise HTTPException(404, "Control not found for this audit")
        body["control_id"] = control_id
    else:
        body["control_id"] = None
    ncid = _check_locked(ds.create_nc, body, actor_id=_uid(request))
    ds.log_activity(_uid(request), "create_nc", "grid_non_conformances", ncid)
    if body.get("assigned_to"):
        _ask_nc_assignment_email(ncid)

    # Emit NC raised event
    nc_severity = body.get("severity", "minor")
    emit(
        GRID_NC_RAISED,
        source_module="grid",
        entity_type="non_conformance",
        entity_id=ncid,
        payload={
            "title": body.get("title", ""),
            "severity": nc_severity,
            "audit_id": body.get("audit_id"),
            "control_id": body.get("control_id"),
            "description": body.get("description", ""),
        },
        user_id=_uid(request),
    )
    # GAP-5: Major/critical NCs also fire GRID_FINDING_CREATED so that
    # finding_triggers_sentinel_check and finding_elevates_to_erm handlers run.
    if nc_severity in ("major", "critical"):
        emit(
            GRID_FINDING_CREATED,
            source_module="grid",
            entity_type="non_conformance",
            entity_id=ncid,
            payload={
                "title": body.get("title", ""),
                "severity": nc_severity,
                "audit_id": body.get("audit_id"),
                "description": body.get("description", ""),
                "finding_type": "non_conformance",
            },
            user_id=_uid(request),
        )
    return JSONResponse({"id": ncid}, status_code=201)


@router.put("/api/ncs/{ncid}")
@require_capability("grid.finding.raise")
async def api_ncs_update(request: Request, ncid: int):
    body = await _json_body(request)
    nc = _nc_in_scope_or_404(request, ncid)
    _work_or_403(request, nc["audit_id"])
    if "cap_status" in body or "status" in body:
        raise HTTPException(422, "A finding's stage changes only through its own steps: advance, revert, the "
                                 "management decision, or the owner's answer.")
    body.pop("verified_by", None)  # set by the verify step to the person who verified, never sent
    if body.get("assigned_to") not in (None, ""):
        body["assigned_to"] = _org_person_or_422(request, body["assigned_to"], "assigned_to")
    elif "assigned_to" in body:
        body["assigned_to"] = None  # an empty choice means unassigned, never "" in an integer column
    bu_scope = bu_scope_ids(request.state.user)
    # Check if assignment is changing — fetch old NC first
    new_assignee = body.get("assigned_to")
    old_nc = ds.get_nc(ncid, bu_scope=bu_scope) if new_assignee is not None else None
    if not _check_locked(ds.update_nc, ncid, body, bu_scope=bu_scope, actor_id=_uid(request)):
        raise HTTPException(404, "Non-conformance not found")
    ds.log_activity(_uid(request), "update_nc", "grid_non_conformances", ncid)
    # Send assignment email if assigned_to changed to a new user
    if (new_assignee is not None and old_nc
            and new_assignee != old_nc.get("assigned_to") and new_assignee):
        _ask_nc_assignment_email(ncid)
    return JSONResponse({"ok": True})


@router.delete("/api/ncs/{ncid}")
@require_capability("grid.nc.manage")
async def api_ncs_delete(request: Request, ncid: int):
    try:
        deleted = ds.delete_nc(ncid, bu_scope=bu_scope_ids(request.state.user))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not deleted:
        raise HTTPException(404, "Non-conformance not found")
    ds.log_activity(_uid(request), "delete_nc", "grid_non_conformances", ncid)
    return JSONResponse({"ok": True})


@router.put("/api/ncs/{ncid}/advance")
@require_capability("grid.finding.verify")
async def api_ncs_advance(request: Request, ncid: int):
    """Advance NC to next CAP lifecycle step."""
    nc = _nc_in_scope_or_404(request, ncid)
    _work_or_403(request, nc["audit_id"])
    try:
        new_status = _check_locked(ds.advance_cap_status, ncid, _uid(request))
    except ds.FindingRefused as exc:
        raise HTTPException(409, str(exc)) from exc
    if new_status is None:
        raise HTTPException(404, "Non-conformance not found")
    ds.log_activity(_uid(request), "advance_cap", "grid_non_conformances", ncid, new_status)
    return JSONResponse({"ok": True, "cap_status": new_status})


@router.put("/api/ncs/{ncid}/revert")
@require_capability("grid.finding.verify")
async def api_ncs_revert(request: Request, ncid: int):
    """Revert NC to previous CAP lifecycle step."""
    nc = _nc_in_scope_or_404(request, ncid)
    _work_or_403(request, nc["audit_id"])
    new_status = _check_locked(ds.revert_cap_status, ncid, actor_id=_uid(request))
    if new_status is None:
        raise HTTPException(404, "Non-conformance not found")
    ds.log_activity(_uid(request), "revert_cap", "grid_non_conformances", ncid, new_status)
    return JSONResponse({"ok": True, "cap_status": new_status})


@router.put("/api/ncs/{ncid}/mgmt-response")
@require_capability("grid.finding.mgmt_decide")
async def api_ncs_mgmt_response(request: Request, ncid: int):
    """Manager approves or rejects a CAP with optional response text and deadline."""
    body = await _json_body(request)
    status = body.get("status")
    if status not in ("Approved", "Rejected"):
        raise HTTPException(400, "status must be 'Approved' or 'Rejected'")
    response_text = body.get("response") or None
    response_deadline = body.get("response_deadline") or None
    _nc_in_scope_or_404(request, ncid)
    try:
        new_cap = _check_locked(ds.submit_mgmt_response,
            ncid, _uid(request), status,
            response_text=response_text,
            response_deadline=response_deadline,
        )
    except ds.FindingRefused as exc:
        raise HTTPException(409, str(exc)) from exc
    if new_cap is None:
        raise HTTPException(404, "Non-conformance not found")
    action = "approve_cap" if status == "Approved" else "reject_cap"
    ds.log_activity(_uid(request), action, "grid_non_conformances", ncid, new_cap)
    return JSONResponse({"ok": True, "cap_status": new_cap, "mgmt_status": status})


# ── NC-Evidence Links ──────────────────────────────────────────────────────

@router.get("/api/ncs/{ncid}/evidence")
@require_capability("grid.finding.view")
async def api_nc_evidence_list(request: Request, ncid: int):
    """List all evidence files linked to a non-conformance."""
    _nc_in_scope_or_404(request, ncid)
    return JSONResponse(ds.list_nc_evidence(ncid))


@router.get("/api/ncs/{ncid}/evidence/available")
@require_capability("grid.finding.raise")
async def api_nc_evidence_available(request: Request, ncid: int):
    """List evidence files from the same audit that are not yet linked."""
    nc = _nc_in_scope_or_404(request, ncid)
    _work_or_403(request, nc["audit_id"])
    return JSONResponse(ds.get_available_evidence_for_nc(ncid))


@router.post("/api/ncs/{ncid}/evidence")
@require_capability("grid.finding.raise")
async def api_nc_evidence_link(request: Request, ncid: int):
    """Link an evidence file to an NC."""
    nc = _nc_in_scope_or_404(request, ncid)
    _work_or_403(request, nc["audit_id"])
    body = await _json_body(request)
    eid = body.get("evidence_file_id")
    if not eid:
        raise HTTPException(400, "evidence_file_id required")
    if type(eid) is not int and not (isinstance(eid, str) and eid.isascii() and eid.isdigit() and len(eid) <= 19):
        raise HTTPException(422, "Valid evidence_file_id is required")
    eid = int(eid)
    if eid <= 0 or eid > 2**63 - 1:
        raise HTTPException(422, "Valid evidence_file_id is required")
    db = get_db()
    try:
        same_audit = db.execute(
            "SELECT 1 FROM grid_evidence_files ef "
            "JOIN grid_controls c ON c.id=ef.control_id "
            "JOIN grid_non_conformances nc ON nc.audit_id=c.audit_id "
            "WHERE nc.id=%s AND ef.id=%s", (ncid, eid),
        ).fetchone()
    finally:
        db.close()
    if same_audit is None:
        raise HTTPException(404, "Evidence file not found for this audit")
    link_id = _check_locked(ds.link_evidence_to_nc,
        ncid, int(eid),
        linked_by=_uid(request),
        notes=body.get("notes"),
    )
    if link_id is None:
        raise HTTPException(409, "Evidence already linked to this NC")
    ds.log_activity(_uid(request), "link_nc_evidence", "grid_nc_evidence", link_id)
    return JSONResponse({"ok": True, "link_id": link_id})


@router.delete("/api/ncs/{ncid}/evidence/{link_id}")
@require_capability("grid.finding.raise")
async def api_nc_evidence_unlink(request: Request, ncid: int, link_id: int):
    """Remove an NC-evidence link."""
    nc = _nc_in_scope_or_404(request, ncid)
    _work_or_403(request, nc["audit_id"])
    db = get_db()
    try:
        link = db.execute("SELECT nc_id FROM grid_nc_evidence WHERE id=%s", (link_id,)).fetchone()
    finally:
        db.close()
    if link is None or link["nc_id"] != ncid:
        raise HTTPException(404, "NC evidence link not found")
    _check_locked(ds.unlink_evidence_from_nc, link_id, actor_id=_uid(request))
    ds.log_activity(_uid(request), "unlink_nc_evidence", "grid_nc_evidence", link_id)
    return JSONResponse({"ok": True})


# ── Finding history and comments (audit workflow plan, B1 and B2) ────────────

@router.get("/api/ncs/{ncid}/history")
@require_capability("grid.finding.view")
async def api_nc_history(request: Request, ncid: int):
    _nc_in_scope_or_404(request, ncid)
    return JSONResponse(ds.list_nc_events(ncid))


@router.get("/api/ncs/{ncid}/comments")
@require_capability("grid.finding.view")
async def api_nc_comments(request: Request, ncid: int):
    _nc_in_scope_or_404(request, ncid)
    return JSONResponse(ds.list_nc_comments(ncid))


@router.get("/api/ncs/{ncid}/mention-candidates")
@require_capability("grid.finding.comment")
async def api_nc_mention_candidates(request: Request, ncid: int):
    from modules.grid.bulk_assignment import mention_people

    nc = _nc_in_scope_or_404(request, ncid)
    return JSONResponse([p for p in mention_people(request.state.user, nc["audit_id"])
                         if p["id"] != _uid(request)])


@router.post("/api/ncs/{ncid}/comments")
@require_capability("grid.finding.comment")
async def api_nc_comment_add(request: Request, ncid: int):
    """Anyone who may read the finding may discuss it, an external auditor included (their one write besides control
    comments); refused once the audit is locked."""
    _nc_in_scope_or_404(request, ncid)
    body = await _json_body(request)
    content = body.get("content")
    if not isinstance(content, str):
        raise HTTPException(422, "Write a comment first.")
    mention_ids = body.get("mention_ids", [])
    if (not isinstance(mention_ids, list) or len(mention_ids) > 10
            or any(type(value) is not int or value <= 0 for value in mention_ids)
            or len(set(mention_ids)) != len(mention_ids)):
        raise HTTPException(422, "Choose up to 10 distinct people to mention")
    try:
        cmid, notified = _check_locked(ds.add_nc_comment, ncid, _uid(request), content,
                                       mention_ids=mention_ids, actor=request.state.user)
    except ds.FindingRefused as exc:
        raise HTTPException(422, str(exc)) from exc
    ds.log_activity(_uid(request), "add_nc_comment", "grid_nc_comments", cmid, f"finding {ncid}")
    return JSONResponse({"id": cmid, "notified_count": len(notified),
                         "skipped_count": len(mention_ids) - len(notified)}, status_code=201)


# ═════════════════════════════════════════════════════════════════════════════
# VENDORS
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/vendors")
@require_capability("grid.vendor.manage")
async def api_vendors_list(request: Request):
    status = request.query_params.get("status")
    risk = request.query_params.get("risk_level")
    return JSONResponse(ds.list_vendors(status=status, risk_level=risk))


@router.get("/api/vendors/{vid}")
@require_capability("grid.vendor.manage")
async def api_vendors_detail(request: Request, vid: int):
    v = ds.get_vendor(vid)
    if not v:
        raise HTTPException(404, "Vendor not found")
    return JSONResponse(v)


@router.post("/api/vendors")
@require_capability("grid.vendor.manage")
async def api_vendors_create(request: Request):
    body = await _json_body(request)
    vid = ds.create_vendor(body)
    ds.log_activity(_uid(request), "create_vendor", "grid_vendors", vid)
    vendor = ds.get_vendor(vid)
    emit("vendor.created", source_module="grid", entity_type="vendor", entity_id=vid,
         payload={"name": (vendor or {}).get("name", ""), "canonical_id": (vendor or {}).get("canonical_id"),
                  "source_module": "grid"},
         user_id=_uid(request))
    return JSONResponse({"id": vid}, status_code=201)


@router.put("/api/vendors/{vid}")
@require_capability("grid.vendor.manage")
async def api_vendors_update(request: Request, vid: int):
    body = await _json_body(request)
    ds.update_vendor(vid, body)
    ds.log_activity(_uid(request), "update_vendor", "grid_vendors", vid)
    return JSONResponse({"ok": True})


@router.delete("/api/vendors/{vid}")
@require_capability("grid.vendor.manage")
async def api_vendors_delete(request: Request, vid: int):
    ds.delete_vendor(vid)
    ds.log_activity(_uid(request), "delete_vendor", "grid_vendors", vid)
    return JSONResponse({"ok": True})


@router.get("/api/vendors/{vid}/cross-module")
@require_capability("grid.vendor.manage")
async def api_vendor_cross_module(request: Request, vid: int):
    v = ds.get_vendor(vid)
    if not v or not v.get("canonical_id"):
        return JSONResponse({"modules": {}, "flags": [], "canonical_id": None})
    from core.vendor_link import get_cross_module_profile
    db = get_db()
    try:
        return JSONResponse(get_cross_module_profile(db, v["canonical_id"], request.state.user))
    finally:
        db.close()


@router.post("/api/vendors/{vid}/assessments")
@require_capability("grid.vendor.manage")
async def api_vendor_assessments_create(request: Request, vid: int):
    body = await _json_body(request)
    body["assessed_by"] = _uid(request)
    vasid = ds.create_vendor_assessment(vid, body)
    ds.log_activity(_uid(request), "create_assessment", "grid_vendor_assessments", vasid)
    return JSONResponse({"id": vasid}, status_code=201)


# ═════════════════════════════════════════════════════════════════════════════
# APPROVALS
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/approvals/{evidence_id}")
@require_capability("module.grid.access")
async def api_approvals_list(request: Request, evidence_id: int):
    _evidence_file_control_in_scope_or_404(request, evidence_id)
    return JSONResponse(ds.get_approvals(evidence_id))


@router.post("/api/approvals/{evidence_id}")
@require_capability("grid.evidence.approve")
async def api_approvals_request(request: Request, evidence_id: int):
    ctrl = _control_in_scope_or_404(request, _evidence_file_control_in_scope_or_404(request, evidence_id))
    _work_or_403(request, ctrl["audit_id"])
    body = await _json_body(request)
    raw = body.get("approver_id")
    approver_id = (_uid(request) if raw in (None, "") or str(raw) == str(_uid(request))
                   else _org_person_or_422(request, raw, "approver_id"))
    apid = ds.request_approval(evidence_id, approver_id)
    ds.log_activity(_uid(request), "request_approval", "grid_approvals", apid)
    return JSONResponse({"id": apid}, status_code=201)


@router.put("/api/approvals/{approval_id}/decide")
@require_capability("grid.evidence.approve")
async def api_approvals_decide(request: Request, approval_id: int):
    evidence_id = _approval_in_scope_or_404(request, approval_id)
    ctrl = _control_in_scope_or_404(request, _evidence_file_control_in_scope_or_404(request, evidence_id))
    _work_or_403(request, ctrl["audit_id"])
    body = await _json_body(request)
    status, reason = _review_decision_or_422(body.get("status"), body.get("comments"))
    try:
        _check_locked(ds.decide_approval, approval_id, status, reason, _uid(request))
    except ds.ReviewRefused as exc:
        raise HTTPException(409, str(exc)) from None
    ds.log_activity(_uid(request), "decide_approval", "grid_approvals", approval_id, status)
    return JSONResponse({"ok": True})


# ═════════════════════════════════════════════════════════════════════════════
# CROSS-MAPPINGS
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/mappings/{audit_id}")
@require_capability("grid.cross_mapping.manage")
async def api_mappings_list(request: Request, audit_id: int):
    _audit_in_scope_or_404(request, audit_id)
    return JSONResponse(ds.list_mappings(audit_id, bu_scope=bu_scope_ids(request.state.user)))


@router.post("/api/mappings")
@require_capability("grid.cross_mapping.manage")
async def api_mappings_create(request: Request):
    body = await _json_body(request)
    source_id = _parse_positive_id(body.get("source_control_id"), "source_control_id")
    target_id = _parse_positive_id(body.get("target_control_id"), "target_control_id")
    _control_in_scope_or_404(request, source_id)
    _control_in_scope_or_404(request, target_id)
    mid = ds.create_mapping(
        source_id, target_id,
        body.get("mapping_type", "equivalent"), body.get("confidence"),
    )
    ds.log_activity(_uid(request), "create_mapping", "grid_control_mappings", mid)
    return JSONResponse({"id": mid}, status_code=201)


@router.post("/api/mappings/bulk")
@require_capability("grid.cross_mapping.manage")
async def api_mappings_bulk(request: Request):
    body = await _json_body(request)
    mappings = body.get("mappings", [])
    validated = []
    for m in mappings:
        source_id = _parse_positive_id(m.get("source_control_id"), "source_control_id")
        target_id = _parse_positive_id(m.get("target_control_id"), "target_control_id")
        _control_in_scope_or_404(request, source_id)
        _control_in_scope_or_404(request, target_id)
        validated.append({**m, "source_control_id": source_id, "target_control_id": target_id})
    ds.save_mappings_bulk(validated)
    ds.log_activity(_uid(request), "bulk_save_mappings", "grid_control_mappings", 0,
                    f"{len(validated)} mappings")
    return JSONResponse({"ok": True, "count": len(validated)})


@router.delete("/api/mappings/{mid}")
@require_capability("grid.cross_mapping.manage")
async def api_mappings_delete(request: Request, mid: int):
    _mapping_in_scope_or_404(request, mid)
    ds.delete_mapping(mid)
    ds.log_activity(_uid(request), "delete_mapping", "grid_control_mappings", mid)
    return JSONResponse({"ok": True})


# ═════════════════════════════════════════════════════════════════════════════
# SHARE LINKS
# ═════════════════════════════════════════════════════════════════════════════

@router.post("/api/share-links")
@require_capability("grid.share.manage")
async def api_share_create(request: Request):
    body = await _json_body(request)
    audit_id = _parse_audit_id(body.get("audit_id"))
    _audit_in_scope_or_404(request, audit_id)
    body["audit_id"] = audit_id
    raw_email = body.get("auditor_email")
    if raw_email is not None and not isinstance(raw_email, str):
        raise HTTPException(422, "Valid auditor_email is required")
    auditor_email = (raw_email or "").strip()
    expires_days = body.get("expires_days", 30)
    if type(expires_days) is not int or not 1 <= expires_days <= 365:
        raise HTTPException(422, "expires_days must be between 1 and 365")
    if auditor_email:
        # Invitations require an existing account in this organization. A
        # share token adds access to one audit; it does not create a login.
        db = get_db()
        try:
            recipient = db.execute(
                "SELECT u.id, COALESCE(o.slug, 'public') AS org_slug, o.status AS org_status "
                "FROM users u LEFT JOIN organizations o ON o.id=u.org_id "
                "WHERE LOWER(u.email)=LOWER(%s) AND u.is_active=1",
                (auditor_email,),
            ).fetchone()
            roles = []
            if recipient is not None:
                roles = [
                    row["role_key"] for row in db.execute(
                        "SELECT role_key FROM user_roles WHERE user_id=%s",
                        (recipient["id"],),
                    ).fetchall()
                ]
        finally:
            db.close()
        from core.rbac import has_capability
        if (
            recipient is None
            or recipient["org_slug"] != (request.state.user.get("org_slug") or "public")
            or (recipient["org_status"] is not None and recipient["org_status"] != "active")
            or not has_capability({"roles": roles}, "module.grid.access")
        ):
            raise HTTPException(422, "Auditor needs an active account with GRID access in this organization")
    origin = _configured_share_origin_or_503() if auditor_email else None
    result = ds.create_share_link(
        audit_id, _uid(request),
        auditor_email or None, expires_days,
    )
    ds.log_activity(_uid(request), "create_share_link", "grid_share_links", result["id"])

    # ── Send email notification if auditor_email provided ───────────────
    if auditor_email:
        from modules.grid.email_service import send_email, audit_share_html

        audit = ds.get_audit(audit_id)
        audit_name = audit.get("name", "Audit") if audit else "Audit"

        share_url = f"{origin}/grid/api/share-links/validate/{result['token']}"

        creator = request.state.user.get("full_name") or request.state.user.get("username", "")

        outcome = send_email(
            to=auditor_email,
            subject="ThemisIQ: audit access granted",
            body_html=audit_share_html(
                auditor_name=body.get("auditor_name", ""),
                audit_name=audit_name,
                share_url=share_url,
                expires_at=result.get("expires_at", ""),
                created_by=creator,
            ),
        )
        # What the provider said, so the creator knows whether to pass the link on themselves
        result["email_status"] = (outcome or {}).get("status") or "unknown"

    return JSONResponse(result, status_code=201)


@router.get("/api/share-links/{audit_id}")
@require_capability("grid.share.manage")
async def api_share_list(request: Request, audit_id: int):
    _audit_in_scope_or_404(request, audit_id)
    return JSONResponse(ds.list_share_links(audit_id))


@router.get("/api/share-links/validate/{token}", response_class=HTMLResponse)
@require_capability("module.grid.access")
async def api_share_validate(request: Request, token: str):
    """Open a read-only audit view for a signed-in holder of this share link."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise HTTPException(404, "Invalid or expired share link")
    link = ds.validate_share_link(token, recipient_email=request.state.user["email"])
    if not link:
        raise HTTPException(404, "Invalid or expired share link")
    db = get_db()
    try:
        audit = db.execute(
            "SELECT id, name, audit_type, status, scope, objective, "
            "criteria, methodology, conclusion, start_date, end_date, audit_date "
            "FROM grid_audits WHERE id=%s",
            (link["audit_id"],),
        ).fetchone()
        if audit is None:
            raise HTTPException(404, "Invalid or expired share link")
        controls = db.execute(
            "SELECT control_id, name, description, risk_level, status, due_date "
            "FROM grid_controls WHERE audit_id=%s ORDER BY control_id",
            (link["audit_id"],),
        ).fetchall()
        findings = db.execute(
            "SELECT title, description, severity, status, due_date "
            "FROM grid_non_conformances WHERE audit_id=%s ORDER BY created_at",
            (link["audit_id"],),
        ).fetchall()
    finally:
        db.close()
    response = _templates.TemplateResponse(request, "shared_audit.html", {
        "audit": dict(audit),
        "controls": [dict(row) for row in controls],
        "findings": [dict(row) for row in findings],
        "expires_at": link.get("expires_at"),
    })
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response

@router.put("/api/share-links/{sid}/revoke")
@require_capability("grid.share.manage")
async def api_share_revoke(request: Request, sid: int):
    _share_link_in_scope_or_404(request, sid)
    ds.revoke_share_link(sid)
    ds.log_activity(_uid(request), "revoke_share_link", "grid_share_links", sid)
    return JSONResponse({"ok": True})


# ═════════════════════════════════════════════════════════════════════════════
# TIMELINE
# ═════════════════════════════════════════════════════════════════════════════

@router.put("/api/timeline/{tid}")
@require_capability("grid.audit.edit")
async def api_timeline_update(request: Request, tid: int):
    _timeline_in_scope_or_404(request, tid)
    body = await _json_body(request)
    ds.update_timeline(tid, body)
    ds.log_activity(_uid(request), "update_timeline", "grid_timeline", tid)
    return JSONResponse({"ok": True})


# ═════════════════════════════════════════════════════════════════════════════
# COMPLIANCE SCORES
# ═════════════════════════════════════════════════════════════════════════════

@router.post("/api/scores/{audit_id}")
@require_capability("grid.audit.edit")
async def api_scores_record(request: Request, audit_id: int):
    _audit_in_scope_or_404(request, audit_id)
    body = await _json_body(request)
    sid = ds.record_score(audit_id, body.get("score", 0), body.get("details"))
    ds.log_activity(_uid(request), "record_score", "grid_compliance_scores", sid,
                    f"audit {audit_id}: {body.get('score', 0)}")
    return JSONResponse({"id": sid}, status_code=201)


@router.get("/api/scores/{audit_id}")
@require_capability("module.grid.access")
async def api_scores_list(request: Request, audit_id: int):
    _audit_in_scope_or_404(request, audit_id)
    limit = int(request.query_params.get("limit", "60"))
    return JSONResponse(ds.list_scores(audit_id, limit))


# ═════════════════════════════════════════════════════════════════════════════
# ACTIVITY LOG
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/activity")
@require_capability("module.grid.access")
async def api_activity_list(request: Request):
    try:
        limit = max(1, min(int(request.query_params.get("limit", "50")), 200))
    except ValueError:
        raise HTTPException(422, "limit must be a whole number") from None
    rows = ds.list_activity(limit)
    visible = _team.visible_audit_ids(request.state.user)
    if visible is not None:  # an external auditor: only the audits they are on the team of
        rows = [r for r in rows if r.get("entity_type") == "grid_audits" and r.get("entity_id") in visible]
    return JSONResponse(rows)


# ═════════════════════════════════════════════════════════════════════════════
# DASHBOARD STATS (all audits)
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/dashboard")
@require_capability("module.grid.access")
async def api_dashboard(request: Request):
    """Summary stats across all audits for the dashboard view."""
    audits = _only_visible(request, ds.list_audits(bu_scope=bu_scope_ids(request.state.user)), "id")
    total_audits = len(audits)
    total_controls = sum(a.get("total_controls", 0) for a in audits)
    complete_controls = sum(a.get("complete_controls", 0) for a in audits)
    return JSONResponse({
        "totalAudits": total_audits,
        "totalControls": total_controls,
        "completeControls": complete_controls,
        "completionPct": round(complete_controls / total_controls * 100) if total_controls else 0,
        "audits": audits,
    })


# ═════════════════════════════════════════════════════════════════════════════
# AI ENDPOINTS
# ═════════════════════════════════════════════════════════════════════════════

@router.post("/api/ai/parse-checklist")
@require_capability("grid.ai.parse_checklist")
async def api_ai_parse_checklist(request: Request,
                                  file: UploadFile = File(...),
                                  framework_name: str = Form("ISO 27001"),
                                  skip_ai: str = Form("false")):
    """Upload a checklist file (Excel/CSV) and extract controls with AI risk scoring."""
    framework_name = _s(framework_name)
    content = await file.read()
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(413, f"File too large (max {MAX_FILE_SIZE // 1024 // 1024}MB)")

    ext = Path(file.filename or "").suffix.lower() if file.filename else ""
    do_skip = skip_ai.lower() == "true"

    try:
        controls = ai.parse_checklist_file(content, framework_name, do_skip, ext)
    except RuntimeError as e:
        raise HTTPException(400, str(e))

    if not controls:
        raise HTTPException(400, "No controls found in this file.")

    return JSONResponse({
        "success": True,
        "controls": controls,
        "count": len(controls),
        "ai_scored": not do_skip,
        "message": (
            f"Extracted {len(controls)} controls (no AI scoring)"
            if do_skip
            else f"Extracted and AI-scored {len(controls)} controls"
        ),
    }, status_code=201)


@router.get("/api/ai/gap-analysis/{audit_id}")
@require_capability("grid.ai.gap_analysis")
async def api_ai_gap_analysis(request: Request, audit_id: int):
    """Run AI gap analysis for an audit."""
    _audit_in_scope_or_404(request, audit_id)
    audit = ds.get_audit(audit_id)
    if not audit:
        raise HTTPException(404, "Audit not found")

    controls = audit.get("controls", [])
    framework = audit.get("framework_name", "Unknown")

    try:
        analysis = ai.generate_gap_analysis(controls, framework)
    except RuntimeError as e:
        raise HTTPException(502, str(e))

    return JSONResponse({"success": True, "analysis": analysis})


@router.post("/api/ai/suggest-control")
@require_capability("grid.ai.gap_analysis")
async def api_ai_suggest_control(request: Request):
    """Get AI-suggested details for a control."""
    body = await _json_body(request)
    name = body.get("name", "")
    framework = body.get("framework", "")
    if not name or not framework:
        raise HTTPException(400, "name and framework required")

    try:
        suggestion = ai.suggest_control_details(
            body.get("control_id", ""), name, framework
        )
    except RuntimeError as e:
        raise HTTPException(502, str(e))

    return JSONResponse({"success": True, "suggestion": suggestion})


@router.post("/api/audits/{audit_id}/ai-checklist")
@require_capability("grid.control.assign")
async def api_ai_checklist(request: Request, audit_id: int):
    """Generate AI post-incident checklist for an audit linked to a breach/incident."""
    _audit_in_scope_or_404(request, audit_id)
    audit = ds.get_audit(audit_id)
    if not audit:
        raise HTTPException(404, "Audit not found")

    incident = ds.get_incident_source_for_audit(audit_id)
    if not incident:
        raise HTTPException(400, "No linked incident found for this audit")

    regulations = ds.get_active_regulations()
    policies = ds.get_aria_policy_titles(request.state.user)

    try:
        items = ai.generate_incident_checklist(incident, regulations, policies)
    except Exception:
        items = ai._stub_incident_checklist(incident)

    vault_matches = {}
    evidence_names = []
    for item in items:
        er = item.get("evidence_required") or []
        if isinstance(er, str):
            er = [e.strip() for e in er.split(",") if e.strip()]
        evidence_names.extend(er)
    if evidence_names:
        vault_matches = ds.search_vault_for_evidence(request.state.user, evidence_names)

    for item in items:
        ev_req = item.get("evidence_required") or []
        if isinstance(ev_req, str):
            ev_req = [e.strip() for e in ev_req.split(",") if e.strip()]
        matched = []
        for part in ev_req:
            part = part.strip()
            if part and part in vault_matches and vault_matches[part]:
                matched.append({"name": part, "vault_items": vault_matches[part]})
            elif part:
                matched.append({"name": part, "vault_items": []})
        item["evidence_matches"] = matched

    return JSONResponse({
        "success": True,
        "incident": {
            "title": incident.get("title", ""),
            "severity": incident.get("severity", ""),
            "type": incident.get("type", ""),
            "source_module": incident.get("source_module", ""),
        },
        "items": items,
    })


@router.post("/api/ai/generate-report/{audit_id}")
@require_capability("grid.ai.report")
async def api_ai_generate_report(request: Request, audit_id: int):
    """Generate the AI narrative for an audit report, from the same figures the report itself shows, and say whether every
    number in it was found in those figures."""
    from modules.grid import report_service as rpt

    _audit_in_scope_or_404(request, audit_id)
    data = rpt.gather(audit_id)
    if not data:
        raise HTTPException(404, "Audit not found")
    fig = rpt.figures(data)
    try:
        narrative = ai.generate_report_narrative(rpt.narrative_inputs(data, fig))
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    checked, note = rpt.checked_narrative(data, fig, narrative)
    return JSONResponse({"success": True, "narrative": narrative, "verified": checked is not None, "narrative_check": note})


@router.post("/api/ai/chat")
@require_capability("grid.ai.gap_analysis")
async def api_ai_chat(request: Request):
    """Compliance assistant chat."""
    body = await _json_body(request)
    message = body.get("message", "").strip()
    if not message:
        raise HTTPException(400, "message required")

    context = {}
    audit_id = body.get("audit_id")
    if audit_id:
        audit = ds.get_audit(int(audit_id))
        if audit:
            controls = audit.get("controls", [])
            complete = sum(1 for c in controls if c.get("status") == "Complete")
            context = {
                "framework": audit.get("framework_name"),
                "total": len(controls),
                "complete": complete,
                "pct": round(complete / len(controls) * 100) if controls else 0,
            }

    try:
        answer = ai.ask_compliance_ai(message, context)
    except RuntimeError as e:
        raise HTTPException(502, str(e))

    return JSONResponse({"success": True, "answer": answer})


# ═════════════════════════════════════════════════════════════════════════════
# REMOTE AUDIT SESSIONS
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/remote-sessions")
@require_capability("grid.audits.manage")
async def api_remote_sessions_list(request: Request):
    """List remote audit sessions, optionally filtered by audit_id."""
    raw_audit_id = request.query_params.get("audit_id")
    from database import get_db
    db = get_db()
    try:
        if raw_audit_id:
            audit_id = _parse_positive_id(raw_audit_id, "audit_id")
            _audit_in_scope_or_404(request, audit_id)
            rows = db.execute(
                "SELECT rs.*, u.full_name as auditor_name FROM grid_remote_sessions rs "
                "LEFT JOIN users u ON rs.auditor_id = u.id "
                "WHERE rs.audit_id = %s ORDER BY rs.scheduled_start DESC", (audit_id,)
            ).fetchall()
        else:
            q = (
                "SELECT rs.*, u.full_name as auditor_name FROM grid_remote_sessions rs "
                "LEFT JOIN users u ON rs.auditor_id = u.id "
                "LEFT JOIN grid_audits a ON a.id = rs.audit_id"
            )
            params = []
            scope = bu_scope_ids(request.state.user)
            if scope is not None:
                placeholders = ",".join(["%s"] * len(scope))
                q += f" WHERE (a.business_unit_id IS NULL OR a.business_unit_id IN ({placeholders}))"
                params = list(scope)
            q += " ORDER BY rs.scheduled_start DESC"
            rows = db.execute(q, params).fetchall()
    finally:
        db.close()
    return JSONResponse([dict(r) for r in rows])


@router.post("/api/remote-sessions", status_code=201)
@require_capability("grid.audits.manage")
async def api_remote_session_create(request: Request):
    """Create a new remote audit session."""
    data = await _json_body(request)
    raw_audit_id = data.get("audit_id")
    audit_id = None
    if raw_audit_id not in (None, ""):
        audit_id = _parse_positive_id(raw_audit_id, "audit_id")
        _audit_in_scope_or_404(request, audit_id)
    from database import get_db
    db = get_db()
    try:
        sid = insert_returning_id(
            db,
            "INSERT INTO grid_remote_sessions "
            "(audit_id, title, description, session_type, scheduled_start, scheduled_end, "
            "meeting_link, auditor_id, created_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                audit_id,
                data.get("title", "Remote Audit Session"),
                data.get("description", ""),
                data.get("session_type", "video"),
                data.get("scheduled_start"),
                data.get("scheduled_end"),
                data.get("meeting_link", ""),
                data.get("auditor_id"),
                _uid(request),
            )
        )
        db.commit()
        # Add participants if provided
        participants = data.get("participants", [])
        for p in participants:
            db.execute(
                "INSERT INTO grid_remote_participants (session_id, user_id, external_name, external_email, role) "
                "VALUES (%s,%s,%s,%s,%s)",
                (sid, p.get("user_id"), p.get("name", ""), p.get("email", ""), p.get("role", "auditee"))
            )
        db.commit()
        ds.log_activity(_uid(request), "create_remote_session", "grid_remote_sessions", sid)
    finally:
        db.close()
    return JSONResponse({"id": sid}, status_code=201)


@router.get("/api/remote-sessions/{sid}")
@require_capability("grid.audits.manage")
async def api_remote_session_get(request: Request, sid: int):
    """Get a remote session with participants and findings."""
    _remote_session_in_scope_or_404(request, sid)
    from database import get_db
    db = get_db()
    try:
        session = db.execute(
            "SELECT rs.*, u.full_name as auditor_name FROM grid_remote_sessions rs "
            "LEFT JOIN users u ON rs.auditor_id = u.id WHERE rs.id = %s", (sid,)
        ).fetchone()
        if not session:
            raise HTTPException(404, "Session not found")
        result = dict(session)
        result["participants"] = [dict(r) for r in db.execute(
            "SELECT rp.*, u.full_name FROM grid_remote_participants rp "
            "LEFT JOIN users u ON rp.user_id = u.id WHERE rp.session_id = %s", (sid,)
        ).fetchall()]
        result["findings"] = [dict(r) for r in db.execute(
            "SELECT rf.*, u.full_name as raised_by_name FROM grid_remote_findings rf "
            "LEFT JOIN users u ON rf.raised_by = u.id WHERE rf.session_id = %s ORDER BY rf.created_at", (sid,)
        ).fetchall()]
        result["notes"] = [dict(r) for r in db.execute(
            "SELECT rn.*, u.full_name FROM grid_remote_notes rn "
            "LEFT JOIN users u ON rn.user_id = u.id WHERE rn.session_id = %s ORDER BY rn.created_at", (sid,)
        ).fetchall()]
    finally:
        db.close()
    return JSONResponse(result)


@router.put("/api/remote-sessions/{sid}")
@require_capability("grid.audits.manage")
async def api_remote_session_update(request: Request, sid: int):
    """Update a remote session (status, times, link, etc.)."""
    _remote_session_in_scope_or_404(request, sid)
    data = await _json_body(request)
    from database import get_db
    db = get_db()
    try:
        allowed = ["title", "description", "status", "scheduled_start", "scheduled_end",
                   "actual_start", "actual_end", "meeting_link", "auditor_id", "session_type"]
        sets = []
        vals = []
        for k in allowed:
            if k in data:
                sets.append(f"{k} = %s")
                vals.append(data[k])
        if not sets:
            return JSONResponse({"error": "Nothing to update"}, status_code=400)
        sets.append("updated_at = CURRENT_TIMESTAMP")
        vals.append(sid)
        db.execute(f"UPDATE grid_remote_sessions SET {', '.join(sets)} WHERE id = %s", vals)
        db.commit()
        ds.log_activity(_uid(request), "update_remote_session", "grid_remote_sessions", sid)
    finally:
        db.close()
    return JSONResponse({"success": True})


@router.post("/api/remote-sessions/{sid}/start")
@require_capability("grid.audits.manage")
async def api_remote_session_start(request: Request, sid: int):
    """Mark a session as in-progress (started)."""
    _remote_session_in_scope_or_404(request, sid)
    from database import get_db
    db = get_db()
    try:
        db.execute(
            "UPDATE grid_remote_sessions SET status = 'in_progress', actual_start = CURRENT_TIMESTAMP, "
            "updated_at = CURRENT_TIMESTAMP WHERE id = %s", (sid,)
        )
        db.commit()
    finally:
        db.close()
    ds.log_activity(_uid(request), "start_remote_session", "grid_remote_sessions", sid)
    return JSONResponse({"success": True, "status": "in_progress"})


@router.post("/api/remote-sessions/{sid}/end")
@require_capability("grid.audits.manage")
async def api_remote_session_end(request: Request, sid: int):
    """Mark a session as completed."""
    _remote_session_in_scope_or_404(request, sid)
    from database import get_db
    db = get_db()
    try:
        db.execute(
            "UPDATE grid_remote_sessions SET status = 'completed', actual_end = CURRENT_TIMESTAMP, "
            "updated_at = CURRENT_TIMESTAMP WHERE id = %s", (sid,)
        )
        db.commit()
    finally:
        db.close()
    ds.log_activity(_uid(request), "end_remote_session", "grid_remote_sessions", sid)
    return JSONResponse({"success": True, "status": "completed"})


# ── Remote Session Findings ──────────────────────────────────────────────────

@router.post("/api/remote-sessions/{sid}/findings", status_code=201)
@require_capability("grid.audits.manage")
async def api_remote_finding_create(request: Request, sid: int):
    """Capture a finding during a remote audit session."""
    session_audit_id = _remote_session_in_scope_or_404(request, sid)
    data = await _json_body(request)
    raw_control_id = data.get("control_id")
    control_id = None
    if raw_control_id not in (None, ""):
        control_id = _parse_positive_id(raw_control_id, "control_id")
        _control_in_scope_or_404(request, control_id)
        _control_in_audit_or_404(control_id, session_audit_id)
    from database import get_db
    db = get_db()
    try:
        fid = insert_returning_id(
            db,
            "INSERT INTO grid_remote_findings "
            "(session_id, control_id, finding_type, severity, title, description, evidence_ref, raised_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                sid,
                control_id,
                data.get("finding_type", "observation"),
                data.get("severity", "minor"),
                data.get("title", "Untitled finding"),
                data.get("description", ""),
                data.get("evidence_ref", ""),
                _uid(request),
            )
        )
        db.commit()
    finally:
        db.close()
    ds.log_activity(_uid(request), "create_remote_finding", "grid_remote_findings", fid,
                    data.get("title", ""))
    # Emit GRID_FINDING_CREATED so ERM/event handlers can auto-create risks
    severity = data.get("severity", "minor")
    if severity in ("major", "critical"):
        emit(
            GRID_FINDING_CREATED,
            source_module="grid",
            entity_type="finding",
            entity_id=fid,
            payload={
                "title": data.get("title", ""),
                "severity": severity,
                "session_id": sid,
                "description": data.get("description", ""),
                "finding_type": data.get("finding_type", "observation"),
            },
            user_id=_uid(request),
        )
    return JSONResponse({"id": fid}, status_code=201)


@router.put("/api/remote-findings/{fid}")
@require_capability("grid.audits.manage")
async def api_remote_finding_update(request: Request, fid: int):
    """Update a remote finding (status, severity, description)."""
    _remote_finding_in_scope_or_404(request, fid)
    data = await _json_body(request)
    from database import get_db
    db = get_db()
    try:
        allowed = ["finding_type", "severity", "title", "description", "evidence_ref", "status"]
        sets = []
        vals = []
        for k in allowed:
            if k in data:
                sets.append(f"{k} = %s")
                vals.append(data[k])
        if sets:
            vals.append(fid)
            db.execute(f"UPDATE grid_remote_findings SET {', '.join(sets)} WHERE id = %s", vals)
            db.commit()
    finally:
        db.close()
    ds.log_activity(_uid(request), "update_remote_finding", "grid_remote_findings", fid)
    return JSONResponse({"success": True})


# ── Remote Session Notes ─────────────────────────────────────────────────────

@router.post("/api/remote-sessions/{sid}/notes", status_code=201)
@require_capability("grid.audits.manage")
async def api_remote_note_create(request: Request, sid: int):
    """Add a timestamped note during a remote session."""
    _remote_session_in_scope_or_404(request, sid)
    data = await _json_body(request)
    from database import get_db
    db = get_db()
    try:
        nid = insert_returning_id(
            db,
            "INSERT INTO grid_remote_notes (session_id, user_id, content, timestamp_offset) VALUES (%s,%s,%s,%s)",
            (sid, _uid(request), data.get("content", ""), data.get("timestamp_offset", 0))
        )
        db.commit()
    finally:
        db.close()
    ds.log_activity(_uid(request), "create_remote_note", "grid_remote_notes", nid)
    return JSONResponse({"id": nid}, status_code=201)


# ── Remote Session Participants ──────────────────────────────────────────────

@router.post("/api/remote-sessions/{sid}/participants", status_code=201)
@require_capability("grid.audits.manage")
async def api_remote_participant_add(request: Request, sid: int):
    """Add a participant to a remote session."""
    _remote_session_in_scope_or_404(request, sid)
    data = await _json_body(request)
    from database import get_db
    db = get_db()
    try:
        pid = insert_returning_id(
            db,
            "INSERT INTO grid_remote_participants (session_id, user_id, external_name, external_email, role) "
            "VALUES (%s,%s,%s,%s,%s)",
            (sid, data.get("user_id"), data.get("name", ""), data.get("email", ""), data.get("role", "auditee"))
        )
        db.commit()
    finally:
        db.close()
    ds.log_activity(_uid(request), "add_remote_participant", "grid_remote_participants", pid,
                    data.get("name", ""))
    return JSONResponse({"id": pid}, status_code=201)


# ── Report Downloads ────────────────────────────────────────────────────────

def _grid_report_tier(request: Request) -> str:
    tier = (request.query_params.get("tier") or "operational").strip().lower()
    if tier not in ("operational", "board"):
        raise HTTPException(400, "tier must be operational or board")
    return tier


_REPORT_MEDIA = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def _grid_report_response(request: Request, audit_id: int, fmt: str):
    """Generate the audit report in one format and return it. The figures are read once and the AI narrative (best effort,
    checked against those figures) is written from the same ones, so the narrative and the tables cannot disagree."""
    from modules.grid import report_service as rpt

    _audit_in_scope_or_404(request, audit_id)
    audit = ds.get_audit(audit_id)
    if not audit:
        raise HTTPException(404, "Audit not found")
    tier = _grid_report_tier(request)
    make = rpt.generate_pdf_report if fmt == "pdf" else rpt.generate_docx_report
    result = make(audit_id, actor=request.state.user, tier=tier, narrative_fn=ai.generate_report_narrative)

    reports_root = Path(rpt.REPORTS_DIR).resolve()
    candidate_path = Path(result["filePath"]).resolve()
    try:
        candidate_path.relative_to(reports_root)
    except ValueError:
        raise HTTPException(400, "Invalid report path")
    if not candidate_path.exists() or not candidate_path.is_file():
        raise HTTPException(404, "Generated report not found")
    filename = candidate_path.name
    file_path = str(candidate_path)

    # Auto-save report record
    try:
        kind = "Board summary" if tier == "board" else "Audit report"
        ds.create_report({
            "audit_id": audit_id,
            "report_type": fmt,
            "title": f"{audit.get('name', 'Audit')}: {kind} ({fmt.upper()})",
            "filename": filename,
            "file_path": file_path,
            "file_size": candidate_path.stat().st_size,
            "generated_by": _uid(request),
        })
    except Exception:
        pass  # Best-effort persistence

    return FileResponse(file_path, media_type=_REPORT_MEDIA[fmt], filename=filename)


@router.get("/api/reports/pdf/{audit_id}")
@require_capability("grid.ai.report")
async def api_report_pdf(request: Request, audit_id: int):
    """Generate and download the audit report as a PDF: `?tier=board` for the short summary for the board."""
    return _grid_report_response(request, audit_id, "pdf")


@router.get("/api/reports/docx/{audit_id}")
@require_capability("grid.ai.report")
async def api_report_docx(request: Request, audit_id: int):
    """Generate and download the audit report as a Word document: `?tier=board` for the short summary for the board."""
    return _grid_report_response(request, audit_id, "docx")


@router.get("/api/reports/list")
@require_capability("grid.audits.view")
async def api_reports_list(request: Request):
    """List all audits with stats for the reports view."""
    audits = _only_visible(request, ds.list_audits(bu_scope=bu_scope_ids(request.state.user)), "id")
    result = []
    for a in audits:
        stats = ds.get_audit_stats(a["id"])
        result.append({
            "id": a["id"],
            "name": a.get("name", ""),
            "framework_name": a.get("framework_name", ""),
            "audit_type": a.get("audit_type", ""),
            "status": a.get("status", ""),
            "audit_date": a.get("audit_date", ""),
            "completionPct": stats.get("completionPct", 0) if stats else 0,
            "totalControls": stats.get("total", 0) if stats else 0,
            "completeControls": stats.get("complete", 0) if stats else 0,
            "overdueControls": stats.get("overdue", 0) if stats else 0,
        })
    return JSONResponse(result)


# ═════════════════════════════════════════════════════════════════════════════
# REPORT PERSISTENCE (saved generated reports)
# ═════════════════════════════════════════════════════════════════════════════

def _report_readable(request: Request, audit_id) -> bool:
    """An external auditor reads a report only once the lead has signed the audit; before that it is an internal
    draft. Everyone else with grid.report.view reads the reports of the audits they may open."""
    if _team.visible_audit_ids(request.state.user) is None:
        return True
    return any(s.get("role") == "lead" for s in ds.get_signoffs(audit_id))


@router.get("/api/reports/saved")
@require_capability("grid.report.view")
async def api_saved_reports_list(request: Request):
    """List all saved report records, optionally filtered by audit_id."""
    raw_audit_id = request.query_params.get("audit_id")
    audit_id = _parse_positive_id(raw_audit_id, "audit_id") if raw_audit_id else None
    if audit_id is not None:
        _audit_in_scope_or_404(request, audit_id)
    rows = _only_visible(request, ds.list_reports(
        audit_id=audit_id, bu_scope=bu_scope_ids(request.state.user),
    ))
    return JSONResponse([r for r in rows if _report_readable(request, r.get("audit_id"))])


@router.get("/api/reports/saved/{rid}")
@require_capability("grid.report.view")
async def api_saved_report_detail(request: Request, rid: int):
    rpt = _report_in_scope_or_404(request, rid)
    if not _report_readable(request, rpt.get("audit_id")):
        raise HTTPException(404, "Report not found")
    return JSONResponse(rpt)


@router.get("/api/reports/saved/{rid}/download")
@require_capability("grid.report.view")
async def api_saved_report_download(request: Request, rid: int):
    """Download a previously saved report file."""
    rpt = _report_in_scope_or_404(request, rid)
    if not _report_readable(request, rpt.get("audit_id")):
        raise HTTPException(404, "Report not found")
    fp = _report_file_path_or_404(rpt)
    if not fp.is_file():
        raise HTTPException(404, "Report file missing from disk")
    media = (
        "application/pdf" if rpt.get("report_type") == "pdf"
        else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    return FileResponse(
        path=str(fp),
        filename=rpt.get("filename") or fp.name,
        media_type=media,
    )


@router.post("/api/reports/saved")
@require_capability("grid.ai.report")
async def api_saved_report_create(request: Request):
    """Save a report record (called after PDF/DOCX generation)."""
    body = await _json_body(request)
    raw_audit_id = body.get("audit_id")
    if not raw_audit_id:
        raise HTTPException(400, "audit_id required")
    audit_id = _parse_positive_id(raw_audit_id, "audit_id")
    _audit_in_scope_or_404(request, audit_id)
    body["audit_id"] = audit_id
    body.setdefault("report_type", "pdf")
    file_path = _report_file_path_or_404(body, allow_legacy=False)
    body["file_path"] = str(file_path)
    body["filename"] = file_path.name
    body["generated_by"] = _uid(request)
    rid = ds.create_report(body)
    ds.log_activity(_uid(request), "save_report", "grid_reports", rid)
    return JSONResponse({"id": rid}, status_code=201)


@router.delete("/api/reports/saved/{rid}")
@require_capability("grid.ai.report")
async def api_saved_report_delete(request: Request, rid: int):
    """Delete a saved report record and its file."""
    rpt = _report_in_scope_or_404(request, rid)
    try:
        fp = _report_file_path_or_404(rpt)
    except HTTPException:
        fp = None  # Remove a legacy unsafe record without touching its path.
    if fp is not None:
        try:
            if fp.is_file():
                fp.unlink()
        except OSError:
            pass
    ds.delete_report(rid)
    ds.log_activity(_uid(request), "delete_report", "grid_reports", rid)
    return JSONResponse({"ok": True})


# ═════════════════════════════════════════════════════════════════════════════
# FOLLOW-UP AUDIT LINKING
# ═════════════════════════════════════════════════════════════════════════════

@router.post("/api/audits/{aid}/followup")
@require_capability("grid.audit.create")
async def api_audit_create_followup(request: Request, aid: int):
    """Create a follow-up audit linked to the parent. Optionally carries forward open NCs."""
    _audit_in_scope_or_404(request, aid)
    body = await _json_body(request)
    raw_lead = body.get("lead_id")
    body["lead_id"] = (_uid(request) if raw_lead in (None, "") or str(raw_lead) == str(_uid(request))
                       else _org_person_or_422(request, raw_lead, "lead_id", "audit_lead"))
    new_aid = ds.create_followup_audit(aid, body)
    if new_aid is None:
        raise HTTPException(404, "Parent audit not found")
    ds.log_activity(_uid(request), "create_followup_audit", "grid_audits", new_aid,
                    f"follow-up of audit {aid}")

    # Auto-carry forward open NCs if requested (default: yes)
    carry = body.get("carry_forward_ncs", True)
    nc_count = 0
    if carry:
        nc_count = ds.carry_forward_ncs(aid, new_aid, actor_id=_uid(request))
        if nc_count:
            ds.log_activity(_uid(request), "carry_forward_ncs", "grid_non_conformances",
                            new_aid, f"{nc_count} NCs from audit {aid}")

    return JSONResponse({
        "id": new_aid,
        "parent_audit_id": aid,
        "carried_forward_ncs": nc_count,
    }, status_code=201)


@router.get("/api/audits/{aid}/lineage")
@require_capability("module.grid.access")
async def api_audit_lineage(request: Request, aid: int):
    """Return the audit chain: ancestors → current → children."""
    _audit_in_scope_or_404(request, aid)
    lineage = ds.get_audit_lineage(aid)
    return JSONResponse(lineage)


@router.get("/api/audits/{aid}/cross-cycle")
@require_capability("grid.nc.manage")
async def api_audit_cross_cycle(request: Request, aid: int):
    """Compare NC status between this audit and its parent."""
    _audit_in_scope_or_404(request, aid)
    return JSONResponse(ds.get_cross_cycle_comparison(aid))


# ═════════════════════════════════════════════════════════════════════════════
# AUDIT SIGN-OFF & LOCKING
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/audits/{aid}/signoffs")
@require_capability("module.grid.access")
async def api_audit_signoffs(request: Request, aid: int):
    """List sign-offs for an audit."""
    _audit_in_scope_or_404(request, aid)
    return JSONResponse(ds.get_signoffs(aid))


@router.post("/api/audits/{aid}/signoffs")
@require_capability("grid.audit.review_signoff")
async def api_audit_signoff(request: Request, aid: int):
    """Record a sign-off. The lead signature needs grid.audit.edit (Audit Lead). The reviewer signature (owner decision
    D3) may come from an Audit Lead or an auditor on the audit's team, never the person who signed as lead."""
    from core.rbac import has_capability
    body = await _json_body(request)
    role = body.get("role")
    if role not in ("lead", "reviewer"):
        raise HTTPException(400, "role must be 'lead' or 'reviewer'")
    _audit_in_scope_or_404(request, aid)
    if role == "lead" and not has_capability(request.state.user, "grid.audit.edit"):
        raise HTTPException(403, "Only an Audit Lead signs as lead")
    if role == "reviewer":
        _work_or_403(request, aid)
    try:
        sid = _check_locked(ds.sign_off_audit, aid, _uid(request), role, body.get("comment"))
    except ds.SignoffConflict as exc:
        raise HTTPException(409, str(exc))
    if sid is None:
        raise HTTPException(
            409,
            "Cannot sign off: lead must sign before reviewer"
            if role == "reviewer"
            else "Invalid sign-off role",
        )
    ds.log_activity(_uid(request), f"signoff_{role}", "grid_audit_signoffs", sid)
    return JSONResponse({"ok": True, "id": sid})


@router.delete("/api/audits/{aid}/signoffs/{role}")
@require_capability("grid.audit.edit")
async def api_audit_revoke_signoff(request: Request, aid: int, role: str):
    """Revoke a sign-off (also unlocks the audit)."""
    if role not in ("lead", "reviewer"):
        raise HTTPException(400, "role must be 'lead' or 'reviewer'")
    _audit_in_scope_or_404(request, aid)
    ds.revoke_signoff(aid, role)
    ds.log_activity(_uid(request), f"revoke_signoff_{role}", "grid_audit_signoffs", aid)
    return JSONResponse({"ok": True})


@router.post("/api/audits/{aid}/lock")
@require_capability("grid.audit.edit")
async def api_audit_lock(request: Request, aid: int):
    """Lock the audit (requires both lead + reviewer sign-offs)."""
    _audit_in_scope_or_404(request, aid)
    result = ds.lock_audit(aid, _uid(request))
    if result is None:
        raise HTTPException(409, "Both lead and reviewer must sign off before locking")
    ds.log_activity(_uid(request), "lock_audit", "grid_audits", aid)
    return JSONResponse({"ok": True})


@router.post("/api/audits/{aid}/unlock")
@require_capability("grid.audit.delete")
async def api_audit_unlock(request: Request, aid: int):
    """Unlock an audit (admin action — clears all sign-offs)."""
    _audit_in_scope_or_404(request, aid)
    ds.unlock_audit(aid)
    ds.log_activity(_uid(request), "unlock_audit", "grid_audits", aid)
    return JSONResponse({"ok": True})


# ═════════════════════════════════════════════════════════════════════════════
# AUDIT TEAM (audit workflow plan, A2)
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/audits/{aid}/team")
@require_capability("module.grid.access")
async def api_audit_team(request: Request, aid: int):
    _audit_in_scope_or_404(request, aid)
    from core.rbac import has_capability
    user = request.state.user
    return JSONResponse({"members": _team.list_team(user, aid),
                         "can_manage": has_capability(user, "grid.control.assign")})


@router.get("/api/audits/{aid}/team/candidates")
@require_capability("grid.control.assign")
async def api_audit_team_candidates(request: Request, aid: int):
    _audit_in_scope_or_404(request, aid)
    return JSONResponse(_team.candidates(request.state.user, aid))


@router.post("/api/audits/{aid}/team", status_code=201)
@require_capability("grid.control.assign")
async def api_audit_team_add(request: Request, aid: int):
    _audit_in_scope_or_404(request, aid)
    body = await _json_body(request)
    added = _team.add_member(request.state.user, aid, body.get("user_id"), body.get("team_role"))
    ds.log_activity(_uid(request), "add_audit_team_member", "grid_audits", aid,
                    f"{added['full_name']} as {_team.TEAM_ROLE_LABELS[added['team_role']]}")
    return JSONResponse({"ok": True}, status_code=201)


@router.delete("/api/audits/{aid}/team/{user_id}")
@require_capability("grid.control.assign")
async def api_audit_team_remove(request: Request, aid: int, user_id: int):
    _audit_in_scope_or_404(request, aid)
    _team.remove_member(request.state.user, aid, user_id)
    ds.log_activity(_uid(request), "remove_audit_team_member", "grid_audits", aid, f"user {user_id}")
    return JSONResponse({"ok": True})


# ═════════════════════════════════════════════════════════════════════════════
# FINDINGS ASSIGNED TO ME (audit workflow plan, A5)
# ═════════════════════════════════════════════════════════════════════════════
# The person a finding is assigned to writes its root cause and corrective action, submits the plan for the
# management decision, and says when it is done. The assignment opens only that finding, never the rest of the audit.

@router.get("/api/my-findings")
@require_capability("grid.finding.respond")
async def api_my_findings(request: Request):
    return _no_store(ds.list_my_findings(_uid(request)))


@router.put("/api/my-findings/{ncid}")
@require_capability("grid.finding.respond")
async def api_my_finding_answer(request: Request, ncid: int):
    body = await _json_body(request)
    action = body.get("action", "save")
    if action not in ("save", "submit", "implemented"):
        raise HTTPException(422, "Choose save, submit or implemented")
    answers = {}
    for field in ds.OWNER_FINDING_FIELDS:
        if field not in body:
            continue
        value = body[field]
        if value is not None and not isinstance(value, str):
            raise HTTPException(422, f"Send the {field.replace('_', ' ')} as text")
        value = (value or "").strip()
        if len(value) > 4000:
            raise HTTPException(422, f"Keep the {field.replace('_', ' ')} under 4,000 characters")
        answers[field] = value
    try:
        stage = _check_locked(ds.answer_my_finding, ncid, _uid(request), answers, action)
    except LookupError:
        raise HTTPException(404, "Finding not found") from None
    except ds.FindingRefused as exc:
        raise HTTPException(409, str(exc)) from None
    ds.log_activity(_uid(request), f"owner_{action}_nc", "grid_non_conformances", ncid, stage)
    return JSONResponse({"ok": True, "cap_status": stage})


# ═════════════════════════════════════════════════════════════════════════════
# PROGRAM DASHBOARD
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/program-dashboard")
@require_capability("module.grid.access")
async def api_program_dashboard(request: Request):
    """Multi-audit program overview: posture, trends, NC summary."""
    return JSONResponse(ds.get_program_dashboard(bu_scope=bu_scope_ids(request.state.user),
                                                 audit_ids=_team.visible_audit_ids(request.state.user)))


# ═════════════════════════════════════════════════════════════════════════════
# ARIA POLICY INTEGRATION
# ═════════════════════════════════════════════════════════════════════════════

# ═════════════════════════════════════════════════════════════════════════════
# EVIDENCE VAULT INTEGRATION
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/api/vault-evidence")
@require_capability("module.grid.access")
async def api_vault_evidence(request: Request):
    """Browse central Evidence Vault items with filters."""
    category = request.query_params.get("category")
    module = request.query_params.get("module")
    search = request.query_params.get("q")
    return JSONResponse(ds.list_vault_evidence(
        request.state.user, category=category, module=module, search=search,
    ))


@router.post("/api/controls/{cid}/attach-vault")
@require_capability("grid.evidence.upload")
async def api_attach_vault_item(request: Request, cid: int):
    """Attach a central vault evidence item to a GRID control."""
    body = await _json_body(request)
    vault_id = body.get("vault_evidence_id")
    if not vault_id:
        raise HTTPException(400, "vault_evidence_id required")
    if isinstance(vault_id, bool) or not str(vault_id).isascii() or not str(vault_id).isdigit():
        raise HTTPException(400, "vault_evidence_id must be a positive integer")
    ctrl = _control_in_scope_or_404(request, cid)
    _work_or_403(request, ctrl["audit_id"], assignee_id=ctrl["assignee_id"])
    eid = ds.attach_vault_item_to_grid_control(cid, int(vault_id), _uid(request), request.state.user)
    if eid is None:
        raise HTTPException(404, "Vault evidence item not found or archived")
    ds.log_activity(_uid(request), "attach_vault_evidence", "grid_evidence_files", eid,
                    f"vault #{vault_id}")
    return JSONResponse({"ok": True, "evidence_file_id": eid}, status_code=201)


@router.get("/api/aria-policies")
@require_capability("module.grid.access")
async def api_aria_policies(request: Request):
    """List approved ARIA policies available for evidence linking."""
    framework = request.query_params.get("framework")
    control_ref = request.query_params.get("control_ref")
    return JSONResponse(ds.list_aria_policies(
        framework_name=framework,
        control_ref=control_ref,
        actor=request.state.user,
    ))


@router.post("/api/controls/{cid}/attach-aria-policy")
@require_capability("grid.evidence.upload")
async def api_attach_aria_policy(request: Request, cid: int):
    """Attach an approved ARIA policy document as evidence to a control."""
    body = await _json_body(request)
    aria_doc_id = body.get("aria_document_id")
    if not aria_doc_id:
        raise HTTPException(400, "aria_document_id required")
    ctrl = _control_in_scope_or_404(request, cid)
    _work_or_403(request, ctrl["audit_id"], assignee_id=ctrl["assignee_id"])
    eid = ds.attach_aria_policy_as_evidence(cid, int(aria_doc_id), _uid(request), actor=request.state.user)
    if eid is None:
        raise HTTPException(404, "ARIA document not found")
    ds.log_activity(_uid(request), "attach_aria_policy", "grid_evidence_files", eid,
                    f"ARIA doc #{aria_doc_id}")
    return JSONResponse({"ok": True, "evidence_file_id": eid}, status_code=201)


@router.post("/api/audits/{aid}/auto-attach-policies")
@require_capability("grid.evidence.upload")
async def api_auto_attach_policies(request: Request, aid: int):
    """Scan every control in an audit and auto-attach matching ARIA policies."""
    _audit_in_scope_or_404(request, aid)
    _work_or_403(request, aid)
    result = ds.auto_attach_aria_policies_to_audit(
        aid, system_user_id=_uid(request), actor=request.state.user
    )
    if result.get("attached", 0) > 0:
        ds.log_activity(_uid(request), "auto_attach_policies", "grid_audits", aid,
                        f"{result['attached']} policies attached")
    return JSONResponse(result)


@router.get("/api/controls/{cid}/suggested-policies")
@require_capability("module.grid.access")
async def api_suggested_policies(request: Request, cid: int):
    """Return ARIA policies matching this control that are not yet attached."""
    _control_in_scope_or_404(request, cid)
    return JSONResponse(ds.get_suggested_aria_policies(cid, actor=request.state.user))


@router.get("/api/policy-requests")
@require_capability("grid.nc.manage")
async def api_policy_requests_list(request: Request):
    """List policy requests, optionally filtered by audit_id."""
    raw_audit_id = request.query_params.get("audit_id")
    audit_id = _parse_positive_id(raw_audit_id, "audit_id") if raw_audit_id else None
    if audit_id is not None:
        _audit_in_scope_or_404(request, audit_id)
    status = request.query_params.get("status")
    return JSONResponse(ds.list_policy_requests(
        audit_id=audit_id, status=status, bu_scope=bu_scope_ids(request.state.user),
    ))


@router.post("/api/policy-requests")
@require_capability("grid.nc.manage")
async def api_policy_request_create(request: Request):
    """Request a policy from ARIA when none is available."""
    body = await _json_body(request)
    raw_audit_id = body.get("audit_id")
    if not raw_audit_id:
        raise HTTPException(400, "audit_id required")
    audit_id = _parse_positive_id(raw_audit_id, "audit_id")
    _audit_in_scope_or_404(request, audit_id)
    body["audit_id"] = audit_id
    raw_control_id = body.get("control_id")
    if raw_control_id not in (None, ""):
        control_id = _parse_positive_id(raw_control_id, "control_id")
        _control_in_scope_or_404(request, control_id)
        _control_in_audit_or_404(control_id, audit_id)
        body["control_id"] = control_id
    body["requested_by"] = _uid(request)
    rid = ds.create_policy_request(body)
    ds.log_activity(_uid(request), "request_policy", "grid_policy_requests", rid)

    # Get audit name for the event payload
    audit = ds.get_audit(audit_id)
    audit_name = audit.get("name", "") if audit else ""

    # Emit cross-module event → creates ARIA task + notification
    emit(
        GRID_POLICY_REQUESTED,
        source_module="grid",
        entity_type="policy_request",
        entity_id=rid,
        payload={
            "title": body.get("title", "Policy needed"),
            "framework_name": body.get("framework_name", ""),
            "control_ref": body.get("control_ref", ""),
            "audit_name": audit_name,
            "description": body.get("description", ""),
        },
        user_id=_uid(request),
    )
    return JSONResponse({"id": rid}, status_code=201)


@router.get("/api/scheduler/status")
@require_capability("grid.audits.manage")
async def api_scheduler_status(request: Request):
    """Return GRID scheduler status and next run times."""
    from modules.grid.scheduler import get_scheduler_status
    return JSONResponse(get_scheduler_status())


# ═════════════════════════════════════════════════════════════════════════════
# RESPONDENT ASSIGNMENTS (plan 24, CISO 03)
# ═════════════════════════════════════════════════════════════════════════════
# Signed in is enough to reach these routes: what each person may see or do is decided per assignment in
# modules/grid/assignments.py (the assignee only their own, staff only in audits they may open).

async def _assignment_body(request: Request) -> dict:
    """The raw JSON body: answers are stored as typed and shown as text, never as markup."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(422, "Send a JSON request") from None
    if not isinstance(body, dict):
        raise HTTPException(422, "Send a JSON object")
    return body


def _assignment_call(work, *, commit=True):
    db = get_db()
    try:
        result = work(db)
        if commit:
            db.commit()
        return result
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _no_store(data):
    response = JSONResponse(data)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.get("/assignments/", response_class=HTMLResponse)
@require_auth
async def grid_assignments_page(request: Request):
    from core.rbac import has_capability
    user = request.state.user
    if not any(has_capability(user, c) for c in
               ("grid.assignment.respond", "grid.assignment.manage", "grid.assignment.review",
                "grid.finding.respond")):
        raise HTTPException(404, "Not found")
    return _templates.TemplateResponse(request, "assignments.html", {
        "user": user, **shell_ctx(request, active_module="grid", active_section="assignments")})


@router.get("/api/assignments")
@require_auth
async def api_assignments_list(request: Request):
    from modules.grid import assignments
    return _no_store(_assignment_call(lambda db: assignments.listing(db, request.state.user), commit=False))


@router.get("/api/assignments/audits")
@require_auth
async def api_assignments_audits(request: Request):
    from modules.grid import assignments
    return _no_store({"items": _assignment_call(lambda db: assignments.audit_choices(db, request.state.user),
                                                commit=False)})


@router.get("/api/assignments/audits/{audit_id}")
@require_auth
async def api_assignments_audit_controls(request: Request, audit_id: int):
    from modules.grid import assignments
    return _no_store(_assignment_call(lambda db: assignments.audit_controls(db, request.state.user, audit_id),
                                      commit=False))


@router.post("/api/assignments", status_code=201)
@require_auth
async def api_assignments_create(request: Request):
    from modules.grid import assignments
    body = await _assignment_body(request)
    new_id = _assignment_call(lambda db: assignments.create(
        db, request.state.user, body.get("audit_id"), body.get("control_ids"), body.get("assignee_id"),
        body.get("reviewer_id"), body.get("due_date"), body.get("title"), body.get("instructions", "")))
    return JSONResponse({"id": new_id, "state": "draft"}, status_code=201)


@router.get("/api/assignments/{assignment_id}")
@require_auth
async def api_assignments_detail(request: Request, assignment_id: int):
    from modules.grid import assignments
    return _no_store(_assignment_call(lambda db: assignments.detail(db, request.state.user, assignment_id),
                                      commit=False))


@router.post("/api/assignments/{assignment_id}/launch")
@require_auth
async def api_assignments_launch(request: Request, assignment_id: int):
    from modules.grid import assignments
    body = await _assignment_body(request)
    return JSONResponse(_assignment_call(lambda db: assignments.launch(
        db, request.state.user, assignment_id, body.get("version"))))


@router.post("/api/assignments/{assignment_id}/revise")
@require_auth
async def api_assignments_revise(request: Request, assignment_id: int):
    from modules.grid import assignments
    body = await _assignment_body(request)
    return JSONResponse(_assignment_call(lambda db: assignments.revise(
        db, request.state.user, assignment_id, body.get("version"), body.get("reason"), body.get("add"),
        body.get("remove"), body.get("assignee_id"), body.get("reviewer_id"), body.get("due_date"))))


@router.post("/api/assignments/{assignment_id}/cancel")
@require_auth
async def api_assignments_cancel(request: Request, assignment_id: int):
    from modules.grid import assignments
    body = await _assignment_body(request)
    return JSONResponse(_assignment_call(lambda db: assignments.cancel(
        db, request.state.user, assignment_id, body.get("version"), body.get("reason"))))


@router.post("/api/assignments/{assignment_id}/submit")
@require_auth
async def api_assignments_submit(request: Request, assignment_id: int):
    from modules.grid import assignments
    body = await _assignment_body(request)
    return JSONResponse(_assignment_call(lambda db: assignments.submit(
        db, request.state.user, assignment_id, body.get("version"))))


@router.post("/api/assignments/{assignment_id}/items/{item_id}/answer")
@require_auth
async def api_assignments_answer(request: Request, assignment_id: int, item_id: int):
    from modules.grid import assignments
    body = await _assignment_body(request)
    return JSONResponse(_assignment_call(lambda db: assignments.save_item(
        db, request.state.user, assignment_id, item_id, body.get("version"), body.get("response"),
        body.get("observation", ""))))


@router.get("/api/assignments/{assignment_id}/proof-choices")
@require_auth
async def api_assignments_proof_choices(request: Request, assignment_id: int, q: str = ""):
    from modules.grid import assignments
    return _no_store({"items": _assignment_call(lambda db: assignments.proof_choices(
        db, request.state.user, assignment_id, q), commit=False)})


@router.post("/api/assignments/{assignment_id}/items/{item_id}/proof", status_code=201)
@require_auth
async def api_assignments_add_proof(request: Request, assignment_id: int, item_id: int):
    from modules.grid import assignments
    body = await _assignment_body(request)
    return JSONResponse(_assignment_call(lambda db: assignments.add_proof(
        db, request.state.user, assignment_id, item_id, body.get("version"), body.get("evidence_id"))),
        status_code=201)


@router.post("/api/assignments/{assignment_id}/items/{item_id}/proof/{proof_id}/remove")
@require_auth
async def api_assignments_remove_proof(request: Request, assignment_id: int, item_id: int, proof_id: int):
    from modules.grid import assignments
    body = await _assignment_body(request)
    return JSONResponse(_assignment_call(lambda db: assignments.remove_proof(
        db, request.state.user, assignment_id, item_id, body.get("version"), proof_id)))


@router.post("/api/assignments/{assignment_id}/items/{item_id}/review")
@require_auth
async def api_assignments_review(request: Request, assignment_id: int, item_id: int):
    from modules.grid import assignments
    body = await _assignment_body(request)
    return JSONResponse(_assignment_call(lambda db: assignments.review_item(
        db, request.state.user, assignment_id, item_id, body.get("version"), body.get("decision"),
        body.get("note"))))


# ═════════════════════════════════════════════════════════════════════════════
# REUSE AN EARLIER AUDIT (plan 25, CISO 02)
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/reuse/", response_class=HTMLResponse)
@require_capability("grid.audits.manage")
async def grid_reuse_page(request: Request):
    return _templates.TemplateResponse(request, "reuse.html", {
        "user": request.state.user, **shell_ctx(request, active_module="grid", active_section="reuse")})


@router.get("/api/reuse/audits")
@require_auth
async def api_reuse_audits(request: Request):
    from modules.grid import reuse
    return _no_store({"items": _assignment_call(lambda db: reuse.audit_choices(db, request.state.user), commit=False)})


@router.get("/api/reuse/preview")
@require_auth
async def api_reuse_preview(request: Request, target: int, source: int, page: int = 1):
    from modules.grid import reuse
    return _no_store(_assignment_call(lambda db: reuse.preview(db, request.state.user, target, source, page),
                                      commit=False))


@router.post("/api/reuse/apply")
@require_auth
async def api_reuse_apply(request: Request):
    from modules.grid import reuse
    body = await _assignment_body(request)
    result = _assignment_call(lambda db: reuse.apply(
        db, request.state.user, body.get("target_audit_id"), body.get("source_audit_id"), body.get("rows")))
    if result["decision_id"]:
        ds.log_activity(_uid(request), "reuse_audit", "grid_reuse_decisions", result["decision_id"],
                        f"{result['applied']} control(s) from audit {body.get('source_audit_id')}")
    return JSONResponse(result)


@router.get("/api/reuse/history")
@require_auth
async def api_reuse_history(request: Request, target: int):
    from modules.grid import reuse
    return _no_store({"items": _assignment_call(lambda db: reuse.history(db, request.state.user, target),
                                                commit=False)})


@router.post("/api/reuse/decisions/{decision_id}/undo")
@require_auth
async def api_reuse_undo(request: Request, decision_id: int):
    from modules.grid import reuse
    body = await _assignment_body(request)
    result = _assignment_call(lambda db: reuse.undo(db, request.state.user, decision_id, body.get("reason")))
    ds.log_activity(_uid(request), "undo_reuse_audit", "grid_reuse_decisions", decision_id, body.get("reason"))
    return JSONResponse(result)


@router.post("/api/reuse/mappings/{mapping_id}/review")
@require_auth
async def api_reuse_review_mapping(request: Request, mapping_id: int):
    from modules.grid import reuse
    body = await _assignment_body(request)
    result = _assignment_call(lambda db: reuse.review_mapping(db, request.state.user, mapping_id, body.get("kind")))
    ds.log_activity(_uid(request), "review_mapping", "grid_control_mappings", mapping_id, body.get("kind"))
    return JSONResponse(result)
