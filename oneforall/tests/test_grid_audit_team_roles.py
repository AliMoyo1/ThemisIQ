"""Auditor roles and the audit lifecycle (plans/2026-11-audit-workflow-improvements-plan.md, workstream A).

Written out by hand from the owner's decisions (2026-12-01, chat confirmation: "go with your recommendations"):

* D1: External Auditor is held alone; Employee, which every account starts with, gives way to it.
* D2: an External Auditor reads only the audits they are on the team of.
* D3: the reviewer signature may come from an Audit Lead or an auditor on the audit team, never the lead signer, so an
  organization with one Audit Lead can lock an audit.
* D4: the Audit Lead and the Compliance Manager accept or reject a corrective action plan.
* D5: an internal auditor reads ARIA.
* An internal auditor works (controls, evidence review, findings) on the audits they are on the team of, or on a control
  assigned to them; an Audit Lead keeps unit-wide rights.
* An evidence review is Approved or Rejected only, never by the person who added the file, and a rejection says why.
* The person a finding is assigned to writes its root cause and plan, submits it, and says when the work is done.
"""
import pytest

import core.middleware as middleware
from core import rbac
from modules.grid import data_service as ds


def _ins(db, table, **fields):
    db.execute(f"INSERT INTO {table} ({','.join(fields)}) VALUES ({','.join(['%s'] * len(fields))})",
               tuple(fields.values()))
    db.commit()
    return db.execute(f"SELECT MAX(id) FROM {table}").fetchone()[0]


class World:
    pass


@pytest.fixture
def w(test_db, monkeypatch):
    from fastapi import FastAPI
    from starlette.testclient import TestClient
    from modules.grid.routes import router as grid_router

    db, w = test_db, World()
    w.db = db
    w.org = _ins(db, "organizations", name="Audit Co", slug="audit_co", status="active")
    w.other_org = _ins(db, "organizations", name="Other Co", slug="other_co", status="active")
    w.unit = _ins(db, "business_units", name="Operations", is_active=1)
    w.far = _ins(db, "business_units", name="Retail", is_active=1)
    w.users = {}

    def person(key, roles, unit=None, org=None):
        unit = w.unit if unit is None else unit
        org = w.org if org is None else org
        uid = _ins(db, "users", username=key, email=f"{key}@example.test", full_name=key.replace("_", " ").title(),
                   password_hash="x", org_id=org, business_unit_id=unit, is_active=1)
        for role in roles:
            db.execute("INSERT INTO user_roles (user_id, role_key) VALUES (%s,%s)", (uid, role))
        db.commit()
        w.users[key] = {"id": uid, "username": key, "org_id": org, "business_unit_id": unit, "is_super_admin": 0,
                        "roles": list(roles)}
        return uid

    w.lead = person("lead", [rbac.AUDIT_LEAD])
    w.auditor = person("auditor", [rbac.AUDITOR])
    w.auditor2 = person("auditor_two", [rbac.AUDITOR])
    w.off = person("off_team", [rbac.AUDITOR])
    w.external = person("external", [rbac.EXTERNAL_AUDITOR])
    w.external_off = person("external_off", [rbac.EXTERNAL_AUDITOR])
    w.cm = person("compliance", [rbac.COMPLIANCE_MGR])
    w.owner = person("owner", [rbac.EMPLOYEE])
    w.far_auditor = person("far_auditor", [rbac.AUDITOR], unit=w.far)
    w.foreign = person("foreign", [rbac.EMPLOYEE], org=w.other_org)

    w.audit = ds.create_audit({"name": "ISO 27001 surveillance", "lead_id": w.lead, "business_unit_id": w.unit})
    w.control = _ins(db, "grid_controls", audit_id=w.audit, control_id="A.5.1", name="Access review")
    w.owned = _ins(db, "grid_controls", audit_id=w.audit, control_id="A.5.2", name="Leavers", assignee_id=w.off)
    w.other_audit = ds.create_audit({"name": "PCI DSS", "lead_id": w.lead, "business_unit_id": w.unit})
    w.other_control = _ins(db, "grid_controls", audit_id=w.other_audit, control_id="1.1", name="Firewall")
    for uid, role in ((w.auditor, "auditor"), (w.auditor2, "auditor"), (w.external, "external")):
        _ins(db, "grid_audit_team", audit_id=w.audit, user_id=uid, team_role=role, added_at="2026-12-01 10:00:00")

    who = {"name": "lead"}

    async def current_user(request):
        return w.users[who["name"]]

    monkeypatch.setattr(middleware, "get_current_user", current_user)
    app = FastAPI()
    app.include_router(grid_router)
    client = TestClient(app, base_url="http://testserver", raise_server_exceptions=False)

    def call(method, path, name, **kwargs):
        who["name"] = name
        return getattr(client, method)(path, **kwargs)

    w.call = call
    return w


