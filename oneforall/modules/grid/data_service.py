"""
GRID module — Data access layer.

All database operations for audit management: frameworks, audits, controls,
evidence, non-conformances, vendors, approvals, cross-mappings, share links,
reminders, comments, compliance scores, and activity logging.
"""
import json
import secrets
from fastapi import HTTPException
from datetime import datetime, timedelta
from pathlib import Path
from core.timeutils import utcnow, to_dt
from core.change_watch import watched

from database import get_db, insert_returning_id, sql_current_date, get_current_org
from modules.evidence.scope import current_library_sql, evidence_scope_sql, evidence_search_sql
from modules.governance.entity_scope import entity_scope_sql


import re as _re
from core.best_effort import swallowed

# helpers
def _dict(row):
    return dict(row) if row else None

def _dicts(rows):
    return [dict(r) for r in rows]

def _find_unified_framework(db, grid_fw_name):
    """Find the unified frameworks.id for a grid_framework name.

    Tries exact match first, then normalized (strip version suffixes,
    collapse spaces/punctuation) so 'ISO27001' matches 'ISO 27001:2022'.
    """
    row = db.execute(
        "SELECT id FROM frameworks WHERE name=%s", (grid_fw_name,)
    ).fetchone()
    if row:
        return row[0]
    # Normalize: lowercase, remove colons, version suffixes, extra spaces
    def _norm(s):
        s = _re.sub(r'[:\-]', ' ', s.lower())
        s = _re.sub(r'\s*v?\d+(\.\d+)*\s*$', '', s)
        return _re.sub(r'\s+', '', s)
    target = _norm(grid_fw_name)
    all_fw = db.execute("SELECT id, name FROM frameworks").fetchall()
    for fid, fname in all_fw:
        if _norm(fname) == target:
            return fid
    return None

def _parse_json(val, default=None):
    if val is None:
        return default if default is not None else []
    if isinstance(val, (list, dict)):
        return val
    try:
        return json.loads(val)
    except (json.JSONDecodeError, TypeError):
        return default if default is not None else []


_DEFAULT_FRAMEWORKS = [
    ("ISO 27001:2022", "Information Security Management System", "#4f8ef7", "Security"),
    ("ISO 42001:2023", "AI Management System Standard", "#b06ef5", "AI Governance"),
    ("SOC 2 Type II", "Service Organization Controls", "#3ecf84", "Security"),
    ("PCI DSS v4.0", "Payment Card Industry Data Security Standard", "#f5a623", "Financial"),
    ("GDPR", "General Data Protection Regulation", "#2dcdc8", "Privacy"),
    ("Zimbabwe CDPA", "Cyber and Data Protection Act", "#3ecf84", "Privacy"),
    ("HIPAA", "Health Insurance Portability Act", "#f25c5c", "Healthcare"),
]

def seed_frameworks():
    """Seed GRID frameworks from defaults, then sync with unified frameworks table."""
    db = get_db()
    try:
        cnt = db.execute("SELECT COUNT(*) FROM grid_frameworks").fetchone()[0]
        if cnt == 0:
            for name, desc, color, ftype in _DEFAULT_FRAMEWORKS:
                db.execute(
                    "INSERT INTO grid_frameworks (name, description, color, type) "
                    "VALUES (%s,%s,%s,%s)", (name, desc, color, ftype),
                )
            db.commit()

        # Sync: import any active unified frameworks that have 'grid' in
        # relevant_modules but are missing from grid_frameworks.
        try:
            unified = db.execute(
                "SELECT name, description, color, type FROM frameworks "
                "WHERE is_active = 1 AND relevant_modules LIKE '%grid%'"
            ).fetchall()
            existing = {
                r[0] for r in db.execute(
                    "SELECT name FROM grid_frameworks"
                ).fetchall()
            }
            added = 0
            for row in unified:
                if row[0] not in existing:
                    db.execute(
                        "INSERT INTO grid_frameworks (name, description, color, type) "
                        "VALUES (%s,%s,%s,%s)",
                        (row[0], row[1], row[2] or "#4f8ef7", row[3] or "Security"),
                    )
                    added += 1
            if added:
                db.commit()
        except Exception:
            swallowed("seed_frameworks (frameworks)")  # unified frameworks table may not exist yet
    finally:
        db.close()

def list_frameworks():
    db = get_db()
    try:
        return _dicts(db.execute("SELECT * FROM grid_frameworks WHERE active=1 ORDER BY name").fetchall())
    finally:
        db.close()

def create_framework(data):
    db = get_db()
    try:
        cur = insert_returning_id(db,"INSERT INTO grid_frameworks (name, description, color, type) VALUES (%s,%s,%s,%s)",
            (data.get("name", "Unnamed"), data.get("description", ""), data.get("color", "#4f8ef7"), data.get("type", "Security")))
        db.commit()
        return cur
    finally:
        db.close()

def delete_framework(fid):
    db = get_db()
    try:
        db.execute("UPDATE grid_frameworks SET active=0 WHERE id=%s", (fid,))
        db.commit()
    finally:
        db.close()


def list_audits(bu_scope=None):
    import json as _json
    db = get_db()
    try:
        where_sql = ""
        params: list = []
        if bu_scope is not None:
            if bu_scope:
                ph = ",".join(["%s"] * len(bu_scope))
                where_sql = f" WHERE (a.business_unit_id IN ({ph}) OR a.business_unit_id IS NULL)"
                params = list(bu_scope)
            else:
                where_sql = " WHERE a.business_unit_id IS NULL"
        rows = _dicts(db.execute(
            "SELECT a.*, f.name AS framework_name, f.color AS framework_color, "
            "u.full_name AS lead_name, "
            "(SELECT COUNT(*) FROM grid_controls WHERE audit_id=a.id) AS total_controls, "
            "(SELECT COUNT(*) FROM grid_controls WHERE audit_id=a.id AND status='Complete') AS complete_controls "
            "FROM grid_audits a "
            "LEFT JOIN grid_frameworks f ON a.framework_id=f.id "
            "LEFT JOIN users u ON a.lead_id=u.id"
            f"{where_sql}"
            " ORDER BY a.created_at DESC",
            params,
        ).fetchall())
        for row in rows:
            if row.get("is_integrated") and row.get("framework_ids"):
                try:
                    fw_ids = _json.loads(row["framework_ids"])
                    if fw_ids:
                        ph = ",".join(["%s"] * len(fw_ids))
                        names = db.execute(
                            f"SELECT name FROM frameworks WHERE id IN ({ph}) ORDER BY name",
                            [int(x) for x in fw_ids],
                        ).fetchall()
                        row["framework_names"] = [r[0] for r in names]
                except (ValueError, TypeError):
                    pass
            if "framework_names" not in row:
                row["framework_names"] = []
        return rows
    finally:
        db.close()

def get_audit(aid):
    import json as _json
    db = get_db()
    try:
        audit = _dict(db.execute("""
            SELECT a.*, f.name AS framework_name, f.color AS framework_color
            FROM grid_audits a LEFT JOIN grid_frameworks f ON a.framework_id=f.id
            WHERE a.id=%s""", (aid,)).fetchone())
        if not audit:
            return None

        # For IMS audits, resolve all framework names from the stored IDs
        if audit.get("is_integrated") and audit.get("framework_ids"):
            try:
                fw_ids = _json.loads(audit["framework_ids"])
                if fw_ids:
                    ph = ",".join(["%s"] * len(fw_ids))
                    names = db.execute(
                        f"SELECT name FROM frameworks WHERE id IN ({ph}) ORDER BY name",
                        [int(x) for x in fw_ids],
                    ).fetchall()
                    audit["framework_names"] = [r[0] for r in names]
            except (ValueError, TypeError):
                audit["framework_names"] = []
        if "framework_names" not in audit:
            audit["framework_names"] = []

        controls = _dicts(db.execute("""
            SELECT c.*, u.full_name AS assignee_name,
                   (SELECT COUNT(*) FROM grid_evidence_items WHERE control_id=c.id) AS evidence_total,
                   (SELECT COUNT(*) FROM grid_evidence_files WHERE control_id=c.id) AS evidence_uploaded
            FROM grid_controls c LEFT JOIN users u ON c.assignee_id=u.id
            WHERE c.audit_id=%s ORDER BY c.control_id""", (aid,)).fetchall())
        timeline = _dicts(db.execute("SELECT * FROM grid_timeline WHERE audit_id=%s ORDER BY date", (aid,)).fetchall())
        audit["controls"] = controls
        audit["timeline"] = timeline
        return audit
    finally:
        db.close()

def get_incident_source_for_audit(audit_id):
    """Find the source incident (Sentinel breach or BCM incident) that triggered this audit."""
    db = get_db()
    try:
        link = db.execute(
            "SELECT source_module, source_type, source_id "
            "FROM cross_module_links "
            "WHERE target_module='grid' AND target_type='audit' AND target_id=%s "
            "AND source_module IN ('sentinel','bcm') "
            "ORDER BY id LIMIT 1",
            (audit_id,)
        ).fetchone()
        if not link:
            return None
        src_mod = link["source_module"]
        src_id = link["source_id"]
        if src_mod == "sentinel":
            row = db.execute(
                "SELECT id, title, description, severity, status, data_types, "
                "affected_count, root_cause, breach_type, regulation, discovery_date "
                "FROM sentinel_breaches WHERE id=%s", (src_id,)
            ).fetchone()
            if row:
                d = dict(row)
                d["source_module"] = "sentinel"
                d["type"] = d.get("breach_type") or "data_breach"
                d["cause"] = d.pop("root_cause", "")
                return d
        elif src_mod == "bcm":
            row = db.execute(
                "SELECT id, title, description, severity, status, impact "
                "FROM bcm_incidents WHERE id=%s", (src_id,)
            ).fetchone()
            if row:
                d = dict(row)
                d["source_module"] = "bcm"
                d["type"] = "business_continuity_incident"
                return d
        return None
    finally:
        db.close()


def get_aria_policy_titles(actor=None):
    """Return a list of ARIA policy titles for AI matching, scoped to the
    calling user's org/BU (PLAN-35 T08, section 10.2) so one organization's
    policy titles never enter another's AI-generated content. actor=None
    is kept only for callers that predate this scoping and returns []
    rather than silently falling back to an unscoped, cross-tenant query."""
    if actor is None:
        return []
    db = get_db()
    try:
        from modules.aria.policy_access import document_scope_sql
        scope_sql, scope_params = document_scope_sql(actor)
        rows = db.execute(
            f"SELECT title FROM aria_documents "
            f"WHERE status IN ('Approved','Published','Active') AND {scope_sql} "
            f"ORDER BY title",
            scope_params
        ).fetchall()
        return [r["title"] for r in rows]
    except Exception:
        swallowed("get_aria_policy_titles (aria_documents)")
        return []
    finally:
        db.close()


def get_active_regulations():
    """Return active framework/regulation names."""
    db = get_db()
    try:
        rows = db.execute(
            "SELECT name FROM frameworks WHERE is_active=1 ORDER BY name"
        ).fetchall()
        return [r["name"] for r in rows]
    except Exception:
        swallowed("get_active_regulations (frameworks)")
        return []
    finally:
        db.close()


def search_vault_for_evidence(user, evidence_names):
    """Search the Evidence Vault, within the user's scope, for items matching each evidence item name.

    Returns a dict: {evidence_name: [{id, title, category, status}]}
    """
    scope_sql, scope_params = evidence_scope_sql(user)
    db = get_db()
    try:
        result = {}
        for name in evidence_names:
            if not name.strip():
                result[name] = []
                continue
            search_sql, search_params = evidence_search_sql(name)
            rows = db.execute(
                "SELECT e.id, e.title, e.category, e.status FROM evidence_items e "
                f"WHERE {current_library_sql()} AND {search_sql} AND {scope_sql} "
                "ORDER BY e.updated_at DESC, e.id DESC LIMIT 3",
                [*search_params, *scope_params],
            ).fetchall()
            result[name] = [dict(r) for r in rows]
        return result
    finally:
        db.close()


def create_audit(data):
    import json as _json
    db = get_db()
    try:
        is_integrated = 1 if data.get("is_integrated") else 0
        framework_ids_json = None
        if is_integrated and data.get("framework_ids"):
            fw_ids = data["framework_ids"]
            if isinstance(fw_ids, list):
                framework_ids_json = _json.dumps(fw_ids)
            else:
                framework_ids_json = str(fw_ids)

        aid = insert_returning_id(db,
            "INSERT INTO grid_audits (name, framework_id, audit_type, auditor, lead_id, start_date, end_date, audit_date,"
            " scope, objective, criteria, methodology, is_integrated, framework_ids, business_unit_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (data.get("name", "Untitled Audit"), data.get("framework_id"), data.get("audit_type", "External"),
             data.get("auditor"), data.get("lead_id"), data.get("start_date"), data.get("end_date"),
             data.get("audit_date"), data.get("scope", ""), data.get("objective", ""),
             data.get("criteria", ""), data.get("methodology", ""),
             is_integrated, framework_ids_json, data.get("business_unit_id")))
        grid_fw_id = data.get("framework_id")

        # ── Auto-populate controls ───────────────────────────────────────────
        # Helper: insert controls from one grid_framework into this audit
        def _insert_controls_for_grid_fw(gfid):
            gf = db.execute("SELECT name FROM grid_frameworks WHERE id=%s", (gfid,)).fetchone()
            if not gf:
                return {}
            uf_id = _find_unified_framework(db, gf[0])
            if not uf_id:
                return {}
            return _insert_controls_for_unified_fw(uf_id, gfid)

        def _insert_controls_for_unified_fw(uf_id, display_fw_id=None):
            """Insert controls from the unified controls table into this audit.
            uf_id: the unified frameworks.id
            display_fw_id: the grid_frameworks.id for display grouping (falls back to uf_id)
            """
            unified_ctrls = db.execute(
                "SELECT ref, name, description, priority "
                "FROM controls WHERE framework_id=%s ORDER BY ref",
                (uf_id,),
            ).fetchall()
            inserted_ids = {}
            for c in unified_ctrls:
                new_id = insert_returning_id(db,
                    "INSERT INTO grid_controls "
                    "(audit_id, framework_id, control_id, name, description, risk_level) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (aid, display_fw_id or uf_id, c[0], c[1], c[2], c[3] or "Medium"),
                )
                inserted_ids[(uf_id, c[0])] = (new_id, uf_id)
            return inserted_ids

        if is_integrated and framework_ids_json:
            # IMS mode: framework_ids are unified frameworks.id values
            all_fw_ids = _json.loads(framework_ids_json)
            all_inserted = {}
            for uf_id in all_fw_ids:
                uf_id = int(uf_id)
                # Find or create a matching grid_framework for display grouping
                uf_row = db.execute("SELECT name FROM frameworks WHERE id=%s", (uf_id,)).fetchone()
                gf_id = None
                if uf_row:
                    gf_row = db.execute("SELECT id FROM grid_frameworks WHERE name=%s", (uf_row[0],)).fetchone()
                    gf_id = gf_row[0] if gf_row else None
                inserted = _insert_controls_for_unified_fw(uf_id, gf_id)
                all_inserted.update(inserted)

            # Auto-create grid_control_mappings from aria_control_mappings for mapped pairs
            for (uf_id_a, ref_a), (gc_id_a, _) in all_inserted.items():
                for (uf_id_b, ref_b), (gc_id_b, _) in all_inserted.items():
                    if uf_id_a >= uf_id_b:
                        continue  # avoid duplicates / self-links
                    # Check if these two unified controls are mapped
                    ctrl_a = db.execute(
                        "SELECT id FROM controls WHERE framework_id=%s AND ref=%s",
                        (uf_id_a, ref_a)
                    ).fetchone()
                    ctrl_b = db.execute(
                        "SELECT id FROM controls WHERE framework_id=%s AND ref=%s",
                        (uf_id_b, ref_b)
                    ).fetchone()
                    if not ctrl_a or not ctrl_b:
                        continue
                    is_mapped = db.execute(
                        "SELECT 1 FROM aria_control_mappings "
                        "WHERE ((source_control_id=%s AND target_control_id=%s) "
                        "   OR (source_control_id=%s AND target_control_id=%s)) "
                        "AND mapping_type IN ('equivalent','ims_equivalent') LIMIT 1",
                        (ctrl_a[0], ctrl_b[0], ctrl_b[0], ctrl_a[0])
                    ).fetchone()
                    if is_mapped:
                        db.execute(
                            "INSERT INTO grid_control_mappings "
                            "(source_control_id, target_control_id, mapping_type, confidence) "
                            "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                            (gc_id_a, gc_id_b, "ims_equivalent", 1.0),
                        )
        elif grid_fw_id:
            # Standard single-framework mode
            _insert_controls_for_grid_fw(grid_fw_id)

        sd, ad = data.get("start_date"), data.get("audit_date")
        if sd and ad:
            try:
                start = to_dt(sd)
                end = to_dt(ad)
                mid = start + (end - start) / 2
                for title, dt in [("Kick-off meeting", start), ("Evidence collection opens", start + timedelta(days=7)),
                                  ("Internal review deadline", mid), ("Auditor evidence submission", end - timedelta(days=14)),
                                  ("External audit date", end)]:
                    db.execute("INSERT INTO grid_timeline (audit_id, title, date, status) VALUES (%s,%s,%s,%s)",
                               (aid, title, dt.strftime("%Y-%m-%d"), "Pending"))
            except ValueError:
                pass
        from modules.grid.team import seed_lead
        seed_lead(db, aid, data.get("lead_id"))
        db.commit()
        return aid
    finally:
        db.close()

