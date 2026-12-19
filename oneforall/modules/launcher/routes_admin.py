"""
Admin routes — user management, audit logs, API keys, webhooks.
"""
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, HTTPException, Request, Form, UploadFile, File
from core.sanitize import sanitize_str as _s
from fastapi.responses import HTMLResponse, RedirectResponse

from core.outbound_http import validate_outbound_url, OutboundURLError
from core.webhooks import send_test_ping
from core.middleware import check_rate_limit, record_failed_login
from database import insert_returning_id, tenant_context
from modules.sentinel.data_service import get_setting  # org policy (read); writes use _save_mfa_policy
from modules.launcher._route_helpers import (
    _JSONResp, _require_cap, require_auth, has_capability, log_audit,
    get_db, hash_password, shell_ctx, templates, shell_templates, secrets,
    _gen_temp_password, _render_admin_users, _hash_api_key,
    generate_csrf_token, validate_csrf,
    EMPLOYEE, ALL_ROLES, ROLE_LABELS,
    csv, io, json_lib, Response,
    _json_body,)
from core.sql_like import ci_like, like_pattern
from core.best_effort import swallowed
from core.report_kit import identity
from core.report_kit.identity import download_headers
from core.timeutils import utcnow

router = APIRouter()


def _target_user(db, uid: int, admin: dict):
    """Return user row scoped to admin's org, or None if not found / wrong org.

    Platform super-admins (is_super_admin=1) bypass the org filter so they can
    act on any user. Org-level admins are restricted to their own org_id.
    """
    if admin.get("is_super_admin"):
        return db.execute(
            "SELECT id, username, full_name, email, org_id, business_unit_id "
            "FROM users WHERE id=%s", (uid,)
        ).fetchone()
    return db.execute(
        "SELECT id, username, full_name, email, org_id, business_unit_id "
        "FROM users WHERE id=%s AND org_id=%s",
        (uid, admin.get("org_id")),
    ).fetchone()


# ── PLAN-33 Phase 2: safe delete ────────────────────────────────────────────
# Best-effort map of the schema's known user-referencing columns, used for
# both the pre-delete impact preview and the hard-delete "zero references"
# gate. Not exhaustive (created_by/owner_id columns exist on dozens of module
# tables) — covers the highest-signal ownership/activity points plus audit_log,
# which alone catches virtually any account that has ever done anything.
# Soft delete (the default, always-safe path below) never relies on this list
# since it never removes a row.
_USER_REFERENCE_TABLES = [
    ("audit_log",          ["user_id"],                "audit log entries"),
    ("erm_enterprise_risks", ["owner_id", "reviewer_id"], "ERM risk(s)"),
    ("task_board",         ["assigned_to", "created_by"], "task(s)"),
    ("business_units",     ["head_user_id"],           "business unit(s) headed"),
    ("departments",        ["head_user_id"],           "department(s) headed"),
    ("calendar_events",    ["assigned_to", "created_by"], "calendar event(s)"),
    ("workflow_instances", ["started_by"],             "workflow(s) started"),
    ("email_reminders",    ["recipient_id", "created_by"], "reminder(s)"),
    ("evidence_items",     ["uploaded_by"],            "evidence item(s)"),
    # GRID finding history, comments and mentions reference the person; the database refuses to drop them silently.
    ("grid_nc_events",     ["actor_id"],               "finding history entries"),
    ("grid_nc_comments",   ["user_id"],                "finding comment(s)"),
    ("grid_nc_mentions",   ["user_id"],                "finding mention(s)"),
]


def _user_reference_counts(db, uid: int) -> dict:
    """{label: count} of rows referencing this user across the known
    ownership/activity tables above. Used for the delete impact preview and
    the hard-delete safety gate."""
    counts = {}
    for table, cols, label in _USER_REFERENCE_TABLES:
        where = " OR ".join(f"{c}=%s" for c in cols)
        try:
            n = db.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {where}",
                tuple([uid] * len(cols)),
            ).fetchone()[0]
        except Exception:
            swallowed("_user_reference_counts")
            n = 0
        if n:
            counts[label] = counts.get(label, 0) + n
    return counts


def _validate_webhook_url(url: str) -> None:
    """Raise HTTP 400 if the URL fails the shared outbound policy
    (core/outbound_http.py, PLAN-36 T05 / findings.md F07): HTTPS only, no
    embedded credentials, and every DNS answer for the host must be a
    public address -- resolved for real, not guessed from a string prefix.

    Kept as a thin HTTPException-raising wrapper so every existing call
    site (webhook create/update, Slack/Teams/WhatsApp connector save)
    keeps working unchanged; the actual policy lives in one place.
    """
    try:
        validate_outbound_url(url)
    except OutboundURLError as exc:
        raise HTTPException(status_code=400, detail=f"Webhook URL rejected: {exc}") from None


# ── Admin User Management ───────────────────────────────────────────────────

@router.get("/admin/users", response_class=HTMLResponse)
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def admin_users_page(request: Request):
    return _render_admin_users(request, request.state.user)


@router.post("/admin/users/create")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def admin_create_user(request: Request,
                             username: str = Form(...),
                             email: str = Form(...),
                             full_name: str = Form(...),
                             target_org_id: str = Form(""),
                             csrf_token: str = Form("")):
    admin = request.state.user
    if not validate_csrf(request, csrf_token):
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Invalid request. Please try again."})
    username = _s(username or "")
    email = _s(email or "").lower()
    full_name = _s(full_name or "")
    if not (username and email and full_name):
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Username, email, and full name are all required."})

    # Determine target org. Super admins may target any active org; other admins
    # can only create users in their own org.
    target_oid = admin.get("org_id")
    if admin.get("is_super_admin") and target_org_id:
        try:
            target_oid = int(target_org_id)
        except (TypeError, ValueError):
            return _render_admin_users(request, admin,
                {"type": "error", "message": "Invalid organization selection."})

    db = get_db()
    try:
        # Validate target org exists and is active (super admins only path).
        if admin.get("is_super_admin"):
            org_row = db.execute(
                "SELECT id FROM organizations WHERE id=%s AND status='active'",
                (target_oid,),
            ).fetchone()
            if not org_row:
                return _render_admin_users(request, admin,
                    {"type": "error", "message": "Target organization not found or inactive."})

        dup = db.execute(
            "SELECT id FROM users WHERE username=%s OR email=%s",
            (username, email),
        ).fetchone()
        if dup:
            return _render_admin_users(request, admin,
                {"type": "error", "message": "A user with that username or email already exists."})

        temp_pw = _gen_temp_password()
        initials = "".join(w[0].upper() for w in full_name.split()[:2]) or "?"
        new_id = insert_returning_id(db, """
            INSERT INTO users
            (username, email, full_name, password_hash, is_active,
             must_change_password, avatar_initials, org_id)
            VALUES (%s, %s, %s, %s, 1, 1, %s, %s)
        """, (username, email, full_name, hash_password(temp_pw), initials,
              target_oid))
        db.execute(
            "INSERT INTO user_roles (user_id, role_key, granted_by) "
            "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (new_id, EMPLOYEE, int(admin["id"])),
        )
        db.commit()
        log_audit(admin, "platform", "Created user " + username,
                  "user", new_id)
    finally:
        db.close()

    return _render_admin_users(request, admin, {
        "type": "new_user",
        "username": username,
        "full_name": full_name,
        "temp_password": temp_pw,
    })


@router.post("/admin/users/{uid}/roles/grant")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def admin_grant_role(request: Request, uid: int,
                            role_key: str = Form(...),
                            csrf_token: str = Form("")):
    admin = request.state.user
    if not validate_csrf(request, csrf_token):
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Invalid request. Please try again."})
    role_key = (role_key or "").strip()
    if role_key not in ALL_ROLES:
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Unknown role: " + role_key})
    from core.rbac import SUPER_ADMIN
    if role_key == SUPER_ADMIN and not admin.get("is_super_admin"):
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Only a super administrator can grant the Super Administrator role."})
    db = get_db()
    try:
        target = _target_user(db, uid, admin)
        if not target:
            return _render_admin_users(request, admin,
                {"type": "error", "message": "User not found."})
        from core.rbac import EXCLUSIVE_ROLES, role_combination_error
        held = _held_roles(db, uid)
        # Employee, which every new account starts with, gives way to a role that is held alone (decision D1).
        drop_employee = role_key in EXCLUSIVE_ROLES and held <= {EMPLOYEE}
        problem = role_combination_error((held - {EMPLOYEE} if drop_employee else held) | {role_key})
        if problem:
            return _render_admin_users(request, admin, {"type": "error", "message": problem})
        if drop_employee:
            db.execute("DELETE FROM user_roles WHERE user_id=%s AND role_key=%s", (uid, EMPLOYEE))
        db.execute(
            "INSERT INTO user_roles (user_id, role_key, granted_by) "
            "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (uid, role_key, int(admin["id"])),
        )
        db.commit()
        log_audit(admin, "platform",
                  "Granted role '" + role_key + "' to " + target["username"],
                  "user", uid, role_key)
    finally:
        db.close()
    return RedirectResponse("/admin/users", status_code=302)


def _held_roles(db, uid: int) -> set:
    return {r["role_key"] for r in db.execute("SELECT role_key FROM user_roles WHERE user_id=%s", (uid,)).fetchall()}


_AUDITOR_TYPES = {"none": None, "internal": "auditor", "external": "external_auditor"}
_AUDITOR_TYPE_LABELS = {"none": "None", "internal": "Internal", "external": "External"}


