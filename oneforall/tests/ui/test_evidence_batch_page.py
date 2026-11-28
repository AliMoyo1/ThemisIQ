"""The staged browser queue uses an explicit filing scope and reports each result."""

from playwright.sync_api import expect
from docx import Document
import io

import database
import pytest


@pytest.fixture(autouse=True)
def _empty_staging(live_app):
    """Staged files now survive a reload (plan 22, C10), so one test's leftover would appear in the next test's queue."""
    db = database.get_db()
    try:
        db.execute("DELETE FROM evidence_staging")
        db.commit()
    finally:
        db.close()


def test_batch_upload_requires_review_and_files_one_document(login_as, live_app):
    page = login_as("compliance_manager")
    page.goto(f"{live_app}/evidence/batch/")
    expect(page.get_by_role("heading", name="Batch upload")).to_be_visible()
    expect(page.locator("#ebSummary")).to_contain_text("Choose files")
    page.locator("#ebFiles").set_input_files({
        "name": "Synthetic_Continuity_Test.txt", "mimeType": "text/plain",
        "buffer": b"Synthetic evidence for a disposable browser test."
    })
    expect(page.locator("#ebQueue .eb-row")).to_have_count(1)
    expect(page.locator("#ebUpload")).to_be_disabled()
    page.locator("#ebQueue select").first.select_option(index=1)
    page.get_by_label("Checked for filing").check()
    expect(page.locator("#ebUpload")).to_be_enabled()
    page.locator("#ebUpload").click()
    expect(page.locator("#ebQueue .eb-state")).to_contain_text("Filed in the Vault")


def test_a_staged_file_survives_a_reload_and_is_filed_from_the_server(login_as, live_app):
    page = login_as("compliance_manager")
    page.goto(f"{live_app}/evidence/batch/")
    expect(page.locator("#ebSummary")).to_contain_text("Choose files")
    page.locator("#ebFiles").set_input_files({
        "name": "Synthetic_Reload_Test.txt", "mimeType": "text/plain",
        "buffer": b"Synthetic evidence kept across a reload."
    })
    page.locator("#ebQueue select").first.select_option(index=1)
    expect(page.locator("#ebQueue .eb-state")).to_contain_text("Kept on the server")
    page.reload()
    expect(page.locator("#ebQueue .eb-row")).to_have_count(1)
    expect(page.locator("#ebQueue .eb-name")).to_contain_text("Synthetic_Reload_Test.txt")
    expect(page.locator("#ebQueue .eb-state")).to_contain_text("Kept on the server since")
    page.get_by_label("Checked for filing").check()
    page.locator("#ebUpload").click()
    expect(page.locator("#ebQueue .eb-state")).to_contain_text("Filed in the Vault")
    page.reload()
    expect(page.locator("#ebQueue .eb-row")).to_have_count(0)


def test_a_blocked_file_is_quarantined_and_cannot_be_filed(login_as, live_app):
    page = login_as("compliance_manager")
    page.goto(f"{live_app}/evidence/batch/")
    expect(page.locator("#ebSummary")).to_contain_text("Choose files")
    page.locator("#ebFiles").set_input_files({"name": "payload.html", "mimeType": "text/html", "buffer": b"<script>"})
    page.locator("#ebQueue select").first.select_option(index=1)
    expect(page.locator("#ebQueue .eb-state")).to_contain_text("Quarantined")
    page.locator("#ebQueue").get_by_role("button", name="Remove from queue").click()
    page.reload()
    expect(page.locator("#ebQueue .eb-row")).to_have_count(0)


