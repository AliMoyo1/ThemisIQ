"""The Auditor role's Internal/External switch and the rule that External Auditor is held alone (audit workflow plan,
A1; owner decision D1, 2026-12-01, chat confirmation).

* Granting External Auditor to someone who holds only Employee swaps Employee out; to anyone holding another role it is
  refused, and so is granting any role to an External Auditor.
* The switch moves a person between none, Internal (Auditor) and External in one step, and says so in the audit log.
* The bulk import refuses a row that combines External Auditor with another role, also when the browser sends it back.
"""
import pytest

import core.middleware as middleware
from core import rbac


def _ins(db, table, **fields):
    db.execute(f"INSERT INTO {table} ({','.join(fields)}) VALUES ({','.join(['%s'] * len(fields))})",
               tuple(fields.values()))
    db.commit()
    return db.execute(f"SELECT MAX(id) FROM {table}").fetchone()[0]


@pytest.fixture
def admin(test_db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles
    from starlette.testclient import TestClient
    import modules.launcher.routes_admin as routes_admin

    db = test_db
    org = _ins(db, "organizations", name="Audit Co", slug="audit_co", status="active")
    people = {}
    for key, roles in (("org_admin", [rbac.ORG_ADMIN]), ("newcomer", [rbac.EMPLOYEE]), ("staff", [rbac.AUDITOR]),
                       ("mixed", [rbac.AUDITOR, rbac.POLICY_AUTHOR]), ("legacy", [rbac.AUDITOR, rbac.EXTERNAL_AUDITOR])):
        uid = _ins(db, "users", username=key, email=f"{key}@example.test", full_name=key.title(), password_hash="x",
                   org_id=org, is_active=1)
        for role in roles:
            db.execute("INSERT INTO user_roles (user_id, role_key) VALUES (%s,%s)", (uid, role))
        db.commit()
        people[key] = uid
    me = {"id": people["org_admin"], "username": "org_admin", "org_id": org, "business_unit_id": None,
          "is_super_admin": 0, "roles": [rbac.ORG_ADMIN]}

    async def current_user(request):
        return me

    monkeypatch.setattr(middleware, "get_current_user", current_user)
    monkeypatch.setattr(routes_admin, "validate_csrf", lambda request, token: True)
    app = FastAPI()
    app.include_router(routes_admin.router)
    app.mount("/static", StaticFiles(directory="static"), name="static")
    client = TestClient(app, base_url="http://testserver", raise_server_exceptions=False)

    def roles(uid):
        return {r[0] for r in db.execute("SELECT role_key FROM user_roles WHERE user_id=%s", (uid,)).fetchall()}

    def post(path, **form):
        return client.post(path, data={"csrf_token": "t", **form}, follow_redirects=False)

    return db, people, roles, post


def test_external_auditor_replaces_employee_and_is_refused_beside_any_other_role(admin):
    db, people, roles, post = admin
    assert post(f"/admin/users/{people['newcomer']}/roles/grant", role_key="external_auditor").status_code == 302
    assert roles(people["newcomer"]) == {"external_auditor"}, "Employee gives way"
    refused = post(f"/admin/users/{people['staff']}/roles/grant", role_key="external_auditor")
    assert refused.status_code == 200 and "cannot be combined" in refused.text
    assert roles(people["staff"]) == {"auditor"}
    post(f"/admin/users/{people['newcomer']}/roles/grant", role_key="policy_author")
    assert roles(people["newcomer"]) == {"external_auditor"}, "nothing joins an External Auditor"


def test_the_switch_moves_between_internal_external_and_none(admin):
    db, people, roles, post = admin
    assert post(f"/admin/users/{people['staff']}/auditor-type", auditor_type="external").status_code == 302
    assert roles(people["staff"]) == {"external_auditor"}
    assert post(f"/admin/users/{people['staff']}/auditor-type", auditor_type="internal").status_code == 302
    assert roles(people["staff"]) == {"auditor"}
    post(f"/admin/users/{people['staff']}/auditor-type", auditor_type="none")
    assert roles(people["staff"]) == {"employee"}, "every account keeps a role"
    logged = db.execute("SELECT action FROM audit_log WHERE action LIKE 'Auditor type changed%' ORDER BY id").fetchall()
    assert [r[0] for r in logged][-1] == "Auditor type changed from Internal to None for staff"

    refused = post(f"/admin/users/{people['mixed']}/auditor-type", auditor_type="external")
    assert refused.status_code == 200 and "Remove the other roles first" in refused.text
    assert roles(people["mixed"]) == {"auditor", "policy_author"}

    fixed = post(f"/admin/users/{people['legacy']}/auditor-type", auditor_type="internal")
    assert fixed.status_code == 302 and roles(people["legacy"]) == {"auditor"}, "an old double grant is put right"
    assert post(f"/admin/users/{people['staff']}/auditor-type", auditor_type="boss").status_code == 200


def test_the_users_page_flags_an_account_that_holds_external_auditor_with_another_role(admin):
    db, people, roles, post = admin
    page = post(f"/admin/users/{people['staff']}/auditor-type", auditor_type="boss").text
    assert "Roles to fix: External Auditor cannot be combined with any other role." in page
    assert 'action="/admin/users/%d/auditor-type"' % people["legacy"] in page


def test_the_import_refuses_external_auditor_with_another_role_even_when_the_browser_sends_it_back(admin):
    from modules.launcher._user_import import bulk_create_users
    db, people, roles, post = admin
    org = db.execute("SELECT org_id FROM users WHERE id=%s", (people["org_admin"],)).fetchone()[0]
    me = {"id": people["org_admin"], "org_id": org, "is_super_admin": 0, "roles": [rbac.ORG_ADMIN]}
    rows = [{"row": 2, "email": "ext@example.test", "username": "ext", "full_name": "Ext Firm",
             "roles": ["external_auditor", "policy_author"]},
            {"row": 3, "email": "solo@example.test", "username": "solo", "full_name": "Solo Firm",
             "roles": ["external_auditor"]}]
    result = bulk_create_users(rows, me)
    assert (result["created"], result["skipped"]) == (1, 1)
    assert db.execute("SELECT COUNT(*) FROM users WHERE username='ext'").fetchone()[0] == 0