@router.post("/admin/users/{uid}/auditor-type")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def admin_set_auditor_type(request: Request, uid: int,
                                 auditor_type: str = Form(...),
                                 csrf_token: str = Form("")):
    """The Auditor role's Internal/External switch (audit workflow plan, A1): swaps the two roles in one transaction.
    External is held alone (decision D1), so it is refused while the person holds any role other than Employee."""
    admin = request.state.user
    if not validate_csrf(request, csrf_token):
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Invalid request. Please try again."})
    if auditor_type not in _AUDITOR_TYPES:
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Choose None, Internal or External."})
    from core.rbac import role_combination_error
    db = get_db()
    try:
        target = _target_user(db, uid, admin)
        if not target:
            return _render_admin_users(request, admin,
                {"type": "error", "message": "User not found."})
        held = _held_roles(db, uid)
        before = ("external" if "external_auditor" in held else "internal" if "auditor" in held else "none")
        if before == auditor_type and not ({"auditor", "external_auditor"} <= held):
            return RedirectResponse("/admin/users", status_code=302)
        after = held - {"auditor", "external_auditor"}
        if auditor_type == "external":
            after -= {EMPLOYEE}
        if _AUDITOR_TYPES[auditor_type]:
            after.add(_AUDITOR_TYPES[auditor_type])
        if not after:
            after = {EMPLOYEE}
        problem = role_combination_error(after)
        if problem:
            return _render_admin_users(request, admin, {"type": "error", "message": problem + (
                " Remove the other roles first." if auditor_type == "external" else "")})
        for role in held - after:
            db.execute("DELETE FROM user_roles WHERE user_id=%s AND role_key=%s", (uid, role))
        for role in after - held:
            db.execute("INSERT INTO user_roles (user_id, role_key, granted_by) VALUES (%s, %s, %s) "
                       "ON CONFLICT DO NOTHING", (uid, role, int(admin["id"])))
        db.commit()
        log_audit(admin, "platform",
                  f"Auditor type changed from {_AUDITOR_TYPE_LABELS[before]} to "
                  f"{_AUDITOR_TYPE_LABELS[auditor_type]} for {target['username']}",
                  "user", uid, auditor_type)
    finally:
        db.close()
    return RedirectResponse("/admin/users", status_code=302)


@router.post("/admin/users/{uid}/roles/revoke")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def admin_revoke_role(request: Request, uid: int,
                             role_key: str = Form(...),
                             csrf_token: str = Form("")):
    admin = request.state.user
    if not validate_csrf(request, csrf_token):
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Invalid request. Please try again."})
    from core.rbac import SUPER_ADMIN
    if role_key == SUPER_ADMIN and not admin.get("is_super_admin"):
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Only a super administrator can revoke the Super Administrator role."})
    db = get_db()
    try:
        target = _target_user(db, uid, admin)
        if not target:
            return _render_admin_users(request, admin,
                {"type": "error", "message": "User not found."})

        # Safety: never let the last org-level admin lose their role.
        from core.rbac import SUPER_ADMIN
        if role_key == SUPER_ADMIN:
            scope_org_id = target["org_id"]
            others = db.execute(
                "SELECT COUNT(*) FROM user_roles ur "
                "JOIN users u ON u.id = ur.user_id "
                "WHERE ur.role_key=%s AND ur.user_id!=%s AND u.org_id=%s",
                (SUPER_ADMIN, uid, scope_org_id),
            ).fetchone()[0]
            if others == 0:
                return _render_admin_users(request, admin, {
                    "type": "error",
                    "message": "Cannot revoke the last admin role."
                })

        db.execute(
            "DELETE FROM user_roles WHERE user_id=%s AND role_key=%s",
            (uid, role_key),
        )
        # Ensure every user keeps at least one role.
        remaining = db.execute(
            "SELECT 1 FROM user_roles WHERE user_id=%s LIMIT 1", (uid,)
        ).fetchone()
        if not remaining:
            db.execute(
                "INSERT INTO user_roles (user_id, role_key, granted_by) "
                "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (uid, EMPLOYEE, int(admin["id"])),
            )
        db.commit()
        log_audit(admin, "platform",
                  "Revoked role '" + role_key + "' from " + target["username"],
                  "user", uid, role_key)
    finally:
        db.close()
    return RedirectResponse("/admin/users", status_code=302)


@router.post("/admin/users/{uid}/deactivate")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def admin_deactivate_user(request: Request, uid: int,
                                 csrf_token: str = Form("")):
    admin = request.state.user
    if not validate_csrf(request, csrf_token):
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Invalid request. Please try again."})
    if int(admin["id"]) == uid:
        return _render_admin_users(request, admin,
            {"type": "error", "message": "You cannot deactivate your own account."})
    db = get_db()
    try:
        target = _target_user(db, uid, admin)
        if not target:
            return _render_admin_users(request, admin,
                {"type": "error", "message": "User not found."})

        from core.rbac import SUPER_ADMIN
        is_target_admin = db.execute(
            "SELECT 1 FROM user_roles WHERE user_id=%s AND role_key=%s",
            (uid, SUPER_ADMIN),
        ).fetchone()
        if is_target_admin:
            scope_org_id = target["org_id"]
            other_active = db.execute("""
                SELECT COUNT(*) FROM users u
                JOIN user_roles ur ON ur.user_id=u.id
                WHERE ur.role_key=%s AND u.is_active=1 AND u.id!=%s AND u.org_id=%s
            """, (SUPER_ADMIN, uid, scope_org_id)).fetchone()[0]
            if other_active == 0:
                return _render_admin_users(request, admin, {
                    "type": "error",
                    "message": "Cannot deactivate the last active admin."
                })

        db.execute("UPDATE users SET is_active=0 WHERE id=%s", (uid,))
        db.commit()
        log_audit(admin, "platform",
                  "Deactivated user " + target["username"],
                  "user", uid)
    finally:
        db.close()
    return RedirectResponse("/admin/users", status_code=302)


@router.post("/admin/users/{uid}/activate")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def admin_activate_user(request: Request, uid: int,
                               csrf_token: str = Form("")):
    admin = request.state.user
    if not validate_csrf(request, csrf_token):
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Invalid request. Please try again."})
    db = get_db()
    try:
        target = _target_user(db, uid, admin)
        if not target:
            return _render_admin_users(request, admin,
                {"type": "error", "message": "User not found."})
        db.execute("UPDATE users SET is_active=1 WHERE id=%s", (uid,))
        db.commit()
        log_audit(admin, "platform",
                  "Activated user " + target["username"],
                  "user", uid)
    finally:
        db.close()
    return RedirectResponse("/admin/users", status_code=302)


# ── PLAN-33 Phase 2: safe delete ────────────────────────────────────────────

@router.get("/admin/api/users/{uid}/impact")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def api_admin_user_impact(request: Request, uid: int):
    """Ownership/activity summary shown before a delete, so the admin sees
    what they're about to hide/remove (audit trail entries, owned risks,
    tasks, etc). Best-effort — see _USER_REFERENCE_TABLES."""
    admin = request.state.user
    db = get_db()
    try:
        target = _target_user(db, uid, admin)
        if not target:
            return _JSONResp({"error": "User not found."}, status_code=404)
        counts = _user_reference_counts(db, uid)
    finally:
        db.close()
    return _JSONResp({"username": target["username"], "references": counts})


@router.post("/admin/users/{uid}/delete")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def admin_delete_user(request: Request, uid: int,
                             csrf_token: str = Form("")):
    """Safe delete: hide the user, clear their sessions, block login. Fully
    reversible via Restore. Never removes the row, so audit history and
    ownership references stay intact and attributable."""
    admin = request.state.user
    if not validate_csrf(request, csrf_token):
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Invalid request. Please try again."})
    if int(admin["id"]) == uid:
        return _render_admin_users(request, admin,
            {"type": "error", "message": "You cannot delete your own account."})
    db = get_db()
    try:
        target = _target_user(db, uid, admin)
        if not target:
            return _render_admin_users(request, admin,
                {"type": "error", "message": "User not found."})

        from core.rbac import SUPER_ADMIN
        is_target_admin = db.execute(
            "SELECT 1 FROM user_roles WHERE user_id=%s AND role_key=%s",
            (uid, SUPER_ADMIN),
        ).fetchone()
        if is_target_admin:
            scope_org_id = target["org_id"]
            other_active = db.execute("""
                SELECT COUNT(*) FROM users u
                JOIN user_roles ur ON ur.user_id=u.id
                WHERE ur.role_key=%s AND u.is_active=1 AND u.deleted_at IS NULL
                      AND u.id!=%s AND u.org_id=%s
            """, (SUPER_ADMIN, uid, scope_org_id)).fetchone()[0]
            if other_active == 0:
                return _render_admin_users(request, admin, {
                    "type": "error",
                    "message": "Cannot delete the last active admin."
                })

        db.execute(
            "UPDATE users SET deleted_at=CURRENT_TIMESTAMP, is_active=0 WHERE id=%s",
            (uid,),
        )
        db.execute("DELETE FROM sessions WHERE user_id=%s", (uid,))
        db.commit()
        log_audit(admin, "platform",
                  "Deleted (soft) user " + target["username"],
                  "user", uid)
    finally:
        db.close()
    return RedirectResponse("/admin/users", status_code=302)


@router.post("/admin/users/{uid}/restore")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def admin_restore_user(request: Request, uid: int,
                              csrf_token: str = Form("")):
    """Reverse a safe delete. Leaves the account inactive — an explicit
    Reactivate is still required before the user can log in again."""
    admin = request.state.user
    if not validate_csrf(request, csrf_token):
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Invalid request. Please try again."})
    db = get_db()
    try:
        target = _target_user(db, uid, admin)
        if not target:
            return _render_admin_users(request, admin,
                {"type": "error", "message": "User not found."})
        db.execute("UPDATE users SET deleted_at=NULL WHERE id=%s", (uid,))
        db.commit()
        log_audit(admin, "platform",
                  "Restored user " + target["username"],
                  "user", uid)
    finally:
        db.close()
    return RedirectResponse("/admin/users?show_deleted=1", status_code=302)


