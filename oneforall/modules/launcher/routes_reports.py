"""
Launcher sub-router: Reporting engine: definitions, runs, report generation.

A run is frozen when it is generated (plans/2026-10-governance-rework/04 section 5). Generating one reads through the
viewer's own scope, stores the figures with who, when, which scope and which sources, hashes them, and never recomputes
them: opening a saved run decodes what was stored. The owner and a named recipient with the same current scope can open
the frozen run; a refusal is written to the audit log. Running a definition again makes a new run, linked to the
earlier one with a summary of what changed.
"""
import csv
import io
import json as json_lib
from datetime import date, timedelta

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response
from starlette.concurrency import run_in_threadpool

from core.best_effort import swallowed
from core.rbac import user_capabilities, user_modules
from core.report_kit import identity
from core.report_kit.identity import download_headers
from core.report_kit.render_html import render_html
from core.report_kit.render_pdf import render_pdf
from core.report_kit.render_xlsx import render_xlsx
from core.timeutils import utcnow
from database import insert_returning_id
from modules.governance.data_service import bu_scope_ids
from modules.governance.entity_scope import canonical_key, describe_record
from modules.launcher import report_builders as builders, report_documents as documents, report_snapshot as snap
from modules.launcher._route_helpers import (
    _JSONResp, require_auth, has_capability, log_audit,
    shell_ctx, shell_templates, get_db,
    _json_body,)
from modules.launcher.scoped_metrics import run_scope_key, table_scope

router = APIRouter()


REPORT_TYPES = {
    "framework_auditor_register": "Framework document and evidence register",
    "ai_systems_register": "AI systems register",
    "ai_risk_register": "AI risk register",
    "compliance_summary": "Compliance Summary",
    "risk_report": "Risk Report",
    "audit_status": "Audit Status",
    "privacy_overview": "Privacy Overview",
    "bcm_readiness": "BCM Readiness",
    "sla_performance": "SLA Performance",
    "executive_brief": "Executive Brief",
    "executive_summary": "Executive Summary",
    "bcm_coverage": "BCM: Analysis coverage",
    "bcm_plans": "BCM: Plan status",
    "bcm_incidents": "BCM: Incidents",
    "bcm_exercises": "BCM: Exercises",
    "bcm_summary": "BCM: Programme summary",
    **{key: preset["label"] for key, preset in builders.PRESETS.items()},
}

# The groups the page offers when somebody creates a report. A case report is made from a record, not from this list.
# Board reports come first: short, summary first and decision oriented. Every other group is operational (the working detail).
REPORT_GROUPS = [
    ("Auditor registers", ["framework_auditor_register", "ai_systems_register", "ai_risk_register"]),
    ("Board reports", ["executive_brief", "executive_summary", "preset_board"]),
    ("Standard reports", ["compliance_summary", "risk_report", "audit_status", "privacy_overview", "bcm_readiness",
                          "sla_performance"]),
    ("Business continuity", ["bcm_coverage", "bcm_plans", "bcm_incidents", "bcm_exercises", "bcm_summary"]),
    ("By audience", ["preset_specialist", "preset_management"]),
]
REPORT_TIERS = {key: documents.tier_of(key) for key in REPORT_TYPES}

QUICK_DESCRIPTION = "Quick report"
RETENTION_POLICY_KEY = "reports.retention_days"
# Product starting point, not a statement of a legal retention obligation.
DEFAULT_RETENTION_DAYS = 2555  # seven 365-day years
_AUTO = object()  # "find the earlier run yourself"
_NO_ACCESS = ("Your access has changed since this report was generated, so its saved output is hidden. "
              "Generate the report again to see what you may open now.")


def _report_result(db, user, report_type, parameters=None):
    """The figures of one report type, read only through the requesting user's scope."""
    if report_type not in REPORT_TYPES:
        raise ValueError("Unknown report type")
    return builders.build(db, user, report_type, parameters).result


# ── Building and freezing ───────────────────────────────────────────────────

def _now() -> str:
    return utcnow().strftime("%Y-%m-%d %H:%M:%S")


def _ip(request) -> str:
    client = getattr(request, "client", None)
    return client.host if client else ""


def _scope_of(db, user) -> dict:
    """Who the figures cover, in words and in identifiers."""
    units = bu_scope_ids(user)
    org_name = documents.org_name_of(db, user) or None
    label, ids = documents.scope_words(db, user)
    scope = {"org_id": user.get("org_id"), "org_name": org_name, "whole_organization": units is None,
             "business_unit_ids": ids, "organization_wide_only": units == [-1], "modules": sorted(user_modules(user)),
             "capabilities": sorted(user_capabilities(user)),
             "label": label}
    scope["fingerprint"] = snap.scope_fingerprint(scope)
    return scope


