"""
ARIA template design profiles (plans/2026-11-aria-template-build-ledger.md).

The incident: a sample template whose cover said "ISO 42001" put that heading into a PCI DSS document, because the old
merger kept the template's body. Now only the template's look is read (in the isolated worker), a reviewer who did not
upload it approves the look against a preview, and documents are rendered fresh from the draft's own content.
"""
import asyncio
import io
import json
import struct
import types
import zipfile

import pytest
from docx import Document as DocxDocument
from docx.shared import Pt, RGBColor

from modules.aria import policy_docx_validation as validation
from modules.aria import policy_extract_protocol as protocol
from modules.aria import policy_template_profile as tp
from modules.aria import policy_template_service as tpl_svc
from modules.aria import policy_workflow_service as svc
from modules.aria import policy_storage as storage
from modules.aria.policy_design_renderer import document_text, render_policy, residue_issues
from tests.test_aria_policy_build import (  # noqa: F401  (fixtures)
    _isolated_storage, actor, draft, mock_conversion, template,
)


def _iso_sample() -> bytes:
    """A sample template whose every visible part names ISO 42001, with a distinctive heading colour."""
    doc = DocxDocument()
    doc.styles["Heading 1"].font.color.rgb = RGBColor(0x8A, 0x6C, 0x31)
    doc.styles["Heading 1"].font.name = "Georgia"
    doc.styles["Normal"].font.size = Pt(10.5)
    doc.add_heading("ISO 42001 ARTIFICIAL INTELLIGENCE MANAGEMENT POLICY", 0)
    doc.add_heading("1. ISO 42001 purpose", 1)
    table = doc.add_table(rows=2, cols=2, style="Table Grid")
    table.cell(0, 0).text = "Reference: ISO 42001"
    doc.sections[0].header.paragraphs[0].text = "ISO 42001 controlled copy"
    doc.sections[0].footer.paragraphs[0].text = "ISO 42001"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _rewrite(payload: bytes, extra: dict) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(payload)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            dst.writestr(info, extra.pop(info.filename, src.read(info)))
        for name, data in extra.items():
            dst.writestr(name, data)
    return out.getvalue()


# ── Extraction: the look and nothing else ────────────────────────────────────────────────────────────────────────

def test_profile_holds_the_look_and_no_sample_text():
    result = tp.extract_profile(_iso_sample())
    dumped = json.dumps(result)
    assert "42001" not in dumped and "ARTIFICIAL" not in dumped and "controlled copy" not in dumped
    profile = result["profile"]
    assert profile["roles"]["heading_1"]["color"] == "8A6C31"
    assert profile["roles"]["heading_1"]["font"] == "Georgia"
    assert profile["roles"]["body"]["size_half_points"] == 21
    assert profile["header"]["show_title"] is True
    assert tp.validate_profile(profile) is profile


def test_extraction_is_deterministic():
    sample = _iso_sample()
    first, second = tp.extract_profile(sample), tp.extract_profile(sample)
    assert tp.profile_sha256(first["profile"]) == tp.profile_sha256(second["profile"])
    assert first["issues"] == second["issues"]


def test_profile_validator_refuses_anything_outside_the_schema():
    profile = tp.extract_profile(_iso_sample())["profile"]
    for bad in (
        {**profile, "sample_text": "ISO 42001"},
        {**profile, "roles": {**profile["roles"], "body": {"font": "<script>"}}},
        {**profile, "roles": {"body": {"color": "red"}}},
        {**profile, "page": {**profile["page"], "width_twips": 10**9}},
        {**profile, "roles": {"body": {"size_half_points": True}}},
    ):
        with pytest.raises(tp.ProfileError):
            tp.validate_profile(bad)


def test_a_linked_picture_or_remote_template_is_refused():
    rels = ('<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/'
            'package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships/attachedTemplate" Target="https://attacker.example/t.dotm" '
            'TargetMode="External"/></Relationships>')
    payload = _rewrite(_iso_sample(), {"word/_rels/settings.xml.rels": rels})
    with pytest.raises(validation.DocxValidationError) as exc:
        tp.extract_profile(payload)
    assert exc.value.code == "EXTERNAL_RELATIONSHIP"