@router.post("/admin/users/{uid}/hard-delete")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def admin_hard_delete_user(request: Request, uid: int,
                                  csrf_token: str = Form("")):
    """Permanently remove the row. Only allowed when the user has zero
    references across the known ownership/activity tables (see
    _USER_REFERENCE_TABLES) -- e.g. a just-created account made by mistake.
    Refuses (falls back to the safe delete above) if anything references it."""
    admin = request.state.user
    if not validate_csrf(request, csrf_token):
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Invalid request. Please try again."})
    if int(admin["id"]) == uid:
        return _render_admin_users(request, admin,
            {"type": "error", "message": "You cannot delete your own account."})
    db = get_db()
    try:
        target = _target_user(db, uid, admin)
        if not target:
            return _render_admin_users(request, admin,
                {"type": "error", "message": "User not found."})

        counts = _user_reference_counts(db, uid)
        if counts:
            parts = ", ".join(f"{n} {label}" for label, n in counts.items())
            return _render_admin_users(request, admin, {
                "type": "error",
                "message": (
                    f"Cannot permanently delete {target['username']}: still "
                    f"referenced by {parts}. Use Delete (safe) instead."
                ),
            })

        from core.rbac import SUPER_ADMIN
        is_target_admin = db.execute(
            "SELECT 1 FROM user_roles WHERE user_id=%s AND role_key=%s",
            (uid, SUPER_ADMIN),
        ).fetchone()
        if is_target_admin:
            scope_org_id = target["org_id"]
            other_active = db.execute("""
                SELECT COUNT(*) FROM users u
                JOIN user_roles ur ON ur.user_id=u.id
                WHERE ur.role_key=%s AND u.is_active=1 AND u.deleted_at IS NULL
                      AND u.id!=%s AND u.org_id=%s
            """, (SUPER_ADMIN, uid, scope_org_id)).fetchone()[0]
            if other_active == 0:
                return _render_admin_users(request, admin, {
                    "type": "error",
                    "message": "Cannot delete the last active admin."
                })

        username = target["username"]
        db.execute("DELETE FROM sessions WHERE user_id=%s", (uid,))
        db.execute("DELETE FROM password_reset_tokens WHERE user_id=%s", (uid,))
        db.execute("DELETE FROM user_roles WHERE user_id=%s", (uid,))
        db.execute("DELETE FROM users WHERE id=%s", (uid,))
        db.commit()
        log_audit(admin, "platform",
                  "Permanently deleted user " + username,
                  "user", uid)
    finally:
        db.close()
    return RedirectResponse("/admin/users", status_code=302)


@router.post("/admin/users/{uid}/reset-password")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def admin_reset_password(request: Request, uid: int,
                                csrf_token: str = Form("")):
    admin = request.state.user
    if not validate_csrf(request, csrf_token):
        return _render_admin_users(request, admin,
            {"type": "error", "message": "Invalid request. Please try again."})
    db = get_db()
    try:
        target = _target_user(db, uid, admin)
        if not target:
            return _render_admin_users(request, admin,
                {"type": "error", "message": "User not found."})
        temp_pw = _gen_temp_password()
        db.execute(
            "UPDATE users SET password_hash=%s, must_change_password=1 WHERE id=%s",
            (hash_password(temp_pw), uid),
        )
        db.execute("DELETE FROM sessions WHERE user_id=%s", (uid,))
        # A self-service reset link sent earlier must not undo the administrator's reset.
        from core.password_reset import void_links_in_db
        void_links_in_db(db, uid)
        db.commit()
        log_audit(admin, "platform",
                  "Reset password for " + target["username"],
                  "user", uid)
    finally:
        db.close()
    return _render_admin_users(request, admin, {
        "type": "reset_pw",
        "username": target["username"],
        "full_name": target["full_name"],
        "temp_password": temp_pw,
    })


@router.patch("/api/admin/users/{uid}")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def api_admin_patch_user(request: Request, uid: int):
    """Edit profile fields only. SBU moves use the controlled transfer API."""
    import re as _re
    admin = request.state.user

    # JSON API endpoints rely on session auth + same-origin middleware,
    # not a form token — consistent with all other /api/admin/* endpoints.

    try:
        data = await _json_body(request)
    except Exception:
        return _JSONResp({"success": False, "error": "Invalid JSON body."}, status_code=400)

    full_name = (data.get("full_name") or "").strip()
    email     = (data.get("email") or "").strip().lower()

    if not full_name:
        return _JSONResp({"success": False, "error": "Full name cannot be empty."})
    if len(full_name) > 120:
        return _JSONResp({"success": False, "error": "Full name must be 120 characters or fewer."})
    if not email or not _re.match(r"^[^@\s]+@[^@\s.]+\.[^@\s]+$", email):
        return _JSONResp({"success": False, "error": "Enter a valid email address."})
    if len(email) > 254:
        return _JSONResp({"success": False, "error": "Email address is too long."})

    db = get_db()
    try:
        target = _target_user(db, uid, admin)
        if not target:
            return _JSONResp({"success": False, "error": "User not found."}, status_code=404)

        conflict = db.execute(
            "SELECT id FROM users WHERE email=%s AND id!=%s", (email, uid)
        ).fetchone()
        if conflict:
            return _JSONResp(
                {"success": False, "error": "That email address is already in use by another account."}
            )

        avatar_initials = "".join(w[0].upper() for w in full_name.split()[:2]) or "?"
        db.execute(
            "UPDATE users SET full_name=%s, email=%s, avatar_initials=%s, "
            "updated_at=CURRENT_TIMESTAMP WHERE id=%s",
            (full_name, email, avatar_initials, uid),
        )
        db.commit()
        log_audit(
            admin, "platform",
            f"Updated profile for {target['username']}: full_name='{full_name}', email='{email}'",
            "user", uid,
        )
    finally:
        db.close()

    return _JSONResp({
        "success": True,
        "full_name": full_name,
        "email": email,
        "avatar_initials": avatar_initials,
        "business_unit_id": target["business_unit_id"],
    })


def _transfer_target_error(admin: dict, target) -> str | None:
    if not target:
        return "User not found."
    if int(target["id"]) == int(admin["id"]):
        return "You cannot transfer your own account."
    if target["org_id"] is None or admin.get("org_id") is None:
        return "Both the administrator and user must belong to an organization."
    if int(target["org_id"]) != int(admin["org_id"]):
        return (
            "Open the target organization's tenant before moving this user. "
            "Cross-organization transfers are not supported by this workflow."
        )
    return None


@router.get("/api/admin/users/{uid}/business-unit-transfer-preview")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def api_admin_user_transfer_preview(request: Request, uid: int):
    admin = request.state.user
    if not has_capability(admin, "governance.bu.assign"):
        return _JSONResp({"success": False, "error": "SBU assignment permission required."}, status_code=403)
    try:
        to_bu_id = int(request.query_params.get("to_business_unit_id", ""))
    except (TypeError, ValueError):
        return _JSONResp({"success": False, "error": "Choose a destination business unit."}, status_code=400)

    db = get_db()
    try:
        target = _target_user(db, uid, admin)
        error = _transfer_target_error(admin, target)
    finally:
        db.close()
    if error:
        status = 404 if not target else 409
        return _JSONResp({"success": False, "error": error}, status_code=status)

    from modules.governance.data_service import (
        BusinessUnitTransferError,
        preview_user_business_unit_transfer,
    )
    try:
        preview = preview_user_business_unit_transfer(uid, to_bu_id, target["org_id"])
    except BusinessUnitTransferError as exc:
        return _JSONResp({"success": False, "error": str(exc)}, status_code=409)
    return _JSONResp({"success": True, "preview": preview})


@router.post("/api/admin/users/{uid}/business-unit-transfer")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def api_admin_user_transfer(request: Request, uid: int):
    admin = request.state.user
    if not has_capability(admin, "governance.bu.assign"):
        return _JSONResp({"success": False, "error": "SBU assignment permission required."}, status_code=403)
    try:
        data = await _json_body(request)
        to_bu_id = int(data.get("to_business_unit_id"))
    except (TypeError, ValueError):
        return _JSONResp({"success": False, "error": "Choose a destination business unit."}, status_code=400)

    db = get_db()
    try:
        target = _target_user(db, uid, admin)
        error = _transfer_target_error(admin, target)
    finally:
        db.close()
    if error:
        status = 404 if not target else 409
        return _JSONResp({"success": False, "error": error}, status_code=status)

    from modules.governance.data_service import (
        BusinessUnitTransferError,
        transfer_user_business_unit,
    )
    try:
        result = transfer_user_business_unit(
            uid,
            to_bu_id,
            target["org_id"],
            int(admin["id"]),
            data.get("reason") or "",
            handover_confirmed=data.get("handover_confirmed") is True,
            roles_reviewed=data.get("roles_reviewed") is True,
        )
    except BusinessUnitTransferError as exc:
        return _JSONResp({"success": False, "error": str(exc)}, status_code=409)

    old_name = result["current_business_unit"]["name"]
    new_name = result["destination_business_unit"]["name"]
    log_audit(
        admin,
        "governance",
        f"Transferred {target['username']} from {old_name} to {new_name}; "
        f"transfer_id={result['transfer_id']}; reason={data.get('reason', '').strip()}",
        "business_unit_transfer",
        result["transfer_id"],
    )
    return _JSONResp({"success": True, "transfer": result})


# ═════════════════════════════════════════════════════════════════════════════
# ADMIN — BULK USER IMPORT / EXPORT (PLAN-33 Phase 3)
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/admin/api/users/template")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def api_admin_users_template(request: Request):
    """Downloadable .xlsx template with the expected columns plus reference
    sheets listing this tenant's valid Business Unit names and role keys, so
    imports don't fail on typos."""
    import openpyxl
    admin = request.state.user
    is_super = bool(admin.get("is_super_admin"))
    db = get_db()
    try:
        bu_rows = db.execute(
            "SELECT name FROM business_units WHERE is_active=1 ORDER BY name"
        ).fetchall()
        bu_names = [b["name"] for b in bu_rows]
    finally:
        db.close()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Users"
    headers = ["Full Name", "Email", "Username (optional)", "Roles (comma-separated)", "Business Unit (SBU)"]
    if is_super:
        headers.append("Organization (super-admin only)")
    ws.append(headers)
    example = ["Tatenda Chikomba", "tatenda@example.com", "", "employee", bu_names[0] if bu_names else ""]
    if is_super:
        example.append("")
    ws.append(example)

    ref = wb.create_sheet("Valid Business Units")
    ref.append(["Business Unit Name"])
    for name in bu_names:
        ref.append([name])

    roles_sheet = wb.create_sheet("Valid Roles")
    roles_sheet.append(["Role Key", "Label"])
    for rk in ALL_ROLES:
        if rk == "super_admin" and not is_super:
            continue
        roles_sheet.append([rk, ROLE_LABELS.get(rk, rk)])

    buf = io.BytesIO()
    wb.save(buf)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=download_headers("user_import_template.xlsx"),
    )


