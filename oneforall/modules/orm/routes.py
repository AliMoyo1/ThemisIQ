"""
ORM module — Operational Risk Management.
SPA at GET /orm/ with JSON APIs at /orm/api/*.
"""
from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from core.middleware import require_module, require_capability, log_audit
from core.shell_context import shell_ctx
from core.rbac import has_capability
from core.report_kit import grounding, respond
from core.events import emit, ORM_EVENT_LOGGED, ORM_EVENT_ELEVATED, ORM_EVENT_RESOLVED
from modules.orm import data_service as ds
from modules.orm import ai_service as ai
from modules.orm import board_report as board
from modules.governance.data_service import bu_scope_ids

router = APIRouter(prefix="/orm", tags=["orm"])
templates = Jinja2Templates(directory=["modules/orm/templates", "templates"])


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


# ── SPA ───────────────────────────────────────────────────────────────────────

_SPA_PAGES = {"events", "indicators", "reports", "chat", "assessment", "ai-controls", "aims", "rcsa"}


@router.get("/", response_class=HTMLResponse)
@require_module("orm")
async def orm_spa(request: Request):
    user = request.state.user
    return templates.TemplateResponse(request, "index.html", {
        "user": user,
        "orm_can_manage_controls": has_capability(user, "orm.event.manage"),
        **shell_ctx(request, active_module="orm"),
    })


@router.get("/{page}", response_class=HTMLResponse)
@require_module("orm")
async def orm_spa_page(request: Request, page: str):
    if page.startswith("api") or page not in _SPA_PAGES:
        raise HTTPException(404)
    return await orm_spa(request)


# ── Dashboard ─────────────────────────────────────────────────────────────────

@router.get("/api/dashboard")
@require_capability("module.orm.access")
async def api_dashboard(request: Request):
    days = int(request.query_params.get("days", 30))
    user = request.state.user
    stats = ds.get_dashboard_stats(days=days, user=user)
    stats["departments"] = ds.get_distinct_departments(user=user)
    stats["active_bcm_incident"] = ds.has_active_bcm_incident(user=user)
    stats["active_sentinel_breach"] = ds.has_active_sentinel_breach(user=user)
    # KRIs have no business-unit owner and the Indicators page is organization-wide.
    # Declare that scope so their alerts are not mistaken for unit-only figures.
    stats["kri_alerts_scope"] = "organization"
    stats["kri_alerts"] = _get_kri_alerts()
    # sla_overdue already included in get_dashboard_stats()
    return JSONResponse(stats)


def _get_kri_alerts():
    kris = ds.list_kris()
    alerts = []
    for k in kris:
        val = k.get("current_value") or 0
        crit = k.get("threshold_crit")
        warn = k.get("threshold_warn")
        if crit and val >= crit:
            alerts.append({"name": k["name"], "value": val, "level": "critical"})
        elif warn and val >= warn:
            alerts.append({"name": k["name"], "value": val, "level": "warning"})
    return alerts


# ── Events ────────────────────────────────────────────────────────────────────

@router.get("/api/events")
@require_capability("module.orm.access")
async def api_events_list(request: Request):
    p = request.query_params
    return JSONResponse(ds.list_events(
        event_type=p.get("event_type"),
        severity=p.get("severity"),
        status=p.get("status"),
        department=p.get("department"),
        date_from=p.get("date_from"),
        date_to=p.get("date_to"),
        bu_scope=bu_scope_ids(request.state.user),
    ))


@router.get("/api/events/{event_id}")
@require_capability("module.orm.access")
async def api_event_detail(request: Request, event_id: int):
    ev = ds.get_event(event_id)
    if not ev:
        raise HTTPException(404)
    scope = bu_scope_ids(request.state.user)
    if scope is not None and ev.get("business_unit_id") is not None and ev["business_unit_id"] not in scope:
        raise HTTPException(404)
    return JSONResponse(ev)


@router.post("/api/events")
@require_capability("orm.event.log")
async def api_event_create(request: Request):
    body = await _json_body(request)
    body["reported_by"] = _uid(request)
    eid = ds.create_event(body)
    emit(
        ORM_EVENT_LOGGED,
        source_module="orm",
        entity_type="event",
        entity_id=eid,
        payload={
            "title": body.get("title", ""),
            "event_type": body.get("event_type", ""),
            "severity": body.get("severity", "medium"),
            "financial_impact": body.get("financial_impact", 0),
        },
        user_id=_uid(request),
    )
    return JSONResponse({"id": eid}, status_code=201)


def _event_in_scope_or_404(request: Request, event_id: int) -> dict:
    """Same check api_event_detail already applies on read -- PLAN-36 P06
    discovery found update/delete never applied it at all, so a holder of
    the broad orm.event.manage capability could mutate/delete an event
    entirely outside their own business-unit scope. 404, not 403: never
    confirm an out-of-scope id exists."""
    ev = ds.get_event(event_id)
    if not ev:
        raise HTTPException(404)
    scope = bu_scope_ids(request.state.user)
    if scope is not None and ev.get("business_unit_id") is not None and ev["business_unit_id"] not in scope:
        raise HTTPException(404)
    return ev