def is_audit_locked(audit_id, db=None):
    """Check if an audit is locked. Accepts optional db connection to avoid nesting."""
    own_db = db is None
    if own_db:
        db = get_db()
    dest = None
    try:
        row = db.execute("SELECT is_locked FROM grid_audits WHERE id=%s", (audit_id,)).fetchone()
        return bool(row and row[0])
    finally:
        if own_db:
            db.close()


def _assert_not_locked(audit_id, db=None):
    """Raise ValueError if audit is locked."""
    if is_audit_locked(audit_id, db):
        raise ValueError("Audit is locked and cannot be modified")


@watched("grid", "audit")
def update_audit(aid, data):
    db = get_db()
    try:
        _assert_not_locked(aid, db)
        fields, vals = [], []
        for col in ("name", "status", "auditor", "audit_date", "start_date", "end_date",
                    "audit_type", "lead_id", "framework_id",
                    "scope", "objective", "criteria", "methodology", "conclusion",
                    "parent_audit_id"):
            if col in data:
                fields.append(f"{col}=%s"); vals.append(data[col])
        if fields:
            vals.append(aid)
            db.execute(f"UPDATE grid_audits SET {','.join(fields)} WHERE id=%s", vals)
            if data.get("lead_id"):
                from modules.grid.team import seed_lead
                seed_lead(db, aid, data["lead_id"])
            db.commit()
    finally:
        db.close()

def audit_is_signed_or_locked(aid) -> bool:
    """An audit that has ever carried a sign-off is retained."""
    db = get_db()
    try:
        row = db.execute(
            "SELECT is_locked, first_signed_at, status, "
            "(SELECT COUNT(*) FROM grid_audit_signoffs s WHERE s.audit_id=a.id) AS signed "
            "FROM grid_audits a WHERE a.id=%s",
            (aid,),
        ).fetchone()
    finally:
        db.close()
    return bool(row and (row["is_locked"] or row["signed"] or row["first_signed_at"]
                         or str(row["status"] or "").lower() in ("completed", "closed")))


def nc_ids_for_audit(aid) -> list:
    db = get_db()
    try:
        return [r[0] for r in db.execute("SELECT id FROM grid_non_conformances WHERE audit_id=%s", (aid,)).fetchall()]
    finally:
        db.close()


def delete_audit(aid):
    db = get_db()
    try:
        audit = db.execute(
            "SELECT is_locked, first_signed_at, status FROM grid_audits WHERE id=%s", (aid,)
        ).fetchone()
        if not audit:
            raise ValueError("Audit not found")
        signed = db.execute(
            "SELECT 1 FROM grid_audit_signoffs WHERE audit_id=%s LIMIT 1", (aid,)
        ).fetchone()
        if (audit["is_locked"] or audit["first_signed_at"] or signed
                or str(audit["status"] or "").lower() in ("completed", "closed")):
            raise ValueError("Signed or completed audits must be retained; archive the audit instead")
        from core.auto_children import assert_no_active_workflow, retire_auto_children
        assert_no_active_workflow(db, "grid", ("audit",), aid)
        nc_ids = [row[0] for row in db.execute(
            "SELECT id FROM grid_non_conformances WHERE audit_id=%s", (aid,)
        ).fetchall()]
        for nc_id in nc_ids:
            assert_no_active_workflow(db, "grid", ("non_conformance", "finding"), nc_id)
            retire_auto_children(db, "grid", "non_conformance", nc_id)
        cids = [r[0] for r in db.execute("SELECT id FROM grid_controls WHERE audit_id=%s", (aid,)).fetchall()]
        for cid in cids:
            eids = [r[0] for r in db.execute("SELECT id FROM grid_evidence_files WHERE control_id=%s", (cid,)).fetchall()]
            for eid in eids:
                db.execute("DELETE FROM grid_approvals WHERE evidence_id=%s", (eid,))
            db.execute("DELETE FROM grid_evidence_files WHERE control_id=%s", (cid,))
            db.execute("DELETE FROM grid_evidence_items WHERE control_id=%s", (cid,))
            db.execute("DELETE FROM grid_control_comments WHERE control_id=%s", (cid,))
            db.execute("DELETE FROM grid_reminders WHERE control_id=%s", (cid,))
            db.execute("DELETE FROM grid_control_mappings WHERE source_control_id=%s OR target_control_id=%s", (cid, cid))
        db.execute("DELETE FROM grid_controls WHERE audit_id=%s", (aid,))
        db.execute("DELETE FROM grid_timeline WHERE audit_id=%s", (aid,))
        for child in ("grid_nc_evidence", "grid_nc_events", "grid_nc_comments"):
            db.execute(f"DELETE FROM {child} WHERE nc_id IN (SELECT id FROM grid_non_conformances WHERE audit_id=%s)", (aid,))
        db.execute("DELETE FROM grid_non_conformances WHERE audit_id=%s", (aid,))
        db.execute("DELETE FROM grid_reminders WHERE audit_id=%s", (aid,))
        db.execute("DELETE FROM grid_share_links WHERE audit_id=%s", (aid,))
        db.execute("DELETE FROM grid_compliance_scores WHERE audit_id=%s", (aid,))
        db.execute("DELETE FROM grid_audit_signoffs WHERE audit_id=%s", (aid,))
        db.execute("DELETE FROM grid_audits WHERE id=%s", (aid,))
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def list_controls(audit_id=None, status=None, risk_level=None, bu_scope=None):
    db = get_db()
    try:
        q = """SELECT c.*, u.full_name AS assignee_name,
               (SELECT COUNT(*) FROM grid_evidence_items WHERE control_id=c.id) AS evidence_total,
               (SELECT COUNT(*) FROM grid_evidence_files WHERE control_id=c.id) AS evidence_uploaded
               FROM grid_controls c JOIN grid_audits a ON a.id=c.audit_id LEFT JOIN users u ON c.assignee_id=u.id WHERE 1=1"""
        params = []
        if bu_scope is not None:
            placeholders = ",".join("%s" for _ in bu_scope)
            q += f" AND (a.business_unit_id IS NULL OR a.business_unit_id IN ({placeholders}))"
            params.extend(bu_scope)
        if audit_id:
            q += " AND c.audit_id=%s"; params.append(audit_id)
        if status:
            q += " AND c.status=%s"; params.append(status)
        if risk_level:
            q += " AND c.risk_level=%s"; params.append(risk_level)
        q += " ORDER BY c.control_id"
        return _dicts(db.execute(q, params).fetchall())
    finally:
        db.close()

def get_control(cid):
    db = get_db()
    try:
        ctrl = _dict(db.execute("""
            SELECT c.*, u.full_name AS assignee_name,
                   (SELECT COUNT(*) FROM grid_evidence_items WHERE control_id=c.id) AS evidence_total,
                   (SELECT COUNT(*) FROM grid_evidence_files WHERE control_id=c.id) AS evidence_uploaded
            FROM grid_controls c LEFT JOIN users u ON c.assignee_id=u.id WHERE c.id=%s""", (cid,)).fetchone())
        if not ctrl:
            return None
        ctrl["evidence_items"] = _dicts(db.execute("SELECT * FROM grid_evidence_items WHERE control_id=%s", (cid,)).fetchall())
        ctrl["evidence_files"] = _dicts(db.execute(
            "SELECT ef.*, u.full_name AS uploader_name FROM grid_evidence_files ef "
            "LEFT JOIN users u ON ef.uploaded_by=u.id WHERE ef.control_id=%s ORDER BY ef.created_at DESC", (cid,)).fetchall())
        ctrl["comments"] = _dicts(db.execute(
            "SELECT cc.*, u.full_name AS user_name FROM grid_control_comments cc "
            "LEFT JOIN users u ON cc.user_id=u.id WHERE cc.control_id=%s ORDER BY cc.created_at DESC", (cid,)).fetchall())
        ctrl["reminders"] = _dicts(db.execute("SELECT * FROM grid_reminders WHERE control_id=%s", (cid,)).fetchall())
        return ctrl
    finally:
        db.close()

def create_control(data):
    db = get_db()
    try:
        cid = insert_returning_id(db,
            "INSERT INTO grid_controls (audit_id, framework_id, control_id, name, description, risk_level, assignee_id, due_date) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (data.get("audit_id"), data.get("framework_id"), data.get("control_id", ""),
             data.get("name", "Untitled Control"), data.get("description", ""),
             data.get("risk_level", "Medium"), data.get("assignee_id"), data.get("due_date")))
        ev_req = data.get("evidence_required", [])
        if isinstance(ev_req, str):
            ev_req = _parse_json(ev_req, [])
        for ev_name in ev_req:
            if ev_name:
                db.execute("INSERT INTO grid_evidence_items (control_id, name) VALUES (%s,%s)", (cid, ev_name))
        db.commit()
        return cid
    finally:
        db.close()

def create_controls_bulk(audit_id, framework_id, controls):
    db = get_db()
    try:
        created = []
        for c in controls:
            cid = insert_returning_id(db,
                "INSERT INTO grid_controls (audit_id, framework_id, control_id, name, description, risk_level) VALUES (%s,%s,%s,%s,%s,%s)",
                (audit_id, framework_id, c.get("control_id", ""), c.get("name", ""), c.get("description", ""), c.get("risk_level", "Medium")))
            for ev in c.get("evidence_required", []):
                ev_name = ev.get("name", "") if isinstance(ev, dict) else ev
                if ev_name:
                    db.execute("INSERT INTO grid_evidence_items (control_id, name) VALUES (%s,%s)", (cid, ev_name))
            created.append(cid)
        db.commit()
        return created
    finally:
        db.close()

@watched("grid", "control")
def update_control(cid, data):
    db = get_db()
    try:
        # Check if parent audit is locked
        row = db.execute("SELECT audit_id, status FROM grid_controls WHERE id=%s", (cid,)).fetchone()
        if row:
            _assert_not_locked(row[0], db)
        fields, vals = [], []
        for col in ("status", "assignee_id", "due_date", "notes", "name", "description", "risk_level", "control_id"):
            if col in data:
                fields.append(f"{col}=%s"); vals.append(data[col])
        if row and "status" in data and (data["status"] or "") != (row["status"] or ""):
            fields.append("status_changed_at=%s"); vals.append(_now_text())
        if fields:
            vals.append(cid)
            db.execute(f"UPDATE grid_controls SET {','.join(fields)} WHERE id=%s", vals)
            db.commit()
        _auto_status_control(db, cid, data.get("status"))
    finally:
        db.close()

def _set_control_status(db, cid, status):
    """The automatic status change after a file is added or reviewed, with the time it changed (C1)."""
    db.execute("UPDATE grid_controls SET status=%s, status_changed_at=%s WHERE id=%s AND status != %s",
               (status, _now_text(), cid, status))


def _auto_status_control(db, cid, explicit_status=None, *, commit=True):
    """Auto-progress a control's status based on evidence state.

    Completion logic:
      - If evidence_items exist: Complete when every item has an approved file.
      - If no evidence_items: Complete when *all* uploaded files are approved.
      - In Progress when at least one file is uploaded but not yet fully approved.
      - Stays unchanged when the caller passes an explicit_status override.
    """
    if explicit_status:
        return

    items_required = db.execute(
        "SELECT COUNT(*) FROM grid_evidence_items WHERE control_id=%s", (cid,)
    ).fetchone()[0]
    files_total = db.execute(
        "SELECT COUNT(*) FROM grid_evidence_files WHERE control_id=%s", (cid,)
    ).fetchone()[0]
    files_approved = db.execute(
        "SELECT COUNT(*) FROM grid_evidence_files "
        "WHERE control_id=%s AND status IN ('approved', 'Approved')", (cid,)
    ).fetchone()[0]

    if items_required > 0:
        # Each evidence_item needs at least one approved file
        items_with_approval = db.execute(
            "SELECT COUNT(DISTINCT ei.id) FROM grid_evidence_items ei "
            "JOIN grid_evidence_files ef ON ef.evidence_item_id = ei.id "
            "WHERE ei.control_id = %s AND ef.status IN ('approved', 'Approved')",
            (cid,),
        ).fetchone()[0]
        if items_with_approval >= items_required:
            _set_control_status(db, cid, 'Complete')
            if commit:
                db.commit()
        elif files_total > 0:
            _set_control_status(db, cid, 'In Progress')
            if commit:
                db.commit()
    else:
        # No explicit items — all files must be approved
        if files_total > 0 and files_approved >= files_total:
            _set_control_status(db, cid, 'Complete')
            if commit:
                db.commit()
        elif files_total > 0:
            _set_control_status(db, cid, 'In Progress')
            if commit:
                db.commit()

def delete_control(cid):
    db = get_db()
    try:
        file_rows = db.execute(
            "SELECT id, file_path FROM grid_evidence_files WHERE control_id=%s", (cid,)
        ).fetchall()
        eids       = [r[0] for r in file_rows]
        file_paths = [r[1] for r in file_rows if r[1] and not str(r[1]).startswith(("aria://", "vault://"))]

        for eid in eids:
            db.execute("DELETE FROM grid_approvals WHERE evidence_id=%s", (eid,))
        db.execute("DELETE FROM grid_evidence_files WHERE control_id=%s", (cid,))
        db.execute("DELETE FROM grid_evidence_items WHERE control_id=%s", (cid,))
        db.execute("DELETE FROM grid_control_comments WHERE control_id=%s", (cid,))
        db.execute("DELETE FROM grid_reminders WHERE control_id=%s", (cid,))
        db.execute("DELETE FROM grid_control_mappings WHERE source_control_id=%s OR target_control_id=%s", (cid, cid))
        db.execute("DELETE FROM grid_controls WHERE id=%s", (cid,))
        db.commit()
    finally:
        db.close()

    import os
    root = Path(os.getenv("GRID_UPLOAD_DIR", "data/grid_uploads")).resolve()
    for fp_str in file_paths:
        try:
            p = Path(fp_str).resolve()
            if p.is_relative_to(root) and p.is_file():
                p.unlink()
        except OSError:
            pass


def get_evidence(control_id):
    db = get_db()
    try:
        items = _dicts(db.execute("SELECT * FROM grid_evidence_items WHERE control_id=%s", (control_id,)).fetchall())
        files = _dicts(db.execute(
            "SELECT ef.*, u.full_name AS uploader_name FROM grid_evidence_files ef "
            "LEFT JOIN users u ON ef.uploaded_by=u.id WHERE ef.control_id=%s ORDER BY ef.created_at DESC", (control_id,)).fetchall())
        # Annotate items with their file counts and approval status
        for item in items:
            mapped = [f for f in files if f.get("evidence_item_id") == item["id"]]
            item["file_count"] = len(mapped)
            item["has_approved"] = any(
                (f.get("status") or "").lower() in ("approved",) for f in mapped
            )
        return {"items": items, "files": files}
    finally:
        db.close()


def get_evidence_items(control_id):
    """Return evidence checklist items for a control with mapped file info.
    Uses a single JOIN query instead of N+1 per-item queries.
    """
    db = get_db()
    try:
        # Fetch items
        items = _dicts(db.execute(
            "SELECT * FROM grid_evidence_items WHERE control_id=%s ORDER BY id", (control_id,)
        ).fetchall())
        if not items:
            return items

        # Fetch ALL related files in one query (fix N+1)
        item_ids = [i["id"] for i in items]
        placeholders = ",".join(["%s"] * len(item_ids))
        all_files = _dicts(db.execute(
            f"SELECT ef.id, ef.evidence_item_id, ef.original_name, ef.status, ef.file_size "
            f"FROM grid_evidence_files ef "
            f"WHERE ef.evidence_item_id IN ({placeholders}) ORDER BY ef.created_at DESC",
            item_ids,
        ).fetchall())

        # Group files by item_id in Python
        files_by_item: dict = {}
        for f in all_files:
            files_by_item.setdefault(f["evidence_item_id"], []).append(f)

        for item in items:
            mapped = files_by_item.get(item["id"], [])
            item["files"] = mapped
            item["file_count"] = len(mapped)
            item["has_approved"] = any(
                (f.get("status") or "").lower() == "approved" for f in mapped
            )
        return items
    finally:
        db.close()


def create_evidence_item(control_id, name, description="", required=1):
    db = get_db()
    try:
        cur = insert_returning_id(db,
            "INSERT INTO grid_evidence_items (control_id, name, description, required) VALUES (%s,%s,%s,%s)",
            (control_id, name, description, required),
        )
        db.commit()
        return cur
    finally:
        db.close()


def delete_evidence_item(item_id):
    db = get_db()
    try:
        # Un-map any files that were linked to this item (don't delete the files)
        db.execute(
            "UPDATE grid_evidence_files SET evidence_item_id=NULL WHERE evidence_item_id=%s",
            (item_id,),
        )
        db.execute("DELETE FROM grid_evidence_items WHERE id=%s", (item_id,))
        db.commit()
    finally:
        db.close()