@router.get("/admin/api/users/export")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def api_admin_users_export(request: Request):
    """Export the current (non-deleted) user list to .xlsx: a cover, a summary with charts and the `Users` sheet, whose columns
    are the importer's own, so the file round-trips (the importer reads the sheet named Users)."""
    from starlette.concurrency import run_in_threadpool
    from core.report_kit.render_xlsx import render_xlsx
    from modules.launcher.user_export import users_report
    admin = request.state.user
    is_super = bool(admin.get("is_super_admin"))
    db = get_db()
    try:
        if is_super:
            rows = db.execute(
                "SELECT u.id, u.username, u.email, u.full_name, u.is_active, "
                "o.name AS org_name, "
                "(SELECT name FROM business_units WHERE id=u.business_unit_id) AS bu_name "
                "FROM users u LEFT JOIN organizations o ON o.id=u.org_id "
                "WHERE u.deleted_at IS NULL ORDER BY o.name NULLS LAST, u.username"
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT u.id, u.username, u.email, u.full_name, u.is_active, "
                "(SELECT name FROM business_units WHERE id=u.business_unit_id) AS bu_name "
                "FROM users u WHERE u.org_id=%s AND u.deleted_at IS NULL ORDER BY u.username",
                (admin.get("org_id"),),
            ).fetchall()
        role_map = {}
        for r in db.execute("SELECT user_id, role_key FROM user_roles ORDER BY role_key").fetchall():
            role_map.setdefault(r["user_id"], []).append(r["role_key"])
        org = db.execute("SELECT name FROM organizations WHERE id=%s", (admin.get("org_id"),)).fetchone()
    finally:
        db.close()

    report = users_report(rows, role_map, is_super, admin, org["name"] if org else "")
    body = await run_in_threadpool(render_xlsx, report)
    name = identity.safe_filename("ThemisIQ_user_accounts", "xlsx", when=report.meta.generated_at)
    return Response(
        content=body,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=download_headers(name),
    )


@router.post("/admin/api/users/import-preview")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def api_admin_users_import_preview(request: Request, file: UploadFile = File(...)):
    if not file.filename or not file.filename.lower().endswith((".xlsx", ".xls", ".xlsm")):
        return _JSONResp({"error": "Please upload an Excel file (.xlsx)"}, status_code=400)
    contents = await file.read()
    if len(contents) > 10 * 1024 * 1024:
        return _JSONResp({"error": "File too large (max 10 MB)"}, status_code=400)
    admin = request.state.user
    from modules.launcher._user_import import parse_users_excel
    try:
        result = parse_users_excel(contents, bool(admin.get("is_super_admin")), admin.get("org_id"))
    except Exception as exc:
        return _JSONResp({"error": f"Could not parse Excel file: {exc}"}, status_code=400)
    if "error" in result:
        return _JSONResp(result, status_code=400)
    return _JSONResp(result)


@router.post("/admin/api/users/import-commit")
@_require_cap("platform.manage_users", "platform.manage_org_users")
async def api_admin_users_import_commit(request: Request):
    admin = request.state.user
    body = await _json_body(request)
    rows = body.get("rows")
    if not rows or not isinstance(rows, list):
        return _JSONResp({"error": "No rows provided"}, status_code=400)
    if len(rows) > 500:
        return _JSONResp({"error": "Maximum 500 users per import"}, status_code=400)
    bu_overrides = body.get("bu_overrides", {}) or {}
    org_overrides = body.get("org_overrides", {}) or {}
    from modules.launcher._user_import import bulk_create_users
    result = bulk_create_users(rows, admin, bu_overrides, org_overrides)
    log_audit(admin, "platform",
              f"Bulk-imported {result['created']} user(s) from Excel",
              "user", 0)
    return _JSONResp({"ok": True, **result})


# ═════════════════════════════════════════════════════════════════════════════
# ADMIN — PLATFORM AUDIT LOG
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/admin/logs", response_class=HTMLResponse)
@_require_cap("platform.view_audit_log")
async def admin_logs_page(request: Request):
    """Platform-wide audit log page."""
    ctx = shell_ctx(request, active_module="platform", active_section="logs")
    return shell_templates.TemplateResponse(request, "admin_logs.html", ctx)


def _audit_log_filters(caller, query):
    """One scope and filter contract for the page and its CSV export."""
    clauses, params = [], []
    if not caller.get("is_super_admin"):
        if caller.get("org_id") is not None:
            clauses.append("al.org_id = %s")
            params.append(caller["org_id"])
        else:
            clauses.append("al.user_id = %s")
            params.append(caller.get("id"))
    module = query.get("module", "")
    action = query.get("action", "")
    user_filter = query.get("user", "")
    date_from = query.get("from", "")
    date_to = query.get("to", "")
    if module:
        clauses.append("al.module = %s")
        params.append(module)
    if action:
        clauses.append(ci_like("al.action"))
        params.append(like_pattern(action))
    if user_filter:
        clauses.append(f"({ci_like('al.username')} OR {ci_like('u.full_name')})")
        params.extend([like_pattern(user_filter)] * 2)
    if date_from:
        clauses.append("al.created_at >= %s")
        params.append(date_from)
    if date_to:
        clauses.append("al.created_at <= %s")
        params.append(date_to + " 23:59:59")
    return " AND ".join(clauses) if clauses else "1=1", params


@router.get("/admin/api/logs")
@_require_cap("platform.view_audit_log")
async def admin_api_logs(request: Request):
    """JSON API for audit logs with filtering and pagination."""
    db = get_db()
    try:
        page = max(1, int(request.query_params.get("page", "1")))
        per_page = min(500, max(1, int(request.query_params.get("per_page", "50"))))
        caller = getattr(request.state, "user", {}) or {}
        where_sql, params = _audit_log_filters(caller, request.query_params)

        total = db.execute(
            f"SELECT COUNT(*) FROM audit_log al LEFT JOIN users u ON al.user_id = u.id WHERE {where_sql}",
            params
        ).fetchone()[0]

        offset = (page - 1) * per_page
        rows = db.execute(
            f"SELECT al.*, u.full_name FROM audit_log al "
            f"LEFT JOIN users u ON al.user_id = u.id "
            f"WHERE {where_sql} ORDER BY al.created_at DESC LIMIT %s OFFSET %s",
            params + [per_page, offset]
        ).fetchall()

        # Get distinct modules for filter dropdown (scoped to visible logs).
        modules = db.execute(
            f"SELECT DISTINCT al.module FROM audit_log al LEFT JOIN users u ON al.user_id = u.id "
            f"WHERE {where_sql} AND al.module IS NOT NULL ORDER BY al.module",
            params
        ).fetchall()
    finally:
        db.close()

    return _JSONResp({
        "logs": [dict(r) for r in rows],
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": (total + per_page - 1) // per_page,
        "modules": [r["module"] for r in modules],
    })


@router.get("/admin/api/logs/export")
@_require_cap("platform.view_audit_log")
async def admin_api_logs_export(request: Request):
    """Export audit logs as CSV."""
    db = get_db()
    try:
        caller = getattr(request.state, "user", {}) or {}
        where_sql, params = _audit_log_filters(caller, request.query_params)

        rows = db.execute(
            f"SELECT al.*, u.full_name FROM audit_log al "
            f"LEFT JOIN users u ON al.user_id = u.id "
            f"WHERE {where_sql} ORDER BY al.created_at DESC",
            params
        ).fetchall()
    finally:
        db.close()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "Timestamp (UTC)", "User", "Module", "Action", "Entity Type", "Entity ID", "Details", "IP Address"])
    for r in rows:
        # Details and names are free text: a cell that starts like a formula is written as text (identity.csv_cell).
        writer.writerow(identity.csv_row([
            r["id"], r["created_at"], r["full_name"] or r["username"] or "system",
            r["module"], r["action"], r["entity_type"] or "", r["entity_id"] or "",
            r["details"] or "", r["ip_address"] or ""
        ]))

    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers=download_headers(identity.safe_filename("ThemisIQ_audit_log", "csv", when=utcnow())),
    )


# ═════════════════════════════════════════════════════════════════════════════
# API KEY MANAGEMENT
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/admin/api-keys", response_class=HTMLResponse)
@_require_cap("platform.manage_users")
async def admin_api_keys_page(request: Request):
    """API key management page."""
    ctx = shell_ctx(request, active_module="platform", active_section="api-keys")
    return shell_templates.TemplateResponse(request, "admin_api_keys.html", ctx)


@router.get("/api/admin/api-keys")
@_require_cap("platform.manage_users")
async def api_keys_list(request: Request):
    """List all API keys (without exposing full key)."""
    db = get_db()
    try:
        org_id = request.state.user.get("org_id")
        where = "" if request.state.user.get("is_super_admin") else "WHERE ak.org_id = %s"
        params = () if request.state.user.get("is_super_admin") else (org_id,)
        rows = db.execute(
            "SELECT ak.id, ak.name, ak.key_prefix, ak.scopes, ak.is_active, "
            "ak.last_used_at, ak.expires_at, ak.created_at, u.full_name as creator_name, "
            "o.name AS org_name "
            "FROM api_keys ak LEFT JOIN users u ON ak.created_by = u.id "
            "LEFT JOIN organizations o ON o.id = ak.org_id "
            f"{where} ORDER BY ak.created_at DESC",
            params,
        ).fetchall()
    finally:
        db.close()
    return _JSONResp([dict(r) for r in rows])


