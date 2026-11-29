"""The Templates page reviews a template's design under the strict script and style policy, and only someone other
than the uploader can approve it (plans/2026-11-aria-template-build-ledger.md)."""
import database
from modules.aria import policy_template_service as tpl_svc
from tests.aria_template_helpers import DESIGN_PROFILE


def _template(synthetic_tenant, name, uploader, state="needs_review"):
    cols = tpl_svc.design_columns(DESIGN_PROFILE, [{"code": "IMAGES", "count": 2}])
    db = database.get_db()
    try:
        db.execute(
            "INSERT INTO aria_doc_templates (name, file_path, file_name, org_id, created_by, design_state, "
            "profile_json, profile_sha256, profile_issues_json, preview_sha256, preview_path, logo_confirmed_at) "
            "VALUES (%s,'ui.docx','ui.docx',%s,%s,%s,%s,%s,%s,'ui-preview-hash','previews/none.pdf','2026-11-29')",
            (name, synthetic_tenant["org_id"], synthetic_tenant["users"][uploader]["user_id"], state,
             cols["profile_json"], cols["profile_sha256"], cols["profile_issues_json"]),
        )
        db.commit()
        return db.execute("SELECT id FROM aria_doc_templates WHERE name=%s", (name,)).fetchone()["id"]
    finally:
        db.close()


def test_a_reviewer_sees_the_design_and_approves_it_against_the_preview(login_as, live_app, synthetic_tenant):
    tid = _template(synthetic_tenant, "UI design review", "policy_author")
    page = login_as("policy_approver")
    response = page.goto(f"{live_app}/aria/templates")
    assert response.status == 200
    policy = response.headers["content-security-policy"]
    assert "script-src-attr 'none'" in policy and "style-src-attr 'none'" in policy
    assert page.locator('script[src^="/static/js/aria_templates.js"]').count() == 1
    assert page.locator("script:not([src]), [onclick], [onchange], [onsubmit]").count() == 0

    card_button = page.locator(f'.js-review-template[data-template-id="{tid}"]')
    assert card_button.inner_text().strip() == "Review design"
    card_button.click()
    body = page.locator("#tplReviewBody")
    body.get_by_text("Text styles").wait_for()
    assert "Calibri" in body.inner_text()
    assert "Pictures other than the chosen logo" in body.inner_text()
    swatch = body.locator(".tpl-swatch").first
    assert swatch.evaluate("node => getComputedStyle(node).backgroundColor") != "rgba(0, 0, 0, 0)"
    assert body.get_by_role("link", name="Download preview (PDF)").get_attribute("href") == \
        f"/aria/api/templates/{tid}/preview.pdf"

    body.get_by_role("button", name="Approve design").click()
    page.wait_for_load_state("load")
    page.locator(f'.js-review-template[data-template-id="{tid}"]').wait_for()
    page.wait_for_function(f"""() => [...document.querySelectorAll('.card')].some(c =>
        c.textContent.includes('UI design review') && c.textContent.includes('Design approved'))""")
    db = database.get_db()
    try:
        row = db.execute("SELECT design_state, reviewed_by FROM aria_doc_templates WHERE id=%s", (tid,)).fetchone()
    finally:
        db.close()
    assert row["design_state"] == "approved"
    assert row["reviewed_by"] == synthetic_tenant["users"]["policy_approver"]["user_id"]
    assert not page.console_errors


def test_the_uploader_is_told_someone_else_must_approve(login_as, live_app, synthetic_tenant):
    tid = _template(synthetic_tenant, "UI own upload", "compliance_manager")
    page = login_as("compliance_manager")
    page.goto(f"{live_app}/aria/templates")
    page.locator(f'.js-review-template[data-template-id="{tid}"]').click()
    body = page.locator("#tplReviewBody")
    body.get_by_text("someone else must approve").wait_for()
    assert body.get_by_role("button", name="Approve design").count() == 0
    assert not page.console_errors


def test_the_logo_is_chosen_confirmed_and_shown_before_approval(login_as, live_app, synthetic_tenant, tmp_path,
                                                                 monkeypatch):
    import io
    import json
    from PIL import Image
    import modules.aria.routes as aria_routes
    monkeypatch.setattr(aria_routes, "ARIA_TEMPLATE_DIR", tmp_path)
    buf = io.BytesIO()
    Image.new("RGBA", (300, 90), (138, 108, 49, 255)).save(buf, format="PNG")
    digest = tpl_svc.store_logo(tmp_path, buf.getvalue())
    tid = _template(synthetic_tenant, "UI logo choice", "policy_author")
    db = database.get_db()
    try:
        db.execute("UPDATE aria_doc_templates SET logo_confirmed_at=NULL, logo_candidates_json=%s WHERE id=%s",
                   (json.dumps([{"sha256": digest, "width_mm": 40, "placement": "header"}]), tid))
        db.commit()
    finally:
        db.close()
    page = login_as("policy_approver")
    page.goto(f"{live_app}/aria/templates")
    page.locator(f'.js-review-template[data-template-id="{tid}"]').click()
    body = page.locator("#tplReviewBody")
    body.get_by_text("before deciding").first.wait_for()
    assert body.get_by_role("button", name="Approve design").count() == 0
    image = body.locator(f'img[src$="/logos/{digest}.png"]').first
    image.wait_for()
    page.wait_for_function("img => img.complete && img.naturalWidth > 0", arg=image.element_handle())

    body.locator(f'input[name="tplLogoChoice"][value="{digest}"]').check()
    body.get_by_label("Our organization may use this logo in its documents").check()
    with page.expect_response(f"**/aria/api/templates/{tid}/logo") as saved:
        body.get_by_role("button", name="Save logo choice").click()
    assert saved.value.status == 200, saved.value.text()
    body.get_by_text("Chosen: shown in the header and cover.").wait_for()
    db = database.get_db()
    try:
        row = db.execute("SELECT profile_json, preview_sha256, logo_confirmed_by FROM aria_doc_templates WHERE id=%s",
                         (tid,)).fetchone()
    finally:
        db.close()
    assert json.loads(row["profile_json"])["logo"]["sha256"] == digest
    assert row["preview_sha256"] is None
    assert row["logo_confirmed_by"] == synthetic_tenant["users"]["policy_approver"]["user_id"]
    assert not page.console_errors


def test_an_old_template_offers_to_read_its_design(login_as, live_app, synthetic_tenant):
    tid = _template(synthetic_tenant, "UI legacy", "policy_author", state=None)
    db = database.get_db()
    try:
        db.execute("UPDATE aria_doc_templates SET profile_json=NULL, profile_sha256=NULL WHERE id=%s", (tid,))
        db.commit()
    finally:
        db.close()
    page = login_as("policy_author")
    page.goto(f"{live_app}/aria/templates")
    card_button = page.locator(f'.js-review-template[data-template-id="{tid}"]')
    assert card_button.inner_text().strip() == "Read design"
    card_button.click()
    page.locator("#tplReviewBody").get_by_role("button", name="Read design").wait_for()
    assert not page.console_errors
