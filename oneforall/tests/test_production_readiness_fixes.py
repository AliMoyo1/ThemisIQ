"""
Fixes from the production test of 2026-11-24 (plans/2026-11-production-ui-test.md, findings P1 to P20).

Several of these failed only on PostgreSQL (a literal % beside parameters, text compared with a date, INSTR); those
are pinned here with a stand-in connection that formats SQL the way the PostgreSQL driver does, and the real-PG route
crawl in the plan covers them end to end. The rest are audit integrity rules: four eyes on audit sign-off, no
self-approval of a policy, a signed audit is kept, records created from a deleted record are closed, and the platform
super admin belongs to no organization.
"""
import asyncio
import pathlib
import sqlite3
import types

import pytest
from fastapi import FastAPI, Request
from starlette.testclient import TestClient

import core.middleware as middleware
from core import rbac
from tests.test_platform_ownership import _insert, world  # noqa: F401

ROOT = pathlib.Path(__file__).resolve().parent.parent


# ── A connection that formats SQL like psycopg2 ────────────────────────────────────────────────────────────────────

class _PgFormatting:
    """Raises where psycopg2 would: with parameters present, every % must be %s or %%."""

    def __init__(self, rows=None, one=None):
        self.sql = []
        self._rows, self._one = rows or [], one

    def execute(self, sql, params=None):
        if params:
            sql % tuple("x" for _ in params)  # ValueError/TypeError on a stray %
        self.sql.append((sql, tuple(params or ())))
        return self

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._one

    def close(self):
        pass


def test_p1_notifications_query_is_valid_for_the_postgresql_driver(monkeypatch):
    import modules.launcher.routes_platform as rp
    fake = _PgFormatting(rows=[], one={"n": 0})
    monkeypatch.setattr(rp, "get_db", lambda: fake)
    request = types.SimpleNamespace(state=types.SimpleNamespace(user={"id": 7, "roles": [rbac.EMPLOYEE]}))

    async def current_user(req):
        return req.state.user
    monkeypatch.setattr(middleware, "get_current_user", current_user)
    response = asyncio.run(rp.api_notifications_list.__wrapped__(request)) if hasattr(
        rp.api_notifications_list, "__wrapped__") else asyncio.run(rp.api_notifications_list(request))
    assert response.status_code == 200
    assert all("literacy%" in p[-1] for _, p in fake.sql), "the retired-link pattern travels as a parameter"


def test_p1_my_work_notifications_query_is_valid_for_the_postgresql_driver():
    from modules.launcher import my_work_service
    fake = _PgFormatting(rows=[])
    my_work_service._unread_notifications(fake, {"id": 7})
    assert fake.sql and fake.sql[0][1][-1] == "/ai-governance/literacy%"


def test_p2_task_counts_compare_text_dates_with_text(monkeypatch):
    import modules.launcher.routes_platform as rp
    fake = _PgFormatting(rows=[], one=[0])
    monkeypatch.setattr(rp, "get_db", lambda: fake)
    monkeypatch.setattr(rp, "bu_scope_ids", lambda user: None)
    request = types.SimpleNamespace(state=types.SimpleNamespace(user={"id": 7, "is_super_admin": 1, "roles": []}))
    target = getattr(rp.api_tasks_stats, "__wrapped__", rp.api_tasks_stats)
    asyncio.run(target(request))
    overdue = [s for s in fake.sql if "due_date" in s[0]][0]
    assert "CURRENT_DATE" not in overdue[0]
    assert len(overdue[1][-1]) == 10 and overdue[1][-1][4] == "-", "today's ISO date as a parameter"