def _api_key_org(org_id):
    """Resolve an active target organization selected by the platform admin."""
    try:
        org_id = int(org_id)
        if org_id < 1:
            raise ValueError
    except (TypeError, ValueError):
        return None
    db = get_db()
    try:
        return db.execute(
            "SELECT id, slug FROM organizations WHERE id=%s AND status='active'",
            (org_id,),
        ).fetchone()
    finally:
        db.close()


@router.get("/api/admin/api-keys/business-units")
@_require_cap("platform.manage_users")
async def api_key_business_units(request: Request):
    org = _api_key_org(request.query_params.get("org_id"))
    if not org:
        return _JSONResp({"error": "Choose an active organization."}, 400)
    with tenant_context(org["id"], org["slug"], is_super_admin=True):
        db = get_db()
        try:
            rows = db.execute(
                "SELECT id, name FROM business_units WHERE is_active=1 ORDER BY name"
            ).fetchall()
            return _JSONResp([dict(row) for row in rows])
        finally:
            db.close()


@router.post("/api/admin/api-keys", status_code=201)
@_require_cap("platform.manage_users")
async def api_key_create(request: Request):
    """Generate a new API key."""
    data = await _json_body(request)
    org = _api_key_org(data.get("org_id"))
    if not org:
        return _JSONResp({"error": "Choose an active organization before creating a key."}, 400)
    org_id = org["id"]
    name = str(data.get("name") or "").strip()
    if not name or len(name) > 120:
        return _JSONResp({"error": "Enter a key name of 1 to 120 characters."}, 400)
    allowed = {"risks.read", "audits.read", "breaches.read", "risks.create", "risks.update"}
    scopes = [s.strip() for s in str(data.get("scopes") or "").split(",") if s.strip()]
    if not scopes or len(set(scopes)) != len(scopes) or any(s not in allowed for s in scopes):
        return _JSONResp({"error": "Choose valid, specific API scopes."}, 400)
    now = datetime.now(timezone.utc)
    raw_expiry = data.get("expires_at")
    try:
        expiry = (datetime.fromisoformat(str(raw_expiry).replace("Z", "+00:00"))
                  if raw_expiry else now + timedelta(days=90))
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        expiry = expiry.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return _JSONResp({"error": "Enter a valid expiry date."}, 400)
    if not now < expiry <= now + timedelta(days=365):
        return _JSONResp({"error": "Expiry must be within the next 365 days."}, 400)
    raw_unit = data.get("business_unit_id")
    try:
        unit_id = int(raw_unit) if raw_unit not in (None, "") else None
    except (TypeError, ValueError):
        return _JSONResp({"error": "Select a valid business unit."}, 400)
    if unit_id is not None and unit_id < 1:
        return _JSONResp({"error": "Select a valid business unit."}, 400)

    # Generate a secure random key
    raw_key = "ofa_" + secrets.token_urlsafe(32)
    key_hash = _hash_api_key(raw_key)
    key_prefix = raw_key[:12] + "..."

    if unit_id is not None:
        with tenant_context(org_id, org["slug"], is_super_admin=True):
            db = get_db()
            try:
                if not db.execute(
                    "SELECT id FROM business_units WHERE id=%s AND is_active=1", (unit_id,)
                ).fetchone():
                    return _JSONResp({"error": "Business unit not found in that organization."}, 400)
            finally:
                db.close()

    db = get_db()
    try:
        kid = insert_returning_id(
            db,
            "INSERT INTO api_keys (name, key_hash, key_prefix, scopes, expires_at, created_by, org_id, business_unit_id) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                name,
                key_hash,
                key_prefix,
                ",".join(scopes),
                expiry.isoformat(),
                request.state.user["id"],
                org_id,
                unit_id,
            )
        )
        db.commit()
    finally:
        db.close()
    log_audit(request.state.user, "platform", "api_key_create", details=f"Created API key: {data.get('name')}")
    # Return the full key ONLY on creation
    return _JSONResp({"id": kid, "key": raw_key, "prefix": key_prefix}, status_code=201)


@router.delete("/api/admin/api-keys/{kid}")
@_require_cap("platform.manage_users")
async def api_key_revoke(request: Request, kid: int):
    """Revoke an API key (org-scoped)."""
    user = request.state.user
    org_id = user.get("org_id")
    db = get_db()
    try:
        if user.get("is_super_admin"):
            row = db.execute("SELECT name, key_prefix FROM api_keys WHERE id = %s", (kid,)).fetchone()
        else:
            row = db.execute(
                "SELECT name, key_prefix FROM api_keys WHERE id = %s AND org_id = %s",
                (kid, org_id),
            ).fetchone()
        if not row:
            return _JSONResp({"success": False, "error": "Not found"}, status_code=404)
        db.execute("UPDATE api_keys SET is_active = 0 WHERE id = %s", (kid,))
        db.commit()
    finally:
        db.close()
    label = f"{row['name']} ({row['key_prefix']}...)"
    log_audit(user, "platform", "api_key_revoke", details=f"Revoked API key: {label}")
    return _JSONResp({"success": True})


# ═════════════════════════════════════════════════════════════════════════════
# WEBHOOKS
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/admin/webhooks", response_class=HTMLResponse)
@_require_cap("platform.manage_users")
async def admin_webhooks_page(request: Request):
    """Webhook management page."""
    ctx = shell_ctx(request, active_module="platform", active_section="webhooks")
    return shell_templates.TemplateResponse(request, "admin_webhooks.html", ctx)


@router.get("/api/admin/webhooks")
@_require_cap("platform.manage_users")
async def api_webhooks_list(request: Request):
    """List webhooks scoped to the caller's org."""
    user = request.state.user
    org_id = user.get("org_id")
    db = get_db()
    try:
        if user.get("is_super_admin"):
            rows = db.execute(
                "SELECT w.*, u.full_name as creator_name "
                "FROM webhooks w LEFT JOIN users u ON w.created_by = u.id "
                "ORDER BY w.created_at DESC"
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT w.*, u.full_name as creator_name "
                "FROM webhooks w LEFT JOIN users u ON w.created_by = u.id "
                "WHERE w.org_id = %s ORDER BY w.created_at DESC",
                (org_id,),
            ).fetchall()
    finally:
        db.close()
    return _JSONResp([dict(r) for r in rows])


@router.post("/api/admin/webhooks", status_code=201)
@_require_cap("platform.manage_users")
async def api_webhook_create(request: Request):
    """Create a webhook."""
    data = await _json_body(request)
    _validate_webhook_url(data.get("url", ""))
    webhook_secret = secrets.token_urlsafe(24)

    db = get_db()
    try:
        wid = insert_returning_id(
            db,
            "INSERT INTO webhooks (name, url, secret, events, created_by, org_id) VALUES (%s,%s,%s,%s,%s,%s)",
            (
                data.get("name", ""),
                data.get("url", ""),
                webhook_secret,
                ",".join(data.get("events", [])),
                request.state.user["id"],
                request.state.user.get("org_id"),
            )
        )
        db.commit()
    finally:
        db.close()
    return _JSONResp({"id": wid, "secret": webhook_secret}, status_code=201)


def _get_webhook_for_admin(db, wid: int, user: dict):
    """Return webhook row only if the caller owns it (or is super admin)."""
    if user.get("is_super_admin"):
        return db.execute("SELECT * FROM webhooks WHERE id = %s", (wid,)).fetchone()
    return db.execute(
        "SELECT * FROM webhooks WHERE id = %s AND org_id = %s",
        (wid, user.get("org_id")),
    ).fetchone()


@router.put("/api/admin/webhooks/{wid}")
@_require_cap("platform.manage_users")
async def api_webhook_update(request: Request, wid: int):
    """Update a webhook."""
    data = await _json_body(request)
    user = request.state.user
    db = get_db()
    try:
        if not _get_webhook_for_admin(db, wid, user):
            return _JSONResp({"error": "Not found"}, status_code=404)
        fields, params = [], []
        if "name" in data:
            fields.append("name = %s"); params.append(data["name"])
        if "url" in data:
            _validate_webhook_url(data["url"])
            fields.append("url = %s"); params.append(data["url"])
        if "events" in data:
            fields.append("events = %s"); params.append(",".join(data["events"]))
        if "is_active" in data:
            fields.append("is_active = %s"); params.append(1 if data["is_active"] else 0)
        if fields:
            params.append(wid)
            db.execute(f"UPDATE webhooks SET {', '.join(fields)} WHERE id = %s", params)
            db.commit()
    finally:
        db.close()
    return _JSONResp({"success": True})


@router.delete("/api/admin/webhooks/{wid}")
@_require_cap("platform.manage_users")
async def api_webhook_delete(request: Request, wid: int):
    """Delete a webhook."""
    user = request.state.user
    db = get_db()
    try:
        row = _get_webhook_for_admin(db, wid, user)
        if not row:
            return _JSONResp({"error": "Not found"}, status_code=404)
        db.execute("DELETE FROM webhooks WHERE id = %s", (wid,))
        db.commit()
    finally:
        db.close()
    label = f"{row['name']} ({row['url']})"
    log_audit(user, "platform", "webhook_delete", details=f"Deleted webhook: {label}")
    return _JSONResp({"success": True})


@router.get("/api/admin/webhooks/{wid}/logs")
@_require_cap("platform.manage_users")
async def api_webhook_logs(request: Request, wid: int):
    """Get delivery logs for a webhook."""
    user = request.state.user
    db = get_db()
    try:
        if not _get_webhook_for_admin(db, wid, user):
            return _JSONResp({"error": "Not found"}, status_code=404)
        rows = db.execute(
            "SELECT * FROM webhook_logs WHERE webhook_id = %s ORDER BY attempted_at DESC LIMIT 50",
            (wid,)
        ).fetchall()
    finally:
        db.close()
    return _JSONResp([dict(r) for r in rows])