def test_an_ordinary_hyperlink_is_allowed():
    rels = ('<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/'
            'package/2006/relationships"><Relationship Id="r9" Type="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships/hyperlink" Target="https://example.test/" TargetMode="External"/>'
            '</Relationships>')
    payload = _rewrite(_iso_sample(), {"word/_rels/footnotes.xml.rels": rels})
    assert tp.extract_profile(payload)["profile"]


def test_duplicate_archive_names_are_refused_everywhere():
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(_iso_sample())) as src, zipfile.ZipFile(out, "w") as dst:
        for info in src.infolist():
            dst.writestr(info, src.read(info))
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            dst.writestr("word/document.xml", b"<w:document/>")
    out.seek(0)
    with pytest.raises(validation.DocxValidationError):
        validation.validate_docx_stream(out, "t.docx")


# ── Worker protocol ──────────────────────────────────────────────────────────────────────────────────────────────

def _serve(header: dict, payload: bytes):
    raw = json.dumps(header).encode()
    request = io.BytesIO(struct.pack("!I", len(raw)) + raw + payload)
    response = io.BytesIO()
    code = protocol.serve_once(request, response)
    data = response.getvalue()
    return code, (json.loads(data[4:]) if data else None)


def test_worker_returns_a_style_profile_and_a_parse_request_is_unchanged():
    sample = _iso_sample()
    code, result = _serve({"version": 1, "extension": ".docx", "filename": "t.docx", "size": len(sample),
                           "operation": "style_profile"}, sample)
    assert code == 0 and protocol.check_result(result, "style_profile")["profile"]
    assert "42001" not in json.dumps(result)
    code, result = _serve({"version": 1, "extension": ".docx", "filename": "t.docx", "size": len(sample)}, sample)
    assert code == 0 and isinstance(result["spans"], list)


def test_worker_rejection_carries_a_code_and_no_document_text():
    rels = ('<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
            'relationships"><Relationship Id="r1" Type="x/image" Target="http://tracker.example/p.png" '
            'TargetMode="External"/></Relationships>')
    payload = _rewrite(_iso_sample(), {"word/_rels/document.xml.rels": rels})
    code, result = _serve({"version": 1, "extension": ".docx", "filename": "t.docx", "size": len(payload),
                           "operation": "style_profile"}, payload)
    assert code == 0 and result == {"error": "invalid_document", "code": "EXTERNAL_RELATIONSHIP"}
    with pytest.raises(protocol.ExtractionRejected) as exc:
        protocol.check_result(result, "style_profile")
    assert exc.value.code == "EXTERNAL_RELATIONSHIP"


def test_style_profile_is_docx_only_and_unknown_operations_are_refused():
    code, _ = _serve({"version": 1, "extension": ".pdf", "filename": "t.pdf", "size": 10,
                      "operation": "style_profile"}, b"%PDF-1.4 x")
    assert code == 2
    code, _ = _serve({"version": 1, "extension": ".docx", "filename": "t.docx", "size": 4,
                      "operation": "run_shell"}, b"PK\x03\x04")
    assert code == 2


# ── Renderer: every word from the draft ──────────────────────────────────────────────────────────────────────────

def test_pci_document_with_an_iso_42001_sample_design_has_no_iso_42001_text():
    profile = tp.extract_profile(_iso_sample())["profile"]
    document, issues = render_policy("# 1. Purpose\nProtect cardholder data.\n", profile, {
        "title": "Cardholder Data Policy", "doc_id": "POL-0042", "version": "1.0",
        "framework_label": "PCI DSS v4.0", "org_name": "Econet Group"})
    text = document_text(document)
    assert issues == []
    assert "42001" not in text
    assert "PCI DSS v4.0" in text and "Cardholder Data Policy" in text and "POL-0042" in text
    assert document.styles["Heading 1"].font.color.rgb == RGBColor(0x8A, 0x6C, 0x31)
    assert document.styles["Heading 1"].font.name == "Georgia"


def test_residue_gate_refuses_an_unchosen_framework_outside_the_body_and_allows_the_body_to_discuss_one():
    doc = DocxDocument()
    doc.add_paragraph("ISO 42001 controlled copy")
    assert residue_issues(doc, chosen_text="PCI DSS", body_text="", known_labels=["ISO 42001"])[0]["code"] \
        == "STALE_SAMPLE_TEXT"
    assert residue_issues(doc, chosen_text="PCI DSS", body_text="Maps to ISO 42001 clause 6.",
                          known_labels=["ISO 42001"]) == []


