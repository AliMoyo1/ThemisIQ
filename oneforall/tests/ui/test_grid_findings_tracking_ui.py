"""The findings tiles, the finding's comments and history tabs, the audit page's control tracking panel and "Raise a
finding from this rejection", in a real browser under the strict script policy (plans/2026-11-audit-workflow-
improvements-plan.md, workstreams B and C)."""
import re
import secrets
from datetime import timedelta

import database
import pytest
from playwright.sync_api import expect

from core.timeutils import utcnow
from tests.ui.test_grid_audit_team_ui import _axe_in, _uid, _watch


@pytest.fixture
def track_world(live_app, synthetic_tenant):
    tag = secrets.token_hex(3)
    unit = synthetic_tenant["business_unit_id"]
    today = utcnow().date()
    db = database.get_db()
    try:
        lead = _uid(db, synthetic_tenant, "audit_lead")
        employee = _uid(db, synthetic_tenant, "employee")
        audit = database.insert_returning_id(
            db, "INSERT INTO grid_audits (name, business_unit_id, lead_id, status, nc_seq) "
                "VALUES (%s,%s,%s,'Planning',1)", (f"Tracking audit {tag}", unit, lead))
        db.execute("INSERT INTO grid_audit_team (audit_id, user_id, team_role, added_at) "
                   "VALUES (%s,%s,'lead','2026-12-01 10:00:00')", (audit, lead))
        empty = database.insert_returning_id(
            db, "INSERT INTO grid_controls (audit_id, control_id, name, status, created_at) "
                "VALUES (%s,%s,%s,'Not Started',%s)",
            (audit, "E." + tag, "Leavers", (today - timedelta(days=40)).strftime("%Y-%m-%d 08:00:00")))
        with_file = database.insert_returning_id(
            db, "INSERT INTO grid_controls (audit_id, control_id, name, status, assignee_id) "
                "VALUES (%s,%s,%s,'In Progress',%s)", (audit, "F." + tag, "Joiners", employee))
        evidence = database.insert_returning_id(
            db, "INSERT INTO grid_evidence_files (control_id, filename, original_name, file_path, uploaded_by, status) "
                "VALUES (%s,'f.txt',%s,'vault://999998',%s,'Rejected')", (with_file, f"Q2 list {tag}.txt", employee))
        db.execute("INSERT INTO grid_approvals (evidence_id, stage, approver_id, status, comments, decided_at) "
                   "VALUES (%s,1,%s,'rejected','Covers Q2, not Q3',CURRENT_TIMESTAMP)", (evidence, lead))
        nc = database.insert_returning_id(
            db, "INSERT INTO grid_non_conformances (audit_id, title, severity, status, cap_status, ref_no, due_date) "
                "VALUES (%s,%s,'major','open','Open',1,%s)",
            (audit, f"Leavers keep access {tag}", (today - timedelta(days=2)).isoformat()))
        db.commit()
        yield {"db": db, "tag": tag, "audit": audit, "empty": empty, "with_file": with_file, "nc": nc}
    finally:
        db.rollback()
        ids = "SELECT id FROM grid_non_conformances WHERE audit_id=%s"
        for child in ("grid_nc_events", "grid_nc_comments", "grid_nc_evidence"):
            db.execute(f"DELETE FROM {child} WHERE nc_id IN ({ids})", (audit,))
        db.execute("DELETE FROM grid_non_conformances WHERE audit_id=%s", (audit,))
        db.execute("DELETE FROM grid_approvals WHERE evidence_id=%s", (evidence,))
        db.execute("DELETE FROM grid_evidence_files WHERE id=%s", (evidence,))
        db.execute("DELETE FROM grid_controls WHERE audit_id=%s", (audit,))
        db.execute("DELETE FROM grid_audit_team WHERE audit_id=%s", (audit,))
        db.execute("DELETE FROM grid_audits WHERE id=%s", (audit,))
        db.commit()
        db.close()


