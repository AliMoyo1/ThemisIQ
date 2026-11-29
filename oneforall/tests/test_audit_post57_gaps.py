"""Audit regressions identified while integrating the production readiness release."""

import pytest

from modules.grid import data_service as grid
from modules.sentinel import data_service as sentinel
from modules.bcm import data_service as bcm


def _insert(db, table, **fields):
    cur = db.execute(
        f"INSERT INTO {table} ({','.join(fields)}) VALUES ({','.join(['%s'] * len(fields))})",
        tuple(fields.values()),
    )
    db.commit()
    return cur.lastrowid


def test_signed_audit_remains_retained_after_unlock_and_status_change(test_db):
    lead = _insert(test_db, "users", username="lead", email="lead@example.test",
                   full_name="Lead", password_hash="x")
    audit = _insert(test_db, "grid_audits", name="Retained audit")
    assert grid.sign_off_audit(audit, lead, "lead")
    grid.unlock_audit(audit)
    grid.update_audit(audit, {"status": "Planning"})

    assert grid.audit_is_signed_or_locked(audit)
    with pytest.raises(ValueError, match="retained"):
        grid.delete_audit(audit)
    assert test_db.execute(
        "SELECT first_signed_at FROM grid_audits WHERE id=%s", (audit,)
    ).fetchone()[0]


def test_finding_in_signed_audit_cannot_be_deleted(test_db):
    lead = _insert(test_db, "users", username="reviewer", email="reviewer@example.test",
                   full_name="Reviewer", password_hash="x")
    audit = _insert(test_db, "grid_audits", name="Signed audit")
    finding = _insert(test_db, "grid_non_conformances", audit_id=audit, title="Finding")
    grid.sign_off_audit(audit, lead, "lead")
    grid.unlock_audit(audit)
    with pytest.raises(ValueError, match="retained"):
        grid.delete_nc(finding)
    assert test_db.execute(
        "SELECT id FROM grid_non_conformances WHERE id=%s", (finding,)
    ).fetchone()


def test_historical_revoked_signoff_is_backfilled_from_audit_log(test_db):
    from database import _backfill_grid_first_signed_at

    audit = _insert(test_db, "grid_audits", name="Revoked historical audit")
    _insert(test_db, "audit_log", module="grid", action="revoke_signoff_lead",
            entity_type="grid_audit_signoffs", entity_id=audit)
    _backfill_grid_first_signed_at(test_db)
    test_db.commit()

    assert grid.audit_is_signed_or_locked(audit)
    with pytest.raises(ValueError, match="retained"):
        grid.delete_audit(audit)


def test_grid_suggestions_and_attachment_require_scoped_approved_policy(test_db):
    org = _insert(test_db, "organizations", name="Org A", slug="org-a")
    foreign_org = _insert(test_db, "organizations", name="Org B", slug="org-b")
    user_id = _insert(test_db, "users", username="owner", email="owner@example.test",
                      full_name="Owner", password_hash="x", org_id=org)
    actor = {"id": user_id, "org_id": org, "is_super_admin": True, "roles": ["super_admin"]}
    framework = _insert(test_db, "grid_frameworks", name="ISO 27001")
    audit = _insert(test_db, "grid_audits", name="Audit", framework_id=framework)
    control = _insert(test_db, "grid_controls", audit_id=audit, name="Control",
                      control_id="5.1", framework_id=framework)
    approved = _insert(test_db, "aria_documents", doc_id="DOC-1", title="Approved",
                       framework="ISO 27001", control_ref="5.1", status="Approved", org_id=org)
    draft = _insert(test_db, "aria_documents", doc_id="DOC-2", title="Draft",
                    framework="ISO 27001", control_ref="5.1", status="Draft", org_id=org)
    foreign = _insert(test_db, "aria_documents", doc_id="DOC-3", title="Foreign",
                      framework="ISO 27001", control_ref="5.1", status="Approved", org_id=foreign_org)

    assert [row["id"] for row in grid.get_suggested_aria_policies(control, actor)] == [approved]
    assert grid.attach_aria_policy_as_evidence(control, draft, user_id, actor=actor) is None
    assert grid.attach_aria_policy_as_evidence(control, foreign, user_id, actor=actor) is None
    assert grid.attach_aria_policy_as_evidence(control, approved, user_id, actor=actor)
    assert grid.get_suggested_aria_policies(control, actor) == []


