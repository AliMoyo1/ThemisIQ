"""Findings tracker and control tracking (plans/2026-11-audit-workflow-improvements-plan.md, workstreams B and C).

Written out by hand from the plan (owner instruction 2026-12-03, "start workstream B and C"; chat confirmation):

* B1: every change to a finding leaves one history line, written with the change, so a refused or failed change leaves
  none. An edit names the field; the old text of a free-text field is never copied.
* B2: whoever may read a finding may comment on it, an external auditor on the team included; nobody comments once the
  audit is locked.
* B4: a rejected file its uploader has not replaced shows as "Re-submit evidence" in their My Work.
* B6: findings are numbered per audit (F-001); a deleted finding's number is never given out again.
* C1 to C5: each control knows when its status last changed; the audit page counts ageing, who each open control is
  waiting on, and the tiles, over the controls of an audit the caller may already open.
"""
from datetime import timedelta

import pytest
import database
from core import rbac
from core.timeutils import utcnow
from modules.grid import data_service as ds
from modules.grid.tracking import audit_tracking
from tests.test_grid_audit_team_roles import _file, _ins, w  # noqa: F401  (w is the shared fixture)


def _events(w, ncid):
    return [r[0] for r in w.db.execute("SELECT action FROM grid_nc_events WHERE nc_id=%s ORDER BY id",
                                       (ncid,)).fetchall()]


def _raise(w, name="lead", **body):
    res = w.call("post", "/grid/api/ncs", name, json={"audit_id": w.audit, "title": "Leavers keep access", **body})
    assert res.status_code == 201, res.text
    return res.json()["id"]


# ── B1: history ─────────────────────────────────────────────────────────────

def test_every_change_to_a_finding_is_in_its_history_in_order(w):
    ncid = _raise(w, assigned_to=w.owner, description="Mentions Jane Doe by name")
    assert w.call("put", f"/grid/api/ncs/{ncid}", "lead",
                  json={"severity": "major", "description": "Rewritten without the name"}).status_code == 200
    assert w.call("put", f"/grid/api/ncs/{ncid}", "lead", json={"assigned_to": w.auditor}).status_code == 200
    assert w.call("put", f"/grid/api/ncs/{ncid}", "lead", json={"severity": "major"}).status_code == 200, \
        "saving the same value again"
    assert w.call("put", f"/grid/api/ncs/{ncid}/advance", "lead").json()["cap_status"] == "RCA"
    assert w.call("put", f"/grid/api/ncs/{ncid}/revert", "lead").json()["cap_status"] == "Open"
    assert w.call("put", f"/grid/api/ncs/{ncid}/advance", "auditor").status_code == 200
    assert w.call("put", f"/grid/api/ncs/{ncid}/advance", "auditor").json()["cap_status"] == "CAP Submitted"
    assert w.call("put", f"/grid/api/ncs/{ncid}/mgmt-response", "compliance",
                  json={"status": "Rejected", "response": "Name the system"}).json()["cap_status"] == "RCA"

    assert _events(w, ncid) == ["raised", "assigned", "edited", "edited", "assigned", "advanced", "reverted",
                                "advanced", "advanced", "plan_rejected"], "the repeat save changed nothing"

    history = w.call("get", f"/grid/api/ncs/{ncid}/history", "external").json()
    assert "Jane Doe" not in str(history), "an edit names the field, never the old text"
    by_action = [(h["action"], h["from_value"], h["to_value"], h["detail"], h["actor_name"]) for h in history]
    assert by_action[0] == ("raised", None, "Open", "minor", "Lead")
    assert by_action[1] == ("assigned", None, "Owner", None, "Lead"), "an assignment shows names, not ids"
    assert ("edited", "minor", "major", "severity", "Lead") in by_action
    assert ("edited", None, None, "description", "Lead") in by_action
    assert ("assigned", "Owner", "Auditor", None, "Lead") in by_action
    assert ("reverted", "RCA", "Open", None, "Lead") in by_action
    assert by_action[-1] == ("plan_rejected", "CAP Submitted", "RCA", None, "Compliance")

    assert w.call("get", f"/grid/api/ncs/{ncid}/history", "external_off").status_code == 404, "not on the team"
    assert w.call("get", f"/grid/api/ncs/{ncid}/history", "far_auditor").status_code == 404, "another unit"
    assert w.call("get", f"/grid/api/ncs/{ncid}/history", "owner").status_code == 403, "no finding.view"