def create_evidence_file(data):
    """Create a new evidence file, or version-up an existing one if replace_id is set."""
    db = get_db()
    try:
        replace_id = data.get("replace_id")
        if replace_id:
            # ── Version-up: archive the current row, then update in-place ───
            existing = _dict(db.execute(
                "SELECT * FROM grid_evidence_files WHERE id=%s", (replace_id,)
            ).fetchone())
            if existing:
                db.execute(
                    "INSERT INTO grid_evidence_versions "
                    "(evidence_id, version, filename, original_name, file_path, "
                    "file_size, mime_type, uploaded_by, notes, created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (replace_id, existing["version"], existing["filename"],
                     existing["original_name"], existing["file_path"],
                     existing["file_size"], existing["mime_type"],
                     existing["uploaded_by"], existing["notes"],
                     existing["created_at"]),
                )
                new_version = (existing["version"] or 1) + 1
                db.execute(
                    "UPDATE grid_evidence_files SET "
                    "filename=%s, original_name=%s, file_path=%s, file_size=%s, "
                    "mime_type=%s, uploaded_by=%s, notes=%s, version=%s, "
                    "status='Uploaded', approved_by=NULL, approved_at=NULL, "
                    "expiry_notified=0, expires_at=%s, created_at=CURRENT_TIMESTAMP "
                    "WHERE id=%s",
                    (data["filename"], data["original_name"], data["file_path"],
                     data.get("file_size", 0), data.get("mime_type", ""),
                     data.get("uploaded_by"), data.get("notes"),
                     new_version, data.get("expires_at"), replace_id),
                )
                db.commit()
                _auto_status_control(db, existing["control_id"])
                sync_grid_evidence_to_vault(replace_id)
                return replace_id

        # ── Fresh upload ────────────────────────────────────────────────────
        fid = insert_returning_id(db,
            "INSERT INTO grid_evidence_files (control_id, evidence_item_id, filename, original_name, "
            "file_path, file_size, mime_type, uploaded_by, notes, expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (data["control_id"], data.get("evidence_item_id"), data["filename"],
             data["original_name"], data["file_path"], data.get("file_size", 0),
             data.get("mime_type", ""), data.get("uploaded_by"), data.get("notes"), data.get("expires_at")))
        db.commit()
        _auto_status_control(db, data["control_id"])
        # Sync to central vault (best-effort)
        try:
            sync_grid_evidence_to_vault(fid)
        except Exception:
            pass
        return fid
    finally:
        db.close()


def create_vault_backed_evidence_file(data: dict, content: bytes, user: dict) -> tuple[int, int]:
    """Store one immutable Vault file and its GRID review reference atomically.

    GRID retains approval decisions. Replacing a version proposes fresh Vault
    links for review and never carries forward a prior approval.
    """
    import re
    from modules.evidence import proof, storage
    from modules.governance.entity_scope import entity_scope_sql

    info = storage.describe(content, data.get("original_name"), data.get("mime_type"),
                            max_bytes=50 * 1024 * 1024)
    org_id = user.get("org_id") or get_current_org()
    if not org_id:
        raise ValueError("Select an organization first")
    if len(data.get("notes") or "") > 4000:
        raise ValueError("Notes exceed the allowed length")
    expires_at = data.get("expires_at") or None
    if expires_at:
        try:
            expires_at = datetime.strptime(expires_at, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            raise ValueError("Write expiry as YYYY-MM-DD") from None
    db = get_db()
    stored_path = None
    try:
        control_scope, scope_params = entity_scope_sql(("grid", "control"), user, "c")
        control = db.execute(
            "SELECT c.id, c.audit_id, a.business_unit_id FROM grid_controls c "
            f"JOIN grid_audits a ON a.id=c.audit_id WHERE c.id=%s AND {control_scope}",
            [data["control_id"], *scope_params],
        ).fetchone()
        if control is None:
            raise LookupError("Control not found")
        if data.get("evidence_item_id"):
            checklist = db.execute(
                "SELECT 1 FROM grid_evidence_items WHERE id=%s AND control_id=%s",
                (data["evidence_item_id"], control["id"]),
            ).fetchone()
            if checklist is None:
                raise LookupError("Evidence item not found")
        previous = None
        previous_vault = None
        if data.get("replace_id"):
            previous = db.execute(
                "SELECT * FROM grid_evidence_files WHERE id=%s AND control_id=%s",
                (data["replace_id"], control["id"]),
            ).fetchone()
            if previous is None:
                raise LookupError("Evidence file not found")
            match = re.fullmatch(r"vault://([1-9][0-9]*)", previous["file_path"] or "")
            if match:
                vault_scope, vault_params = evidence_scope_sql(user)
                previous_vault = db.execute(
                    f"SELECT e.id, e.version, e.owner_user_id FROM evidence_items e "
                    f"WHERE e.id=%s AND e.org_id=%s AND {vault_scope}",
                    [int(match.group(1)), org_id, *vault_params],
                ).fetchone()
                if previous_vault is None:
                    raise LookupError("Vault item not found")
        stored_name, stored_path = storage.write(content, info["extension"])
        version = previous_vault["version"] + 1 if previous_vault else 1
        mime = info["mime_type"]
        category = ("report" if mime == "application/pdf" else
                    "screenshot" if mime.startswith("image/") else "general")
        vault_id = insert_returning_id(db,
            "INSERT INTO evidence_items "
            "(title, description, file_path, file_name, file_size, file_hash, mime_type, "
            "category, tags, status, expiry_date, uploaded_by, org_id, business_unit_id, "
            "owner_user_id, version, parent_id) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (info["original_name"], "GRID control evidence", stored_name, info["original_name"],
             info["file_size"], info["file_hash"], mime, category, "grid,audit",
             "current", expires_at, user["id"], org_id, control["business_unit_id"],
             previous_vault["owner_user_id"] if previous_vault else user["id"],
             version, previous_vault["id"] if previous_vault else None))
        if previous_vault:
            db.execute("UPDATE evidence_items SET status='superseded', updated_at=CURRENT_TIMESTAMP "
                       "WHERE id=%s", (previous_vault["id"],))
            proof.carry_forward(db, user, previous_vault["id"], vault_id)
        for entity_type, entity_id in (("control", control["id"]), ("audit", control["audit_id"])):
            present = db.execute(
                "SELECT id FROM evidence_links WHERE evidence_id=%s AND module='grid' "
                "AND entity_type=%s AND entity_id=%s AND deleted_at IS NULL",
                (vault_id, entity_type, entity_id),
            ).fetchone()
            if present is None:
                db.execute(
                    "INSERT INTO evidence_links (evidence_id,module,entity_type,entity_id,linked_by) "
                    "VALUES (%s,'grid',%s,%s,%s)",
                    (vault_id, entity_type, entity_id, user["id"]),
                )
        if previous:
            db.execute(
                "INSERT INTO grid_evidence_versions "
                "(evidence_id,version,filename,original_name,file_path,file_size,mime_type,"
                "uploaded_by,status,approved_by,approved_at,notes,created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (previous["id"], previous["version"], previous["filename"],
                 previous["original_name"], previous["file_path"], previous["file_size"],
                 previous["mime_type"], previous["uploaded_by"], previous["status"],
                 previous["approved_by"], previous["approved_at"], previous["notes"],
                 previous["created_at"]),
            )
            grid_id = previous["id"]
            db.execute(
                "UPDATE grid_evidence_files SET filename=%s,original_name=%s,file_path=%s,"
                "file_size=%s,mime_type=%s,uploaded_by=%s,notes=%s,version=%s,"
                "status='Uploaded',approved_by=NULL,approved_at=NULL,expiry_notified=0,"
                "expires_at=%s,created_at=CURRENT_TIMESTAMP WHERE id=%s",
                (stored_name, info["original_name"], f"vault://{vault_id}", info["file_size"],
                 mime, user["id"], data.get("notes"), (previous["version"] or 1) + 1,
                 expires_at, grid_id),
            )
        else:
            grid_id = insert_returning_id(db,
                "INSERT INTO grid_evidence_files "
                "(control_id,evidence_item_id,filename,original_name,file_path,file_size,"
                "mime_type,uploaded_by,notes,expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (control["id"], data.get("evidence_item_id"), stored_name,
                 info["original_name"], f"vault://{vault_id}", info["file_size"], mime,
                 user["id"], data.get("notes"), expires_at),
            )
        _auto_status_control(db, control["id"], commit=False)
        db.commit()
        stored_path = None  # the committed Vault row now owns these bytes
        return grid_id, vault_id
    except Exception:
        db.rollback()
        if stored_path is not None:
            stored_path.unlink(missing_ok=True)
        raise
    finally:
        db.close()


def get_evidence_versions(evidence_id, org_id):
    """Return version history (oldest first) for an evidence file."""
    db = get_db()
    try:
        rows = db.execute(
            "SELECT ev.*, u.full_name AS uploader_name, x.vault_evidence_id "
            "FROM grid_evidence_versions ev "
            "LEFT JOIN users u ON ev.uploaded_by = u.id "
            "LEFT JOIN evidence_file_crosswalk x ON x.module='grid_version' "
            "AND x.source_id=ev.id AND x.org_id=%s "
            "WHERE ev.evidence_id = %s ORDER BY ev.version ASC",
            (org_id, evidence_id),
        ).fetchall()
        versions = _dicts(rows)
        for version in versions:
            path = version.pop("file_path") or ""
            version["storage_state"] = ("vault" if path.startswith("vault://")
                                        else "legacy_needs_migration")
            if version["storage_state"] == "vault" and version["vault_evidence_id"] is None:
                pointer = path.removeprefix("vault://")
                version["vault_evidence_id"] = int(pointer) if pointer.isascii() and pointer.isdigit() else None
        return versions
    finally:
        db.close()

def get_evidence_file(eid):
    db = get_db()
    try:
        return _dict(db.execute("SELECT * FROM grid_evidence_files WHERE id=%s", (eid,)).fetchone())
    finally:
        db.close()

class ReviewRefused(ValueError):
    """An evidence review the rules refuse; the message is safe to show."""


def _review(db, eid, status, reviewer_id, reason=None, approval_id=None) -> int:
    """Record one review decision in the caller's transaction and return the control id.

    status is 'Approved' or 'Rejected' (the routes check it); the uploader never reviews their own file (the same rule
    as the Vault proof model); the audit must not be locked. A rejection keeps its reason in the approval history and
    tells the uploader."""
    if status not in ("Approved", "Rejected"):
        raise ReviewRefused("Choose Approved or Rejected")
    row = db.execute(
        "SELECT f.control_id, f.uploaded_by, f.original_name, c.audit_id FROM grid_evidence_files f "
        "JOIN grid_controls c ON c.id=f.control_id WHERE f.id=%s", (eid,)).fetchone()
    if row is None:
        raise LookupError("Evidence file not found")
    _assert_not_locked(row["audit_id"], db)
    if row["uploaded_by"] is not None and row["uploaded_by"] == reviewer_id:
        raise ReviewRefused("You added this file, so someone else on the audit team must review it.")
    db.execute("UPDATE grid_evidence_files SET status=%s, approved_by=%s, approved_at=CURRENT_TIMESTAMP WHERE id=%s",
               (status, reviewer_id, eid))
    if approval_id is not None:
        db.execute("UPDATE grid_approvals SET status=%s, comments=%s, decided_at=CURRENT_TIMESTAMP WHERE id=%s",
                   (status.lower(), reason, approval_id))
    elif reason:
        stage = db.execute("SELECT COALESCE(MAX(stage),0) FROM grid_approvals WHERE evidence_id=%s",
                           (eid,)).fetchone()[0]
        db.execute("INSERT INTO grid_approvals (evidence_id, stage, approver_id, status, comments, decided_at) "
                   "VALUES (%s,%s,%s,%s,%s,CURRENT_TIMESTAMP)", (eid, stage + 1, reviewer_id, status.lower(), reason))
    if status == "Rejected" and row["uploaded_by"]:
        db.execute("INSERT INTO notifications (user_id, module, title, message, link) VALUES (%s,%s,%s,%s,%s)",
                   (row["uploaded_by"], "grid", "Evidence returned to you",
                    f"{row['original_name'] or 'A file you added'} was rejected: {reason}"[:500],
                    "/grid/evidence"))
    _auto_status_control(db, row["control_id"], commit=False)
    return row["control_id"]


def review_evidence(eid, status, reviewer_id, reason=None):
    db = get_db()
    try:
        _review(db, eid, status, reviewer_id, reason)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

def delete_evidence_file(eid):
    db = get_db()
    try:
        file = db.execute(
            "SELECT ef.control_id, ef.status, ef.notes, c.audit_id "
            "FROM grid_evidence_files ef JOIN grid_controls c ON c.id=ef.control_id "
            "WHERE ef.id=%s", (eid,)
        ).fetchone()
        if not file:
            raise ValueError("Evidence file not found")
        versioned = db.execute(
            "SELECT 1 FROM grid_evidence_versions WHERE evidence_id=%s LIMIT 1", (eid,)
        ).fetchone()
        if str(file["status"] or "").lower() == "approved" or versioned:
            raise ValueError("Reviewed or versioned evidence must be retained")
        db.execute("DELETE FROM grid_approvals WHERE evidence_id=%s", (eid,))
        # Preserve the canonical Vault artifact and its history. Only the GRID
        # claim is removed; a reused artifact can still support other claims.
        tag = f"grid_evidence_id={eid}"
        mirrored = db.execute(
            "SELECT id FROM evidence_items WHERE tags LIKE %s OR tags LIKE %s",
            (f"%{tag},%", f"%{tag}"),
        ).fetchall()
        marker = _re.match(r"^From Evidence Vault \(vault_evidence_id=([1-9][0-9]*),", file["notes"] or "")
        ids = {row["id"] for row in mirrored}
        if marker:
            ids.add(int(marker.group(1)))
        for vault_id in ids:
            db.execute(
                "UPDATE evidence_links SET deleted_at=CURRENT_TIMESTAMP "
                "WHERE evidence_id=%s AND module='grid' AND entity_type='control' "
                "AND entity_id=%s AND deleted_at IS NULL",
                (vault_id, file["control_id"]),
            )
            remaining_grid = db.execute(
                "SELECT 1 FROM evidence_links WHERE evidence_id=%s AND module='grid' "
                "AND entity_type='control' AND deleted_at IS NULL LIMIT 1", (vault_id,)
            ).fetchone()
            if not remaining_grid:
                db.execute(
                    "UPDATE evidence_links SET deleted_at=CURRENT_TIMESTAMP "
                    "WHERE evidence_id=%s AND module='grid' AND entity_type='audit' "
                    "AND entity_id=%s AND deleted_at IS NULL",
                    (vault_id, file["audit_id"]),
                )
        for row in mirrored:
            live = db.execute(
                "SELECT 1 FROM evidence_links WHERE evidence_id=%s AND deleted_at IS NULL LIMIT 1",
                (row["id"],),
            ).fetchone()
            if not live:
                db.execute(
                    "UPDATE evidence_items SET status='archived' WHERE id=%s AND status!='archived'",
                    (row["id"],),
                )
        db.execute("DELETE FROM grid_evidence_files WHERE id=%s", (eid,))
        db.commit()
    finally:
        db.close()


def add_comment(control_id, user_id, content):
    db = get_db()
    try:
        cur = insert_returning_id(db,"INSERT INTO grid_control_comments (control_id, user_id, content) VALUES (%s,%s,%s)", (control_id, user_id, content))
        db.commit()
        return cur
    finally:
        db.close()


def create_reminder(data):
    db = get_db()
    try:
        cur = insert_returning_id(db,"INSERT INTO grid_reminders (control_id, audit_id, user_id, frequency) VALUES (%s,%s,%s,%s)",
            (data.get("control_id"), data.get("audit_id"), data["user_id"], data.get("frequency", "weekly")))
        db.commit()
        return cur
    finally:
        db.close()

def get_pending_reminders(audit_id):
    db = get_db()
    try:
        return _dicts(db.execute("""
            SELECT c.*, u.full_name AS assignee_name, u.email AS assignee_email
            FROM grid_controls c LEFT JOIN users u ON c.assignee_id=u.id
            WHERE c.audit_id=%s AND c.status!='Complete' AND u.email IS NOT NULL
        """, (audit_id,)).fetchall())
    finally:
        db.close()


# CAP lifecycle steps (ordered)
_CAP_STATUSES = [
    "Open", "RCA", "CAP Submitted", "Approved",
    "Implementation", "Verification", "Closed",
]
_NC_STATUSES   = {"open", "closed"}
_NC_SEVERITIES = {"minor", "major", "critical"}

# What the history of a finding calls each editable field. Fields in _NC_VALUE_FIELDS keep their old and new value
# (a severity or a date); the free-text fields are named only, never copied, since their old text may hold personal
# data the editor meant to remove.
_NC_FIELD_LABELS = {
    "title": "title", "description": "description", "severity": "severity", "root_cause": "root cause",
    "corrective_action": "corrective action", "preventive_action": "preventive action", "due_date": "due date",
    "target_date": "target date", "verification_notes": "verification notes",
    "response_deadline": "response deadline", "effectiveness_review": "effectiveness review",
}
_NC_VALUE_FIELDS = ("severity", "due_date", "target_date", "response_deadline")
_COMMENT_MAX = 4000


def _now_text() -> str:
    return utcnow().strftime("%Y-%m-%d %H:%M:%S")


def _nc_event(db, ncid, actor_id, action, from_value=None, to_value=None, detail=None) -> None:
    """One line of a finding's history. The caller writes it on the same connection as the change and commits both
    together, so a change that fails or is refused leaves no history behind."""
    db.execute(
        "INSERT INTO grid_nc_events (nc_id, actor_id, action, from_value, to_value, detail, created_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (ncid, actor_id, action,
         None if from_value in (None, "") else str(from_value)[:200],
         None if to_value in (None, "") else str(to_value)[:200],
         (str(detail)[:300] if detail else None), _now_text()))


def _next_nc_ref(db, audit_id):
    """The audit's next finding number. The counter only goes up, so a deleted finding's number is never re-used;
    the UPDATE holds the audit row until commit, so two people raising findings at once get different numbers (and the
    unique index uq_grid_nc_ref refuses a duplicate if anything else ever tries)."""
    db.execute("UPDATE grid_audits SET nc_seq = COALESCE(nc_seq, 0) + 1 WHERE id=%s", (audit_id,))
    row = db.execute("SELECT nc_seq FROM grid_audits WHERE id=%s", (audit_id,)).fetchone()
    return row[0] if row else None


def nc_ref(ref_no) -> str:
    return f"F-{int(ref_no):03d}" if ref_no else ""