def _file(w, uploader, control=None):
    return _ins(w.db, "grid_evidence_files", control_id=control or w.control, filename="f.pdf",
                original_name="Access review Q3.pdf", file_path="vault://1", uploaded_by=uploader)


# ── Roles ───────────────────────────────────────────────────────────────────

def test_external_auditor_is_held_alone_and_auditors_read_aria():
    assert rbac.role_combination_error([rbac.EXTERNAL_AUDITOR]) is None
    assert rbac.role_combination_error([rbac.AUDITOR, rbac.AUDIT_LEAD]) is None
    assert "cannot be combined" in rbac.role_combination_error([rbac.EXTERNAL_AUDITOR, rbac.EMPLOYEE])
    assert rbac.role_combination_error([rbac.EXTERNAL_AUDITOR, rbac.AUDITOR])
    internal = {"roles": [rbac.AUDITOR]}
    assert rbac.has_capability(internal, "module.aria.access")
    assert not any(rbac.has_capability(internal, c) for c in
                   ("aria.policy.create", "aria.policy.edit_own", "aria.policy.approve", "aria.policy.delete"))
    external = {"roles": [rbac.EXTERNAL_AUDITOR]}
    assert rbac.has_capability(external, "grid.finding.view")
    assert not any(rbac.has_capability(external, c) for c in
                   ("grid.finding.raise", "grid.finding.verify", "grid.finding.respond", "grid.evidence.approve",
                    "grid.audit.review_signoff"))


# ── The audit team ──────────────────────────────────────────────────────────

def test_the_lead_who_creates_an_audit_is_on_its_team_and_manages_it(w):
    team = w.call("get", f"/grid/api/audits/{w.audit}/team", "lead").json()
    assert {(m["full_name"], m["team_role"]) for m in team["members"]} >= {("Lead", "lead"), ("Auditor", "auditor")}
    assert team["can_manage"] is True
    assert "email" not in str(team), "names and roles only"

    candidates = {c["full_name"] for c in w.call("get", f"/grid/api/audits/{w.audit}/team/candidates", "lead").json()}
    assert "Off Team" in candidates and "External Off" in candidates
    assert "Far Auditor" not in candidates, "works outside the audit's unit"
    assert "Owner" not in candidates and "Foreign" not in candidates, "no audit role, or another organization"

    added = w.call("post", f"/grid/api/audits/{w.audit}/team", "lead", json={"user_id": w.off, "team_role": "auditor"})
    assert added.status_code == 201, added.text
    assert w.call("post", f"/grid/api/audits/{w.audit}/team", "lead",
                  json={"user_id": w.owner, "team_role": "auditor"}).status_code == 422, "must hold the role"
    assert w.call("post", f"/grid/api/audits/{w.audit}/team", "lead",
                  json={"user_id": w.far_auditor, "team_role": "auditor"}).status_code == 422, "outside the unit"
    assert w.call("post", f"/grid/api/audits/{w.audit}/team", "lead",
                  json={"user_id": w.foreign, "team_role": "auditor"}).status_code == 404, "another organization"
    assert w.call("post", f"/grid/api/audits/{w.audit}/team", "auditor",
                  json={"user_id": w.auditor2, "team_role": "auditor"}).status_code == 403, "only the lead manages it"
    assert w.call("delete", f"/grid/api/audits/{w.audit}/team/{w.off}", "lead").status_code == 200