def test_the_owner_answer_and_evidence_links_are_in_the_history(w):
    ncid = _raise(w, assigned_to=w.owner)
    res = w.call("put", f"/grid/api/my-findings/{ncid}", "owner",
                 json={"action": "submit", "root_cause": "No leaver feed", "corrective_action": "Daily feed"})
    assert res.json()["cap_status"] == "CAP Submitted", res.text
    eid = _file(w, w.auditor)
    link = w.call("post", f"/grid/api/ncs/{ncid}/evidence", "lead", json={"evidence_file_id": eid}).json()["link_id"]
    assert w.call("delete", f"/grid/api/ncs/{ncid}/evidence/{link}", "lead").status_code == 200
    history = ds.list_nc_events(ncid)
    assert [(h["action"], h["from_value"], h["to_value"], h["detail"]) for h in history[-4:]] == [
        ("owner_answered", None, None, "root cause, corrective action"),
        ("plan_submitted", "Open", "CAP Submitted", None),
        ("evidence_linked", None, None, "Access review Q3.pdf"),
        ("evidence_unlinked", None, None, "Access review Q3.pdf"),
    ]


def test_a_refused_or_locked_change_leaves_no_history(w):
    ncid = _raise(w)
    for _ in range(2):
        w.call("put", f"/grid/api/ncs/{ncid}/advance", "lead")
    before = _events(w, ncid)
    assert w.call("put", f"/grid/api/ncs/{ncid}/advance", "lead").status_code == 409
    assert w.call("put", f"/grid/api/ncs/{ncid}", "lead", json={"cap_status": "Closed"}).status_code == 422
    assert w.call("put", f"/grid/api/ncs/{ncid}", "off_team", json={"title": "x"}).status_code == 403
    assert _events(w, ncid) == before

    eid = _file(w, w.auditor)
    w.db.execute("UPDATE grid_audits SET is_locked=1 WHERE id=%s", (w.audit,))
    w.db.commit()
    assert w.call("put", f"/grid/api/ncs/{ncid}", "lead", json={"title": "Changed"}).status_code == 423
    assert w.call("post", f"/grid/api/ncs/{ncid}/comments", "lead", json={"content": "Late note"}).status_code == 423
    assert w.call("post", f"/grid/api/ncs/{ncid}/evidence", "lead", json={"evidence_file_id": eid}).status_code == 423
    assert _events(w, ncid) == before
    assert w.db.execute("SELECT COUNT(*) FROM grid_nc_evidence WHERE nc_id=%s", (ncid,)).fetchone()[0] == 0


def test_unlinking_evidence_from_a_locked_audit_is_refused(w):
    ncid = _raise(w)
    eid = _file(w, w.auditor)
    link = w.call("post", f"/grid/api/ncs/{ncid}/evidence", "lead", json={"evidence_file_id": eid}).json()["link_id"]
    w.db.execute("UPDATE grid_audits SET is_locked=1 WHERE id=%s", (w.audit,))
    w.db.commit()
    assert w.call("delete", f"/grid/api/ncs/{ncid}/evidence/{link}", "lead").status_code == 423
    assert w.db.execute("SELECT COUNT(*) FROM grid_nc_evidence WHERE id=%s", (link,)).fetchone()[0] == 1


# ── B2: comments ────────────────────────────────────────────────────────────