def list_ncs(audit_id=None, status=None, cap_status=None, bu_scope=None):
    """bu_scope is applied via the NC's own (NOT NULL) parent audit's
    business_unit_id -- grid_non_conformances has no BU column of its own
    and needs none: audit_id is a required FK, so this join is always valid
    for every row, present or future, with no backfill risk (unlike
    bcm_incidents/sentinel_dsr in this same finding, F16, which had no
    reliable column to scope through at all)."""
    db = get_db()
    try:
        q = (
            "SELECT nc.*, u.full_name AS assigned_name, "
            "v.full_name AS verified_by_name, "
            "m.full_name AS mgmt_response_by_name, "
            "c.control_id AS ctrl_ref, c.name AS control_name, "
            "a.name AS audit_name "
            "FROM grid_non_conformances nc "
            "LEFT JOIN users u ON nc.assigned_to=u.id "
            "LEFT JOIN users v ON nc.verified_by=v.id "
            "LEFT JOIN users m ON nc.mgmt_response_by=m.id "
            "LEFT JOIN grid_controls c ON nc.control_id=c.id "
            "LEFT JOIN grid_audits a ON nc.audit_id=a.id "
            "WHERE 1=1"
        )
        params = []
        if audit_id:
            q += " AND nc.audit_id=%s"
            params.append(audit_id)
        if status:
            q += " AND nc.status=%s"
            params.append(status)
        if cap_status:
            q += " AND nc.cap_status=%s"
            params.append(cap_status)
        if bu_scope is not None:
            ph = ",".join(["%s"] * len(bu_scope))
            q += f" AND (a.business_unit_id IN ({ph}) OR a.business_unit_id IS NULL)"
            params.extend(bu_scope)
        q += " ORDER BY nc.created_at DESC"
        return _dicts(db.execute(q, params).fetchall())
    finally:
        db.close()

def get_nc(ncid, bu_scope=None):
    """Returns None both when ncid doesn't exist and when its parent audit
    is outside bu_scope, so a 404 built from this never confirms another
    BU's NC id is real (same fail-closed shape as
    modules/evidence/routes.py's _scoped_evidence_item)."""
    db = get_db()
    try:
        nc = _dict(db.execute(
            "SELECT nc.*, u.full_name AS assigned_name, "
            "v.full_name AS verified_by_name, "
            "m.full_name AS mgmt_response_by_name, "
            "c.control_id AS ctrl_ref, c.name AS control_name, "
            "a.name AS audit_name, a.business_unit_id AS audit_business_unit_id "
            "FROM grid_non_conformances nc "
            "LEFT JOIN users u ON nc.assigned_to=u.id "
            "LEFT JOIN users v ON nc.verified_by=v.id "
            "LEFT JOIN users m ON nc.mgmt_response_by=m.id "
            "LEFT JOIN grid_controls c ON nc.control_id=c.id "
            "LEFT JOIN grid_audits a ON nc.audit_id=a.id "
            "WHERE nc.id=%s", (ncid,)).fetchone())
        if nc is None or bu_scope is None:
            return nc
        if nc.get("audit_business_unit_id") is None or nc["audit_business_unit_id"] in bu_scope:
            return nc
        return None
    finally:
        db.close()

def create_nc(data, actor_id=None):
    db = get_db()
    try:
        audit_id = data.get("audit_id")
        if audit_id:
            _assert_not_locked(audit_id, db)
        severity = data.get("severity") if data.get("severity") in _NC_SEVERITIES else "minor"
        cur = insert_returning_id(db,
            "INSERT INTO grid_non_conformances "
            "(audit_id, control_id, title, description, severity, assigned_to, due_date, cap_status, ref_no) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (audit_id, data.get("control_id"),
             data.get("title", "Untitled NC"), data.get("description", ""),
             severity, data.get("assigned_to"),
             data.get("due_date"), "Open", _next_nc_ref(db, audit_id)))
        _nc_event(db, cur, actor_id, "raised", to_value="Open", detail=severity)
        if data.get("assigned_to"):
            _nc_event(db, cur, actor_id, "assigned", to_value=data["assigned_to"])
        db.commit()
        return cur
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

@watched("grid", "nc")
def update_nc(ncid, data, bu_scope=None, actor_id=None):
    """No-ops (returns False) if ncid's parent audit is outside bu_scope,
    mirroring get_nc's fail-closed check -- callers must treat False as
    HTTPException(404), never apply data anyway."""
    if bu_scope is not None and get_nc(ncid, bu_scope=bu_scope) is None:
        return False
    db = get_db()
    try:
        # Check if parent audit is locked
        old = db.execute("SELECT * FROM grid_non_conformances WHERE id=%s", (ncid,)).fetchone()
        if old is None:
            return False
        _assert_not_locked(old["audit_id"], db)
        # The stage (cap_status, the legacy open/closed status, who verified) is never edited here: it moves only
        # through its own steps (advance, revert, the management decision, the owner's answer), so a plain edit cannot
        # approve or close a finding past the decision that step requires.
        fields, vals = [], []
        for col in ("title", "description", "severity", "assigned_to",
                     "root_cause", "corrective_action", "preventive_action",
                     "due_date", "target_date",
                     "verification_notes",
                     "response_deadline", "effectiveness_review"):
            if col not in data:
                continue
            val = data[col]
            if col == "severity" and val not in _NC_SEVERITIES:
                continue
            fields.append(f"{col}=%s")
            vals.append(val)
        if fields:
            written = dict(zip((f.split("=")[0] for f in fields), vals))
            vals.append(ncid)
            db.execute(
                f"UPDATE grid_non_conformances SET {','.join(fields)} WHERE id=%s",
                vals,
            )
            changed = [c for c, v in written.items() if str(old[c] if old[c] is not None else "") != str(v if v is not None else "")]
            named = []
            for col in changed:
                if col == "assigned_to":
                    _nc_event(db, ncid, actor_id, "assigned", old[col], written[col])
                elif col in _NC_VALUE_FIELDS:
                    _nc_event(db, ncid, actor_id, "edited", old[col], written[col], detail=_NC_FIELD_LABELS[col])
                else:
                    named.append(_NC_FIELD_LABELS[col])
            if named:
                _nc_event(db, ncid, actor_id, "edited", detail=", ".join(named))
            db.commit()
        return True
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

def advance_cap_status(ncid, user_id=None):
    """Advance a NC to the next CAP lifecycle step. Returns new status or None."""
    db = get_db()
    try:
        row = db.execute(
            "SELECT cap_status FROM grid_non_conformances WHERE id=%s", (ncid,)
        ).fetchone()
        if not row:
            return None
        _assert_not_locked(db.execute("SELECT audit_id FROM grid_non_conformances WHERE id=%s",
                                      (ncid,)).fetchone()[0], db)
        current = row[0] or "Open"
        try:
            idx = _CAP_STATUSES.index(current)
        except ValueError:
            idx = 0
        if idx >= len(_CAP_STATUSES) - 1:
            return current  # already at Closed
        if current == "CAP Submitted":
            raise FindingRefused("A submitted plan moves on only through the management decision (approve or reject).")
        next_status = _CAP_STATUSES[idx + 1]
        sets = "cap_status=%s"
        params = [next_status]
        if next_status == "Verification" and user_id:
            sets += ", verified_by=%s, verified_at=CURRENT_TIMESTAMP"
            params.append(user_id)
        if next_status == "Closed":
            sets += ", closed_at=CURRENT_TIMESTAMP, status='closed'"
        params.append(ncid)
        db.execute(
            f"UPDATE grid_non_conformances SET {sets} WHERE id=%s", params
        )
        _nc_event(db, ncid, user_id, "advanced", current, next_status)
        db.commit()
        return next_status
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

def revert_cap_status(ncid, actor_id=None):
    """Move a NC back one CAP lifecycle step. Returns new status or None."""
    db = get_db()
    try:
        row = db.execute(
            "SELECT cap_status FROM grid_non_conformances WHERE id=%s", (ncid,)
        ).fetchone()
        if not row:
            return None
        _assert_not_locked(db.execute("SELECT audit_id FROM grid_non_conformances WHERE id=%s",
                                      (ncid,)).fetchone()[0], db)
        current = row[0] or "Open"
        try:
            idx = _CAP_STATUSES.index(current)
        except ValueError:
            idx = 0
        if idx <= 0:
            return current  # already at Open
        prev_status = _CAP_STATUSES[idx - 1]
        # If reverting from Closed, re-open
        sets = "cap_status=%s"
        params = [prev_status]
        if current == "Closed":
            sets += ", closed_at=NULL, status='open'"
        params.append(ncid)
        db.execute(
            f"UPDATE grid_non_conformances SET {sets} WHERE id=%s", params
        )
        _nc_event(db, ncid, actor_id, "reverted", current, prev_status)
        db.commit()
        return prev_status
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

def submit_mgmt_response(ncid, user_id, status, response_text=None, response_deadline=None):
    """
    Manager approves or rejects a CAP.
    status: 'Approved' or 'Rejected'
    On approval: auto-advances cap_status from 'CAP Submitted' to 'Approved'.
    On rejection: reverts cap_status back to 'RCA' so the assignee can rework.
    """
    if status not in ("Approved", "Rejected"):
        return None
    db = get_db()
    try:
        row = db.execute(
            "SELECT cap_status FROM grid_non_conformances WHERE id=%s", (ncid,)
        ).fetchone()
        if not row:
            return None
        _assert_not_locked(db.execute("SELECT audit_id FROM grid_non_conformances WHERE id=%s",
                                      (ncid,)).fetchone()[0], db)
        if (row[0] or "Open") != "CAP Submitted":
            raise FindingRefused("Only a submitted plan takes a management decision.")
        sets = (
            "mgmt_response_status=%s, mgmt_response_by=%s, "
            "mgmt_response_at=CURRENT_TIMESTAMP"
        )
        params = [status, user_id]
        if response_text is not None:
            sets += ", mgmt_response=%s"
            params.append(response_text)
        if response_deadline is not None:
            sets += ", response_deadline=%s"
            params.append(response_deadline)
        # On approval, advance to 'Approved' stage
        if status == "Approved":
            sets += ", cap_status='Approved'"
        # On rejection, revert to 'RCA' for rework
        elif status == "Rejected":
            sets += ", cap_status='RCA'"
        params.append(ncid)
        db.execute(
            f"UPDATE grid_non_conformances SET {sets} WHERE id=%s", params
        )
        _nc_event(db, ncid, user_id, "plan_approved" if status == "Approved" else "plan_rejected",
                  "CAP Submitted", "Approved" if status == "Approved" else "RCA")
        db.commit()
        # Return the new cap_status
        new = db.execute(
            "SELECT cap_status FROM grid_non_conformances WHERE id=%s", (ncid,)
        ).fetchone()
        return new[0] if new else None
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


class FindingRefused(ValueError):
    """A change to a finding that its stage does not allow; the message is safe to show."""


OWNER_FINDING_FIELDS = ("root_cause", "corrective_action", "preventive_action")
_OWNER_EDITABLE = ("Open", "RCA")


def list_my_findings(user_id):
    """The findings assigned to this person, with what they need to answer them, and nothing else of the audit."""
    db = get_db()
    try:
        return _dicts(db.execute(
            "SELECT nc.id, nc.title, nc.description, nc.severity, nc.cap_status, nc.due_date, "
            "nc.root_cause, nc.corrective_action, nc.preventive_action, "
            "nc.mgmt_response_status, nc.mgmt_response, a.name AS audit_name, a.is_locked, "
            "c.control_id AS ctrl_ref, c.name AS control_name "
            "FROM grid_non_conformances nc JOIN grid_audits a ON a.id=nc.audit_id "
            "LEFT JOIN grid_controls c ON c.id=nc.control_id "
            "WHERE nc.assigned_to=%s AND COALESCE(nc.cap_status,'Open')<>'Closed' "
            "ORDER BY nc.due_date IS NULL, nc.due_date, nc.id", (user_id,)).fetchall())
    finally:
        db.close()


def answer_my_finding(ncid, user_id, answers, action):
    """The assignee writes the root cause and plan (while Open or RCA), submits the plan for the management decision,
    or, once the plan is approved, says the work is done so the audit team can verify it. Returns the stage."""
    answers = {k: v for k, v in answers.items() if k in OWNER_FINDING_FIELDS}
    db = get_db()
    try:
        nc = db.execute(
            "SELECT nc.audit_id, nc.assigned_to, nc.cap_status, nc.title, nc.root_cause, nc.corrective_action, "
            "nc.preventive_action, "
            "a.lead_id FROM grid_non_conformances nc JOIN grid_audits a ON a.id=nc.audit_id WHERE nc.id=%s",
            (ncid,)).fetchone()
        if nc is None or nc["assigned_to"] != user_id:
            raise LookupError("Finding not found")
        _assert_not_locked(nc["audit_id"], db)
        stage = nc["cap_status"] or "Open"
        if answers and stage not in _OWNER_EDITABLE:
            raise FindingRefused("The plan was already submitted. Ask the audit team to return it if it must change.")
        new_stage = "RCA" if answers and stage == "Open" else stage
        notice = None
        if action == "submit":
            if stage not in _OWNER_EDITABLE:
                raise FindingRefused("Only a plan that has not been submitted yet can be submitted.")
            merged = {k: answers.get(k, nc[k]) for k in ("root_cause", "corrective_action")}
            if not (merged["root_cause"] or "").strip() or not (merged["corrective_action"] or "").strip():
                raise FindingRefused("Write the root cause and the corrective action before submitting.")
            new_stage = "CAP Submitted"
            notice = ("Corrective action plan submitted", "is waiting for the management decision")
        elif action == "implemented":
            if stage not in ("Approved", "Implementation"):
                raise FindingRefused("Only an approved plan can be marked as done.")
            new_stage = "Verification"
            notice = ("Corrective action ready for verification", "is ready for the audit team to verify")
        sets = [f"{k}=%s" for k in answers] + ["cap_status=%s"]
        db.execute(f"UPDATE grid_non_conformances SET {','.join(sets)} WHERE id=%s",
                   (*answers.values(), new_stage, ncid))
        changed = [_NC_FIELD_LABELS[k] for k, v in answers.items() if (nc[k] or "") != (v or "")]
        if changed:
            _nc_event(db, ncid, user_id, "owner_answered", detail=", ".join(changed))
        if new_stage != stage:
            _nc_event(db, ncid, user_id, {"submit": "plan_submitted", "implemented": "marked_done"}.get(action, "advanced"),
                      stage, new_stage)
        if notice and nc["lead_id"] and nc["lead_id"] != user_id:
            db.execute("INSERT INTO notifications (user_id, module, title, message, link) VALUES (%s,%s,%s,%s,%s)",
                       (nc["lead_id"], "grid", notice[0], f"{nc['title'] or 'A finding'} {notice[1]}."[:500],
                        "/grid/findings"))
        db.commit()
        return new_stage
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def delete_nc(ncid, bu_scope=None):
    """Returns False (caller 404s) if ncid's parent audit is outside bu_scope."""
    if bu_scope is not None and get_nc(ncid, bu_scope=bu_scope) is None:
        return False
    db = get_db()
    try:
        parent = db.execute(
            "SELECT a.is_locked, a.first_signed_at, a.status, "
            "(SELECT 1 FROM grid_audit_signoffs s WHERE s.audit_id=a.id LIMIT 1) AS signed "
            "FROM grid_non_conformances n JOIN grid_audits a ON a.id=n.audit_id WHERE n.id=%s",
            (ncid,),
        ).fetchone()
        if parent and (parent["is_locked"] or parent["first_signed_at"] or parent["signed"]
                       or str(parent["status"] or "").lower() in ("completed", "closed")):
            raise ValueError("Findings in a signed or completed audit must be retained")
        from core.auto_children import assert_no_active_workflow, retire_auto_children
        assert_no_active_workflow(db, "grid", ("non_conformance", "finding"), ncid)
        retire_auto_children(db, "grid", "non_conformance", ncid)
        db.execute("DELETE FROM grid_nc_evidence WHERE nc_id=%s", (ncid,))
        db.execute("DELETE FROM grid_nc_events WHERE nc_id=%s", (ncid,))
        db.execute("DELETE FROM grid_nc_comments WHERE nc_id=%s", (ncid,))
        db.execute("DELETE FROM grid_non_conformances WHERE id=%s", (ncid,))
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# ── NC-Evidence Links ──────────────────────────────────────────────────────

def list_nc_evidence(ncid):
    """Return all evidence files linked to a non-conformance."""
    db = get_db()
    try:
        rows = db.execute(
            "SELECT lnk.id AS link_id, lnk.notes AS link_notes, lnk.linked_at, "
            "ef.id AS evidence_id, ef.original_name, ef.filename, ef.file_size, "
            "ef.mime_type, ef.status AS evidence_status, ef.created_at AS uploaded_at, "
            "u.full_name AS linked_by_name, "
            "up.full_name AS uploader_name "
            "FROM grid_nc_evidence lnk "
            "JOIN grid_evidence_files ef ON lnk.evidence_file_id = ef.id "
            "LEFT JOIN users u ON lnk.linked_by = u.id "
            "LEFT JOIN users up ON ef.uploaded_by = up.id "
            "WHERE lnk.nc_id=%s "
            "ORDER BY lnk.linked_at DESC",
            (ncid,)
        ).fetchall()
        return _dicts(rows)
    finally:
        db.close()


def _nc_audit_id(db, ncid):
    row = db.execute("SELECT audit_id FROM grid_non_conformances WHERE id=%s", (ncid,)).fetchone()
    if row is None:
        raise LookupError("Finding not found")
    return row[0]