def test_audit_lead_is_backfilled_onto_the_team_once_per_schema(w):
    from database import _backfill_grid_audit_team
    old = _ins(w.db, "grid_audits", name="Older audit", lead_id=w.lead, business_unit_id=w.unit)
    w.db.execute("DELETE FROM settings WHERE key='grid.audit_team.backfill.v1'")
    _backfill_grid_audit_team(w.db)
    w.db.commit()
    assert w.db.execute("SELECT team_role FROM grid_audit_team WHERE audit_id=%s AND user_id=%s",
                        (old, w.lead)).fetchone()[0] == "lead"
    w.db.execute("DELETE FROM grid_audit_team WHERE audit_id=%s", (old,))
    _backfill_grid_audit_team(w.db)
    w.db.commit()
    assert w.db.execute("SELECT COUNT(*) FROM grid_audit_team WHERE audit_id=%s", (old,)).fetchone()[0] == 0, \
        "a lead taken off a team is never put back"


def test_a_named_lead_must_be_an_audit_lead_of_the_organization(w):
    made = w.call("post", "/grid/api/audits", "lead", json={"name": "Named", "lead_id": w.auditor})
    assert made.status_code == 422, "an auditor is not an Audit Lead"
    made = w.call("post", "/grid/api/audits", "lead", json={"name": "Mine"})
    assert made.status_code == 201
    assert w.db.execute("SELECT user_id FROM grid_audit_team WHERE audit_id=%s",
                        (made.json()["id"],)).fetchone()[0] == w.lead


# ── External auditors read only their team's audits (D2) ───────────────────

def test_an_external_auditor_reads_only_the_audits_they_are_on(w):
    nc = ds.create_nc({"audit_id": w.audit, "title": "Access reviews late"})
    other_nc = ds.create_nc({"audit_id": w.other_audit, "title": "Firewall rules unreviewed"})
    listed = {a["id"] for a in w.call("get", "/grid/api/audits", "external").json()}
    assert listed == {w.audit}
    assert w.call("get", f"/grid/api/audits/{w.other_audit}", "external").status_code == 404
    assert w.call("get", f"/grid/api/controls/{w.other_control}", "external").status_code == 404
    controls = {c["id"] for c in w.call("get", "/grid/api/controls", "external").json()}
    assert w.other_control not in controls and w.control in controls
    findings = {n["id"] for n in w.call("get", "/grid/api/ncs", "external").json()}
    assert findings == {nc}, "findings of their audit, none of the other"
    assert w.call("get", f"/grid/api/ncs/{other_nc}", "external").status_code == 404
    assert w.call("get", "/grid/api/program-dashboard", "external").json()["total_audits"] == 1
    assert w.call("get", "/grid/api/audits", "external_off").json() == []
    assert len(w.call("get", "/grid/api/audits", "auditor").json()) == 2, "internal staff keep the unit view"

    from modules.governance.entity_scope import entity_scope_sql
    sql, params = entity_scope_sql(("grid", "nc"), w.users["external"], "n")
    rows = w.db.execute(f"SELECT n.id FROM grid_non_conformances n WHERE {sql}", params).fetchall()
    assert {r[0] for r in rows} == {nc}, "search and linked records follow the same rule"


def test_an_external_auditor_still_writes_nothing_but_comments_on_their_audit(w):
    assert w.call("post", "/grid/api/ncs", "external",
                  json={"audit_id": w.audit, "title": "x"}).status_code == 403
    assert w.call("post", f"/grid/api/controls/{w.control}/comments", "external",
                  json={"content": "Sample of 5 seen."}).status_code == 201
    assert w.call("post", f"/grid/api/controls/{w.other_control}/comments", "external",
                  json={"content": "x"}).status_code == 404, "not on that audit's team"


def test_an_external_auditor_reads_the_saved_report_only_once_the_lead_has_signed(w):
    rid = _ins(w.db, "grid_reports", audit_id=w.audit, title="Report", filename="grid-report-1-1.pdf",
               file_path="x", report_type="pdf")
    _ins(w.db, "grid_reports", audit_id=w.other_audit, title="Other", filename="grid-report-2-1.pdf",
         file_path="x", report_type="pdf")
    assert w.call("get", "/grid/api/reports/saved", "external").json() == [], "a draft before the lead signs"
    assert w.call("get", f"/grid/api/reports/saved/{rid}", "external").status_code == 404
    ds.sign_off_audit(w.audit, w.lead, "lead")
    assert [r["id"] for r in w.call("get", "/grid/api/reports/saved", "external").json()] == [rid]
    assert len(w.call("get", "/grid/api/reports/saved", "auditor").json()) == 2, "internal auditors read reports"
    assert w.call("post", "/grid/api/reports/saved", "auditor", json={"audit_id": w.audit}).status_code == 403