@router.post("/api/admin/webhooks/{wid}/test")
@_require_cap("platform.manage_users")
async def api_webhook_test(request: Request, wid: int):
    """Send a real test ping to a webhook and report the truthful outcome.

    PLAN-36 T05 (findings.md F06): this used to insert a synthetic
    response_code=200/success=1 row without ever making a network call.
    It now invokes the same signed-delivery path (core/webhooks.py) that
    real platform events use, against the saved URL revalidated
    immediately before connecting (core/outbound_http.py, F07).
    """
    user = request.state.user
    rl_key = f"webhook_test:{user['id']}:{wid}"
    if not check_rate_limit(rl_key):
        return _JSONResp(
            {"error": "Too many test sends for this webhook. Please wait a few minutes."},
            status_code=429,
        )

    db = get_db()
    try:
        wh = _get_webhook_for_admin(db, wid, user)
    finally:
        db.close()
    if not wh:
        return _JSONResp({"error": "Not found"}, status_code=404)

    record_failed_login(rl_key)  # generic per-key attempt counter, not login-specific despite the name
    result = send_test_ping(wid, wh["url"], wh["secret"] or "")
    log_audit(user, "platform", "webhook_test",
              details=f"wid={wid} success={result['success']} status={result['status_code']}")
    status_code = 200 if result["success"] else 502
    return _JSONResp(
        {"success": result["success"], "status_code": result["status_code"], "detail": result["detail"]},
        status_code=status_code,
    )


# ═════════════════════════════════════════════════════════════════════════════
# ADMIN — EMAIL SETTINGS
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/admin/email", response_class=HTMLResponse)
@_require_cap("platform.manage_users")
async def admin_email_page(request: Request):
    """Email provider configuration page."""
    ctx = shell_ctx(request, active_module="platform", active_section="email")
    return shell_templates.TemplateResponse(request, "admin_email.html", ctx)


@router.get("/api/admin/email-config")
@_require_cap("platform.manage_users")
async def api_email_config_get(request: Request):
    """Return current email configuration with passwords masked, and what an administrator needs to know about the
    sender: where the password comes from, whether a provider is really configured, and what is wrong with it."""
    from core.email import _get_setting, _resolve_provider, health, db_secrets_allowed

    provider = _resolve_provider()

    def _masked(key: str) -> str:
        val = _get_setting(key, "")
        return "__unchanged__" if val else ""

    cfg = {
        "provider":          _get_setting("email_provider", ""),
        "smtp_host":         _get_setting("smtp_host", ""),
        "smtp_port":         _get_setting("smtp_port", "587"),
        "smtp_user":         _get_setting("smtp_user", ""),
        "smtp_pass":         _masked("smtp_pass_enc"),
        "smtp_from":         _get_setting("smtp_from", ""),
        "ms_tenant_id":      _get_setting("ms_tenant_id", ""),
        "ms_client_id":      _get_setting("ms_client_id", ""),
        "ms_client_secret":  _masked("ms_client_secret_enc"),
        "resolved_provider": provider,
        "health":            health(),
        "secrets_in_database_allowed": db_secrets_allowed(),
        "last_test_result":  _get_setting("email_last_test_result", ""),
        "last_test_at":      _get_setting("email_last_test_at", ""),
        "last_receipt":      _get_setting("email_last_receipt", ""),
        "privacy_backup_email": _get_setting("sentinel_backup_email", ""),
    }
    return _JSONResp(cfg)


@router.post("/api/admin/email-config")
@_require_cap("platform.manage_users")
async def api_email_config_save(request: Request):
    """Save email configuration to the settings table.

    The host, user and From address are saved here. A new password or client secret is a deployment secret (SMTP_PASS,
    MS_CLIENT_SECRET in the service environment): it is saved in the database only when the operator allowed that on
    purpose (EMAIL_ALLOW_DB_SECRETS), because the stored value is obscured, not encrypted. A refused secret is reported,
    not silently dropped."""
    from core.email import encrypt_setting, db_secrets_allowed

    data = await _json_body(request)
    refused = []
    db = get_db()
    try:
        def _save(key: str, val: str):
            db.execute(
                "INSERT INTO settings(key,value) VALUES(%s,%s) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, val),
            )

        _save("email_provider", data.get("provider", "").strip().lower())
        _save("smtp_host",      data.get("smtp_host", "").strip())
        _save("smtp_port",      str(data.get("smtp_port", "587")).strip())
        _save("smtp_user",      data.get("smtp_user", "").strip())
        _save("smtp_from",      data.get("smtp_from", "").strip())
        _save("ms_tenant_id",   data.get("ms_tenant_id", "").strip())
        _save("ms_client_id",   data.get("ms_client_id", "").strip())
        if "privacy_backup_email" in data:
            backup = str(data["privacy_backup_email"] or "").strip().lower()
            if backup:
                from core.email import valid_address
                if not valid_address(backup) or not request.state.user.get("org_id"):
                    return _JSONResp({"error": "Choose an active privacy specialist in this organization"}, status_code=400)
                eligible = db.execute(
                    "SELECT u.id FROM users u JOIN user_roles ur ON ur.user_id=u.id "
                    "WHERE LOWER(u.email)=LOWER(%s) AND u.org_id=%s AND u.is_active=1 "
                    "AND COALESCE(u.is_super_admin,0)=0 "
                    "AND ur.role_key IN ('dpo','privacy_analyst') LIMIT 1",
                    (backup, request.state.user["org_id"]),
                ).fetchone()
                if not eligible:
                    return _JSONResp({"error": "Choose an active privacy specialist in this organization"}, status_code=400)
            _save("sentinel_backup_email", backup)

        # Only update passwords if a non-masked value was submitted
        raw_pass = data.get("smtp_pass", "")
        if raw_pass and raw_pass != "__unchanged__":
            if db_secrets_allowed():
                _save("smtp_pass_enc", encrypt_setting(raw_pass))
            else:
                refused.append("smtp_pass")

        raw_secret = data.get("ms_client_secret", "")
        if raw_secret and raw_secret != "__unchanged__":
            if db_secrets_allowed():
                _save("ms_client_secret_enc", encrypt_setting(raw_secret))
            else:
                refused.append("ms_client_secret")

        db.commit()
    finally:
        db.close()

    log_audit(request.state.user, "platform", "email_config_update",
              details=f"Email provider set to: {data.get('provider','')}"
                      + (f"; not saved because secrets belong in the service environment: {', '.join(refused)}"
                         if refused else ""))
    out = {"success": True}
    if refused:
        out["secrets_not_saved"] = refused
        out["notice"] = ("The settings were saved, but the password was not: set SMTP_PASS (or MS_CLIENT_SECRET) in the "
                         "service environment and restart the service. A password stored in the database is only "
                         "obscured, not encrypted.")
    return _JSONResp(out)


@router.post("/api/admin/email-config/clear-secrets")
@_require_cap("platform.manage_users")
async def api_email_clear_secrets(request: Request):
    """Remove the passwords and keys an earlier version stored, obscured, in the settings table. Done after the secret
    is set in the service environment and rotated; with no environment secret, mail stops."""
    data = await _json_body(request)
    if data.get("confirm") is not True:
        raise HTTPException(400, "Confirm that the secret is set in the service environment before clearing the stored copy")
    cleared = []
    db = get_db()
    try:
        for key in ("smtp_pass_enc", "ms_client_secret_enc", "sendgrid_api_key_enc"):
            cur = db.execute("DELETE FROM settings WHERE key=%s", (key,))
            if getattr(cur, "rowcount", 0):
                cleared.append(key)
        db.commit()
    finally:
        db.close()
    log_audit(request.state.user, "platform", "email_secrets_cleared", details=", ".join(cleared) or "none stored")
    return _JSONResp({"success": True, "cleared": cleared})


@router.post("/api/admin/email-test")
@_require_cap("platform.manage_users")
async def api_email_test(request: Request):
    """Send a test email to the requesting admin's address and say what happened in words that cannot be mistaken for
    delivery: the provider accepted it, it was only logged, or it failed. Whether it arrived is confirmed by the person
    who opens the mailbox (/api/admin/email-test/receipt)."""
    from core.email import send_email, test_connection, STATUS_LOGGED
    import datetime as _dt
    import html as _html

    admin       = request.state.user
    admin_email = admin.get("email", "")
    if not admin_email:
        return _JSONResp({"ok": False, "detail": "Your user account has no email address set."})

    # First validate config without sending
    check = test_connection()
    if check.get("status") == STATUS_LOGGED:
        detail = "No mail provider is configured: nothing was sent and nothing left the platform. " + check.get("detail", "")
        _save_test_result(detail, ok=False)
        return _JSONResp({"ok": False, "status": STATUS_LOGGED, "provider": check.get("provider", "unknown"),
                          "detail": detail})
    if not check["ok"]:
        _save_test_result(check.get("detail", "Connection failed"), ok=False)
        return _JSONResp({"ok": False, "status": check.get("status"), "provider": check.get("provider", "unknown"),
                          "detail": "Email connection test failed: " + str(check.get("detail", ""))})

    # Send a real test message
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    esc = _html.escape
    body_html = f"""
    <div style="font-family:sans-serif;max-width:560px;margin:0 auto;padding:24px">
      <div style="background:#1e3a8a;color:white;padding:16px 20px;border-radius:8px 8px 0 0;font-size:16px;font-weight:700">
        ThemisIQ: email test
      </div>
      <div style="background:#f8fafc;border:1px solid #e2e8f0;border-top:none;border-radius:0 0 8px 8px;padding:20px">
        <p>This is a test email from <strong>ThemisIQ</strong>.</p>
        <p>If you received this, mail from this installation reaches your mailbox.</p>
        <table style="margin-top:16px;font-size:12px;color:#64748b;border-collapse:collapse">
          <tr><td style="padding:3px 10px 3px 0;font-weight:600">Sent to:</td><td>{esc(admin_email)}</td></tr>
          <tr><td style="padding:3px 10px 3px 0;font-weight:600">Sent at:</td><td>{esc(stamp)}</td></tr>
          <tr><td style="padding:3px 10px 3px 0;font-weight:600">Provider:</td><td>{esc(str(check['provider']))}</td></tr>
        </table>
      </div>
    </div>
    """
    body_text = (f"This is a test email from ThemisIQ.\nIf you received this, mail from this installation reaches your "
                 f"mailbox.\n\nSent to: {admin_email}\nSent at: {stamp}\nProvider: {check['provider']}\n")

    result = send_email(
        to=admin_email,
        subject="ThemisIQ: email configuration test",
        body_html=body_html,
        body_text=body_text,
    )

    ok = bool(result.get("ok"))
    status = result.get("status")
    provider = result.get("provider", "unknown")
    if ok:
        detail = (f"The provider ({provider}) accepted the message for {admin_email}. Accepted is not received: "
                  "check the mailbox and confirm below.")
    elif status == STATUS_LOGGED:
        detail = "Nothing was sent: no mail provider is configured."
    else:
        detail = "The provider did not accept the message: " + str(result.get("error") or result.get("reason") or "unknown error")
    _save_test_result(detail, ok=ok)
    log_audit(request.state.user, "platform", "email_test",
              details=f"Test email to {admin_email}: {status or 'unknown'}")
    return _JSONResp({"ok": ok, "status": status, "provider": provider, "detail": detail, "to": admin_email,
                      "confirm_receipt": ok})