def _parameters(defn) -> dict:
    try:
        got = json_lib.loads(defn["parameters_json"] or "{}")
    except (TypeError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _envelope(db, user, definition_id, name, report_type, parameters, previous=None) -> dict:
    """Read the report and wrap it. `previous` is (run id, its envelope) when this is a run again."""
    built = builders.build(db, user, report_type, parameters)
    now = _now()
    scope = _scope_of(db, user)
    version = builders.definition_version(report_type)
    if report_type == "preset_case":
        name = f"{REPORT_TYPES[report_type]}: {(built.result.get('entity') or {}).get('title') or 'record'}"
    env = {
        "format": snap.FORMAT,
        "run": {"definition_id": definition_id, "definition_name": name, "report_type": report_type,
                "type_label": REPORT_TYPES[report_type], "tier": documents.tier_of(report_type),
                "definition_version": version, "generated_at": now,
                "generated_by": {"id": user["id"], "name": user.get("full_name") or user.get("username"),
                                 "username": user.get("username")}},
        "scope": scope,
        "period": {"basis": "as_of", "as_of": now,
                   "note": "Every figure is read at the moment the report is generated. There is no period filter."},
        "result": built.result, "sources": built.sources, "inputs": built.inputs,
        "limitations": list(built.limitations), "exclusions": built.exclusions, "complete": built.complete,
        "decision_status": snap.DECISION_STATUS, "narrative": None, "changes": None,
    }
    # Needs attention is an organization's view (it refuses an author with no organization, such as the platform
    # super admin): leave the section out rather than fail the whole report.
    if has_capability(user, "assurance.attention.view") and user.get("org_id"):
        from modules.launcher.routes_dashboard import _attention_summary
        env["assurance"] = _attention_summary(db, user)
        env["assurance"]["scope_note"] = (
            "Open issues in the author's accessible organization and business-unit scope at generation; "
            "not filtered to this report's subject or framework.")
        if env["assurance"]["state"] == "partial":
            env["limitations"].append(
                "Needs attention was only partly checked at generation. Its open count is a lower bound "
                "for the author's accessible scope, not a conclusion about this report's subject.")
        elif (env["assurance"]["open"] or 0) > 0:
            env["limitations"].append(
                f"{env['assurance']['open']} open Needs attention issues existed in the author's accessible "
                "scope at generation; they were not filtered to this report's subject.")
    else:
        env["assurance"] = {"state": "not_authorized", "open": None,
                            "note": "Needs attention was outside the report author's access."}
    if previous and previous[1] is not None:
        env["changes"] = snap.change_summary(previous[1], previous[0], built.result, scope, version)
    return env


def _store(db, user, definition_id, env, previous_id, request) -> int:
    text, digest = snap.encode(env)
    run_id = insert_returning_id(
        db,
        "INSERT INTO report_runs (definition_id, status, triggered_by, completed_at, result_json, snapshot_hash, "
        "previous_run_id) VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (definition_id, "completed", run_scope_key(user), env["run"]["generated_at"], text, digest, previous_id))
    generated = date.fromisoformat(env["run"]["generated_at"][:10])
    delete_after = (generated + timedelta(days=_retention_days(db))).isoformat()
    db.execute(
        "INSERT INTO report_run_retention (run_id,delete_after,set_by) VALUES (%s,%s,%s)",
        (run_id, delete_after, user["id"]),
    )
    db.commit()
    log_audit(user, "platform", "report_run", entity_type="report_run", entity_id=run_id,
              details=f"{env['run']['report_type']} v{env['run']['definition_version']} sha256={digest[:16]}",
              ip=_ip(request))
    return run_id


def _previous_for(db, user, definition_id):
    """The latest frozen run of this definition that this person may still open, as (id, envelope), else None."""
    row = db.execute(
        "SELECT id, result_json, snapshot_hash FROM report_runs WHERE definition_id = %s AND status = 'completed' "
        "AND snapshot_hash IS NOT NULL AND triggered_by = %s ORDER BY id DESC LIMIT 1",
        (definition_id, run_scope_key(user))).fetchone()
    if row and snap.intact(row["result_json"], row["snapshot_hash"]):
        return row["id"], json_lib.loads(row["result_json"])
    return None


def _failed(db, user, definition_id, reason) -> None:
    try:
        db.execute("INSERT INTO report_runs (definition_id, status, triggered_by, error) VALUES (%s,'failed',%s,%s)",
                   (definition_id, run_scope_key(user), reason[:200]))
        db.commit()
    except Exception:
        swallowed("recording a failed report run")


NOTE_KINDS = ("note", "dispute")


def _notes(db, run_id) -> list:
    rows = db.execute(
        "SELECT id, kind, figure, body, author_id, author_name, created_at FROM report_run_notes "
        "WHERE run_id = %s ORDER BY id", (run_id,)).fetchall()
    return [dict(r) for r in rows]


def _recipient(db, user_id):
    """Load current effective access, including current role and module grants."""
    from core.email_outbox import user_for_scope
    row = db.execute(
        "SELECT id,username,email,full_name,org_id,business_unit_id,is_super_admin,is_active "
        "FROM users WHERE id=%s", (user_id,),
    ).fetchone()
    return user_for_scope(db, row) if row and row["is_active"] else None


def _shareable(db, env, person, *, owner=False):
    """A share never widens the saved report's access, even when a grant remains in the table."""
    scope = env.get("scope") or {}
    if (not person or (person.get("is_super_admin") and not owner) or not person.get("org_id") or
            person["org_id"] != scope.get("org_id") or
            not set(scope.get("modules") or ()).issubset(set(user_modules(person))) or
            not set(scope.get("capabilities") or ()).issubset(set(user_capabilities(person))) or
            _scope_of(db, person)["fingerprint"] != scope.get("fingerprint")):
        return False
    inputs = env.get("inputs") or {}
    full_register = (env.get("run") or {}).get("report_type") in {
        "framework_auditor_register", "ai_systems_register", "ai_risk_register"}
    for source in env.get("sources") or []:
        if source.get("state") != "read":
            continue
        name = source.get("source")
        if name not in builders.SOURCES or (source.get("records") and name not in inputs):
            return False
    for table, captured in inputs.items():
        if table not in builders.SOURCES or captured.get("truncated"):
            return False
        ids = captured.get("ids") or []
        if any(type(i) is not int or i < 1 for i in ids) or (len(ids) > snap.RECORD_CAP and not full_register):
            return False
        if not ids:
            continue
        scope_sql, scope_params = table_scope(table, person)
        visible = 0
        for start in range(0, len(ids), 300):
            batch = ids[start:start + 300]
            marks = ",".join(["%s"] * len(batch))
            visible += db.execute(
                f"SELECT COUNT(*) FROM {table} WHERE id IN ({marks}) AND {scope_sql}",
                [*batch, *scope_params],
            ).fetchone()[0]
        if visible != len(set(ids)):
            return False
    return True


def _retention(db, run_id):
    row = db.execute("SELECT delete_after,hold_reason,purged_at FROM report_run_retention WHERE run_id=%s",
                     (run_id,)).fetchone()
    return dict(row) if row else {"delete_after": None, "hold_reason": None, "purged_at": None}


def _retention_days(db):
    row = db.execute("SELECT value FROM settings WHERE key=%s", (RETENTION_POLICY_KEY,)).fetchone()
    if row is None:
        return DEFAULT_RETENTION_DAYS
    try:
        days = int(row["value"])
    except (ValueError, TypeError):
        raise ValueError("The tenant report retention policy is invalid") from None
    if not 30 <= days <= 3650:
        raise ValueError("The tenant report retention policy is outside its allowed range")
    return days


def _signoffs(db, run_id):
    return [dict(r) for r in db.execute(
        "SELECT id,signer_id,decision,reason,snapshot_hash,narrative_reviewed,assurance_reviewed,last_note_id,signed_at "
        "FROM report_run_signoffs WHERE run_id=%s ORDER BY id", (run_id,),
    ).fetchall()]


def _owned_run(db, user, run_id, request):
    row, refusal = _open(db, user, run_id, request, "manage")
    if refusal:
        return None, refusal
    if snap.actor_id(row["triggered_by"]) != user["id"]:
        return None, _JSONResp({"error": "Not found"}, status_code=404)
    return row, None


def _present(row, with_records=False) -> dict:
    """What a person is given for one saved run. Never recomputed: legacy runs say that they are legacy."""
    out = {"id": row["id"], "run_id": row["id"], "definition_id": row["definition_id"], "status": row["status"],
           "progress_stage": row.get("progress_stage"),
           "started_at": row["started_at"], "completed_at": row["completed_at"], "error": row["error"],
           "report_name": row.get("report_name"), "report_type": row.get("report_type"),
           "description": row.get("description"), "previous_run_id": row.get("previous_run_id"),
           "frozen": False, "legacy": False, "result": None}
    text, digest = row.get("result_json"), row.get("snapshot_hash")
    if digest:
        if not snap.intact(text, digest):
            out["integrity_failed"] = True
            return out
        env = json_lib.loads(text)
        out["report_name"] = (env.get("run") or {}).get("definition_name") or out["report_name"]
        if not with_records:
            env["inputs"] = {k: {"count": len(v.get("ids") or []), "truncated": v.get("truncated", False)}
                             for k, v in (env.get("inputs") or {}).items()}
        out.update(frozen=True, hash=digest, result=env.get("result"), snapshot=env)
    else:
        out["legacy"] = row["status"] == "completed"
        if text:
            try:
                out["result"] = json_lib.loads(text)
            except ValueError:
                out["result"] = None
        out["legacy_note"] = (
            "This run was saved before reports were frozen. " +
            ("Its figures are shown as they were stored, without the scope or the sources they were read from."
             if out["result"] is not None else
             "Its output was not kept and it is not recomputed, because today's figures would carry the name of an "
             "older run. Run the report again."))
    return out


def _open(db, user, run_id, request, action):
    """The run row when this person may open it, else (None, response). A refusal is written to the audit log."""
    row = db.execute(
        "SELECT rr.*, rd.name AS report_name, rd.report_type, rd.description "
        "FROM report_runs rr LEFT JOIN report_definitions rd ON rr.definition_id = rd.id WHERE rr.id = %s",
        (run_id,)).fetchone()
    if not row:
        return None, _JSONResp({"error": "Not found"}, status_code=404)
    verdict = snap.decide(user, row["triggered_by"], run_scope_key(user))
    if verdict == snap.ALLOW:
        retention = _retention(db, run_id)
        if retention["purged_at"] or (action != "retention" and retention["delete_after"] and
                                      retention["delete_after"] <= _now() and not retention["hold_reason"]):
            return None, _JSONResp({"error": "This saved report has reached its retention date."}, status_code=410)
        if (snap.actor_id(row["triggered_by"]) == user["id"] and
                row["report_type"] in {"framework_auditor_register", "ai_systems_register", "ai_risk_register"} and
                row["snapshot_hash"] and snap.intact(row["result_json"], row["snapshot_hash"]) and
                not _shareable(db, json_lib.loads(row["result_json"]), user, owner=True)):
            log_audit(user, "platform", "report_run_denied", entity_type="report_run", entity_id=run_id,
                      details=f"{action}: source_access_changed", ip=_ip(request))
            return None, _JSONResp({"error": _NO_ACCESS, "reason": "access_changed"}, status_code=403)
        return dict(row), None
    if verdict == snap.NOT_FOUND and not user.get("is_super_admin"):
        grant = db.execute(
            "SELECT id FROM report_run_shares WHERE run_id=%s AND recipient_user_id=%s "
            "AND recipient_scope_key=%s AND revoked_at IS NULL AND expires_at>%s",
            (run_id, user["id"], run_scope_key(user), _now()),
        ).fetchone()
        if grant and row["snapshot_hash"] and snap.intact(row["result_json"], row["snapshot_hash"]):
            owner = _recipient(db, snap.actor_id(row["triggered_by"]))
            env = json_lib.loads(row["result_json"])
            if owner and run_scope_key(owner) == row["triggered_by"] and _shareable(db, env, user):
                retention = _retention(db, run_id)
                if not retention["purged_at"] and (not retention["delete_after"] or
                        retention["delete_after"] > _now() or retention["hold_reason"]):
                    return dict(row), None
    log_audit(user, "platform", "report_run_denied", entity_type="report_run", entity_id=run_id,
              details=f"{action}: {verdict}", ip=_ip(request))
    if verdict == snap.ACCESS_CHANGED:
        return None, _JSONResp({"error": _NO_ACCESS, "reason": "access_changed"}, status_code=403)
    return None, _JSONResp({"error": "Not found"}, status_code=404)


def _integrity_refusal(user, run_id, request):
    log_audit(user, "platform", "report_run_integrity_failed", entity_type="report_run", entity_id=run_id,
              ip=_ip(request))
    return _JSONResp({"error": "This saved report failed its integrity check and cannot be shown.",
                      "reason": "integrity"}, status_code=409)


def _execute(request, db, user, defn, previous=_AUTO):
    """Run one definition now. `previous` is (run id, its envelope or None), None for no earlier run, or left out to
    find the latest earlier run this person may still open. Returns the response."""
    report_type = defn["report_type"]
    if report_type not in REPORT_TYPES:
        return _JSONResp({"error": "Unknown report type"}, status_code=400)
    params = _parameters(defn)
    if previous is _AUTO:
        previous = _previous_for(db, user, defn["id"])
    try:
        env = _envelope(db, user, defn["id"], defn["name"], report_type, params, previous)
    except builders.RecordNotAvailable:
        return _JSONResp({"error": "Not found"}, status_code=404)
    except ValueError as exc:
        return _JSONResp({"error": str(exc)}, status_code=400)
    except Exception:
        builders.log.warning("Report %s could not be generated", report_type, exc_info=True)
        _failed(db, user, defn["id"], "The report could not be generated.")
        return _JSONResp({"error": "The report could not be generated. Nothing was saved as a result."}, status_code=500)
    run_id = _store(db, user, defn["id"], env, previous[0] if previous else None, request)
    row = db.execute(
        "SELECT rr.*, rd.name AS report_name, rd.report_type, rd.description FROM report_runs rr "
        "LEFT JOIN report_definitions rd ON rr.definition_id = rd.id WHERE rr.id = %s", (run_id,)).fetchone()
    return _JSONResp(_present(dict(row)))


def _queue_register(request, db, user, defn, previous_id=None):
    """Persist a bounded register job; a scheduler reads it in the requester's tenant and scope."""
    report_type = defn["report_type"]
    if report_type not in {"framework_auditor_register", "ai_systems_register", "ai_risk_register"}:
        return _JSONResp({"error": "Not a register"}, status_code=400)
    params, error = _checked_parameters(report_type, {"parameters": _parameters(defn)})
    if error:
        return _JSONResp({"error": error}, status_code=400)
    required = {"framework_auditor_register": "module.aria.access",
                "ai_systems_register": "ai_use.view", "ai_risk_register": "module.orm.access"}[report_type]
    if not has_capability(user, required):
        return _JSONResp({"error": "Not found"}, status_code=404)
    if report_type == "framework_auditor_register":
        scope, values = table_scope("frameworks", user)
        if not db.execute(f"SELECT 1 FROM frameworks WHERE id=%s AND {scope}",
                          [params["framework_id"], *values]).fetchone():
            return _JSONResp({"error": "Not found"}, status_code=404)
        if params.get("audit_id"):
            scope, values = table_scope("grid_audits", user)
            if not db.execute(f"SELECT 1 FROM grid_audits WHERE id=%s AND {scope}",
                              [params["audit_id"], *values]).fetchone():
                return _JSONResp({"error": "Not found"}, status_code=404)
    pending = db.execute(
        "SELECT COUNT(*) FROM report_runs WHERE triggered_by=%s AND status IN ('pending','running')",
        (run_scope_key(user),)).fetchone()[0]
    if pending >= 2:
        return _JSONResp({"error": "Two register jobs are already queued. Open Reports to follow them."},
                         status_code=429)
    tenant_pending = db.execute(
        "SELECT COUNT(*) FROM report_runs WHERE status IN ('pending','running')").fetchone()[0]
    if tenant_pending >= 100:
        return _JSONResp({"error": "The register queue is full. Try again after current jobs finish."},
                         status_code=429)
    run_id = insert_returning_id(db,
        "INSERT INTO report_runs (definition_id,status,progress_stage,triggered_by,previous_run_id) "
        "VALUES (%s,'pending','queued',%s,%s)",
        (defn["id"], run_scope_key(user), previous_id))
    db.commit()
    log_audit(user, "platform", "report_run_queued", entity_type="report_run", entity_id=run_id,
              details=report_type, ip=_ip(request))
    return _JSONResp({"run_id": run_id, "status": "pending", "progress_stage": "queued"}, status_code=202)


def _quick_definition(db, user, report_type, parameters=None, name=None) -> dict:
    """The person's own standing definition for a quick report of this type, made once and reused, so that each run
    is linked to the one before it."""
    params = json_lib.dumps(parameters or {}, sort_keys=True)
    row = db.execute(
        "SELECT * FROM report_definitions WHERE created_by = %s AND report_type = %s AND description = %s "
        "AND is_active = 1 AND COALESCE(parameters_json, '{}') = %s ORDER BY id LIMIT 1",
        (user["id"], report_type, QUICK_DESCRIPTION, params)).fetchone()
    if row:
        return dict(row)
    did = insert_returning_id(
        db, "INSERT INTO report_definitions (name, description, report_type, modules, parameters_json, schedule, created_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        ((name or REPORT_TYPES[report_type])[:200], QUICK_DESCRIPTION, report_type, "", params, "", user["id"]))
    db.commit()
    return dict(db.execute("SELECT * FROM report_definitions WHERE id = %s", (did,)).fetchone())


# ── Pages and definitions ───────────────────────────────────────────────────

@router.get("/api/reports/retention-policy")
@require_auth
async def api_report_retention_policy_get(request: Request):
    """The tenant's starting period for new saved runs; existing runs keep their dates."""
    user = request.state.user
    if not has_capability(user, "platform.report.retention.manage"):
        return _JSONResp({"error": "Forbidden"}, status_code=403)
    db = get_db()
    try:
        days = _retention_days(db)
        configured = db.execute("SELECT 1 FROM settings WHERE key=%s", (RETENTION_POLICY_KEY,)).fetchone() is not None
    finally:
        db.close()
    return _JSONResp({"days": days, "default": not configured,
                      "applies_to": "new_runs_only", "legal_status": "tenant policy, not a legal determination"})


@router.post("/api/reports/retention-policy")
@require_auth
async def api_report_retention_policy_save(request: Request):
    user = request.state.user
    if not has_capability(user, "platform.report.retention.manage"):
        return _JSONResp({"error": "Forbidden"}, status_code=403)
    data = await _json_body(request)
    days = data.get("days")
    reason = str(data.get("reason") or "").strip()
    if type(days) is not int or not 30 <= days <= 3650 or not 10 <= len(reason) <= 500:
        return _JSONResp({"error": "Choose 30 to 3650 days and record a reason of 10 to 500 characters"},
                         status_code=400)
    db = get_db()
    try:
        db.execute("INSERT INTO settings (key,value) VALUES (%s,%s) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP",
                   (RETENTION_POLICY_KEY, str(days)))
        db.commit()
    finally:
        db.close()
    log_audit(user, "platform", "report_retention_policy", details=f"days={days}; reason={reason}", ip=_ip(request))
    return _JSONResp({"days": days, "applies_to": "new_runs_only"})


@router.get("/api/registers/source-retention-policy")
@require_auth
async def api_source_workbook_retention_policy_get(request: Request):
    """How long newly confirmed register source workbooks are kept. None means kept until the tenant chooses."""
    from modules.aria import register_source_retention as source_retention
    if not has_capability(request.state.user, source_retention.MANAGE_CAPABILITY):
        return _JSONResp({"error": "Forbidden"}, status_code=403)
    db = get_db()
    try:
        days = source_retention.policy_days(db)
    finally:
        db.close()
    return _JSONResp({"days": days, "applies_to": "newly_confirmed_workbooks",
                      "legal_status": "tenant policy, not a legal determination"})


@router.post("/api/registers/source-retention-policy")
@require_auth
async def api_source_workbook_retention_policy_save(request: Request):
    from modules.aria import register_source_retention as source_retention
    user = request.state.user
    if not has_capability(user, source_retention.MANAGE_CAPABILITY):
        return _JSONResp({"error": "Forbidden"}, status_code=403)
    data = await _json_body(request)
    if not isinstance(data, dict):
        return _JSONResp({"error": "Send the policy as an object."}, status_code=400)
    days = data.get("days")
    reason = data.get("reason")
    reason = reason.strip() if isinstance(reason, str) else ""
    if days is not None and (type(days) is not int or not source_retention.MIN_DAYS <= days <= source_retention.MAX_DAYS):
        return _JSONResp({"error": "Choose 30 to 3650 days, or no period to keep workbooks until you choose one."},
                         status_code=400)
    if not 10 <= len(reason) <= 500:
        return _JSONResp({"error": "Record a reason of 10 to 500 characters."}, status_code=400)
    db = get_db()
    try:
        source_retention.save_policy(db, days)
        db.commit()
    finally:
        db.close()
    log_audit(user, "platform", "source_workbook_retention_policy", details=f"days={days}; reason={reason}",
              ip=_ip(request))
    return _JSONResp({"days": days, "applies_to": "newly_confirmed_workbooks"})

@router.get("/reports", response_class=HTMLResponse)
@require_auth
async def reports_page(request: Request):
    """Reporting engine page."""
    ctx = shell_ctx(request, active_module="platform", active_section="reports")
    ctx["report_types"] = REPORT_TYPES
    ctx["report_tiers"] = REPORT_TIERS
    ctx["report_groups"] = [(title, [(k, REPORT_TYPES[k]) for k in keys]) for title, keys in REPORT_GROUPS]
    ctx["can_manage_report_retention"] = has_capability(request.state.user, "platform.report.retention.manage")
    return shell_templates.TemplateResponse(request, "reports.html", ctx)


@router.get("/api/reports/definitions")
@require_auth
async def api_report_definitions(request: Request):
    """List report definitions."""
    user = request.state.user
    where = "" if user.get("is_super_admin") else "WHERE rd.created_by = %s"
    params = () if user.get("is_super_admin") else (user["id"],)
    db = get_db()
    try:
        rows = db.execute(
            "SELECT rd.*, u.full_name as creator_name "
            "FROM report_definitions rd LEFT JOIN users u ON rd.created_by = u.id "
            f"{where} ORDER BY rd.created_at DESC", params
        ).fetchall()
    finally:
        db.close()
    return _JSONResp([dict(r) for r in rows])


def _checked_parameters(report_type, data):
    """(parameters dict, error text). A case report must name a record it can be made from."""
    parameters = data.get("parameters", {})
    if not isinstance(parameters, dict):
        return None, "Parameters must be an object"
    if report_type == "framework_auditor_register":
        framework_id = parameters.get("framework_id")
        audit_id = parameters.get("audit_id")
        if (type(framework_id) is not int or framework_id < 1 or
                set(parameters) not in ({"framework_id"}, {"framework_id", "audit_id"}) or
                ("audit_id" in parameters and (type(audit_id) is not int or audit_id < 1))):
            return None, "Select one framework ID"
    elif report_type in {"ai_systems_register", "ai_risk_register"}:
        if parameters:
            return None, "This register does not accept parameters"
    if report_type == "preset_case":
        subject = builders.valid_subject(parameters)
        if subject is None:
            return None, "A case report needs a record: parameters.subject with module, entity_type and entity_id"
        parameters = {"subject": subject}
    return parameters, None


@router.post("/api/reports/definitions", status_code=201)
@require_auth
async def api_report_definition_create(request: Request):
    """Create a report definition."""
    data = await _json_body(request)
    report_type = data.get("report_type", "compliance_summary")
    if report_type not in REPORT_TYPES:
        return _JSONResp({"error": "Unknown report type"}, status_code=400)
    parameters, problem = _checked_parameters(report_type, data)
    if problem:
        return _JSONResp({"error": problem}, status_code=400)
    db = get_db()
    try:
        rid = insert_returning_id(
            db,
            "INSERT INTO report_definitions (name, description, report_type, modules, parameters_json, schedule, created_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (
                data.get("name", ""),
                data.get("description", ""),
                report_type,
                data.get("modules", ""),
                json_lib.dumps(parameters),
                data.get("schedule", ""),
                request.state.user["id"],
            )
        )
        db.commit()
    finally:
        db.close()
    log_audit(request.state.user, "platform", "report_create", details=f"Created report: {data.get('name')}")
    return _JSONResp({"id": rid}, status_code=201)


@router.put("/api/reports/definitions/{rid}")
@require_auth
async def api_report_definition_update(request: Request, rid: int):
    """Update a report definition."""
    data = await _json_body(request)
    if "report_type" in data and data["report_type"] not in REPORT_TYPES:
        return _JSONResp({"error": "Unknown report type"}, status_code=400)
    if data.get("report_type") == "preset_case":
        _, problem = _checked_parameters("preset_case", data)
        if problem:
            return _JSONResp({"error": problem}, status_code=400)
    if "parameters" in data and not isinstance(data["parameters"], dict):
        return _JSONResp({"error": "Parameters must be an object"}, status_code=400)
    user = request.state.user
    db = get_db()
    try:
        owner = db.execute("SELECT created_by FROM report_definitions WHERE id = %s", (rid,)).fetchone()
        if not owner or (not user.get("is_super_admin") and owner["created_by"] != user["id"]):
            return _JSONResp({"error": "Not found"}, status_code=404)
        fields, params = [], []
        for key in ("name", "description", "report_type", "modules", "schedule", "is_active"):
            if key in data:
                fields.append(f"{key} = %s")
                params.append(data[key])
        if "parameters" in data:
            fields.append("parameters_json = %s")
            params.append(json_lib.dumps(data["parameters"]))
        if fields:
            params.append(rid)
            db.execute(f"UPDATE report_definitions SET {', '.join(fields)} WHERE id = %s", params)
            db.commit()
    finally:
        db.close()
    return _JSONResp({"success": True})


@router.delete("/api/reports/definitions/{rid}")
@require_auth
async def api_report_definition_delete(request: Request, rid: int):
    """Disable a report definition."""
    user = request.state.user
    if not has_capability(user, "platform.manage_users"):
        return _JSONResp({"error": "Forbidden"}, status_code=403)
    db = get_db()
    try:
        owner = db.execute("SELECT created_by FROM report_definitions WHERE id = %s", (rid,)).fetchone()
        if not owner or (not user.get("is_super_admin") and owner["created_by"] != user["id"]):
            return _JSONResp({"error": "Not found"}, status_code=404)
        db.execute("UPDATE report_definitions SET is_active = 0 WHERE id = %s", (rid,))
        db.commit()
    finally:
        db.close()
    return _JSONResp({"success": True})


# ── Runs ────────────────────────────────────────────────────────────────────

@router.get("/api/reports/register-preview")
@require_auth
async def api_register_preview(request: Request):
    """Show scoped coverage before saving a frozen auditor register."""
    kind = request.query_params.get("report_type")
    if kind not in {"framework_auditor_register", "ai_systems_register", "ai_risk_register"}:
        return _JSONResp({"error": "Choose a register type"}, status_code=400)
    params = {}
    if kind == "framework_auditor_register":
        try:
            fid = int(request.query_params.get("framework_id", ""))
        except ValueError:
            return _JSONResp({"error": "Choose a framework"}, status_code=400)
        params = {"framework_id": fid}
        if request.query_params.get("audit_id"):
            try:
                params["audit_id"] = int(request.query_params["audit_id"])
            except ValueError:
                return _JSONResp({"error": "Choose an audit"}, status_code=400)
    elif request.query_params.get("framework_id"):
        return _JSONResp({"error": "This register does not select a framework"}, status_code=400)
    db = get_db()
    try:
        try:
            built = builders.build(db, request.state.user, kind, params)
        except builders.RecordNotAvailable:
            return _JSONResp({"error": "Not found"}, status_code=404)
        result = built.result
        return _JSONResp({"report_type": kind, "as_of": result["as_of"],
                          "framework": result.get("framework"), "counts": result["counts"],
                          "audit": result.get("audit"),
                          "gaps": result["sections"].get("gaps", [])[:20],
                          "total_gaps": len(result["sections"].get("gaps", [])),
                          "complete": built.complete},
                         headers={"Cache-Control": "private, no-store"})
    finally:
        db.close()

@router.post("/api/reports/quick-run")
@require_auth
async def api_report_quick_run(request: Request):
    """Generate a report of one type now, under the person's standing definition for it. The one call every
    "Generate report" button makes, so that none of them reports success before there is a saved run."""
    data = await _json_body(request)
    report_type = data.get("report_type")
    if report_type not in REPORT_TYPES:
        return _JSONResp({"error": "Unknown report type"}, status_code=400)
    parameters, name = None, None
    if report_type == "preset_case":
        subject = builders.valid_subject({"subject": data.get("subject")})
        if subject is None:
            return _JSONResp({"error": "A case report needs a record"}, status_code=400)
        parameters = {"subject": subject}
    elif report_type == "framework_auditor_register":
        selection = {"framework_id": data.get("framework_id")}
        if "audit_id" in data:
            selection["audit_id"] = data["audit_id"]
        parameters, error = _checked_parameters(report_type, {"parameters": selection})
        if error:
            return _JSONResp({"error": error}, status_code=400)
    user = request.state.user
    db = get_db()
    try:
        if report_type == "preset_case":
            shown = describe_record(db, canonical_key(subject["module"], subject["entity_type"]), subject["entity_id"], user)
            if shown is None:
                return _JSONResp({"error": "Not found"}, status_code=404)
            name = f"{REPORT_TYPES[report_type]}: {shown['title']}"
        defn = _quick_definition(db, user, report_type, parameters, name)
        if report_type in {"framework_auditor_register", "ai_systems_register", "ai_risk_register"}:
            return _queue_register(request, db, user, defn)
        return _execute(request, db, user, defn)
    finally:
        db.close()


@router.post("/api/reports/{rid}/run")
@require_auth
async def api_report_run(request: Request, rid: int):
    """Generate a report (run it now)."""
    user = request.state.user
    db = get_db()
    try:
        defn = db.execute("SELECT * FROM report_definitions WHERE id = %s", (rid,)).fetchone()
        if (not defn or not defn["is_active"] or
                (not user.get("is_super_admin") and defn["created_by"] != user["id"])):
            return _JSONResp({"error": "Report not found"}, status_code=404)
        if defn["report_type"] in {"framework_auditor_register", "ai_systems_register", "ai_risk_register"}:
            return _queue_register(request, db, user, dict(defn))
        return _execute(request, db, user, dict(defn))
    finally:
        db.close()


@router.get("/api/reports/runs")
@require_auth
async def api_report_runs(request: Request):
    """List the runs this person may open. The figures are not in the list."""
    user = request.state.user
    db = get_db()
    try:
        def_id = request.query_params.get("definition_id", "")
        where = ["1=1"]
        params = []
        if not user.get("is_super_admin"):
            where.append("((rd.created_by=%s AND rr.triggered_by=%s) OR EXISTS ("
                         "SELECT 1 FROM report_run_shares s WHERE s.run_id=rr.id "
                         "AND s.recipient_user_id=%s AND s.recipient_scope_key=%s "
                         "AND s.revoked_at IS NULL AND s.expires_at>%s))")
            params.extend([user["id"], run_scope_key(user), user["id"], run_scope_key(user), _now()])
        if def_id:
            if not def_id.isdecimal():
                return _JSONResp({"error": "Invalid definition id"}, status_code=400)
            where.append("rr.definition_id = %s")
            params.append(int(def_id))
        rows = db.execute(
            "SELECT rr.id, rr.definition_id, rr.status, rr.started_at, rr.completed_at, rr.error, rr.previous_run_id, "
            "rr.snapshot_hash, rr.triggered_by, rd.name as report_name, rd.report_type "
            "FROM report_runs rr "
            "LEFT JOIN report_definitions rd ON rr.definition_id = rd.id "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY rr.started_at DESC, rr.id DESC LIMIT 50",
            params
        ).fetchall()
        out = []
        for r in rows:
            _, refusal = _open(db, user, r["id"], request, "list")
            if refusal:
                continue
            item = dict(r)
            item["shared"] = snap.actor_id(item.pop("triggered_by")) != user["id"]
            item["frozen"] = bool(item.pop("snapshot_hash"))
            out.append(item)
    finally:
        db.close()
    return _JSONResp(out)


@router.get("/api/reports/runs/{run_id}")
@require_auth
async def api_report_run_get(request: Request, run_id: int):
    """One saved run, as it was generated. Never recomputed."""
    user = request.state.user
    db = get_db()
    try:
        row, refusal = _open(db, user, run_id, request, "open")
        if refusal:
            return refusal
    finally:
        db.close()
    shown = _present(row, with_records=request.query_params.get("records") == "1")
    if shown.get("integrity_failed"):
        return _integrity_refusal(user, run_id, request)
    db = get_db()
    try:
        shown["notes"] = _notes(db, run_id)
        shown["signoffs"] = _signoffs(db, run_id)
        shown["signoff_state"] = shown["signoffs"][-1]["decision"] if shown["signoffs"] else "not_reviewed"
        if shown["signoffs"] and any(n["kind"] == "dispute" and
                                     n["id"] > shown["signoffs"][-1]["last_note_id"] for n in shown["notes"]):
            shown["signoff_state"] = "challenged"
        shown["retention"] = _retention(db, run_id)
        shown["shared"] = snap.actor_id(row["triggered_by"]) != user["id"]
        if not shown["shared"]:
            shown["shares"] = [dict(s) for s in db.execute(
                "SELECT s.recipient_user_id,u.full_name,u.email,s.expires_at,s.revoked_at "
                "FROM report_run_shares s JOIN users u ON u.id=s.recipient_user_id "
                "WHERE s.run_id=%s ORDER BY s.id", (run_id,),
            ).fetchall()]
    finally:
        db.close()
    if shown.get("frozen"):
        shown["figures"] = sorted(snap.flatten(shown.get("result")))
        check = documents.narrative_check(shown.get("snapshot") or {})
        if check is not None:
            shown["narrative_check"] = check.sentence()
    shown["can_share"] = shown.get("frozen") and not shown["shared"]
    shown["can_signoff"] = (shown.get("frozen") and shown["shared"] and
                            has_capability(user, "platform.report.signoff"))
    shown["can_manage_retention"] = has_capability(user, "platform.report.retention.manage")
    return _JSONResp(shown)


@router.post("/api/reports/runs/{run_id}/shares", status_code=201)
@require_auth
async def api_report_share(request: Request, run_id: int):
    """Give a named colleague a time-limited copy of the same frozen run, with access rechecked on every open."""
    data = await _json_body(request)
    email = str(data.get("recipient_email") or "").strip().lower()
    days = data.get("expires_days", 30)
    from core.email import valid_address
    if not valid_address(email) or type(days) is not int or not 1 <= days <= 90:
        return _JSONResp({"error": "Choose a recipient and an expiry from 1 to 90 days"}, status_code=400)
    user = request.state.user
    db = get_db()
    try:
        row, refusal = _owned_run(db, user, run_id, request)
        if refusal:
            return refusal
        if not row["snapshot_hash"] or not snap.intact(row["result_json"], row["snapshot_hash"]):
            return _JSONResp({"error": "Only an intact frozen report can be shared"}, status_code=409)
        recipient_row = db.execute(
            "SELECT id FROM users WHERE LOWER(email)=LOWER(%s) AND org_id=%s AND is_active=1 "
            "AND COALESCE(is_super_admin,0)=0", (email, user.get("org_id")),
        ).fetchone()
        recipient_id = recipient_row["id"] if recipient_row else None
        recipient = _recipient(db, recipient_id)
        if recipient_id == user["id"] or not _shareable(db, json_lib.loads(row["result_json"]), recipient):
            return _JSONResp({"error": "Recipient cannot open every source in this saved scope"}, status_code=400)
        expires = (utcnow() + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        db.execute(
            "INSERT INTO report_run_shares (run_id,recipient_user_id,recipient_scope_key,shared_by,expires_at) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT(run_id,recipient_user_id) DO UPDATE SET "
            "recipient_scope_key=excluded.recipient_scope_key,shared_by=excluded.shared_by,"
            "shared_at=CURRENT_TIMESTAMP,expires_at=excluded.expires_at,revoked_at=NULL",
            (run_id, recipient_id, run_scope_key(recipient), user["id"], expires),
        )
        db.commit()
    finally:
        db.close()
    log_audit(user, "platform", "report_run_share", entity_type="report_run", entity_id=run_id,
              details=f"recipient_user_id={recipient_id}; expires_at={expires}", ip=_ip(request))
    return _JSONResp({"recipient_user_id": recipient_id, "expires_at": expires}, status_code=201)


@router.delete("/api/reports/runs/{run_id}/shares/{recipient_id}")
@require_auth
async def api_report_share_revoke(request: Request, run_id: int, recipient_id: int):
    user = request.state.user
    db = get_db()
    try:
        _, refusal = _owned_run(db, user, run_id, request)
        if refusal:
            return refusal
        changed = db.execute(
            "UPDATE report_run_shares SET revoked_at=CURRENT_TIMESTAMP "
            "WHERE run_id=%s AND recipient_user_id=%s AND revoked_at IS NULL",
            (run_id, recipient_id),
        ).rowcount
        if changed != 1:
            return _JSONResp({"error": "Share not found"}, status_code=404)
        db.commit()
    finally:
        db.close()
    log_audit(user, "platform", "report_run_share_revoke", entity_type="report_run", entity_id=run_id,
              details=f"recipient_user_id={recipient_id}", ip=_ip(request))
    return _JSONResp({"revoked": True})


@router.post("/api/reports/runs/{run_id}/signoff", status_code=201)
@require_auth
async def api_report_signoff(request: Request, run_id: int):
    user = request.state.user
    if not has_capability(user, "platform.report.signoff"):
        return _JSONResp({"error": "Forbidden"}, status_code=403)
    data = await _json_body(request)
    decision = data.get("decision")
    reason = str(data.get("reason") or "").strip()
    narrative_reviewed = data.get("narrative_reviewed") is True
    assurance_reviewed = data.get("assurance_reviewed") is True
    if decision not in ("approved", "rejected") or not 10 <= len(reason) <= 2000:
        return _JSONResp({"error": "Choose approve or reject and record a reason of 10 to 2000 characters"},
                         status_code=400)
    db = get_db()
    try:
        row, refusal = _open(db, user, run_id, request, "signoff")
        if refusal:
            return refusal
        if snap.actor_id(row["triggered_by"]) == user["id"]:
            return _JSONResp({"error": "The author cannot sign their own report"}, status_code=403)
        if row["status"] != "completed" or not snap.intact(row["result_json"], row["snapshot_hash"]):
            return _JSONResp({"error": "Only an intact completed report can be signed"}, status_code=409)
        env = json_lib.loads(row["result_json"])
        if decision == "approved" and env.get("narrative") and not narrative_reviewed:
            return _JSONResp({"error": "Review the draft AI narrative explicitly before approving"}, status_code=400)
        assurance = env.get("assurance") or {}
        if decision == "approved" and assurance.get("state") not in ("measured", "partial"):
            return _JSONResp({"error": "This report has no measured Needs attention review; generate it with an authorized specialist before approval"}, status_code=400)
        if (decision == "approved" and
                (assurance.get("state") == "partial" or (assurance.get("open") or 0) > 0) and
                not assurance_reviewed):
            return _JSONResp({"error": "Review the frozen Needs attention state before approving"}, status_code=400)
        last_note_id = db.execute("SELECT COALESCE(MAX(id),0) FROM report_run_notes WHERE run_id=%s",
                                  (run_id,)).fetchone()[0]
        signoff_id = insert_returning_id(
            db, "INSERT INTO report_run_signoffs "
                "(run_id,signer_id,decision,reason,snapshot_hash,narrative_reviewed,assurance_reviewed,last_note_id) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (run_id, user["id"], decision, reason, row["snapshot_hash"], int(narrative_reviewed),
             int(assurance_reviewed), last_note_id),
        )
        db.commit()
    finally:
        db.close()
    log_audit(user, "platform", "report_run_signoff", entity_type="report_run", entity_id=run_id,
              details=f"decision={decision}; signoff_id={signoff_id}", ip=_ip(request))
    return _JSONResp({"id": signoff_id, "decision": decision}, status_code=201)


@router.post("/api/reports/runs/{run_id}/retention")
@require_auth
async def api_report_retention(request: Request, run_id: int):
    """A tenant administrator explicitly sets a per-run deletion date or a documented hold."""
    user = request.state.user
    if not has_capability(user, "platform.report.retention.manage"):
        return _JSONResp({"error": "Forbidden"}, status_code=403)
    data = await _json_body(request)
    raw = str(data.get("delete_after") or "").strip()
    hold = str(data.get("hold_reason") or "").strip()
    reason = str(data.get("reason") or "").strip()
    try:
        day = date.fromisoformat(raw) if raw else None
    except ValueError:
        return _JSONResp({"error": "Use an ISO deletion date"}, status_code=400)
    if (day and not 30 <= (day - utcnow().date()).days <= 3650) or len(hold) > 500 or not 10 <= len(reason) <= 500:
        return _JSONResp({"error": "Choose a date 30 to 3650 days away and record why"}, status_code=400)
    db = get_db()
    try:
        row, refusal = _open(db, user, run_id, request, "retention")
        if refusal:
            return refusal
        from config import settings
        locked = db.execute(
            "SELECT purged_at FROM report_run_retention WHERE run_id=%s" +
            (" FOR UPDATE" if settings.is_postgres() else ""), (run_id,),
        ).fetchone()
        current = db.execute("SELECT status FROM report_runs WHERE id=%s", (run_id,)).fetchone()
        if (locked and locked["purged_at"]) or not current or current["status"] == "purged":
            return _JSONResp({"error": "This report has already been purged"}, status_code=409)
        if row["file_path"]:
            return _JSONResp({"error": "This run has an external file that needs a separate retention process"},
                             status_code=409)
        db.execute(
            "INSERT INTO report_run_retention (run_id,delete_after,hold_reason,set_by) VALUES (%s,%s,%s,%s) "
            "ON CONFLICT(run_id) DO UPDATE SET delete_after=excluded.delete_after,"
            "hold_reason=excluded.hold_reason,set_by=excluded.set_by,set_at=CURRENT_TIMESTAMP",
            (run_id, day.isoformat() if day else None, hold or None, user["id"]),
        )
        db.commit()
    finally:
        db.close()
    log_audit(user, "platform", "report_run_retention", entity_type="report_run", entity_id=run_id,
              details=f"delete_after={day}; hold={'yes' if hold else 'no'}; reason={reason}", ip=_ip(request))
    return _JSONResp({"delete_after": day.isoformat() if day else None, "hold": bool(hold)})


@router.post("/api/reports/runs/{run_id}/notes", status_code=201)
@require_auth
async def api_report_run_note(request: Request, run_id: int):
    """Record a note, or a dispute of one figure, against a saved run. The run itself is never changed: the figure
    stays as it was generated, and the note sits beside it with who wrote it and when."""
    data = await _json_body(request)
    kind = data.get("kind", "note")
    body = str(data.get("body") or "").strip()
    figure = str(data.get("figure") or "").strip() or None
    if kind not in NOTE_KINDS:
        return _JSONResp({"error": "Choose note or dispute"}, status_code=400)
    if not body or len(body) > 1000:
        return _JSONResp({"error": "Write what you want to record, in up to 1000 characters"}, status_code=400)
    user = request.state.user
    db = get_db()
    try:
        row, refusal = _open(db, user, run_id, request, "note")
        if refusal:
            return refusal
        if not row.get("snapshot_hash"):
            return _JSONResp({"error": "This run was saved before reports were frozen, so there is no figure to dispute. "
                                       "Run the report again."}, status_code=409)
        if figure is not None:
            known = snap.flatten((json_lib.loads(row["result_json"]) or {}).get("result"))
            if figure not in known:
                return _JSONResp({"error": "That figure is not in this run"}, status_code=400)
        note_id = insert_returning_id(
            db,
            "INSERT INTO report_run_notes (run_id, kind, figure, body, author_id, author_name) VALUES (%s,%s,%s,%s,%s,%s)",
            (run_id, kind, figure, body, user["id"], user.get("full_name") or user.get("username")))
        db.commit()
    finally:
        db.close()
    log_audit(user, "platform", f"report_run_{kind}", entity_type="report_run", entity_id=run_id,
              details=f"figure={figure or '-'}", ip=_ip(request))
    return _JSONResp({"id": note_id, "run_id": run_id, "kind": kind, "figure": figure}, status_code=201)


def _frozen_run(request, user, run_id, action):
    """(row, envelope, None) for a saved run this person may open and that is intact, else (None, None, the refusal)."""
    db = get_db()
    try:
        row, refusal = _open(db, user, run_id, request, action)
    finally:
        db.close()
    if refusal:
        return None, None, refusal
    if not row.get("snapshot_hash"):
        return None, None, _JSONResp({"error": "This run was saved before reports were frozen and has no complete output to export. "
                                               "Run the report again."}, status_code=409)
    if not snap.intact(row.get("result_json"), row.get("snapshot_hash")):
        return None, None, _integrity_refusal(user, run_id, request)
    return row, json_lib.loads(row["result_json"]), None


@router.get("/api/reports/runs/{run_id}/export")
@require_auth
async def api_report_run_export(request: Request, run_id: int):
    """The frozen figures of one run as a CSV file, with the scope, sources and limitations above them."""
    user = request.state.user
    row, _env, refusal = _frozen_run(request, user, run_id, "export")
    if refusal:
        return refusal
    buffer = io.StringIO()
    db = get_db()
    try:
        reviews = _signoffs(db, run_id)
        signer = db.execute("SELECT full_name, username FROM users WHERE id=%s", (reviews[-1]["signer_id"],)).fetchone() if reviews else None
    finally:
        db.close()
    rows = snap.csv_rows(json_lib.loads(row["result_json"]))
    if reviews:
        latest = reviews[-1]
        reviewer = (signer["full_name"] or signer["username"]) if signer else f"user {latest['signer_id']}"
        rows[8:8] = [["Latest independent review", latest["decision"], latest["signed_at"]],
                     ["Reviewer", snap._cell(reviewer), snap._cell(latest["reason"])],
                     ["Draft AI narrative reviewed", "yes" if latest["narrative_reviewed"] else "no", ""]]
        rows.insert(11, ["Needs attention snapshot reviewed", "yes" if latest["assurance_reviewed"] else "no", ""])
    csv.writer(buffer).writerows(rows)
    log_audit(user, "platform", "report_run_export", entity_type="report_run", entity_id=run_id,
              details=f"format=csv; sha256={row['snapshot_hash'][:16]}", ip=_ip(request))
    return Response(buffer.getvalue(), media_type="text/csv; charset=utf-8",
                    headers=download_headers(f"report-run-{run_id}.csv"))


DOCUMENT_FORMATS = {
    "pdf": ("application/pdf", render_pdf),
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", render_xlsx),
}


def _document(request, user, run_id, action):
    """(report, row, envelope, None) or (None, None, None, the refusal): the kit report of one frozen run this person may open."""
    row, env, refusal = _frozen_run(request, user, run_id, action)
    if refusal:
        return None, None, None, refusal
    db = get_db()
    try:
        try:
            report = documents.build_document(env, db=db, row=row, run_id=run_id, viewer=user, exported_at=utcnow())
        except PermissionError:
            log_audit(user, "platform", "report_run_export_refused", entity_type="report_run", entity_id=run_id,
                      details="case or proof scope changed", ip=_ip(request))
            return None, None, None, _JSONResp({"error": "Not found"}, status_code=404)
    finally:
        db.close()
    return report, row, env, None


@router.get("/api/reports/runs/{run_id}/document")
@require_auth
async def api_report_run_document(request: Request, run_id: int):
    """The frozen run as a document with a cover, charts and a footer: `?format=pdf` (the default) or `xlsx`. A board report
    (executive brief, executive summary, board preset) is the short, decision oriented document; every other type is operational."""
    fmt = (request.query_params.get("format") or "pdf").lower()
    if fmt not in DOCUMENT_FORMATS:
        return _JSONResp({"error": "Choose pdf or xlsx"}, status_code=400)
    user = request.state.user
    report, row, env, refusal = _document(request, user, run_id, "export")
    if refusal:
        return refusal
    media_type, render = DOCUMENT_FORMATS[fmt]
    body = await run_in_threadpool(render, report)
    log_audit(user, "platform", "report_run_export", entity_type="report_run", entity_id=run_id,
              details=f"format={fmt}; tier={report.meta.tier}; sha256={row['snapshot_hash'][:16]}", ip=_ip(request))
    name = identity.safe_filename(documents.filename_stem(env, run_id), fmt, when=(env.get("run") or {}).get("generated_at"))
    return Response(body, media_type=media_type, headers=download_headers(name))


@router.get("/reports/runs/{run_id}/print", response_class=HTMLResponse)
@require_auth
async def report_run_print(request: Request, run_id: int):
    """The print view of a frozen run: the same cover, charts and footer as the PDF, with print CSS, for the browser to print."""
    user = request.state.user
    report, row, env, refusal = _document(request, user, run_id, "print")
    if refusal:
        return refusal
    log_audit(user, "platform", "report_run_export", entity_type="report_run", entity_id=run_id,
              details=f"format=print; tier={report.meta.tier}; sha256={row['snapshot_hash'][:16]}", ip=_ip(request))
    return HTMLResponse(render_html(report, nonce=getattr(request.state, "csp_nonce", "")), headers={"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex"})


@router.post("/api/reports/runs/{run_id}/rerun")
@require_auth
async def api_report_run_again(request: Request, run_id: int):
    """Run the same definition again. The earlier run is not touched; the new one is linked to it, with what changed."""
    user = request.state.user
    db = get_db()
    try:
        row, refusal = _open(db, user, run_id, request, "rerun")
        if refusal:
            return refusal
        defn = db.execute("SELECT * FROM report_definitions WHERE id = %s", (row["definition_id"],)).fetchone()
        if (not defn or not defn["is_active"] or
                (not user.get("is_super_admin") and defn["created_by"] != user["id"])):
            return _JSONResp({"error": "This report's definition is no longer available"}, status_code=404)
        earlier = None
        if row.get("snapshot_hash") and snap.intact(row.get("result_json"), row.get("snapshot_hash")):
            earlier = json_lib.loads(row["result_json"])
        if defn["report_type"] in {"framework_auditor_register", "ai_systems_register", "ai_risk_register"}:
            return _queue_register(request, db, user, dict(defn), previous_id=run_id)
        return _execute(request, db, user, dict(defn), previous=(run_id, earlier))
    finally:
        db.close()


# ── The AI executive summary ────────────────────────────────────────────────

_SUMMARY_SYSTEM = ("You are a GRC reporting assistant writing for a board of directors. Be concise and professional. "
                   "Use only the figures you are given. Do not state a legal conclusion or an assurance opinion.")


@router.post("/api/reports/executive-summary")
@require_auth
async def api_executive_summary(request: Request):
    """The executive figures as a frozen run, with a draft narrative when the AI policy allows one.

    The figures never depend on the model: with AI off, refused or failing, the run is still made and complete, and the
    response says why there is no narrative. A narrative is a draft that nobody has reviewed."""
    from core import ai_client
    from core.ai_policy import AIPolicyError
    user = request.state.user
    db = get_db()
    try:
        defn = _quick_definition(db, user, "executive_summary")
        previous = _previous_for(db, user, defn["id"])
        try:
            env = _envelope(db, user, defn["id"], defn["name"], "executive_summary", {}, previous)
        except Exception:
            builders.log.warning("Executive summary figures could not be read", exc_info=True)
            _failed(db, user, defn["id"], "The figures could not be read.")
            return _JSONResp({"error": "The figures could not be read just now. Nothing was saved as a result."},
                             status_code=500)
        stats = env["result"]
        narrative, problem = None, None
        if not ai_client.is_configured():
            problem = "AI is not configured, so no narrative was written. The figures are complete."
        else:
            given = {k: v for k, v in stats.items() if v is not None}
            missing = sorted(k for k, v in stats.items() if v is None)
            prompt = (
                f"Figures:\n{json_lib.dumps(given)}\n\n"
                + (f"These figures are not available to the requesting user and must not be described: {', '.join(missing)}.\n"
                   if missing else "")
                + "These figures cover only records visible to the requesting user. A zero is a count of zero; a missing "
                  "figure is not a zero. Write a 3-4 paragraph executive summary for a board of directors covering "
                  "compliance posture, key risks, active audits, privacy status and business continuity readiness. "
                  "Highlight urgent items. Plain prose paragraphs only, no markdown and no bullet points.")
            try:
                got = ai_client.create_message_full(
                    [{"role": "user", "content": prompt}], system=_SUMMARY_SYSTEM, max_tokens=1500,
                    feature="launcher.api_executive_summary")
                narrative = {"state": "draft", "text": got.get("text") or "", "model": got.get("model") or "",
                             "feature": "launcher.api_executive_summary", "generated_at": _now(),
                             "basis": "The figures of this run only. No record title or document is given to the model.",
                             "approval": "not_reviewed"}
            except AIPolicyError as exc:
                problem = f"{exc} The figures are complete."
            except Exception:
                builders.log.warning("Executive summary narrative failed", exc_info=True)
                problem = "The narrative could not be written just now. The figures are complete."
        env["narrative"] = narrative
        check = documents.narrative_check(env)
        run_id = _store(db, user, defn["id"], env, previous[0] if previous else None, request)
    finally:
        db.close()
    return _JSONResp({
        "run_id": run_id, "stats": stats, "narrative": narrative["text"] if narrative else None,
        "narrative_state": narrative["state"] if narrative else "unavailable", "narrative_note": problem,
        "narrative_check": check.sentence() if check is not None else None,
        "generated_at": env["run"]["generated_at"], "complete": env["complete"], "limitations": env["limitations"],
        "frozen": True,
    })