def test_p3_timeline_compares_the_timestamp_column_with_a_date(monkeypatch):
    import modules.launcher.routes_platform as rp
    from config import settings
    fake = _PgFormatting(rows=[], one=[0])
    monkeypatch.setattr(rp, "get_db", lambda: fake)
    monkeypatch.setattr(settings, "is_postgres", lambda: True)
    request = types.SimpleNamespace(state=types.SimpleNamespace(user={"id": 7, "org_id": 1, "roles": []}),
                                    query_params={"days": "30", "page": "1"})
    target = getattr(rp.api_timeline, "__wrapped__", rp.api_timeline)
    asyncio.run(target(request))
    assert "::text" not in fake.sql[0][0], "audit_log.created_at is TIMESTAMPTZ on PostgreSQL"
    assert "INTERVAL '30 days'" in fake.sql[0][0]


def test_p8_suggested_policies_read_attached_ids_without_instr(monkeypatch):
    from modules.grid import data_service as ds
    fake = _PgFormatting(rows=[["aria_doc_id=12 from ARIA"], ["note aria_doc_id=7"], ["no id"]],
                         one={"control_id": "5.2", "framework_id": None, "audit_id": 1})
    monkeypatch.setattr(ds, "get_db", lambda: fake)
    seen = {}
    monkeypatch.setattr(ds, "list_aria_policies", lambda **kw: seen.setdefault("called", []) or [])
    ds.get_suggested_aria_policies(1)
    assert not any("INSTR" in s for s, _ in fake.sql)


# ── GRID: approvals history, four eyes, a signed audit is kept ────────────────────────────────────────────────────

def _grid_client(world, monkeypatch, who):
    import main
    import modules.grid.routes as routes

    async def current_user(request):
        return who["user"]
    monkeypatch.setattr(middleware, "get_current_user", current_user)
    app = FastAPI()
    app.include_router(routes.router)
    for exc, handler in main.app.exception_handlers.items():
        app.add_exception_handler(exc, handler)
    return TestClient(app, raise_server_exceptions=False)


def _auditor(world, uid, name):
    _insert(world.db, "users", id=uid, username=name, email=f"{name}@example.test", full_name=name.title(),
            password_hash="x", org_id=1)
    return {"id": uid, "username": name, "full_name": name.title(), "org_id": 1, "business_unit_id": None,
            "is_super_admin": 1, "roles": [rbac.SUPER_ADMIN]}


def test_p11_the_same_person_cannot_sign_an_audit_as_lead_and_reviewer(world, monkeypatch):
    lead, reviewer = _auditor(world, 201, "lead"), _auditor(world, 202, "reviewer")
    who = {"user": lead}
    http = _grid_client(world, monkeypatch, who)
    audit = world.rec[("audit", "A")]
    assert http.post(f"/grid/api/audits/{audit}/signoffs", json={"role": "lead"}).status_code == 200
    refused = http.post(f"/grid/api/audits/{audit}/signoffs", json={"role": "reviewer"})
    assert refused.status_code == 409 and "different people" in refused.json()["detail"]
    who["user"] = reviewer
    assert http.post(f"/grid/api/audits/{audit}/signoffs", json={"role": "reviewer"}).status_code == 200
    # Nor can the reviewer then re-sign as lead.
    assert http.post(f"/grid/api/audits/{audit}/signoffs", json={"role": "lead"}).status_code == 409


def test_p17_a_signed_or_locked_audit_is_not_deleted(world, monkeypatch):
    lead = _auditor(world, 203, "lead2")
    http = _grid_client(world, monkeypatch, {"user": lead})
    audit = world.rec[("audit", "A")]
    http.post(f"/grid/api/audits/{audit}/signoffs", json={"role": "lead"})
    refused = http.delete(f"/grid/api/audits/{audit}")
    assert refused.status_code == 409 and "retained record" in refused.json()["detail"]
    assert world.db.execute("SELECT id FROM grid_audits WHERE id=%s", (audit,)).fetchone()
    world.db.execute("DELETE FROM grid_audit_signoffs WHERE audit_id=%s", (audit,))
    world.db.execute("UPDATE grid_audits SET is_locked=1 WHERE id=%s", (audit,))
    world.db.commit()
    assert http.delete(f"/grid/api/audits/{audit}").status_code == 409


