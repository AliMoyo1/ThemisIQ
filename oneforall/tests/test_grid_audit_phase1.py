"""Audit package, bulk assignment and mention boundaries for Phase 1."""
import csv
import hashlib
import io
import json
import zipfile

import pytest

from modules.grid.audit_package import PackageUnavailable, build_package
from tests.test_grid_audit_team_roles import _ins, w  # noqa: F401


def _package_rows(path):
    with zipfile.ZipFile(path) as archive:
        return (set(archive.namelist()), json.loads(archive.read("manifest.json")),
                list(csv.DictReader(io.StringIO(archive.read("index.csv").decode()))))


def test_package_is_complete_scoped_formula_safe_and_verifies_bytes(tmp_path):
    approved = tmp_path / "approved.pdf"
    rejected = tmp_path / "rejected.pdf"
    approved.write_bytes(b"approved")
    rejected.write_bytes(b"rejected")
    controls = [{"id": 3, "control_id": "A.1", "name": "=BAD()", "status": "Complete"},
                {"id": 4, "control_id": "A.2", "name": "No evidence", "status": "Not Started"}]
    files = [{"id": 7, "control_id": 3, "original_name": "../../=file.pdf", "status": "Approved"},
             {"id": 8, "control_id": 3, "original_name": "rejected.pdf", "status": "Rejected"}]
    paths = {7: approved, 8: rejected}

    def resolve(row):
        path = paths[row["id"]]
        return path, hashlib.sha256(path.read_bytes()).hexdigest()

    result = build_package({"id": 2, "name": "Test audit"}, controls,
                           [{"id": 10, "control_id": 3, "title": "Finding",
                             "root_cause": "=unsafe()", "due_date": "2026-12-20"}], files,
                           [{"id": 9, "control_id": 3, "name": "Proof required",
                             "description": "Signed approval", "required": 1}],
                           actor_id=1, filters={}, resolve_file=resolve)
    try:
        names, manifest, index = _package_rows(result)
        assert {"index.csv", "checklist.csv", "findings.csv", "README.txt", "manifest.json",
                "files/control-3/evidence-7", "files/control-3/evidence-8"} == names
        assert manifest["counts"] == {"controls": 2, "findings": 1, "checklist_items": 1, "files": 2}
        assert len(index) == 3, "the control without evidence remains in the index"
        assert {row["file_status"] for row in index} == {"Approved", "Rejected", ""}
        assert index[0]["control_name"] == "'=BAD()"
        with zipfile.ZipFile(result) as archive:
            finding = next(csv.DictReader(io.StringIO(archive.read("findings.csv").decode())))
            checklist = next(csv.DictReader(io.StringIO(archive.read("checklist.csv").decode())))
        assert finding["root_cause"] == "'=unsafe()" and finding["due_date"] == "2026-12-20"
        assert checklist["checklist_description"] == "Signed approval"
        assert not any(".." in name for name in names)
        assert all(item["recorded_sha256_verified"] for item in manifest["files"])
    finally:
        result.unlink()


def test_package_refuses_missing_or_mismatched_bytes_without_leaving_a_zip(tmp_path, monkeypatch):
    from modules.grid import audit_package

    monkeypatch.setattr(audit_package.tempfile, "tempdir", str(tmp_path))
    controls = [{"id": 3, "name": "Control"}]
    files = [{"id": 7, "control_id": 3}]
    with pytest.raises(PackageUnavailable, match="unavailable"):
        build_package({"id": 2}, controls, [], files, [], actor_id=1, filters={},
                      resolve_file=lambda row: None)
    candidate = tmp_path / "file"
    candidate.write_bytes(b"changed")
    with pytest.raises(PackageUnavailable, match="integrity"):
        build_package({"id": 2}, controls, [], files, [], actor_id=1, filters={},
                      resolve_file=lambda row: (candidate, "0" * 64))
    assert not list(tmp_path.glob("themisiq-audit-*.zip"))