def test_missing_governed_fields_block_and_are_never_invented():
    profile = tp.extract_profile(_iso_sample())["profile"]
    document, issues = render_policy("Body", profile, {"title": "", "doc_id": "", "version": "1.0"})
    assert {i["field"] for i in issues} == {"Title", "Document ID"}
    assert all(i["blocking"] for i in issues)
    assert "Approver" not in document_text(document)


# ── Build: approved design only, pinned in the build ─────────────────────────────────────────────────────────────

def test_build_uses_the_approved_design_and_pins_its_snapshot(test_db, actor, draft, template, mock_conversion):
    profile = tp.extract_profile(_iso_sample())["profile"]
    test_db.execute("UPDATE aria_doc_templates SET profile_json=%s, profile_sha256=%s WHERE id=%s",
                    (tp.canonical(profile), tp.profile_sha256(profile), template))
    test_db.commit()
    result = svc.build_draft(test_db, actor, draft["id"], template, draft["lock_version"])
    branded = DocxDocument(str(storage.resolve_stored_path(result["branded_path"])))
    text = document_text(branded)
    assert "42001" not in text and "ISO 27001" in text and "Some body content." in text
    snapshot = storage.resolve_stored_path(result["template_snapshot_path"])
    assert snapshot.read_text(encoding="ascii") == tp.canonical(profile)
    assert result["template_sha256"].startswith(f"profile:{tp.profile_sha256(profile)}:renderer:")


@pytest.mark.parametrize("state", [None, "needs_review", "rejected"])
def test_build_refuses_a_design_that_is_not_approved(test_db, actor, draft, template, mock_conversion, state):
    test_db.execute("UPDATE aria_doc_templates SET design_state=%s WHERE id=%s", (state, template))
    test_db.commit()
    with pytest.raises(svc.InvalidTemplateError):
        svc.build_draft(test_db, actor, draft["id"], template, draft["lock_version"])
    assert mock_conversion["calls"] == 0


def test_build_refuses_a_design_changed_after_approval(test_db, actor, draft, template, mock_conversion):
    row = test_db.execute("SELECT profile_json FROM aria_doc_templates WHERE id=%s", (template,)).fetchone()
    changed = json.loads(row["profile_json"])
    changed["roles"]["body"]["size_half_points"] = 40
    test_db.execute("UPDATE aria_doc_templates SET profile_json=%s WHERE id=%s", (tp.canonical(changed), template))
    test_db.commit()
    with pytest.raises(svc.InvalidTemplateError) as exc:
        svc.build_draft(test_db, actor, draft["id"], template, draft["lock_version"])
    assert "changed after approval" in exc.value.message


# ── Review ───────────────────────────────────────────────────────────────────────────────────────────────────────

def _waiting(test_db, created_by=1):
    profile = tp.extract_profile(_iso_sample())["profile"]
    cols = tpl_svc.design_columns(profile, [])
    test_db.execute(
        "INSERT INTO aria_doc_templates (name, file_path, file_name, org_id, created_by, design_state, profile_json, "
        "profile_sha256, profile_issues_json, preview_sha256) VALUES ('W','w.docx','w.docx',1,%s,%s,%s,%s,%s,'abc')",
        (created_by, cols["design_state"], cols["profile_json"], cols["profile_sha256"], cols["profile_issues_json"]),
    )
    test_db.commit()
    return dict(test_db.execute("SELECT * FROM aria_doc_templates WHERE name='W'").fetchone())


def test_the_uploader_cannot_approve_their_own_design(test_db, actor):
    row = _waiting(test_db, created_by=actor["id"])
    with pytest.raises(tpl_svc.TemplateDesignError) as exc:
        tpl_svc.decide(test_db, row, actor, "approve", "abc", "")
    assert exc.value.status == 403