@router.put("/api/events/{event_id}")
@require_capability("orm.event.manage")
async def api_event_update(request: Request, event_id: int):
    _event_in_scope_or_404(request, event_id)
    body = await _json_body(request)
    ds.update_event(event_id, body)
    new_status = (body.get("status") or "").lower()
    if new_status in ("resolved", "closed"):
        ev = ds.get_event(event_id)
        if ev:
            emit(
                ORM_EVENT_RESOLVED,
                source_module="orm", entity_type="event", entity_id=event_id,
                payload={
                    "title": ev.get("title", ""),
                    "event_type": ev.get("event_type", ""),
                    "severity": ev.get("severity", ""),
                    "financial_impact": ev.get("financial_impact", 0),
                    "closed_status": new_status,
                },
                user_id=_uid(request),
            )
    return JSONResponse({"ok": True})


@router.delete("/api/events/{event_id}")
@require_capability("orm.event.manage")
async def api_event_delete(request: Request, event_id: int):
    _event_in_scope_or_404(request, event_id)
    ds.delete_event(event_id)
    return JSONResponse({"ok": True})


@router.post("/api/events/{event_id}/elevate")
@require_capability("orm.event.manage")
async def api_event_elevate(request: Request, event_id: int):
    """Elevate an ORM event to an ERM enterprise risk."""
    ev = ds.get_event(event_id)
    if not ev:
        raise HTTPException(404)
    body = await _json_body(request)

    # Map ORM event type → ERM category
    _type_to_category = {
        "process_failure": "operational", "fraud": "operational",
        "system_failure": "technology", "human_error": "operational",
        "outage": "technology", "vendor_failure": "third_party",
        "customer_impact": "reputational",
    }
    category = _type_to_category.get(ev.get("event_type", ""), "operational")

    # Score from severity
    sev_map = {"critical": (5, 5), "high": (4, 4), "medium": (3, 3), "low": (2, 2)}
    l, i = sev_map.get(ev.get("severity", "medium"), (3, 3))

    from modules.erm import data_service as erm_ds
    risk_data = {
        "title": body.get("title") or ev["title"],
        "description": (ev.get("description") or "") + f"\n\nElevated from ORM event #{event_id}.",
        "category": category,
        "likelihood": l, "impact": i,
        "treatment": "mitigate",
        "source_module": "orm",
        "source_risk_id": event_id,
        "board_visibility": 1 if ev.get("severity") in ("critical",) else 0,
        "created_by": _uid(request),
    }
    erm_risk_id = erm_ds.create_enterprise_risk(risk_data)
    ds.link_to_erm(event_id, erm_risk_id)

    emit(
        ORM_EVENT_ELEVATED,
        source_module="orm",
        entity_type="event",
        entity_id=event_id,
        payload={
            "title": ev["title"],
            "erm_risk_id": erm_risk_id,
            "severity": ev.get("severity"),
            "financial_impact": ev.get("financial_impact", 0),
        },
        user_id=_uid(request),
    )
    return JSONResponse({"ok": True, "erm_risk_id": erm_risk_id})


# ── KRIs ──────────────────────────────────────────────────────────────────────

@router.get("/api/kris")
@require_capability("module.orm.access")
async def api_kris_list(request: Request):
    return JSONResponse(ds.list_kris())


@router.post("/api/kris")
@require_capability("orm.kri.manage")
async def api_kri_create(request: Request):
    body = await _json_body(request)
    kid = ds.create_kri(body)
    return JSONResponse({"id": kid}, status_code=201)


@router.put("/api/kris/{kri_id}")
@require_capability("orm.kri.manage")
async def api_kri_update(request: Request, kri_id: int):
    body = await _json_body(request)
    ds.update_kri(kri_id, body, user_id=_uid(request))
    return JSONResponse({"ok": True})


@router.get("/api/kris/{kri_id}/history")
@require_capability("module.orm.access")
async def api_kri_history(request: Request, kri_id: int):
    limit = int(request.query_params.get("limit", 12))
    return JSONResponse(ds.get_kri_history(kri_id, limit=limit))


@router.delete("/api/kris/{kri_id}")
@require_capability("orm.kri.manage")
async def api_kri_delete(request: Request, kri_id: int):
    ds.delete_kri(kri_id)
    return JSONResponse({"ok": True})


# ── Users list (for owner pickers) ───────────────────────────────────────────