def test_whoever_reads_a_finding_may_discuss_it_and_nobody_else(w):
    ncid = _raise(w)
    assert w.call("post", f"/grid/api/ncs/{ncid}/comments", "external", json={"content": "Which system?"}).status_code == 201
    assert w.call("post", f"/grid/api/ncs/{ncid}/comments", "compliance", json={"content": "HR feed"}).status_code == 201
    assert w.call("post", f"/grid/api/ncs/{ncid}/comments", "external_off", json={"content": "x"}).status_code == 404
    assert w.call("post", f"/grid/api/ncs/{ncid}/comments", "far_auditor", json={"content": "x"}).status_code == 404
    assert w.call("post", f"/grid/api/ncs/{ncid}/comments", "owner", json={"content": "x"}).status_code == 403
    assert w.call("post", f"/grid/api/ncs/{ncid}/comments", "lead", json={"content": "   "}).status_code == 422
    assert w.call("post", f"/grid/api/ncs/{ncid}/comments", "lead", json={"content": ["x"]}).status_code == 422
    assert w.call("post", f"/grid/api/ncs/{ncid}/comments", "lead", json={"content": "x" * 4001}).status_code == 422

    comments = w.call("get", f"/grid/api/ncs/{ncid}/comments", "external").json()
    assert [(c["user_name"], c["content"]) for c in comments] == [("External", "Which system?"), ("Compliance", "HR feed")]
    assert _events(w, ncid).count("commented") == 2
    assert w.call("get", f"/grid/api/ncs/{ncid}/comments", "external_off").status_code == 404

    # A read-only person (an external auditor) may send this one write besides control comments
    assert rbac.read_only_may_send("POST", f"/grid/api/ncs/{ncid}/comments")
    assert not rbac.read_only_may_send("PUT", f"/grid/api/ncs/{ncid}")
    assert not rbac.read_only_may_send("POST", f"/grid/api/ncs/{ncid}/comments/1")


# ── B6: reference numbers ───────────────────────────────────────────────────

def test_findings_are_numbered_per_audit_and_a_number_is_never_given_out_twice(w):
    first, second = _raise(w), _raise(w)
    assert [ds.get_nc(i)["ref_no"] for i in (first, second)] == [1, 2]
    assert ds.nc_ref(2) == "F-002"
    assert w.call("delete", f"/grid/api/ncs/{second}", "lead").status_code == 200
    assert ds.get_nc(_raise(w))["ref_no"] == 3, "the deleted F-002 is not re-used"
    other = w.call("post", "/grid/api/ncs", "lead", json={"audit_id": w.other_audit, "title": "Open port"}).json()["id"]
    assert ds.get_nc(other)["ref_no"] == 1, "each audit counts its own"
    assert w.db.execute("SELECT COUNT(*) FROM grid_nc_events WHERE nc_id=%s", (second,)).fetchone()[0] == 0, \
        "a deleted finding takes its history with it"

    follow = ds.create_followup_audit(w.audit, {"name": "Follow-up"})
    assert ds.carry_forward_ncs(w.audit, follow, actor_id=w.lead) == 2
    carried = ds.list_ncs(audit_id=follow)
    assert sorted(n["ref_no"] for n in carried) == [1, 2]
    detail = {h["detail"] for n in carried for h in ds.list_nc_events(n["id"])}
    assert detail == {"from F-001 of the earlier audit", "from F-003 of the earlier audit"}