def test_duplicate_in_batch_does_not_stop_later_files(login_as, live_app):
    page = login_as("compliance_manager")
    page.goto(f"{live_app}/evidence/batch/")
    expect(page.locator("#ebSummary")).to_contain_text("Choose files")
    page.locator("#ebFiles").set_input_files([
        {"name": "First.txt", "mimeType": "text/plain", "buffer": b"same synthetic batch bytes"},
        {"name": "Duplicate.txt", "mimeType": "text/plain", "buffer": b"same synthetic batch bytes"},
        {"name": "Third.txt", "mimeType": "text/plain", "buffer": b"third synthetic batch bytes"},
    ])
    expect(page.locator("#ebQueue .eb-row")).to_have_count(3)
    for row in page.locator("#ebQueue .eb-row").all():
        row.locator("select").first.select_option(index=1)
    for row in page.locator("#ebQueue .eb-row").all():
        row.get_by_label("Checked for filing").check()
    page.locator("#ebUpload").click()
    expect(page.locator("#ebQueue .eb-state[data-state=uploaded]")).to_have_count(2)
    expect(page.locator("#ebQueue .eb-state[data-state=duplicate]")).to_have_count(1)


def test_batch_checks_identical_bytes_before_filing(login_as, live_app):
    page = login_as("compliance_manager")
    page.goto(f"{live_app}/evidence/batch/")
    expect(page.locator("#ebSummary")).to_contain_text("Choose files")
    content = b"unique synthetic bytes for reviewed duplicate preview"
    page.locator("#ebFiles").set_input_files({
        "name": "Source.txt", "mimeType": "text/plain", "buffer": content
    })
    first = page.locator("#ebQueue .eb-row").first
    first.get_by_label("Filing scope").select_option(index=1)
    first.get_by_label("Checked for filing").check()
    page.locator("#ebUpload").click()
    expect(first.locator(".eb-state[data-state=uploaded]")).to_be_visible()

    page.locator("#ebFiles").set_input_files({
        "name": "Another name.txt", "mimeType": "text/plain", "buffer": content
    })
    second = page.locator("#ebQueue .eb-row").last
    second.get_by_label("Filing scope").select_option(index=1)
    second.get_by_role("button", name="Check identical file").click()
    expect(second.locator(".eb-state[data-state=duplicate]")).to_contain_text("Identical bytes")
    expect(second.get_by_role("link", name="Review the existing Vault file")).to_be_visible()
    second.get_by_label("Checked for filing").check()
    expect(page.locator("#ebUpload")).to_be_disabled()


def test_batch_extracts_reviewable_source_anchored_docx_suggestions(login_as, live_app):
    document = Document()
    document.core_properties.title = "Data Retention Policy"
    document.add_paragraph("Version: 3.0")
    document.add_paragraph("Review date: 2027-06-01")
    content = io.BytesIO(); document.save(content)
    page = login_as("compliance_manager")
    page.goto(f"{live_app}/evidence/batch/")
    expect(page.locator("#ebSummary")).to_contain_text("Choose files")
    page.locator("#ebFiles").set_input_files({
        "name": "old_template.docx", "mimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "buffer": content.getvalue()
    })
    page.get_by_label("Filing scope").select_option("")
    page.get_by_role("button", name="Extract suggestions").click()
    expect(page.locator("#ebQueue .eb-state")).to_contain_text("Choose a filing scope first")
    page.get_by_label("Filing scope").select_option(index=1)
    page.get_by_role("button", name="Extract suggestions").click()
    expect(page.locator("#ebQueue .eb-row input[type=text]").first).to_have_value("Data Retention Policy")
    expect(page.locator("#ebQueue .eb-row input[type=date]")).to_have_value("2027-06-01")
    expect(page.locator("#ebQueue .eb-note")).to_contain_text("version: 3.0")
    expect(page.locator("#ebQueue .eb-note")).to_contain_text("block 1")
    expect(page.locator("#ebUpload")).to_be_disabled()