def link_evidence_to_nc(ncid, evidence_file_id, linked_by=None, notes=None):
    """Link an evidence file to a non-conformance. Returns link id or None on duplicate."""
    db = get_db()
    try:
        _assert_not_locked(_nc_audit_id(db, ncid), db)
        row_id = insert_returning_id(db,
            "INSERT INTO grid_nc_evidence (nc_id, evidence_file_id, linked_by, notes) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (ncid, evidence_file_id, linked_by, notes),
        )
        if row_id is not None:
            name = db.execute("SELECT original_name FROM grid_evidence_files WHERE id=%s", (evidence_file_id,)).fetchone()
            _nc_event(db, ncid, linked_by, "evidence_linked", detail=name[0] if name else None)
        db.commit()
        return row_id
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def unlink_evidence_from_nc(link_id, actor_id=None):
    """Remove an NC-evidence link by its id."""
    db = get_db()
    try:
        link = db.execute(
            "SELECT l.nc_id, ef.original_name FROM grid_nc_evidence l "
            "LEFT JOIN grid_evidence_files ef ON ef.id=l.evidence_file_id WHERE l.id=%s", (link_id,)).fetchone()
        if link is None:
            return
        _assert_not_locked(_nc_audit_id(db, link["nc_id"]), db)
        db.execute("DELETE FROM grid_nc_evidence WHERE id=%s", (link_id,))
        _nc_event(db, link["nc_id"], actor_id, "evidence_unlinked", detail=link["original_name"])
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# ── Finding history and comments (audit workflow plan, B1 and B2) ────────────

def list_nc_events(ncid):
    """A finding's history, oldest first, with each person's name. An assignment shows names, not user ids."""
    db = get_db()
    try:
        rows = _dicts(db.execute(
            "SELECT e.id, e.action, e.from_value, e.to_value, e.detail, e.created_at, u.full_name AS actor_name "
            "FROM grid_nc_events e LEFT JOIN users u ON u.id=e.actor_id WHERE e.nc_id=%s ORDER BY e.id",
            (ncid,)).fetchall())
        ids = {int(v) for r in rows if r["action"] == "assigned"
               for v in (r["from_value"], r["to_value"]) if v and str(v).isdigit()}
        names = {}
        if ids:
            marks = ",".join(["%s"] * len(ids))
            names = {r[0]: r[1] for r in db.execute(
                f"SELECT id, full_name FROM users WHERE id IN ({marks})", tuple(ids)).fetchall()}
        for r in rows:
            if r["action"] == "assigned":
                for key in ("from_value", "to_value"):
                    v = r[key]
                    r[key] = (names.get(int(v)) or "a former user") if v and str(v).isdigit() else None
        return rows
    finally:
        db.close()


def list_nc_comments(ncid):
    db = get_db()
    try:
        comments = _dicts(db.execute(
            "SELECT c.id, c.content, c.created_at, u.full_name AS user_name FROM grid_nc_comments c "
            "LEFT JOIN users u ON u.id=c.user_id WHERE c.nc_id=%s ORDER BY c.id", (ncid,)).fetchall())
        if comments:
            mentioned = db.execute(
                "SELECT m.comment_id, m.user_id FROM grid_nc_mentions m "
                "JOIN grid_nc_comments c ON c.id=m.comment_id WHERE c.nc_id=%s", (ncid,)).fetchall()
            by_comment = {}
            for row in mentioned:
                by_comment.setdefault(row["comment_id"], []).append(row["user_id"])
            for comment in comments:
                comment["mention_ids"] = by_comment.get(comment["id"], [])
        return comments
    finally:
        db.close()


def add_nc_comment(ncid, user_id, content, *, mention_ids=(), actor=None):
    """A comment on a finding. Refused once the audit is locked: the signed record stays as it was signed."""
    content = (content or "").strip()
    if not content:
        raise FindingRefused("Write a comment first.")
    if len(content) > _COMMENT_MAX:
        raise FindingRefused(f"A comment holds up to {_COMMENT_MAX:,} characters.")
    if mention_ids and actor is None:
        raise ValueError("An actor is required for mentions")
    db = get_db()
    try:
        audit_id = _nc_audit_id(db, ncid)
        _assert_not_locked(audit_id, db)
        cid = insert_returning_id(db, "INSERT INTO grid_nc_comments (nc_id, user_id, content, created_at) "
                                      "VALUES (%s,%s,%s,%s)", (ncid, user_id, content, _now_text()))
        _nc_event(db, ncid, user_id, "commented")
        notified = []
        if mention_ids:
            from core.rbac import has_capability
            from modules.grid.assignments import _covers, _person
            from modules.grid.team import may_read

            audit = db.execute("SELECT business_unit_id FROM grid_audits WHERE id=%s", (audit_id,)).fetchone()
            for mention_id in mention_ids:
                try:
                    person = _person(db, actor, mention_id)
                except HTTPException:
                    continue  # revoked, deleted or from another organization: never notify
                if (not _covers(db, person, audit["business_unit_id"])
                        or not has_capability(person, "grid.finding.view")
                        or not may_read(person, audit_id)):
                    continue
                db.execute("INSERT INTO grid_nc_mentions (comment_id, user_id) VALUES (%s,%s)",
                           (cid, mention_id))
                db.execute("INSERT INTO notifications (user_id, module, title, message, link) "
                           "VALUES (%s,%s,%s,%s,%s)",
                           (mention_id, "grid", "Mentioned in an audit finding",
                            "Open the finding to read the comment.", f"/grid/findings?audit_id={audit_id}"))
                notified.append(mention_id)
        db.commit()
        return cid, notified
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_available_evidence_for_nc(ncid):
    """Return evidence files from the same audit as the NC, not yet linked."""
    db = get_db()
    try:
        rows = db.execute(
            "SELECT ef.id, ef.original_name, ef.file_size, ef.mime_type, "
            "ef.status, c.control_id AS ctrl_ref, c.name AS control_name "
            "FROM grid_evidence_files ef "
            "JOIN grid_controls c ON ef.control_id = c.id "
            "JOIN grid_non_conformances nc ON nc.audit_id = c.audit_id "
            "WHERE nc.id=%s "
            "AND ef.id NOT IN (SELECT evidence_file_id FROM grid_nc_evidence WHERE nc_id=%s) "
            "ORDER BY ef.original_name",
            (ncid, ncid)
        ).fetchall()
        return _dicts(rows)
    finally:
        db.close()


def list_vendors(status=None, risk_level=None):
    db = get_db()
    try:
        q = "SELECT * FROM grid_vendors WHERE 1=1"
        params = []
        if status:
            q += " AND status=%s"; params.append(status)
        if risk_level:
            q += " AND risk_level=%s"; params.append(risk_level)
        q += " ORDER BY name"
        vendors = _dicts(db.execute(q, params).fetchall())
        if vendors:
            vids = [v["id"] for v in vendors]
            placeholders = ", ".join(["%s"] * len(vids))
            all_assessments = _dicts(db.execute(
                f"SELECT * FROM grid_vendor_assessments "
                f"WHERE vendor_id IN ({placeholders}) "
                f"ORDER BY assessment_date DESC, id DESC",
                vids,
            ).fetchall())
            latest_map = {}
            for a in all_assessments:
                vid = a["vendor_id"]
                if vid not in latest_map:
                    latest_map[vid] = a
            for v in vendors:
                v["latest_assessment"] = latest_map.get(v["id"])
        return vendors
    finally:
        db.close()

def get_vendor(vid):
    db = get_db()
    try:
        v = _dict(db.execute("SELECT * FROM grid_vendors WHERE id=%s", (vid,)).fetchone())
        if v:
            v["assessments"] = _dicts(db.execute("SELECT * FROM grid_vendor_assessments WHERE vendor_id=%s ORDER BY assessment_date DESC", (vid,)).fetchall())
        return v
    finally:
        db.close()

def create_vendor(data):
    db = get_db()
    try:
        # Ensure canonical vendor identity
        canonical_id = data.get("canonical_id")
        if not canonical_id:
            try:
                from core.vendor_link import ensure_canonical
                canonical_id = ensure_canonical(db, data.get("name", ""), data.get("contact_email"))
            except Exception:
                pass
        cur = insert_returning_id(db,
            "INSERT INTO grid_vendors (name, contact_name, contact_email, services, risk_level, status, frameworks, contract_expiry, notes, canonical_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (data.get("name", "Unnamed"), data.get("contact_name"), data.get("contact_email"),
             data.get("services"), data.get("risk_level", "medium"), data.get("status", "active"),
             data.get("frameworks"), data.get("contract_expiry"), data.get("notes"), canonical_id))
        db.commit()
        return cur
    finally:
        db.close()

@watched("grid", "vendor")
def update_vendor(vid, data):
    db = get_db()
    try:
        fields, vals = [], []
        for col in ("name", "contact_name", "contact_email", "services", "risk_level", "status", "frameworks", "contract_expiry", "notes"):
            if col in data:
                fields.append(f"{col}=%s"); vals.append(data[col])
        if fields:
            vals.append(vid)
            db.execute(f"UPDATE grid_vendors SET {','.join(fields)} WHERE id=%s", vals)
            db.commit()
    finally:
        db.close()

def delete_vendor(vid):
    db = get_db()
    try:
        db.execute("DELETE FROM grid_vendor_assessments WHERE vendor_id=%s", (vid,))
        db.execute("DELETE FROM grid_vendors WHERE id=%s", (vid,))
        db.commit()
    finally:
        db.close()

def create_vendor_assessment(vid, data):
    db = get_db()
    try:
        cur = insert_returning_id(db,
            "INSERT INTO grid_vendor_assessments (vendor_id, score, findings, action_required, assessed_by) VALUES (%s,%s,%s,%s,%s)",
            (vid, data.get("score"), data.get("findings"), data.get("action_required"), data.get("assessed_by")))
        db.commit()
        return cur
    finally:
        db.close()


def bulk_approve_evidence(eids, status, approved_by, bu_scope=None, reason=None, may_review=None):
    """Approve or reject multiple evidence files at once.

    PLAN-36 P06 discovery found this took the posted id list on trust with
    no ownership/BU check at all -- any holder of grid.evidence.approve
    could approve/reject any evidence file company-wide by id, regardless
    of which audit/business unit it actually belongs to. Scoped the same
    way grid_non_conformances' fix (F16, this session) scopes NCs: through
    the evidence file's control's parent audit's business_unit_id (no new
    column, control_id/audit_id are both required FKs so the join is
    always valid). Silently skips (never applies) an out-of-scope id
    rather than raising, since this is a bulk operation over a
    caller-controlled list -- the caller only learns the true count
    applied.

    Each file goes through the same review rules as a single one (_review): a file the caller uploaded, a file of a
    locked audit, or (through may_review) a file of an audit the caller is not on the team of is skipped. Returns
    (applied, skipped)."""
    db = get_db()
    try:
        applied = skipped = 0
        for eid in eids:
            row = db.execute(
                "SELECT a.id AS audit_id, a.business_unit_id FROM grid_evidence_files ef "
                "JOIN grid_controls c ON ef.control_id = c.id "
                "JOIN grid_audits a ON c.audit_id = a.id WHERE ef.id=%s",
                (eid,),
            ).fetchone()
            if not row or (bu_scope is not None and row["business_unit_id"] is not None
                           and row["business_unit_id"] not in bu_scope) \
                    or (may_review is not None and not may_review(row["audit_id"])):
                skipped += 1
                continue
            db.execute("SAVEPOINT grid_bulk_review")
            try:
                _review(db, eid, status, approved_by, reason)
            except (ReviewRefused, ValueError):
                db.execute("ROLLBACK TO SAVEPOINT grid_bulk_review")
                skipped += 1
            else:
                applied += 1
            db.execute("RELEASE SAVEPOINT grid_bulk_review")
        db.commit()
        return applied, skipped
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_all_evidence(audit_id=None, status=None, mime_type=None, bu_scope=None, user=None):
    """Return all evidence files across audits, with control/audit context."""
    db = get_db()
    try:
        q = (
            "SELECT ef.*, u.full_name AS uploader_name, "
            "c.control_id AS ctrl_ref, c.name AS control_name, c.audit_id, "
            "a.name AS audit_name, a.status AS audit_status "
            "FROM grid_evidence_files ef "
            "LEFT JOIN users u ON ef.uploaded_by=u.id "
            "JOIN grid_controls c ON ef.control_id=c.id "
            "JOIN grid_audits a ON c.audit_id=a.id "
            "WHERE 1=1"
        )
        params = []
        if user is not None:
            scope_sql, scope_params = entity_scope_sql(("grid", "audit"), user, "a")
            q += f" AND {scope_sql}"
            params.extend(scope_params)
        elif bu_scope is not None:
            placeholders = ",".join("%s" for _ in bu_scope)
            q += f" AND (a.business_unit_id IS NULL OR a.business_unit_id IN ({placeholders}))"
            params.extend(bu_scope)
        if audit_id:
            q += " AND c.audit_id=%s"
            params.append(audit_id)
        if status:
            q += " AND ef.status=%s"
            params.append(status)
        if mime_type:
            q += " AND ef.mime_type LIKE %s"
            params.append(f"%{mime_type}%")
        q += " ORDER BY ef.created_at DESC"
        return _dicts(db.execute(q, params).fetchall())
    finally:
        db.close()


def get_evidence_completeness(audit_id):
    """Return evidence completeness stats for an audit.

    Uses 3 aggregate queries regardless of control count instead of
    5-7 queries per control (was ~700 queries for a 100-control audit).
    """
    db = get_db()
    try:
        controls = _dicts(db.execute(
            "SELECT c.id, c.control_id AS ctrl_ref, c.name, c.status "
            "FROM grid_controls c WHERE c.audit_id=%s ORDER BY c.control_id",
            (audit_id,),
        ).fetchall())

        if not controls:
            return {
                "totalControls": 0, "controlsComplete": 0,
                "controlsWithEvidence": 0, "controlsWithoutEvidence": 0,
                "totalItems": 0, "itemsWithEvidence": 0, "itemsApproved": 0,
                "totalFiles": 0, "approvedFiles": 0, "pendingFiles": 0, "rejectedFiles": 0,
                "completionPct": 0, "evidencePct": 0, "approvalPct": 0,
                "controlsMissing": [], "controlsDetail": [],
            }

        # One query for all file counts per control
        file_rows = _dicts(db.execute(
            "SELECT ef.control_id, "
            "COUNT(*) AS total_files, "
            "SUM(CASE WHEN ef.status IN ('approved','Approved') THEN 1 ELSE 0 END) AS approved, "
            "SUM(CASE WHEN ef.status IS NULL OR ef.status IN ('Uploaded','pending','') THEN 1 ELSE 0 END) AS pending, "
            "SUM(CASE WHEN ef.status IN ('rejected','Rejected') THEN 1 ELSE 0 END) AS rejected "
            "FROM grid_evidence_files ef "
            "WHERE ef.control_id IN (SELECT id FROM grid_controls WHERE audit_id=%s) "
            "GROUP BY ef.control_id",
            (audit_id,),
        ).fetchall())
        file_stats = {r["control_id"]: r for r in file_rows}

        # One query for all evidence item counts per control
        item_rows = _dicts(db.execute(
            "SELECT ei.control_id, "
            "COUNT(DISTINCT ei.id) AS total_items, "
            "COUNT(DISTINCT CASE WHEN ef.id IS NOT NULL THEN ei.id ELSE NULL END) AS items_with_evidence, "
            "COUNT(DISTINCT CASE WHEN ef.status IN ('approved','Approved') THEN ei.id ELSE NULL END) AS items_approved "
            "FROM grid_evidence_items ei "
            "LEFT JOIN grid_evidence_files ef ON ef.evidence_item_id=ei.id "
            "WHERE ei.control_id IN (SELECT id FROM grid_controls WHERE audit_id=%s) "
            "GROUP BY ei.control_id",
            (audit_id,),
        ).fetchall())
        item_stats = {r["control_id"]: r for r in item_rows}

        total_files = 0
        approved_files = 0
        pending_files = 0
        rejected_files = 0
        total_items = 0
        items_with_evidence = 0
        items_approved = 0
        controls_complete = 0
        controls_with_evidence = []
        controls_without_evidence = []

        for ctrl in controls:
            cid = ctrl["id"]
            fs  = file_stats.get(cid, {})
            its = item_stats.get(cid, {})

            files    = fs.get("total_files", 0) or 0
            approved = fs.get("approved", 0) or 0
            pending  = fs.get("pending", 0) or 0
            rejected = fs.get("rejected", 0) or 0

            total_files         += files
            approved_files      += approved
            pending_files       += pending
            rejected_files      += rejected
            total_items         += its.get("total_items", 0) or 0
            items_with_evidence += its.get("items_with_evidence", 0) or 0
            items_approved      += its.get("items_approved", 0) or 0

            if ctrl.get("status") == "Complete":
                controls_complete += 1

            if files > 0:
                controls_with_evidence.append({
                    "id": cid,
                    "ctrl_ref": ctrl["ctrl_ref"],
                    "name": ctrl["name"],
                    "files": files,
                    "approved": approved,
                    "pending": pending,
                    "rejected": rejected,
                })
            else:
                controls_without_evidence.append({
                    "id": cid,
                    "ctrl_ref": ctrl["ctrl_ref"],
                    "name": ctrl["name"],
                })

        total_controls = len(controls)
        return {
            "totalControls": total_controls,
            "controlsComplete": controls_complete,
            "controlsWithEvidence": len(controls_with_evidence),
            "controlsWithoutEvidence": len(controls_without_evidence),
            "totalItems": total_items,
            "itemsWithEvidence": items_with_evidence,
            "itemsApproved": items_approved,
            "totalFiles": total_files,
            "approvedFiles": approved_files,
            "pendingFiles": pending_files,
            "rejectedFiles": rejected_files,
            "completionPct": round(controls_complete / total_controls * 100) if total_controls else 0,
            "evidencePct": round(len(controls_with_evidence) / total_controls * 100) if total_controls else 0,
            "approvalPct": round(approved_files / total_files * 100) if total_files else 0,
            "controlsMissing": controls_without_evidence,
            "controlsDetail": controls_with_evidence,
        }
    finally:
        db.close()


