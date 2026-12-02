"""The team of one GRID audit (audit workflow plan, A2).

Who may work on an audit, beyond reading it:
- An Audit Lead (or a super admin) keeps unit-wide rights, as before: `works_unit_wide`.
- An internal Auditor works on the audits they are on the team of, and on a control assigned to them.
- An External Auditor whose only GRID access is that role reads only the audits they are on the team of (owner
  decision D2). They never write: the team adds reading, not rights.

Team members are active people of the audit's own organization who hold the matching role and whose business unit
covers the audit. The picker and the list return names and ids only, never emails.
"""
from fastapi import HTTPException

from core.rbac import (
    AUDIT_LEAD, AUDITOR, EXTERNAL_AUDITOR, ROLE_LABELS, has_capability, has_role,
)
from database import get_db
from modules.grid.assignments import _audit, _covers, _now, _person

TEAM_ROLES = {"lead": AUDIT_LEAD, "auditor": AUDITOR, "external": EXTERNAL_AUDITOR}
TEAM_ROLE_LABELS = {"lead": "Audit Lead", "auditor": "Internal auditor", "external": "External auditor"}
WORKING_ROLES = ("lead", "auditor")


def works_unit_wide(user: dict | None) -> bool:
    """An Audit Lead or super admin: works on every audit in their unit without being on its team."""
    return bool(user) and (bool(user.get("is_super_admin")) or has_capability(user, "grid.control.update_any"))


def reads_team_audits_only(user: dict | None) -> bool:
    """True for a person whose only way into GRID is the External Auditor role."""
    if not user or user.get("is_super_admin") or not has_role(user, EXTERNAL_AUDITOR):
        return False
    others = {"roles": [r for r in (user.get("roles") or []) if r != EXTERNAL_AUDITOR]}
    return not has_capability(others, "module.grid.access")


def team_audit_ids(user_id: int, roles: tuple = ("lead", "auditor", "external")) -> set[int]:
    db = get_db()
    try:
        ph = ",".join(["%s"] * len(roles))
        rows = db.execute(f"SELECT audit_id FROM grid_audit_team WHERE user_id=%s AND team_role IN ({ph})",
                          (user_id, *roles)).fetchall()
        return {r["audit_id"] for r in rows}
    finally:
        db.close()


def visible_audit_ids(user: dict) -> "set[int] | None":
    """The audits this person may read, or None when the business unit scope alone decides."""
    return team_audit_ids(int(user["id"])) if reads_team_audits_only(user) else None


def may_read(user: dict, audit_id) -> bool:
    visible = visible_audit_ids(user)
    return visible is None or audit_id in visible


def on_team(audit_id: int, user_id: int, roles: tuple = WORKING_ROLES) -> bool:
    return audit_id in team_audit_ids(user_id, roles)


def may_work_on(user: dict, audit_id: int, *, assignee_id=None) -> bool:
    """Unit-wide lead, a working member of the team, or the person the control is assigned to."""
    if works_unit_wide(user):
        return True
    if assignee_id is not None and assignee_id == user.get("id"):
        return True
    return on_team(audit_id, int(user["id"]))


def list_team(actor: dict, audit_id: int) -> list[dict]:
    db = get_db()
    try:
        _audit(db, actor, audit_id)
        rows = db.execute(
            "SELECT t.user_id, t.team_role, t.added_at, u.full_name FROM grid_audit_team t "
            "JOIN users u ON u.id=t.user_id WHERE t.audit_id=%s ORDER BY t.team_role, u.full_name",
            (audit_id,)).fetchall()
        return [{"user_id": r["user_id"], "full_name": r["full_name"], "team_role": r["team_role"],
                 "team_role_label": TEAM_ROLE_LABELS[r["team_role"]], "added_at": r["added_at"]} for r in rows]
    finally:
        db.close()


def candidates(actor: dict, audit_id: int) -> list[dict]:
    """People who could join: same organization, active, holding a team role, and covering the audit's unit."""
    db = get_db()
    try:
        audit = _audit(db, actor, audit_id)
        rows = db.execute(
            "SELECT u.id, u.full_name, u.business_unit_id, r.role_key FROM users u "
            "JOIN user_roles r ON r.user_id=u.id WHERE u.org_id=%s AND u.is_active=1 AND u.deleted_at IS NULL "
            "AND r.role_key IN (%s,%s,%s) ORDER BY u.full_name, r.role_key",
            (actor.get("org_id"), AUDIT_LEAD, AUDITOR, EXTERNAL_AUDITOR)).fetchall()
        taken = {r["user_id"] for r in db.execute(
            "SELECT user_id FROM grid_audit_team WHERE audit_id=%s", (audit_id,)).fetchall()}
        by_role = {v: k for k, v in TEAM_ROLES.items()}
        out = []
        for r in rows:
            if r["id"] in taken or not _covers(db, {"business_unit_id": r["business_unit_id"]},
                                                audit["business_unit_id"]):
                continue
            team_role = by_role[r["role_key"]]
            out.append({"user_id": r["id"], "full_name": r["full_name"], "team_role": team_role,
                        "team_role_label": TEAM_ROLE_LABELS[team_role]})
        return out
    finally:
        db.close()


def _locked_or_423(audit: dict) -> None:
    if audit.get("is_locked"):
        raise HTTPException(423, "Audit is locked and cannot be modified")


def add_member(actor: dict, audit_id: int, user_id, team_role) -> dict:
    if team_role not in TEAM_ROLES:
        raise HTTPException(422, "Choose lead, auditor or external")
    db = get_db()
    try:
        audit = _audit(db, actor, audit_id)
        _locked_or_423(audit)
        person = _person(db, actor, user_id)
        role_key = TEAM_ROLES[team_role]
        if role_key not in person["roles"]:
            raise HTTPException(422, f"{person['full_name']} does not hold the {ROLE_LABELS[role_key]} role")
        if not _covers(db, person, audit["business_unit_id"]):
            raise HTTPException(422, f"{person['full_name']} works outside this audit's business unit")
        added = db.execute(
            "INSERT INTO grid_audit_team (audit_id, user_id, team_role, added_by, added_at) VALUES (%s,%s,%s,%s,%s) "
            "ON CONFLICT (audit_id, user_id) DO NOTHING",
            (audit_id, person["id"], team_role, actor["id"], _now())).rowcount
        if not added:
            raise HTTPException(409, f"{person['full_name']} is already on this audit's team")
        db.commit()
        return {"full_name": person["full_name"], "team_role": team_role}
    finally:
        db.close()


def remove_member(actor: dict, audit_id: int, user_id: int) -> None:
    db = get_db()
    try:
        audit = _audit(db, actor, audit_id)
        _locked_or_423(audit)
        gone = db.execute("DELETE FROM grid_audit_team WHERE audit_id=%s AND user_id=%s",
                          (audit_id, user_id)).rowcount
        if not gone:
            raise HTTPException(404, "Not on this audit's team")
        db.commit()
    finally:
        db.close()


def seed_lead(db, audit_id: int, lead_id) -> None:
    """The audit's lead joins its team when the audit is created (same transaction as the audit)."""
    if lead_id:
        db.execute("INSERT INTO grid_audit_team (audit_id, user_id, team_role, added_by, added_at) "
                   "VALUES (%s,%s,'lead',%s,%s) ON CONFLICT (audit_id, user_id) DO NOTHING",
                   (audit_id, lead_id, lead_id, _now()))
