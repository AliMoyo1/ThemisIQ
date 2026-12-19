"""Atomic, idempotent GRID control assignment for one scoped audit."""
from __future__ import annotations

from datetime import date

from fastapi import HTTPException

from core.rbac import has_capability
from core.timeutils import utcnow
from database import get_db, _SqliteConnWrapper
from modules.grid.assignments import _audit, _covers, _person

MAX_CONTROLS = 500


def eligible_people(actor: dict, audit_id: int) -> list[dict]:
    db = get_db()
    try:
        audit = _audit(db, actor, audit_id)
        rows = db.execute(
            "SELECT u.id, u.full_name, u.business_unit_id FROM users u "
            "WHERE u.org_id=%s AND u.is_active=1 AND u.deleted_at IS NULL "
            "ORDER BY u.full_name, u.id", (actor["org_id"],),
        ).fetchall()
        eligible = []
        for row in rows:
            person = _person(db, actor, row["id"])
            if _covers(db, person, audit["business_unit_id"]) and has_capability(person, "grid.assignment.respond"):
                eligible.append({"id": row["id"], "full_name": row["full_name"]})
        return eligible
    finally:
        db.close()


def mention_people(actor: dict, audit_id: int) -> list[dict]:
    """Only people who can currently read findings in this audit."""
    from modules.grid.team import may_read

    db = get_db()
    try:
        audit = _audit(db, actor, audit_id)
        rows = db.execute("SELECT id FROM users WHERE org_id=%s AND is_active=1 AND deleted_at IS NULL "
                          "ORDER BY full_name, id", (actor["org_id"],)).fetchall()
        people = []
        for row in rows:
            person = _person(db, actor, row["id"])
            if (has_capability(person, "grid.finding.view")
                    and _covers(db, person, audit["business_unit_id"])
                    and may_read(person, audit_id)):
                people.append({"id": person["id"], "full_name": person["full_name"]})
        return people
    finally:
        db.close()


def assign(actor: dict, audit_id: int, *, assignee_id: int, due_date: str | None,
           control_ids: list[int] | None = None, status: str | None = None,
           risk_level: str | None = None) -> dict:
    if control_ids is not None and (not isinstance(control_ids, list) or not control_ids
                                    or len(control_ids) > MAX_CONTROLS
                                    or any(type(i) is not int or i <= 0 for i in control_ids)
                                    or len(set(control_ids)) != len(control_ids)):
        raise HTTPException(422, f"Select 1 to {MAX_CONTROLS} distinct controls")
    if due_date is not None:
        try:
            parsed = date.fromisoformat(due_date)
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, "Use an ISO due date (YYYY-MM-DD)") from exc
        if parsed < utcnow().date():
            raise HTTPException(422, "Due date cannot be in the past")
    db = get_db()
    try:
        if isinstance(db, _SqliteConnWrapper):
            db.execute("BEGIN IMMEDIATE")
        audit = _audit(db, actor, audit_id)
        if not isinstance(db, _SqliteConnWrapper):
            # Serialize with the audit-lock UPDATE, not only other assignments.
            locked = db.execute("SELECT is_locked FROM grid_audits WHERE id=%s FOR UPDATE",
                                (audit_id,)).fetchone()
            audit["is_locked"] = locked["is_locked"]
        if audit["is_locked"]:
            raise HTTPException(423, "Audit is locked")
        person = _person(db, actor, assignee_id)
        if not _covers(db, person, audit["business_unit_id"]):
            raise HTTPException(422, "Assignee works outside the audit's business unit")
        if not has_capability(person, "grid.assignment.respond"):
            raise HTTPException(422, "Assignee cannot answer audit work")
        conditions = ["c.audit_id=%s"]
        params: list = [audit_id]
        if control_ids is not None:
            conditions.append("c.id IN (" + ",".join("%s" for _ in control_ids) + ")")
            params.extend(control_ids)
        else:
            if status:
                conditions.append("c.status=%s")
                params.append(status)
            if risk_level:
                conditions.append("c.risk_level=%s")
                params.append(risk_level)
        lock = "" if isinstance(db, _SqliteConnWrapper) else " FOR UPDATE"
        rows = db.execute("SELECT c.id, c.assignee_id, c.due_date FROM grid_controls c WHERE "
                          + " AND ".join(conditions) + " ORDER BY c.id LIMIT 501" + lock, params).fetchall()
        if len(rows) > MAX_CONTROLS:
            raise HTTPException(422, f"More than {MAX_CONTROLS} controls match; narrow the filters")
        if control_ids is not None and len(rows) != len(control_ids):
            raise HTTPException(404, "A selected control is outside this audit")
        changed = 0
        for row in rows:
            # A blank due date keeps each control's own date; only a given date replaces it.
            new_due = due_date if due_date is not None else row["due_date"]
            if row["assignee_id"] == person["id"] and str(row["due_date"] or "") == str(new_due or ""):
                continue
            db.execute("UPDATE grid_controls SET assignee_id=%s, due_date=%s WHERE id=%s",
                       (person["id"], new_due, row["id"]))
            changed += 1
        if changed:
            db.execute("INSERT INTO notifications (user_id, module, title, message, link) "
                       "VALUES (%s,%s,%s,%s,%s)",
                       (person["id"], "grid", "Audit controls assigned",
                        f"{changed} control(s) assigned to you. Open the audit for details.",
                        f"/grid/audits/{audit_id}"))
        db.commit()
        return {"matched": len(rows), "changed": changed, "assignee_id": person["id"]}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