def get_approvals(evidence_id):
    """Staged approvals, plus a direct decision on the file (the quick Approve or Reject) when no stage decided it,
    so the history never reads empty for a file that was approved."""
    db = get_db()
    try:
        staged = _dicts(db.execute(
            "SELECT a.*, u.full_name AS approver_name FROM grid_approvals a "
            "LEFT JOIN users u ON a.approver_id=u.id WHERE a.evidence_id=%s ORDER BY a.stage", (evidence_id,)).fetchall())
        if not any(a.get("decided_at") for a in staged):
            direct = _dict(db.execute(
                "SELECT f.status, f.approved_at, u.full_name AS approver_name FROM grid_evidence_files f "
                "LEFT JOIN users u ON u.id=f.approved_by "
                "WHERE f.id=%s AND f.approved_by IS NOT NULL AND LOWER(f.status) IN ('approved','rejected')",
                (evidence_id,)).fetchone())
            if direct:
                staged.append({"stage": "Direct", "status": direct["status"].lower(), "approver_name": direct["approver_name"],
                               "decided_at": direct["approved_at"], "comments": "Decided directly on the file."})
        return staged
    finally:
        db.close()

def request_approval(evidence_id, approver_id):
    db = get_db()
    try:
        max_stage = db.execute("SELECT COALESCE(MAX(stage),0) FROM grid_approvals WHERE evidence_id=%s", (evidence_id,)).fetchone()[0]
        cur = insert_returning_id(db,"INSERT INTO grid_approvals (evidence_id, stage, approver_id) VALUES (%s,%s,%s)", (evidence_id, max_stage + 1, approver_id))
        db.commit()
        return cur
    finally:
        db.close()

def decide_approval(approval_id, status, comments, reviewer_id):
    """Decide a staged approval: the same rules and the same transaction as a direct review."""
    db = get_db()
    try:
        row = db.execute("SELECT evidence_id FROM grid_approvals WHERE id=%s", (approval_id,)).fetchone()
        if row is None:
            raise LookupError("Approval not found")
        _review(db, row["evidence_id"], status, reviewer_id, comments, approval_id=approval_id)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def list_mappings(audit_id, bu_scope=None):
    """List cross-mappings touching this audit. When bu_scope is given, a
    mapping is only returned if BOTH sides' audits are in scope -- the
    caller's own audit_id being in scope (checked by the route) does not by
    itself clear the OTHER side of the mapping, which may belong to a
    different, out-of-scope business unit's audit."""
    db = get_db()
    try:
        q = """
            SELECT m.*, s.name AS source_name, s.control_id AS source_ctrl_id,
                   t.name AS target_name, t.control_id AS target_ctrl_id
            FROM grid_control_mappings m
            JOIN grid_controls s ON m.source_control_id=s.id
            JOIN grid_audits sa ON sa.id=s.audit_id
            JOIN grid_controls t ON m.target_control_id=t.id
            JOIN grid_audits ta ON ta.id=t.audit_id
            WHERE (s.audit_id=%s OR t.audit_id=%s)
        """
        params = [audit_id, audit_id]
        if bu_scope is not None:
            placeholders = ",".join(["%s"] * len(bu_scope))
            q += f" AND (sa.business_unit_id IS NULL OR sa.business_unit_id IN ({placeholders}))"
            q += f" AND (ta.business_unit_id IS NULL OR ta.business_unit_id IN ({placeholders}))"
            params += list(bu_scope) + list(bu_scope)
        return _dicts(db.execute(q, params).fetchall())
    finally:
        db.close()

def create_mapping(source_id, target_id, mapping_type="equivalent", confidence=None):
    db = get_db()
    try:
        cur = insert_returning_id(db,"INSERT INTO grid_control_mappings (source_control_id, target_control_id, mapping_type, confidence) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (source_id, target_id, mapping_type, confidence))
        db.commit()
        return cur
    finally:
        db.close()

def save_mappings_bulk(mappings):
    db = get_db()
    try:
        for m in mappings:
            db.execute("INSERT INTO grid_control_mappings (source_control_id, target_control_id, mapping_type, confidence) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (m["source_control_id"], m["target_control_id"], m.get("mapping_type", "equivalent"), m.get("confidence")))
        db.commit()
    finally:
        db.close()

def delete_mapping(mid):
    db = get_db()
    try:
        db.execute("DELETE FROM grid_control_mappings WHERE id=%s", (mid,))
        db.commit()
    finally:
        db.close()


def create_share_link(audit_id, created_by, auditor_email=None, expires_days=30):
    db = get_db()
    try:
        token = secrets.token_urlsafe(32)
        expires = (utcnow() + timedelta(days=expires_days)).strftime("%Y-%m-%d %H:%M:%S")
        cur = insert_returning_id(db,"INSERT INTO grid_share_links (audit_id, token, created_by, auditor_email, expires_at) VALUES (%s,%s,%s,%s,%s)",
            (audit_id, token, created_by, auditor_email, expires))
        db.commit()
        return {"id": cur, "token": token, "expires_at": expires}
    finally:
        db.close()

def list_share_links(audit_id):
    db = get_db()
    try:
        return _dicts(db.execute("SELECT * FROM grid_share_links WHERE audit_id=%s AND active=1 ORDER BY created_at DESC", (audit_id,)).fetchall())
    finally:
        db.close()

def validate_share_link(token, recipient_email=None):
    db = get_db()
    try:
        link = _dict(db.execute("SELECT * FROM grid_share_links WHERE token=%s AND active=1", (token,)).fetchone())
        if not link:
            return None
        if link.get("expires_at") and to_dt(link["expires_at"]) < utcnow():
            return None
        invited_email = (link.get("auditor_email") or "").strip()
        if invited_email and (
            not recipient_email or invited_email.casefold() != recipient_email.casefold()
        ):
            return None
        db.execute("UPDATE grid_share_links SET access_count=access_count+1 WHERE id=%s", (link["id"],))
        db.commit()
        return link
    finally:
        db.close()

def revoke_share_link(sid):
    db = get_db()
    try:
        db.execute("UPDATE grid_share_links SET active=0 WHERE id=%s", (sid,))
        db.commit()
    finally:
        db.close()


def get_audit_stats(audit_id):
    db = get_db()
    try:
        total = db.execute("SELECT COUNT(*) FROM grid_controls WHERE audit_id=%s", (audit_id,)).fetchone()[0]
        complete = db.execute("SELECT COUNT(*) FROM grid_controls WHERE audit_id=%s AND status='Complete'", (audit_id,)).fetchone()[0]
        in_progress = db.execute("SELECT COUNT(*) FROM grid_controls WHERE audit_id=%s AND status='In Progress'", (audit_id,)).fetchone()[0]
        overdue = db.execute(f"SELECT COUNT(*) FROM grid_controls WHERE audit_id=%s AND due_date < {sql_current_date()} AND status!='Complete'", (audit_id,)).fetchone()[0]
        ev_total = db.execute("SELECT COUNT(*) FROM grid_evidence_items ei JOIN grid_controls c ON ei.control_id=c.id WHERE c.audit_id=%s", (audit_id,)).fetchone()[0]
        ev_uploaded = db.execute("SELECT COUNT(*) FROM grid_evidence_files ef JOIN grid_controls c ON ef.control_id=c.id WHERE c.audit_id=%s", (audit_id,)).fetchone()[0]
        audit = _dict(db.execute("SELECT audit_date FROM grid_audits WHERE id=%s", (audit_id,)).fetchone())
        days = None
        if audit and audit.get("audit_date"):
            try:
                days = (datetime.strptime(audit["audit_date"], "%Y-%m-%d") - utcnow()).days
            except ValueError:
                pass
        return {
            "total": total, "complete": complete, "inProgress": in_progress,
            "notStarted": total - complete - in_progress, "overdue": overdue,
            "evidenceTotal": ev_total, "evidenceUploaded": ev_uploaded,
            "daysToAudit": days,
            "completionPct": round(complete / total * 100) if total else 0,
        }
    finally:
        db.close()


def log_activity(user_id, action, entity_type, entity_id, details=None):
    db = get_db()
    try:
        db.execute("INSERT INTO audit_log (user_id, action, module, entity_type, entity_id, details, org_id) VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (user_id, action, "grid", entity_type, entity_id, json.dumps(details) if details else None, get_current_org()))
        db.commit()
    finally:
        db.close()

def list_activity(limit=50):
    db = get_db()
    try:
        org_id = get_current_org()
        sql = ("SELECT a.*, u.full_name AS user_name FROM audit_log a "
               "LEFT JOIN users u ON a.user_id=u.id WHERE a.module='grid' ")
        params = []
        if org_id is not None:
            sql += "AND a.org_id=%s "
            params.append(org_id)
        sql += "ORDER BY a.created_at DESC LIMIT %s"
        params.append(limit)
        return _dicts(db.execute(sql, tuple(params)).fetchall())
    finally:
        db.close()


def update_timeline(tid, data):
    db = get_db()
    try:
        fields, vals = [], []
        for col in ("title", "date", "status"):
            if col in data:
                fields.append(f"{col}=%s"); vals.append(data[col])
        if fields:
            vals.append(tid)
            db.execute(f"UPDATE grid_timeline SET {','.join(fields)} WHERE id=%s", vals)
            db.commit()
    finally:
        db.close()


def record_score(audit_id, score, details=None):
    db = get_db()
    try:
        cur = insert_returning_id(db,"INSERT INTO grid_compliance_scores (audit_id, score, details) VALUES (%s,%s,%s)",
            (audit_id, score, json.dumps(details) if details else None))
        db.commit()
        return cur
    finally:
        db.close()

def list_scores(audit_id, limit=60):
    db = get_db()
    try:
        return _dicts(db.execute(
            "SELECT * FROM grid_compliance_scores WHERE audit_id=%s ORDER BY created_at DESC LIMIT %s",
            (audit_id, limit)).fetchall())
    finally:
        db.close()


# ═════════════════════════════════════════════════════════════════════════════
# Report persistence
# ═════════════════════════════════════════════════════════════════════════════

def create_report(data):
    """Save a generated report record."""
    db = get_db()
    try:
        cur = insert_returning_id(db,
            "INSERT INTO grid_reports "
            "(audit_id, report_type, title, filename, file_path, file_size, notes, generated_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                data["audit_id"],
                data.get("report_type", "pdf"),
                data.get("title", "Untitled Report"),
                data["filename"],
                data["file_path"],
                data.get("file_size", 0),
                data.get("notes"),
                data.get("generated_by"),
            ),
        )
        db.commit()
        return cur
    finally:
        db.close()


def list_reports(audit_id=None, limit=50, bu_scope=None):
    """List saved reports, optionally filtered by audit and/or BU scope."""
    db = get_db()
    try:
        q = (
            "SELECT r.*, a.name AS audit_name, "
            "u.full_name AS generated_by_name "
            "FROM grid_reports r "
            "LEFT JOIN grid_audits a ON r.audit_id=a.id "
            "LEFT JOIN users u ON r.generated_by=u.id "
            "WHERE 1=1"
        )
        params = []
        if bu_scope is not None:
            placeholders = ",".join(["%s"] * len(bu_scope))
            q += f" AND (a.business_unit_id IS NULL OR a.business_unit_id IN ({placeholders}))"
            params.extend(bu_scope)
        if audit_id is not None:
            q += " AND r.audit_id=%s"
            params.append(audit_id)
        q += " ORDER BY r.generated_at DESC LIMIT %s"
        params.append(limit)
        return _dicts(db.execute(q, params).fetchall())
    finally:
        db.close()


def get_report(rid):
    """Get a single report record."""
    db = get_db()
    try:
        return _dict(db.execute(
            "SELECT r.*, a.name AS audit_name, "
            "u.full_name AS generated_by_name "
            "FROM grid_reports r "
            "LEFT JOIN grid_audits a ON r.audit_id=a.id "
            "LEFT JOIN users u ON r.generated_by=u.id "
            "WHERE r.id=%s", (rid,)
        ).fetchone())
    finally:
        db.close()


def delete_report(rid):
    """Delete a report record (caller should also remove the physical file)."""
    db = get_db()
    try:
        db.execute("DELETE FROM grid_reports WHERE id=%s", (rid,))
        db.commit()
    finally:
        db.close()


# ═════════════════════════════════════════════════════════════════════════════
# Follow-up audit linking
# ═════════════════════════════════════════════════════════════════════════════

def create_followup_audit(parent_audit_id, data):
    """
    Create a follow-up audit linked to a parent.
    Copies framework, audit_type, and lead from parent if not overridden.
    Returns the new audit ID.
    """
    db = get_db()
    try:
        parent = _dict(db.execute(
            "SELECT * FROM grid_audits WHERE id=%s", (parent_audit_id,)
        ).fetchone())
        if not parent:
            return None

        name = data.get("name") or f"{parent['name']} — Follow-up"
        fw_id = data.get("framework_id") or parent.get("framework_id")
        audit_type = data.get("audit_type") or parent.get("audit_type", "External")
        lead_id = data.get("lead_id") or parent.get("lead_id")

        new_aid = insert_returning_id(db,
            "INSERT INTO grid_audits "
            "(name, framework_id, audit_type, auditor, lead_id, start_date, "
            " end_date, audit_date, scope, objective, criteria, methodology, "
            " parent_audit_id, business_unit_id) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                name, fw_id, audit_type,
                data.get("auditor") or parent.get("auditor"),
                lead_id,
                data.get("start_date"), data.get("end_date"),
                data.get("audit_date"),
                data.get("scope", parent.get("scope", "")),
                data.get("objective", parent.get("objective", "")),
                data.get("criteria", parent.get("criteria", "")),
                data.get("methodology", parent.get("methodology", "")),
                parent_audit_id,
                parent.get("business_unit_id"),
            ),
        )

        # Auto-populate controls from framework (same as create_audit)
        if fw_id:
            gf = db.execute(
                "SELECT name FROM grid_frameworks WHERE id=%s", (fw_id,)
            ).fetchone()
            if gf:
                uf_id = _find_unified_framework(db, gf[0])
                if uf_id:
                    rows = db.execute(
                        "SELECT ref, name, description, priority "
                        "FROM controls WHERE framework_id=%s ORDER BY ref",
                        (uf_id,),
                    ).fetchall()
                    for c in rows:
                        db.execute(
                            "INSERT INTO grid_controls "
                            "(audit_id, framework_id, control_id, name, description, risk_level) "
                            "VALUES (%s,%s,%s,%s,%s,%s)",
                            (new_aid, fw_id, c[0], c[1], c[2], c[3] or "Medium"),
                        )

        from modules.grid.team import seed_lead
        seed_lead(db, new_aid, lead_id)
        db.commit()
        return new_aid
    finally:
        db.close()


def carry_forward_ncs(parent_audit_id, new_audit_id, actor_id=None):
    """
    Copy open/in-progress NCs from parent audit into the follow-up audit.
    Resets CAP status to 'Open' and links via source_nc_id for traceability.
    Returns count of carried-forward NCs.
    """
    db = get_db()
    try:
        # Fetch open NCs from parent (not closed, not in Verification/Closed stage)
        ncs = db.execute(
            "SELECT id, control_id, title, description, severity, assigned_to, "
            "root_cause, corrective_action, preventive_action, due_date, "
            "cap_status, ref_no "
            "FROM grid_non_conformances "
            "WHERE audit_id=%s AND status != 'closed' "
            "AND cap_status NOT IN ('Closed', 'Verification')",
            (parent_audit_id,),
        ).fetchall()

        count = 0
        for nc in ncs:
            # Try to match control by control_id (ref) in the new audit
            new_ctrl_id = None
            if nc["control_id"]:
                old_ctrl = db.execute(
                    "SELECT control_id FROM grid_controls WHERE id=%s",
                    (nc["control_id"],),
                ).fetchone()
                if old_ctrl and old_ctrl[0]:
                    match = db.execute(
                        "SELECT id FROM grid_controls "
                        "WHERE audit_id=%s AND control_id=%s",
                        (new_audit_id, old_ctrl[0]),
                    ).fetchone()
                    if match:
                        new_ctrl_id = match[0]

            new_id = insert_returning_id(db,
                "INSERT INTO grid_non_conformances "
                "(audit_id, control_id, title, description, severity, "
                " assigned_to, root_cause, corrective_action, "
                " preventive_action, due_date, cap_status, source_nc_id, ref_no) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    new_audit_id,
                    new_ctrl_id,
                    nc["title"],
                    nc["description"],
                    nc["severity"],
                    nc["assigned_to"],
                    nc["root_cause"],
                    nc["corrective_action"],
                    nc["preventive_action"],
                    nc["due_date"],
                    "Open",  # Reset CAP status in follow-up
                    nc["id"],  # Link back to source NC
                    _next_nc_ref(db, new_audit_id),
                ),
            )
            _nc_event(db, new_id, actor_id, "carried_forward", to_value="Open",
                      detail=f"from {nc_ref(nc['ref_no']) or 'a finding'} of the earlier audit")
            count += 1

        db.commit()
        return count
    finally:
        db.close()