@router.get("/api/users")
@require_capability("module.orm.access")
async def api_users_list(request: Request):
    user = request.state.user
    org_id = user.get("org_id")
    from database import get_db as _gdb
    db = _gdb()
    try:
        if org_id:
            rows = db.execute(
                "SELECT id, full_name, email FROM users "
                "WHERE is_active=1 AND org_id=%s ORDER BY full_name", (org_id,)
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT id, full_name, email FROM users "
                "WHERE is_active=1 ORDER BY full_name"
            ).fetchall()
        return JSONResponse([dict(r) for r in rows])
    finally:
        db.close()


# ── AI ────────────────────────────────────────────────────────────────────────

@router.post("/api/ai/analyze/{event_id}")
@require_capability("orm.ai.use")
async def api_ai_analyze(request: Request, event_id: int):
    ev = _event_in_scope_or_404(request, event_id)
    result = ai.analyze_event(ev)
    # The analysis fills fields the owner has left empty. It never replaces what a person wrote.
    update = {}
    if result.get("root_cause_category") and not ev.get("root_cause_category"):
        update["root_cause_category"] = result["root_cause_category"]
    if result.get("corrective_action") and not ev.get("corrective_action"):
        update["corrective_action"] = result["corrective_action"]
    if result.get("preventive_action") and not ev.get("preventive_action"):
        update["preventive_action"] = result["preventive_action"]
    if update:
        ds.update_event(event_id, update)
    return JSONResponse(result)


@router.post("/api/ai/board-report")
@require_capability("orm.report.generate")
async def api_ai_board_report(request: Request):
    days = int((await _json_body(request)).get("days", 30))
    stats = ds.get_dashboard_stats(days=days, user=request.state.user)
    narrative = ai.generate_trend_narrative(stats)
    checked = grounding.check(narrative, stats)
    return JSONResponse({"narrative": narrative, "stats": stats, "narrative_check": checked.sentence(), "narrative_grounded": checked.ok})


@router.get("/api/board-report/document")
@require_capability("orm.report.generate")
async def api_board_report_document(request: Request):
    fmt = respond.format_of(request)
    if fmt is None:
        raise HTTPException(400, "Choose pdf or xlsx")
    user = request.state.user
    report = board.board_report(user)
    log_audit(user, "orm", "report_export", entity_type="board_report", ip=respond.client_ip(request),
              details=f"format={fmt}; tier={report.meta.tier}")
    return await respond.download(report, fmt, "ThemisIQ_operations_risk_board_report")


@router.post("/api/chat")
@require_capability("orm.ai.use")
async def api_chat_send(request: Request):
    body = await _json_body(request)
    message = body.get("message", "").strip()
    if not message:
        raise HTTPException(400, "Message required")
    uid = _uid(request)
    ds.save_chat(uid, "user", message)
    history = ds.list_chat(uid, limit=20)
    msgs = [{"role": m["role"], "content": m["content"]} for m in history]
    stats = ds.get_dashboard_stats(user=request.state.user)
    reply = ai.chat(msgs, stats=stats)
    ds.save_chat(uid, "assistant", reply, "anthropic")
    return JSONResponse({"reply": reply})


@router.get("/api/chat")
@require_capability("module.orm.access")
async def api_chat_history(request: Request):
    return JSONResponse(ds.list_chat(_uid(request)))


@router.post("/api/chat/clear")
@require_capability("module.orm.access")
async def api_chat_clear(request: Request):
    ds.clear_chat(_uid(request))
    return JSONResponse({"ok": True})


# ── Event Templates ───────────────────────────────────────────────────────────

@router.get("/api/event-templates")
@require_capability("module.orm.access")
async def api_event_templates_list(request: Request):
    category = request.query_params.get("category")
    return JSONResponse(ds.list_event_templates(category=category))


@router.post("/api/event-templates")
@require_capability("orm.event.manage")
async def api_event_template_create(request: Request):
    body = await _json_body(request)
    tid = ds.create_event_template(body)
    return JSONResponse({"id": tid}, status_code=201)


@router.put("/api/event-templates/{template_id}")
@require_capability("orm.event.manage")
async def api_event_template_update(request: Request, template_id: int):
    body = await _json_body(request)
    ds.update_event_template(template_id, body)
    return JSONResponse({"ok": True})


@router.delete("/api/event-templates/{template_id}")
@require_capability("orm.event.manage")
async def api_event_template_delete(request: Request, template_id: int):
    ds.delete_event_template(template_id)
    return JSONResponse({"ok": True})