@router.post("/api/admin/email-test/receipt")
@_require_cap("platform.manage_users")
async def api_email_test_receipt(request: Request):
    """The administrator's own statement that the test message did or did not reach the mailbox."""
    import datetime as _dt
    data = await _json_body(request)
    received = data.get("received") is True
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    value = ("Received" if received else "Not received") + f" ({stamp})"
    db = get_db()
    try:
        db.execute(
            "INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("email_last_receipt", value),
        )
        db.commit()
    finally:
        db.close()
    log_audit(request.state.user, "platform", "email_test_receipt", details=value)
    return _JSONResp({"success": True, "last_receipt": value})


@router.get("/api/admin/email-outbox")
@_require_cap("platform.manage_users")
async def api_email_outbox(request: Request):
    """The delivery queue of this organization: counts by state, and what needs attention (failed, logged only, or
    waiting to retry). No recipient or message text: a reference to the source record and what the provider said."""
    from core import email_outbox
    db = get_db()
    try:
        return _JSONResp(email_outbox.summary(db))
    finally:
        db.close()


@router.post("/api/admin/email-outbox/{outbox_id}/requeue")
@_require_cap("platform.manage_users")
async def api_email_outbox_requeue(request: Request, outbox_id: int):
    """Put a message that was logged only or failed back in the queue, after the configuration was fixed."""
    from core import email_outbox
    db = get_db()
    try:
        queued = email_outbox.requeue(db, outbox_id)
        db.commit()
    finally:
        db.close()
    if not queued:
        raise HTTPException(409, "That message was already sent, or it no longer exists")
    log_audit(request.state.user, "platform", "email_outbox_requeue", details=f"Message {outbox_id} queued again")
    return _JSONResp({"success": True})


@router.post("/api/admin/email-outbox/pause")
@_require_cap("platform.manage_users")
async def api_email_outbox_pause(request: Request):
    """Pause or resume sending: the first step of a provider cutover (drain the queue, switch, resume). A pause holds
    everything except critical messages."""
    from core import email_outbox
    data = await _json_body(request)
    if not isinstance(data.get("paused"), bool):
        raise HTTPException(400, "paused must be true or false")
    db = get_db()
    try:
        email_outbox.set_paused(db, data["paused"])
        db.commit()
    finally:
        db.close()
    log_audit(request.state.user, "platform", "email_outbox_pause",
              details="Sending paused" if data["paused"] else "Sending resumed")
    return _JSONResp({"paused": data["paused"]})