def get_audit_lineage(audit_id):
    """
    Return the full chain of audits: ancestors up to root, plus children.
    Returns {"ancestors": [...], "current": {...}, "children": [...]}.
    """
    db = get_db()
    try:
        # Walk up ancestors
        ancestors = []
        current = None
        current_id = audit_id
        visited = set()
        while current_id and current_id not in visited:
            visited.add(current_id)
            row = db.execute(
                "SELECT a.id, a.name, a.status, a.audit_date, a.parent_audit_id, "
                "f.name AS framework_name "
                "FROM grid_audits a "
                "LEFT JOIN grid_frameworks f ON a.framework_id=f.id "
                "WHERE a.id=%s",
                (current_id,),
            ).fetchone()
            if not row:
                break
            rec = dict(row)
            if current_id == audit_id:
                current = rec
                current_id = rec.get("parent_audit_id")
                continue
            ancestors.insert(0, rec)
            current_id = rec.get("parent_audit_id")

        # Get direct children
        children = _dicts(db.execute(
            "SELECT a.id, a.name, a.status, a.audit_date, "
            "f.name AS framework_name "
            "FROM grid_audits a "
            "LEFT JOIN grid_frameworks f ON a.framework_id=f.id "
            "WHERE a.parent_audit_id=%s "
            "ORDER BY a.created_at DESC",
            (audit_id,),
        ).fetchall())

        return {
            "ancestors": ancestors,
            "current": current,
            "children": children or [],
        }
    finally:
        db.close()


def get_cross_cycle_comparison(audit_id):
    """
    Compare NC status between this audit and its parent.
    Returns a list of NC pairs: source (parent) NC + current (child) NC state.
    Also lists NCs that are new in this cycle (no source_nc_id).
    """
    db = get_db()
    try:
        audit = db.execute(
            "SELECT parent_audit_id FROM grid_audits WHERE id=%s",
            (audit_id,),
        ).fetchone()
        if not audit or not audit["parent_audit_id"]:
            # No parent — return just this audit's NCs as "new"
            ncs = _dicts(db.execute(
                "SELECT nc.*, u.full_name AS assigned_name, "
                "c.control_id AS ctrl_ref, c.name AS control_name "
                "FROM grid_non_conformances nc "
                "LEFT JOIN users u ON nc.assigned_to=u.id "
                "LEFT JOIN grid_controls c ON nc.control_id=c.id "
                "WHERE nc.audit_id=%s ORDER BY nc.created_at",
                (audit_id,),
            ).fetchall())
            return {
                "parent_audit_id": None,
                "carried_forward": [],
                "new_in_cycle": ncs,
                "resolved_in_parent": [],
            }

        parent_id = audit["parent_audit_id"]

        # NCs in this audit that were carried forward (have source_nc_id)
        carried = _dicts(db.execute(
            "SELECT cur.id, cur.title, cur.severity, cur.status, "
            "cur.cap_status, cur.assigned_to, cur.source_nc_id, "
            "u.full_name AS assigned_name, "
            "c.control_id AS ctrl_ref, c.name AS control_name, "
            "src.status AS source_status, src.cap_status AS source_cap_status, "
            "src.closed_at AS source_closed_at "
            "FROM grid_non_conformances cur "
            "LEFT JOIN users u ON cur.assigned_to=u.id "
            "LEFT JOIN grid_controls c ON cur.control_id=c.id "
            "LEFT JOIN grid_non_conformances src ON cur.source_nc_id=src.id "
            "WHERE cur.audit_id=%s AND cur.source_nc_id IS NOT NULL "
            "ORDER BY cur.created_at",
            (audit_id,),
        ).fetchall())

        # NCs new in this cycle (no source)
        new_ncs = _dicts(db.execute(
            "SELECT nc.*, u.full_name AS assigned_name, "
            "c.control_id AS ctrl_ref, c.name AS control_name "
            "FROM grid_non_conformances nc "
            "LEFT JOIN users u ON nc.assigned_to=u.id "
            "LEFT JOIN grid_controls c ON nc.control_id=c.id "
            "WHERE nc.audit_id=%s AND nc.source_nc_id IS NULL "
            "ORDER BY nc.created_at",
            (audit_id,),
        ).fetchall())

        # NCs from parent that were closed (not carried forward)
        carried_ids = {c["source_nc_id"] for c in carried if c.get("source_nc_id")}
        resolved = _dicts(db.execute(
            "SELECT nc.id, nc.title, nc.severity, nc.status, "
            "nc.cap_status, nc.closed_at, "
            "u.full_name AS assigned_name, "
            "c.control_id AS ctrl_ref, c.name AS control_name "
            "FROM grid_non_conformances nc "
            "LEFT JOIN users u ON nc.assigned_to=u.id "
            "LEFT JOIN grid_controls c ON nc.control_id=c.id "
            "WHERE nc.audit_id=%s AND (nc.status='closed' OR nc.cap_status='Closed') "
            "ORDER BY nc.closed_at DESC",
            (parent_id,),
        ).fetchall())

        return {
            "parent_audit_id": parent_id,
            "carried_forward": carried,
            "new_in_cycle": new_ncs,
            "resolved_in_parent": resolved,
        }
    finally:
        db.close()


# ═════════════════════════════════════════════════════════════════════════════
# Audit sign-off & locking
# ═════════════════════════════════════════════════════════════════════════════

_SIGNOFF_ROLES = ["lead", "reviewer"]


def get_signoffs(audit_id):
    """Return all sign-offs for an audit."""
    db = get_db()
    try:
        rows = db.execute(
            "SELECT s.*, u.full_name AS user_name "
            "FROM grid_audit_signoffs s "
            "LEFT JOIN users u ON s.user_id=u.id "
            "WHERE s.audit_id=%s ORDER BY s.signed_at",
            (audit_id,),
        ).fetchall()
        return _dicts(rows)
    finally:
        db.close()


class SignoffConflict(ValueError):
    """A sign-off the audit rules refuse; the message is safe to show."""


def sign_off_audit(audit_id, user_id, role, comment=None):
    """
    Record a sign-off for the given role.
    role must be 'lead' or 'reviewer'.
    Lead must sign before reviewer can sign.
    Returns the sign-off id, or None if role invalid / prerequisite missing.
    """
    if role not in _SIGNOFF_ROLES:
        return None
    db = get_db()
    try:
        # A locked audit's signatures stand until an Audit Lead revokes one or unlocks it.
        _assert_not_locked(audit_id, db)
        # Nor does one person's signature get replaced by another's: it is revoked first, by an Audit Lead.
        held = db.execute("SELECT user_id FROM grid_audit_signoffs WHERE audit_id=%s AND role=%s",
                          (audit_id, role)).fetchone()
        if held and held["user_id"] != user_id:
            raise SignoffConflict(f"Someone else already signed as {role}. An Audit Lead revokes that signature "
                                  "before anyone else signs.")
        # Reviewer cannot sign until lead has signed
        if role == "reviewer":
            lead = db.execute(
                "SELECT id, user_id FROM grid_audit_signoffs WHERE audit_id=%s AND role='lead'",
                (audit_id,),
            ).fetchone()
            if not lead:
                return None  # Lead hasn't signed yet
        # Four eyes: the lead and the reviewer must be two different people, whichever signs second.
        other = db.execute(
            "SELECT user_id FROM grid_audit_signoffs WHERE audit_id=%s AND role=%s",
            (audit_id, "lead" if role == "reviewer" else "reviewer"),
        ).fetchone()
        if other and other["user_id"] == user_id:
            raise SignoffConflict("The lead and the reviewer must be different people.")

        cur = insert_returning_id(db,
            "INSERT INTO grid_audit_signoffs "
            "(audit_id, role, user_id, comment, signed_at) "
            "VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP) "
            "ON CONFLICT (audit_id, role) DO UPDATE SET "
            "user_id=excluded.user_id, comment=excluded.comment, signed_at=CURRENT_TIMESTAMP",
            (audit_id, role, user_id, comment),
        )
        db.execute(
            "UPDATE grid_audits SET first_signed_at=COALESCE(first_signed_at, "
            "(SELECT CAST(MIN(signed_at) AS TEXT) FROM grid_audit_signoffs WHERE audit_id=%s)) WHERE id=%s",
            (audit_id, audit_id),
        )
        db.commit()
        return cur
    finally:
        db.close()


def revoke_signoff(audit_id, role):
    """Remove a sign-off. Also removes downstream sign-offs (revoking lead removes reviewer)."""
    db = get_db()
    try:
        if role == "lead":
            # Revoking lead also revokes reviewer
            db.execute(
                "DELETE FROM grid_audit_signoffs WHERE audit_id=%s AND role IN ('lead','reviewer')",
                (audit_id,),
            )
        else:
            db.execute(
                "DELETE FROM grid_audit_signoffs WHERE audit_id=%s AND role=%s",
                (audit_id, role),
            )
        # Also unlock if revoking sign-offs
        db.execute(
            "UPDATE grid_audits SET is_locked=0, locked_at=NULL, locked_by=NULL WHERE id=%s",
            (audit_id,),
        )
        db.commit()
    finally:
        db.close()


def lock_audit(audit_id, user_id):
    """
    Lock the audit (requires both lead and reviewer sign-offs).
    Returns True on success, None if prerequisites not met.
    """
    db = get_db()
    try:
        signoffs = db.execute(
            "SELECT role, user_id FROM grid_audit_signoffs WHERE audit_id=%s",
            (audit_id,),
        ).fetchall()
        roles = {r[0]: r[1] for r in signoffs}
        if ("lead" not in roles or "reviewer" not in roles
                or roles["lead"] == roles["reviewer"]):
            return None  # Both must sign before locking

        db.execute(
            "UPDATE grid_audits SET is_locked=1, locked_at=CURRENT_TIMESTAMP, "
            "locked_by=%s, status='Completed' WHERE id=%s",
            (user_id, audit_id),
        )
        db.commit()
        return True
    finally:
        db.close()


def unlock_audit(audit_id):
    """Unlock an audit (admin action). Also clears all sign-offs."""
    db = get_db()
    try:
        db.execute(
            "UPDATE grid_audits SET is_locked=0, locked_at=NULL, locked_by=NULL WHERE id=%s",
            (audit_id,),
        )
        db.execute("DELETE FROM grid_audit_signoffs WHERE audit_id=%s", (audit_id,))
        db.commit()
    finally:
        db.close()


# ═════════════════════════════════════════════════════════════════════════════
# Audit program dashboard data
# ═════════════════════════════════════════════════════════════════════════════

def get_program_dashboard(bu_scope=None, audit_ids=None):
    """Multi-audit posture, findings, and trends within the caller's BU scope (and, for an external auditor, only
    the audits in audit_ids)."""
    db = get_db()
    try:
        scope_sql = "1=1"
        scope_params = []
        if bu_scope is not None:
            if bu_scope:
                placeholders = ",".join(["%s"] * len(bu_scope))
                scope_sql = f"(a.business_unit_id IS NULL OR a.business_unit_id IN ({placeholders}))"
                scope_params = list(bu_scope)
            else:
                scope_sql = "a.business_unit_id IS NULL"
        if audit_ids is not None:
            ids = sorted(int(i) for i in audit_ids)
            scope_sql += f" AND a.id IN ({','.join(['%s'] * len(ids))})" if ids else " AND 1=0"
            scope_params += ids

        audits = _dicts(db.execute(f"""
            SELECT a.id, a.name, a.status, a.audit_date, a.is_locked,
                   a.parent_audit_id,
                   MAX(f.name) AS framework_name, MAX(f.color) AS framework_color,
                   MAX(u.full_name) AS lead_name,
                   COUNT(c.id) AS total_controls,
                   SUM(CASE WHEN c.status='Complete' THEN 1 ELSE 0 END) AS complete_controls,
                   SUM(CASE WHEN c.due_date < {sql_current_date()} AND c.status!='Complete'
                       THEN 1 ELSE 0 END) AS overdue_controls
            FROM grid_audits a
            LEFT JOIN grid_frameworks f ON a.framework_id=f.id
            LEFT JOIN users u ON a.lead_id=u.id
            LEFT JOIN grid_controls c ON c.audit_id=a.id
            WHERE {scope_sql}
            GROUP BY a.id, a.name, a.status, a.audit_date, a.is_locked,
                     a.parent_audit_id, a.created_at
            ORDER BY a.created_at DESC
        """, scope_params).fetchall())

        for audit in audits:
            total = audit.get("total_controls") or 0
            complete = audit.get("complete_controls") or 0
            audit["completion_pct"] = round(complete / total * 100) if total else 0

        total_controls = sum(a.get("total_controls") or 0 for a in audits)
        complete_controls = sum(a.get("complete_controls") or 0 for a in audits)
        overdue_controls = sum(a.get("overdue_controls") or 0 for a in audits)
        overall_pct = round(complete_controls / total_controls * 100) if total_controls else 0

        nc_stats = _dict(db.execute(f"""
            SELECT COUNT(*) AS total_ncs,
                   SUM(CASE WHEN nc.status='closed' OR nc.cap_status='Closed' THEN 1 ELSE 0 END) AS closed_ncs,
                   SUM(CASE WHEN nc.severity IN ('critical','major') AND nc.status!='closed'
                       AND nc.cap_status NOT IN ('Closed','Verification') THEN 1 ELSE 0 END) AS critical_open
            FROM grid_non_conformances nc
            JOIN grid_audits a ON a.id=nc.audit_id
            WHERE {scope_sql}
        """, scope_params).fetchone()) or {}

        trends = _dicts(db.execute(f"""
            SELECT cs.audit_id, a.name AS audit_name, cs.score, cs.created_at
            FROM grid_compliance_scores cs
            JOIN grid_audits a ON cs.audit_id=a.id
            WHERE {scope_sql}
            ORDER BY cs.created_at DESC LIMIT 180
        """, scope_params).fetchall())

        return {
            "total_audits": len(audits),
            "total_controls": total_controls,
            "complete_controls": complete_controls,
            "overdue_controls": overdue_controls,
            "overall_pct": overall_pct,
            "nc_total": nc_stats.get("total_ncs") or 0,
            "nc_closed": nc_stats.get("closed_ncs") or 0,
            "nc_critical_open": nc_stats.get("critical_open") or 0,
            "audits": audits,
            "score_trends": trends,
        }
    finally:
        db.close()


# =============================================================================

# ARIA policy integration
# ═════════════════════════════════════════════════════════════════════════════

def list_aria_policies(framework_name=None, control_ref=None, status="Approved", actor=None):
    """
    Fetch approved ARIA documents available for linking as GRID evidence.
    Optionally filter by framework name and control ref.

    actor=None preserves the old unscoped (platform-wide) behavior for any
    pre-existing internal caller; every HTTP-reachable caller must pass the
    requesting user so results are scoped to their org/BU (PLAN-35 T08,
    section 10.2) -- otherwise this picker offers every organization's
    approved policies for linking as if they were the caller's own.
    """
    db = get_db()
    try:
        q = (
            "SELECT id, doc_id, framework, control_ref, title, doc_type, "
            "version, status, owner, effective_date, created_at "
            "FROM aria_documents WHERE 1=1"
        )
        params = []
        if status:
            q += " AND status=%s"
            params.append(status)
        if framework_name:
            q += " AND framework=%s"
            params.append(framework_name)
        if control_ref:
            q += " AND (',' || control_ref || ',') LIKE %s"
            params.append("%," + control_ref + ",%")
        if actor is not None:
            from modules.aria.policy_access import document_scope_sql
            scope_sql, scope_params = document_scope_sql(actor)
            q += f" AND {scope_sql}"
            params += scope_params
        q += " ORDER BY framework, control_ref, title"
        return _dicts(db.execute(q, params).fetchall())
    finally:
        db.close()


def attach_aria_policy_as_evidence(control_id, aria_doc_id, user_id, actor=None):
    """
    Create a grid_evidence_file record pointing to an ARIA policy document.
    Returns the evidence file id, or None if the ARIA doc doesn't exist.

    The caller's scope applies to both the policy and the target control.
    Every caller, including auto-attach, must provide its actor.
    """
    db = get_db()
    try:
        doc = db.execute(
            "SELECT id, title, doc_id, framework, control_ref, version, "
            "org_id, business_unit_id, policy_workflow_managed, status "
            "FROM aria_documents WHERE id=%s",
            (aria_doc_id,),
        ).fetchone()
        if not doc:
            return None
        if actor is None or doc["status"] != "Approved":
            return None
        from modules.aria.policy_access import document_read_ok
        if not document_read_ok(actor, dict(doc)):
            return None
        control_scope, control_params = entity_scope_sql(("grid", "control"), actor, alias="c")
        if not db.execute(
            "SELECT 1 FROM grid_controls c WHERE c.id=%s AND " + control_scope,
            (control_id, *control_params),
        ).fetchone():
            return None

        # Check for duplicate — don't attach same policy twice to same control
        existing = db.execute(
            "SELECT id FROM grid_evidence_files "
            "WHERE control_id=%s AND original_name=%s AND notes LIKE '%%aria_doc_id=%%'",
            (control_id, doc["title"]),
        ).fetchone()
        if existing:
            return existing[0]  # Already attached

        cur = insert_returning_id(db,
            "INSERT INTO grid_evidence_files "
            "(control_id, filename, original_name, file_path, file_size, "
            " mime_type, uploaded_by, notes, status) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                control_id,
                f"aria-policy-{doc['doc_id']}.ref",
                doc["title"],
                f"aria://documents/{aria_doc_id}",  # Virtual path — ARIA reference
                0,
                "application/x-aria-policy",
                user_id,
                f"ARIA policy document (aria_doc_id={aria_doc_id}, "
                f"framework={doc['framework']}, ref={doc['control_ref']}, "
                f"version={doc['version']})",
                "Approved",  # Pre-approved since ARIA already approved it
            ),
        )
        db.commit()
        return cur
    finally:
        db.close()