def test_package_bounds_file_count_and_bytes_before_serving(tmp_path, monkeypatch):
    from modules.grid import audit_package

    controls = [{"id": 3, "name": "Control"}]
    path = tmp_path / "proof"
    path.write_bytes(b"12345")
    files = [{"id": 7, "control_id": 3}]
    monkeypatch.setattr(audit_package, "MAX_FILES", 0)
    with pytest.raises(PackageUnavailable, match="more than"):
        build_package({"id": 2}, controls, [], files, [], actor_id=1, filters={},
                      resolve_file=lambda row: (path, None))
    monkeypatch.setattr(audit_package, "MAX_FILES", 1)
    monkeypatch.setattr(audit_package, "MAX_UNCOMPRESSED", 4)
    monkeypatch.setattr(audit_package.tempfile, "tempdir", str(tmp_path))
    with pytest.raises(PackageUnavailable, match="limit"):
        build_package({"id": 2}, controls, [], files, [], actor_id=1, filters={},
                      resolve_file=lambda row: (path, None))
    monkeypatch.setattr(audit_package, "MAX_ROWS", 1)
    with pytest.raises(PackageUnavailable, match="records"):
        build_package({"id": 2}, controls, [], files, [], actor_id=1, filters={},
                      resolve_file=lambda row: (path, None))
    assert not list(tmp_path.glob("themisiq-audit-*.zip"))


def test_package_route_and_external_signoff_boundary(w):
    from modules.grid import data_service as ds

    own = w.call("get", f"/grid/api/audits/{w.audit}/package", "lead")
    assert own.status_code == 200, own.text
    with zipfile.ZipFile(io.BytesIO(own.content)) as archive:
        assert "checklist.csv" in archive.namelist()
    assert w.call("get", f"/grid/api/audits/{w.audit}/package", "external").status_code == 404
    assert w.call("get", f"/grid/api/audits/{w.other_audit}/package", "external").status_code == 404
    assert w.call("get", f"/grid/api/audits/{w.audit}/package", "owner").status_code == 403
    ds.sign_off_audit(w.audit, w.lead, "lead")
    external = w.call("get", f"/grid/api/audits/{w.audit}/package", "external")
    assert external.status_code == 200
    with zipfile.ZipFile(io.BytesIO(external.content)) as archive:
        assert archive.read("manifest.json")


def test_bulk_assignment_validates_scope_lock_cap_and_retries(w):
    url = f"/grid/api/audits/{w.audit}/control-assignments"
    body = {"all_matching": False, "control_ids": [w.control], "assignee_id": w.owner,
            "due_date": None}
    assert w.call("post", url, "auditor", json=body).status_code == 403
    assert w.call("post", url, "lead", json={**body, "control_ids": [w.other_control]}).status_code == 404
    assert w.call("post", url, "lead", json={**body, "assignee_id": w.foreign}).status_code == 404
    assert w.call("post", url, "lead", json={**body, "assignee_id": w.far_auditor}).status_code == 422
    first = w.call("post", url, "lead", json=body)
    assert first.status_code == 200, first.text
    assert first.json()["changed"] == 1
    assert w.call("post", url, "lead", json=body).json()["changed"] == 0
    assert w.db.execute("SELECT COUNT(*) FROM notifications WHERE user_id=%s AND title='Audit controls assigned'",
                        (w.owner,)).fetchone()[0] == 1
    assert w.call("post", url, "lead", json={**body, "all_matching": True,
                                            "control_ids": [], "status": "No such status"}).json()["matched"] == 0
    w.db.execute("UPDATE grid_audits SET is_locked=1 WHERE id=%s", (w.audit,))
    w.db.commit()
    assert w.call("post", url, "lead", json=body).status_code == 423


def test_existing_assignee_picker_is_audit_scoped_and_hides_emails(w):
    picker = w.call("get", f"/grid/api/users?audit_id={w.audit}", "lead")
    assert picker.status_code == 200
    ids = {person["id"] for person in picker.json()}
    assert w.owner in ids and w.far_auditor not in ids and w.foreign not in ids
    assert "email" not in str(picker.json())
    assert w.call("get", "/grid/api/users", "lead").status_code == 422
    assert w.call("get", f"/grid/api/users?audit_id={w.audit}", "external").status_code == 403
    assert w.call("get", f"/grid/api/users?audit_id={w.audit}", "auditor").status_code == 200


