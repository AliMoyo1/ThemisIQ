"""
ARIA template design profiles (plans/2026-11-aria-template-build-ledger.md).

The incident: a sample template whose cover said "ISO 42001" put that heading into a PCI DSS document, because the old
merger kept the template's body. Now only the template's look (and its logo) is read, in the isolated worker, and
documents are rendered fresh from the draft's own content. Logos live in one library per organization.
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


# ── Build: the template's design only, pinned in the build ───────────────────────────────────────────────────────

def test_build_uses_the_design_and_pins_its_snapshot(test_db, actor, draft, template, mock_conversion):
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


def test_an_old_template_is_read_on_its_first_build(test_db, actor, draft, template, mock_conversion, monkeypatch):
    """No deploy step: a template uploaded before designs were read is read when someone first builds with it (D13)."""
    import modules.aria.policy_intake as intake
    import modules.aria.routes as aria_routes
    monkeypatch.setattr(intake, "_requires_remote_worker", lambda: False)
    (aria_routes.ARIA_TEMPLATE_DIR / "t1.docx").write_bytes(_sample_with_logo())
    test_db.execute("UPDATE aria_doc_templates SET design_state=NULL, profile_json=NULL, profile_sha256=NULL "
                    "WHERE id=%s", (template,))
    test_db.commit()
    result = svc.build_draft(test_db, actor, draft["id"], template, draft["lock_version"])
    row = test_db.execute("SELECT design_state, profile_json FROM aria_doc_templates WHERE id=%s",
                          (template,)).fetchone()
    assert row["design_state"] == "ready" and "42001" not in row["profile_json"]
    assert "logo" not in json.loads(row["profile_json"])
    assert test_db.execute("SELECT COUNT(*) FROM aria_logos WHERE org_id=%s", (actor["org_id"],)).fetchone()[0] == 2
    branded = DocxDocument(str(storage.resolve_stored_path(result["branded_path"])))
    assert "42001" not in document_text(branded)
    assert not branded.inline_shapes
    assert not branded.sections[0].header._element.xpath(".//pic:pic")


def test_build_refuses_a_damaged_design(test_db, actor, draft, template, mock_conversion):
    row = test_db.execute("SELECT profile_json FROM aria_doc_templates WHERE id=%s", (template,)).fetchone()
    changed = json.loads(row["profile_json"])
    changed["roles"]["body"]["size_half_points"] = 40
    test_db.execute("UPDATE aria_doc_templates SET profile_json=%s WHERE id=%s", (tp.canonical(changed), template))
    test_db.commit()
    with pytest.raises(svc.InvalidTemplateError) as exc:
        svc.build_draft(test_db, actor, draft["id"], template, draft["lock_version"])
    assert "damaged" in exc.value.message
    assert mock_conversion["calls"] == 0


# ── No approval chain (rework 2026-11-30) ────────────────────────────────────────────────────────────────────────

def test_there_is_no_template_approval():
    from core import rbac
    assert "aria.template.approve" not in rbac.CAPABILITIES
    assert not hasattr(tpl_svc, "decide")


def _ready(test_db, org_id=1, name="W"):
    profile = tp.extract_profile(_iso_sample())["profile"]
    cols = tpl_svc.design_columns(test_db, None, None, {"id": 1}, name, profile, [], [])
    test_db.execute(
        "INSERT INTO aria_doc_templates (name, file_path, file_name, org_id, created_by, design_state, profile_json, "
        "profile_sha256, profile_issues_json, preview_path, preview_sha256) "
        "VALUES (%s,'w.docx','w.docx',%s,1,%s,%s,%s,%s,'previews/old.pdf','old')",
        (name, org_id, cols["design_state"], cols["profile_json"], cols["profile_sha256"], cols["profile_issues_json"]),
    )
    test_db.commit()
    return dict(test_db.execute("SELECT * FROM aria_doc_templates WHERE name=%s", (name,)).fetchone())


def test_design_payload_shows_no_paths_or_sample_text(test_db, actor):
    payload = tpl_svc.design_payload(_ready(test_db))
    dumped = json.dumps(payload)
    assert "w.docx" not in dumped and "42001" not in dumped and "file_path" not in payload
    assert payload["design_state"] == "ready" and payload["has_preview"] is True


# ── Upload route, end to end through the local isolated worker ───────────────────────────────────────────────────

def _upload(actor, payload, name, tmp_path, monkeypatch):
    import modules.aria.policy_intake as intake
    import modules.aria.routes as aria_routes
    from starlette.datastructures import UploadFile
    monkeypatch.setattr(intake, "_requires_remote_worker", lambda: False)
    monkeypatch.setattr(aria_routes, "ARIA_TEMPLATE_DIR", tmp_path)
    request = types.SimpleNamespace(state=types.SimpleNamespace(user={**actor, "username": "a"}),
                                    url=types.SimpleNamespace(path="/aria/api/templates"))
    route = getattr(aria_routes.api_templates_upload, "__wrapped__", aria_routes.api_templates_upload)
    return asyncio.run(route(request, file=UploadFile(file=io.BytesIO(payload), filename=f"{name}.docx"),
                             name=name, description="", doc_type="Policy", is_default="0"))


def test_upload_makes_the_template_ready_and_files_unselected_images_in_the_library(test_db, tmp_path, monkeypatch, actor):
    response = _upload(actor, _sample_with_logo(), "ISO look", tmp_path, monkeypatch)
    assert response.status_code == 201, response.body
    assert json.loads(response.body)["design_state"] == "ready"
    row = test_db.execute("SELECT * FROM aria_doc_templates WHERE name='ISO look'").fetchone()
    assert row["design_state"] == "ready" and row["file_sha256"] and "42001" not in row["profile_json"]
    logos = tpl_svc.list_logos(test_db, actor["org_id"])
    assert [l["source"] for l in logos] == ["template", "template"]
    assert "logo" not in json.loads(row["profile_json"])
    assert tp.extract_profile(_sample_with_logo())["logos"][0]["sha256"] in [l["sha256"] for l in logos]


def test_sample_heading_inside_a_header_image_is_never_copied_without_selection(test_db, tmp_path, actor):
    from PIL import Image, ImageDraw
    from docx.shared import Mm

    picture = Image.new("RGB", (800, 180), "white")
    ImageDraw.Draw(picture).text((20, 60), "ISO 42001 AUDIT TEMPLATE", fill="black")
    png = io.BytesIO()
    picture.save(png, format="PNG")
    sample = DocxDocument()
    sample.sections[0].header.paragraphs[0].add_run().add_picture(io.BytesIO(png.getvalue()), width=Mm(40))
    sample.add_paragraph("Sample body")
    payload = io.BytesIO()
    sample.save(payload)
    extracted = tp.extract_profile(payload.getvalue())
    assert len(extracted["logos"]) == 1
    cols = tpl_svc.design_columns(test_db, tmp_path, actor["org_id"], actor, "Old audit template",
                                  extracted["profile"], extracted["issues"], tp.validate_logos(extracted["logos"]))
    profile = json.loads(cols["profile_json"])
    assert "logo" not in profile
    rendered, _ = render_policy("PCI DSS audit work", profile,
                                {"title": "PCI DSS Audit", "doc_id": "PCI-1", "version": "1.0"})
    assert not rendered.inline_shapes
    assert not rendered.sections[0].header._element.xpath(".//pic:pic")


def test_upload_of_a_linked_template_is_refused_and_leaves_nothing_behind(test_db, tmp_path, monkeypatch, actor):
    rels = ('<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
            'relationships"><Relationship Id="r1" Type="x/image" Target="http://tracker.example/p.png" '
            'TargetMode="External"/></Relationships>')
    payload = _rewrite(_iso_sample(), {"word/_rels/document.xml.rels": rels})
    response = _upload(actor, payload, "Linked", tmp_path, monkeypatch)
    assert response.status_code == 422
    assert "outside the file" in json.loads(response.body)["error"]
    assert not list(tmp_path.glob("*.docx"))
    assert test_db.execute("SELECT COUNT(*) FROM aria_doc_templates WHERE name='Linked'").fetchone()[0] == 0


def test_a_shared_template_carries_no_logo_and_adds_none_to_any_library(test_db, tmp_path, actor):
    sample = tp.extract_profile(_sample_with_logo())
    cols = tpl_svc.design_columns(test_db, tmp_path, None, actor, "Shared", sample["profile"], [],
                                  tp.validate_logos(sample["logos"]))
    assert "logo" not in json.loads(cols["profile_json"])
    assert test_db.execute("SELECT COUNT(*) FROM aria_logos").fetchone()[0] == 0


# ── Logos ────────────────────────────────────────────────────────────────────────────────────────────────────────

def _png(colour=(138, 108, 49, 255), size=(400, 120)) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGBA", size, colour).save(buf, format="PNG")
    return buf.getvalue()


def _sample_with_logo() -> bytes:
    from docx.shared import Mm
    doc = DocxDocument()
    doc.sections[0].header.paragraphs[0].add_run().add_picture(io.BytesIO(_png()), width=Mm(40))
    doc.add_paragraph().add_run().add_picture(io.BytesIO(_png((20, 40, 60, 255))), width=Mm(60))
    doc.add_heading("ISO 42001 POLICY", 0)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_logos_in_the_header_and_on_the_cover_come_back_as_clean_pngs_and_the_profile_names_none():
    result = tp.extract_profile(_sample_with_logo())
    assert [(l["placement"], l["width_mm"]) for l in result["logos"]] == [("header", 40), ("cover", 60)]
    checked = tp.validate_logos(result["logos"])
    assert all(png.startswith(b"\x89PNG") for _, png in checked)
    assert "logo" not in result["profile"]
    assert "42001" not in json.dumps(result)


def test_a_logo_whose_bytes_do_not_match_its_fingerprint_is_refused():
    logos = tp.extract_profile(_sample_with_logo())["logos"]
    logos[0] = {**logos[0], "sha256": "0" * 64}
    with pytest.raises(tp.ProfileError):
        tp.validate_logos(logos)


def test_a_vector_logo_is_reported_so_a_person_can_upload_one():
    payload = _sample_with_logo()
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        media = [n for n in archive.namelist() if n.startswith("word/media/")]
    tampered = _rewrite(payload, {name: b"\x01\x00\x00\x00 not a raster" for name in media})
    result = tp.extract_profile(tampered)
    assert result["logos"] == []
    assert {"code": "LOGO_UNSUPPORTED", "count": 2} in result["issues"]


def test_an_uploaded_logo_is_re_encoded_and_anything_else_refused(test_db, tmp_path, actor):
    from PIL import Image
    jpeg = io.BytesIO()
    Image.new("RGB", (300, 100), (10, 20, 30)).save(jpeg, format="JPEG")
    logo = tpl_svc.add_logo(test_db, tmp_path, actor["org_id"], actor, tp.normalize_logo(jpeg.getvalue()), "Main")
    assert logo["source"] == "uploaded" and logo["name"] == "Main"
    assert tpl_svc.load_logo(tmp_path, logo["sha256"]).startswith(b"\x89PNG")
    for bad in (b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"MZ\x90\x00", b""):
        with pytest.raises(tpl_svc.TemplateDesignError):
            tpl_svc.add_logo(test_db, tmp_path, actor["org_id"], actor, tp.normalize_logo(bad), "Bad")
    with pytest.raises(tpl_svc.TemplateDesignError) as exc:  # a person of no organization has no library
        tpl_svc.add_logo(test_db, tmp_path, None, actor, tp.normalize_logo(jpeg.getvalue()), "Main")
    assert exc.value.status == 400


def test_the_library_has_a_size_limit(test_db, tmp_path, actor, monkeypatch):
    monkeypatch.setattr(tpl_svc, "MAX_LIBRARY_LOGOS", 1)
    tpl_svc.add_logo(test_db, tmp_path, actor["org_id"], actor, _png(), "One")
    with pytest.raises(tpl_svc.TemplateDesignError) as exc:
        tpl_svc.add_logo(test_db, tmp_path, actor["org_id"], actor, _png((1, 2, 3, 255)), "Two")
    assert exc.value.status == 409


def test_a_logo_is_visible_only_to_its_organization(test_db, tmp_path, actor):
    test_db.execute("INSERT INTO organizations (id, name, slug) VALUES (2,'org2','org2')")
    logo = tpl_svc.add_logo(test_db, tmp_path, actor["org_id"], actor, _png(), "Main")
    assert tpl_svc.logo_visible(test_db, actor["org_id"], logo["sha256"])
    assert not tpl_svc.logo_visible(test_db, 2, logo["sha256"])
    assert not tpl_svc.logo_visible(test_db, None, logo["sha256"])
    assert tpl_svc.list_logos(test_db, 2) == []


def test_choosing_a_logo_takes_one_of_the_organizations_logos_and_clears_the_preview(test_db, tmp_path, actor):
    test_db.execute("INSERT INTO organizations (id, name, slug) VALUES (2,'org2','org2')")
    ours = tpl_svc.add_logo(test_db, tmp_path, actor["org_id"], actor, _png(), "Ours")
    theirs = tpl_svc.add_logo(test_db, tmp_path, 2, actor, _png((1, 2, 3, 255)), "Theirs")
    row = _ready(test_db)
    with pytest.raises(tpl_svc.TemplateDesignError) as exc:
        tpl_svc.choose_logo(test_db, row, theirs["sha256"], True, True)
    assert exc.value.status == 404
    with pytest.raises(tpl_svc.TemplateDesignError) as exc:
        tpl_svc.choose_logo(test_db, row, ours["sha256"], False, False)
    assert exc.value.status == 400
    profile = tpl_svc.choose_logo(test_db, row, ours["sha256"], True, False)
    test_db.commit()
    stored = dict(test_db.execute("SELECT * FROM aria_doc_templates WHERE id=%s", (row["id"],)).fetchone())
    assert profile["logo"] == {"sha256": ours["sha256"], "width_mm": 40, "header": True, "cover": False}
    assert stored["profile_sha256"] == tp.profile_sha256(profile) != row["profile_sha256"]
    assert stored["preview_sha256"] is None and stored["preview_path"] is None
    with pytest.raises(tpl_svc.TemplateDesignError) as exc:  # the row changed meanwhile
        tpl_svc.choose_logo(test_db, row, None, False, False)
    assert exc.value.status == 409


def test_a_shared_template_cannot_take_an_organizations_logo(test_db, tmp_path, actor):
    ours = tpl_svc.add_logo(test_db, tmp_path, actor["org_id"], actor, _png(), "Ours")
    row = _ready(test_db, org_id=None, name="Shared")
    with pytest.raises(tpl_svc.TemplateDesignError) as exc:
        tpl_svc.choose_logo(test_db, row, ours["sha256"], True, True)
    assert exc.value.status == 409


def test_removing_a_logo_takes_it_off_the_templates_that_use_it(test_db, tmp_path, actor):
    ours = tpl_svc.add_logo(test_db, tmp_path, actor["org_id"], actor, _png(), "Ours")
    row = _ready(test_db)
    tpl_svc.choose_logo(test_db, row, ours["sha256"], True, True)
    test_db.commit()
    with pytest.raises(tpl_svc.TemplateDesignError):  # another organization cannot remove it
        tpl_svc.remove_logo(test_db, 2, ours["id"])
    _, changed = tpl_svc.remove_logo(test_db, actor["org_id"], ours["id"])
    test_db.commit()
    stored = dict(test_db.execute("SELECT * FROM aria_doc_templates WHERE id=%s", (row["id"],)).fetchone())
    assert changed == 1 and "logo" not in json.loads(stored["profile_json"])
    assert stored["profile_sha256"] == tp.profile_sha256(json.loads(stored["profile_json"]))
    assert tpl_svc.list_logos(test_db, actor["org_id"]) == []
    assert not tpl_svc.logo_visible(test_db, actor["org_id"], ours["sha256"])
    assert tpl_svc.load_logo(tmp_path, ours["sha256"])  # the file stays for documents already built


def test_logo_routes_serve_the_picture_to_its_organization_only(test_db, tmp_path, monkeypatch, actor):
    import modules.aria.routes as aria_routes
    from fastapi import HTTPException
    from starlette.datastructures import UploadFile
    monkeypatch.setattr(aria_routes, "ARIA_TEMPLATE_DIR", tmp_path)
    unwrap = lambda f: getattr(f, "__wrapped__", f)
    req = lambda user: types.SimpleNamespace(state=types.SimpleNamespace(user={**user, "username": "a"}),
                                             url=types.SimpleNamespace(path="/aria/api/logos"))
    response = asyncio.run(unwrap(aria_routes.api_logos_upload)(
        req(actor), file=UploadFile(file=io.BytesIO(_png()), filename="brand.png"), name=""))
    assert response.status_code == 201, response.body
    logo = json.loads(response.body)["logo"]
    assert logo["name"] == "brand"
    image = asyncio.run(unwrap(aria_routes.api_logo_image)(req(actor), logo["sha256"]))
    assert image.status_code == 200 and image.body.startswith(b"\x89PNG")
    assert image.headers["cache-control"] == "private, no-store"
    with pytest.raises(HTTPException) as exc:
        asyncio.run(unwrap(aria_routes.api_logo_image)(req({**actor, "org_id": 2}), logo["sha256"]))
    assert exc.value.status_code == 404
    removed = asyncio.run(unwrap(aria_routes.api_logos_remove)(req(actor), logo["id"]))
    assert removed.status_code == 200
    with pytest.raises(HTTPException) as exc:
        asyncio.run(unwrap(aria_routes.api_logo_image)(req(actor), logo["sha256"]))
    assert exc.value.status_code == 404


def test_rendered_document_carries_the_logo_in_header_and_cover_and_refuses_another_picture():
    import hashlib
    logo = _png()
    profile = {**tp.extract_profile(_iso_sample())["profile"],
               "logo": {"sha256": hashlib.sha256(logo).hexdigest(), "width_mm": 40, "header": True, "cover": True}}
    meta = {"title": "T", "doc_id": "D", "version": "1.0"}
    document, _ = render_policy("Body", profile, meta, logo_png=logo)
    assert len(document.inline_shapes) == 1  # the cover picture in the body
    header = document.sections[0].header
    assert header._element.xpath(".//pic:pic") and "T" in header.paragraphs[0].text
    with pytest.raises(ValueError):
        render_policy("Body", profile, meta, logo_png=_png((1, 2, 3, 255)))
    with pytest.raises(ValueError):
        render_policy("Body", profile, meta)


def _with_logo(test_db, template, digest, cover=True):
    row = test_db.execute("SELECT profile_json FROM aria_doc_templates WHERE id=%s", (template,)).fetchone()
    profile = {**json.loads(row["profile_json"]),
               "logo": {"sha256": digest, "width_mm": 40, "header": True, "cover": cover}}
    test_db.execute("UPDATE aria_doc_templates SET profile_json=%s, profile_sha256=%s WHERE id=%s",
                    (tp.canonical(profile), tp.profile_sha256(profile), template))
    test_db.commit()


def test_build_places_the_logo_and_keeps_it_with_the_build(test_db, actor, draft, template, mock_conversion):
    import modules.aria.routes as aria_routes
    logo = _png()
    _with_logo(test_db, template, tpl_svc.store_logo(aria_routes.ARIA_TEMPLATE_DIR, logo))
    result = svc.build_draft(test_db, actor, draft["id"], template, draft["lock_version"])
    branded = DocxDocument(str(storage.resolve_stored_path(result["branded_path"])))
    assert len(branded.inline_shapes) == 1 and branded.sections[0].header._element.xpath(".//pic:pic")
    snapshot_dir = storage.resolve_stored_path(result["template_snapshot_path"]).parent
    assert (snapshot_dir / "template_logo.png").read_bytes() == logo


def test_build_refuses_when_the_logo_file_was_altered(test_db, actor, draft, template, mock_conversion):
    import modules.aria.routes as aria_routes
    digest = tpl_svc.store_logo(aria_routes.ARIA_TEMPLATE_DIR, _png())
    (aria_routes.ARIA_TEMPLATE_DIR / "logos" / f"{digest}.png").write_bytes(_png((0, 0, 0, 255)))
    _with_logo(test_db, template, digest, cover=False)
    with pytest.raises(svc.InvalidTemplateError) as exc:
        svc.build_draft(test_db, actor, draft["id"], template, draft["lock_version"])
    assert "logo" in exc.value.message
    assert mock_conversion["calls"] == 0


def test_logo_files_are_reached_only_by_a_well_formed_fingerprint(tmp_path):
    for bad in ("../../secret", "A" * 64, "0" * 63):
        with pytest.raises(tpl_svc.TemplateDesignError):
            tpl_svc.load_logo(tmp_path, bad)