def test_late_staging_response_cannot_restore_a_cleared_filing_scope(login_as, live_app):
    page = login_as("compliance_manager")
    page.goto(f"{live_app}/evidence/batch/")
    expect(page.locator("#ebSummary")).to_contain_text("Choose files")
    page.evaluate("""() => {
      const request = window.ApiClient.request.bind(window.ApiClient);
      window.ApiClient.request = (url, options) => {
        if (url === '/evidence/api/batch/staged' && options?.method === 'POST') {
          return new Promise((resolve, reject) => {
            request(url, options).then(result => { window.releaseStaging = () => resolve(result); }, reject);
          });
        }
        return request(url, options);
      };
    }""")
    page.locator("#ebFiles").set_input_files({
        "name": "stale-scope.txt", "mimeType": "text/plain", "buffer": b"synthetic scope switch"
    })
    scope = page.get_by_label("Filing scope")
    if not scope.input_value():
        scope.select_option(index=1)
    page.wait_for_function("() => typeof window.releaseStaging === 'function'")
    scope.select_option("")
    expect(page.locator("#ebQueue .eb-state")).to_contain_text("Choose a filing scope first")
    with page.expect_response(lambda response: "/evidence/api/batch/staged/" in response.url
                              and response.url.endswith("/discard") and response.request.method == "POST"):
        page.evaluate("() => window.releaseStaging()")
    expect(page.locator("#ebQueue .eb-state")).to_contain_text("Choose a filing scope first")
    page.reload()
    expect(page.locator("#ebQueue .eb-row")).to_have_count(0)


def test_batch_control_suggestion_is_selected_and_linked_pending(login_as, live_app):
    import database

    db = database.get_db()
    try:
        db.execute("INSERT INTO frameworks(name,is_active) VALUES('Synthetic Browser Batch Framework',1)")
        framework_id = db.execute("SELECT id FROM frameworks WHERE name='Synthetic Browser Batch Framework'").fetchone()[0]
        db.execute("INSERT INTO controls(framework_id,ref,name) VALUES(%s,'BATCH.9.2','Synthetic browser review')",
                   (framework_id,))
        control_id = db.execute("SELECT id FROM controls WHERE ref='BATCH.9.2'").fetchone()[0]
        db.commit()
    finally:
        db.close()
    document = Document()
    document.add_paragraph("BATCH.9.2 is referenced for a synthetic browser test.")
    content = io.BytesIO(); document.save(content)
    page = login_as("compliance_manager")
    page.goto(f"{live_app}/evidence/batch/")
    expect(page.locator("#ebSummary")).to_contain_text("Choose files")
    page.locator("#ebFiles").set_input_files({
        "name": "synthetic_batch.docx",
        "mimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "buffer": content.getvalue(),
    })
    row = page.locator("#ebQueue .eb-row").first
    row.get_by_label("Filing scope").select_option(index=1)
    row.get_by_role("button", name="Extract suggestions").click()
    expect(row.locator(".eb-compare")).to_contain_text("BATCH.9.2")
    expect(page.locator("#ebUpload")).to_be_disabled()
    row.get_by_label("Filing scope").select_option("")
    expect(row.locator(".eb-compare")).to_have_count(0)
    row.get_by_label("Filing scope").select_option(index=1)
    row.get_by_role("button", name="Extract suggestions").click()
    expect(row.locator(".eb-compare")).to_contain_text("BATCH.9.2")
    row.get_by_label("Synthetic Browser Batch Framework · BATCH.9.2 · Synthetic browser review").check()
    row.get_by_label("Checked for filing").check()
    with page.expect_response(lambda response: response.url.endswith("/evidence/api/items") and
                              response.request.method == "POST") as uploaded:
        page.locator("#ebUpload").click()
    evidence_id = uploaded.value.json()["id"]
    expect(row.locator(".eb-state")).to_contain_text("1 of 1 selected control links created as pending")
    expect(row.get_by_role("link", name="Review the filed item and pending links")).to_have_attribute(
        "href", f"/evidence/?open=item:{evidence_id}")
    db = database.get_db()
    try:
        link = db.execute("SELECT review_status FROM evidence_links WHERE evidence_id=%s AND module='aria' "
                          "AND entity_type='control' AND entity_id=%s AND deleted_at IS NULL",
                          (evidence_id, control_id)).fetchone()
        assert link is not None
        assert link["review_status"] in (None, "pending")
    finally:
        db.close()