@router.post("/api/event-templates/{template_id}/activate")
@require_capability("orm.event.log")
async def api_event_template_activate(request: Request, template_id: int):
    """Instantly create an ORM event from a template."""
    tmpl = ds.get_event_template(template_id)
    if not tmpl:
        raise HTTPException(404, "Template not found")
    body = await _json_body(request)  # optional overrides
    event_data = {
        "title":                tmpl["title"],
        "description":          tmpl["description"],
        "event_type":           tmpl["event_type"],
        "severity":             tmpl["severity"],
        "department":           body.get("department") or tmpl.get("department"),
        "process_affected":     tmpl.get("process_affected"),
        "root_cause_category":  tmpl.get("root_cause_category"),
        "corrective_action":    tmpl.get("corrective_action"),
        "preventive_action":    tmpl.get("preventive_action"),
        "basel_category":       tmpl.get("basel_category"),
        "status":               "open",
        "reported_by":          _uid(request),
    }
    eid = ds.create_event(event_data)
    ds.increment_template_usage(template_id)
    emit(
        ORM_EVENT_LOGGED,
        source_module="orm", entity_type="event", entity_id=eid,
        payload={"title": event_data["title"], "event_type": event_data["event_type"],
                 "severity": event_data["severity"], "financial_impact": 0},
        user_id=_uid(request),
    )
    return JSONResponse({"id": eid, "ok": True}, status_code=201)


# ── Event Workflow ─────────────────────────────────────────────────────────────

@router.post("/api/events/{event_id}/workflow")
@require_capability("orm.event.manage")
async def api_event_workflow_advance(request: Request, event_id: int):
    body = await _json_body(request)
    to_step = body.get("step", "").strip()
    valid = ["identified", "under_investigation", "root_cause_confirmed", "remediation", "closed"]
    if to_step not in valid:
        raise HTTPException(400, f"Invalid step. Must be one of: {valid}")
    result = ds.transition_event_workflow(
        event_id, to_step, user_id=_uid(request), notes=body.get("notes")
    )
    if not result:
        raise HTTPException(404, "Event not found")
    return JSONResponse(result)


@router.get("/api/events/{event_id}/workflow")
@require_capability("module.orm.access")
async def api_event_workflow_history(request: Request, event_id: int):
    return JSONResponse(ds.get_event_workflow_history(event_id))


# ── RCSA — Risk & Control Self-Assessment ─────────────────────────────────────

@router.get("/api/rcsa")
@require_capability("module.orm.access")
async def api_rcsa_list(request: Request):
    return JSONResponse(ds.list_rcsa_assessments())


@router.post("/api/rcsa")
@require_capability("orm.event.manage")
async def api_rcsa_create(request: Request):
    body = await _json_body(request)
    body["created_by"] = _uid(request)
    aid = ds.create_rcsa_assessment(body)
    return JSONResponse({"id": aid}, status_code=201)


@router.get("/api/rcsa/{assessment_id}")
@require_capability("module.orm.access")
async def api_rcsa_get(request: Request, assessment_id: int):
    a = ds.get_rcsa_assessment(assessment_id)
    if not a:
        raise HTTPException(404)
    return JSONResponse(a)


@router.put("/api/rcsa/{assessment_id}")
@require_capability("orm.event.manage")
async def api_rcsa_update(request: Request, assessment_id: int):
    body = await _json_body(request)
    ds.update_rcsa_assessment(assessment_id, body)
    return JSONResponse({"ok": True})


@router.delete("/api/rcsa/{assessment_id}")
@require_capability("orm.event.manage")
async def api_rcsa_delete(request: Request, assessment_id: int):
    ds.delete_rcsa_assessment(assessment_id)
    return JSONResponse({"ok": True})


# ── RCSA Risks ────────────────────────────────────────────────────────────────

@router.get("/api/rcsa/{assessment_id}/risks")
@require_capability("module.orm.access")
async def api_rcsa_risks_list(request: Request, assessment_id: int):
    return JSONResponse(ds.list_rcsa_risks(assessment_id))


@router.post("/api/rcsa/{assessment_id}/risks")
@require_capability("orm.event.manage")
async def api_rcsa_risk_create(request: Request, assessment_id: int):
    body = await _json_body(request)
    body["assessment_id"] = assessment_id
    rid = ds.create_rcsa_risk(body)
    return JSONResponse({"id": rid}, status_code=201)


@router.put("/api/rcsa/risks/{risk_id}")
@require_capability("orm.event.manage")
async def api_rcsa_risk_update(request: Request, risk_id: int):
    body = await _json_body(request)
    ds.update_rcsa_risk(risk_id, body)
    return JSONResponse({"ok": True})


@router.delete("/api/rcsa/risks/{risk_id}")
@require_capability("orm.event.manage")
async def api_rcsa_risk_delete(request: Request, risk_id: int):
    ds.delete_rcsa_risk(risk_id)
    return JSONResponse({"ok": True})


# ── RCSA Controls ─────────────────────────────────────────────────────────────

@router.get("/api/rcsa/risks/{risk_id}/controls")
@require_capability("module.orm.access")
async def api_rcsa_controls_list(request: Request, risk_id: int):
    return JSONResponse(ds.list_rcsa_controls(risk_id))