def test_grid_suggestions_hide_out_of_unit_control(test_db):
    from core import rbac

    org = _insert(test_db, "organizations", name="Org", slug="org")
    unit_a = _insert(test_db, "business_units", name="Unit A", is_active=1)
    unit_b = _insert(test_db, "business_units", name="Unit B", is_active=1)
    user_id = _insert(test_db, "users", username="auditor", email="auditor@example.test",
                      full_name="Auditor", password_hash="x", org_id=org,
                      business_unit_id=unit_a)
    actor = {"id": user_id, "org_id": org, "business_unit_id": unit_a,
             "is_super_admin": False, "roles": [rbac.DPO]}
    framework = _insert(test_db, "grid_frameworks", name="ISO 27001")
    audit = _insert(test_db, "grid_audits", name="Other unit", framework_id=framework,
                    business_unit_id=unit_b)
    control = _insert(test_db, "grid_controls", audit_id=audit, name="Control",
                      control_id="5.1", framework_id=framework)
    _insert(test_db, "aria_documents", doc_id="DOC-1", title="Approved",
            framework="ISO 27001", control_ref="5.1", status="Approved", org_id=org)

    assert grid.get_suggested_aria_policies(control, actor) == []
    assert grid.attach_aria_policy_as_evidence(control, 1, user_id, actor=actor) is None


def test_generated_children_and_source_delete_roll_back_together(test_db, monkeypatch):
    from core import auto_children

    breach = _insert(test_db, "sentinel_breaches", ref_number="B-1", title="Breach")
    risk = _insert(test_db, "risk_register", title="Auto risk", status="open",
                   source_module="sentinel", source_entity_type="breach", source_entity_id=breach)
    real_retire = auto_children.retire_auto_children

    def fail_after_retirement(db, module, entity_type, source_id):
        real_retire(db, module, entity_type, source_id)
        raise RuntimeError("retirement failed")

    monkeypatch.setattr(auto_children, "retire_auto_children", fail_after_retirement)
    with pytest.raises(RuntimeError, match="retirement failed"):
        sentinel.delete_breach(breach)
    assert test_db.execute("SELECT id FROM sentinel_breaches WHERE id=%s", (breach,)).fetchone()
    assert test_db.execute("SELECT status FROM risk_register WHERE id=%s", (risk,)).fetchone()[0] == "open"

    incident = _insert(test_db, "bcm_incidents", title="Incident")
    with pytest.raises(RuntimeError, match="retirement failed"):
        bcm.delete_incident(incident)
    assert test_db.execute("SELECT id FROM bcm_incidents WHERE id=%s", (incident,)).fetchone()

    audit = _insert(test_db, "grid_audits", name="Audit")
    finding = _insert(test_db, "grid_non_conformances", audit_id=audit, title="Finding")
    with pytest.raises(RuntimeError, match="retirement failed"):
        grid.delete_nc(finding)
    assert test_db.execute("SELECT id FROM grid_non_conformances WHERE id=%s", (finding,)).fetchone()
    with pytest.raises(RuntimeError, match="retirement failed"):
        grid.delete_audit(audit)
    assert test_db.execute("SELECT id FROM grid_audits WHERE id=%s", (audit,)).fetchone()


def test_active_workflow_blocks_deleting_its_source(test_db):
    definition = _insert(test_db, "workflow_definitions", name="Review", steps_json="[]")
    breach = _insert(test_db, "sentinel_breaches", ref_number="B-2", title="Review source")
    flow = _insert(test_db, "workflow_instances", definition_id=definition,
                   entity_module="sentinel", entity_type="breach", entity_id=breach,
                   status="active")
    with pytest.raises(ValueError, match="active workflow"):
        sentinel.delete_breach(breach)
    assert test_db.execute("SELECT id FROM sentinel_breaches WHERE id=%s", (breach,)).fetchone()
    test_db.execute("UPDATE workflow_instances SET status='completed' WHERE id=%s", (flow,))
    test_db.commit()
    sentinel.delete_breach(breach)
    assert not test_db.execute("SELECT id FROM sentinel_breaches WHERE id=%s", (breach,)).fetchone()