def test_p10_a_direct_approval_appears_in_the_approval_history(world):
    from modules.grid import data_service as ds
    approver = _auditor(world, 204, "approver")
    control = _insert(world.db, "grid_controls", audit_id=world.rec[("audit", "A")], control_id="5.2", name="c")
    eid = _insert(world.db, "grid_evidence_files", control_id=control, filename="f.txt", original_name="f.txt",
                  file_path="f.txt", status="approved", approved_by=approver["id"])
    history = ds.get_approvals(eid)
    assert len(history) == 1 and history[0]["stage"] == "Direct" and history[0]["status"] == "approved"
    assert history[0]["approver_name"] == "Approver" and "id" not in history[0]


# ── ARIA: no self-approval, the approver comes from the approval ──────────────────────────────────────────────────

def _aria_client(monkeypatch, who):
    import modules.aria.routes as routes

    async def current_user(request):
        return who["user"]
    monkeypatch.setattr(middleware, "get_current_user", current_user)
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app, raise_server_exceptions=False, follow_redirects=False)


def _policy_person(world, uid, name):
    _insert(world.db, "users", id=uid, username=name, email=f"{name}@example.test", full_name=name.title(),
            password_hash="x", org_id=1)
    return {"id": uid, "username": name, "full_name": name.title(), "org_id": 1, "business_unit_id": None,
            "is_super_admin": 0, "roles": [rbac.COMPLIANCE_MGR, rbac.POLICY_APPROVER]}


def test_p13_the_creator_cannot_approve_a_legacy_document_and_the_approver_is_recorded(world, monkeypatch):
    author, approver = _policy_person(world, 301, "author"), _policy_person(world, 302, "checker")
    world.db.execute("UPDATE aria_documents SET owner_user_id=%s, owner=%s, business_unit_id=NULL WHERE doc_id='DOC-A'",
                     (author["id"], "Somebody Else"))
    world.db.commit()
    who = {"user": author}
    http = _aria_client(monkeypatch, who)
    refused = http.post("/aria/documents/update/DOC-A", data={"status": "Approved"})
    assert refused.status_code == 403
    # A typed approver name is ignored: only an approval names the approver.
    http.post("/aria/documents/update/DOC-A", data={"approver": "Made Up Name", "comments": "c"})
    row = world.db.execute("SELECT status, approver, reviewed_by FROM aria_documents WHERE doc_id='DOC-A'").fetchone()
    assert row["status"] != "Approved" and row["approver"] != "Made Up Name"
    who["user"] = approver
    assert http.post("/aria/documents/update/DOC-A", data={"status": "Approved"}).status_code in (200, 303)
    row = world.db.execute("SELECT status, approver, reviewed_by FROM aria_documents WHERE doc_id='DOC-A'").fetchone()
    assert row["status"] == "Approved" and row["approver"] == "Checker" and row["reviewed_by"] == approver["id"]


# ── Records created automatically from a deleted record ───────────────────────────────────────────────────────────