# ── Internal auditors work on their team's audits ──────────────────────────

def test_an_internal_auditor_works_on_their_team_audit_or_their_own_control(w):
    assert w.call("put", f"/grid/api/controls/{w.other_control}", "auditor",
                  json={"status": "In Progress"}).status_code == 403, "not on that audit's team"
    done = w.call("put", f"/grid/api/controls/{w.control}", "auditor",
                  json={"status": "In Progress", "notes": "Sampled 5", "assignee_id": w.auditor, "name": "Renamed"})
    assert done.status_code == 200, done.text
    row = w.db.execute("SELECT status, notes, assignee_id, name FROM grid_controls WHERE id=%s", (w.control,)).fetchone()
    assert tuple(row) == ("In Progress", "Sampled 5", None, "Access review"), "naming and assigning stay with the lead"
    assert w.call("put", f"/grid/api/controls/{w.owned}", "off_team",
                  json={"status": "In Progress"}).status_code == 200, "a control assigned to them"
    assert w.call("put", f"/grid/api/controls/{w.control}", "lead",
                  json={"assignee_id": w.auditor}).status_code == 200, "the lead keeps unit-wide rights"


# ── Evidence review ─────────────────────────────────────────────────────────

def test_an_evidence_review_is_approved_or_rejected_never_by_the_uploader(w):
    mine = _file(w, w.auditor)
    theirs = _file(w, w.owner)
    assert w.call("put", f"/grid/api/evidence/file/{theirs}/approve", "auditor",
                  json={"status": "looks fine"}).status_code == 422, "free text is refused"
    assert w.call("put", f"/grid/api/evidence/file/{theirs}/approve", "auditor",
                  json={"status": "Rejected"}).status_code == 422, "a rejection says why"
    own = w.call("put", f"/grid/api/evidence/file/{mine}/approve", "auditor", json={"status": "approved"})
    assert own.status_code == 409 and "someone else" in own.json()["detail"]
    assert w.call("put", f"/grid/api/evidence/file/{theirs}/approve", "off_team",
                  json={"status": "approved"}).status_code == 403, "not on the audit team"
    assert w.call("put", f"/grid/api/evidence/file/{mine}/approve", "auditor_two",
                  json={"status": "approved"}).status_code == 200
    assert w.db.execute("SELECT status, approved_by FROM grid_evidence_files WHERE id=%s",
                        (mine,)).fetchone()[:] == ("Approved", w.auditor2)

    rejected = w.call("put", f"/grid/api/evidence/file/{theirs}/approve", "auditor",
                      json={"status": "rejected", "comment": "Covers Q2, not Q3"})
    assert rejected.status_code == 200, rejected.text
    note = w.db.execute("SELECT title, message FROM notifications WHERE user_id=%s", (w.owner,)).fetchone()
    assert note and "Covers Q2, not Q3" in note["message"], "the uploader is told why"
    history = w.call("get", f"/grid/api/approvals/{theirs}", "lead").json()
    assert any(h["status"] == "rejected" and h["comments"] == "Covers Q2, not Q3" for h in history)


def test_a_locked_audit_takes_no_review_and_bulk_review_skips_what_the_rules_refuse(w):
    mine, theirs, other = _file(w, w.auditor), _file(w, w.owner), _file(w, w.owner, control=w.other_control)
    done = w.call("put", "/grid/api/evidence/bulk-approve", "auditor",
                  json={"ids": [mine, theirs, other], "status": "Approved"}).json()
    assert (done["count"], done["skipped"]) == (1, 2), "own upload and off-team audit skipped"
    assert w.call("put", "/grid/api/evidence/bulk-approve", "auditor",
                  json={"ids": [theirs], "status": "Rejected"}).status_code == 422
    w.db.execute("UPDATE grid_audits SET is_locked=1 WHERE id=%s", (w.audit,))
    w.db.commit()
    fresh = _file(w, w.owner)
    assert w.call("put", f"/grid/api/evidence/file/{fresh}/approve", "auditor",
                  json={"status": "approved"}).status_code == 423


