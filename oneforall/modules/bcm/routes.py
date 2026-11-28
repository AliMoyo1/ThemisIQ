"""
BCM module - Business Continuity Management.
All routes serve JSON APIs at /bcm/api/* except the SPA index at GET /bcm/.
"""
import json
from pathlib import Path
from fastapi import APIRouter, Request, HTTPException, UploadFile, File, Form
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from core.middleware import require_module, require_capability, check_ai_rate_limit, record_ai_call, log_audit
from core.shell_context import shell_ctx
from core.rbac import has_capability
from core.report_kit import grounding, respond
from database import get_db
from core.events import (
    emit, BCM_INCIDENT_DECLARED, BCM_INCIDENT_RESOLVED,
    BCM_RISK_ESCALATED, BCM_PLAN_APPROVED,
    BCM_PLAN_ACTIVATED, BCM_PLAN_DEACTIVATED,
)

router = APIRouter(prefix="/bcm", tags=["bcm"])
templates = Jinja2Templates(directory=["modules/bcm/templates", "templates"])

from modules.bcm import data_service as ds
from modules.bcm import exercise_service as exs
from modules.bcm import escalation
from modules.bcm import board_report as board
from modules.bcm import plan_document
from modules.governance.data_service import bu_scope_ids
from core.best_effort import swallowed

def _uid(request: Request) -> int:
    return request.state.user["id"]

def _uname(request: Request) -> str:
    return request.state.user.get("full_name", "Unknown")


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    from core.sanitize import sanitize_dict
    return sanitize_dict(body)


def _named_commander(request: Request, value):
    """The id of the person named as incident commander, or None. A person may be named only when they are active, in
    this organization, and able to open BCM: the email that tells them must be one they could act on."""
    if value in (None, ""):
        return None
    try:
        uid = int(value)
    except (TypeError, ValueError):
        raise HTTPException(422, "Choose a person from the list.") from None
    db = get_db()
    try:
        row = db.execute(
            "SELECT id, org_id, is_active FROM users WHERE id = %s AND deleted_at IS NULL", (uid,)).fetchone()
        roles = [r["role_key"] for r in db.execute(
            "SELECT role_key FROM user_roles WHERE user_id = %s", (uid,)).fetchall()]
    finally:
        db.close()
    actor = request.state.user
    if (not row or not row["is_active"] or not has_capability({"roles": roles}, "module.bcm.access")
            or (row["org_id"] != actor.get("org_id") and not actor.get("is_super_admin"))):
        raise HTTPException(422, "That person cannot be named: they must be active in this organization and able to "
                                 "open Business Continuity.")
    return uid


def _ack_names(rows) -> dict:
    """{user id: full name} for the people who acknowledged these incidents."""
    ids = sorted({r.get("acknowledged_by") for r in rows if r.get("acknowledged_by")})
    if not ids:
        return {}
    db = get_db()
    try:
        marks = ",".join(["%s"] * len(ids))
        return {r["id"]: r["full_name"] for r in db.execute(
            f"SELECT id, full_name FROM users WHERE id IN ({marks})", ids).fetchall()}
    finally:
        db.close()


def _ask_commander_mail(incident_id: int, commander_id, actor_id: int, severity=None) -> None:
    """Ask the email outbox to tell a named incident commander (template bcm.incident: the reference, how long they have
    to acknowledge and a link, never the title or the impact). Best effort: the incident is already saved, and the person
    who named themselves is not mailed about it."""
    if not commander_id or commander_id == actor_id:
        return
    try:
        from core import email_outbox
        from database import get_current_org
        fields = {"reference": f"INC-{incident_id}"}
        minutes = escalation.window_minutes(severity)
        if minutes:
            fields["minutes"] = minutes
        db = get_db()
        try:
            email_outbox.enqueue_safely(
                db, "bcm.incident", recipient_user_id=commander_id, org_id=get_current_org(),
                route=f"/bcm/?open=incident:{incident_id}", fields=fields,
                source=("bcm", "incident", incident_id), purpose="commander", threshold=str(commander_id))
            db.commit()
        finally:
            db.close()
    except Exception:
        swallowed("_ask_commander_mail")


@router.get("/api/people")
@require_capability("bcm.incident.manage")
async def api_people(request: Request):
    """People who may be named on a continuity record: the active people of this organization who can open BCM."""
    from core.rbac import CAPABILITIES
    roles = sorted(CAPABILITIES["module.bcm.access"])
    marks = ",".join(["%s"] * len(roles))
    sql = ("SELECT DISTINCT u.id, u.full_name FROM users u JOIN user_roles ur ON ur.user_id = u.id "
           f"WHERE u.is_active = 1 AND u.deleted_at IS NULL AND ur.role_key IN ({marks})")
    params = list(roles)
    org = request.state.user.get("org_id")
    if org is not None:
        sql += " AND u.org_id = %s"
        params.append(org)
    db = get_db()
    try:
        rows = db.execute(sql + " ORDER BY u.full_name LIMIT 300", params).fetchall()
    finally:
        db.close()
    return JSONResponse([{"id": r["id"], "name": r["full_name"]} for r in rows])


@router.get("/", response_class=HTMLResponse)
@require_module("bcm")
async def bcm_spa(request: Request):
    user = request.state.user
    return templates.TemplateResponse(request, "index.html", {
        "user": user,
        "bcm_can_manage_exercises": has_capability(user, "bcm.exercise.manage"),
        "bcm_can_manage_incidents": has_capability(user, "bcm.incident.manage"),
        "bcm_can_manage_dependencies": has_capability(user, "bcm.dependency.manage"),
        "bcm_can_manage_comms": has_capability(user, "bcm.plan.manage"),
        "bcm_can_model_scenario": has_capability(user, "erm.scenario.manage"),
        **shell_ctx(request, active_module="bcm"),
    })


# SPA catch-all — lets browser refresh on /bcm/bia etc. work
_SPA_PAGES = {
    "bia","plans","incidents","exercises","risks","dependencies",
    "training","reports","chat",
    "documents","compliance","vendors",       # backend already existed
    "comms","contacts","scenarios",           # BCM-14/15/16
}

@router.get("/{page}", response_class=HTMLResponse)
@require_module("bcm")
async def bcm_spa_page(request: Request, page: str):
    if page.startswith("api") or page not in _SPA_PAGES:
        raise HTTPException(404)
    return await bcm_spa(request)


@router.get("/api/dashboard")
@require_capability("module.bcm.access")
async def api_dashboard(request: Request):
    from modules.bcm import dashboard_metrics
    return JSONResponse(dashboard_metrics.stats(request.state.user))


@router.get("/api/bia")
@require_capability("module.bcm.access")
async def api_bia_list(request: Request):
    return JSONResponse(ds.list_bia(bu_scope=bu_scope_ids(request.state.user)))


# NOTE: these two bucket-labels routes MUST be registered before
# /api/bia/{bia_id} below -- FastAPI/Starlette matches routes by path
# structure in registration order, and an untyped {bia_id} segment
# structurally matches the literal "bucket-labels" segment too. Placed
# after, a request here would instead hit api_bia_detail with
# bia_id="bucket-labels" and 422 on the int conversion.
@router.get("/api/bia/bucket-labels")
@require_capability("module.bcm.access")
async def api_bia_bucket_labels_get(request: Request):
    return JSONResponse({"labels": ds.get_bucket_labels()})


@router.put("/api/bia/bucket-labels")
@require_capability("bcm.bia.manage")
async def api_bia_bucket_labels_set(request: Request):
    body = await _json_body(request)
    try:
        ds.set_bucket_labels(body.get("labels") or [])
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return JSONResponse({"labels": ds.get_bucket_labels()})