def test_p19_records_created_from_a_deleted_breach_are_closed_or_removed(test_db):
    from core.auto_children import retire_auto_children
    db = test_db
    breach = 41
    risk = _insert(db, "risk_register", title="Data Breach: x", description="d", source_module="sentinel",
                   source_entity_type="breach", source_entity_id=breach, status="open")
    other = _insert(db, "risk_register", title="Data Breach: y", description="d", source_module="sentinel",
                    source_entity_type="breach", source_entity_id=412, status="open")
    erm = _insert(db, "erm_enterprise_risks", title="Data Breach Risk: x", description="d", source_module="sentinel",
                  source_risk_id=breach, status="open")
    incident = _insert(db, "bcm_incidents", title="DATA BREACH: x", status="active",
                       description=f"Automatically escalated from Sentinel breach #{breach}. Severity: high.")
    pending = _insert(db, "erm_regulatory_obligations", regulator="r", regulation_name="GDPR", obligation="o",
                      status="pending", notes=f"Auto-created from Sentinel breach #{breach}: 'x'.")
    acted = _insert(db, "erm_regulatory_obligations", regulator="r", regulation_name="GDPR", obligation="o",
                    status="compliant", notes=f"Auto-created from Sentinel breach #{breach}: 'x'.")
    unrelated = _insert(db, "erm_regulatory_obligations", regulator="r", regulation_name="GDPR", obligation="o",
                        status="pending", notes=f"Auto-created from Sentinel breach #{breach}2: 'y'.")
    done = retire_auto_children(db, "sentinel", "breach", breach)
    db.commit()
    assert done == {"risks": 1, "enterprise_risks": 1, "incidents": 1, "obligations_removed": 1, "obligations_noted": 1}
    get = lambda t, i: db.execute(f"SELECT * FROM {t} WHERE id=%s", (i,)).fetchone()  # noqa: E731
    assert get("risk_register", risk)["status"] == "closed" and "was deleted" in get("risk_register", risk)["description"]
    assert get("risk_register", other)["status"] == "open"
    assert get("erm_enterprise_risks", erm)["status"] == "closed"
    assert get("bcm_incidents", incident)["status"] == "closed"
    assert get("erm_regulatory_obligations", pending) is None
    assert "was deleted" in get("erm_regulatory_obligations", acted)["notes"]
    assert get("erm_regulatory_obligations", unrelated) is not None, "#41 must not match #412"
    assert retire_auto_children(db, "sentinel", "breach", breach) == {
        "risks": 0, "enterprise_risks": 0, "incidents": 0, "obligations_removed": 0, "obligations_noted": 0}


# ── A delete that other records still need is a 409, not a 500 ────────────────────────────────────────────────────

def test_p20_a_foreign_key_conflict_is_a_clear_409():
    import main
    app = FastAPI()

    @app.delete("/thing")
    async def delete_thing():
        raise sqlite3.IntegrityError("FOREIGN KEY constraint failed")
    for exc, handler in main.app.exception_handlers.items():
        app.add_exception_handler(exc, handler)
    answer = TestClient(app, raise_server_exceptions=False).delete("/thing")
    assert answer.status_code == 409 and "still used by other records" in answer.json()["detail"]


# ── Admin, Security: the MFA requirement can be saved (found by the real-PG crawl) ────────────────────────────────

def test_an_administrator_can_save_the_mfa_requirement(test_db, monkeypatch):
    import modules.launcher.routes_admin as routes_admin
    # An organization's own super admin: the role, inside its organization, without the platform flag.
    admin = {"id": 1, "username": "admin1", "full_name": "Admin", "org_id": 1, "business_unit_id": None,
             "is_super_admin": 0, "roles": [rbac.SUPER_ADMIN]}
    test_db.execute("INSERT INTO organizations (id, name, slug) VALUES (1,'org','org')")
    _insert(test_db, "users", id=1, username="admin1", email="a@x.test", full_name="Admin", password_hash="x", org_id=1)

    async def current_user(request):
        return admin
    monkeypatch.setattr(middleware, "get_current_user", current_user)
    app = FastAPI()
    app.include_router(routes_admin.router)
    http = TestClient(app, raise_server_exceptions=False)
    saved = http.put("/api/admin/security-settings", json={"security": {"require_mfa": "admins"}})
    assert saved.status_code == 200, saved.text
    assert http.get("/api/admin/security-settings").json()["security"]["require_mfa"] == "admins"
    assert http.put("/api/admin/security-settings", json={"security": {"require_mfa": "sometimes"}}).status_code == 400


