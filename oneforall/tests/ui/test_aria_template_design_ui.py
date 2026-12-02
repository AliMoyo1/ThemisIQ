"""The Templates page shows a template's design and lets anyone who builds policies pick its logo from the
organization's logo library, under the strict script and style policy. There is no approval step
(plans/2026-11-aria-template-build-ledger.md, rework 2026-11-30)."""
import io
import json

import pytest

import database
from modules.aria import policy_template_service as tpl_svc
from tests.aria_template_helpers import DESIGN_PROFILE


@pytest.fixture(autouse=True)
def _empty_library(synthetic_tenant):
    """The synthetic organization lives for the whole session; each test starts with an empty logo library, since
    the logo files of an earlier test were in that test's own folder."""
    db = database.get_db()
    try:
        db.execute("DELETE FROM aria_logos WHERE org_id=%s", (synthetic_tenant["org_id"],))
        db.commit()
    finally:
        db.close()


def _png(colour=(138, 108, 49, 255)) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGBA", (300, 90), colour).save(buf, format="PNG")
    return buf.getvalue()


def _template(synthetic_tenant, name, uploader, ready=True):
    db = database.get_db()
    try:
        if ready:
            cols = tpl_svc.design_columns(db, None, None, {"id": 1}, name, DESIGN_PROFILE, [], [])
            cols["profile_issues_json"] = json.dumps([{"code": "IMAGES", "count": 2}])
        else:
            cols = {"design_state": None, "profile_json": None, "profile_sha256": None, "profile_issues_json": None}
        db.execute(
            "INSERT INTO aria_doc_templates (name, file_path, file_name, org_id, created_by, design_state, "
            "profile_json, profile_sha256, profile_issues_json) VALUES (%s,'ui.docx','ui.docx',%s,%s,%s,%s,%s,%s)",
            (name, synthetic_tenant["org_id"], synthetic_tenant["users"][uploader]["user_id"], cols["design_state"],
             cols["profile_json"], cols["profile_sha256"], cols["profile_issues_json"]),
        )
        db.commit()
        return db.execute("SELECT id FROM aria_doc_templates WHERE name=%s", (name,)).fetchone()["id"]
    finally:
        db.close()


def _library_logo(synthetic_tenant, tmp_path, name, colour=(138, 108, 49, 255)) -> dict:
    db = database.get_db()
    try:
        logo = tpl_svc.add_logo(db, tmp_path, synthetic_tenant["org_id"], {"id": None}, _png(colour), name)
        db.commit()
        return logo
    finally:
        db.close()


def test_the_uploader_picks_an_organization_logo_for_a_ready_template(login_as, live_app, synthetic_tenant, tmp_path,
                                                                      monkeypatch):
    import modules.aria.routes as aria_routes
    monkeypatch.setattr(aria_routes, "ARIA_TEMPLATE_DIR", tmp_path)
    logo = _library_logo(synthetic_tenant, tmp_path, "UI main logo")
    tid = _template(synthetic_tenant, "UI ready template", "policy_author")
    page = login_as("policy_author")
    response = page.goto(f"{live_app}/aria/templates")
    assert response.status == 200
    policy = response.headers["content-security-policy"]
    assert "script-src-attr 'none'" in policy and "style-src-attr 'none'" in policy
    assert page.locator('script[src^="/static/js/aria_templates.js"]').count() == 1
    assert page.locator("script:not([src]), [onclick], [onchange], [onsubmit]").count() == 0
    card = page.locator(".card", has_text="UI ready template")
    assert "Ready to use" in card.inner_text()
    library = page.locator("#tplLibrary")
    library_image = library.locator(f'img[src="/aria/api/logos/{logo["sha256"]}.png"]')
    page.wait_for_function("img => img.complete && img.naturalWidth > 0", arg=library_image.element_handle())

    page.locator(f'.js-review-template[data-template-id="{tid}"]').click()
    body = page.locator("#tplReviewBody")
    body.get_by_text("Text styles").wait_for()
    assert "Calibri" in body.inner_text()
    assert "Pictures other than the chosen logo" in body.inner_text()
    assert body.get_by_role("button", name="Approve design").count() == 0
    swatch = body.locator(".tpl-swatch").first
    assert swatch.evaluate("node => getComputedStyle(node).backgroundColor") != "rgba(0, 0, 0, 0)"

    body.locator(f'input[name="tplLogoChoice"][value="{logo["sha256"]}"]').check()
    with page.expect_response(f"**/aria/api/templates/{tid}/logo") as saved:
        body.get_by_role("button", name="Save logo").click()
    assert saved.value.status == 200, saved.value.text()
    body.get_by_text("Chosen: shown in the header and cover.").wait_for()
    db = database.get_db()
    try:
        row = db.execute("SELECT profile_json FROM aria_doc_templates WHERE id=%s", (tid,)).fetchone()
    finally:
        db.close()
    assert json.loads(row["profile_json"])["logo"]["sha256"] == logo["sha256"]
    assert not page.console_errors