def _save_test_result(detail: str, ok: bool):
    """Persist the last test result to the settings table."""
    import datetime as _dt
    db = get_db()
    try:
        for key, val in [
            ("email_last_test_result", (("OK " if ok else "FAIL ") + detail[:200])),
            ("email_last_test_at",     _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")),
            ("email_last_receipt",     ""),
        ]:
            db.execute(
                "INSERT INTO settings(key,value) VALUES(%s,%s) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, val),
            )
        db.commit()
    finally:
        db.close()


@router.get("/admin/connectors", response_class=HTMLResponse)
@_require_cap("platform.manage_users")
async def admin_connectors_page(request: Request):
    """Slack and Teams webhook configuration page."""
    ctx = shell_ctx(request, active_module="platform", active_section="connectors")
    return shell_templates.TemplateResponse(request, "admin_connectors.html", ctx)


# ── Connectors (Slack / Teams) ────────────────────────────────────────────────

def _connectors_get_setting(key: str) -> str:
    db = get_db()
    try:
        row = db.execute("SELECT value FROM settings WHERE key=%s", (key,)).fetchone()
        return row[0] if row else ""
    finally:
        db.close()


def _connectors_save(key: str, val: str):
    db = get_db()
    try:
        db.execute(
            "INSERT INTO settings(key,value) VALUES(%s,%s) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, val),
        )
        db.commit()
    finally:
        db.close()


@router.get("/api/admin/connectors")
@_require_cap("platform.manage_users")
async def api_connectors_get(request: Request):
    """Return current Slack and Teams webhook config (URLs masked for display)."""
    def _masked(key: str) -> str:
        val = _connectors_get_setting(key)
        return "__unchanged__" if val else ""

    return _JSONResp({
        "slack_webhook_url":  _masked("slack_webhook_url"),
        "teams_webhook_url":  _masked("teams_webhook_url"),
        "whatsapp_webhook_url": _masked("whatsapp_webhook_url"),
        "slack_configured":   bool(_connectors_get_setting("slack_webhook_url")),
        "teams_configured":   bool(_connectors_get_setting("teams_webhook_url")),
        "whatsapp_configured": bool(_connectors_get_setting("whatsapp_webhook_url")),
    })


@router.post("/api/admin/connectors")
@_require_cap("platform.manage_users")
async def api_connectors_save(request: Request):
    """Save Slack and Teams webhook URLs to the settings table."""
    data = await _json_body(request)

    slack_url = data.get("slack_webhook_url", "")
    if slack_url and slack_url != "__unchanged__":
        try:
            _validate_webhook_url(slack_url.strip())
        except HTTPException as exc:
            return _JSONResp({"ok": False, "detail": f"Slack URL: {exc.detail}"}, status_code=400)
        _connectors_save("slack_webhook_url", slack_url.strip())

    teams_url = data.get("teams_webhook_url", "")
    if teams_url and teams_url != "__unchanged__":
        try:
            _validate_webhook_url(teams_url.strip())
        except HTTPException as exc:
            return _JSONResp({"ok": False, "detail": f"Teams URL: {exc.detail}"}, status_code=400)
        _connectors_save("teams_webhook_url", teams_url.strip())

    wa_url = data.get("whatsapp_webhook_url", "")
    if wa_url and wa_url != "__unchanged__":
        try:
            _validate_webhook_url(wa_url.strip())
        except HTTPException as exc:
            return _JSONResp({"ok": False, "detail": f"WhatsApp URL: {exc.detail}"}, status_code=400)
        _connectors_save("whatsapp_webhook_url", wa_url.strip())

    log_audit(request.state.user, "platform", "connectors_updated",
              details="Slack/Teams/WhatsApp webhook URLs updated")
    return _JSONResp({"ok": True})


@router.delete("/api/admin/connectors/slack")
@_require_cap("platform.manage_users")
async def api_connectors_delete_slack(request: Request):
    """Remove the Slack webhook URL."""
    _connectors_save("slack_webhook_url", "")
    log_audit(request.state.user, "platform", "connectors_updated", details="Slack webhook removed")
    return _JSONResp({"ok": True})


@router.delete("/api/admin/connectors/teams")
@_require_cap("platform.manage_users")
async def api_connectors_delete_teams(request: Request):
    """Remove the Teams webhook URL."""
    _connectors_save("teams_webhook_url", "")
    log_audit(request.state.user, "platform", "connectors_updated", details="Teams webhook removed")
    return _JSONResp({"ok": True})


def _rate_limited_connector_test(request: Request, connector: str, send_fn, message: str):
    """Shared body for the three connector test routes below (PLAN-36 T05):
    per-actor-and-connector rate limit, then a real send through
    core.notifications (which itself revalidates the URL via
    core.outbound_http immediately before connecting)."""
    user = request.state.user
    rl_key = f"connector_test:{connector}:{user['id']}"
    if not check_rate_limit(rl_key):
        return _JSONResp(
            {"ok": False, "detail": "Too many test sends. Please wait a few minutes."},
            status_code=429,
        )
    record_failed_login(rl_key)
    ok = send_fn(message)
    log_audit(user, "platform", "connector_test", details=f"connector={connector} ok={ok}")
    return _JSONResp({"ok": ok, "detail": "Message sent" if ok else "Not configured or send failed"})


@router.post("/api/admin/connectors/test-slack")
@_require_cap("platform.manage_users")
async def api_connectors_test_slack(request: Request):
    """Send a test message to the configured Slack webhook."""
    from core.notifications import send_slack
    return _rate_limited_connector_test(
        request, "slack", send_slack, "[ThemisIQ] Slack connector test - configuration is working.")


@router.post("/api/admin/connectors/test-teams")
@_require_cap("platform.manage_users")
async def api_connectors_test_teams(request: Request):
    """Send a test message to the configured Teams webhook."""
    from core.notifications import send_teams
    return _rate_limited_connector_test(
        request, "teams", send_teams, "[ThemisIQ] Teams connector test - configuration is working.")


@router.delete("/api/admin/connectors/whatsapp")
@_require_cap("platform.manage_users")
async def api_connectors_delete_whatsapp(request: Request):
    """Remove the WhatsApp webhook URL."""
    _connectors_save("whatsapp_webhook_url", "")
    log_audit(request.state.user, "platform", "connectors_updated", details="WhatsApp webhook removed")
    return _JSONResp({"ok": True})


@router.post("/api/admin/connectors/test-whatsapp")
@_require_cap("platform.manage_users")
async def api_connectors_test_whatsapp(request: Request):
    """Send a test message to the configured WhatsApp webhook."""
    from core.notifications import send_whatsapp
    return _rate_limited_connector_test(
        request, "whatsapp", send_whatsapp, "[ThemisIQ] WhatsApp connector test - configuration is working.")


# ── Org security policy (MFA enforcement) ────────────────────────────────────

_VALID_MFA_POLICIES = ("off", "admins", "all")


# ── AI policy (AI governance G1c) ───────────────────────────────────────────

def _ai_policy_scope(user: dict, requested):
    """(org_id, slug or None): the organization whose AI policy is read or changed. An organization administrator
    always means their own (the request is already bound to its schema); a platform administrator has none and
    names one, whose schema is then bound for the work."""
    if user.get("is_super_admin"):
        if requested is None:
            raise HTTPException(status_code=400, detail="Choose an organization.")
        db = get_db()
        try:
            org = db.execute("SELECT id, slug FROM organizations WHERE id=%s", (requested,)).fetchone()
        finally:
            db.close()
        if not org:
            raise HTTPException(status_code=404, detail="Organization not found.")
        return org["id"], org["slug"]
    if not user.get("org_id"):
        raise HTTPException(status_code=400, detail="This account belongs to no organization.")
    return user["org_id"], None


def _ai_policy_view(org_id: int, can_switch: bool = False) -> dict:
    from core import ai_client, ai_policy, ai_rollout
    try:
        stored = ai_policy.get_policy(org_id)
        policy_unreadable = False
    except (ValueError, TypeError):
        # A malformed saved policy must keep AI disabled, but a policy manager
        # still needs a usable page from which to replace it.
        stored = None
        policy_unreadable = True
    return {
        "org_id": org_id,
        "governance": {"enabled": ai_rollout.is_enabled(org_id, fresh=True), "chosen": ai_rollout.is_set(org_id),
                       "default": ai_rollout.default_enabled(), "can_change": can_switch,
                       "separation_required": ai_rollout.separation_required(org_id)},
        "configured": stored is not None,
        "policy_unreadable": policy_unreadable,
        "policy": {**ai_policy.default_policy(), **(stored or {})},
        "active_provider": ai_client._provider(),
        "providers": list(ai_policy.PROVIDERS),
        "categories": ai_policy.CATEGORIES,
        "features": [{"id": fid, "label": label, "categories": list(cats)}
                     for fid, (label, cats) in ai_policy.FEATURES.items()],
        "usage": {**ai_policy.usage_summary(org_id), "allowance_used": ai_policy.tokens_used_this_month(org_id)},
    }


@router.get("/admin/ai-policy", response_class=HTMLResponse)
@_require_cap("ai_governance.policy.manage")
async def admin_ai_policy_page(request: Request):
    """Which providers and kinds of data ThemisIQ's AI features may use for this organization, and what they used."""
    ctx = shell_ctx(request, active_module="platform", active_section="ai-policy")
    return shell_templates.TemplateResponse(request, "admin_ai_policy.html", ctx)


@router.get("/api/admin/ai-policy")
@_require_cap("ai_governance.policy.manage")
async def api_ai_policy_get(request: Request, org_id: int = None):
    from contextlib import nullcontext
    from database import tenant_context
    scope_org, slug = _ai_policy_scope(request.state.user, org_id)
    with (tenant_context(scope_org, slug, is_super_admin=False) if slug else nullcontext()):
        return _JSONResp(_ai_policy_view(scope_org, bool(request.state.user.get("is_super_admin"))))


@router.put("/api/admin/ai-policy")
@_require_cap("ai_governance.policy.manage")
async def api_ai_policy_put(request: Request, org_id: int = None):
    from contextlib import nullcontext
    from core import ai_policy
    from database import tenant_context
    try:
        submitted = ai_policy.parse_submitted_policy(await request.json())
    except ValueError as exc:
        return _JSONResp({"ok": False, "error": str(exc)}, status_code=400)
    except Exception:
        return _JSONResp({"ok": False, "error": "Invalid JSON body."}, status_code=400)
    user = request.state.user
    scope_org, slug = _ai_policy_scope(user, org_id)
    with (tenant_context(scope_org, slug, is_super_admin=False) if slug else nullcontext()):
        try:
            before = ai_policy.get_policy(scope_org)
        except (ValueError, TypeError):
            before = None
        saved = ai_policy.save_policy(scope_org, submitted, user_id=user["id"])
        view = _ai_policy_view(scope_org, bool(user.get("is_super_admin")))
    changed = sorted(k for k in submitted if k != "approval_confirmed" and
                     (before is None or before.get(k) != saved.get(k)))
    log_audit(user, "platform", "ai_policy_updated", "organization", scope_org,
              details="changed: " + (", ".join(changed) or "nothing") + ("" if before else " (first policy)"),
              org_id=scope_org)
    return _JSONResp({"ok": True, **view})


@router.put("/api/admin/ai-governance")
@_require_cap("ai_governance.policy.manage")
async def api_ai_governance_switch(request: Request, org_id: int = None):
    """Turn AI Governance on or off for an organization. A platform administrator's decision: it controls what an
    organization is shown, not what it may do."""
    from core import ai_rollout
    user = request.state.user
    if not user.get("is_super_admin"):
        return _JSONResp({"ok": False, "error": "Only a platform administrator turns AI Governance on or off."}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return _JSONResp({"ok": False, "error": "Invalid JSON body."}, status_code=400)
    if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
        return _JSONResp({"ok": False, "error": "Send {\"enabled\": true} or {\"enabled\": false}."}, status_code=400)
    scope_org, _slug = _ai_policy_scope(user, org_id)
    before = ai_rollout.is_enabled(scope_org, fresh=True)
    ai_rollout.set_enabled(scope_org, body["enabled"])
    log_audit(user, "platform", "ai_governance_switched", "organization", scope_org,
              details=f"{'on' if before else 'off'} -> {'on' if body['enabled'] else 'off'}", org_id=scope_org)
    return _JSONResp({"ok": True, "governance": {"enabled": body["enabled"], "chosen": True,
                                                  "default": ai_rollout.default_enabled(), "can_change": True}})


@router.put("/api/admin/ai-decision-separation")
@_require_cap("ai_governance.policy.manage")
async def api_ai_decision_separation(request: Request, org_id: int = None):
    """Whether a decision on an AI use needs someone other than the person who asked and the system's owner. On unless an
    organization turns it off, because one person may be its whole compliance function. Audited, and recorded on every
    decision made while it is off."""
    from core import ai_rollout
    user = request.state.user
    try:
        body = await request.json()
    except Exception:
        return _JSONResp({"ok": False, "error": "Invalid JSON body."}, status_code=400)
    if not isinstance(body, dict) or not isinstance(body.get("required"), bool):
        return _JSONResp({"ok": False, "error": "Send {\"required\": true} or {\"required\": false}."}, status_code=400)
    scope_org, _slug = _ai_policy_scope(user, org_id)
    before = ai_rollout.separation_required(scope_org)
    ai_rollout.set_separation(scope_org, body["required"])
    log_audit(user, "platform", "ai_decision_separation_changed", "organization", scope_org,
              details=f"{'on' if before else 'off'} -> {'on' if body['required'] else 'off'}", org_id=scope_org)
    return _JSONResp({"ok": True, "separation_required": body["required"]})


@router.get("/api/admin/security-settings")
@_require_cap("platform.manage_users")
async def api_security_settings_get(request: Request):
    """Return the current org security policy (MFA requirement)."""
    policy = (get_setting("security.require_mfa", "off") or "off").strip().lower()
    if policy not in _VALID_MFA_POLICIES:
        policy = "off"
    return _JSONResp({"security": {"require_mfa": policy}})


def _save_mfa_policy(policy: str) -> None:
    """Store the organization's MFA requirement. Sentinel's set_setting only accepts Privacy-owned keys, so saving
    this policy through it failed with a 500 for every administrator."""
    if policy not in _VALID_MFA_POLICIES:
        raise ValueError("Unknown MFA policy")
    db = get_db()
    try:
        db.execute(
            "INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("security.require_mfa", policy),
        )
        db.commit()
    finally:
        db.close()


@router.put("/api/admin/security-settings")
@_require_cap("platform.manage_users")
async def api_security_settings_put(request: Request):
    """Update the org security policy.

    Body: {"security": {"require_mfa": "off" | "admins" | "all"}}
    """
    try:
        body = await request.json()
    except Exception:
        return _JSONResp({"ok": False, "error": "Invalid JSON body."}, status_code=400)
    sec = (body or {}).get("security") or {}
    policy = (sec.get("require_mfa") or "off")
    if not isinstance(policy, str) or policy.strip().lower() not in _VALID_MFA_POLICIES:
        return _JSONResp(
            {"ok": False, "error": "require_mfa must be one of: off, admins, all."},
            status_code=400,
        )
    policy = policy.strip().lower()
    _save_mfa_policy(policy)
    log_audit(request.state.user, "platform", "security_settings_updated",
              details=f"security.require_mfa={policy}")
    return _JSONResp({"ok": True, "security": {"require_mfa": policy}})


@router.get("/admin/security", response_class=HTMLResponse)
@_require_cap("platform.manage_users")
async def admin_security_page(request: Request):
    """Org security settings UI: MFA enforcement policy + per-user MFA status."""
    policy = (get_setting("security.require_mfa", "off") or "off").strip().lower()
    if policy not in _VALID_MFA_POLICIES:
        policy = "off"
    db = get_db()
    try:
        rows = db.execute(
            "SELECT u.id, u.username, u.full_name, u.email, "
            "COALESCE(um.is_enabled, 0) AS mfa_enabled "
            "FROM users u "
            "LEFT JOIN user_mfa um ON um.user_id = u.id "
            "WHERE u.is_active = 1 "
            "ORDER BY u.username"
        ).fetchall()
    finally:
        db.close()
    users = [
        {
            "id": r["id"],
            "username": r["username"],
            "full_name": r["full_name"],
            "email": r["email"],
            "mfa_enabled": bool(r["mfa_enabled"]),
        }
        for r in rows
    ]
    ctx = shell_ctx(request, active_module="platform", active_section="security")
    ctx["current_policy"] = policy
    ctx["users"] = users
    return shell_templates.TemplateResponse(request, "admin_security.html", ctx)