# ── Found by the real-PostgreSQL crawl ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("create, body", [
    ("create_transfer", {"destination": "ZA", "recipient_name": "Processor Ltd", "safeguard": "SCCs"}),
    ("create_retention", {"category": "HR", "data_type": "Payroll", "retention_period": "7 years",
                          "disposal_method": "shred", "owner": "HR lead"}),
    ("create_security", {"category": "Access", "measure_name": "MFA", "owner": "IT"}),
    ("create_policy", {"title": "Privacy policy", "policy_type": "policy", "description": "d"}),
    ("create_notice", {"title": "Website notice", "audience": "customers", "content": "c", "regulation": "GDPR"}),
])
def test_the_five_sentinel_registers_can_save_a_record(test_db, create, body):
    """These five creates wrote columns no table had, so saving one always failed, on every database."""
    from modules.sentinel import data_service as ds
    new_id = getattr(ds, create)(dict(body))
    assert new_id


def test_policies_filter_by_the_type_new_rows_store(test_db):
    from modules.sentinel import data_service as ds
    ds.create_policy({"title": "Typed", "policy_type": "procedure"})
    assert [p["title"] for p in ds.list_policies(policy_type="procedure")] == ["Typed"]


def test_postgresql_numeric_values_come_back_as_plain_numbers():
    import decimal
    import json
    from database import _pg_normalise_value
    assert _pg_normalise_value(decimal.Decimal("3")) == 3 and isinstance(_pg_normalise_value(decimal.Decimal("3")), int)
    assert _pg_normalise_value(decimal.Decimal("2.50")) == 2.5
    assert _pg_normalise_value(decimal.Decimal("2.0")) == 2.0 and isinstance(_pg_normalise_value(decimal.Decimal("2.0")), float)
    json.dumps({"avg": _pg_normalise_value(decimal.Decimal("1.333"))})  # the ERM dashboard failed here


def test_a_missing_required_field_is_a_400_that_names_it():
    import main
    app = FastAPI()

    @app.post("/thing")
    async def make_thing():
        raise sqlite3.IntegrityError("NOT NULL constraint failed: erm_kris.metric_name")
    for exc, handler in main.app.exception_handlers.items():
        app.add_exception_handler(exc, handler)
    answer = TestClient(app, raise_server_exceptions=False).post("/thing")
    assert answer.status_code == 400 and "metric name" in answer.json()["detail"]


def test_legacy_evidence_refusal_is_a_403_not_a_500(monkeypatch):
    import main
    from modules.evidence.legacy_migration import LegacyAccessDenied, _require
    with pytest.raises(LegacyAccessDenied):
        _require({"id": 1, "org_id": None, "roles": [rbac.SUPER_ADMIN]}, "grid.evidence.upload")
    app = FastAPI()

    @app.get("/legacy")
    async def legacy():
        raise LegacyAccessDenied("You cannot reconcile these records")
    for exc, handler in main.app.exception_handlers.items():
        app.add_exception_handler(exc, handler)
    assert TestClient(app, raise_server_exceptions=False).get("/legacy").status_code == 403


# ── The platform super admin belongs to no organization ───────────────────────────────────────────────────────────

def test_the_platform_super_admin_is_released_and_org_super_admins_keep_their_org(test_db):
    import main
    db = test_db
    for org_id, slug in ((1, "public"), (2, "other")):
        db.execute("INSERT INTO organizations (id, name, slug) VALUES (%s,%s,%s)", (org_id, slug, slug))
    db.commit()
    platform = _insert(db, "users", username="platform", email="p@x.test", full_name="P", password_hash="x", org_id=1, is_super_admin=1)
    org_super = _insert(db, "users", username="orgsuper", email="o@x.test", full_name="O", password_hash="x", org_id=2, is_super_admin=0)
    orphan = _insert(db, "users", username="orphan", email="n@x.test", full_name="N", password_hash="x", is_super_admin=0)
    released = main.bind_users_to_default_org(db, 1)
    db.commit()
    org_of = lambda uid: db.execute("SELECT org_id FROM users WHERE id=%s", (uid,)).fetchone()["org_id"]  # noqa: E731
    assert released == 1 and org_of(platform) is None
    assert org_of(org_super) == 2 and org_of(orphan) == 1
    assert main.bind_users_to_default_org(db, 1) == 0 and org_of(platform) is None, "stays released on every start"