def test_existing_findings_are_numbered_once_in_the_order_they_were_raised(w):
    for title, when in (("Second", "2026-01-02 09:00:00"), ("First", "2026-01-01 09:00:00")):
        _ins(w.db, "grid_non_conformances", audit_id=w.other_audit, title=title, created_at=when)
    w.db.execute("DELETE FROM settings WHERE key=%s", (database._GRID_NC_REF_KEY,))
    w.db.commit()
    database._backfill_grid_nc_refs(w.db)
    w.db.commit()
    rows = w.db.execute("SELECT title, ref_no FROM grid_non_conformances WHERE audit_id=%s ORDER BY ref_no",
                        (w.other_audit,)).fetchall()
    assert [(r[0], r[1]) for r in rows] == [("First", 1), ("Second", 2)]
    assert ds.get_nc(w.call("post", "/grid/api/ncs", "lead",
                            json={"audit_id": w.other_audit, "title": "Third"}).json()["id"])["ref_no"] == 3

    _ins(w.db, "grid_non_conformances", audit_id=w.other_audit, title="Raised before an upgrade")
    database._backfill_grid_nc_refs(w.db)
    assert w.db.execute("SELECT ref_no FROM grid_non_conformances WHERE title='Raised before an upgrade'"
                        ).fetchone()[0] is None, "runs once per schema"


def test_finding_reference_backfill_failure_stops_the_migration(w):
    _ins(w.db, "grid_non_conformances", audit_id=w.other_audit, title="Needs a reference")
    w.db.execute("DELETE FROM settings WHERE key=%s", (database._GRID_NC_REF_KEY,))
    w.db.commit()

    class FailingConnection:
        def execute(self, statement, params=()):
            if statement.startswith("UPDATE grid_non_conformances SET ref_no"):
                raise RuntimeError("numbering failed")
            return w.db.execute(statement, params)

    with pytest.raises(RuntimeError, match="numbering failed"):
        database._backfill_grid_nc_refs(FailingConnection())
    assert w.db.execute("SELECT 1 FROM settings WHERE key=%s", (database._GRID_NC_REF_KEY,)).fetchone() is None


# ── C1: when a control's status changed ─────────────────────────────────────

def test_a_control_records_when_its_status_changed_by_hand_or_after_a_review(w):
    def changed():
        return w.db.execute("SELECT status_changed_at FROM grid_controls WHERE id=%s", (w.control,)).fetchone()[0]

    assert changed() is None
    ds.update_control(w.control, {"notes": "Asked HR"})
    assert changed() is None, "a note is not a status change"
    ds.update_control(w.control, {"status": "In Progress"})
    first = changed()
    assert first and first.startswith(utcnow().strftime("%Y-%m-%d"))
    w.db.execute("UPDATE grid_controls SET status_changed_at='2026-01-01 00:00:00' WHERE id=%s", (w.control,))
    w.db.commit()
    ds.update_control(w.control, {"status": "In Progress"})
    assert changed() == "2026-01-01 00:00:00", "the same status again is not a change"
    eid = _file(w, w.auditor)
    ds.review_evidence(eid, "Approved", w.lead)
    assert w.db.execute("SELECT status FROM grid_controls WHERE id=%s", (w.control,)).fetchone()[0] == "Complete"
    assert changed() != "2026-01-01 00:00:00", "the automatic change after the review is recorded too"


# ── C2 to C5: tracking ──────────────────────────────────────────────────────