# ── Findings ────────────────────────────────────────────────────────────────

def test_findings_are_raised_by_the_team_and_decided_by_management(w):
    assert w.call("post", "/grid/api/ncs", "off_team", json={"audit_id": w.audit, "title": "x"}).status_code == 403
    made = w.call("post", "/grid/api/ncs", "auditor",
                  json={"audit_id": w.audit, "title": "Leavers keep access", "assigned_to": w.owner})
    assert made.status_code == 201, made.text
    nc = made.json()["id"]
    assert w.call("post", "/grid/api/ncs", "auditor",
                  json={"audit_id": w.audit, "title": "x", "assigned_to": w.foreign}).status_code == 422
    assert w.call("get", "/grid/api/ncs", "compliance").status_code == 200, "management reads findings"
    w.db.execute("UPDATE grid_non_conformances SET cap_status='CAP Submitted' WHERE id=%s", (nc,))
    w.db.commit()
    assert w.call("put", f"/grid/api/ncs/{nc}/mgmt-response", "auditor",
                  json={"status": "Approved"}).status_code == 403, "auditors verify; management decides"
    decided = w.call("put", f"/grid/api/ncs/{nc}/mgmt-response", "compliance", json={"status": "Approved"})
    assert decided.status_code == 200 and decided.json()["cap_status"] == "Approved"
    assert w.call("delete", f"/grid/api/ncs/{nc}", "auditor").status_code == 403, "deleting stays with the lead"
    spoof = w.call("put", f"/grid/api/ncs/{nc}", "auditor", json={"verified_by": w.lead, "title": "Leavers"})
    assert spoof.status_code == 200
    assert w.db.execute("SELECT verified_by FROM grid_non_conformances WHERE id=%s", (nc,)).fetchone()[0] is None


def test_a_plain_edit_never_moves_a_finding_past_its_management_decision(w):
    """Review finding 2026-12-02: PUT /ncs/{id} with cap_status Closed or Approved skipped the decision."""
    nc = ds.create_nc({"audit_id": w.audit, "title": "Leavers keep access", "assigned_to": w.owner})
    for body in ({"cap_status": "Closed"}, {"cap_status": "Approved"}, {"status": "closed"},
                 {"cap_status": "Approved", "title": "x"}):
        refused = w.call("put", f"/grid/api/ncs/{nc}", "auditor", json=body)
        assert refused.status_code == 422, (body, refused.text)
    row = w.db.execute("SELECT cap_status, status, title FROM grid_non_conformances WHERE id=%s", (nc,)).fetchone()
    assert tuple(row) == ("Open", "open", "Leavers keep access")
    assert ds.update_nc(nc, {"cap_status": "Closed", "status": "closed"}) is True, "the data layer ignores them too"
    assert w.db.execute("SELECT cap_status FROM grid_non_conformances WHERE id=%s", (nc,)).fetchone()[0] == "Open"

    early = w.call("put", f"/grid/api/ncs/{nc}/mgmt-response", "compliance", json={"status": "Approved"})
    assert early.status_code == 409, "only a submitted plan takes a decision"
    for _ in range(2):
        assert w.call("put", f"/grid/api/ncs/{nc}/advance", "auditor").status_code == 200
    stuck = w.call("put", f"/grid/api/ncs/{nc}/advance", "auditor")
    assert stuck.status_code == 409 and "management decision" in stuck.json()["detail"]
    assert w.db.execute("SELECT cap_status FROM grid_non_conformances WHERE id=%s", (nc,)).fetchone()[0] \
        == "CAP Submitted"
    assert w.call("put", f"/grid/api/ncs/{nc}/mgmt-response", "lead", json={"status": "Approved"}).status_code == 200
    assert w.call("put", f"/grid/api/ncs/{nc}/advance", "auditor").json()["cap_status"] == "Implementation"