# ── AI: no canned content in place of an answer ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("call", [
    lambda: __import__("modules.bcm.ai_service", fromlist=["x"]).chat([{"role": "user", "content": "hi"}]),
    lambda: __import__("modules.bcm.ai_service", fromlist=["x"]).generate_plan("Flood", "HQ"),
    lambda: __import__("modules.erm.ai_service", fromlist=["x"]).chat([{"role": "user", "content": "hi"}]),
    lambda: __import__("modules.orm.ai_service", fromlist=["x"]).chat([{"role": "user", "content": "hi"}]),
])
def test_assistants_say_they_are_unavailable_instead_of_inventing_a_reply(monkeypatch, call):
    import core.ai_client as ai_client
    monkeypatch.setattr(ai_client, "is_configured", lambda: False)
    with pytest.raises(ai_client.AIUnavailable):
        call()


def test_board_narrative_fallbacks_no_longer_blame_a_missing_key(monkeypatch):
    import core.ai_client as ai_client
    from modules.bcm import ai_service as bcm
    from modules.erm import ai_service as erm
    from modules.orm import ai_service as orm
    for module in (bcm, erm, orm):
        monkeypatch.setattr(module, "is_configured", lambda: False)
    texts = [bcm.generate_board_narrative({"plans": 2, "open_incidents": 1}),
             erm.generate_board_narrative({"total_risks": 3, "critical": 1}, []),
             orm.generate_trend_narrative({"total_events": 2, "financial_loss": 0})]
    for text in texts:
        assert "API key" not in text and "unavailable just now" in text


# ── Privacy: analytics on signed-in pages ─────────────────────────────────────────────────────────────────────────

def test_p15_signed_in_analytics_record_no_sessions_and_no_personal_details():
    script = (ROOT / "static" / "js" / "shell_telemetry.js").read_text(encoding="utf-8")
    shell = (ROOT / "templates" / "base_shell.html").read_text(encoding="utf-8")
    assert "disable_session_recording:true" in script and "autocapture:false" in script
    assert "disable_surveys:true" in script and "before_send" in script
    assert "email:" not in script and "name:um.dataset.name" not in script
    assert "data-email" not in shell and "data-name" not in shell


@pytest.mark.parametrize("template, script", [
    ("modules/sentinel/templates/index.html", "sentinel_index.js?v="),
    ("modules/grid/templates/index.html", "grid_index.js?v="),
    ("modules/bcm/templates/index.html", "bcm_index.js?v="),
    ("modules/orm/templates/index.html", "orm_index.js?v="),
    ("templates/base_shell.html", "shell_telemetry.js?v=2"),
])
def test_changed_page_scripts_carry_a_version_so_browsers_fetch_them(template, script):
    assert script in (ROOT / template).read_text(encoding="utf-8"), "/static is cached as immutable for 7 days"


def test_p18_bcm_dialogs_close_with_a_cross_not_a_question_mark():
    assert 'aria-label="Close">?</button>' not in (ROOT / "static" / "js" / "bcm_index.js").read_text(encoding="utf-8")


def test_p5_the_rcsa_page_survives_a_reload():
    from modules.orm import routes
    assert "rcsa" in routes._SPA_PAGES


def test_p4_the_ropa_register_counts_overdue_reviews_with_a_defined_date():
    script = (ROOT / "static" / "js" / "sentinel_index.js").read_text(encoding="utf-8")
    start = script.index("window.snLoadRopa=")
    body = script[start:start + 2000]
    assert "<now;" not in body and "new Date(r.review_date)<today" in body