@router.get("/api/bia/{bia_id}")
@require_capability("module.bcm.access")
async def api_bia_detail(request: Request, bia_id: int):
    rec = ds.get_bia(bia_id)
    if not rec:
        raise HTTPException(404, "BIA record not found")
    scope = bu_scope_ids(request.state.user)
    if scope is not None and rec.get("business_unit_id") is not None and rec["business_unit_id"] not in scope:
        raise HTTPException(404, "BIA record not found")
    rec["plan_links"] = ds.list_bia_plan_links(bia_id=bia_id)
    return JSONResponse(rec)


@router.post("/api/bia")
@require_capability("bcm.bia.manage")
async def api_bia_create(request: Request):
    body = await _json_body(request)
    bid = ds.create_bia(body)
    if body.get("plan_ids"):
        for pid in body["plan_ids"]:
            ds.create_bia_plan_link({"bia_id": bid, "plan_id": pid, "created_by": _uname(request)})
    return JSONResponse({"id": bid}, status_code=201)


@router.put("/api/bia/{bia_id}")
@require_capability("bcm.bia.manage")
async def api_bia_update(request: Request, bia_id: int):
    body = await _json_body(request)
    ds.update_bia(bia_id, body)
    if "plan_ids" in body:
        existing = {l["plan_id"] for l in ds.list_bia_plan_links(bia_id=bia_id)}
        wanted = set(body["plan_ids"])
        for pid in wanted - existing:
            ds.create_bia_plan_link({"bia_id": bia_id, "plan_id": pid, "created_by": _uname(request)})
        for link in ds.list_bia_plan_links(bia_id=bia_id):
            if link["plan_id"] not in wanted:
                ds.delete_bia_plan_link(link["id"])
    return JSONResponse({"ok": True})


@router.delete("/api/bia/{bia_id}")
@require_capability("bcm.bia.manage")
async def api_bia_delete(request: Request, bia_id: int):
    ds.delete_bia(bia_id)
    return JSONResponse({"ok": True})


@router.post("/api/bia/{bia_id}/calculate")
@require_capability("module.bcm.access")
async def api_bia_calculate(request: Request, bia_id: int):
    """BCM-12/13: Calculate criticality + MTPD guidance from BIA data."""
    result = ds.calculate_bia_metrics(bia_id)
    if not result:
        raise HTTPException(404, "BIA record not found")
    return JSONResponse(result)


# ── BIA Questionnaire: impact rows, recovery resources, bucket labels (PLAN-22) ──

@router.put("/api/bia/{bia_id}/impact-rows")
@require_capability("bcm.bia.manage")
async def api_bia_impact_rows_save(request: Request, bia_id: int):
    body = await _json_body(request)
    try:
        result = ds.save_bia_impact_rows(bia_id, body.get("rows") or [])
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return JSONResponse(result)


@router.post("/api/bia/{bia_id}/seed-standard-rows")
@require_capability("bcm.bia.manage")
async def api_bia_seed_standard_rows(request: Request, bia_id: int):
    seeded = ds.seed_standard_rows_if_empty(bia_id)
    return JSONResponse({"seeded": seeded, "rows": ds.list_bia_impact_rows(bia_id)})