@router.post("/api/rcsa/risks/{risk_id}/controls")
@require_capability("orm.event.manage")
async def api_rcsa_control_create(request: Request, risk_id: int):
    body = await _json_body(request)
    body["risk_id"] = risk_id
    cid = ds.create_rcsa_control(body)
    return JSONResponse({"id": cid}, status_code=201)


@router.put("/api/rcsa/controls/{control_id}")
@require_capability("orm.event.manage")
async def api_rcsa_control_update(request: Request, control_id: int):
    body = await _json_body(request)
    ds.update_rcsa_control(control_id, body)
    return JSONResponse({"ok": True})


@router.delete("/api/rcsa/controls/{control_id}")
@require_capability("orm.event.manage")
async def api_rcsa_control_delete(request: Request, control_id: int):
    ds.delete_rcsa_control(control_id)
    return JSONResponse({"ok": True})


# ── RCSA Actions ──────────────────────────────────────────────────────────────

@router.get("/api/rcsa/{assessment_id}/actions")
@require_capability("module.orm.access")
async def api_rcsa_actions_list(request: Request, assessment_id: int):
    return JSONResponse(ds.list_rcsa_actions(assessment_id=assessment_id))


@router.post("/api/rcsa/controls/{control_id}/actions")
@require_capability("orm.event.manage")
async def api_rcsa_action_create(request: Request, control_id: int):
    body = await _json_body(request)
    body["control_id"] = control_id
    actid = ds.create_rcsa_action(body)
    return JSONResponse({"id": actid}, status_code=201)


@router.put("/api/rcsa/actions/{action_id}")
@require_capability("orm.event.manage")
async def api_rcsa_action_update(request: Request, action_id: int):
    body = await _json_body(request)
    ds.update_rcsa_action(action_id, body)
    return JSONResponse({"ok": True})


@router.delete("/api/rcsa/actions/{action_id}")
@require_capability("orm.event.manage")
async def api_rcsa_action_delete(request: Request, action_id: int):
    ds.delete_rcsa_action(action_id)
    return JSONResponse({"ok": True})


@router.get("/api/export/csv")
@require_capability("module.orm.access")
async def api_export_csv(request: Request):
    """Export only operational events visible to the caller's business unit."""
    import csv
    import io
    from starlette.responses import Response
    from core.report_kit import identity
    from core.report_kit.identity import download_headers
    from core.timeutils import utcnow
    from database import get_db
    from modules.governance.entity_scope import entity_scope_sql
    scope, params = entity_scope_sql(("orm", "event"), request.state.user, "e")
    columns = ["title", "event_type", "severity", "status", "department", "financial_impact", "root_cause", "reporter_name",
               "created_at", "resolved_at"]
    db = get_db()
    try:
        rows = db.execute(
            "SELECT e.title, e.event_type, e.severity, e.status, e.department, e.financial_impact, e.root_cause, "
            "u.full_name AS reporter_name, e.created_at, e.resolved_at "
            f"FROM orm_events e LEFT JOIN users u ON u.id = e.reported_by WHERE {scope} ORDER BY e.created_at DESC, e.id DESC",
            params,
        ).fetchall()
    finally:
        db.close()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(columns)
    for r in rows:
        writer.writerow(identity.csv_row(["" if r[c] is None else r[c] for c in columns]))
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers=download_headers(identity.safe_filename("ThemisIQ_operations_risk_events", "csv", when=utcnow())))


# ── AI Controls Catalogue (PLAN-21) ───────────────────────────────────────────

@router.get("/api/ai-controls")
@require_capability("module.orm.access")
async def api_ai_controls_list(request: Request):
    p = request.query_params
    return JSONResponse(ds.list_ai_controls(
        pillar=p.get("pillar"),
        include_inactive=p.get("include_inactive") == "true",
        bu_scope=bu_scope_ids(request.state.user),
    ))


def _ai_control_or_404(request: Request, control_id: int) -> dict:
    control = ds.get_ai_control(control_id, bu_scope=bu_scope_ids(request.state.user))
    if control is None:
        raise HTTPException(404, "Control not found")
    return control


def _ai_control_edit_or_404(request: Request, control_id: int) -> dict:
    control = _ai_control_or_404(request, control_id)
    if control.get("business_unit_id") is None and bu_scope_ids(request.state.user) is not None:
        raise HTTPException(403, "Only a platform administrator can change a shared control")
    return control


def _check_catalogue_reference(request: Request, data: dict, assessment_id: int) -> None:
    """The writer and every reader of the assessment may open a linked control."""
    raw = data.get("catalogue_control_id")
    if raw in (None, ""):
        return
    try:
        control_id = int(raw) if not isinstance(raw, (bool, float)) else 0
    except (TypeError, ValueError):
        control_id = 0
    if control_id < 1:
        raise HTTPException(404, "Control not found")
    control = _ai_control_or_404(request, control_id)
    assessment = ds.get_aims_assessment(assessment_id)
    if assessment is None or (control.get("business_unit_id") is not None
                              and control["business_unit_id"] != assessment.get("business_unit_id")):
        raise HTTPException(404, "Control not found")
    data["catalogue_control_id"] = control_id


