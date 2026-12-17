"""Audit Phase 1 controls and heatmap in a real browser under the strict CSP."""
from playwright.sync_api import expect

from tests.ui.test_grid_audit_team_ui import _axe_in, _watch, team_world  # noqa: F401


def test_audit_heatmap_drills_to_exact_finding_and_bulk_assignment_works(login_as, live_app, team_world, run_axe):
    page = login_as("audit_lead")
    problems = _watch(page)
    audit_id = team_world["audit"]
    page.goto(f"{live_app}/grid/audits/{audit_id}")
    expect(page.get_by_role("link", name="Audit package")).to_have_attribute(
        "href", f"/grid/api/audits/{audit_id}/package")
    heatmap = page.locator("#auditFindingHeatmap")
    expect(heatmap).to_contain_text("Recorded findings: 1")
    heatmap.get_by_role("link", name="1 major findings at Open stage").click()
    expect(page).to_have_url(f"{live_app}/grid/findings?audit_id={audit_id}&severity=major&cap_status=Open")
    expect(page.locator("#findingsList")).to_contain_text(f"Leavers keep access {team_world['tag']}")
    page.goto(f"{live_app}/grid/audits/{audit_id}")
    page.get_by_role("button", name="Assign controls").click()
    page.locator("#bulkAssignee").select_option(str(team_world["employee"]))
    page.locator("#bulkSelected").select_option(str(team_world["control"]))
    page.locator(".modal-footer").get_by_role("button", name="Assign controls").click()
    expect(page.locator("#gridModal .modal-overlay")).to_have_count(0)
    assigned = team_world["db"].execute("SELECT assignee_id FROM grid_controls WHERE id=%s",
                                        (team_world["control"],)).fetchone()[0]
    assert assigned == team_world["employee"]
    assert _axe_in(page, run_axe, "#auditFindingHeatmap") == []
    assert problems == [], problems
