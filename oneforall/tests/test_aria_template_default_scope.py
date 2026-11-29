"""
Marking an uploaded ARIA template as the default clears the previous default of the same document type in the
uploader's own organization and unit only. It used to clear that document type's default in every organization.
"""
import asyncio
import io
import types

from starlette.datastructures import UploadFile

import modules.aria.routes as aria_routes


def _template(db, name, org_id, bu_id=None):
    db.execute(
        "INSERT INTO aria_doc_templates (name, doc_type, file_path, file_name, is_default, org_id, business_unit_id) "
        "VALUES (%s,'Policy',%s,%s,1,%s,%s)",
        (name, f"{name}.docx", f"{name}.docx", org_id, bu_id),
    )


def _default(db, name):
    return db.execute("SELECT is_default FROM aria_doc_templates WHERE name=%s", (name,)).fetchone()[0]


def test_new_default_template_leaves_other_organizations_and_units_alone(test_db, tmp_path, monkeypatch):
    db = test_db
    for org_id in (1, 2):
        db.execute("INSERT INTO organizations (id, name, slug) VALUES (%s,%s,%s)", (org_id, f"org{org_id}", f"o{org_id}"))
    db.execute("INSERT INTO business_units (id, name, is_active) VALUES (10,'Unit A',1)")
    db.execute("INSERT INTO business_units (id, name, is_active) VALUES (11,'Unit B',1)")
    db.execute("INSERT INTO users (id, username, email, full_name, password_hash, org_id, business_unit_id) "
               "VALUES (900,'author','author@example.test','Author','x',1,10)")
    _template(db, "own-unit", 1, 10)
    _template(db, "sibling-unit", 1, 11)
    _template(db, "other-org", 2, None)
    _template(db, "legacy-shared", None, None)
    db.commit()

    monkeypatch.setattr(aria_routes, "ARIA_TEMPLATE_DIR", tmp_path)
    # Default scope is under test here; design extraction is covered in test_aria_template_design.py.
    from modules.aria import policy_template_service
    from tests.aria_template_helpers import DESIGN_PROFILE
    monkeypatch.setattr(policy_template_service, "extract_design", lambda *a: (DESIGN_PROFILE, [], []))
    user = {"id": 900, "org_id": 1, "business_unit_id": 10, "username": "author", "roles": []}
    request = types.SimpleNamespace(state=types.SimpleNamespace(user=user),
                                    url=types.SimpleNamespace(path="/aria/api/templates"))
    upload = UploadFile(file=io.BytesIO(b"PK docx bytes"), filename="new.docx")
    route = getattr(aria_routes.api_templates_upload, "__wrapped__", aria_routes.api_templates_upload)
    response = asyncio.run(route(request, file=upload, name="new-default", description="",
                                 doc_type="Policy", is_default="1"))
    assert response.status_code == 201

    assert _default(db, "new-default") == 1
    assert _default(db, "own-unit") == 0
    assert _default(db, "sibling-unit") == 1
    assert _default(db, "other-org") == 1
    assert _default(db, "legacy-shared") == 1