@router.post("/api/ai-controls")
@require_capability("orm.event.manage")
async def api_ai_control_create(request: Request):
    body = await _json_body(request)
    scope = bu_scope_ids(request.state.user)
    if "business_unit_id" not in body:
        body["business_unit_id"] = request.state.user.get("business_unit_id")
    _check_aims_unit(request, body)
    if scope is not None and body["business_unit_id"] is None:
        raise HTTPException(400, "Assign a business unit before creating a custom control")
    try:
        cid = ds.create_ai_control(body)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return JSONResponse({"id": cid}, status_code=201)


@router.get("/api/ai-controls/{control_id}")
@require_capability("module.orm.access")
async def api_ai_control_get(request: Request, control_id: int):
    return JSONResponse(_ai_control_or_404(request, control_id))


@router.put("/api/ai-controls/{control_id}")
@require_capability("orm.event.manage")
async def api_ai_control_update(request: Request, control_id: int):
    _ai_control_edit_or_404(request, control_id)
    body = await _json_body(request)
    try:
        ds.update_ai_control(control_id, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return JSONResponse({"ok": True})


@router.delete("/api/ai-controls/{control_id}")
@require_capability("orm.event.manage")
async def api_ai_control_delete(request: Request, control_id: int):
    _ai_control_edit_or_404(request, control_id)
    try:
        ds.delete_ai_control(control_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return JSONResponse({"ok": True})


# ── AIMS/ORAAT Assessments (PLAN-21) ──────────────────────────────────────────

# A risk and a control link have no business unit of their own: they follow their assessment. Every route below that takes an
# assessment, risk or link id, to read or to change it, first asks _aims_in_scope_or_404 (through the risk or link helper for
# those two) and answers 404, never 403, for one the caller may not open: the same answer as for an id that does not exist.

@router.get("/api/aims")
@require_capability("module.orm.access")
async def api_aims_list(request: Request):
    return JSONResponse(ds.list_aims_assessments(bu_scope=bu_scope_ids(request.state.user)))


def _check_aims_unit(request: Request, data: dict, assessment_id: "int | None" = None) -> None:
    """A body may only file an assessment under a business unit its writer may open (400 otherwise): the rule Sentinel applies to its
    records. A form sends the number as text. New assessments default to the author's unit; only super admins may create
    organization-wide records. Existing organization-wide records remain readable, but cannot be moved across a linked control."""
    if "business_unit_id" not in data:
        return
    scope = bu_scope_ids(request.state.user)      # None for an administrator, who is not confined to a unit
    unit = data["business_unit_id"]
    if unit in (None, ""):
        if scope is not None:
            current = ds.get_aims_assessment(assessment_id) if assessment_id is not None else None
            if current is None or current.get("business_unit_id") is not None:
                raise HTTPException(400, "Only a platform administrator can make an assessment organization wide")
        data["business_unit_id"] = None
        current = ds.get_aims_assessment(assessment_id) if assessment_id is not None else None
        if current is not None and current.get("business_unit_id") is not None and ds.aims_has_foreign_controls(assessment_id, None):
            raise HTTPException(409, "Reassign linked unit controls before moving this assessment")
        return
    try:
        number = None if isinstance(unit, (bool, float)) else int(unit)
    except (TypeError, ValueError):
        number = None
    if number is None or number <= 0:             # also keeps -1, the "no unit" marker bu_scope_ids uses, out of the table
        raise HTTPException(400, "Choose a business unit")
    if scope is not None and number not in scope:
        raise HTTPException(400, "Choose a business unit you belong to")
    from database import get_db
    db = get_db()
    try:
        known = db.execute("SELECT 1 FROM business_units WHERE id=%s AND is_active=1", (number,)).fetchone()
    finally:
        db.close()
    if not known:
        raise HTTPException(400, "Choose an active business unit")
    current = ds.get_aims_assessment(assessment_id) if assessment_id is not None else None
    if current is not None and current.get("business_unit_id") != number and ds.aims_has_foreign_controls(assessment_id, number):
        raise HTTPException(409, "Reassign linked unit controls before moving this assessment")
    data["business_unit_id"] = number


@router.post("/api/aims")
@require_capability("orm.event.manage")
async def api_aims_create(request: Request):
    body = await _json_body(request)
    if "business_unit_id" not in body:
        body["business_unit_id"] = request.state.user.get("business_unit_id")
    _check_aims_unit(request, body)
    body["created_by"] = _uid(request)
    aid = ds.create_aims_assessment(body)
    return JSONResponse({"id": aid}, status_code=201)


@router.get("/api/aims/{assessment_id}")
@require_capability("module.orm.access")
async def api_aims_get(request: Request, assessment_id: int):
    _aims_in_scope_or_404(request, assessment_id)
    a = ds.get_aims_assessment(assessment_id)
    if not a:
        raise HTTPException(404)
    return JSONResponse(a)


@router.put("/api/aims/{assessment_id}")
@require_capability("orm.event.manage")
async def api_aims_update(request: Request, assessment_id: int):
    _aims_in_scope_or_404(request, assessment_id)
    body = await _json_body(request)
    _check_aims_unit(request, body, assessment_id)
    ds.update_aims_assessment(assessment_id, body)
    return JSONResponse({"ok": True})


@router.delete("/api/aims/{assessment_id}")
@require_capability("orm.event.manage")
async def api_aims_delete(request: Request, assessment_id: int):
    _aims_in_scope_or_404(request, assessment_id)
    ds.delete_aims_assessment(assessment_id)
    return JSONResponse({"ok": True})


# ── AIMS Risks ─────────────────────────────────────────────────────────────────

def _aims_risk_in_scope_or_404(request: Request, risk_id: int) -> None:
    """A risk follows its assessment. One that is not there finds no assessment (None), so it answers exactly like one in another unit."""
    _aims_in_scope_or_404(request, ds.get_aims_risk_assessment_id(risk_id))


@router.get("/api/aims/{assessment_id}/risks")
@require_capability("module.orm.access")
async def api_aims_risks_list(request: Request, assessment_id: int):
    _aims_in_scope_or_404(request, assessment_id)
    return JSONResponse(ds.list_aims_risks(assessment_id))


@router.post("/api/aims/{assessment_id}/risks")
@require_capability("orm.event.manage")
async def api_aims_risk_create(request: Request, assessment_id: int):
    _aims_in_scope_or_404(request, assessment_id)
    body = await _json_body(request)
    _check_catalogue_reference(request, body, assessment_id)
    try:
        rid = ds.create_aims_risk(assessment_id, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return JSONResponse({"id": rid}, status_code=201)


@router.get("/api/aims/risks/{risk_id}")
@require_capability("module.orm.access")
async def api_aims_risk_get(request: Request, risk_id: int):
    _aims_risk_in_scope_or_404(request, risk_id)
    r = ds.get_aims_risk(risk_id)
    if not r:
        raise HTTPException(404)
    return JSONResponse(r)


@router.get("/api/aims/risks/{risk_id}/systems")
@require_capability("module.orm.access")
async def api_aims_risk_systems(request: Request, risk_id: int):
    """A risk can concern several AI uses without duplicating its treatment history."""
    _aims_risk_in_scope_or_404(request, risk_id)
    from database import get_db
    from modules.governance.entity_scope import entity_scope_sql
    db = get_db()
    try:
        scope, params = entity_scope_sql(("governance", "application"), request.state.user, "a")
        rows = db.execute(
            "SELECT a.id,a.name FROM aims_risk_applications ra JOIN applications a ON a.id=ra.application_id "
            f"WHERE ra.risk_id=%s AND {scope} ORDER BY a.name,a.id", [risk_id, *params]).fetchall()
        return JSONResponse([dict(row) for row in rows])
    finally:
        db.close()


@router.put("/api/aims/risks/{risk_id}/systems/{application_id}")
@require_capability("orm.event.manage")
async def api_aims_risk_system_link(request: Request, risk_id: int, application_id: int):
    _aims_risk_in_scope_or_404(request, risk_id)
    from database import get_db
    from core.timeutils import utcnow
    from modules.governance.entity_scope import describe_record
    db = get_db()
    try:
        if not describe_record(db, ("governance", "application"), application_id, request.state.user):
            raise HTTPException(404)
        db.execute("INSERT INTO aims_risk_applications (risk_id,application_id,linked_by,linked_at) "
                   "VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                   (risk_id, application_id, _uid(request), utcnow().isoformat()))
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    log_audit(request.state.user, "orm", "aims_risk_system_linked", entity_type="aims_risk", entity_id=risk_id)
    return JSONResponse({"ok": True})


@router.delete("/api/aims/risks/{risk_id}/systems/{application_id}")
@require_capability("orm.event.manage")
async def api_aims_risk_system_unlink(request: Request, risk_id: int, application_id: int):
    _aims_risk_in_scope_or_404(request, risk_id)
    from database import get_db
    from modules.governance.entity_scope import describe_record
    db = get_db()
    try:
        if not describe_record(db, ("governance", "application"), application_id, request.state.user):
            raise HTTPException(404)
        db.execute("DELETE FROM aims_risk_applications WHERE risk_id=%s AND application_id=%s",
                   (risk_id, application_id))
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    log_audit(request.state.user, "orm", "aims_risk_system_unlinked", entity_type="aims_risk", entity_id=risk_id)
    return JSONResponse({"ok": True})


@router.put("/api/aims/risks/{risk_id}")
@require_capability("orm.event.manage")
async def api_aims_risk_update(request: Request, risk_id: int):
    _aims_risk_in_scope_or_404(request, risk_id)
    body = await _json_body(request)
    if body.get("catalogue_control_id") in (None, ""):
        old_id = ds.get_aims_risk_catalogue_id(risk_id)
        if old_id and not ds.get_ai_control(old_id, bu_scope=bu_scope_ids(request.state.user)):
            body.pop("catalogue_control_id", None)
    _check_catalogue_reference(request, body, ds.get_aims_risk_assessment_id(risk_id))
    ds.update_aims_risk(risk_id, body)
    return JSONResponse({"ok": True})


@router.delete("/api/aims/risks/{risk_id}")
@require_capability("orm.event.manage")
async def api_aims_risk_delete(request: Request, risk_id: int):
    _aims_risk_in_scope_or_404(request, risk_id)
    ds.delete_aims_risk(risk_id)
    return JSONResponse({"ok": True})


# ── AIMS Risk <-> Control links ────────────────────────────────────────────────

def _aims_link_in_scope_or_404(request: Request, link_id: int) -> None:
    """A control link follows its risk, and so its assessment. One that is not there answers like one in another unit."""
    _aims_in_scope_or_404(request, ds.get_aims_link_assessment_id(link_id))


@router.post("/api/aims/risks/{risk_id}/controls")
@require_capability("orm.event.manage")
async def api_aims_risk_control_create(request: Request, risk_id: int):
    _aims_risk_in_scope_or_404(request, risk_id)
    body = await _json_body(request)
    _check_catalogue_reference(request, body, ds.get_aims_risk_assessment_id(risk_id))
    try:
        lid = ds.create_aims_risk_control(risk_id, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return JSONResponse({"id": lid}, status_code=201)


@router.put("/api/aims/controls/{link_id}")
@require_capability("orm.event.manage")
async def api_aims_risk_control_update(request: Request, link_id: int):
    _aims_link_in_scope_or_404(request, link_id)
    body = await _json_body(request)
    if body.get("catalogue_control_id") in (None, ""):
        old_id = ds.get_aims_link_catalogue_id(link_id)
        if old_id and not ds.get_ai_control(old_id, bu_scope=bu_scope_ids(request.state.user)):
            body.pop("catalogue_control_id", None)
    _check_catalogue_reference(request, body, ds.get_aims_link_assessment_id(link_id))
    try:
        ds.update_aims_risk_control(link_id, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return JSONResponse({"ok": True})


@router.delete("/api/aims/controls/{link_id}")
@require_capability("orm.event.manage")
async def api_aims_risk_control_delete(request: Request, link_id: int):
    _aims_link_in_scope_or_404(request, link_id)
    ds.delete_aims_risk_control(link_id)
    return JSONResponse({"ok": True})


# ── AIMS Aggregation ───────────────────────────────────────────────────────────

def _aims_in_scope_or_404(request: Request, assessment_id: int) -> None:
    """The assessment list is unit scoped; so is every read of one assessment's data. 404, never 403, for another unit's."""
    from database import get_db
    from modules.governance.entity_scope import entity_scope_sql
    scope, params = entity_scope_sql(("orm", "aims"), request.state.user, "a")
    db = get_db()
    try:
        found = db.execute(f"SELECT a.id FROM aims_assessments a WHERE a.id = %s AND {scope}", [assessment_id, *params]).fetchone()
    finally:
        db.close()
    if not found:
        raise HTTPException(404, "Assessment not found")


@router.get("/api/aims/{assessment_id}/aggregation")
@require_capability("module.orm.access")
async def api_aims_aggregation(request: Request, assessment_id: int):
    _aims_in_scope_or_404(request, assessment_id)
    return JSONResponse(ds.get_aims_aggregation(assessment_id))


@router.get("/api/aims/{assessment_id}/aggregation/csv")
@require_capability("module.orm.access")
async def api_aims_aggregation_csv(request: Request, assessment_id: int):
    import csv
    import io
    from starlette.responses import Response
    from core.report_kit import identity
    from core.report_kit.identity import download_headers
    _aims_in_scope_or_404(request, assessment_id)
    rows = ds.get_aims_aggregation(assessment_id)
    columns = ["ref", "risk_description", "impacted_pillar", "likelihood", "impact",
               "irr", "mean_factor", "residual_rating", "emv_inherent", "residual_emv",
               "risk_owner", "status", "total_treatment_cost"]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(columns)
    for r in rows:
        writer.writerow(identity.csv_row([r.get(c, "") for c in columns]))
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers=download_headers(f"ThemisIQ_aims_aggregation_{int(assessment_id)}.csv"))
