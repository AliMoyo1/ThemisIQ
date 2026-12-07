"""The audit team card, the one-step evidence rejection and the findings a person answers, in a real browser under the
strict script policy (plans/2026-11-audit-workflow-improvements-plan.md, workstream A)."""
import secrets

import database
import pytest
from playwright.sync_api import expect


def _uid(db, synthetic_tenant, persona):
    return db.execute("SELECT id FROM users WHERE username=%s",
                      (synthetic_tenant["users"][persona]["username"],)).fetchone()["id"]


def _axe_in(page, run_axe, selector):
    """Critical or serious axe violations inside the part of the page this change added (run_axe loads axe first)."""
    run_axe()
    return page.evaluate("async s => (await axe.run(s)).violations"
                         ".filter(v => ['critical', 'serious'].includes(v.impact)).map(v => v.id)", selector)


def _watch(page):
    problems = []
    page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.on("response", lambda r: problems.append(f"HTTP {r.status} {r.url}") if r.status >= 400 else None)
    return problems


@pytest.fixture
def team_world(live_app, synthetic_tenant):
    tag = secrets.token_hex(3)
    unit = synthetic_tenant["business_unit_id"]
    db = database.get_db()
    try:
        lead = _uid(db, synthetic_tenant, "audit_lead")
        employee = _uid(db, synthetic_tenant, "employee")
        audit = database.insert_returning_id(
            db, "INSERT INTO grid_audits (name, business_unit_id, lead_id, status) VALUES (%s,%s,%s,'Planning')",
            (f"Team audit {tag}", unit, lead))
        db.execute("INSERT INTO grid_audit_team (audit_id, user_id, team_role, added_at) "
                   "VALUES (%s,%s,'lead','2026-12-01 10:00:00')", (audit, lead))
        control = database.insert_returning_id(
            db, "INSERT INTO grid_controls (audit_id, control_id, name, status) VALUES (%s,%s,%s,'Not Started')",
            (audit, "T." + tag, "Access review"))
        evidence = database.insert_returning_id(
            db, "INSERT INTO grid_evidence_files (control_id, filename, original_name, file_path, uploaded_by) "
                "VALUES (%s,'f.txt',%s,'vault://999999',%s)", (control, f"Q2 review {tag}.txt", employee))
        nc = database.insert_returning_id(
            db, "INSERT INTO grid_non_conformances (audit_id, control_id, title, severity, status, assigned_to, "
                "cap_status) VALUES (%s,%s,%s,'major','open',%s,'Open')",
            (audit, control, f"Leavers keep access {tag}", employee))
        db.commit()
        yield {"db": db, "tag": tag, "audit": audit, "control": control, "evidence": evidence, "nc": nc,
               "employee": employee, "viewer": _uid(db, synthetic_tenant, "viewer")}
    finally:
        db.execute("DELETE FROM notifications WHERE user_id=%s AND module='grid'", (employee,))
        db.execute("DELETE FROM grid_approvals WHERE evidence_id=%s", (evidence,))
        db.execute("DELETE FROM grid_evidence_files WHERE id=%s", (evidence,))
        db.execute("DELETE FROM grid_non_conformances WHERE id=%s", (nc,))
        db.execute("DELETE FROM grid_controls WHERE id=%s", (control,))
        db.execute("DELETE FROM grid_audit_team WHERE audit_id=%s", (audit,))
        db.execute("DELETE FROM grid_audits WHERE id=%s", (audit,))
        db.commit()
        db.close()


def test_the_audit_lead_adds_an_external_auditor_to_the_team(login_as, live_app, team_world, run_axe):
    page = login_as("audit_lead")
    problems = _watch(page)
    page.goto(f"{live_app}/grid/audits/{team_world['audit']}")
    panel = page.locator("#auditTeamPanel")
    expect(panel.locator(".grid-team-row")).to_have_count(1)
    picker = panel.get_by_label("Person to add to the audit team")
    picker.select_option(f"{team_world['viewer']}:external")
    panel.get_by_role("button", name="Add to team").click()
    expect(panel.locator(".grid-team-row", has_text="External auditor")).to_be_visible()
    row = team_world["db"].execute("SELECT team_role FROM grid_audit_team WHERE audit_id=%s AND user_id=%s",
                                   (team_world["audit"], team_world["viewer"])).fetchone()
    assert row["team_role"] == "external"
    assert _axe_in(page, run_axe, "#auditTeamPanel") == []
    assert problems == [], problems


def test_a_rejection_needs_a_reason_and_reaches_the_uploader(login_as, live_app, team_world):
    page = login_as("audit_lead")
    problems = _watch(page)
    page.goto(f"{live_app}/grid/audits/{team_world['audit']}")
    page.locator(".ctrl-row", has_text="T." + team_world["tag"]).click()
    page.locator("#ctrlDetailPanel").get_by_role("button", name="Reject", exact=True).first.click()
    page.locator("textarea[name=comments]").fill("Covers Q2, not Q3")
    page.locator(".modal-box").get_by_role("button", name="Reject").click()
    page.wait_for_function(
        "async () => (await (await fetch('/grid/api/evidence/file/%d')).json()).status === 'Rejected'"
        % team_world["evidence"])
    note = team_world["db"].execute("SELECT message FROM notifications WHERE user_id=%s AND module='grid'",
                                    (team_world["employee"],)).fetchone()
    assert note and "Covers Q2, not Q3" in note["message"]
    assert problems == [], problems


def test_the_person_a_finding_is_assigned_to_writes_and_submits_the_plan(login_as, live_app, team_world, run_axe):
    page = login_as("employee")
    problems = _watch(page)
    page.goto(f"{live_app}/grid/assignments/")
    panel = page.locator("#gaFindingsPanel")
    expect(panel).to_contain_text(f"Leavers keep access {team_world['tag']}")
    panel.get_by_label("Why it happened (root cause)").fill("No leaver feed from HR")
    panel.get_by_label("What you will do (corrective action)").fill("Daily HR leaver feed")
    panel.get_by_role("button", name="Submit the plan").click()
    expect(page.locator("#gaStatus")).to_contain_text("Plan submitted")
    stage = team_world["db"].execute("SELECT cap_status, root_cause FROM grid_non_conformances WHERE id=%s",
                                     (team_world["nc"],)).fetchone()
    assert (stage["cap_status"], stage["root_cause"]) == ("CAP Submitted", "No leaver feed from HR")
    assert _axe_in(page, run_axe, "#gaFindingsPanel") == []
    assert problems == [], problems