def auto_attach_aria_policies_for_document(aria_doc_id, system_user_id=0, actor=None):
    """Called by ARIA after a document is saved.
    Finds every GRID control in an active audit whose framework + control_ref
    matches this document, then attaches it (dedup handled inside
    attach_aria_policy_as_evidence).
    Returns count of new attachments made.
    """
    db = get_db()
    try:
        if actor is None:
            return 0
        doc = db.execute(
            "SELECT id, framework, control_ref, status, org_id, business_unit_id, "
            "policy_workflow_managed FROM aria_documents WHERE id=%s",
            (aria_doc_id,),
        ).fetchone()
        if not doc:
            return 0
        doc = dict(doc)
        from modules.aria.policy_access import document_read_ok
        if doc["status"] != "Approved" or not document_read_ok(actor, doc):
            return 0
        refs = [r.strip() for r in (doc.get("control_ref") or "").split(",") if r.strip()]
        if not refs:
            return 0
        framework = doc.get("framework", "")
    finally:
        db.close()

    attached = 0
    for ref in refs:
        attached += _attach_doc_to_matching_controls(aria_doc_id, framework, ref, system_user_id, actor)
    return attached


def _attach_doc_to_matching_controls(aria_doc_id, framework_name, control_ref, user_id, actor):
    """Attach one ARIA doc to every active-audit GRID control that matches
    the given framework name and control ref string."""
    db = get_db()
    try:
        # Find GRID framework ids whose name matches the ARIA framework string
        # (case-insensitive substring match to handle "ISO 27001" vs "ISO 27001:2022")
        fw_rows = _dicts(db.execute(
            "SELECT id FROM grid_frameworks WHERE LOWER(name) LIKE %s",
            (f"%{framework_name.lower()[:20]}%",),
        ).fetchall())
        fw_ids = [r["id"] for r in fw_rows] or [None]

        # Find all controls in active (non-archived) audits that match ref
        # A control matches if its control_id equals the ref exactly
        placeholders = ",".join(["%s"] * len(fw_ids))
        audit_scope, audit_params = entity_scope_sql(("grid", "audit"), actor, alias="a")
        controls = _dicts(db.execute(
            f"""
            SELECT c.id
            FROM grid_controls c
            JOIN grid_audits a ON a.id = c.audit_id
            WHERE a.status NOT IN ('Archived','Completed')
              AND c.control_id = %s
              AND (c.framework_id IS NULL OR c.framework_id IN ({placeholders}))
              AND {audit_scope}
            """,
            [control_ref] + fw_ids + audit_params,
        ).fetchall())
    finally:
        db.close()

    count = 0
    for ctrl in controls:
        result = attach_aria_policy_as_evidence(ctrl["id"], aria_doc_id, user_id, actor=actor)
        if result:
            count += 1
    return count


def auto_attach_aria_policies_to_audit(audit_id, system_user_id=0, actor=None):
    """Scan every control in an audit and attach any matching approved ARIA
    policies that are not already linked.
    Returns a summary dict: {attached: int, controls_scanned: int, already_linked: int}.
    """
    db = get_db()
    try:
        if actor is None:
            return {"attached": 0, "controls_scanned": 0, "already_linked": 0}
        audit = _dict(db.execute(
            "SELECT id, framework_id FROM grid_audits WHERE id=%s", (audit_id,)
        ).fetchone())
        if not audit:
            return {"attached": 0, "controls_scanned": 0}

        # Get framework name for this audit
        fw_name = None
        if audit.get("framework_id"):
            fw_row = db.execute(
                "SELECT name FROM grid_frameworks WHERE id=%s",
                (audit["framework_id"],),
            ).fetchone()
            if fw_row:
                fw_name = fw_row[0]

        controls = _dicts(db.execute(
            "SELECT id, control_id FROM grid_controls WHERE audit_id=%s", (audit_id,)
        ).fetchall())
    finally:
        db.close()

    attached = 0
    already = 0
    for ctrl in controls:
        ctrl_ref = (ctrl.get("control_id") or "").strip()
        if not ctrl_ref:
            continue
        # Find ARIA docs matching this framework + ref
        policies = list_aria_policies(
            framework_name=fw_name,
            control_ref=ctrl_ref,
            status="Approved",
            actor=actor,
        )
        for pol in policies:
            db2 = get_db()
            try:
                existing = db2.execute(
                    "SELECT id FROM grid_evidence_files "
                    "WHERE control_id=%s AND notes LIKE %s",
                    (ctrl["id"], f"%aria_doc_id={pol['id']}%"),
                ).fetchone()
            finally:
                db2.close()
            if existing:
                already += 1
            else:
                if attach_aria_policy_as_evidence(
                    ctrl["id"], pol["id"], system_user_id, actor=actor
                ) is not None:
                    attached += 1

    return {
        "attached": attached,
        "already_linked": already,
        "controls_scanned": len(controls),
    }


def get_suggested_aria_policies(control_id, actor=None):
    """Return ARIA policies that match this control's framework + control_ref
    but have NOT yet been attached as evidence."""
    db = get_db()
    try:
        if actor is None:
            return []
        control_scope, control_params = entity_scope_sql(("grid", "control"), actor, alias="c")
        ctrl = db.execute(
            "SELECT c.control_id, c.framework_id, a.id AS audit_id "
            "FROM grid_controls c "
            "JOIN grid_audits a ON a.id = c.audit_id "
            "WHERE c.id=%s AND " + control_scope,
            (control_id, *control_params),
        ).fetchone()
        if not ctrl:
            return []
        ctrl = dict(ctrl)

        fw_name = None
        if ctrl.get("framework_id"):
            fw_row = db.execute(
                "SELECT name FROM grid_frameworks WHERE id=%s",
                (ctrl["framework_id"],),
            ).fetchone()
            if fw_row:
                fw_name = fw_row[0]

        ctrl_ref = (ctrl.get("control_id") or "").strip()

        # Already-attached aria doc ids for this control
        # Parse in Python: INSTR is SQLite only, and the id may be followed by other text.
        attached_ids = set()
        for row in db.execute(
            "SELECT notes FROM grid_evidence_files WHERE control_id=%s AND notes LIKE %s",
            (control_id, "%aria_doc_id=%"),
        ).fetchall():
            match = _re.search(r"aria_doc_id=(\d+)", row[0] or "")
            if match:
                attached_ids.add(int(match.group(1)))
    finally:
        db.close()

    candidates = list_aria_policies(
        framework_name=fw_name,
        control_ref=ctrl_ref if ctrl_ref else None,
        status="Approved",
        actor=actor,
    )
    return [p for p in candidates if p["id"] not in attached_ids]


# ── Policy requests ──────────────────────────────────────────────────────

def create_policy_request(data):
    """Create a policy request from GRID to ARIA."""
    db = get_db()
    try:
        cur = insert_returning_id(db,
            "INSERT INTO grid_policy_requests "
            "(audit_id, control_id, framework_name, control_ref, "
            " title, description, requested_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (
                data["audit_id"],
                data.get("control_id"),
                data.get("framework_name", ""),
                data.get("control_ref", ""),
                data.get("title", "Policy needed"),
                data.get("description", ""),
                data["requested_by"],
            ),
        )
        db.commit()
        return cur
    finally:
        db.close()


def list_policy_requests(audit_id=None, status=None, bu_scope=None):
    """List policy requests, optionally by audit, status, and/or BU scope."""
    db = get_db()
    try:
        q = (
            "SELECT pr.*, u.full_name AS requested_by_name, "
            "a.name AS audit_name, c.control_id AS ctrl_ref, c.name AS control_name "
            "FROM grid_policy_requests pr "
            "LEFT JOIN users u ON pr.requested_by=u.id "
            "LEFT JOIN grid_audits a ON pr.audit_id=a.id "
            "LEFT JOIN grid_controls c ON pr.control_id=c.id "
            "WHERE 1=1"
        )
        params = []
        if bu_scope is not None:
            placeholders = ",".join(["%s"] * len(bu_scope))
            q += f" AND (a.business_unit_id IS NULL OR a.business_unit_id IN ({placeholders}))"
            params.extend(bu_scope)
        if audit_id is not None:
            q += " AND pr.audit_id=%s"
            params.append(audit_id)
        if status:
            q += " AND pr.status=%s"
            params.append(status)
        q += " ORDER BY pr.created_at DESC"
        return _dicts(db.execute(q, params).fetchall())
    finally:
        db.close()


def resolve_policy_request(request_id, aria_document_id):
    """Mark a policy request as fulfilled when ARIA publishes the policy."""
    db = get_db()
    try:
        db.execute(
            "UPDATE grid_policy_requests "
            "SET status='fulfilled', aria_document_id=%s, resolved_at=CURRENT_TIMESTAMP "
            "WHERE id=%s",
            (aria_document_id, request_id),
        )
        db.commit()
    finally:
        db.close()


# ═════════════════════════════════════════════════════════════════════════════
# Evidence Vault sync — bridge GRID ↔ central vault
# ═════════════════════════════════════════════════════════════════════════════

import hashlib as _hashlib
import logging as _logging
_vault_log = _logging.getLogger("grid.vault_sync")


def sync_grid_evidence_to_vault(grid_evidence_id, db=None):
    """
    Create or update a central evidence_items record for a GRID evidence file.
    Links it to the GRID control via evidence_links.
    Idempotent: skips if already synced (detected via tag).
    """
    own_db = db is None
    if own_db:
        db = get_db()
    dest = None
    try:
        ef = db.execute(
            "SELECT ef.*, c.audit_id, c.control_id AS ctrl_ref, c.name AS control_name, "
            "a.name AS audit_name, a.business_unit_id AS audit_unit_id, "
            "u.org_id AS uploader_org_id "
            "FROM grid_evidence_files ef "
            "JOIN grid_controls c ON ef.control_id=c.id "
            "JOIN grid_audits a ON c.audit_id=a.id "
            "LEFT JOIN users u ON u.id=COALESCE(ef.uploaded_by,a.lead_id) "
            "WHERE ef.id=%s",
            (grid_evidence_id,),
        ).fetchone()
        if not ef:
            return None
        ef = dict(ef)
        org_id = ef["uploader_org_id"] or get_current_org()
        if not org_id:
            _vault_log.warning("GRID evidence #%d has no organization for Vault scope", grid_evidence_id)
            return None

        # Check if already synced
        tag = f"grid_evidence_id={grid_evidence_id}"
        existing = db.execute(
            "SELECT id, version, status FROM evidence_items "
            "WHERE org_id=%s AND (tags LIKE %s OR tags LIKE %s) "
            "ORDER BY version DESC, id DESC LIMIT 1",
            (org_id, f"%{tag},%", f"%{tag}"),
        ).fetchone()
        if existing and existing["version"] >= (ef["version"] or 1) and existing["status"] != "archived":
            return existing[0]

        # Legacy GRID files stay in place for audit history. The Vault gets a
        # safe, tenant-scoped copy until readers have moved to its version ID.
        import os
        import shutil
        import uuid
        file_path = ef["file_path"] or ""
        source_root = Path(os.getenv("GRID_UPLOAD_DIR", "data/grid_uploads")).resolve()
        source = Path(file_path).resolve() if file_path else None
        if not source or not source.is_relative_to(source_root) or not source.is_file():
            _vault_log.warning("GRID evidence #%d has no safe local file to mirror", grid_evidence_id)
            return None
        dest_root = Path(os.getenv("EVIDENCE_DIR", "data/evidence")).resolve()
        dest_root.mkdir(parents=True, exist_ok=True)
        stored_name = f"grid_{uuid.uuid4().hex}{source.suffix.lower()}"
        dest = dest_root / stored_name
        shutil.copyfile(source, dest)
        h = _hashlib.sha256()
        with open(dest, "rb") as copied:
            for chunk in iter(lambda: copied.read(65536), b""):
                h.update(chunk)
        file_hash = h.hexdigest()

        # Determine category from mime type
        mime = (ef["mime_type"] or "").lower()
        if "aria-policy" in mime:
            category = "policy"
        elif "pdf" in mime:
            category = "report"
        elif "image" in mime:
            category = "screenshot"
        else:
            category = "general"

        # Build descriptive tags
        tags = f"grid,audit,{tag},"
        if ef.get("ctrl_ref"):
            tags += f",{ef['ctrl_ref']}"

        vault_id = insert_returning_id(db,
            "INSERT INTO evidence_items "
            "(title, description, file_path, file_name, file_size, file_hash, "
            " mime_type, category, tags, status, expiry_date, uploaded_by, org_id, business_unit_id, "
            " version, parent_id) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                ef["original_name"] or ef["filename"],
                f"Uploaded to GRID audit '{ef['audit_name']}', "
                f"control {ef.get('ctrl_ref', '')} ({ef.get('control_name', '')})",
                stored_name,
                ef["original_name"] or ef["filename"],
                ef["file_size"] or 0,
                file_hash,
                ef["mime_type"] or "",
                category,
                tags,
                "current",
                ef.get("expires_at"),
                ef.get("uploaded_by"),
                org_id,
                ef.get("audit_unit_id"),
                ef["version"] or 1,
                existing["id"] if existing else None,
            ),
        )

        if existing:
            db.execute("UPDATE evidence_items SET status='superseded' WHERE id=%s", (existing["id"],))

        # Link to the GRID control
        db.execute(
            "INSERT INTO evidence_links "
            "(evidence_id, module, entity_type, entity_id, linked_by) "
            "VALUES (%s,%s,%s,%s,%s)",
            (vault_id, "grid", "control", ef["control_id"], ef.get("uploaded_by")),
        )

        # Also link to the GRID audit
        db.execute(
            "INSERT INTO evidence_links "
            "(evidence_id, module, entity_type, entity_id, linked_by) "
            "VALUES (%s,%s,%s,%s,%s)",
            (vault_id, "grid", "audit", ef["audit_id"], ef.get("uploaded_by")),
        )

        if own_db:
            db.commit()
        _vault_log.info("Synced GRID evidence #%d → vault #%d", grid_evidence_id, vault_id)
        return vault_id
    except Exception as exc:
        if dest is not None:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
        _vault_log.warning("sync_grid_evidence_to_vault failed for #%d: %s",
                           grid_evidence_id, exc)
        return None
    finally:
        if own_db:
            db.close()


def list_vault_evidence(user, category=None, module=None, search=None, limit=100):
    """Browse the central evidence vault within the user's scope, with filters (GRID's vault picker)."""
    scope_sql, scope_params = evidence_scope_sql(user)
    search_sql, search_params = evidence_search_sql(search or "")
    db = get_db()
    try:
        q = (
            "SELECT e.*, u.full_name AS uploaded_by_name, "
            "(SELECT COUNT(*) FROM evidence_links el WHERE el.evidence_id=e.id AND el.deleted_at IS NULL) AS link_count "
            "FROM evidence_items e "
            "LEFT JOIN users u ON e.uploaded_by=u.id "
            f"WHERE {current_library_sql()} AND {scope_sql} AND {search_sql}"
        )
        params = [*scope_params, *search_params]
        if category:
            q += " AND e.category=%s"
            params.append(category)
        if module:
            q += " AND e.id IN (SELECT evidence_id FROM evidence_links WHERE module=%s AND deleted_at IS NULL)"
            params.append(module)
        q += " ORDER BY e.updated_at DESC, e.id DESC LIMIT %s"
        params.append(limit)
        return _dicts(db.execute(q, params).fetchall())
    finally:
        db.close()


def attach_vault_item_to_grid_control(control_id, vault_evidence_id, user_id, user=None):
    """
    Link a central vault evidence item to a GRID control.
    Creates a grid_evidence_files record referencing the vault item,
    and adds an evidence_links entry if not already linked.
    Returns the grid evidence file id.
    """
    db = get_db()
    try:
        from modules.evidence.scope import evidence_scope_sql, current_library_sql
        scope, params = evidence_scope_sql(user) if user else ("1=0", [])
        # Get vault item
        item = db.execute(
            f"SELECT e.* FROM evidence_items e WHERE e.id=%s AND {current_library_sql()} AND {scope}",
            [vault_evidence_id, *params],
        ).fetchone()
        if not item:
            return None

        # Check if already attached to this control. The comma makes the marker exact:
        # "vault_evidence_id=1" is also the start of "vault_evidence_id=12".
        existing = db.execute(
            "SELECT id FROM grid_evidence_files "
            "WHERE control_id=%s AND notes LIKE %s",
            (control_id, f"%vault_evidence_id={vault_evidence_id},%"),
        ).fetchone()

        # Create GRID evidence file pointing to vault item
        grid_eid = existing[0] if existing else insert_returning_id(db,
            "INSERT INTO grid_evidence_files "
            "(control_id, filename, original_name, file_path, file_size, "
            " mime_type, uploaded_by, notes, status) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                control_id,
                item["file_name"] or item["file_path"] or "vault-item",
                item["title"],
                f"vault://{vault_evidence_id}",
                item["file_size"] or 0,
                item["mime_type"] or "",
                user_id,
                f"From Evidence Vault (vault_evidence_id={vault_evidence_id}, "
                f"category={item['category'] or 'general'})",
                "Uploaded",  # GRID review is independent of Vault verification
            ),
        )

        # Ensure a live vault link exists to this control, also for an attachment that already
        # existed: the Vault may have removed the link and the GRID record is still here.
        existing_link = db.execute(
            "SELECT id FROM evidence_links "
            "WHERE evidence_id=%s AND module='grid' AND entity_type='control' AND entity_id=%s "
            "AND deleted_at IS NULL",
            (vault_evidence_id, control_id),
        ).fetchone()
        if not existing_link:
            db.execute(
                "INSERT INTO evidence_links "
                "(evidence_id, module, entity_type, entity_id, linked_by) "
                "VALUES (%s,%s,%s,%s,%s)",
                (vault_evidence_id, "grid", "control", control_id, user_id),
            )

        db.commit()
        if not existing:  # a re-attach adds no evidence, so it must not move the control's status
            _auto_status_control(db, control_id)
        return grid_eid
    finally:
        db.close()