def test_the_audit_page_shows_ageing_who_each_control_waits_on_and_the_tiles(w):
    today = utcnow().date()
    day = lambda n: (today - timedelta(days=n)).strftime("%Y-%m-%d 08:00:00")  # noqa: E731
    db = w.db
    # w.control: unassigned, no files, overdue, never changed (created 40 days ago)
    db.execute("UPDATE grid_controls SET created_at=%s, due_date=%s WHERE id=%s",
               (day(40), (today - timedelta(days=1)).isoformat(), w.control))
    # w.owned: assigned, latest file rejected, due in 3 days, in status 10 days
    db.execute("UPDATE grid_controls SET status='In Progress', status_changed_at=%s, due_date=%s WHERE id=%s",
               (day(10), (today + timedelta(days=3)).isoformat(), w.owned))
    _ins(db, "grid_evidence_files", control_id=w.owned, filename="a", original_name="a.pdf", file_path="vault://2",
         uploaded_by=w.off, status="Rejected")
    reviewing = _ins(db, "grid_controls", audit_id=w.audit, control_id="A.5.3", name="Joiners", assignee_id=w.off,
                     status="In Progress", status_changed_at=day(2))
    _ins(db, "grid_evidence_files", control_id=reviewing, filename="b", original_name="b.pdf", file_path="vault://3",
         uploaded_by=w.off)
    answered = _ins(db, "grid_controls", audit_id=w.audit, control_id="A.5.4", name="Movers", status_changed_at=day(5))
    done = _ins(db, "grid_controls", audit_id=w.audit, control_id="A.5.5", name="Policy", status="Complete",
                status_changed_at=day(90))
    _ins(db, "grid_evidence_files", control_id=done, filename="c", original_name="c.pdf", file_path="vault://4",
         uploaded_by=w.off, status="Approved")
    assignment = _ins(db, "grid_assignments", org_id=w.org, audit_id=w.audit, title="Movers", assignee_id=w.owner,
                      reviewer_id=w.lead, due_date=today.isoformat(), state="submitted", created_by=w.lead,
                      created_at=day(6), updated_at=day(5))
    _ins(db, "grid_assignment_items", assignment_id=assignment, control_id=answered, active_control_id=answered,
         review_state="unreviewed")

    t = w.call("get", f"/grid/api/audits/{w.audit}/tracking", "external").json()
    assert t["tiles"] == {"total": 5, "complete": 1, "attention": 2, "overdue": 1, "due_soon": 1, "no_files": 2}
    assert t["waiting"] == {"unassigned": 1, "assignee": 1, "reviewer": 1, "assignment_reviewer": 1}
    assert t["ageing"] == {"lt7": 2, "d7_30": 1, "gt30": 1}
    assert t["files"] == {"total": 3, "approved": 1, "pending": 1, "rejected": 1}
    assert [(c["ref"], c["days"], c["at_least"], c["waiting_on"]) for c in t["longest"]] == [
        ("A.5.1", 40, True, "unassigned"), ("A.5.2", 10, False, "assignee"),
        ("A.5.4", 5, False, "assignment_reviewer"), ("A.5.3", 2, False, "reviewer")]
    assert t["controls"][str(done)] == {"waiting_on": None, "days": None, "at_least": False,
                                        "flags": ["files_approved", "complete"]}
    assert {"overdue", "no_files", "waiting_unassigned", "age_gt30"} <= set(t["controls"][str(w.control)]["flags"])
    assert {"attention", "due_soon", "files_rejected"} <= set(t["controls"][str(w.owned)]["flags"])

    assert w.call("get", f"/grid/api/audits/{w.audit}/tracking", "external_off").status_code == 404
    assert w.call("get", f"/grid/api/audits/{w.audit}/tracking", "far_auditor").status_code == 404
    assert audit_tracking(w.other_audit)["tiles"]["total"] == 1, "counts only the audit asked for"


# ── B4: re-submit after a rejection ─────────────────────────────────────────

def test_a_rejected_file_waits_in_the_uploaders_work_until_they_replace_it(w):
    from modules.launcher.my_work_service import _grid_resubmit

    eid = _file(w, w.auditor)
    assert _grid_resubmit(w.db, w.users["auditor"], None) == []
    ds.review_evidence(eid, "Rejected", w.lead, reason="Wrong quarter")
    items = _grid_resubmit(w.db, w.users["auditor"], None)
    assert [(i["action"], i["link"], i["section"] in ("needs_my_action", "overdue", "due_soon")) for i in items] == [
        ("resubmit_evidence", f"/grid/?open=control:{w.control}", True)]
    assert "Access review Q3.pdf" in items[0]["title"]
    assert _grid_resubmit(w.db, w.users["lead"], None) == [], "only the person who added it"
    assert _grid_resubmit(w.db, w.users["auditor"], [w.far]) == [], "outside the person's units"

    _file(w, w.auditor)
    assert _grid_resubmit(w.db, w.users["auditor"], None) == [], "a newer file replaced it"