def test_the_finding_owner_answers_it_and_says_when_it_is_done(w):
    nc = ds.create_nc({"audit_id": w.audit, "title": "Leavers keep access", "assigned_to": w.owner})
    assert [f["id"] for f in w.call("get", "/grid/api/my-findings", "owner").json()] == [nc]
    assert w.call("get", "/grid/api/my-findings", "auditor").json() == []
    assert w.call("put", f"/grid/api/my-findings/{nc}", "auditor",
                  json={"root_cause": "x"}).status_code == 404, "only the person it is assigned to"
    early = w.call("put", f"/grid/api/my-findings/{nc}", "owner", json={"action": "submit"})
    assert early.status_code == 409 and "root cause" in early.json()["detail"]
    saved = w.call("put", f"/grid/api/my-findings/{nc}", "owner",
                   json={"root_cause": "No leaver feed", "corrective_action": "Daily HR feed", "action": "save"})
    assert saved.json()["cap_status"] == "RCA"
    assert w.call("put", f"/grid/api/my-findings/{nc}", "owner",
                  json={"action": "implemented"}).status_code == 409, "the plan is not approved yet"
    sent = w.call("put", f"/grid/api/my-findings/{nc}", "owner", json={"action": "submit"})
    assert sent.json()["cap_status"] == "CAP Submitted"
    assert w.db.execute("SELECT COUNT(*) FROM notifications WHERE user_id=%s", (w.lead,)).fetchone()[0] == 1
    assert w.call("put", f"/grid/api/my-findings/{nc}", "owner",
                  json={"root_cause": "changed"}).status_code == 409, "a submitted plan does not change silently"
    w.call("put", f"/grid/api/ncs/{nc}/mgmt-response", "compliance", json={"status": "Approved"})
    done = w.call("put", f"/grid/api/my-findings/{nc}", "owner", json={"action": "implemented"})
    assert done.json()["cap_status"] == "Verification"
    assert w.call("put", f"/grid/api/my-findings/{nc}", "external", json={"action": "save"}).status_code == 403


# ── Sign-off (D3) ───────────────────────────────────────────────────────────

def test_an_organization_with_one_audit_lead_can_sign_and_lock_an_audit(w):
    assert w.call("post", f"/grid/api/audits/{w.audit}/signoffs", "auditor",
                  json={"role": "lead"}).status_code == 403, "only an Audit Lead signs as lead"
    assert w.call("post", f"/grid/api/audits/{w.audit}/signoffs", "lead", json={"role": "lead"}).status_code == 200
    assert w.call("post", f"/grid/api/audits/{w.audit}/signoffs", "lead",
                  json={"role": "reviewer"}).status_code == 409, "never the lead signer"
    assert w.call("post", f"/grid/api/audits/{w.audit}/signoffs", "off_team",
                  json={"role": "reviewer"}).status_code == 403, "the reviewer is on the audit team"
    assert w.call("post", f"/grid/api/audits/{w.audit}/signoffs", "external",
                  json={"role": "reviewer"}).status_code == 403
    assert w.call("post", f"/grid/api/audits/{w.audit}/signoffs", "auditor",
                  json={"role": "reviewer"}).status_code == 200
    assert w.call("post", f"/grid/api/audits/{w.audit}/signoffs", "auditor_two",
                  json={"role": "reviewer"}).status_code == 409, "a signature is revoked before another replaces it"
    assert w.call("post", f"/grid/api/audits/{w.audit}/lock", "lead").status_code == 200
    assert w.db.execute("SELECT is_locked FROM grid_audits WHERE id=%s", (w.audit,)).fetchone()[0] == 1

    # Review finding 2026-12-02: a locked audit's signatures stand, even for the person who signed.
    for name, role in (("auditor_two", "reviewer"), ("auditor", "reviewer"), ("lead", "lead")):
        assert w.call("post", f"/grid/api/audits/{w.audit}/signoffs", name,
                      json={"role": role, "comment": "changed"}).status_code == 423, (name, role)
    signed = w.db.execute("SELECT role, user_id, comment FROM grid_audit_signoffs WHERE audit_id=%s ORDER BY role",
                          (w.audit,)).fetchall()
    assert [tuple(r) for r in signed] == [("lead", w.lead, None), ("reviewer", w.auditor, None)]