def test_findings_tiles_filter_the_list_and_the_link_keeps_the_view(login_as, live_app, track_world, run_axe):
    page = login_as("audit_lead")
    problems = _watch(page)
    page.goto(f"{live_app}/grid/findings?view=past_due")
    title = f"Leavers keep access {track_world['tag']}"
    tiles = page.locator("#ncTiles")
    expect(tiles.get_by_role("button", name=re.compile("Past due"))).to_have_attribute("aria-pressed", "true")
    row = page.locator("#findingsList tr", has_text=title)
    expect(row).to_contain_text("F-001")
    expect(page.locator("#ncTileNote")).to_contain_text("Past due")
    tiles.get_by_role("button", name=re.compile("Closed this week")).click()
    expect(page).to_have_url(re.compile(r"/grid/findings\?view=closed_week$"))
    expect(row).to_have_count(0)
    page.locator("#ncTileNote").get_by_role("button", name="Show all").click()
    expect(page).to_have_url(re.compile(r"/grid/findings$"))
    expect(row).to_be_visible()
    assert _axe_in(page, run_axe, "#ncTiles") == []
    assert problems == [], problems


def test_a_finding_is_discussed_and_its_history_shows_who_did_what(login_as, live_app, track_world, run_axe):
    page = login_as("audit_lead")
    problems = _watch(page)
    page.goto(f"{live_app}/grid/findings")
    page.locator("#findingsList tr", has_text=f"Leavers keep access {track_world['tag']}").click()
    panel = page.locator("#ncDetailPanel")
    expect(panel).to_contain_text("F-001")
    panel.get_by_role("tab", name="Comments").click()
    expect(panel.locator("#ncPane-details")).to_be_hidden()
    panel.get_by_label("Add a comment").fill("Which HR system feeds leavers?")
    panel.get_by_role("button", name="Post comment").click()
    expect(panel.locator("#ncCommentsList")).to_contain_text("Which HR system feeds leavers?")
    panel.get_by_role("tab", name="History").click()
    expect(panel.locator("#ncHistoryList")).to_contain_text("Commented")
    assert _axe_in(page, run_axe, "#ncDetailPanel") == []
    assert problems == [], problems


def test_the_audit_page_shows_where_the_controls_stand_and_filters_them(login_as, live_app, track_world, run_axe):
    page = login_as("audit_lead")
    problems = _watch(page)
    page.goto(f"{live_app}/grid/audits/{track_world['audit']}?controls=no_files")
    panel = page.locator("#auditTracking")
    expect(panel.get_by_role("button", name=re.compile("Open with no files"))).to_have_attribute("aria-pressed", "true")
    empty = page.locator(f"[data-ctrl-row='{track_world['empty']}']")
    with_file = page.locator(f"[data-ctrl-row='{track_world['with_file']}']")
    expect(empty).to_be_visible()
    expect(with_file).to_be_hidden()
    expect(empty).to_contain_text("at least 40 days in this status")
    expect(panel.locator(".grid-track-table")).to_contain_text("E." + track_world["tag"])
    panel.get_by_role("button", name=re.compile("Rejected")).click()
    expect(page).to_have_url(re.compile(rf"/grid/audits/{track_world['audit']}\?controls=files_rejected$"))
    expect(with_file).to_be_visible()
    expect(empty).to_be_hidden()
    page.locator("#ctrlFilterNote").get_by_role("button", name="Show all controls").click()
    expect(empty).to_be_visible()
    assert _axe_in(page, run_axe, "#auditTracking") == []
    assert problems == [], problems


def test_a_reviewer_raises_a_finding_from_a_rejected_file(login_as, live_app, track_world):
    page = login_as("audit_lead")
    problems = _watch(page)
    page.goto(f"{live_app}/grid/audits/{track_world['audit']}")
    page.locator(f"[data-ctrl-row='{track_world['with_file']}']").click()
    page.get_by_role("button", name="Raise finding").click()
    form = page.locator(".modal-box form")
    expect(form.locator("input[name=title]")).to_have_value(re.compile("Evidence rejected for F\\." + track_world["tag"]))
    expect(form.locator("textarea[name=description]")).to_have_value(re.compile("Covers Q2, not Q3"))
    form.get_by_role("button", name="Create").click()
    expect(page.locator(".modal-box form")).to_have_count(0)
    row = track_world["db"].execute(
        "SELECT control_id, ref_no FROM grid_non_conformances WHERE audit_id=%s AND title LIKE 'Evidence rejected%%'",
        (track_world["audit"],)).fetchone()
    assert (row["control_id"], row["ref_no"]) == (track_world["with_file"], 2)
    assert problems == [], problems