def test_a_decision_must_name_the_current_preview_and_a_rejection_needs_a_reason(test_db, actor):
    test_db.execute("INSERT INTO users (id, username, email, full_name, password_hash, org_id) "
                    "VALUES (2,'rev','rev@x.test','Reviewer','x',1)")
    test_db.commit()
    reviewer = {**actor, "id": 2}
    row = _waiting(test_db, created_by=actor["id"])
    with pytest.raises(tpl_svc.TemplateDesignError) as exc:
        tpl_svc.decide(test_db, row, reviewer, "approve", "stale", "")
    assert exc.value.status == 409
    with pytest.raises(tpl_svc.TemplateDesignError) as exc:
        tpl_svc.decide(test_db, row, reviewer, "reject", "abc", " ")
    assert exc.value.status == 400
    tpl_svc.decide(test_db, row, reviewer, "approve", "abc", "")
    test_db.commit()
    stored = test_db.execute("SELECT design_state, reviewed_by FROM aria_doc_templates WHERE id=%s",
                             (row["id"],)).fetchone()
    assert (stored["design_state"], stored["reviewed_by"]) == ("approved", 2)
    with pytest.raises(tpl_svc.TemplateDesignError) as exc:
        tpl_svc.decide(test_db, row | {"design_state": "approved"}, reviewer, "reject", "abc", "late")
    assert exc.value.status == 409


def test_design_payload_shows_no_paths_or_sample_text(test_db, actor):
    payload = tpl_svc.design_payload(_waiting(test_db, created_by=actor["id"]))
    dumped = json.dumps(payload)
    assert "w.docx" not in dumped and "42001" not in dumped and "file_path" not in payload


# ── Upload route, end to end through the local isolated worker ───────────────────────────────────────────────────

def test_upload_reads_the_design_in_the_worker_and_waits_for_review(test_db, tmp_path, monkeypatch, actor):
    import modules.aria.policy_intake as intake
    import modules.aria.routes as aria_routes
    from starlette.datastructures import UploadFile
    monkeypatch.setattr(intake, "_requires_remote_worker", lambda: False)
    monkeypatch.setattr(aria_routes, "ARIA_TEMPLATE_DIR", tmp_path)
    request = types.SimpleNamespace(state=types.SimpleNamespace(user={**actor, "username": "a"}),
                                    url=types.SimpleNamespace(path="/aria/api/templates"))
    route = getattr(aria_routes.api_templates_upload, "__wrapped__", aria_routes.api_templates_upload)
    response = asyncio.run(route(request, file=UploadFile(file=io.BytesIO(_iso_sample()), filename="iso.docx"),
                                 name="ISO look", description="", doc_type="Policy", is_default="0"))
    assert response.status_code == 201, response.body
    row = test_db.execute("SELECT * FROM aria_doc_templates WHERE name='ISO look'").fetchone()
    assert row["design_state"] == "needs_review" and row["file_sha256"]
    assert "42001" not in row["profile_json"]


def test_upload_of_a_linked_template_is_refused_and_leaves_nothing_behind(test_db, tmp_path, monkeypatch, actor):
    import modules.aria.policy_intake as intake
    import modules.aria.routes as aria_routes
    from starlette.datastructures import UploadFile
    monkeypatch.setattr(intake, "_requires_remote_worker", lambda: False)
    monkeypatch.setattr(aria_routes, "ARIA_TEMPLATE_DIR", tmp_path)
    rels = ('<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
            'relationships"><Relationship Id="r1" Type="x/image" Target="http://tracker.example/p.png" '
            'TargetMode="External"/></Relationships>')
    payload = _rewrite(_iso_sample(), {"word/_rels/document.xml.rels": rels})
    request = types.SimpleNamespace(state=types.SimpleNamespace(user={**actor, "username": "a"}),
                                    url=types.SimpleNamespace(path="/aria/api/templates"))
    route = getattr(aria_routes.api_templates_upload, "__wrapped__", aria_routes.api_templates_upload)
    response = asyncio.run(route(request, file=UploadFile(file=io.BytesIO(payload), filename="l.docx"),
                                 name="Linked", description="", doc_type="Policy", is_default="0"))
    assert response.status_code == 422
    assert "outside the file" in json.loads(response.body)["error"]
    assert not list(tmp_path.glob("*.docx"))
    assert test_db.execute("SELECT COUNT(*) FROM aria_doc_templates WHERE name='Linked'").fetchone()[0] == 0


def test_template_approval_is_its_own_capability():
    from core import rbac
    assert "aria.template.approve" in rbac.CAPABILITIES
    assert rbac.POLICY_AUTHOR not in rbac.CAPABILITIES["aria.template.approve"]