def test_batch_rejects_invalid_pdf_without_claiming_extraction(login_as, live_app):
    page = login_as("compliance_manager")
    page.goto(f"{live_app}/evidence/batch/")
    expect(page.locator("#ebSummary")).to_contain_text("Choose files")
    page.locator("#ebFiles").set_input_files({
        "name": "fake.pdf", "mimeType": "application/pdf", "buffer": b"not a PDF"
    })
    page.get_by_label("Filing scope").select_option(index=1)
    page.get_by_role("button", name="Extract suggestions").click()
    expect(page.locator("#ebQueue .eb-state")).to_contain_text("PDF file signature is invalid")
    expect(page.locator("#ebQueue input[type=text]").first).to_have_value("fake")
    expect(page.locator("#ebUpload")).to_be_disabled()


def test_batch_extract_rejects_foreign_filing_scope_before_parsing(login_as, live_app):
    page = login_as("compliance_manager")
    response = page.request.post(f"{live_app}/evidence/api/batch/suggest", multipart={
        "file": {"name": "invalid.pdf", "mimeType": "application/pdf", "buffer": b"not a PDF"},
        "filing_scope": "unit:999999",
    })
    assert response.status == 404


def test_batch_new_version_requires_current_record_check_and_keeps_scope(login_as, live_app):
    page = login_as("compliance_manager")
    page.goto(f"{live_app}/evidence/batch/")
    expect(page.locator("#ebSummary")).to_contain_text("Choose files")
    page.locator("#ebFiles").set_input_files({
        "name": "Original.txt", "mimeType": "text/plain", "buffer": b"Original synthetic policy version"
    })
    first = page.locator("#ebQueue .eb-row").first
    first.get_by_label("Filing scope").select_option(index=1)
    first.get_by_label("Checked for filing").check()
    with page.expect_response(lambda response: response.url.endswith("/evidence/api/items") and
                              response.request.method == "POST") as uploaded:
        page.locator("#ebUpload").click()
    original_id = uploaded.value.json()["id"]
    expect(first.locator(".eb-state")).to_contain_text("Filed in the Vault")

    page.locator("#ebFiles").set_input_files({
        "name": "Updated.txt", "mimeType": "text/plain", "buffer": b"Updated synthetic policy version"
    })
    second = page.locator("#ebQueue .eb-row").last
    second.get_by_label("Filing scope").select_option(index=1)
    second.get_by_label("File as").select_option("replace")
    second.get_by_label("Find current Vault document").fill("Original")
    second.get_by_label("Checked for filing").check()
    expect(page.locator("#ebUpload")).to_be_disabled()
    second.get_by_role("button", name="Find documents").click()
    expect(second.locator(".eb-matches button")).to_have_count(1)
    second.locator(".eb-matches button").click()
    expect(second.locator(".eb-state")).to_contain_text("Checked:")
    expect(second.locator("a.eb-note")).to_have_attribute("href", f"/evidence/?open=item:{original_id}")
    expect(second.locator(".eb-compare")).to_contain_text("Original.txt → Updated.txt")
    expect(second.locator(".eb-compare")).to_contain_text("compares metadata only")
    expect(page.locator("#ebUpload")).to_be_disabled()
    second.get_by_label("Checked for filing").check()
    second.get_by_role("button", name="Find documents").click()
    expect(page.locator("#ebUpload")).to_be_disabled()
    second.locator(".eb-matches button").click()
    second.get_by_label("Checked for filing").check()
    with page.expect_response(lambda response: response.url.endswith("/evidence/api/items") and
                              response.request.method == "POST") as revised:
        page.locator("#ebUpload").click()
    assert revised.value.json()["version"] == 2
    expect(second.locator(".eb-state")).to_contain_text("New version filed")