def test_mention_ids_are_separate_and_rechecked_before_notice(w):
    finding = _ins(w.db, "grid_non_conformances", audit_id=w.audit, title="Finding")
    url = f"/grid/api/ncs/{finding}/comments"
    picker = w.call("get", f"/grid/api/ncs/{finding}/mention-candidates", "lead")
    assert picker.status_code == 200
    candidates = {p["id"] for p in picker.json()}
    assert w.auditor in candidates and w.external in candidates
    assert w.external_off not in candidates and w.far_auditor not in candidates and w.foreign not in candidates
    made = w.call("post", url, "lead", json={"content": "Please review this", "mention_ids":
                                               [w.auditor, w.external_off, w.foreign]})
    assert made.status_code == 201, made.text
    assert made.json()["notified_count"] == 1 and made.json()["skipped_count"] == 2
    comments = w.call("get", url, "auditor").json()
    assert comments[0]["mention_ids"] == [w.auditor]
    assert w.db.execute("SELECT COUNT(*) FROM notifications WHERE user_id=%s AND title='Mentioned in an audit finding'",
                        (w.auditor,)).fetchone()[0] == 1
    assert w.db.execute("SELECT COUNT(*) FROM notifications WHERE user_id=%s AND title='Mentioned in an audit finding'",
                        (w.external_off,)).fetchone()[0] == 0
    assert w.call("post", url, "lead", json={"content": "x", "mention_ids": [w.auditor, w.auditor]}).status_code == 422


def test_finding_heatmap_scoped_counts_and_no_false_zero(w):
    _ins(w.db, "grid_non_conformances", audit_id=w.audit, control_id=w.control,
         title="Major", severity="major", cap_status="Open")
    _ins(w.db, "grid_non_conformances", audit_id=w.audit, control_id=w.control,
         title="Legacy without stage", severity="major", cap_status=None)
    heat = w.call("get", f"/grid/api/audits/{w.audit}/finding-heatmap", "external")
    assert heat.status_code == 200, heat.text
    body = heat.json()
    assert body["finding_total"] == 2 and body["controls"] == 2 and body["unclassified"] == 1
    assert next(c["count"] for c in body["cells"] if c["severity"] == "major" and c["stage"] == "Open") == 1
    assert w.call("get", f"/grid/api/audits/{w.other_audit}/finding-heatmap", "external").status_code == 404


def test_bulk_assignment_without_a_due_date_keeps_each_controls_date(w):
    """Review fix R63-1 (plans/2026-12-holistic-build-and-assurance-plan.md section 7.2)."""
    w.db.execute("UPDATE grid_controls SET due_date='2099-01-31' WHERE id=%s", (w.control,))
    w.db.commit()
    url = f"/grid/api/audits/{w.audit}/control-assignments"
    body = {"all_matching": False, "control_ids": [w.control], "assignee_id": w.owner, "due_date": None}
    assert w.call("post", url, "lead", json=body).json()["changed"] == 1
    row = w.db.execute("SELECT assignee_id, due_date FROM grid_controls WHERE id=%s", (w.control,)).fetchone()
    assert (row["assignee_id"], str(row["due_date"])) == (w.owner, "2099-01-31")
    assert w.call("post", url, "lead", json=body).json()["changed"] == 0, "nothing changed, nothing written"
    assert w.call("post", url, "lead", json={**body, "due_date": "2099-02-28"}).json()["changed"] == 1
    assert str(w.db.execute("SELECT due_date FROM grid_controls WHERE id=%s",
                            (w.control,)).fetchone()["due_date"]) == "2099-02-28"


def test_the_finding_drawer_asks_for_people_only_when_the_reader_may_pick_them(w):
    """Review fix R63-2: the page tells its script whether /grid/api/users will answer."""
    lead = w.call("get", "/grid/", "lead")
    external = w.call("get", "/grid/", "external")
    assert lead.status_code == external.status_code == 200, lead.text[:300]
    assert 'data-can-pick-people="1"' in lead.text
    assert 'data-can-pick-people="0"' in external.text
    assert w.call("get", f"/grid/api/users?audit_id={w.audit}", "external").status_code == 403


def test_finding_mentions_and_comments_hold_back_a_permanent_user_delete(w):
    """A person mentioned in a finding cannot be hard deleted out from under the mention (R63-4)."""
    from modules.launcher.routes_admin import _user_reference_counts
    nc = _ins(w.db, "grid_non_conformances", audit_id=w.audit, title="Leavers keep access", severity="major",
              status="open", cap_status="Open")
    comment = _ins(w.db, "grid_nc_comments", nc_id=nc, user_id=w.lead, content="See the leaver list",
                   created_at="2026-12-19 08:00:00")
    w.db.execute("INSERT INTO grid_nc_mentions (comment_id, user_id) VALUES (%s,%s)", (comment, w.owner))
    w.db.commit()
    assert _user_reference_counts(w.db, w.owner).get("finding mention(s)") == 1
    assert _user_reference_counts(w.db, w.lead).get("finding comment(s)") == 1