def test_a_policy_author_uploads_and_removes_a_library_logo(login_as, live_app, synthetic_tenant, tmp_path,
                                                            monkeypatch):
    import modules.aria.routes as aria_routes
    monkeypatch.setattr(aria_routes, "ARIA_TEMPLATE_DIR", tmp_path)
    page = login_as("policy_author")
    page.goto(f"{live_app}/aria/templates")
    library = page.locator("#tplLibrary")
    library.locator("#tplLogoFile").set_input_files(
        files=[{"name": "brand.png", "mimeType": "image/png", "buffer": _png((20, 40, 60, 255))}])
    library.locator("#tplLogoName").fill("UI uploaded logo")
    with page.expect_response("**/aria/api/logos") as sent:
        library.get_by_role("button", name="Upload logo").click()
    assert sent.value.status == 201, sent.value.text()
    page.wait_for_load_state("load")
    item = page.locator(".tpl-library-item", has_text="UI uploaded logo")
    item.wait_for()

    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response(lambda r: "/aria/api/logos/" in r.url and r.request.method == "DELETE") as removed:
        item.get_by_role("button", name="Remove").click()
    assert removed.value.status == 200, removed.value.text()
    page.wait_for_function("() => !document.body.textContent.includes('UI uploaded logo')")
    assert not page.console_errors


def test_someone_who_cannot_build_policies_sees_the_design_without_changing_it(login_as, live_app, synthetic_tenant,
                                                                              tmp_path, monkeypatch):
    import modules.aria.routes as aria_routes
    monkeypatch.setattr(aria_routes, "ARIA_TEMPLATE_DIR", tmp_path)
    _library_logo(synthetic_tenant, tmp_path, "UI read-only logo", (5, 5, 5, 255))
    tid = _template(synthetic_tenant, "UI read-only template", "policy_author")
    page = login_as("policy_approver")
    page.goto(f"{live_app}/aria/templates")
    assert page.locator("#tplLogoForm").count() == 0
    assert page.locator(".js-remove-logo").count() == 0
    page.locator(f'.js-review-template[data-template-id="{tid}"]').click()
    body = page.locator("#tplReviewBody")
    body.get_by_text("No logo selected.", exact=False).wait_for()
    assert body.get_by_role("button", name="Save logo").count() == 0
    assert not page.console_errors


def test_an_old_template_offers_to_read_its_design(login_as, live_app, synthetic_tenant):
    tid = _template(synthetic_tenant, "UI legacy", "policy_author", ready=False)
    page = login_as("policy_author")
    page.goto(f"{live_app}/aria/templates")
    assert "Design read on first use" in page.locator(".card", has_text="UI legacy").inner_text()
    page.locator(f'.js-review-template[data-template-id="{tid}"]').click()
    page.locator("#tplReviewBody").get_by_role("button", name="Read design").wait_for()
    assert not page.console_errors