@router.post("/api/bia/{bia_id}/resources")
@require_capability("bcm.bia.manage")
async def api_bia_resource_create(request: Request, bia_id: int):
    body = await _json_body(request)
    try:
        rid = ds.create_bia_resource(bia_id, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return JSONResponse({"id": rid}, status_code=201)


@router.put("/api/bia/resources/{resource_id}")
@require_capability("bcm.bia.manage")
async def api_bia_resource_update(request: Request, resource_id: int):
    body = await _json_body(request)
    try:
        ds.update_bia_resource(resource_id, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return JSONResponse({"ok": True})


@router.delete("/api/bia/resources/{resource_id}")
@require_capability("bcm.bia.manage")
async def api_bia_resource_delete(request: Request, resource_id: int):
    ds.delete_bia_resource(resource_id)
    return JSONResponse({"ok": True})


# ── Crisis Communication Templates (BCM-14) ─────────────────────────────────

@router.get("/api/comms")
@require_capability("module.bcm.access")
async def api_comms_list(request: Request):
    category = request.query_params.get("category")
    return JSONResponse(ds.list_comm_templates(category=category))


@router.get("/api/comms/{tid}")
@require_capability("module.bcm.access")
async def api_comms_detail(request: Request, tid: int):
    t = ds.get_comm_template(tid)
    if not t:
        raise HTTPException(404)
    return JSONResponse(t)


@router.post("/api/comms")
@require_capability("bcm.plan.manage")
async def api_comms_create(request: Request):
    body = await _json_body(request)
    body["created_by"] = _uname(request)
    tid = ds.create_comm_template(body)
    return JSONResponse({"id": tid}, status_code=201)


@router.put("/api/comms/{tid}")
@require_capability("bcm.plan.manage")
async def api_comms_update(request: Request, tid: int):
    body = await _json_body(request)
    ds.update_comm_template(tid, body)
    return JSONResponse({"ok": True})


@router.delete("/api/comms/{tid}")
@require_capability("bcm.plan.manage")
async def api_comms_delete(request: Request, tid: int):
    ds.delete_comm_template(tid)
    return JSONResponse({"ok": True})


# ── Emergency Contact Tree (BCM-15) ─────────────────────────────────────────

@router.get("/api/contacts")
@require_capability("module.bcm.access")
async def api_contacts_list(request: Request):
    return JSONResponse(ds.list_contact_nodes())


@router.get("/api/contacts/tree")
@require_capability("module.bcm.access")
async def api_contacts_tree(request: Request):
    return JSONResponse(ds.get_contact_tree())


@router.get("/api/contacts/{nid}")
@require_capability("module.bcm.access")
async def api_contacts_detail(request: Request, nid: int):
    n = ds.get_contact_node(nid)
    if not n:
        raise HTTPException(404)
    return JSONResponse(n)


@router.post("/api/contacts")
@require_capability("bcm.plan.manage")
async def api_contacts_create(request: Request):
    body = await _json_body(request)
    nid = ds.create_contact_node(body)
    return JSONResponse({"id": nid}, status_code=201)


@router.put("/api/contacts/{nid}")
@require_capability("bcm.plan.manage")
async def api_contacts_update(request: Request, nid: int):
    body = await _json_body(request)
    ds.update_contact_node(nid, body)
    return JSONResponse({"ok": True})


@router.delete("/api/contacts/{nid}")
@require_capability("bcm.plan.manage")
async def api_contacts_delete(request: Request, nid: int):
    ds.delete_contact_node(nid)
    return JSONResponse({"ok": True})


# ── Exercise Scenario Library (BCM-16) ──────────────────────────────────────

@router.get("/api/scenarios")
@require_capability("module.bcm.access")
async def api_scenarios_list(request: Request):
    category = request.query_params.get("category")
    return JSONResponse(ds.list_scenarios(category=category))


@router.get("/api/scenarios/{sid}")
@require_capability("module.bcm.access")
async def api_scenarios_detail(request: Request, sid: int):
    s = ds.get_scenario(sid)
    if not s:
        raise HTTPException(404)
    return JSONResponse(s)


@router.post("/api/scenarios")
@require_capability("bcm.exercise.manage")
async def api_scenarios_create(request: Request):
    body = await _json_body(request)
    sid = ds.create_scenario(body)
    return JSONResponse({"id": sid}, status_code=201)


@router.delete("/api/scenarios/{sid}")
@require_capability("bcm.exercise.manage")
async def api_scenarios_delete(request: Request, sid: int):
    ds.delete_scenario(sid)
    return JSONResponse({"ok": True})


@router.post("/api/scenarios/{sid}/use")
@require_capability("bcm.exercise.manage")
async def api_scenarios_use(request: Request, sid: int):
    """Spawn an exercise from a scenario template."""
    scenario = ds.get_scenario(sid)
    if not scenario:
        raise HTTPException(404)
    body = await _json_body(request)
    exercise_data = {
        "title": body.get("title") or scenario["title"] + " Exercise",
        "type": "Tabletop",
        "scenario": scenario["description"],
        "scenario_id": sid,
        "objectives": scenario["objectives"],
        "scheduled_date": body.get("scheduled_date"),
        "duration_minutes": scenario.get("estimated_duration_minutes", 120),
        "facilitator": body.get("facilitator", _uname(request)),
        "participants": body.get("participants", ""),
        "status": "planned",
    }
    eid = _exercise_call(exs.create_exercise, request.state.user, exercise_data)
    return JSONResponse({"id": eid, "exercise_id": eid}, status_code=201)


@router.get("/api/risks")
@require_capability("module.bcm.access")
async def api_risks_list(request: Request):
    return JSONResponse(ds.list_risks())


@router.get("/api/risks/{risk_id}")
@require_capability("module.bcm.access")
async def api_risk_detail(request: Request, risk_id: int):
    r = ds.get_risk(risk_id)
    if not r:
        raise HTTPException(404)
    return JSONResponse(r)


@router.post("/api/risks")
@require_capability("bcm.risk.manage")
async def api_risk_create(request: Request):
    body = await _json_body(request)
    rid = ds.create_risk(body)

    # Emit risk escalated if severity is high/critical
    severity = (body.get("severity") or body.get("risk_level") or "").lower()
    if severity in ("high", "critical"):
        emit(
            BCM_RISK_ESCALATED,
            source_module="bcm",
            entity_type="risk",
            entity_id=rid,
            payload={
                "title": body.get("title", ""),
                "description": body.get("description", ""),
                "severity": severity,
                "category": body.get("category", ""),
            },
            user_id=_uid(request),
        )
    return JSONResponse({"id": rid}, status_code=201)


@router.put("/api/risks/{risk_id}")
@require_capability("bcm.risk.manage")
async def api_risk_update(request: Request, risk_id: int):
    body = await _json_body(request)
    ds.update_risk(risk_id, body)
    return JSONResponse({"ok": True})


@router.delete("/api/risks/{risk_id}")
@require_capability("bcm.risk.manage")
async def api_risk_delete(request: Request, risk_id: int):
    ds.delete_risk(risk_id)
    return JSONResponse({"ok": True})


def _plan_or_404(request: Request, plan_id: int) -> dict:
    """Read a visible plan; a foreign-unit ID has the same result as a missing ID."""
    plan = ds.get_plan(plan_id, bu_scope=bu_scope_ids(request.state.user))
    if plan is None:
        raise HTTPException(404, "Plan not found")
    return plan


@router.get("/api/plans")
@require_capability("module.bcm.access")
async def api_plans_list(request: Request):
    return JSONResponse(ds.list_plans(bu_scope=bu_scope_ids(request.state.user)))


@router.get("/api/plans/active")
@require_capability("module.bcm.access")
async def api_active_plans(request: Request):
    """Return activated plans visible to the caller."""
    return JSONResponse(ds.list_active_plans(bu_scope=bu_scope_ids(request.state.user)))


@router.get("/api/plans/{plan_id}")
@require_capability("module.bcm.access")
async def api_plan_detail(request: Request, plan_id: int):
    p = _plan_or_404(request, plan_id)
    p["bia_links"] = ds.list_bia_plan_links(plan_id=plan_id, bu_scope=bu_scope_ids(request.state.user))
    p["reviews"] = ds.list_plan_reviews(plan_id)
    # Attach linked evidence from vault
    from modules.evidence.scope import evidence_scope_sql
    evidence_scope, evidence_params = evidence_scope_sql(request.state.user)
    from modules.bcm.control_dependencies import for_plan
    db = get_db()
    try:
        ev = [dict(r) for r in db.execute(
            "SELECT e.id, e.title, e.category, e.status, e.created_at "
            "FROM evidence_items e "
            "JOIN evidence_links el ON e.id=el.evidence_id "
            "WHERE el.module='bcm' AND el.entity_type='plan' AND el.entity_id=%s "
            f"AND el.deleted_at IS NULL AND e.status != 'archived' AND {evidence_scope} ORDER BY e.created_at DESC",
            (plan_id, *evidence_params),
        ).fetchall()]
        dependencies = for_plan(db, request.state.user, plan_id) or []
    finally:
        db.close()
    p["evidence"] = ev
    p["evidence_count"] = len(ev)
    p["control_dependencies"] = dependencies
    return JSONResponse(p)


@router.get("/api/plans/{plan_id}/document")
@require_capability("module.bcm.access")
async def api_plan_document(request: Request, plan_id: int):
    """Export one visible continuity plan, with scope and connected proof."""
    plan = _plan_or_404(request, plan_id)
    fmt = respond.format_of(request)
    if fmt is None:
        raise HTTPException(400, "Choose pdf or xlsx")
    user = request.state.user
    report = plan_document.build(user, plan)
    stem = f"ThemisIQ_continuity_plan_{plan_id}_{plan.get('title') or ''}"
    response = await respond.download(report, fmt, stem)
    from modules.evidence import generated_records
    from starlette.concurrency import run_in_threadpool
    vault_state, vault_id = await run_in_threadpool(
        generated_records.file_record, user, "bcm", "plan", plan_id, report, fmt, response.body, stem)
    response.headers["X-ThemisIQ-Vault-Record"] = str(vault_id)
    response.headers["X-ThemisIQ-Vault-Status"] = vault_state
    log_audit(user, "bcm", "plan_exported", entity_type="plan", entity_id=plan_id,
              ip=respond.client_ip(request), details=f"version={plan.get('version') or 'n/a'}; format={fmt}; tier={report.meta.tier}; vault={vault_id}; {vault_state}")
    return response


@router.post("/api/plans")
@require_capability("bcm.plan.manage")
async def api_plan_create(request: Request):
    body = await _json_body(request)
    # The security owner is the author's unit. The free-text plan/process owner
    # remains a named person or team and need not hold a ThemisIQ account.
    body["business_unit_id"] = request.state.user.get("business_unit_id")
    pid = ds.create_plan(body)
    if body.get("bia_ids"):
        for bid in body["bia_ids"]:
            ds.create_bia_plan_link({"bia_id": bid, "plan_id": pid, "created_by": _uname(request)})
    return JSONResponse({"id": pid}, status_code=201)


@router.put("/api/plans/{plan_id}")
@require_capability("bcm.plan.manage")
async def api_plan_update(request: Request, plan_id: int):
    _plan_or_404(request, plan_id)
    body = await _json_body(request)
    ds.update_plan(plan_id, body)

    # Emit plan approved event when status changes to approved
    new_status = (body.get("status") or "").lower()
    if new_status == "approved":
        plan = ds.get_plan(plan_id)
        emit(
            BCM_PLAN_APPROVED,
            source_module="bcm",
            entity_type="plan",
            entity_id=plan_id,
            payload={
                "name": plan.get("name", "") if plan else "",
                "plan_type": plan.get("plan_type", "") if plan else "",
            },
            user_id=_uid(request),
        )
    return JSONResponse({"ok": True})


@router.delete("/api/plans/{plan_id}")
@require_capability("bcm.plan.manage")
async def api_plan_delete(request: Request, plan_id: int):
    _plan_or_404(request, plan_id)
    ds.delete_plan(plan_id)
    return JSONResponse({"ok": True})


@router.get("/api/plans/{plan_id}/reviews")
@require_capability("module.bcm.access")
async def api_plan_reviews(request: Request, plan_id: int):
    _plan_or_404(request, plan_id)
    return JSONResponse(ds.list_plan_reviews(plan_id))


@router.post("/api/plans/{plan_id}/activate")
@require_capability("bcm.plan.manage")
async def api_plan_activate(request: Request, plan_id: int):
    """Activate a continuity plan (BCM-17)."""
    plan = _plan_or_404(request, plan_id)
    body = await _json_body(request)
    reason = body.get("reason", "")
    incident_id = body.get("incident_id")
    if plan.get("status") != "approved" or plan.get("is_active_plan"):
        raise HTTPException(409, "Only an approved, inactive plan can be activated")
    if incident_id is not None:
        if isinstance(incident_id, bool) or not isinstance(incident_id, int) or incident_id < 1:
            raise HTTPException(400, "Choose a valid incident")
        incident = ds.get_incident(incident_id, bu_scope=bu_scope_ids(request.state.user))
        if incident is None:
            raise HTTPException(404, "Incident not found")
        if (incident.get("business_unit_id") is not None and plan.get("business_unit_id") is not None
                and incident["business_unit_id"] != plan["business_unit_id"]):
            raise HTTPException(400, "Plan and incident must belong to the same business unit")
        if incident.get("status") in ("resolved", "closed", "draft"):
            raise HTTPException(409, "Choose an open incident")

    try:
        review_snapshot = ds.activate_plan(plan_id=plan_id, activated_by=_uname(request), activated_by_id=_uid(request),
                         reason=reason, incident_id=incident_id,
                         bu_scope=bu_scope_ids(request.state.user), user=request.state.user,
                         control_review=body.get("control_review"))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None

    if any(item["result"] == "not_working" for item in review_snapshot):
        from modules.governance import change_signals
        db = get_db()
        try:
            for item in review_snapshot:
                if item["result"] == "not_working":
                    change_signals.publish(
                        db, source=("aria", "control", item["id"]),
                        kind="control_check_failed",
                        before={"activation_check": "unverified"},
                        after={"activation_check": f"reported not working for plan {plan_id}"},
                        fields={"activation_check": "Activation check"},
                        actor_id=_uid(request), org_id=request.state.user.get("org_id"),
                        extra_targets=(("bcm", "plan", plan_id),),
                    )
            db.commit()
        finally:
            db.close()

    emit(
        BCM_PLAN_ACTIVATED,
        source_module="bcm",
        entity_type="plan",
        entity_id=plan_id,
        payload={
            "title": plan.get("title", ""),
            "reason": reason,
            "incident_id": incident_id,
            "activated_by": _uname(request),
        },
        user_id=_uid(request),
    )
    return JSONResponse({"ok": True, "plan_id": plan_id, "activated_by": _uname(request)})


@router.post("/api/plans/{plan_id}/deactivate")
@require_capability("bcm.plan.manage")
async def api_plan_deactivate(request: Request, plan_id: int):
    """Stand down an activated plan."""
    plan = _plan_or_404(request, plan_id)
    if not plan.get("is_active_plan"):
        raise HTTPException(400, "Plan is not currently active")
    body = await _json_body(request)
    reason = body.get("reason", "")

    ds.deactivate_plan(
        plan_id=plan_id,
        deactivated_by=_uname(request),
        deactivated_by_id=_uid(request),
        reason=reason,
    )

    emit(
        BCM_PLAN_DEACTIVATED,
        source_module="bcm",
        entity_type="plan",
        entity_id=plan_id,
        payload={
            "title": plan.get("title", ""),
            "reason": reason,
            "deactivated_by": _uname(request),
        },
        user_id=_uid(request),
    )
    return JSONResponse({"ok": True, "plan_id": plan_id})


@router.get("/api/plans/{plan_id}/activations")
@require_capability("module.bcm.access")
async def api_plan_activations(request: Request, plan_id: int):
    """Return the activation history for a plan."""
    _plan_or_404(request, plan_id)
    return JSONResponse(ds.list_plan_activations(plan_id))


@router.post("/api/plans/{plan_id}/reviews")
@require_capability("bcm.plan.manage")
async def api_plan_review_create(request: Request, plan_id: int):
    from modules.bcm import ai_service as ai
    from core.ai_client import provider_name
    plan = _plan_or_404(request, plan_id)
    try:
        result = ai.review_plan(plan)
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    provider = provider_name()
    rid = ds.create_plan_review({
        "plan_id": plan_id, "reviewer_id": _uid(request), "reviewer_name": _uname(request), "provider": provider,
        "overall_score": result["score"], "strengths": json.dumps(result["strengths"]),
        "gaps": json.dumps(result["weaknesses"]), "recommendations": json.dumps(result["recommendations"]),
        "raw_response": json.dumps(result),
    })
    return JSONResponse({**result, "overall_score": result["score"], "gaps": result["weaknesses"], "plan_id": plan_id,
                         "reviewer_name": _uname(request), "provider": provider, "id": rid}, status_code=201)


@router.get("/api/incidents")
@require_capability("module.bcm.access")
async def api_incidents_list(request: Request):
    status = request.query_params.get("status")
    rows = ds.list_incidents(status=status, bu_scope=bu_scope_ids(request.state.user))
    names = _ack_names(rows)
    return JSONResponse([escalation.with_state(r, names=names) for r in rows])


@router.get("/api/incidents/{inc_id}")
@require_capability("module.bcm.access")
async def api_incident_detail(request: Request, inc_id: int):
    inc = ds.get_incident(inc_id, bu_scope=bu_scope_ids(request.state.user))
    if not inc:
        raise HTTPException(404)
    inc = escalation.with_state(inc, names=_ack_names([inc]))
    inc["updates"] = ds.list_incident_updates(inc_id)
    inc["actions"] = ds.list_incident_actions(inc_id)
    inc["decisions"] = ds.list_incident_decisions(inc_id)
    inc["stakeholders"] = ds.list_incident_stakeholders(inc_id)
    inc["plan_links"] = ds.list_incident_plan_links(inc_id)
    # Attach linked evidence from vault
    db = get_db()
    try:
        ev = [dict(r) for r in db.execute(
            "SELECT e.id, e.title, e.category, e.status, e.created_at "
            "FROM evidence_items e "
            "JOIN evidence_links el ON e.id=el.evidence_id "
            "WHERE el.module='bcm' AND el.entity_type='incident' AND el.entity_id=%s "
            "AND el.deleted_at IS NULL AND e.status != 'archived' ORDER BY e.created_at DESC",
            (inc_id,),
        ).fetchall()]
    finally:
        db.close()
    inc["evidence"] = ev
    inc["evidence_count"] = len(ev)
    return JSONResponse(inc)


@router.post("/api/incidents")
@require_capability("bcm.incident.manage")
async def api_incident_create(request: Request):
    body = await _json_body(request)
    body["business_unit_id"] = request.state.user.get("business_unit_id")
    body["commander_user_id"] = _named_commander(request, body.get("commander_user_id"))
    iid = ds.create_incident(body, actor_id=_uid(request))
    _ask_commander_mail(iid, body["commander_user_id"], _uid(request), body.get("severity", "medium"))

    # Emit incident declared event
    emit(
        BCM_INCIDENT_DECLARED,
        source_module="bcm",
        entity_type="incident",
        entity_id=iid,
        payload={
            "title": body.get("title", ""),
            "severity": body.get("severity", "medium"),
            "commander": body.get("commander", ""),
            "affected_systems": body.get("affected_systems", ""),
        },
        user_id=_uid(request),
    )
    return JSONResponse({"id": iid}, status_code=201)


@router.put("/api/incidents/{inc_id}")
@require_capability("bcm.incident.manage")
async def api_incident_update(request: Request, inc_id: int):
    body = await _json_body(request)
    before = None
    if "commander_user_id" in body:
        body["commander_user_id"] = _named_commander(request, body["commander_user_id"])
        before = ds.get_incident(inc_id, bu_scope=bu_scope_ids(request.state.user))
    if not ds.update_incident(inc_id, body, bu_scope=bu_scope_ids(request.state.user), actor_id=_uid(request)):
        raise HTTPException(404)
    if before is not None and before.get("commander_user_id") != body["commander_user_id"]:
        _ask_commander_mail(inc_id, body["commander_user_id"], _uid(request),
                            body.get("severity", before.get("severity")))

    # Emit incident resolved event when status changes to resolved
    new_status = (body.get("status") or "").lower()
    if new_status == "resolved":
        inc = ds.get_incident(inc_id)
        emit(
            BCM_INCIDENT_RESOLVED,
            source_module="bcm",
            entity_type="incident",
            entity_id=inc_id,
            payload={
                "title": inc.get("title", "") if inc else "",
                "severity": inc.get("severity", "") if inc else "",
                "resolved_at": inc.get("resolved_at", "") if inc else "",
            },
            user_id=_uid(request),
        )
    return JSONResponse({"ok": True})


@router.post("/api/incidents/{inc_id}/acknowledge")
@require_capability("module.bcm.access")
async def api_incident_acknowledge(request: Request, inc_id: int):
    """The named commander, or a person who manages incidents, acknowledges an incident: the clock stops and the BCM
    managers are not told. The first acknowledgement stands; a second one changes nothing."""
    user = request.state.user
    inc = ds.get_incident(inc_id, bu_scope=bu_scope_ids(user))
    if not inc:
        raise HTTPException(404)
    if inc.get("commander_user_id") != user["id"] and not has_capability(user, "bcm.incident.manage"):
        raise HTTPException(403, "Only the named incident commander or a BCM manager can acknowledge an incident.")
    outcome = ds.acknowledge_incident(inc_id, user["id"])
    if outcome == "closed":
        raise HTTPException(409, "This incident is already resolved or closed.")
    if outcome == "recorded":
        ds.create_incident_update(inc_id, _uname(request), "Acknowledged.")
        log_audit(user, "bcm", "incident_acknowledged", "incident", inc_id, details="Incident acknowledged")
    fresh = ds.get_incident(inc_id, bu_scope=bu_scope_ids(user)) or inc
    fresh = escalation.with_state(fresh, names=_ack_names([fresh]))
    return JSONResponse({"ok": True, "recorded": outcome == "recorded", "ack_state": fresh["ack_state"],
                         "acknowledged_at": fresh.get("acknowledged_at"),
                         "acknowledged_by_name": fresh.get("acknowledged_by_name")})


@router.delete("/api/incidents/{inc_id}")
@require_capability("bcm.incident.manage")
async def api_incident_delete(request: Request, inc_id: int):
    if not ds.delete_incident(inc_id, bu_scope=bu_scope_ids(request.state.user)):
        raise HTTPException(404)
    from core.auto_children import retire_after_delete
    retire_after_delete("bcm", "incident", [inc_id])  # the risk register entry it raised
    return JSONResponse({"ok": True})


@router.get("/api/incidents/{inc_id}/updates")
@require_capability("module.bcm.access")
async def api_incident_updates(request: Request, inc_id: int):
    return JSONResponse(ds.list_incident_updates(inc_id))


@router.post("/api/incidents/{inc_id}/updates")
@require_capability("bcm.incident.manage")
async def api_incident_update_create(request: Request, inc_id: int):
    body = await _json_body(request)
    uid = ds.create_incident_update(inc_id, _uname(request), body.get("note", ""))
    return JSONResponse({"id": uid}, status_code=201)


@router.get("/api/incidents/{inc_id}/actions")
@require_capability("module.bcm.access")
async def api_incident_actions_list(request: Request, inc_id: int):
    return JSONResponse(ds.list_incident_actions(inc_id))


@router.post("/api/incidents/{inc_id}/actions")
@require_capability("bcm.incident.manage")
async def api_incident_action_create(request: Request, inc_id: int):
    body = await _json_body(request)
    body["created_by"] = _uname(request)
    aid = ds.create_incident_action(inc_id, body)
    return JSONResponse({"id": aid}, status_code=201)


@router.put("/api/incidents/{inc_id}/actions/{action_id}")
@require_capability("bcm.incident.manage")
async def api_incident_action_update(request: Request, inc_id: int, action_id: int):
    body = await _json_body(request)
    ds.update_incident_action(action_id, body)
    return JSONResponse({"ok": True})


@router.delete("/api/incidents/{inc_id}/actions/{action_id}")
@require_capability("bcm.incident.manage")
async def api_incident_action_delete(request: Request, inc_id: int, action_id: int):
    ds.delete_incident_action(action_id)
    return JSONResponse({"ok": True})


@router.get("/api/incidents/{inc_id}/decisions")
@require_capability("module.bcm.access")
async def api_incident_decisions_list(request: Request, inc_id: int):
    return JSONResponse(ds.list_incident_decisions(inc_id))


@router.post("/api/incidents/{inc_id}/decisions")
@require_capability("bcm.incident.manage")
async def api_incident_decision_create(request: Request, inc_id: int):
    body = await _json_body(request)
    body["decided_by"] = body.get("decided_by", _uname(request))
    did = ds.create_incident_decision(inc_id, body)
    return JSONResponse({"id": did}, status_code=201)


@router.get("/api/incidents/{inc_id}/stakeholders")
@require_capability("module.bcm.access")
async def api_incident_stakeholders_list(request: Request, inc_id: int):
    return JSONResponse(ds.list_incident_stakeholders(inc_id))


@router.post("/api/incidents/{inc_id}/stakeholders")
@require_capability("bcm.incident.manage")
async def api_incident_stakeholder_create(request: Request, inc_id: int):
    body = await _json_body(request)
    sid = ds.create_incident_stakeholder(inc_id, body)
    return JSONResponse({"id": sid}, status_code=201)


@router.put("/api/incidents/{inc_id}/stakeholders/{sh_id}")
@require_capability("bcm.incident.manage")
async def api_incident_stakeholder_update(request: Request, inc_id: int, sh_id: int):
    body = await _json_body(request)
    ds.update_incident_stakeholder(sh_id, body)
    return JSONResponse({"ok": True})


@router.delete("/api/incidents/{inc_id}/stakeholders/{sh_id}")
@require_capability("bcm.incident.manage")
async def api_incident_stakeholder_delete(request: Request, inc_id: int, sh_id: int):
    ds.delete_incident_stakeholder(sh_id)
    return JSONResponse({"ok": True})


@router.get("/api/incidents/{inc_id}/plan-links")
@require_capability("module.bcm.access")
async def api_incident_plan_links(request: Request, inc_id: int):
    return JSONResponse(ds.list_incident_plan_links(inc_id))


@router.post("/api/incidents/{inc_id}/plan-links")
@require_capability("bcm.incident.manage")
async def api_incident_plan_link_create(request: Request, inc_id: int):
    body = await _json_body(request)
    lid = ds.link_incident_plan(inc_id, body.get("plan_id"), _uname(request))
    return JSONResponse({"id": lid}, status_code=201)


@router.delete("/api/incidents/{inc_id}/plan-links/{link_id}")
@require_capability("bcm.incident.manage")
async def api_incident_plan_link_delete(request: Request, inc_id: int, link_id: int):
    ds.unlink_incident_plan(link_id)
    return JSONResponse({"ok": True})


@router.get("/api/vault-evidence/search")
@require_capability("module.bcm.access")
async def api_vault_evidence_search(request: Request):
    q = request.query_params.get("q", "")
    return JSONResponse(ds.search_vault_items(request.state.user, q))


@router.get("/api/incidents/{inc_id}/vault-evidence")
@require_capability("module.bcm.access")
async def api_incident_vault_evidence_list(request: Request, inc_id: int):
    if not ds.get_incident(inc_id, bu_scope=bu_scope_ids(request.state.user)):
        raise HTTPException(404)
    return JSONResponse(ds.list_incident_vault_links(inc_id, request.state.user))


@router.post("/api/incidents/{inc_id}/vault-evidence")
@require_capability("bcm.incident.manage")
async def api_incident_vault_evidence_link(request: Request, inc_id: int):
    if not ds.get_incident(inc_id, bu_scope=bu_scope_ids(request.state.user)):
        raise HTTPException(404)
    body = await _json_body(request)
    eid = body.get("evidence_id")
    try:
        if type(eid) is int:
            evidence_id = eid
        elif isinstance(eid, str) and eid.isascii() and eid.isdigit():
            evidence_id = int(eid)
        else:
            raise ValueError
        if evidence_id <= 0 or evidence_id > 2**63 - 1:
            raise ValueError
    except ValueError:
        raise HTTPException(422, "Valid evidence_id required") from None
    try:
        lid = ds.link_incident_vault_item(inc_id, evidence_id, request.state.user)
    except LookupError:
        raise HTTPException(404, "Vault artifact not found") from None
    return JSONResponse({"id": lid}, status_code=201)


@router.delete("/api/incidents/{inc_id}/vault-evidence/{link_id}")
@require_capability("bcm.incident.manage")
async def api_incident_vault_evidence_unlink(request: Request, inc_id: int, link_id: int):
    if not ds.get_incident(inc_id, bu_scope=bu_scope_ids(request.state.user)):
        raise HTTPException(404)
    try:
        ds.unlink_incident_vault_item(inc_id, link_id, request.state.user)
    except LookupError:
        raise HTTPException(404, "Vault link not found") from None
    return JSONResponse({"ok": True})


@router.post("/api/incidents/{inc_id}/ai-suggest")
@require_capability("bcm.ai.use")
async def api_incident_ai_suggest(request: Request, inc_id: int):
    if not check_ai_rate_limit(str(_uid(request))):
        return JSONResponse({"error": "AI rate limit exceeded. Maximum 60 requests per hour."}, status_code=429)
    record_ai_call(str(_uid(request)))
    from modules.bcm import ai_service as ai
    inc = ds.get_incident(inc_id, bu_scope=bu_scope_ids(request.state.user))
    if not inc:
        raise HTTPException(404)
    inc["updates"] = ds.list_incident_updates(inc_id)
    inc["actions"] = ds.list_incident_actions(inc_id)
    try:
        _db = get_db()
        fw_rows = _db.execute(
            "SELECT name FROM frameworks WHERE is_active=1 ORDER BY name"
        ).fetchall()
        active_regs = [r["name"] for r in fw_rows]
    except Exception:
        swallowed("api_incident_ai_suggest (frameworks)")
        active_regs = []
    try:
        suggestions = ai.suggest_incident_actions(inc, active_regulations=active_regs if active_regs else None)
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    return JSONResponse({"suggestions": suggestions})


def _exercise_call(fn, *args):
    try:
        return fn(*args)
    except exs.ExerciseError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.get("/api/exercises")
@require_capability("module.bcm.access")
async def api_exercises_list(request: Request):
    return JSONResponse(_exercise_call(exs.list_exercises, request.state.user))


@router.get("/api/exercises/{ex_id}")
@require_capability("module.bcm.access")
async def api_exercise_detail(request: Request, ex_id: int):
    return JSONResponse(_exercise_call(exs.get_workspace, request.state.user, ex_id)["exercise"])


@router.post("/api/exercises")
@require_capability("bcm.exercise.manage")
async def api_exercise_create(request: Request):
    eid = _exercise_call(exs.create_exercise, request.state.user, await _json_body(request))
    return JSONResponse({"id": eid}, status_code=201)


@router.put("/api/exercises/{ex_id}")
@require_capability("bcm.exercise.manage")
async def api_exercise_update(request: Request, ex_id: int):
    _exercise_call(exs.update_exercise, request.state.user, ex_id, await _json_body(request))
    return JSONResponse({"ok": True})


@router.delete("/api/exercises/{ex_id}")
@require_capability("bcm.exercise.manage")
async def api_exercise_delete(request: Request, ex_id: int):
    _exercise_call(exs.delete_exercise, request.state.user, ex_id)
    return JSONResponse({"ok": True})

@router.get("/api/vendors")
@require_capability("module.bcm.access")
async def api_vendors_list(request: Request):
    return JSONResponse(ds.list_vendors())


@router.get("/api/vendors/{vid}")
@require_capability("module.bcm.access")
async def api_vendor_detail(request: Request, vid: int):
    v = ds.get_vendor(vid)
    if not v:
        raise HTTPException(404)
    v["assessments"] = ds.list_vendor_assessments(vid)
    return JSONResponse(v)


@router.post("/api/vendors")
@require_capability("bcm.vendor.manage")
async def api_vendor_create(request: Request):
    body = await _json_body(request)
    vid = ds.create_vendor(body)
    vendor = ds.get_vendor(vid)
    emit("vendor.created", source_module="bcm", entity_type="vendor", entity_id=vid,
         payload={"name": (vendor or {}).get("name", ""), "canonical_id": (vendor or {}).get("canonical_id"),
                  "source_module": "bcm"},
         user_id=request.state.user["id"])
    return JSONResponse({"id": vid}, status_code=201)


@router.put("/api/vendors/{vid}")
@require_capability("bcm.vendor.manage")
async def api_vendor_update(request: Request, vid: int):
    body = await _json_body(request)
    ds.update_vendor(vid, body)
    return JSONResponse({"ok": True})


@router.delete("/api/vendors/{vid}")
@require_capability("bcm.vendor.manage")
async def api_vendor_delete(request: Request, vid: int):
    ds.delete_vendor(vid)
    return JSONResponse({"ok": True})


@router.get("/api/vendors/{vid}/cross-module")
@require_capability("module.bcm.access")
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
@require_capability("bcm.vendor.manage")
async def api_vendor_assessment_create(request: Request, vid: int):
    body = await _json_body(request)
    aid = ds.create_vendor_assessment(vid, body)
    return JSONResponse({"id": aid}, status_code=201)


@router.get("/api/compliance")
@require_capability("module.bcm.access")
async def api_compliance_list(request: Request):
    fw = request.query_params.get("framework")
    return JSONResponse(ds.list_compliance_controls(framework=fw))


@router.get("/api/compliance/{cid}")
@require_capability("module.bcm.access")
async def api_compliance_detail(request: Request, cid: int):
    c = ds.get_compliance_control(cid)
    if not c:
        raise HTTPException(404)
    c["evidence"] = ds.list_compliance_evidence(cid, request.state.user)
    return JSONResponse(c)


@router.post("/api/compliance")
@require_capability("bcm.compliance.manage")
async def api_compliance_create(request: Request):
    body = await _json_body(request)
    cid = ds.create_compliance_control(body)
    return JSONResponse({"id": cid}, status_code=201)


@router.put("/api/compliance/{cid}")
@require_capability("bcm.compliance.manage")
async def api_compliance_update(request: Request, cid: int):
    body = await _json_body(request)
    ds.update_compliance_control(cid, body)
    return JSONResponse({"ok": True})


@router.delete("/api/compliance/{cid}")
@require_capability("bcm.compliance.manage")
async def api_compliance_delete(request: Request, cid: int):
    try:
        ds.delete_compliance_control(cid)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return JSONResponse({"ok": True})


@router.post("/api/compliance/{cid}/evidence")
@require_capability("bcm.compliance.manage")
async def api_compliance_evidence_create(request: Request, cid: int):
    body = await _json_body(request)
    try:
        raw_id = body.get("vault_evidence_id")
        if type(raw_id) is int:
            vault_id = raw_id
        elif isinstance(raw_id, str) and raw_id.isascii() and raw_id.isdigit():
            vault_id = int(raw_id)
        else:
            raise ValueError("Choose a Vault artifact")
        if vault_id <= 0 or vault_id > 2**63 - 1:
            raise ValueError("Choose a Vault artifact")
        eid = ds.attach_compliance_vault_evidence(
            cid, vault_id, request.state.user, body.get("title"), body.get("notes")
        )
    except LookupError:
        raise HTTPException(404, "Control or Vault artifact not found") from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return JSONResponse({"id": eid}, status_code=201)


@router.get("/api/compliance-evidence/legacy")
@require_capability("module.bcm.access")
async def api_compliance_legacy_inventory(request: Request):
    from modules.evidence.legacy_migration import bcm_inventory
    return JSONResponse({"items": bcm_inventory(request.state.user)})


@router.post("/api/compliance-evidence/legacy/{eid}/reconcile")
@require_capability("bcm.compliance.manage")
async def api_compliance_legacy_reconcile(request: Request, eid: int):
    from modules.evidence.legacy_migration import reconcile_bcm_file
    body = await _json_body(request)
    try:
        raw = body.get("vault_evidence_id")
        if type(raw) is int:
            vault_id = raw
        elif isinstance(raw, str) and raw.isascii() and raw.isdigit():
            vault_id = int(raw)
        else:
            raise ValueError
        if vault_id < 1:
            raise ValueError
    except (TypeError, ValueError):
        raise HTTPException(422, "Choose a Vault artifact") from None
    try:
        result = reconcile_bcm_file(eid, vault_id, request.state.user)
    except LookupError:
        raise HTTPException(404, "BCM reference or Vault artifact not found") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return JSONResponse({"id": eid, "vault_evidence_id": result})


@router.delete("/api/compliance/{cid}/evidence/{eid}")
@require_capability("bcm.compliance.manage")
async def api_compliance_evidence_delete(request: Request, cid: int, eid: int):
    try:
        ds.delete_compliance_evidence(cid, eid, request.state.user)
    except LookupError:
        raise HTTPException(404, "Compliance evidence not found") from None
    return JSONResponse({"ok": True})


@router.get("/api/training")
@require_capability("module.bcm.access")
async def api_training_list(request: Request):
    return JSONResponse(ds.list_training_modules())


@router.get("/api/training/attestations/all")
@require_capability("bcm.training.manage")
async def api_attestation_log(request: Request):
    return JSONResponse(ds.list_attestations())


@router.get("/api/training/{mid}")
@require_capability("module.bcm.access")
async def api_training_detail(request: Request, mid: int):
    m = ds.get_training_module(mid)
    if not m:
        raise HTTPException(404)
    m["attestations"] = ds.list_attestations(module_id=mid)
    return JSONResponse(m)


@router.post("/api/training")
@require_capability("bcm.training.manage")
async def api_training_create(request: Request):
    body = await _json_body(request)
    mid = ds.create_training_module(body)
    return JSONResponse({"id": mid}, status_code=201)


@router.put("/api/training/{mid}")
@require_capability("bcm.training.manage")
async def api_training_update(request: Request, mid: int):
    body = await _json_body(request)
    ds.update_training_module(mid, body)
    return JSONResponse({"ok": True})


@router.delete("/api/training/{mid}")
@require_capability("bcm.training.manage")
async def api_training_delete(request: Request, mid: int):
    ds.delete_training_module(mid)
    return JSONResponse({"ok": True})


@router.post("/api/training/{mid}/attest")
@require_capability("module.bcm.access")
async def api_training_attest(request: Request, mid: int):
    body = await _json_body(request)
    user = request.state.user
    data = {
        "module_id": mid,
        "user_id": user["id"],
        "user_name": user.get("full_name"),
        "user_email": user.get("email"),
        "signature": body.get("signature"),
        "score": body.get("score"),
        "ip": request.client.host if request.client else None,
        "user_agent": request.headers.get("user-agent"),
        "expires_at": body.get("expires_at"),
    }
    aid = ds.create_attestation(data)
    return JSONResponse({"id": aid}, status_code=201)


@router.get("/api/documents")
@require_capability("module.bcm.access")
async def api_documents_list(request: Request):
    return JSONResponse(ds.list_documents())


@router.get("/api/documents/{doc_id}")
@require_capability("module.bcm.access")
async def api_document_detail(request: Request, doc_id: int):
    d = ds.get_document(doc_id)
    if not d:
        raise HTTPException(404)
    d["chunks"] = ds.get_chunks(doc_id=doc_id)
    return JSONResponse(d)


@router.post("/api/documents")
@require_capability("bcm.document.manage")
async def api_document_create(request: Request):
    body = await _json_body(request)
    body["uploaded_by"] = _uname(request)
    did = ds.create_document(body)
    if body.get("content"):
        from modules.bcm import ai_service as ai
        chunks = ai.chunk_text(body["content"])
        ds.save_chunks(did, chunks)
    return JSONResponse({"id": did}, status_code=201)


@router.post("/api/documents/{doc_id}/reindex")
@require_capability("bcm.document.manage")
async def api_document_reindex(request: Request, doc_id: int):
    doc = ds.get_document(doc_id)
    if not doc or not doc.get("content"):
        raise HTTPException(400, "No content to index")
    from modules.bcm import ai_service as ai
    chunks = ai.chunk_text(doc["content"])
    ds.save_chunks(doc_id, chunks)
    return JSONResponse({"chunk_count": len(chunks)})


@router.delete("/api/documents/{doc_id}")
@require_capability("bcm.document.manage")
async def api_document_delete(request: Request, doc_id: int):
    ds.delete_document(doc_id)
    return JSONResponse({"ok": True})


@router.post("/api/documents/ask")
@require_capability("bcm.ai.use")
async def api_document_ask(request: Request):
    if not check_ai_rate_limit(str(_uid(request))):
        return JSONResponse({"error": "AI rate limit exceeded. Maximum 60 requests per hour."}, status_code=429)
    record_ai_call(str(_uid(request)))
    from modules.bcm import ai_service as ai
    body = await _json_body(request)
    question = body.get("question", "").strip()
    if not question:
        raise HTTPException(400, "Question required")
    try:
        answer, cited_ids = ai.rag_ask(question)
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    ds.save_document_query(_uid(request), question, answer,
                           ",".join(str(i) for i in cited_ids), "anthropic")
    return JSONResponse({"answer": answer, "cited_chunk_ids": cited_ids})


@router.get("/api/dependencies/graph")
@require_capability("module.bcm.access")
async def api_dependency_graph(request: Request):
    return JSONResponse(ds.get_dependency_graph())


@router.get("/api/dependencies/nodes")
@require_capability("module.bcm.access")
async def api_dependency_nodes_list(request: Request):
    return JSONResponse(ds.list_dependency_nodes())


@router.get("/api/dependencies/nodes/{nid}")
@require_capability("module.bcm.access")
async def api_dependency_node_detail(request: Request, nid: int):
    n = ds.get_dependency_node(nid)
    if not n:
        raise HTTPException(404)
    return JSONResponse(n)


@router.post("/api/dependencies/nodes")
@require_capability("bcm.dependency.manage")
async def api_dependency_node_create(request: Request):
    body = await _json_body(request)
    nid = ds.create_dependency_node(body)
    return JSONResponse({"id": nid}, status_code=201)


@router.put("/api/dependencies/nodes/{nid}")
@require_capability("bcm.dependency.manage")
async def api_dependency_node_update(request: Request, nid: int):
    body = await _json_body(request)
    ds.update_dependency_node(nid, body)
    return JSONResponse({"ok": True})


@router.delete("/api/dependencies/nodes/{nid}")
@require_capability("bcm.dependency.manage")
async def api_dependency_node_delete(request: Request, nid: int):
    ds.delete_dependency_node(nid)
    return JSONResponse({"ok": True})


@router.get("/api/dependencies/edges")
@require_capability("module.bcm.access")
async def api_dependency_edges_list(request: Request):
    source = request.query_params.get("source_id")
    return JSONResponse(ds.list_dependency_edges(source_id=int(source) if source else None))


@router.post("/api/dependencies/edges")
@require_capability("bcm.dependency.manage")
async def api_dependency_edge_create(request: Request):
    body = await _json_body(request)
    eid = ds.create_dependency_edge(body)
    return JSONResponse({"id": eid}, status_code=201)


@router.delete("/api/dependencies/edges/{eid}")
@require_capability("bcm.dependency.manage")
async def api_dependency_edge_delete(request: Request, eid: int):
    ds.delete_dependency_edge(eid)
    return JSONResponse({"ok": True})


@router.get("/api/dependencies/impact/{nid}")
@require_capability("module.bcm.access")
async def api_dependency_impact(request: Request, nid: int):
    chain = ds.get_impact_chain(nid)
    return JSONResponse({"node_id": nid, "impacted": chain})


@router.get("/api/coverage")
@require_capability("module.bcm.access")
async def api_coverage(request: Request):
    summary = ds.get_coverage_summary()
    bia_list = ds.list_bia()
    for b in bia_list:
        b["plan_links"] = ds.list_bia_plan_links(bia_id=b["id"])
    summary["bia_records"] = bia_list
    return JSONResponse(summary)


@router.post("/api/coverage/links")
@require_capability("bcm.bia.manage")
async def api_coverage_link_create(request: Request):
    body = await _json_body(request)
    body["created_by"] = _uname(request)
    lid = ds.create_bia_plan_link(body)
    return JSONResponse({"id": lid}, status_code=201)


@router.delete("/api/coverage/links/{link_id}")
@require_capability("bcm.bia.manage")
async def api_coverage_link_delete(request: Request, link_id: int):
    ds.delete_bia_plan_link(link_id)
    return JSONResponse({"ok": True})


@router.get("/api/chat")
@require_capability("module.bcm.access")
async def api_chat_history(request: Request):
    msgs = ds.list_chat_messages(_uid(request))
    msgs.reverse()
    return JSONResponse(msgs)


@router.post("/api/chat")
@require_capability("bcm.ai.use")
async def api_chat_send(request: Request):
    if not check_ai_rate_limit(str(_uid(request))):
        return JSONResponse({"error": "AI rate limit exceeded. Maximum 60 requests per hour."}, status_code=429)
    record_ai_call(str(_uid(request)))
    from modules.bcm import ai_service as ai
    body = await _json_body(request)
    message = body.get("message", "").strip()
    if not message:
        raise HTTPException(400, "Message required")
    uid = _uid(request)
    ds.save_chat_message(uid, "user", message)
    history = ds.list_chat_messages(uid, limit=20)
    history.reverse()
    reply = ai.chat(history)  # AIUnavailable / AIPolicyError reach the app-wide handlers with their sentence
    ds.save_chat_message(uid, "assistant", reply, "anthropic")
    return JSONResponse({"reply": reply})


@router.post("/api/chat/clear")
@require_capability("module.bcm.access")
async def api_chat_clear(request: Request):
    ds.clear_chat_history(_uid(request))
    return JSONResponse({"ok": True})


@router.post("/api/ai/generate-plan")
@require_capability("bcm.ai.use")
async def api_ai_generate_plan(request: Request):
    if not check_ai_rate_limit(str(_uid(request))):
        return JSONResponse({"error": "AI rate limit exceeded. Maximum 60 requests per hour."}, status_code=429)
    record_ai_call(str(_uid(request)))
    from modules.bcm import ai_service as ai
    body = await _json_body(request)
    content = ai.generate_plan(
        scenario=body.get("scenario", "Business Continuity"),
        scope=body.get("scope", ""),
        industry=body.get("industry", ""),
        extra_context=body.get("extra_context", ""),
    )
    return JSONResponse({"content": content})


@router.post("/api/ai/generate-plan/save")
@require_capability("bcm.plan.manage")
async def api_ai_save_generated_plan(request: Request):
    body = await _json_body(request)
    pid = ds.create_plan({
        "title": body.get("title", "AI-Generated Plan"),
        "scope": body.get("scope"),
        "owner": body.get("owner") or _uname(request),
        "business_unit_id": request.state.user.get("business_unit_id"),
        "content": body.get("content"),
        "status": "draft",
    })
    return JSONResponse({"id": pid}, status_code=201)


# ── CSV Export ────────────────────────────────────────────────────────────────

@router.get("/api/export/csv")
@require_capability("module.bcm.access")
async def api_export_csv(request: Request):
    import csv
    import io
    from starlette.responses import StreamingResponse
    bu_scope = bu_scope_ids(request.state.user)
    where, params = "", []
    if bu_scope is not None:
        ph = ",".join(["%s"] * len(bu_scope))
        where = f"WHERE (business_unit_id IN ({ph}) OR business_unit_id IS NULL)"
        params = list(bu_scope)
    db = get_db()
    try:
        rows = db.execute(
            "SELECT title, description, severity, status, commander, "
            "affected_systems, impact, assigned_to, declared_at, resolved_at, created_at "
            f"FROM bcm_incidents {where} ORDER BY created_at DESC",
            params,
        ).fetchall()
    finally:
        db.close()
    columns = ["title", "description", "severity", "status", "commander",
               "affected_systems", "impact", "assigned_to", "declared_at", "resolved_at", "created_at"]
    from core.report_kit import identity
    from core.report_kit.identity import download_headers
    from core.timeutils import utcnow
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(columns)
    for r in rows:
        writer.writerow(identity.csv_row([r[c] if c in r.keys() else "" for c in columns]))
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers=download_headers(identity.safe_filename("ThemisIQ_continuity_incidents", "csv", when=utcnow())),
    )


@router.get("/api/reports/summary")
@require_capability("module.bcm.access")
async def api_reports_summary(request: Request):
    from modules.bcm import dashboard_metrics
    return JSONResponse(dashboard_metrics.stats(request.state.user))


@router.post("/api/reports/board")
@require_capability("bcm.report.generate")
async def api_reports_board(request: Request):
    from modules.bcm import ai_service as ai, dashboard_metrics
    stats = dashboard_metrics.stats(request.state.user)
    try:
        narrative = ai.generate_board_narrative(dashboard_metrics.for_narrative(stats))
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    checked = grounding.check(narrative, stats)      # a model's draft: is every figure in it a figure of the data?
    return JSONResponse({"stats": stats, "narrative": narrative, "narrative_check": checked.sentence(), "narrative_grounded": checked.ok})


@router.get("/api/board-report/document")
@require_capability("bcm.report.generate")
async def api_board_report_document(request: Request):
    """The Resilience board report as a document: `?format=pdf` (the default) or `xlsx`. The figures are the dashboard's and the
    words are written from them, so no model is called and the AI narrative above stays optional."""
    fmt = respond.format_of(request)
    if fmt is None:
        raise HTTPException(400, "Choose pdf or xlsx")
    user = request.state.user
    report = board.board_report(user)
    log_audit(user, "bcm", "report_export", entity_type="board_report", ip=respond.client_ip(request),
              details=f"format={fmt}; tier={report.meta.tier}")
    return await respond.download(report, fmt, "ThemisIQ_continuity_board_report")


from modules.bcm.routes_exercises import router as exercise_workspace_router
router.include_router(exercise_workspace_router)
