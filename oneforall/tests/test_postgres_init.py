"""
Real PostgreSQL initialization tests (PLAN-35 T11 acceptance).

Why this file exists: every other test in this suite forces SQLite
(conftest.py sets DATABASE_URL="" so a developer's real DB is never
touched). That is correct for unit tests but structurally blind to a
whole class of bug -- SQLite tolerates schema shapes PostgreSQL rejects.
Exactly one such bug shipped undetected: aria_policy_drafts and
aria_policy_versions have a cyclic foreign-key dependency (drafts carries
three forward FKs to versions; versions references drafts back). SQLite
allows the forward references at CREATE TABLE time; PostgreSQL raises
`UndefinedTable: relation "aria_policy_versions" does not exist` and the
entire init aborts. It was invisible because nothing here ran init_db()
against a real PostgreSQL.

These tests run against a real PostgreSQL only when TEST_DATABASE_URL is
set (e.g. a throwaway container); they skip otherwise, so the default
SQLite suite is unaffected. They are intentionally destructive and require
both a database name beginning with "themisiq_test_" and an explicit
"THEMISIQ_ALLOW_DESTRUCTIVE_PG_TESTS=1" acknowledgement. For example:

    docker run -d --name themisiq-pg-test -e POSTGRES_PASSWORD=pg \
        -e POSTGRES_DB=themisiq_test_policy_schema \
        -p 127.0.0.1:55432:5432 postgres:18
    THEMISIQ_ALLOW_DESTRUCTIVE_PG_TESTS=1 \
        TEST_DATABASE_URL="postgresql://postgres:pg@localhost:55432/themisiq_test_policy_schema" \
        python -m pytest oneforall/tests/test_postgres_init.py -v

The target's public and tenant_* schemas are wiped before each test. The
two-part guard is checked before any connection or DROP is attempted.
"""
import os
from urllib.parse import unquote, urlparse
from uuid import uuid4

import pytest

_PG_URL = os.getenv("TEST_DATABASE_URL", "")
_DESTRUCTIVE_ACK = os.getenv("THEMISIQ_ALLOW_DESTRUCTIVE_PG_TESTS", "")
_TEST_DB_PREFIX = "themisiq_test_"


def _validate_destructive_test_target(url: str, acknowledgement: str) -> str:
    """Return the parsed database name or reject the target without connecting."""
    parsed = urlparse(url)
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise ValueError("TEST_DATABASE_URL must use postgres:// or postgresql://")
    database_name = unquote(parsed.path.lstrip("/"))
    if not database_name or "/" in database_name:
        raise ValueError("TEST_DATABASE_URL must identify exactly one database")
    if not database_name.startswith(_TEST_DB_PREFIX):
        raise ValueError(
            f"destructive PostgreSQL tests require a database named {_TEST_DB_PREFIX}*"
        )
    if acknowledgement != "1":
        raise ValueError(
            "set THEMISIQ_ALLOW_DESTRUCTIVE_PG_TESTS=1 to acknowledge schema deletion"
        )
    return database_name


if _PG_URL:
    try:
        _EXPECTED_DB_NAME = _validate_destructive_test_target(
            _PG_URL, _DESTRUCTIVE_ACK
        )
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from exc
else:
    _EXPECTED_DB_NAME = ""

pytestmark = pytest.mark.skipif(
    not _PG_URL,
    reason="TEST_DATABASE_URL not set to a PostgreSQL DSN; skipping real-PG tests.",
)

psycopg2 = pytest.importorskip("psycopg2")
from psycopg2 import sql  # noqa: E402
import psycopg2.pool  # noqa: E402
import psycopg2.errors  # noqa: E402
import psycopg2.extras  # noqa: E402
import psycopg2.extensions  # noqa: E402

_WORKFLOW_TABLES = (
    "aria_policy_drafts",
    "aria_policy_versions",
    "aria_document_approvals",
    "aria_policy_publication_jobs",
    "aria_document_number_sequence",
    "scheduler_locks",
)
_DEFERRED_FKS = (
    "fk_aria_drafts_base_version",
    "fk_aria_drafts_copied_version",
    "fk_aria_drafts_committed_version",
)
_REQUIRED_POLICY_FKS = (
    ("aria_policy_drafts", "base_version_id", "aria_policy_versions", "id"),
    ("aria_policy_drafts", "copied_from_version_id", "aria_policy_versions", "id"),
    ("aria_policy_drafts", "committed_version_id", "aria_policy_versions", "id"),
    ("aria_documents", "current_policy_version_id", "aria_policy_versions", "id"),
    ("evidence_items", "aria_policy_version_id", "aria_policy_versions", "id"),
    ("grid_evidence_files", "aria_policy_version_id", "aria_policy_versions", "id"),
)


def _raw_conn():
    """A direct psycopg2 connection (autocommit) independent of the app pool,
    used for schema resets and assertions."""
    conn = psycopg2.connect(_PG_URL)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("SELECT current_database()")
        actual_database = cur.fetchone()[0]
    if (
        actual_database != _EXPECTED_DB_NAME
        or not actual_database.startswith(_TEST_DB_PREFIX)
    ):
        conn.close()
        raise RuntimeError(
            "refusing destructive PostgreSQL test against an unexpected database"
        )
    return conn


def _reset_public_schema():
    conn = _raw_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT schema_name FROM information_schema.schemata "
                "WHERE schema_name ~ '^tenant_'"
            )
            for (schema_name,) in cur.fetchall():
                cur.execute(
                    sql.SQL("DROP SCHEMA {} CASCADE").format(
                        sql.Identifier(schema_name)
                    )
                )
            cur.execute("DROP SCHEMA public CASCADE")
            cur.execute("CREATE SCHEMA public")
    finally:
        conn.close()


@pytest.fixture
def pg(monkeypatch):
    """Point the app at the throwaway PostgreSQL with a wiped public schema,
    then restore SQLite mode and drop the pool afterward so this never leaks
    into a later SQLite test running in the same process."""
    import database
    from config import settings

    # database.py binds psycopg2 (and the psycopg2 exception aliases) at import
    # time only when DATABASE_URL is already PostgreSQL. Under pytest, conftest
    # clears DATABASE_URL before that import, so the binding never happened.
    # Inject it now -- exactly what the real VPS process gets for free, since
    # there DATABASE_URL is set before the app starts.
    monkeypatch.setattr(database, "psycopg2", psycopg2, raising=False)
    monkeypatch.setattr(database, "IntegrityError", psycopg2.IntegrityError, raising=False)
    monkeypatch.setattr(database, "OperationalError", psycopg2.OperationalError, raising=False)
    monkeypatch.setattr(database, "LockError",
                        psycopg2.extensions.TransactionRollbackError, raising=False)

    # Close any pool a prior test left open before wiping the schema.
    if getattr(database, "_pg_pool", None) is not None:
        try:
            database._pg_pool.closeall()
        except Exception:
            pass
        database._pg_pool = None

    _reset_public_schema()

    monkeypatch.setenv("DATABASE_URL", _PG_URL)
    monkeypatch.setattr(settings, "DATABASE_URL", _PG_URL)
    # The DSN already carries its password inline; make sure the pool builder
    # does not try to override it from a Docker secret / PGPASSWORD.
    monkeypatch.setattr(database, "_read_pg_password", lambda: "")

    yield database

    # Teardown: drop the pool and clear PG mode so unrelated tests are unaffected.
    if getattr(database, "_pg_pool", None) is not None:
        try:
            database._pg_pool.closeall()
        except Exception:
            pass
        database._pg_pool = None


def _fk_constraints(database):
    conn = database.get_db_bypass_rls()
    try:
        rows = conn.execute(
            "SELECT constraint_name FROM information_schema.table_constraints "
            "WHERE table_name='aria_policy_drafts' AND constraint_type='FOREIGN KEY' "
            "AND constraint_name LIKE 'fk_aria_drafts_%' AND table_schema=current_schema()"
        ).fetchall()
        return sorted(r["constraint_name"] for r in rows)
    finally:
        conn.close()


def _policy_fk_shapes(database, tenant: str = ""):
    conn = database.get_db_bypass_rls()
    try:
        if tenant:
            conn.set_tenant(tenant)
        schema_name = conn.execute(
            "SELECT current_schema() AS schema_name"
        ).fetchone()["schema_name"]
        rows = conn.execute(
            "SELECT tc.table_name, kcu.column_name, "
            "ccu.table_schema AS referenced_schema, "
            "ccu.table_name AS referenced_table, "
            "ccu.column_name AS referenced_column "
            "FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage kcu "
            "ON tc.constraint_catalog=kcu.constraint_catalog "
            "AND tc.constraint_schema=kcu.constraint_schema "
            "AND tc.constraint_name=kcu.constraint_name "
            "AND tc.table_schema=kcu.table_schema "
            "AND tc.table_name=kcu.table_name "
            "JOIN information_schema.constraint_column_usage ccu "
            "ON tc.constraint_catalog=ccu.constraint_catalog "
            "AND tc.constraint_schema=ccu.constraint_schema "
            "AND tc.constraint_name=ccu.constraint_name "
            "WHERE tc.constraint_type='FOREIGN KEY' "
            "AND tc.table_schema=current_schema()"
        ).fetchall()
        return schema_name, {
            (
                row["table_name"],
                row["column_name"],
                row["referenced_schema"],
                row["referenced_table"],
                row["referenced_column"],
            )
            for row in rows
        }
    finally:
        conn.close()


def _assert_required_policy_fks(database, tenant: str = ""):
    schema_name, shapes = _policy_fk_shapes(database, tenant)
    for table, column, ref_table, ref_column in _REQUIRED_POLICY_FKS:
        assert (
            table, column, schema_name, ref_table, ref_column
        ) in shapes, (
            f"missing same-schema FK {table}.{column} -> "
            f"{ref_table}.{ref_column}"
        )


def _tables_present(database, tenant: str = ""):
    conn = database.get_db_bypass_rls()
    try:
        if tenant:
            conn.set_tenant(tenant)
        rows = conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema=current_schema()"
        ).fetchall()
        return {r["table_name"] for r in rows}
    finally:
        conn.close()


def test_fresh_init_builds_the_workflow_schema_on_real_postgres(pg):
    """The exact scenario that failed acceptance: init_db() against a fresh
    PostgreSQL. Before the _break_pg_fk_cycle fix this raised UndefinedTable
    on the first ARIA CREATE and aborted."""
    pg.init_db()  # must not raise

    present = _tables_present(pg)
    for t in _WORKFLOW_TABLES:
        assert t in present, f"{t} was not created"

    assert _fk_constraints(pg) == sorted(_DEFERRED_FKS), (
        "the three deferred drafts->versions FKs must be re-added after both tables exist"
    )
    _assert_required_policy_fks(pg)


def test_grid_first_signoff_backfill_runs_on_real_postgres(pg):
    """PostgreSQL stores signoff time as a timestamp while audit lock time is text."""
    pg.init_db()
    db = pg.get_db_bypass_rls()
    try:
        user_id = db.execute(
            "INSERT INTO users (username, email, full_name, password_hash) "
            "VALUES ('audit-lead', 'audit-lead@example.test', 'Lead', 'x') RETURNING id"
        ).fetchone()[0]
        audit_id = db.execute(
            "INSERT INTO grid_audits (name) VALUES ('Historical signed audit') RETURNING id"
        ).fetchone()[0]
        db.execute(
            "INSERT INTO grid_audit_signoffs (audit_id, role, user_id) VALUES (%s, 'lead', %s)",
            (audit_id, user_id),
        )
        pg._backfill_grid_first_signed_at(db)
        db.commit()
        assert db.execute(
            "SELECT first_signed_at FROM grid_audits WHERE id=%s", (audit_id,)
        ).fetchone()[0]
        revoked_id = db.execute(
            "INSERT INTO grid_audits (name) VALUES ('Previously revoked audit') RETURNING id"
        ).fetchone()[0]
        db.execute(
            "INSERT INTO audit_log (module, action, entity_type, entity_id) "
            "VALUES ('grid', 'revoke_signoff_lead', 'grid_audit_signoffs', %s)",
            (revoked_id,),
        )
        pg._backfill_grid_first_signed_at(db)
        db.commit()
        assert db.execute(
            "SELECT first_signed_at FROM grid_audits WHERE id=%s", (revoked_id,)
        ).fetchone()[0]
    finally:
        db.close()


def test_audit_team_backfill_review_and_external_scope_run_on_real_postgres(pg):
    """The audit team table, its once-per-schema lead backfill, the one-step evidence review and the external auditor's
    team scope behave on PostgreSQL as on SQLite (plans/2026-11-audit-workflow-improvements-plan.md, workstream A)."""
    from modules.governance.entity_scope import entity_scope_sql
    from modules.grid import data_service as ds
    pg.init_db()
    db = pg.get_db_bypass_rls()
    try:
        lead, owner, reviewer, outsider = (db.execute(
            "INSERT INTO users (username, email, full_name, password_hash, is_active) "
            "VALUES (%s, %s, %s, 'x', 1) RETURNING id", (n, f"{n}@example.test", n)).fetchone()[0]
            for n in ("pg-lead", "pg-owner", "pg-reviewer", "pg-external"))
        db.execute("INSERT INTO user_roles (user_id, role_key) VALUES (%s, 'external_auditor')", (outsider,))
        old = db.execute("INSERT INTO grid_audits (name, lead_id) VALUES ('Older audit', %s) RETURNING id",
                         (lead,)).fetchone()[0]
        other = db.execute("INSERT INTO grid_audits (name) VALUES ('Other audit') RETURNING id").fetchone()[0]
        db.execute("DELETE FROM settings WHERE key='grid.audit_team.backfill.v1'")
        pg._backfill_grid_audit_team(db)
        db.commit()
        assert db.execute("SELECT team_role FROM grid_audit_team WHERE audit_id=%s AND user_id=%s",
                          (old, lead)).fetchone()[0] == "lead"
        db.execute("DELETE FROM grid_audit_team WHERE audit_id=%s", (old,))
        pg._backfill_grid_audit_team(db)
        db.commit()
        assert db.execute("SELECT COUNT(*) FROM grid_audit_team WHERE audit_id=%s", (old,)).fetchone()[0] == 0

        control = db.execute("INSERT INTO grid_controls (audit_id, name) VALUES (%s, 'Access') RETURNING id",
                             (old,)).fetchone()[0]
        file_id = db.execute(
            "INSERT INTO grid_evidence_files (control_id, filename, original_name, file_path, uploaded_by) "
            "VALUES (%s, 'f', 'Q3.pdf', 'vault://1', %s) RETURNING id", (control, owner)).fetchone()[0]
        db.execute("INSERT INTO grid_audit_team (audit_id, user_id, team_role, added_at) "
                   "VALUES (%s, %s, 'external', '2026-12-01 10:00:00')", (old, outsider))
        db.commit()
    finally:
        db.close()

    with pytest.raises(ds.ReviewRefused):
        ds.review_evidence(file_id, "Approved", owner)
    ds.review_evidence(file_id, "Rejected", reviewer, "Covers Q2")
    applied, skipped = ds.bulk_approve_evidence([file_id], "Approved", owner)
    assert (applied, skipped) == (0, 1), "the uploader is skipped inside the bulk savepoint"

    db = pg.get_db_bypass_rls()
    try:
        assert db.execute("SELECT status FROM grid_evidence_files WHERE id=%s", (file_id,)).fetchone()[0] == "Rejected"
        assert db.execute("SELECT comments FROM grid_approvals WHERE evidence_id=%s",
                          (file_id,)).fetchone()[0] == "Covers Q2"
        assert db.execute("SELECT COUNT(*) FROM notifications WHERE user_id=%s", (owner,)).fetchone()[0] == 1
        user = {"id": outsider, "roles": ["external_auditor"], "is_super_admin": False, "business_unit_id": None}
        sql, params = entity_scope_sql(("grid", "audit"), user, "a")
        seen = {r[0] for r in db.execute(f"SELECT a.id FROM grid_audits a WHERE {sql}", params).fetchall()}
        assert old in seen and other not in seen
    finally:
        db.close()


def test_findings_tracker_and_control_tracking_run_on_real_postgres(pg):
    """Finding numbers (the once-per-schema back-fill, the per-audit counter and its unique index), history written with
    each change, comments, the control status stamp and the tracking counts behave on PostgreSQL as on SQLite
    (plans/2026-11-audit-workflow-improvements-plan.md, workstreams B and C)."""
    from modules.grid import data_service as ds
    from modules.grid.tracking import audit_tracking
    pg.init_db()
    db = pg.get_db_bypass_rls()
    try:
        lead = db.execute("INSERT INTO users (username, email, full_name, password_hash, is_active) "
                          "VALUES ('pg-track-lead', 'pg-track-lead@example.test', 'Track Lead', 'x', 1) "
                          "RETURNING id").fetchone()[0]
        audit = db.execute("INSERT INTO grid_audits (name, lead_id) VALUES ('Tracked audit', %s) RETURNING id",
                           (lead,)).fetchone()[0]
        for title, when in (("Second", "2026-01-02 09:00:00"), ("First", "2026-01-01 09:00:00")):
            db.execute("INSERT INTO grid_non_conformances (audit_id, title, created_at) VALUES (%s, %s, %s)",
                       (audit, title, when))
        control = db.execute("INSERT INTO grid_controls (audit_id, control_id, name) VALUES (%s, 'A.1', 'Access') "
                             "RETURNING id", (audit,)).fetchone()[0]
        db.execute("DELETE FROM settings WHERE key=%s", (pg._GRID_NC_REF_KEY,))
        pg._backfill_grid_nc_refs(db)
        db.commit()
        refs = [(r[0], r[1]) for r in db.execute("SELECT title, ref_no FROM grid_non_conformances WHERE audit_id=%s "
                                             "ORDER BY ref_no", (audit,)).fetchall()]
        assert refs == [("First", 1), ("Second", 2)]
        with pytest.raises(pg.IntegrityError):
            db.execute("INSERT INTO grid_non_conformances (audit_id, title, ref_no) VALUES (%s, 'Copy', 2)", (audit,))
        db.rollback()
    finally:
        db.close()

    ncid = ds.create_nc({"audit_id": audit, "title": "Third", "severity": "major"}, actor_id=lead)
    assert ds.get_nc(ncid)["ref_no"] == 3
    ds.update_nc(ncid, {"severity": "critical", "description": "Rewritten"}, actor_id=lead)
    ds.add_nc_comment(ncid, lead, "Checked on PostgreSQL")
    assert [(e["action"], e["actor_name"]) for e in ds.list_nc_events(ncid)] == [
        ("raised", "Track Lead"), ("edited", "Track Lead"), ("edited", "Track Lead"), ("commented", "Track Lead")]
    assert [c["content"] for c in ds.list_nc_comments(ncid)] == ["Checked on PostgreSQL"]

    ds.update_control(control, {"status": "In Progress"})
    t = audit_tracking(audit)
    assert t["tiles"]["total"] == 1 and t["waiting"]["unassigned"] == 1
    assert t["controls"][str(control)]["days"] == 0 and t["controls"][str(control)]["at_least"] is False


def test_password_reset_and_demo_notice_status_run_on_real_postgres(pg, monkeypatch):
    """A reset link is issued, used once and voided on PostgreSQL as on SQLite, and the demo request's notice status
    column exists after a fresh start (plans/2026-12-holistic-build-and-assurance-plan.md section 7, E1 and E2)."""
    import re
    from core import email as mail
    from core import password_reset as pr
    from core.auth import create_session, hash_password, verify_password
    sent = []
    monkeypatch.setattr(mail, "send_email",
                        lambda **kw: sent.append(kw) or {"status": mail.STATUS_ACCEPTED, "ok": True, "provider": "x"})
    monkeypatch.setenv("APP_URL", "https://app.example.test")
    pg.init_db()
    db = pg.get_db_bypass_rls()
    try:
        org = db.execute("INSERT INTO organizations (name, slug) VALUES ('Reset org','reset-org') RETURNING id"
                         ).fetchone()[0]
        uid = db.execute("INSERT INTO users (username, email, full_name, password_hash, org_id, is_active) "
                         "VALUES ('pg-reset', 'PG-Reset@example.test', 'Pg Reset', %s, %s, 1) RETURNING id",
                         (hash_password("Old-Passw0rd!"), org)).fetchone()[0]
        db.execute("INSERT INTO demo_requests (name, email, notify_status) VALUES ('x', 'x@example.test', 'failed')")
        db.commit()
    finally:
        db.close()
    create_session(uid, ip="203.0.113.8")

    assert pr.request_reset("pg-reset@example.test") == ["sent:provider_accepted"], "the address matches any case"
    token = re.search(r"#([A-Za-z0-9_-]+)", sent[0]["body_text"]).group(1)
    assert pr.complete_reset(token, "New-Passw0rd!") == uid
    with pytest.raises(pr.ResetRefused):
        pr.complete_reset(token, "Third-Passw0rd!")
    db = pg.get_db_bypass_rls()
    try:
        row = db.execute("SELECT password_hash FROM users WHERE id=%s", (uid,)).fetchone()
        assert verify_password("New-Passw0rd!", row[0])
        assert db.execute("SELECT COUNT(*) FROM sessions WHERE user_id=%s", (uid,)).fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM password_reset_tokens WHERE user_id=%s AND used_at IS NULL",
                          (uid,)).fetchone()[0] == 0
        assert db.execute("SELECT notify_status FROM demo_requests WHERE email='x@example.test'").fetchone()[0] == "failed"
    finally:
        db.close()


def test_template_design_and_logo_library_run_on_real_postgres(pg, tmp_path):
    """The template design columns and the organization logo library exist after a fresh start, and adding, choosing
    and removing a logo behave on PostgreSQL as on SQLite (plans/2026-11-aria-template-build-ledger.md, D10, D11)."""
    import io
    import json
    from PIL import Image
    from modules.aria import policy_template_service as tpl_svc
    from modules.aria.policy_workflow_service import template_profile
    from tests.aria_template_helpers import DESIGN_PROFILE
    pg.init_db()
    db = pg.get_db_bypass_rls()
    try:
        org = db.execute("INSERT INTO organizations (name, slug) VALUES ('Logo org','logo-org') RETURNING id"
                         ).fetchone()[0]
        user = db.execute("INSERT INTO users (username, email, full_name, password_hash, org_id) "
                          "VALUES ('tpl-pg','tpl-pg@example.test','tpl-pg','x',%s) RETURNING id", (org,)).fetchone()[0]
        buf = io.BytesIO()
        Image.new("RGBA", (300, 90), (138, 108, 49, 255)).save(buf, format="PNG")
        logo = tpl_svc.add_logo(db, tmp_path, org, {"id": user}, buf.getvalue(), "Main")
        assert tpl_svc.add_logo(db, tmp_path, org, {"id": user}, buf.getvalue(), "Again")["id"] == logo["id"]
        cols = tpl_svc.design_columns(db, tmp_path, org, {"id": user}, "PG", DESIGN_PROFILE, [], [])
        tid = db.execute(
            "INSERT INTO aria_doc_templates (name, file_path, file_name, org_id, created_by, design_state, "
            "profile_json, profile_sha256, profile_issues_json, extractor_version) "
            "VALUES ('PG design','p.docx','p.docx',%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (org, user, cols["design_state"], cols["profile_json"], cols["profile_sha256"],
             cols["profile_issues_json"], cols["extractor_version"]),
        ).fetchone()[0]
        db.commit()
        row = dict(db.execute("SELECT * FROM aria_doc_templates WHERE id=%s", (tid,)).fetchone())
        assert template_profile(row) == DESIGN_PROFILE
        tpl_svc.choose_logo(db, row, logo["sha256"], True, True)
        db.commit()
        row = dict(db.execute("SELECT * FROM aria_doc_templates WHERE id=%s", (tid,)).fetchone())
        assert template_profile(row)["logo"]["sha256"] == logo["sha256"]
        assert tpl_svc.logo_visible(db, org, logo["sha256"]) and [l["id"] for l in tpl_svc.list_logos(db, org)] == [logo["id"]]
        _, changed = tpl_svc.remove_logo(db, org, logo["id"])
        db.commit()
        row = dict(db.execute("SELECT * FROM aria_doc_templates WHERE id=%s", (tid,)).fetchone())
        assert changed == 1 and "logo" not in json.loads(row["profile_json"]) and tpl_svc.list_logos(db, org) == []
        template_profile(row)  # the stored hash follows the change
    finally:
        db.rollback()
        db.close()


def test_policy_import_document_index_upgrades_in_public_and_tenant_on_real_postgres(pg):
    """Annual imports must not retain the old one-import-per-document index."""
    pg.init_db()
    pg.provision_tenant_schema("policyindex")
    conn = _raw_conn()
    try:
        with conn.cursor() as cur:
            for schema in ("public", "tenant_policyindex"):
                cur.execute(sql.SQL("DROP INDEX IF EXISTS {}.idx_aria_policy_imports_document").format(
                    sql.Identifier(schema)))
                cur.execute(sql.SQL("CREATE UNIQUE INDEX uq_aria_policy_imports_document ON {}.aria_policy_imports(document_id) WHERE document_id IS NOT NULL").format(
                    sql.Identifier(schema)))
    finally:
        conn.close()

    pg.init_db()
    pg.init_db()  # migration remains idempotent

    conn = _raw_conn()
    try:
        with conn.cursor() as cur:
            for schema in ("public", "tenant_policyindex"):
                cur.execute(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE schemaname=%s AND tablename='aria_policy_imports'",
                    (schema,),
                )
                indexes = dict(cur.fetchall())
                assert "uq_aria_policy_imports_document" not in indexes
                assert "CREATE INDEX idx_aria_policy_imports_document" in indexes["idx_aria_policy_imports_document"]
    finally:
        conn.close()


def test_reviewed_policy_import_registers_on_real_postgres(pg, monkeypatch, tmp_path):
    """The policy intake write path must work beyond SQLite's SQL dialect."""
    from tests.test_aria_policy_intake import _actor, _docx, _setup
    from modules.aria import policy_intake

    pg.init_db()
    db = pg.get_db_bypass_rls()
    try:
        _setup(db, monkeypatch, tmp_path)
        author = _actor(db, 101)
        staged = policy_intake.stage_import(db, author, _docx(), "policy.docx")
        detail = policy_intake.detail(db, author, staged["id"])
        registered = policy_intake.register_import(db, author, staged["id"],
                                                   {}, [detail["links"][0]["id"]])
        assert registered["created"] is True
        assert db.execute("SELECT count(*) FROM aria_policy_versions WHERE document_id=%s",
                          (registered["document_id"],)).fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM evidence_items WHERE id=%s",
                          (registered["evidence_id"],)).fetchone()[0] == 1
    finally:
        db.close()


def test_law_monitor_tables_are_created_in_public_and_tenant_on_real_postgres(pg):
    """The source watch must survive PostgreSQL DDL conversion and tenant setup."""
    pg.init_db()
    pg.provision_tenant_schema("lawmonitor")
    tables = (
        "sentinel_law_monitor_config",
        "sentinel_law_source_state",
        "sentinel_law_captures",
    )
    for schema in ("public", "tenant_lawmonitor"):
        for table in tables:
            assert _raw_rows("SELECT to_regclass(%s) IS NOT NULL", (f"{schema}.{table}",))[0][0]
    with pg.tenant_context(7, "lawmonitor", is_super_admin=False):
        db = pg.get_db()
        try:
            db.execute("INSERT INTO sentinel_law_monitor_config (org_id,cadence,retention_days) "
                       "VALUES (7,'monthly',365)")
            db.commit()
        finally:
            db.close()
    assert _raw_rows("SELECT count(*) FROM tenant_lawmonitor.sentinel_law_monitor_config")[0][0] == 1
    assert _raw_rows("SELECT count(*) FROM public.sentinel_law_monitor_config")[0][0] == 0


def test_authority_and_register_import_schema_in_public_and_tenant_on_real_postgres(pg):
    """New capture, candidate and import fields must survive tenant DDL conversion."""
    pg.init_db()
    pg.provision_tenant_schema("authority_registers")
    expected = {
        "sentinel_law_captures": {"parser_version"},
        "regulatory_updates": {"source_capture_id", "source_text_sha256"},
        "ai_use_profiles": {"external_ref", "import_review_state", "source_claims_json"},
        "aims_risks": {"import_batch_id", "source_claims_json"},
        "register_import_batches": {"rows", "warnings", "version", "org_id"},
        "aria_document_register_batches": {"rows", "warnings", "version", "org_id"},
        "aria_document_register_claims": {"document_code", "document_version", "source_json", "state", "version"},
        "regulatory_source_candidates": {"capture_id", "source_text_sha256", "review_state"},
        "aims_risk_applications": {"risk_id", "application_id"},
        "report_runs": {"progress_stage"},
    }
    for schema in ("public", "tenant_authority_registers"):
        for table, columns in expected.items():
            found = {row[0] for row in _raw_rows(
                "SELECT column_name FROM information_schema.columns WHERE table_schema=%s AND table_name=%s",
                (schema, table))}
            assert columns <= found, (schema, table, columns - found)


def test_register_queue_claim_stays_in_its_tenant_on_real_postgres(pg):
    """The scheduled worker must claim a tenant's pending run in that schema only."""
    from modules.launcher import report_job_sweeper

    pg.init_db()
    pg.provision_tenant_schema("register_queue_a")
    pg.provision_tenant_schema("register_queue_b")

    with pg.tenant_context(7, "register_queue_b", is_super_admin=False):
        assert report_job_sweeper._claim() is None

    with pg.tenant_context(7, "register_queue_a", is_super_admin=False):
        db = pg.get_db_background()
        try:
            definition_id = db.execute(
                "INSERT INTO report_definitions (name,report_type) "
                "VALUES ('Queue test','ai_systems_register') RETURNING id"
            ).fetchone()["id"]
            run_id = db.execute(
                "INSERT INTO report_runs (definition_id,status,progress_stage) "
                "VALUES (%s,'pending','queued') RETURNING id", (definition_id,)
            ).fetchone()["id"]
            db.commit()
        finally:
            db.close()
        assert report_job_sweeper._claim() == run_id
        assert report_job_sweeper._claim() is None

    with pg.tenant_context(7, "register_queue_b", is_super_admin=False):
        assert report_job_sweeper._claim() is None

    assert _raw_rows("SELECT status,progress_stage FROM tenant_register_queue_a.report_runs "
                     "WHERE id=%s", (run_id,))[0] == ("running", "reading")
    assert _raw_rows("SELECT count(*) FROM tenant_register_queue_b.report_runs")[0][0] == 0


def test_plan36_exercise_calendar_and_metrics_schema_on_real_postgres(pg):
    """Fresh PostgreSQL must create the new BCM and shared projections in FK order."""
    pg.init_db()
    present = _tables_present(pg)
    for table in (
        "bcm_exercise_readiness", "bcm_exercise_participants",
        "bcm_exercise_events", "bcm_exercise_actions",
        "capability_state_daily",
    ):
        assert table in present
    conn = pg.get_db_bypass_rls()
    try:
        rows = conn.execute(
            "SELECT table_name,column_name FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name IN "
            "('calendar_events','task_board','bcm_exercises','workflow_instances','sla_instances')"
        ).fetchall()
        columns = {(row["table_name"], row["column_name"]) for row in rows}
        assert {("calendar_events", "org_id"),
                ("calendar_events", "business_unit_id"),
                ("task_board", "reminder_key"),
                ("bcm_exercises", "report_hash"),
                ("bcm_exercises", "aar_signed_off_at"),
                ("workflow_instances", "org_id"),
                ("sla_instances", "org_id")} <= columns
    finally:
        conn.close()


def test_plan36_super_admin_target_uses_real_tenant_schema(pg):
    """A target selection must write the target schema and reject a missing schema."""
    from fastapi import HTTPException
    from modules.launcher.routes_workflows import _bind_target_org

    pg.init_db()
    db = pg.get_db_bypass_rls()
    try:
        target_id = pg.insert_returning_id(
            db,
            "INSERT INTO organizations (name,slug) VALUES ('Target schema','targetschema')",
            (),
        )
        missing_id = pg.insert_returning_id(
            db,
            "INSERT INTO organizations (name,slug) VALUES ('Missing schema','missingschema')",
            (),
        )
        db.commit()
    finally:
        db.close()
    pg.provision_tenant_schema("targetschema")

    db = pg.get_db()
    try:
        assert _bind_target_org(db, target_id, {"is_super_admin": True})
        assert db.execute("SELECT current_schema() AS name").fetchone()["name"] == "tenant_targetschema"
        pg.insert_returning_id(
            db,
            "INSERT INTO sla_definitions (name,module,entity_type) "
            "VALUES ('Target-only SLA','bcm','incident')",
            (),
        )
        db.commit()
    finally:
        db.close()

    with pg.tenant_context(target_id, "targetschema", is_super_admin=False):
        db = pg.get_db()
        try:
            assert db.execute(
                "SELECT id FROM sla_definitions WHERE name='Target-only SLA'"
            ).fetchone()
        finally:
            db.close()
    db = pg.get_db()
    try:
        assert not db.execute(
            "SELECT id FROM sla_definitions WHERE name='Target-only SLA'"
        ).fetchone()
        with pytest.raises(HTTPException) as exc:
            _bind_target_org(db, missing_id, {"is_super_admin": True})
        assert exc.value.status_code == 503
    finally:
        db.close()


def test_reinit_is_idempotent(pg):
    """An 'upgrade' over an already-initialized DB: running init_db() again
    must not raise and must not duplicate the deferred FK constraints."""
    pg.init_db()
    pg.init_db()  # second pass, everything already exists

    assert _fk_constraints(pg) == sorted(_DEFERRED_FKS), (
        "re-init must leave exactly the three constraints, not duplicate them"
    )
    _assert_required_policy_fks(pg)


def test_tenant_schema_policy_fks_never_fall_back_to_public(pg):
    pg.init_db()
    pg.provision_tenant_schema("reviewtenant")

    schema_name, _ = _policy_fk_shapes(pg, "reviewtenant")
    assert schema_name == "tenant_reviewtenant"
    _assert_required_policy_fks(pg, "reviewtenant")

    conn = pg.get_db_bypass_rls()
    try:
        conn.set_tenant("reviewtenant")
        ready, missing = pg.aria_policy_workflow_schema_ready(conn)
        assert ready, missing
    finally:
        conn.close()


def test_erm_scan_job_table_exists_in_public_and_tenant_schemas(pg):
    pg.init_db()
    assert "erm_emerging_scan_jobs" in _tables_present(pg)

    pg.provision_tenant_schema("scanqueue")
    assert "erm_emerging_scan_jobs" in _tables_present(pg, "scanqueue")


def test_connected_module_tables_upgrade_existing_tenant_on_real_postgres(pg):
    """Vault crosswalk and legal obligation DDL must reach older tenants."""
    required = {
        "evidence_file_crosswalk", "sentinel_jurisdiction_rule_cards",
        "sentinel_breach_obligations", "sentinel_obligation_history",
    }
    pg.init_db()
    assert required <= _tables_present(pg)
    pg.provision_tenant_schema("connectedpilot")
    assert required <= _tables_present(pg, "connectedpilot")

    conn = pg.get_db_bypass_rls()
    try:
        conn.set_tenant("connectedpilot")
        for table in ("sentinel_obligation_history", "sentinel_breach_obligations",
                      "sentinel_jurisdiction_rule_cards", "evidence_file_crosswalk"):
            conn.execute(f"DROP TABLE {table}")
        conn.commit()
    finally:
        conn.close()

    # A server restart replays additive DDL across existing tenant schemas.
    pg.init_db()
    assert required <= _tables_present(pg, "connectedpilot")
    conn = pg.get_db_bypass_rls()
    try:
        conn.set_tenant("connectedpilot")
        columns = {row["column_name"] for row in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name='grid_evidence_versions'"
        ).fetchall()}
        assert {"status", "approved_by", "approved_at"} <= columns
    finally:
        conn.close()


def test_assignment_proof_link_origin_upgrades_an_existing_tenant_on_real_postgres(pg):
    pg.init_db()
    pg.provision_tenant_schema("prooforigin")
    conn = pg.get_db_bypass_rls()
    try:
        conn.set_tenant("prooforigin")
        conn.execute("ALTER TABLE grid_assignment_proof DROP COLUMN created_link")
        conn.commit()
    finally:
        conn.close()

    pg.init_db()
    conn = pg.get_db_bypass_rls()
    try:
        conn.set_tenant("prooforigin")
        column = conn.execute(
            "SELECT column_default, is_nullable FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name='grid_assignment_proof' "
            "AND column_name='created_link'"
        ).fetchone()
        assert column is not None
        assert column["is_nullable"] == "NO"
        assert column["column_default"] == "0"
    finally:
        conn.close()


def test_reinit_repairs_existing_projection_columns_after_workflow_loss(pg):
    """CASCADE can remove FKs while leaving their source columns in place."""
    pg.init_db()

    conn = pg.get_db_bypass_rls()
    try:
        conn.execute(
            "DROP TABLE IF EXISTS "
            "aria_document_approvals, aria_policy_publication_jobs, "
            "aria_policy_versions, aria_policy_drafts, "
            "aria_document_number_sequence, scheduler_locks CASCADE"
        )
        conn.commit()
    finally:
        conn.close()

    _, shapes = _policy_fk_shapes(pg)
    for table, column, ref_table, ref_column in _REQUIRED_POLICY_FKS[3:]:
        assert not any(
            shape[0] == table and shape[1] == column
            for shape in shapes
        ), f"sanity: {table}.{column} FK should have been removed by CASCADE"

    pg.init_db()
    _assert_required_policy_fks(pg)


def test_upgrade_from_a_pre_workflow_database(pg):
    """Focused pre-workflow shape simulation.

    Preserve legacy document data while removing the workflow tables and all
    five columns introduced for policy authoring. Re-initialization must
    restore the complete shape and every same-schema policy-version FK.
    """
    pg.init_db()

    conn = pg.get_db_bypass_rls()
    try:
        conn.execute(
            "INSERT INTO aria_documents (doc_id, framework, title) "
            "VALUES ('legacy-pg-doc', 'ISO 27001', 'Legacy policy')"
        )
        conn.commit()

        conn.execute(
            "DROP TABLE IF EXISTS "
            "aria_document_approvals, aria_policy_publication_jobs, "
            "aria_policy_versions, aria_policy_drafts, "
            "aria_document_number_sequence, scheduler_locks CASCADE"
        )
        for table, column in (
            ("aria_documents", "current_policy_version_id"),
            ("aria_documents", "policy_workflow_managed"),
            ("aria_doc_templates", "is_active"),
            ("evidence_items", "aria_policy_version_id"),
            ("grid_evidence_files", "aria_policy_version_id"),
        ):
            conn.execute(
                f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column} CASCADE"
            )
        conn.commit()
    finally:
        conn.close()

    present_after_drop = _tables_present(pg)
    assert "aria_policy_drafts" not in present_after_drop  # sanity: really gone

    pg.init_db()  # the upgrade

    present = _tables_present(pg)
    for t in _WORKFLOW_TABLES:
        assert t in present, f"{t} was not recreated on upgrade"
    assert _fk_constraints(pg) == sorted(_DEFERRED_FKS)
    _assert_required_policy_fks(pg)

    conn = pg.get_db_bypass_rls()
    try:
        preserved = conn.execute(
            "SELECT title FROM aria_documents WHERE doc_id='legacy-pg-doc'"
        ).fetchone()
        assert preserved and preserved["title"] == "Legacy policy"
        ready, missing = pg.aria_policy_workflow_schema_ready(conn)
        assert ready, missing
    finally:
        conn.close()


def test_deferred_fk_is_actually_enforced_not_just_present(pg):
    """A constraint that exists but is not enforced would be worthless. Insert
    a draft whose base_version_id points at a nonexistent version and require
    PostgreSQL to reject it -- proving the re-added FK is a real, enforced
    constraint, not a cosmetic row in the catalog."""
    pg.init_db()

    conn = pg.get_db_bypass_rls()
    try:
        conn.execute(
            "INSERT INTO organizations (name, slug) VALUES ('T','t-pg-init')"
        )
        org_id = conn.execute(
            "SELECT id FROM organizations WHERE slug='t-pg-init'"
        ).fetchone()["id"]
        conn.commit()

        with pytest.raises(Exception) as exc_info:
            conn.execute(
                "INSERT INTO aria_policy_drafts (id, org_id, base_version_id) "
                "VALUES ('draft-pg-1', %s, 999999)",
                (org_id,),
            )
            conn.commit()
        # psycopg2 raises ForeignKeyViolation (a subclass of IntegrityError).
        assert "foreign key" in str(exc_info.value).lower() or \
               "violates" in str(exc_info.value).lower()
    finally:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        conn.close()


def test_init_fails_closed_when_required_fk_cannot_be_restored(pg):
    """An orphan must make startup fail, and readiness must report the FK."""
    pg.init_db()

    conn = pg.get_db_bypass_rls()
    try:
        conn.execute(
            "INSERT INTO organizations (name, slug) "
            "VALUES ('Orphan Test','orphan-pg-init')"
        )
        org_id = conn.execute(
            "SELECT id FROM organizations WHERE slug='orphan-pg-init'"
        ).fetchone()["id"]
        conn.execute(
            "ALTER TABLE aria_policy_drafts "
            "DROP CONSTRAINT fk_aria_drafts_base_version"
        )
        conn.execute(
            "INSERT INTO aria_policy_drafts (id, org_id, base_version_id) "
            "VALUES ('draft-orphan-pg', %s, 999999999)",
            (org_id,),
        )
        conn.commit()

        ready, missing = pg.aria_policy_workflow_schema_ready(conn)
        assert not ready
        assert "constraint:fk_aria_drafts_base_version" in missing
    finally:
        conn.close()

    with pytest.raises(
        RuntimeError,
        match="Required ARIA policy workflow foreign keys could not be ensured",
    ):
        pg.init_db()


def _column_exists(database, table: str, column: str) -> bool:
    conn = database.get_db_bypass_rls()
    try:
        row = conn.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name=%s AND column_name=%s",
            (table, column),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


# ── PLAN-36 T09: extend this file with the T03/T04/F14 migrations that only
# ever ran against SQLite locally this whole plan -- init_db()'s ADD COLUMN
# IF NOT EXISTS / RLS-policy paths are PostgreSQL-only code that SQLite
# testing structurally cannot exercise at all (see this file's own opening
# docstring for the precedent: a cyclic-FK bug shipped invisibly the same
# way). ──────────────────────────────────────────────────────────────────

def test_erm_risk_library_gets_org_id_column_on_real_postgres(pg):
    """T03 (findings.md F13): erm_risk_library.org_id must exist so
    modules/erm/data_service.py's _library_can_manage tenant check has a
    real column to read on Postgres, not just SQLite."""
    pg.init_db()
    assert _column_exists(pg, "erm_risk_library", "org_id")
    assert _column_exists(pg, "erm_risk_library", "created_by")


def test_evidence_items_gets_org_id_column_and_rls_policy_on_real_postgres(pg):
    """F14 (findings.md addendum, 2026-09-30): evidence_items had no tenant
    scoping at all. Proves both halves of the fix actually apply on real
    Postgres, not just SQLite: the org_id column (app-level check in
    modules/evidence/routes.py's _scoped_evidence_item) and the RLS policy
    (core/rls.py, defense-in-depth)."""
    pg.init_db()
    assert _column_exists(pg, "evidence_items", "org_id")

    conn = pg.get_db_bypass_rls()
    try:
        policy = conn.execute(
            "SELECT polname FROM pg_policy p "
            "WHERE p.polrelid = 'public.evidence_items'::regclass "
            "AND p.polname = 'tenant_isolation'"
        ).fetchone()
        assert policy is not None, "evidence_items has no tenant_isolation RLS policy"

        forced = conn.execute(
            "SELECT relforcerowsecurity FROM pg_class "
            "WHERE oid = 'public.evidence_items'::regclass"
        ).fetchone()
        assert forced[0] is True, "evidence_items must FORCE row level security"
    finally:
        conn.close()

    # The CI DSN uses postgres, which always bypasses RLS, even when FORCE
    # is set. Exercise the policy with a disposable non-superuser role while
    # retaining the application's set_rls_context() behavior.
    setup = pg.get_db_bypass_rls()
    try:
        setup.execute(
            "INSERT INTO organizations (name, slug, plan, status) VALUES "
            "('PG RLS Org A', 'pg-rls-org-a', 'enterprise', 'active'), "
            "('PG RLS Org B', 'pg-rls-org-b', 'enterprise', 'active')"
        )
        setup.commit()
        org_a = setup.execute(
            "SELECT id FROM organizations WHERE slug='pg-rls-org-a'"
        ).fetchone()[0]
        org_b = setup.execute(
            "SELECT id FROM organizations WHERE slug='pg-rls-org-b'"
        ).fetchone()[0]
        setup.execute(
            "INSERT INTO evidence_items (title, org_id) VALUES (%s, %s)",
            ("Org A RLS Probe", org_a),
        )
        setup.commit()
    finally:
        setup.close()

    role_name = "themisiq_rls_probe_" + uuid4().hex[:12]
    role_created = False
    try:
        role_admin = _raw_conn()
        try:
            with role_admin.cursor() as cur:
                cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOSUPERUSER NOBYPASSRLS")
                            .format(sql.Identifier(role_name)))
                role_created = True
                cur.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}")
                            .format(sql.Identifier(role_name)))
                cur.execute(sql.SQL("GRANT SELECT ON public.evidence_items TO {}")
                            .format(sql.Identifier(role_name)))
        finally:
            role_admin.close()

        def visible_for(org_id):
            raw = _raw_conn()
            try:
                scoped = pg._PgConnWrapper(raw)
                scoped.set_rls_context(org_id)
                scoped.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role_name)))
                attrs = scoped.execute(
                    "SELECT r.rolsuper, r.rolbypassrls, "
                    "row_security_active('public.evidence_items'::regclass) AS rls_active "
                    "FROM pg_roles r WHERE r.rolname=current_user"
                ).fetchone()
                assert attrs is not None
                assert attrs["rolsuper"] is False
                assert attrs["rolbypassrls"] is False
                assert attrs["rls_active"] is True
                return scoped.execute(
                    "SELECT title FROM public.evidence_items "
                    "WHERE title='Org A RLS Probe'"
                ).fetchall()
            finally:
                # This connection was opened outside the app pool solely for
                # the probe; never return a SET ROLE session to that pool.
                raw.close()

        assert visible_for(None) == [], "RLS must fail closed without org context"
        assert visible_for(org_b) == [], (
            "org B's RLS-scoped role could read org A's evidence row"
        )
        assert len(visible_for(org_a)) == 1, (
            "positive control failed: org A's RLS-scoped role could not read its own row"
        )
    finally:
        if role_created:
            role_admin = _raw_conn()
            try:
                with role_admin.cursor() as cur:
                    cur.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role_name)))
                    cur.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role_name)))
            finally:
                role_admin.close()


def test_evidence_vault_search_and_scope_run_on_real_postgres(pg):
    """Evidence Vault Phase 1a (design/evidence-vault/PHASE-1A.md, T8): plain LIKE is case
    sensitive on PostgreSQL but the shared Vault search is not, and the shared scope and
    paged-list SQL must execute here, not only on SQLite."""
    pg.init_db()
    from modules.evidence.scope import current_library_sql, evidence_scope_sql, evidence_search_sql

    conn = pg.get_db_bypass_rls()
    try:
        conn.execute(
            "INSERT INTO organizations (name, slug, plan, status) "
            "VALUES ('PG Vault Org', 'pg-vault-org', 'enterprise', 'active')"
        )
        conn.execute("INSERT INTO business_units (name, code, is_active) VALUES ('PG Vault Unit A', 'PGVA', 1)")
        conn.execute("INSERT INTO business_units (name, code, is_active) VALUES ('PG Vault Unit B', 'PGVB', 1)")
        conn.commit()
        org = conn.execute("SELECT id FROM organizations WHERE slug='pg-vault-org'").fetchone()[0]
        bu_a = conn.execute("SELECT id FROM business_units WHERE code='PGVA'").fetchone()[0]
        bu_b = conn.execute("SELECT id FROM business_units WHERE code='PGVB'").fetchone()[0]
        for title, bu in (("Access Review Q3", None), ("100% complete", None),
                          ("Unit A policy", bu_a), ("Unit B policy", bu_b)):
            conn.execute(
                "INSERT INTO evidence_items (title, org_id, business_unit_id, status) VALUES (%s,%s,%s,'current')",
                (title, org, bu),
            )
        conn.commit()

        plain = conn.execute(
            "SELECT COUNT(*) FROM evidence_items WHERE title LIKE %s", ("%access review%",)
        ).fetchone()[0]
        assert plain == 0, "plain LIKE was expected to be case sensitive on PostgreSQL"

        def titles(user, term=""):
            scope_sql, scope_params = evidence_scope_sql(user)
            search_sql, search_params = evidence_search_sql(term)
            rows = conn.execute(
                "SELECT e.title FROM evidence_items e "
                f"WHERE {current_library_sql()} AND {scope_sql} AND {search_sql} "
                "ORDER BY e.updated_at DESC, e.id DESC LIMIT %s OFFSET %s",
                [*scope_params, *search_params, 25, 0],
            ).fetchall()
            return {r["title"] for r in rows}

        unit_a = {"org_id": org, "business_unit_id": bu_a, "is_super_admin": 0}
        assert titles(unit_a, "ACCESS review") == {"Access Review Q3"}
        assert titles(unit_a, "%") == {"100% complete"}
        assert titles(unit_a) == {"Access Review Q3", "100% complete", "Unit A policy"}
        assert titles({"org_id": None, "business_unit_id": None, "is_super_admin": 0}) == set()
        assert len(titles({"is_super_admin": 1})) == 4
    finally:
        conn.close()


def test_evidence_privacy_link_rule_runs_on_real_postgres(pg):
    """plans/2026-11-vault-current-proof-policy-layout.md, 1a: the module rule's EXISTS subqueries execute on
    PostgreSQL and hide a breach-only file from an employee, not from the DPO. The uploader exception is covered on
    SQLite in tests/test_evidence_privacy_link_rule.py."""
    pg.init_db()
    from modules.evidence.scope import evidence_scope_sql

    conn = pg.get_db_bypass_rls()
    try:
        conn.execute("INSERT INTO organizations (name, slug, plan, status) "
                     "VALUES ('PG Rule Org', 'pg-rule-org', 'enterprise', 'active')")
        conn.commit()
        org = conn.execute("SELECT id FROM organizations WHERE slug='pg-rule-org'").fetchone()[0]
        ids = {}
        for title in ("Breach export", "Audit answer", "Unlinked scan"):
            ids[title] = conn.execute(
                "INSERT INTO evidence_items (title, org_id, status) VALUES (%s,%s,'current') RETURNING id",
                (title, org)).fetchone()[0]
        conn.execute("INSERT INTO evidence_links (evidence_id, module, entity_type, entity_id) "
                     "VALUES (%s,'sentinel','breach',1)", (ids["Breach export"],))
        conn.execute("INSERT INTO evidence_links (evidence_id, module, entity_type, entity_id) "
                     "VALUES (%s,'grid','control',1)", (ids["Audit answer"],))
        conn.commit()

        def titles(user):
            scope_sql, scope_params = evidence_scope_sql(user)
            rows = conn.execute(f"SELECT e.title FROM evidence_items e WHERE {scope_sql}", scope_params).fetchall()
            return {r["title"] for r in rows}

        def person(role, uid=900):
            return {"id": uid, "org_id": org, "business_unit_id": None, "is_super_admin": 0, "roles": [role]}

        assert titles(person("employee")) == {"Audit answer", "Unlinked scan"}
        assert titles(person("dpo")) == {"Breach export", "Audit answer", "Unlinked scan"}
    finally:
        conn.close()


def test_warm_replay_queries_execute_on_real_postgres(pg):
    """T04 (findings.md F05): scripts/warm_replay.py's queries were fixed
    for stale table/column names found on SQLite; this is the same
    every-query-executes proof tests/test_warm_replay.py already does, run
    against a real Postgres schema instead, since %s-placeholder SQL that
    is valid SQLite is not guaranteed valid Postgres."""
    pg.init_db()
    from scripts.warm_replay import _QUERIES

    conn = pg.get_db_bypass_rls()
    try:
        failures = []
        for label, query, params in _QUERIES:
            try:
                conn.execute(query, params).fetchall()
            except Exception as exc:
                failures.append(f"{label}: {exc}")
        assert not failures, "Invalid warm-replay queries on real Postgres:\n" + "\n".join(failures)
    finally:
        conn.close()


def test_global_search_ignores_case_and_treats_wildcards_literally_on_real_postgres(pg, monkeypatch):
    """The topbar search used plain LIKE, which is case sensitive on PostgreSQL but not on SQLite
    (so the suite never saw it) and let the user's own % and _ act as wildcards.
    tests/test_global_search_like.py proves the rows on SQLite with case_sensitive_like on; this runs
    the same route on real PostgreSQL, so every block's SQL executes here and the engine itself
    gives the same answer."""
    pg.init_db()
    import asyncio
    import json
    import types

    import core.middleware as middleware
    import modules.launcher.routes_platform as plat

    conn = pg.get_db_bypass_rls()
    try:
        conn.execute("INSERT INTO frameworks (name) VALUES ('PG Search Framework')")
        framework_id = conn.execute("SELECT id FROM frameworks WHERE name='PG Search Framework'").fetchone()[0]
        for statement, params in (
            ("INSERT INTO controls (framework_id, ref, name) VALUES (%s,%s,%s)",
             (framework_id, "PGS-1", "Annual Quartz Ledger control")),
            ("INSERT INTO aria_documents (doc_id, framework, title) VALUES (%s,%s,%s)",
             ("PGS-DOC-1", "ISO 27001", "Annual Quartz Ledger policy")),
            ("INSERT INTO risk_register (title) VALUES (%s)", ("Annual Quartz Ledger gap",)),
            ("INSERT INTO erm_regulatory_obligations (regulator, regulation_name, obligation) VALUES (%s,%s,%s)",
             ("Regulator", "Data Act", "File the ANNUAL QUARTZ LEDGER each year")),
        ):
            conn.execute(statement, params)
        for name in ("Acme Payroll", "Zq5% Ltd", "Zq50 Ltd", "Zq_b Ltd", "Zqxb Ltd",
                     "Zq! Ltd", "Zq Ltd", "Zq:\\temp Ltd", "Zq:temp Ltd"):
            conn.execute("INSERT INTO sentinel_vendors (name) VALUES (%s)", (name,))
        conn.commit()

        plain = conn.execute(
            "SELECT COUNT(*) FROM sentinel_vendors WHERE name LIKE %s", ("%acme%",)
        ).fetchone()[0]
        assert plain == 0, "plain LIKE was expected to be case sensitive on PostgreSQL"
    finally:
        conn.close()

    async def current_user(request):
        return request.state.user

    monkeypatch.setattr(middleware, "get_current_user", current_user)
    admin = {"id": 1, "username": "pgsearch", "org_id": None, "business_unit_id": None,
             "is_super_admin": 1, "roles": ["super_admin"]}

    def hits(term):
        request = types.SimpleNamespace(
            state=types.SimpleNamespace(user=admin),
            url=types.SimpleNamespace(path="/api/search"),
            query_params={"q": term},
        )
        body = json.loads(asyncio.run(plat.api_global_search(request)).body)
        return {(r["type"], r["title"]) for r in body["results"]}

    for term in ("quartz ledger", "QUARTZ LEDGER", "qUaRtZ lEdGeR"):
        assert hits(term) == {
            ("control", "PGS-1 - Annual Quartz Ledger control"),
            ("document", "Annual Quartz Ledger policy"),
            ("risk", "Annual Quartz Ledger gap"),
            ("obligation", "Data Act"),
        }, term
    assert hits("zq5%") == {("vendor", "Zq5% Ltd")}
    assert hits("zq_b") == {("vendor", "Zq_b Ltd")}
    assert hits("zq!") == {("vendor", "Zq! Ltd")}
    assert hits("zq:\\temp") == {("vendor", "Zq:\\temp Ltd")}


# ── Tenant/RLS session scope must survive a rolled-back transaction ──────────
# get_db() and get_db_bypass_rls() apply the tenant search_path and the RLS
# settings with session-level SET. PostgreSQL undoes a SET together with the
# transaction it was issued in, and _PgConnWrapper.execute() rolls the whole
# transaction back on any error. A call site that catches the error and keeps
# using the same connection must still be in the same tenant and RLS scope.

def _provision_scoped_org(database, slug: str) -> int:
    """init_db(), an organizations row and a provisioned tenant schema.

    The public schema gets a decoy sla_definitions row and the tenant schema
    its own, so a connection that silently falls back to public is visible in
    the data it reads and not only in its settings."""
    database.init_db()
    setup = database.get_db_bypass_rls()
    try:
        org_id = database.insert_returning_id(
            setup,
            "INSERT INTO organizations (name,slug) VALUES (%s,%s)",
            (slug, slug),
        )
        setup.execute(
            "INSERT INTO sla_definitions (name,module,entity_type) "
            "VALUES ('public-decoy','bcm','incident')"
        )
        setup.commit()
    finally:
        setup.close()
    database.provision_tenant_schema(slug)

    with database.tenant_context(org_id, slug, is_super_admin=False):
        scoped = database.get_db()
        try:
            scoped.execute(
                "INSERT INTO sla_definitions (name,module,entity_type) "
                "VALUES ('tenant-row','bcm','incident')"
            )
            scoped.commit()
        finally:
            scoped.close()
    return org_id


def _session_scope(db) -> dict:
    """The connection's live tenant/RLS settings and its backend pid."""
    row = db.execute(
        "SELECT pg_backend_pid() AS pid, "
        "current_setting('search_path') AS search_path, "
        "current_setting('app.current_org_id', true) AS org_id, "
        "current_setting('app.is_super_admin', true) AS is_super, "
        "current_setting('app.bypass_rls', true) AS bypass"
    ).fetchone()
    return {k: row[k] for k in ("pid", "search_path", "org_id", "is_super", "bypass")}


def _sla_names(db) -> list:
    return [r["name"] for r in db.execute(
        "SELECT name FROM sla_definitions ORDER BY name"
    ).fetchall()]


def _swallow_one_failed_statement(db) -> None:
    """A statement PostgreSQL rejects, caught the way the app's
    try/except-and-continue call sites catch it."""
    with pytest.raises(psycopg2.errors.UndefinedTable):
        db.execute("SELECT 1 FROM no_such_table_for_rollback_probe")


def test_get_db_scope_survives_a_caught_failed_statement(pg):
    org_id = _provision_scoped_org(pg, "rollbackscope")
    with pg.tenant_context(org_id, "rollbackscope", is_super_admin=False):
        db = pg.get_db()
        try:
            before = _session_scope(db)
            assert before["search_path"] == "tenant_rollbackscope, public"
            assert before["org_id"] == str(org_id)
            assert (before["is_super"], before["bypass"]) == ("false", "false")
            assert _sla_names(db) == ["tenant-row"]

            _swallow_one_failed_statement(db)

            assert _session_scope(db) == before, (
                "tenant/RLS session settings were reverted by the rollback that "
                "followed a failed statement"
            )
            assert _sla_names(db) == ["tenant-row"], (
                "after the failed statement the connection read the public schema"
            )
        finally:
            db.close()


def test_get_db_scope_survives_an_explicit_rollback(pg):
    org_id = _provision_scoped_org(pg, "rollbackexplicit")
    with pg.tenant_context(org_id, "rollbackexplicit", is_super_admin=False):
        db = pg.get_db()
        try:
            before = _session_scope(db)
            _swallow_one_failed_statement(db)
            db.rollback()  # the `except: db.rollback()` call-site pattern
            assert _session_scope(db) == before
            db.rollback()  # and a rollback with nothing left to roll back
            assert _session_scope(db) == before
            assert _sla_names(db) == ["tenant-row"]
        finally:
            db.close()


def test_bypass_connection_keeps_bypass_after_a_caught_failed_statement(pg):
    pg.init_db()
    db = pg.get_db_bypass_rls()
    try:
        before = _session_scope(db)
        assert before["bypass"] == "true"
        _swallow_one_failed_statement(db)
        assert _session_scope(db) == before, (
            "a bypass connection lost app.bypass_rls after a failed statement"
        )
    finally:
        db.close()


def test_super_admin_target_scope_survives_a_caught_failed_statement(pg):
    """_bind_target_org() re-binds the schema and RLS context after get_db()
    has already returned, so the scope it sets lives in the caller's open
    transaction too."""
    from modules.launcher.routes_workflows import _bind_target_org

    target_id = _provision_scoped_org(pg, "targetscope")
    with pg.tenant_context(None, None, is_super_admin=True):
        db = pg.get_db()
        try:
            assert _bind_target_org(db, target_id, {"is_super_admin": True})
            before = _session_scope(db)
            assert before["search_path"] == "tenant_targetscope, public"
            assert before["org_id"] == str(target_id)
            assert before["is_super"] == "true"
            assert _sla_names(db) == ["tenant-row"]

            _swallow_one_failed_statement(db)

            assert _session_scope(db) == before, (
                "the super-admin target scope was reverted by a failed statement"
            )
            assert _sla_names(db) == ["tenant-row"]
        finally:
            db.close()


def test_closed_connection_returns_to_the_pool_with_clean_scope(pg):
    """Guard for close(): whatever keeps the scope alive during a request must
    not leak it to the next pool user, including after a failed statement."""
    org_id = _provision_scoped_org(pg, "cleanscope")
    with pg.tenant_context(org_id, "cleanscope", is_super_admin=False):
        db = pg.get_db()
        try:
            scoped_pid = _session_scope(db)["pid"]
            _swallow_one_failed_statement(db)
        finally:
            db.close()

    # Nothing is bound now, so get_db() applies nothing: what we read is
    # exactly what close() left behind on the pooled connection.
    again = pg.get_db()
    try:
        after = _session_scope(again)
        assert after["pid"] == scoped_pid, "pool handed back a different backend"
        assert after["search_path"] == "public"
        assert after["org_id"] == ""
        assert (after["is_super"], after["bypass"]) == ("false", "false")
    finally:
        again.close()


def _bare_session_after(pg, monkeypatch, call):
    """Run call(), then open a get_db() with no tenant or org bound.

    Returns (backend pids the pool handed out during call(), that session's
    state). The pids let the caller prove the bare session reused the
    connection under test, since a different one would make the check vacuous.
    """
    pool = pg._get_pg_pool()
    handed_out = []
    real_getconn = pool.getconn

    def spy(*args, **kwargs):
        conn = real_getconn(*args, **kwargs)
        handed_out.append(conn.get_backend_pid())
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(pool, "getconn", spy)
        call()

    db = pg.get_db()
    try:
        row = db.execute(
            "SELECT pg_backend_pid() AS pid, "
            "current_setting('search_path') AS search_path, "
            "current_setting('app.bypass_rls', true) AS bypass_rls, "
            "current_setting('app.current_org_id', true) AS org_id, "
            "current_setting('app.is_super_admin', true) AS is_super"
        ).fetchone()
        return handed_out, dict(row.items())
    finally:
        db.close()


def _assert_pool_connection_is_clean(handed_out, state):
    assert state["pid"] == handed_out[0], (
        "bare get_db() did not reuse the connection under test, "
        "so this check would be vacuous"
    )
    assert state["search_path"] == "public"
    assert state["bypass_rls"] == "false"
    assert state["org_id"] == ""
    assert state["is_super"] == "false"


def test_provision_tenant_schema_returns_a_clean_connection_to_the_pool(pg, monkeypatch):
    """provision_tenant_schema() sets RLS bypass and a tenant search_path, and
    the DDL commits them, so its pooled connection must be reset before putconn().
    The lane's user is a superuser, so assert on the settings, not on RLS rows."""
    pg.init_db()
    handed_out, state = _bare_session_after(
        pg, monkeypatch, lambda: pg.provision_tenant_schema("contamorg")
    )
    _assert_pool_connection_is_clean(handed_out, state)


def test_migrate_all_tenant_schemas_returns_a_clean_connection_to_the_pool(pg, monkeypatch):
    """Same contract for the startup migration. It only commits its SETs when
    there is a tenant schema to walk, so provision one first."""
    pg.init_db()
    pg.provision_tenant_schema("contamorg")
    pg.get_db().close()  # reset whatever provisioning left, so only the migration is measured
    handed_out, state = _bare_session_after(
        pg, monkeypatch, pg._migrate_all_tenant_schemas
    )
    _assert_pool_connection_is_clean(handed_out, state)


# ── Savepoints must survive a failed statement (PLAN_pg_savepoint_wrapper_fix.md) ──
# _PgConnWrapper.execute() rolls the whole transaction back on any error. That
# destroyed every open SAVEPOINT too, so the ROLLBACK TO SAVEPOINT in the two
# call sites that use them (readiness rules, saved-view bulk actions) raised
# InvalidSavepointSpecification and all earlier uncommitted work was lost.

def _insert_org(database, slug: str) -> int:
    setup = database.get_db_bypass_rls()
    try:
        org_id = database.insert_returning_id(
            setup, "INSERT INTO organizations (name,slug) VALUES (%s,%s)", (slug, slug)
        )
        setup.commit()
        return org_id
    finally:
        setup.close()


def _setting(database, key: str):
    check = database.get_db_bypass_rls()
    try:
        row = check.execute("SELECT value FROM settings WHERE key=%s", (key,)).fetchone()
        return row["value"] if row else None
    finally:
        check.close()


def test_a_failed_statement_inside_a_savepoint_keeps_the_work_before_it(pg):
    pg.init_db()
    db = pg.get_db_bypass_rls()
    try:
        db.execute("INSERT INTO settings (key, value) VALUES ('sp_before', 'kept')")
        db.execute("SAVEPOINT probe")
        db.execute("INSERT INTO settings (key, value) VALUES ('sp_inside', 'undone')")
        _swallow_one_failed_statement(db)
        db.execute("ROLLBACK TO SAVEPOINT probe")
        db.execute("RELEASE SAVEPOINT probe")
        db.commit()
    finally:
        db.close()
    assert _setting(pg, "sp_before") == "kept"
    assert _setting(pg, "sp_inside") is None


def test_a_failed_statement_without_a_savepoint_still_rolls_the_transaction_back(pg):
    pg.init_db()
    db = pg.get_db_bypass_rls()
    try:
        db.execute("INSERT INTO settings (key, value) VALUES ('sp_none', 'lost')")
        _swallow_one_failed_statement(db)
        db.execute("SELECT 1")  # usable again without a manual rollback
        db.commit()
    finally:
        db.close()
    assert _setting(pg, "sp_none") is None


def test_an_outer_rollback_to_savepoint_discards_the_inner_one_and_a_bad_one_is_unrecoverable(pg):
    pg.init_db()
    db = pg.get_db_bypass_rls()
    try:
        db.execute("INSERT INTO settings (key, value) VALUES ('sp_nested_base', 'lost')")
        db.execute("SAVEPOINT outer_sp")
        db.execute("SAVEPOINT inner_sp")
        db.execute("ROLLBACK TO SAVEPOINT outer_sp")  # also destroys inner_sp
        with pytest.raises(psycopg2.errors.InvalidSavepointSpecification):
            db.execute("ROLLBACK TO SAVEPOINT inner_sp")
        # A savepoint statement that itself fails cannot be recovered from: the
        # wrapper must have rolled everything back so the connection is usable.
        db.execute("SELECT 1")
        db.commit()
    finally:
        db.close()
    assert _setting(pg, "sp_nested_base") is None


def test_scope_survives_a_failed_statement_inside_a_savepoint(pg):
    org_id = _provision_scoped_org(pg, "spscope")
    with pg.tenant_context(org_id, "spscope", is_super_admin=False):
        db = pg.get_db()
        try:
            before = _session_scope(db)
            db.execute("SAVEPOINT scope_probe")
            _swallow_one_failed_statement(db)
            db.execute("ROLLBACK TO SAVEPOINT scope_probe")
            db.execute("RELEASE SAVEPOINT scope_probe")
            assert _session_scope(db) == before
            assert _sla_names(db) == ["tenant-row"]
        finally:
            db.close()


def test_readiness_run_keeps_earlier_findings_when_a_later_rule_fails(pg, monkeypatch):
    from modules.readiness import data_service as readiness

    pg.init_db()
    org_id = _insert_org(pg, "readinessorg")
    readiness._ensure_rules_imported()

    def good_rule(db, org):
        return [readiness.RawFinding(
            rule_code="good_rule", severity="low", module="platform",
            entity_type="probe", entity_id="1", message="written before the failure")]

    def bad_rule(db, org):
        db.execute("SELECT 1 FROM no_such_table_for_readiness_probe")
        return []

    monkeypatch.setattr(readiness, "_RULES", {"good_rule": good_rule, "bad_rule": bad_rule})
    monkeypatch.setattr(readiness, "_RULE_MODULES", {})
    db = pg.get_db_bypass_rls()
    try:
        counts = readiness.run_rules_for_org(db, org_id)
    finally:
        db.close()

    assert counts["failed_rules"] == ["bad_rule"]
    assert counts["new"] == 1
    check = pg.get_db_bypass_rls()
    try:
        rows = check.execute(
            "SELECT rule_code FROM readiness_findings WHERE org_id=%s", (org_id,)
        ).fetchall()
        assert [r["rule_code"] for r in rows] == ["good_rule"]
    finally:
        check.close()


def test_bulk_action_applies_the_other_ids_when_one_fails(pg):
    from modules.saved_views.data_service import execute_bulk_action

    pg.init_db()
    org_id = _insert_org(pg, "bulkorg")
    setup = pg.get_db_bypass_rls()
    try:
        user_id = pg.insert_returning_id(
            setup,
            "INSERT INTO users (username,email,full_name,password_hash,org_id) VALUES (%s,%s,%s,%s,%s)",
            ("bulkuser", "bulkuser@example.test", "Bulk User", "x", org_id),
        )
        setup.commit()
    finally:
        setup.close()
    actor = {"id": user_id, "username": "bulkuser", "org_id": org_id}

    def authorize(db, who, rid):
        return True, None

    def apply(db, who, rid):
        db.execute("INSERT INTO settings (key, value) VALUES (%s, 'applied')", (f"bulk_probe_{rid}",))
        if rid == 2:
            db.execute("SELECT 1 FROM no_such_table_for_bulk_probe")

    db = pg.get_db_bypass_rls()
    try:
        result = execute_bulk_action(
            db, actor, module="probe", action_name="apply", record_ids=[1, 2, 3],
            authorize_fn=authorize, execute_fn=apply,
        )
    finally:
        db.close()

    assert result["applied"] == [1, 3]
    assert [item["id"] for item in result["skipped"]] == [2]
    assert _setting(pg, "bulk_probe_1") == "applied"
    assert _setting(pg, "bulk_probe_2") is None
    assert _setting(pg, "bulk_probe_3") == "applied"


def test_destructive_target_validator_rejects_unsafe_targets():
    assert _validate_destructive_test_target(
        "postgresql://postgres:pg@localhost/themisiq_test_guard", "1"
    ) == "themisiq_test_guard"

    with pytest.raises(ValueError, match="database named"):
        _validate_destructive_test_target(
            "postgresql://postgres:pg@localhost/themisiq", "1"
        )
    with pytest.raises(ValueError, match="acknowledge"):
        _validate_destructive_test_target(
            "postgresql://postgres:pg@localhost/themisiq_test_guard", ""
        )


def test_fk_cycle_rewriter_is_exact_and_fails_closed_on_drift():
    import database

    ddl = """CREATE TABLE IF NOT EXISTS aria_policy_drafts (
    base_version_id INTEGER REFERENCES aria_policy_versions(id),
    copied_from_version_id INTEGER REFERENCES aria_policy_versions(id),
    committed_version_id INTEGER REFERENCES aria_policy_versions(id)
);"""
    rewritten = database._break_pg_fk_cycle(ddl)
    assert "REFERENCES aria_policy_versions(id)" not in rewritten

    drifted = ddl.replace(
        "copied_from_version_id INTEGER",
        "copied_from_version_id BIGINT",
    )
    with pytest.raises(RuntimeError, match="copied_from_version_id"):
        database._break_pg_fk_cycle(drifted)


# ── Ask ARIA index tenancy on real PostgreSQL ────────────────────────────────
# SQLite cannot model what the ask index depends on here: an unqualified table
# name resolving through search_path to the shared public schema, and the
# ALTER TABLE upgrade of an existing PostgreSQL table. The same scoping rules
# are covered on FTS5 by test_aria_ask_scoping.py.

_PRE_SCOPING_ASK_INDEX_DDL = """CREATE TABLE public.aria_ask_index (
    id           SERIAL PRIMARY KEY,
    content_type TEXT NOT NULL DEFAULT '',
    content_id   TEXT NOT NULL DEFAULT '',
    title        TEXT NOT NULL DEFAULT '',
    section      TEXT NOT NULL DEFAULT '',
    body         TEXT NOT NULL DEFAULT '',
    owner        TEXT NOT NULL DEFAULT '',
    framework    TEXT NOT NULL DEFAULT '',
    control_ref  TEXT NOT NULL DEFAULT '',
    url_path     TEXT NOT NULL DEFAULT '',
    body_tsv     tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
        setweight(to_tsvector('english', coalesce(section, '')), 'B') ||
        setweight(to_tsvector('english', coalesce(body, '')), 'C')
    ) STORED
)"""


def _make_org(database, slug, provision=True):
    """An organizations row, plus its tenant schema unless provision=False
    (such an org lives in the public schema). Returns the org id."""
    db = database.get_db_bypass_rls()
    try:
        org_id = database.insert_returning_id(
            db,
            "INSERT INTO organizations (name, slug, plan, status) "
            "VALUES (%s, %s, 'enterprise', 'active')",
            (slug, slug),
        )
        db.commit()
    finally:
        db.close()
    if provision:
        database.provision_tenant_schema(slug)
    return org_id


def _raw_rows(sql_text, params=None):
    """Rows over a raw autocommit connection: independent of the app pool and
    of any search_path, so every query names its schema."""
    conn = _raw_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql_text, params)
            return cur.fetchall()
    finally:
        conn.close()


def _add_aria_document(database, doc_id, org_id, body, business_unit_id=None, framework="ISO 27001"):
    db = database.get_db()
    try:
        db.execute(
            "INSERT INTO aria_documents (doc_id, framework, title, body, org_id, "
            "business_unit_id, policy_workflow_managed, status, owner) "
            "VALUES (%s, %s, %s, %s, %s, %s, 0, 'Approved', 'owner')",
            (doc_id, framework, f"Title {doc_id}", body, org_id, business_unit_id),
        )
        db.commit()
    finally:
        db.close()


def _ask_with_stub_model(question, user, monkeypatch):
    """ask() with the AI call replaced. Returns everything sent to the model."""
    import asyncio
    import json
    from modules.aria import ask_service

    sent = []

    async def fake_call_ai(system, user_msg, max_tokens=4000, messages=None, *, feature=None):
        sent.append(f"{system}\n{user_msg}\n{json.dumps(messages)}")
        return "Stub answer.", {}

    monkeypatch.setattr(ask_service, "_call_ai", fake_call_ai)
    asyncio.run(ask_service.ask(question, user=user))
    return "\n".join(sent)


def test_ask_index_write_from_a_tenant_stays_in_its_own_schema_on_real_postgres(pg, monkeypatch):
    """A tenant with no aria_ask_index of its own used to resolve the
    unqualified name through search_path to public.aria_ask_index. The
    publication worker's reindex_document then deleted the default org's chunk
    for the same DOC id and wrote the tenant's policy text into the default
    org's index. Ids come from per-schema sequences (both start at DOC-0001),
    so the default org's document post-filter accepted the foreign chunk."""
    from modules.aria import ask_service

    pg.init_db()
    default_org = _make_org(pg, "askdefault", provision=False)
    tenant_org = _make_org(pg, "asktenant")

    def as_default_org():
        # The default org runs against the public schema under slug 'public'.
        return pg.tenant_context(default_org, "public", is_super_admin=False)

    with as_default_org():
        ask_service.init_index()  # public.aria_ask_index exists, as it does once the default org uses Ask
        _add_aria_document(pg, "DOC-0001", default_org, "public handbook quarterly report")
        ask_service.reindex_document("DOC-0001")
    with pg.tenant_context(tenant_org, "asktenant", is_super_admin=False):
        _add_aria_document(pg, "DOC-0001", tenant_org, "TENANTSECRET quarterly revenue forecast")
        ask_service.reindex_document("DOC-0001")  # the publication worker's call

    asker = {"id": 1, "org_id": default_org, "business_unit_id": None, "is_super_admin": False}
    with as_default_org():
        sent = _ask_with_stub_model("quarterly", asker, monkeypatch)
    assert "public handbook" in sent, "the default org must still reach its own document"
    assert "TENANTSECRET" not in sent

    assert _raw_rows("SELECT to_regclass('tenant_asktenant.aria_ask_index') IS NOT NULL")[0][0]
    assert _raw_rows(
        "SELECT count(*) FROM public.aria_ask_index WHERE body LIKE %s", ("%TENANTSECRET%",)
    )[0][0] == 0
    assert _raw_rows(
        "SELECT count(*) FROM tenant_asktenant.aria_ask_index WHERE body LIKE %s", ("%TENANTSECRET%",)
    )[0][0] == 1


def test_pre_scoping_ask_index_is_upgraded_in_place_on_real_postgres(pg):
    from modules.aria import ask_service

    pg.init_db()
    org_id = _make_org(pg, "askupgrade", provision=False)
    db = pg.get_db_bypass_rls()
    try:
        bu_id = pg.insert_returning_id(
            db, "INSERT INTO public.business_units (name, is_active) VALUES ('Finance', 1)", ()
        )
        db.execute(
            "INSERT INTO public.aria_documents (doc_id, framework, title, body, org_id, "
            "business_unit_id, policy_workflow_managed, status, owner) "
            "VALUES ('DOC-0001', 'ISO 27001', 'T', 'b', %s, %s, 0, 'Approved', 'o')",
            (org_id, bu_id),
        )
        db.execute(_PRE_SCOPING_ASK_INDEX_DDL)
        db.execute(
            "INSERT INTO public.aria_ask_index (content_type, content_id, title, body) "
            "VALUES ('document', 'DOC-0001', 'T', 'document chunk')"
        )
        db.execute(
            "INSERT INTO public.aria_ask_index (content_type, content_id, title, body) "
            "VALUES ('risk', 'RISK-0001', 'R', 'risk chunk')"
        )
        db.commit()
    finally:
        db.close()

    with pg.tenant_context(org_id, "public", is_super_admin=False):  # how default-org users run
        ask_service.init_index()
        ask_service.init_index()  # idempotent once upgraded

    rows = _raw_rows(
        "SELECT content_type, content_id, org_id, business_unit_id "
        "FROM public.aria_ask_index ORDER BY id"
    )
    assert rows == [
        ("document", "DOC-0001", org_id, bu_id),  # existing rows kept, document scope backfilled
        ("risk", "RISK-0001", None, None),        # no source owner: stays unscoped until a rebuild
    ]


def test_ask_search_filters_in_sql_before_the_top_k_cut_on_real_postgres(pg):
    from modules.aria import ask_service

    pg.init_db()
    org_x = _make_org(pg, "asksearchx", provision=False)
    org_y = _make_org(pg, "asksearchy", provision=False)
    asker = {"id": 1, "org_id": org_y, "business_unit_id": None, "is_super_admin": False}

    with pg.tenant_context(org_y, "public", is_super_admin=False):  # both orgs share the public schema
        ask_service.init_index()
        db = pg.get_db()
        try:
            other_bu = pg.insert_returning_id(
                db, "INSERT INTO business_units (name, is_active) VALUES ('Elsewhere', 1)", ()
            )
            db.commit()
        finally:
            db.close()

        for i in range(10):
            _add_aria_document(pg, f"DOC-X{i:02d}", org_x, "backup backup backup backup restore backup")
        _add_aria_document(
            pg, "DOC-Y1", org_y,
            "annual training onboarding travel visitors parking catering and once backup procedures",
        )
        _add_aria_document(pg, "DOC-Y2", org_y, "backup procedures for another unit", business_unit_id=other_bu)
        for doc_id in [f"DOC-X{i:02d}" for i in range(10)] + ["DOC-Y1", "DOC-Y2"]:
            ask_service.reindex_document(doc_id)

        # Precondition: unscoped, org X's documents fill the top 8 and org Y's is cut.
        unscoped = _raw_rows(
            "SELECT content_id FROM public.aria_ask_index "
            "WHERE body_tsv @@ to_tsquery('english', 'backup:*') "
            "ORDER BY ts_rank_cd(body_tsv, to_tsquery('english', 'backup:*')) DESC LIMIT 8"
        )
        assert "DOC-Y1" not in {r[0] for r in unscoped}

        # A user with no business unit sees org Y's organization-wide document only:
        # not org X's, and not org Y's document in a unit outside their scope.
        assert [c["content_id"] for c in ask_service.search("backup", user=asker)] == ["DOC-Y1"]
        # The framework-filtered query finds nothing, so the unfiltered fallback runs
        # (second query against the real server); it must stay scoped.
        widened = ask_service.search("backup", framework_filter="SOC 2", user=asker)
        assert [c["content_id"] for c in widened] == ["DOC-Y1"]


def test_rebuild_all_in_a_tenant_stamps_controls_and_risks_with_it_on_real_postgres(pg):
    from modules.aria import ask_service

    pg.init_db()
    org_id = _make_org(pg, "askrebuild")
    with pg.tenant_context(org_id, "askrebuild", is_super_admin=False):
        db = pg.get_db()
        try:
            fw_id = pg.insert_returning_id(
                db, "INSERT INTO frameworks (name) VALUES ('Ask rebuild framework')", ()
            )
            db.execute(
                "INSERT INTO controls (framework_id, ref, name, description, category, owner) "
                "VALUES (%s, 'ASK.1', 'Recovery drills', 'Quarterly drills', 'Resilience', 'owner')",
                (fw_id,),
            )
            db.execute(
                "INSERT INTO aria_risks (risk_id, framework, description, category, owner, "
                "mitigation, status) VALUES ('RISK-0001', 'ISO 27001', 'Ransomware exposure', "
                "'Cyber', 'owner', 'Offline backups', 'Open')"
            )
            db.commit()
        finally:
            db.close()
        assert ask_service.rebuild_all() >= 2

    rows = _raw_rows(
        "SELECT content_type, org_id FROM tenant_askrebuild.aria_ask_index "
        "WHERE control_ref = 'ASK.1' OR content_id = 'RISK-0001' ORDER BY content_type"
    )
    assert rows == [("control", org_id), ("risk", org_id)]


def test_rebuild_ask_index_script_rebuilds_the_chosen_tenant_on_real_postgres(pg, capsys):
    from scripts import rebuild_ask_index

    pg.init_db()
    org_id = _make_org(pg, "askscript")
    with pg.tenant_context(org_id, "askscript", is_super_admin=False):
        db = pg.get_db()
        try:
            db.execute(
                "INSERT INTO aria_risks (risk_id, framework, description, category, owner, "
                "mitigation, status) VALUES ('RISK-0001', 'ISO 27001', 'Ransomware exposure', "
                "'Cyber', 'owner', 'Offline backups', 'Open')"
            )
            db.commit()
        finally:
            db.close()

    assert rebuild_ask_index.main(["--slug", "askscript"]) == 0
    assert capsys.readouterr().out.startswith("askscript: ")
    assert _raw_rows(
        "SELECT org_id FROM tenant_askscript.aria_ask_index WHERE content_id = 'RISK-0001'"
    ) == [(org_id,)]
    assert rebuild_ask_index.main(["--slug", "no-such-org"]) == 2


def test_rebuild_index_from_a_tenant_never_drops_the_shared_public_index_on_real_postgres(pg):
    """DROP TABLE aria_ask_index resolves through search_path, so a tenant with no table of its
    own used to drop the default organization's index from public."""
    from modules.aria import ask_service

    pg.init_db()
    default_org = _make_org(pg, "dropdefault", provision=False)
    tenant_org = _make_org(pg, "droptenant")
    with pg.tenant_context(default_org, "public", is_super_admin=False):
        ask_service.init_index()
    with pg.tenant_context(tenant_org, "droptenant", is_super_admin=False):
        ask_service.rebuild_index()
    assert _raw_rows(
        "SELECT to_regclass('public.aria_ask_index') IS NOT NULL, "
        "to_regclass('tenant_droptenant.aria_ask_index') IS NOT NULL"
    )[0] == (True, True)


def test_deleting_an_org_user_survives_a_table_missing_from_its_cleanup_on_real_postgres(pg, monkeypatch):
    """The user-deletion cleanup skips tables it cannot update. On PostgreSQL a skipped statement rolled
    the whole transaction back, undoing the reassignments made before it, and the final DELETE then hit
    a foreign key (events.created_by). Each optional step now runs in its own savepoint."""
    import asyncio
    import json
    import types

    import modules.launcher.routes_super_admin as super_admin

    pg.init_db()
    org_id = _make_org(pg, "deluser", provision=False)
    conn = pg.get_db_bypass_rls()
    try:
        uid = pg.insert_returning_id(
            conn,
            "INSERT INTO users (username, email, full_name, password_hash, org_id) "
            "VALUES ('doomed', 'doomed@example.test', 'Doomed', 'x', %s)",
            (org_id,),
        )
        event = pg.insert_returning_id(
            conn,
            "INSERT INTO events (event_type, source_module, created_by) VALUES ('test.event', 'platform', %s)",
            (uid,),
        )  # events.created_by has a plain foreign key: the delete is blocked until it is reassigned
        conn.execute("DROP TABLE IF EXISTS grid_share_links CASCADE")  # a schema that predates this table
        conn.commit()
    finally:
        conn.close()

    root = {"id": 0, "username": "root", "org_id": None, "business_unit_id": None, "is_super_admin": 1,
            "roles": ["super_admin"]}

    async def current_user(request):
        return root

    monkeypatch.setattr(super_admin, "get_current_user", current_user)
    request = types.SimpleNamespace(state=types.SimpleNamespace(user=root),
                                    url=types.SimpleNamespace(path="/x"), query_params={})
    response = asyncio.run(super_admin.delete_org_user(request, org_id, uid))

    assert response.status_code == 200 and json.loads(response.body) == {"ok": True}
    assert _raw_rows("SELECT count(*) FROM users WHERE id = %s", (uid,))[0][0] == 0
    assert _raw_rows("SELECT created_by FROM events WHERE id = %s", (event,)) == [(None,)]


def test_scoped_search_and_related_items_run_on_real_postgres(pg, monkeypatch):
    """The scope SQL (business unit lists, the grid audit subquery, the ARIA and Vault rules) must
    parse and give the right rows on PostgreSQL, where the plain SQLite suite cannot show it:
    a unit A user sees unit A and organization wide records, never unit B's, in topbar search and in
    Related Items, and cannot link to a record they cannot open."""
    import asyncio
    import json
    import types

    import core.middleware as middleware
    import modules.launcher.routes_platform as plat

    pg.init_db()
    org_id = _make_org(pg, "scopeorg", provision=False)
    conn = pg.get_db_bypass_rls()
    try:
        unit = {
            tag: pg.insert_returning_id(
                conn, "INSERT INTO business_units (name, is_active) VALUES (%s, 1)", (f"PG Unit {tag}",)
            )
            for tag in ("A", "B")
        }
        user_ids = {
            name: pg.insert_returning_id(
                conn,
                "INSERT INTO users (username, email, full_name, password_hash, org_id, business_unit_id) "
                "VALUES (%s, %s, %s, 'x', %s, %s)",
                (name, f"{name}@example.test", name, org_id, unit["A"]),
            )
            for name in ("scope_dpo", "scope_audit_lead")
        }
        rows = {}
        for tag in ("A", "B"):
            audit = pg.insert_returning_id(
                conn, "INSERT INTO grid_audits (name, business_unit_id) VALUES (%s, %s)", (f"Scope audit {tag}", unit[tag])
            )
            rows["breach", tag] = pg.insert_returning_id(
                conn,
                "INSERT INTO sentinel_breaches (ref_number, title, business_unit_id) VALUES (%s, %s, %s)",
                (f"BR-{tag}", f"Scope probe breach {tag}", unit[tag]),
            )
            rows["nc", tag] = pg.insert_returning_id(
                conn, "INSERT INTO grid_non_conformances (audit_id, title) VALUES (%s, %s)",
                (audit, f"Scope probe nc {tag}"),
            )
            rows["doc", tag] = pg.insert_returning_id(
                conn,
                "INSERT INTO aria_documents (doc_id, framework, title, org_id, business_unit_id, "
                "policy_workflow_managed) VALUES (%s, 'ISO 27001', %s, %s, %s, 0)",
                (f"SCOPE-{tag}", f"Scope probe policy {tag}", org_id, unit[tag]),
            )
            rows["evidence", tag] = pg.insert_returning_id(
                conn,
                "INSERT INTO evidence_items (title, org_id, business_unit_id, status) VALUES (%s, %s, %s, 'current')",
                (f"Scope probe evidence {tag}", org_id, unit[tag]),
            )
        anchor = pg.insert_returning_id(conn, "INSERT INTO erm_enterprise_risks (title) VALUES ('Scope probe anchor risk')", ())
        fresh_breach = pg.insert_returning_id(
            conn,
            "INSERT INTO sentinel_breaches (ref_number, title, business_unit_id) VALUES ('BR-A2', 'Scope probe breach A2', %s)",
            (unit["A"],),
        )
        for kind, module, entity in (("breach", "sentinel", "breach"), ("nc", "grid", "nc"), ("doc", "aria", "document"),
                                     ("evidence", "evidence", "item")):
            for tag in ("A", "B"):
                conn.execute(
                    "INSERT INTO cross_module_links (source_module, source_type, source_id, target_module, "
                    "target_type, target_id) VALUES ('erm', 'risk', %s, %s, %s, %s)",
                    (anchor, module, entity, rows[kind, tag]),
                )
        conn.commit()
    finally:
        conn.close()

    async def current_user(request):
        return request.state.user

    monkeypatch.setattr(middleware, "get_current_user", current_user)

    def persona(name, role):
        return {"id": user_ids[name], "username": name, "org_id": org_id, "business_unit_id": unit["A"],
                "is_super_admin": 0, "roles": [role]}

    dpo, lead = persona("scope_dpo", "dpo"), persona("scope_audit_lead", "audit_lead")

    def request(user, query=None, payload=None):
        req = types.SimpleNamespace(state=types.SimpleNamespace(user=user), url=types.SimpleNamespace(path="/x"),
                                    query_params=query or {})
        if payload is not None:
            async def _json():
                return payload

            req.json = _json
        return req

    def call(coro):
        response = asyncio.run(coro)
        return response.status_code, json.loads(response.body)

    _, body = call(plat.api_global_search(request(dpo, {"q": "Scope probe"})))
    titles = {r["title"] for r in body["results"]}
    assert {"Scope probe breach A", "Scope probe policy A", "Scope probe evidence A"} <= titles
    assert not {t for t in titles if t.endswith(" B")}, titles

    _, related = call(plat.api_links_get(request(dpo), "erm", "risk", anchor))
    assert {r["title"] for r in related} == {
        "Scope probe breach A", "Scope probe policy A", "Scope probe evidence A"}
    _, related = call(plat.api_links_get(request(lead), "erm", "risk", anchor))
    assert {r["title"] for r in related} == {"Scope probe nc A", "Scope probe policy A", "Scope probe evidence A"}

    def link_to(user, breach_id):
        return call(plat.api_links_create(request(user, payload={
            "source_module": "erm", "source_type": "risk", "source_id": anchor,
            "target_module": "sentinel", "target_type": "breach", "target_id": breach_id,
            "relationship": "related"})))

    assert link_to(dpo, rows["breach", "B"]) == link_to(dpo, 987654)  # unreachable looks exactly like missing
    assert link_to(dpo, rows["breach", "B"])[0] == 404
    status, made = link_to(dpo, fresh_breach)
    assert status == 201 and made["ok"]
    assert _raw_rows("SELECT user_id, entity_id FROM audit_log WHERE action = 'link_create'") == [
        (user_ids["scope_dpo"], made["link_id"])]


def test_ask_page_count_reads_the_tenants_own_index_on_real_postgres(pg):
    from modules.aria import ask_service

    pg.init_db()
    default_org = _make_org(pg, "countdefault", provision=False)
    tenant_org = _make_org(pg, "counttenant")
    with pg.tenant_context(default_org, "public", is_super_admin=False):
        ask_service.init_index()
        _add_aria_document(pg, "DOC-0001", default_org, "public handbook quarterly report")
        ask_service.reindex_document("DOC-0001")
        default_user = {"org_id": default_org, "business_unit_id": None, "is_super_admin": False}
        assert ask_service.indexed_count(default_user) == 1
    with pg.tenant_context(tenant_org, "counttenant", is_super_admin=False):
        tenant_user = {"org_id": tenant_org, "business_unit_id": None, "is_super_admin": False}
        assert ask_service.indexed_count(tenant_user) == 0, "its own empty index, not the default org's"
    assert _raw_rows("SELECT to_regclass('tenant_counttenant.aria_ask_index') IS NOT NULL")[0][0]


def test_module_list_searches_ignore_case_on_real_postgres(pg, monkeypatch):
    """PostgreSQL's LIKE is case sensitive; these searches used it (finding H3 of the PG audit)."""
    import asyncio
    import json
    import types

    import modules.bcm.data_service as bcm_ds
    import modules.erm.data_service as erm_ds
    import modules.launcher.routes_admin as admin_routes
    import modules.sentinel.data_service as sentinel_ds
    import core.middleware as middleware

    pg.init_db()
    conn = pg.get_db_bypass_rls()
    try:
        ropa = pg.insert_returning_id(
            conn, "INSERT INTO sentinel_ropa (ref_number, processing_name) VALUES ('R-1', 'Quartz Ledger Payroll')", ())
        pg.insert_returning_id(
            conn, "INSERT INTO sentinel_ropa (ref_number, processing_name) VALUES ('R-2', 'Quartz 50 Ledger')", ())
        statement = pg.insert_returning_id(
            conn,
            "INSERT INTO erm_risk_statements (category, cause, event, consequence, tags) "
            "VALUES ('Cyber', 'c', 'e', 'q', 'Cyber,Ransomware')", ())
        doc = pg.insert_returning_id(conn, "INSERT INTO bcm_documents (title) VALUES ('Plan')", ())
        chunk = pg.insert_returning_id(
            conn,
            "INSERT INTO bcm_document_chunks (document_id, chunk_index, content) VALUES (%s, 0, 'Quartz recovery steps')",
            (doc,))
        log_id = pg.insert_returning_id(
            conn,
            "INSERT INTO audit_log (username, action, module) VALUES ('Alice.Smith', 'Exported Quartz Report', 'platform')",
            ())
        conn.commit()
    finally:
        conn.close()

    assert [r["id"] for r in sentinel_ds.list_ropa(search="QUARTZ 5% ledger")] == []
    assert [r["id"] for r in sentinel_ds.list_ropa(search="quartz ledger")] == [ropa]
    assert [r["id"] for r in erm_ds.list_statements(tags="ransomware")] == [statement]
    assert [r["id"] for r in bcm_ds.search_chunks(["QUARTZ", "Recovery"])] == [chunk]

    root = {"id": 0, "username": "root", "org_id": None, "business_unit_id": None, "is_super_admin": 1,
            "roles": ["super_admin"]}

    async def current_user(request):
        return root

    monkeypatch.setattr(middleware, "get_current_user", current_user)
    for query in ({"action": "quartz report"}, {"user": "alice.smith"}):
        request = types.SimpleNamespace(state=types.SimpleNamespace(user=root), url=types.SimpleNamespace(path="/x"),
                                        query_params=query)
        body = json.loads(asyncio.run(admin_routes.admin_api_logs(request)).body)
        assert [row["id"] for row in body["logs"]] == [log_id], query


def test_vault_rescoring_and_grid_reattach_run_on_real_postgres(pg):
    import modules.evidence.routes as vault
    import modules.governance.effectiveness as eff
    import modules.grid.data_service as grid_ds

    pg.init_db()
    conn = pg.get_db_bypass_rls()
    try:
        control = pg.insert_returning_id(conn, "INSERT INTO canonical_controls (title) VALUES ('PG scored control')", ())
        item = pg.insert_returning_id(conn, "INSERT INTO evidence_items (title, status) VALUES ('PG proof', 'current')", ())
        link = pg.insert_returning_id(
            conn,
            "INSERT INTO evidence_links (evidence_id, module, entity_type, entity_id) "
            "VALUES (%s, 'grid', 'canonical_control', %s)", (item, control))
        audit = pg.insert_returning_id(conn, "INSERT INTO grid_audits (name) VALUES ('PG attach audit')", ())
        grid_control = pg.insert_returning_id(
            conn, "INSERT INTO grid_controls (audit_id, name) VALUES (%s, 'PG attach control')", (audit,))
        eff.recompute_controls_by_ids(conn, [control])
        conn.commit()
        assert eff.get_control_score(conn, control)["score"] == 45
        conn.execute("UPDATE evidence_links SET deleted_at = CURRENT_TIMESTAMP WHERE id = %s", (link,))
        conn.commit()
    finally:
        conn.close()

    vault._rescore_controls([control])  # a fresh connection, after the change committed
    assert _raw_rows("SELECT score FROM control_effectiveness_scores WHERE control_id = %s", (control,)) == [(10,)]

    first = grid_ds.attach_vault_item_to_grid_control(grid_control, item, None, {"is_super_admin": True})
    conn = pg.get_db_bypass_rls()
    try:
        conn.execute(
            "UPDATE evidence_links SET deleted_at = CURRENT_TIMESTAMP WHERE module = 'grid' AND entity_type = 'control'")
        conn.commit()
    finally:
        conn.close()
    assert grid_ds.attach_vault_item_to_grid_control(grid_control, item, None, {"is_super_admin": True}) == first
    assert _raw_rows(
        "SELECT count(*) FILTER (WHERE deleted_at IS NULL), count(*) FROM evidence_links "
        "WHERE module = 'grid' AND entity_type = 'control' AND entity_id = %s", (grid_control,)) == [(1, 2)]


# ── Row level security with a role that is NOT a superuser ───────────────────
# The lane connects as a superuser, and a superuser bypasses RLS, so every other test here can only
# check session settings. These switch the session to an ordinary role (SET ROLE) so the policies in
# core/rls.py really filter rows.

_RLS_PROBE_ROLE = "themisiq_rls_probe"


def test_group_registry_rls_masks_sibling_and_viewer_writes_on_real_postgres(pg):
    pg.init_db()
    parent = _make_org(pg, "group_parent_probe", provision=False)
    child = _make_org(pg, "group_child_probe", provision=False)
    sibling = _make_org(pg, "group_sibling_probe", provision=False)
    setup = pg.get_db_bypass_rls()
    try:
        relation = setup.execute(
            "INSERT INTO public.org_relationships (parent_org_id,child_org_id,purpose) "
            "VALUES (%s,%s,'Group review') RETURNING id", (parent, child)).fetchone()["id"]
        rights_id = setup.execute(
            "INSERT INTO public.group_document_rights "
            "(source_org_id,evidence_id,file_hash,rights_state,basis,reviewed_by) "
            "VALUES (%s,1,'fixture','unknown','fixture',1) RETURNING id", (child,)).fetchone()["id"]
        publication_id = setup.execute(
            "INSERT INTO public.group_document_publications "
            "(relationship_id,source_org_id,viewer_org_id,evidence_id,version,file_hash,title,"
            "category,classification,purpose,rights_id,expires_at,approved_by) "
            "VALUES (%s,%s,%s,1,1,'fixture','fixture','policy','internal','Group review',"
            "%s,'2099-01-01',1) RETURNING id", (relation, child, parent, rights_id)).fetchone()["id"]
        adoption_id = setup.execute(
            "INSERT INTO public.group_policy_adoptions "
            "(publication_id,source_org_id,viewer_org_id,proposed_state,reason,review_due_at,proposed_by) "
            "VALUES (%s,%s,%s,'adopted','fixture review','2099-01-01',1) RETURNING id",
            (publication_id, child, parent)).fetchone()["id"]
        request_id = setup.execute(
            "INSERT INTO public.group_evidence_requests "
            "(relationship_id,requester_org_id,source_org_id,requested_by,requirement_ref,purpose,"
            "needed_by,status,publication_id) "
            "VALUES (%s,%s,%s,1,'Parent control','Need scoped proof','2099-01-01',"
            "'fulfilled',%s) RETURNING id",
            (relation, parent, child, publication_id)).fetchone()["id"]
        setup.execute(
            "INSERT INTO public.group_request_mappings "
            "(request_id,source_org_id,module,entity_type,entity_id,mapped_by) "
            "VALUES (%s,%s,'aria','document',1,1)", (request_id, child))
        setup.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '" + _RLS_PROBE_ROLE + "') THEN "
            "CREATE ROLE " + _RLS_PROBE_ROLE + " NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$")
        setup.execute("GRANT USAGE ON SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.execute("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.commit()
    finally:
        setup.close()
    with pg.tenant_context(parent, "public", is_super_admin=False):
        conn = pg.get_db()
        try:
            _become_restricted(conn)
            verdict_id = conn.execute(
                "INSERT INTO public.group_request_verdicts "
                "(request_id,requester_org_id,publication_id,outcome,reason,reviewed_by) "
                "VALUES (%s,%s,%s,'returned','Different period needed',1) RETURNING id",
                (request_id, parent, publication_id)).fetchone()["id"]
            conn.commit()
        finally:
            _release_role(conn)
    for org, visible_edge, visible_rights in ((parent, True, False), (child, True, True),
                                               (sibling, False, False)):
        with pg.tenant_context(org, "public", is_super_admin=False):
            conn = pg.get_db()
            try:
                _become_restricted(conn)
                assert bool(conn.execute("SELECT id FROM public.org_relationships WHERE id=%s",
                                         (relation,)).fetchone()) is visible_edge
                assert bool(conn.execute("SELECT id FROM public.group_document_rights").fetchone()) is visible_rights
                assert bool(conn.execute("SELECT id FROM public.group_evidence_requests WHERE id=%s",
                                         (request_id,)).fetchone()) is visible_edge
                assert bool(conn.execute("SELECT id FROM public.group_request_verdicts WHERE id=%s",
                                         (verdict_id,)).fetchone()) is visible_edge
                assert bool(conn.execute("SELECT request_id FROM public.group_request_mappings WHERE request_id=%s",
                                         (request_id,)).fetchone()) is (org == child)
                assert bool(conn.execute("SELECT id FROM public.group_policy_adoptions WHERE id=%s",
                                         (adoption_id,)).fetchone()) is (org == parent)
                if org == parent:
                    assert conn.execute("UPDATE public.group_evidence_requests SET status='approved' "
                                        "WHERE id=%s RETURNING id", (request_id,)).fetchone() is None
                    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                        conn.execute("INSERT INTO public.group_document_publications "
                                     "(relationship_id,source_org_id,viewer_org_id,evidence_id,version,file_hash,"
                                     "title,category,classification,purpose,rights_id,expires_at,approved_by) "
                                     "VALUES (%s,%s,%s,1,1,'fixture','hidden','report','internal',"
                                     "'Group review',1,'2099-01-01',1)", (relation, child, parent))
                    conn.rollback()
            finally:
                _release_role(conn)

    setup = pg.get_db_bypass_rls()
    try:
        setup.execute("UPDATE public.group_evidence_requests SET status='clarification' WHERE id=%s", (request_id,))
        setup.commit()
    finally:
        setup.close()
    with pg.tenant_context(parent, "public", is_super_admin=False):
        conn = pg.get_db()
        try:
            _become_restricted(conn)
            revised = conn.execute("UPDATE public.group_evidence_requests SET status='requested', "
                                   "purpose='Clarified period' WHERE id=%s RETURNING id",
                                   (request_id,)).fetchone()
            assert revised["id"] == request_id
            assert conn.execute("SELECT request_id FROM public.group_request_mappings WHERE request_id=%s",
                                (request_id,)).fetchone() is None
            conn.rollback()
        finally:
            _release_role(conn)


def test_group_catalogue_rechecks_exact_source_version_across_tenant_schemas(pg):
    from datetime import datetime, timedelta, timezone
    from modules.evidence import group_documents as group
    from modules.evidence import group_requests as requests
    from modules.evidence import group_cases as cases

    pg.init_db()
    parent_slug, child_slug = "group_parent_catalogue", "group_child_catalogue"
    parent = _make_org(pg, parent_slug)
    child = _make_org(pg, child_slug)
    setup = pg.get_db_bypass_rls()
    try:
        ids = {}
        for org_id, name in ((parent, "platform"), (parent, "viewer"), (parent, "parent_admin"),
                             (child, "ack"), (child, "privacy"), (child, "legal"),
                             (child, "publisher")):
            ids[name] = pg.insert_returning_id(setup,
                "INSERT INTO public.users (org_id,username,email,full_name,password_hash,is_active) "
                "VALUES (%s,%s,%s,%s,'test',1)",
                (org_id, name + "_pg_group", name + "@example.invalid", name))
        setup.commit()
    finally:
        setup.close()
    def actor(name, org, role):
        return {"id": ids[name], "org_id": org, "roles": [role], "is_super_admin": role == "super_admin",
                "business_unit_id": None}
    users = {"platform": actor("platform", parent, "super_admin"),
             "viewer": actor("viewer", parent, "grc_officer"),
             "parent_admin": actor("parent_admin", parent, "org_admin"),
             "ack": actor("ack", child, "org_admin"),
             "privacy": actor("privacy", child, "dpo"),
             "legal": actor("legal", child, "compliance_manager"),
             "publisher": actor("publisher", child, "grc_officer")}
    future = lambda days: (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
    with pg.tenant_context(parent, parent_slug, is_super_admin=True):
        db = pg.get_db()
        try:
            relation = group.propose_relationship(db, users["platform"], parent, child,
                "Group governance", {"data_classes": ["document_metadata"],
                                     "classifications": ["internal"], "audiences": ["grc_officer"],
                                     "fields": ["title", "category", "version", "source_name",
                                                "classification", "expires_at"],
                                     "jurisdictions": ["Zimbabwe"],
                                     "legal_basis": "Synthetic pilot agreement",
                                     "agreement_ref": "TEST-ONLY-001"}, future(60))
            db.commit()
        finally:
            db.close()
    with pg.tenant_context(child, child_slug, is_super_admin=False):
        db = pg.get_db()
        try:
            item = pg.insert_returning_id(db,
                "INSERT INTO evidence_items (org_id,title,category,status,version,file_hash) "
                "VALUES (%s,'Child reviewed report','report','current',1,'child-hash')", (child,))
            for who, kind in (("ack", "ack"), ("privacy", "privacy"), ("legal", "legal")):
                group.record_relationship_decision(db, users[who], relation, kind)
            group.reviewed_rights(db, users["privacy"], item, "owned", True, False, "Owned")
            publication = group.publish(db, users["publisher"], relation, item,
                                        "internal", "Group governance", future(30))
            db.commit()
        finally:
            db.close()
    with pg.tenant_context(parent, parent_slug, is_super_admin=False):
        db = pg.get_db()
        try:
            group.grant_view(db, users["parent_admin"], relation, users["viewer"]["id"],
                             "document.view", future(30), future(7))
            queue = group.grant_review_queue(db, users["parent_admin"])
            assert len(queue["items"]) == 1
            assert queue["items"][0]["recipient_name"] == "viewer"
            assert queue["items"][0]["source_name"] == child_slug
            request_id = requests.create_request(db, users["viewer"], relation,
                "Parent requirement 1", "Need current proof", future(10))
            case_id = cases.create_case(db, users["viewer"], "PG-CASE-1", "Group review",
                                        "Parent position pending reviewed proof")
            cases.link_request(db, users["viewer"], case_id, request_id)
            db.commit()
            assert [r["title"] for r in group.catalogue(db, users["viewer"])] == ["Child reviewed report"]
            assert group.source_companies(db, users["viewer"]) == [{"id": child, "name": child_slug}]
            assert [r["id"] for r in group.catalogue_cursor(db, users["viewer"], source_org_id=child)["items"]] == [publication]
            assert group.released_item(db, users["viewer"], publication)[1]["id"] == item
            assert [r["id"] for r in requests.list_requests(db, users["viewer"])["items"]] == [request_id]
            assert cases.case_detail(db, users["viewer"], case_id)["requests"][0]["id"] == request_id
            from modules.launcher.my_work_service import _group_proof_requests
            assert _group_proof_requests(db, users["viewer"])[0]["entity_id"] == request_id
            assert _group_proof_requests(db, users["parent_admin"]) == []  # user administration, not proof review
        finally:
            db.close()
    # The lane's own user is a superuser, which bypasses row level security: the raw table counts below are only
    # meaningful as an ordinary role, so give the probe role the rights it needs on the public tables.
    grant = pg.get_db_bypass_rls()
    try:
        grant.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '" + _RLS_PROBE_ROLE + "') THEN "
            "CREATE ROLE " + _RLS_PROBE_ROLE + " NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$")
        grant.execute("GRANT USAGE ON SCHEMA public TO " + _RLS_PROBE_ROLE)
        grant.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        grant.commit()
    finally:
        grant.close()
    with pg.tenant_context(child, child_slug, is_super_admin=False):
        db = pg.get_db()
        try:
            assert [r["id"] for r in requests.list_requests(db, users["legal"])["items"]] == [request_id]
            db.execute("SET ROLE " + _RLS_PROBE_ROLE)
            db.commit()
            try:
                assert db.execute("SELECT COUNT(*) FROM public.group_cases").fetchone()[0] == 0
                assert db.execute("SELECT COUNT(*) FROM public.group_case_requests").fetchone()[0] == 0
                assert db.execute("SELECT COUNT(*) FROM public.group_case_events").fetchone()[0] == 0
            finally:
                db.execute("RESET ROLE")
                db.commit()
            assert cases.list_cases(db, users["legal"])["items"] == []
            assert group.grant_review_queue(db, users["ack"])["items"] == []
            assert db.execute("SELECT action FROM public.group_access_events "
                              "WHERE action='request_created' AND detail=%s",
                              (str(request_id),)).fetchone()
            db.execute("UPDATE evidence_items SET status='superseded' WHERE id=%s", (item,))
            db.commit()
        finally:
            db.close()
    with pg.tenant_context(parent, parent_slug, is_super_admin=False):
        db = pg.get_db()
        try:
            assert group.catalogue(db, users["viewer"]) == []
            assert group.catalogue_cursor(db, users["viewer"], source_org_id=child)["items"] == []
            with pytest.raises(Exception) as blocked:
                group.released_item(db, users["viewer"], publication)
            assert getattr(blocked.value, "status_code", None) == 404
        finally:
            db.close()


def _rls_probe_world(pg):
    """Two organizations with one evidence item each, plus the restricted role. Returns the org ids."""
    pg.init_db()  # installs the policies
    org_a = _make_org(pg, "rlsorga", provision=False)
    org_b = _make_org(pg, "rlsorgb", provision=False)
    admin = pg.get_db_bypass_rls()
    try:
        for org_id, label in ((org_a, "A"), (org_b, "B")):
            admin.execute(
                "INSERT INTO evidence_items (title, org_id, status) VALUES (%s, %s, 'current')",
                (f"RLS item {label}", org_id),
            )
        admin.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '" + _RLS_PROBE_ROLE + "') THEN "
            "CREATE ROLE " + _RLS_PROBE_ROLE + " NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$"
        )
        admin.execute("GRANT USAGE ON SCHEMA public TO " + _RLS_PROBE_ROLE)
        admin.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        admin.execute("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        admin.commit()
    finally:
        admin.close()
    return org_a, org_b


def _become_restricted(db):
    """SET ROLE is transactional like every SET, so commit it: a later rollback must not undo it."""
    db.execute("SET ROLE " + _RLS_PROBE_ROLE)
    db.commit()


def _release_role(db):
    db.execute("RESET ROLE")
    db.commit()
    db.close()


def _visible_titles(db):
    return {r["title"] for r in db.execute("SELECT title FROM evidence_items").fetchall()}


def test_rls_policies_filter_rows_by_organization_for_an_ordinary_role_on_real_postgres(pg):
    org_a, org_b = _rls_probe_world(pg)

    for org, expected in ((org_a, {"RLS item A"}), (org_b, {"RLS item B"})):
        with pg.tenant_context(org, "public", is_super_admin=False):
            db = pg.get_db()
            try:
                _become_restricted(db)
                assert _visible_titles(db) == expected
                assert db.execute("SELECT current_setting('is_superuser')").fetchone()[0] == "off"
            finally:
                _release_role(db)

    with pg.tenant_context(org_a, "public", is_super_admin=True):  # the super admin flag opens every row
        db = pg.get_db()
        try:
            _become_restricted(db)
            assert _visible_titles(db) == {"RLS item A", "RLS item B"}
        finally:
            _release_role(db)

    db = pg.get_db_bypass_rls()  # authentication and provisioning
    try:
        _become_restricted(db)
        assert _visible_titles(db) == {"RLS item A", "RLS item B"}
    finally:
        _release_role(db)


def test_evidence_company_labels_and_history_are_rls_scoped_on_real_postgres(pg):
    org_a, org_b = _rls_probe_world(pg)
    pg.provision_tenant_schema("companylabels")
    assert {"evidence_companies", "evidence_company_events", "evidence_unit_company_mappings",
            "evidence_unit_company_events"} <= _tables_present(pg, "companylabels")
    assert _raw_rows("SELECT column_name FROM information_schema.columns "
                     "WHERE table_schema='tenant_companylabels' AND table_name='evidence_items' "
                     "AND column_name='company_state'") == [("company_state",)]
    admin = pg.get_db_bypass_rls()
    try:
        admin.execute("INSERT INTO evidence_companies(org_id,name) VALUES(%s,'Visible Co')", (org_a,))
        admin.execute("INSERT INTO evidence_companies(org_id,name) VALUES(%s,'Hidden Co')", (org_b,))
        item = admin.execute("SELECT id FROM evidence_items WHERE org_id=%s", (org_a,)).fetchone()[0]
        admin.execute("INSERT INTO evidence_company_events(org_id,evidence_id,action,actor_id,reason) "
                      "VALUES(%s,%s,'proposed',1,'Synthetic review')", (org_a, item))
        admin.execute("INSERT INTO evidence_unit_company_mappings(org_id,business_unit_id) "
                      "VALUES(%s,1001),(%s,1002)", (org_a, org_b))
        admin.execute("INSERT INTO evidence_unit_company_events "
                      "(org_id,business_unit_id,company_id,action,actor_id,reason) "
                      "VALUES(%s,1001,1,'proposed',1,'Synthetic mapping')", (org_a,))
        admin.commit()
    finally:
        admin.close()
    with pg.tenant_context(org_a, "public", is_super_admin=False):
        db = pg.get_db()
        try:
            _become_restricted(db)
            assert [r["name"] for r in db.execute("SELECT name FROM evidence_companies").fetchall()] == ["Visible Co"]
            assert db.execute("SELECT COUNT(*) FROM evidence_company_events").fetchone()[0] == 1
            assert db.execute("SELECT COUNT(*) FROM evidence_unit_company_mappings").fetchone()[0] == 1
            assert db.execute("SELECT COUNT(*) FROM evidence_unit_company_events").fetchone()[0] == 1
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                db.execute("INSERT INTO evidence_companies(org_id,name) VALUES(%s,'Foreign Co')", (org_b,))
        finally:
            _release_role(db)


def test_rls_rejects_a_write_for_another_organization_on_real_postgres(pg):
    org_a, org_b = _rls_probe_world(pg)
    with pg.tenant_context(org_a, "public", is_super_admin=False):
        db = pg.get_db()
        try:
            _become_restricted(db)
            db.execute("INSERT INTO evidence_items (title, org_id, status) VALUES ('mine', %s, 'current')", (org_a,))
            db.commit()
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                db.execute(
                    "INSERT INTO evidence_items (title, org_id, status) VALUES ('theirs', %s, 'current')", (org_b,)
                )
            assert _visible_titles(db) == {"RLS item A", "mine"}
        finally:
            _release_role(db)
    assert _raw_rows("SELECT count(*) FROM evidence_items WHERE title = 'theirs'")[0][0] == 0


def test_rls_scope_survives_a_failed_statement_and_does_not_reach_the_next_borrower_on_real_postgres(pg):
    """The wrapper rolls the transaction back when a statement fails, which used to undo the
    organization setting and leave a caller who caught the error reading with no scope at all; and a
    connection returned to the pool must not carry its organization to whoever borrows it next."""
    org_a, _ = _rls_probe_world(pg)

    # Turn the pooled connection into the ordinary role first and hand it back (close() resets the
    # scope but not the role), so the organization setting below is not committed along with SET ROLE.
    prepared = pg.get_db()
    _become_restricted(prepared)
    prepared.close()

    with pg.tenant_context(org_a, "public", is_super_admin=False):
        db = pg.get_db()
        try:
            assert db.execute("SELECT current_user").fetchone()[0] == _RLS_PROBE_ROLE, "same pooled connection"
            assert _visible_titles(db) == {"RLS item A"}
            with pytest.raises(psycopg2.errors.UndefinedTable):
                db.execute("SELECT * FROM a_table_that_is_not_there")
            assert _visible_titles(db) == {"RLS item A"}, "still scoped to the organization after the failure"
        finally:
            _release_role(db)

    # The same pooled connection comes back with no organization at all: nothing is visible.
    stranger = pg.get_db()
    try:
        _become_restricted(stranger)
        assert _visible_titles(stranger) == set(), "the previous borrower's organization must be gone"
    finally:
        _release_role(stranger)


def test_a_backup_code_cannot_be_spent_twice_on_real_postgres(pg, monkeypatch):
    """The compare-and-set write needs a real row count; this runs it on PostgreSQL, with a competing
    request squeezed in between the check and the write."""
    import core.mfa as mfa
    from cryptography.fernet import Fernet

    monkeypatch.setenv("MFA_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    pg.init_db()
    conn = pg.get_db_bypass_rls()
    try:
        uid = pg.insert_returning_id(
            conn,
            "INSERT INTO users (username, email, full_name, password_hash) VALUES ('mfa_pg', 'mfa_pg@example.test', 'M', 'x')",
            (),
        )
        conn.commit()
    finally:
        conn.close()
    _secret, codes = mfa.start_enrollment(uid)
    conn = pg.get_db_bypass_rls()
    try:
        conn.execute("UPDATE user_mfa SET is_enabled = 1 WHERE user_id = %s", (uid,))
        conn.commit()
    finally:
        conn.close()

    assert mfa.verify_code(uid, codes[0]) is True
    assert mfa.verify_code(uid, codes[0]) is False

    real_checkpw = mfa.bcrypt.checkpw
    competing = []

    def checkpw(plain, hashed):
        ok = real_checkpw(plain, hashed)
        if ok and not competing:
            competing.append(True)
            assert mfa.verify_code(uid, codes[1]) is True  # another request spends the same code first
        return ok

    monkeypatch.setattr(mfa.bcrypt, "checkpw", checkpw)
    assert mfa.verify_code(uid, codes[1]) is False


def test_scoped_dashboard_and_reports_run_on_real_postgres(pg):
    """Cross-module metrics must parse on PostgreSQL and exclude sibling BU rows."""
    from modules.launcher.scoped_metrics import scoped_count
    from modules.launcher.routes_dashboard import _scoped_command_stats
    from modules.launcher.routes_reports import _report_result

    pg.init_db()
    org = _make_org(pg, "metric_scope", provision=False)
    db = pg.get_db_bypass_rls()
    try:
        units = {}
        for tag in ("A", "B"):
            units[tag] = pg.insert_returning_id(
                db, "INSERT INTO business_units (name, is_active) VALUES (%s, 1)", (tag,),
            )
            db.execute(
                "INSERT INTO sentinel_breaches "
                "(ref_number, title, status, business_unit_id) VALUES (%s, %s, 'open', %s)",
                (f"BR-{tag}", f"Private breach {tag}", units[tag]),
            )
            db.execute(
                "INSERT INTO grid_audits (name, status, business_unit_id) "
                "VALUES (%s, 'Planning', %s)", (f"Private audit {tag}", units[tag]),
            )
            db.execute(
                "INSERT INTO evidence_items (title, org_id, business_unit_id, status) "
                "VALUES (%s, %s, %s, 'current')", (f"Private evidence {tag}", org, units[tag]),
            )
            db.execute(
                "INSERT INTO erm_enterprise_risks "
                "(title, likelihood, impact, business_unit_id) VALUES (%s, 4, 4, %s)",
                (f"Private risk {tag}", units[tag]),
            )
        db.commit()
        user = {"id": 999, "org_id": org, "business_unit_id": units["A"],
                "is_super_admin": 0, "roles": ["dpo"]}
        assert scoped_count(db, user, "sentinel_breaches") == 1
        assert _report_result(db, user, "privacy_overview")["breaches_open"] == 1
        assert _report_result(db, user, "executive_brief")["audits_active"] == 1
        risk_report = _report_result(db, user, "risk_report")
        assert risk_report["total_open"] == 1
        assert "Private risk B" not in str(risk_report)
        stats = _scoped_command_stats(db, user)
        assert stats["evidence_count"] == 1
        assert stats["sentinel_open_breaches"] == 0
        assert "Private breach B" not in str(stats)
    finally:
        db.close()


# ── Ownership of platform risks, SLA clocks and workflow instances (platform risk / SLA / workflow scope) ──

_OWNED_TABLES = ("risk_register", "sla_instances", "workflow_instances")
_OWNER_MARKER = "ownership.backfill.v1"


def _pg_one(sql_text, params=None):
    """Run one statement on a raw autocommit connection and return its first column (None when it has none)."""
    conn = _raw_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql_text, params)
            row = cur.fetchone() if cur.description else None
            return row[0] if row else None
    finally:
        conn.close()


def _legacy_owner_world(schema, org_id, shift):
    """In `schema` (public or tenant_x): a unit, a breach in it, and the rows of the three tables that predate
    ownership. `shift` pre-burns that many unit ids so a lookup in the wrong schema would give a wrong id.
    Returns the unit id, the ids of the rows, and the id of a user with no unit."""
    for _ in range(shift):
        _pg_one(f"INSERT INTO {schema}.business_units (name, is_active) VALUES ('filler', 1) RETURNING id")
    unit = _pg_one(f"INSERT INTO {schema}.business_units (name, is_active) VALUES ('Owner unit', 1) RETURNING id")
    breach = _pg_one(f"INSERT INTO {schema}.sentinel_breaches (ref_number, title, business_unit_id) "
                     "VALUES ('BR-OWN', 'Owned breach', %s) RETURNING id", (unit,))
    suffix = schema.replace("tenant_", "")
    creator = _pg_one("INSERT INTO public.users (username, email, full_name, password_hash, org_id, business_unit_id) "
                      "VALUES (%s, %s, 'c', 'x', %s, %s) RETURNING id",
                      (f"creator_{suffix}", f"creator_{suffix}@example.test", org_id, unit))
    loner = _pg_one("INSERT INTO public.users (username, email, full_name, password_hash, org_id) "
                    "VALUES (%s, %s, 'l', 'x', %s) RETURNING id",
                    (f"loner_{suffix}", f"loner_{suffix}@example.test", org_id))
    risk = lambda created_by, entity=(None, None, None): _pg_one(  # noqa: E731
        f"INSERT INTO {schema}.risk_register (title, source_module, source_entity_type, source_entity_id, created_by) "
        "VALUES ('Old risk', %s, %s, %s, %s) RETURNING id", (*entity, created_by))
    definition = _pg_one(f"INSERT INTO {schema}.workflow_definitions (name, steps_json, created_by) "
                         "VALUES ('Old flow', '[]', %s) RETURNING id", (creator,))
    sla_definition = _pg_one(f"INSERT INTO {schema}.sla_definitions (name, module, entity_type) "
                             "VALUES ('Old SLA', 'sentinel', 'breach') RETURNING id")
    rows = {
        "risk_from_record": risk(None, ("sentinel", "breach", breach)),
        "risk_from_creator": risk(creator, ("aria", "risk", 5)),
        "risk_unplaceable": risk(loner),
        "flow_from_creator": _pg_one(
            f"INSERT INTO {schema}.workflow_instances (definition_id, entity_module, entity_type, entity_id, "
            "started_by, org_id) VALUES (%s, 'grid', 'finding', 9, %s, %s) RETURNING id", (definition, creator, org_id)),
        "clock_from_record": _pg_one(
            f"INSERT INTO {schema}.sla_instances (definition_id, org_id, entity_module, entity_type, entity_id) "
            "VALUES (%s, %s, 'sentinel', 'breach', %s) RETURNING id", (sla_definition, org_id, breach)),
    }
    return unit, rows, loner


def _owner_of(schema, table, row_id):
    return _pg_one(f"SELECT business_unit_id FROM {schema}.{table} WHERE id = %s", (row_id,))


def test_ownership_reaches_public_and_every_tenant_schema_and_is_placed_once_on_real_postgres(pg):
    """The column migration, the one-time placement of existing rows and the marker all run per schema.
    Unit ids differ by schema on purpose, so a lookup that read the wrong schema's tables would be caught."""
    pg.init_db()
    public_org = _make_org(pg, "ownpublic", provision=False)
    org_one = _make_org(pg, "ownone")
    org_two = _make_org(pg, "owntwo")
    schemas = {"public": (public_org, 0), "tenant_ownone": (org_one, 2), "tenant_owntwo": (org_two, 5)}

    found = _raw_rows(
        "SELECT table_schema, table_name FROM information_schema.columns WHERE column_name = 'business_unit_id' "
        "AND table_name = ANY(%s) AND table_schema = ANY(%s)", (list(_OWNED_TABLES), list(schemas)))
    assert len(found) == 3 * len(schemas), found

    world = {}
    for schema, (org_id, shift) in schemas.items():
        _pg_one(f"DELETE FROM {schema}.settings WHERE key = %s RETURNING 1", (_OWNER_MARKER,))
        world[schema] = _legacy_owner_world(schema, org_id, shift)
    assert len({unit for unit, _, _ in world.values()}) == 3

    pg.init_db()  # the upgrade: public through _run_pg_alters, every tenant through _migrate_all_tenant_schemas
    for schema, (unit, rows, _) in world.items():
        assert _owner_of(schema, "risk_register", rows["risk_from_record"]) == unit, schema
        assert _owner_of(schema, "risk_register", rows["risk_from_creator"]) == unit, schema
        assert _owner_of(schema, "risk_register", rows["risk_unplaceable"]) is None, schema
        assert _owner_of(schema, "workflow_instances", rows["flow_from_creator"]) == unit, schema
        assert _owner_of(schema, "sla_instances", rows["clock_from_record"]) == unit, schema
        assert _pg_one(f"SELECT count(*) FROM {schema}.settings WHERE key = %s", (_OWNER_MARKER,)) == 1, schema

    # Once: a user who is given a unit later does not inherit the rows nobody could place.
    for schema, (unit, rows, loner) in world.items():
        _pg_one("UPDATE public.users SET business_unit_id = %s WHERE id = %s RETURNING 1", (unit, loner))
    pg.init_db()
    for schema, (unit, rows, _) in world.items():
        assert _owner_of(schema, "risk_register", rows["risk_unplaceable"]) is None, schema


def test_a_failing_placement_does_not_stop_startup_and_is_retried_on_real_postgres(pg, monkeypatch):
    """Inside the migration transaction a failure is rolled back to its savepoint: the columns and the other
    migrations survive, no marker is written, and the next start places the rows."""
    import modules.governance.entity_scope as scope

    pg.init_db()
    org = _make_org(pg, "ownretry", provision=False)
    _pg_one("DELETE FROM public.settings WHERE key = %s RETURNING 1", (_OWNER_MARKER,))
    unit, rows, _ = _legacy_owner_world("public", org, 0)

    real = scope.owner_unit

    def broken(*args, **kwargs):
        raise RuntimeError("lookup failed")

    monkeypatch.setattr(scope, "owner_unit", broken)
    pg.init_db()  # must not raise
    monkeypatch.setattr(scope, "owner_unit", real)
    assert _pg_one("SELECT count(*) FROM public.settings WHERE key = %s", (_OWNER_MARKER,)) == 0
    assert _owner_of("public", "risk_register", rows["risk_from_record"]) is None
    assert _column_exists(pg, "risk_register", "business_unit_id")

    pg.init_db()
    assert _owner_of("public", "risk_register", rows["risk_from_record"]) == unit
    assert _pg_one("SELECT count(*) FROM public.settings WHERE key = %s", (_OWNER_MARKER,)) == 1


def test_owners_scope_and_the_restored_cards_run_on_real_postgres(pg, monkeypatch):
    """The unit rule for the three tables, the organization predicate on the two instance tables, the appetite
    subquery, the record lookups (a table, a grid audit join, the ARIA organization rule) and the register
    detail query must parse and give the right rows on PostgreSQL."""
    import asyncio
    import json
    import types

    from fastapi import HTTPException

    import core.middleware as middleware
    from modules.governance.entity_scope import owner_unit, record_unit
    from modules.launcher import routes_risks
    from modules.launcher.routes_dashboard import _scoped_command_stats
    from modules.launcher.routes_reports import _report_result
    from modules.launcher.scoped_metrics import scoped_count

    pg.init_db()
    org = _make_org(pg, "ownscope", provision=False)
    other = _make_org(pg, "ownscopeother", provision=False)
    db = pg.get_db_bypass_rls()
    try:
        unit = {tag: pg.insert_returning_id(db, "INSERT INTO business_units (name, is_active) VALUES (%s, 1)", (tag,))
                for tag in ("A", "B")}
        sla_def = pg.insert_returning_id(
            db, "INSERT INTO sla_definitions (name, module, entity_type) VALUES ('SLA', 'sentinel', 'breach')", ())
        flow_def = pg.insert_returning_id(
            db, "INSERT INTO workflow_definitions (name, steps_json) VALUES ('Flow', '[]')", ())
        risk, clock, flow = {}, {}, {}
        for tag, level in (("A", "critical"), ("B", "critical")):
            risk[tag] = pg.insert_returning_id(
                db, "INSERT INTO risk_register (title, likelihood, impact, risk_level, source_module, business_unit_id) "
                    "VALUES (%s, 5, 4, %s, 'sentinel', %s)", (f"Owned risk {tag}", level, unit[tag]))
            clock[tag] = pg.insert_returning_id(
                db, "INSERT INTO sla_instances (definition_id, org_id, entity_module, entity_type, status, breached, "
                    "resolution_due, business_unit_id) VALUES (%s, %s, 'sentinel', 'breach', 'active', 1, "
                    "'2000-01-01 00:00:00', %s)", (sla_def, org, unit[tag]))
            flow[tag] = pg.insert_returning_id(
                db, "INSERT INTO workflow_instances (definition_id, org_id, status, business_unit_id) "
                    "VALUES (%s, %s, 'active', %s)", (flow_def, org, unit[tag]))
        # another organization's rows, no unit: a restricted user must never count them
        db.execute("INSERT INTO sla_instances (definition_id, org_id, status, breached) VALUES (%s, %s, 'active', 1)",
                   (sla_def, other))
        db.execute("INSERT INTO workflow_instances (definition_id, org_id, status) VALUES (%s, %s, 'active')",
                   (flow_def, other))
        for tag, score in (("A", 5), ("B", 2)):
            db.execute("INSERT INTO erm_enterprise_risks (title, category, likelihood, impact, business_unit_id) "
                       "VALUES (%s, 'operational', %s, 4, %s)", (f"ERM {tag}", score, unit[tag]))
        db.execute("INSERT INTO erm_risk_appetite (category, max_score) VALUES ('operational', 10)")
        audit = pg.insert_returning_id(db, "INSERT INTO grid_audits (name, business_unit_id) VALUES ('Audit A', %s)",
                                       (unit["A"],))
        nc = pg.insert_returning_id(db, "INSERT INTO grid_non_conformances (audit_id, title) VALUES (%s, 'NC')", (audit,))
        document = pg.insert_returning_id(
            db, "INSERT INTO aria_documents (doc_id, framework, title, org_id, business_unit_id, "
                "policy_workflow_managed) VALUES ('OWN-1', 'ISO 27001', 'Owned policy', %s, %s, 0)", (org, unit["A"]))
        db.commit()

        owner_a = {"id": 901, "org_id": org, "business_unit_id": unit["A"], "is_super_admin": 0, "roles": ["risk_owner"]}
        owner_b = {**owner_a, "id": 902, "business_unit_id": unit["B"]}
        admin = {"id": 903, "org_id": org, "business_unit_id": None, "is_super_admin": 1, "roles": ["super_admin"]}

        assert scoped_count(db, owner_a, "risk_register") == 1
        assert scoped_count(db, owner_b, "risk_register") == 1
        assert scoped_count(db, owner_a, "sla_instances") == 1 and scoped_count(db, owner_a, "workflow_instances") == 1
        assert scoped_count(db, admin, "sla_instances") == 3 and scoped_count(db, admin, "workflow_instances") == 3

        stats = _scoped_command_stats(db, owner_a)
        assert stats["sla"] == {"pct": 0, "met": 0, "at_risk": 0, "breached": 1}
        assert stats["workflow_active"] == 1
        assert stats["erm_appetite_breaches"] == 1          # A's ERM risk 5x4=20 > 10
        assert _scoped_command_stats(db, owner_b)["erm_appetite_breaches"] == 0   # B's is 2x4=8
        assert stats["risk_counts"]["critical"] == 2        # the platform risk and the ERM one, unit A only
        assert [r["id"] for r in stats["overdue_items"] if r["id"].startswith("SLA-")] == [f"SLA-{clock['A']}"]

        assert _report_result(db, owner_a, "sla_performance")["breached"] == 1
        assert _report_result(db, owner_a, "executive_brief")["sla_breaches"] == 1
        assert _report_result(db, owner_a, "risk_report")["total_open"] == 2
        assert "Owned risk B" not in str(_report_result(db, owner_a, "risk_report"))

        assert record_unit(db, "sentinel", "breach", 99999) == (False, None)
        lead_a, lead_b = {**owner_a, "roles": ["audit_lead"]}, {**owner_b, "roles": ["audit_lead"]}
        assert record_unit(db, "grid", "non_conformance", nc, lead_a) == (True, unit["A"])
        assert record_unit(db, "grid", "non_conformance", nc, lead_b) == (False, None)
        assert owner_unit(db, "aria", "policy", document, user={**owner_a, "roles": ["dpo"]}) == unit["A"]
        assert owner_unit(db, "aria", "policy", document, user={**owner_b, "roles": ["dpo"]}) == unit["B"]  # not B's
    finally:
        db.close()

    async def signed_in(request):
        return request.state.user

    monkeypatch.setattr(middleware, "get_current_user", signed_in)

    def detail(user, rid):
        request = types.SimpleNamespace(state=types.SimpleNamespace(user=user), url=types.SimpleNamespace(path="/api/risks"))
        try:
            return asyncio.run(routes_risks.api_risk_get(request, rid)).status_code
        except HTTPException as refused:
            return refused.status_code

    assert detail(owner_a, risk["A"]) == 200 and detail(owner_a, risk["B"]) == 404
    assert detail(owner_b, risk["B"]) == 200 and detail(admin, risk["A"]) == 200
    opened = asyncio.run(routes_risks.api_risk_get(
        types.SimpleNamespace(state=types.SimpleNamespace(user=owner_a), url=types.SimpleNamespace(path="/api/risks")),
        risk["A"]))
    assert json.loads(opened.body)["business_unit_id"] == unit["A"]


def _foreign_keys_to_business_units_in(schema):
    """(table, column) for every foreign key in `schema` that points at that schema's own business_units."""
    return {(table, column) for table, column in _raw_rows(
        "SELECT t.relname, a.attname FROM pg_constraint c "
        "JOIN pg_class t ON t.oid = c.conrelid "
        "JOIN pg_namespace tn ON tn.oid = t.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey) "
        "WHERE c.contype = 'f' AND tn.nspname = %s AND c.confrelid = (%s || '.business_units')::regclass",
        (schema, schema))}


def test_delete_business_unit_checks_every_foreign_key_to_a_business_unit_on_real_postgres(pg):
    """The schema scan of tests/test_governance_delete_guards.py, read from pg_constraint, in the public schema and in
    a tenant schema. Then the refusal itself, which PostgreSQL would otherwise answer with a ForeignKeyViolation."""
    from contextlib import nullcontext

    import modules.governance.data_service as gov

    pg.init_db()
    org = _make_org(pg, "bufks")
    checked = set(gov._BU_REFERENCES)
    for schema in ("public", "tenant_bufks"):
        in_schema = _foreign_keys_to_business_units_in(schema) - {("business_units", "parent_id")}  # children: counted first
        assert in_schema, f"{schema}: the schema scan found no foreign keys to business_units"
        assert not in_schema - checked, f"{schema}: delete_business_unit does not check {sorted(in_schema - checked)}"

    def a_unit(with_exercise):
        db = pg.get_db()
        try:
            unit = pg.insert_returning_id(db, "INSERT INTO business_units (name, is_active) VALUES ('Unit', 1)", ())
            if with_exercise:
                db.execute("INSERT INTO bcm_exercises (title, business_unit_id) VALUES ('Drill', %s)", (unit,))
            db.commit()
            return unit
        finally:
            db.close()

    for scope in (nullcontext(), pg.tenant_context(org, "bufks", is_super_admin=False)):
        with scope:
            assert gov.delete_business_unit(a_unit(with_exercise=True)) is False
            assert gov.delete_business_unit(a_unit(with_exercise=False)) is True


# ── Event delivery (AI governance G1b) ───────────────────────────────────────

def test_event_delivery_retries_and_dead_letters_inside_the_right_tenant_on_real_postgres(pg):
    """events and event_deliveries live in the shared schema; the handlers they run write into a tenant. Covers the
    upsert of a delivery row, the lease claim, a sweep that binds the event's own tenant, the dead letter and the
    retry, on PostgreSQL where the timestamp columns are real timestamps and the retry columns are text."""
    import core.events as events

    pg.init_db()
    org = _make_org(pg, "evtorg")
    assert _raw_rows(
        "SELECT count(*) FROM information_schema.tables WHERE table_name IN ('events', 'event_deliveries') "
        "AND table_schema = 'tenant_evtorg'") == [(0,)], "the event tables are shared, not copied into tenants"
    assert _raw_rows(
        "SELECT count(*) FROM information_schema.tables WHERE table_name IN ('events', 'event_deliveries') "
        "AND table_schema = 'public'") == [(2,)]

    event_type = "test.g1b.pg"
    state = {"fail": True, "writes": 0}

    def writes_into_the_tenant(**kw):
        if state["fail"]:
            raise RuntimeError("downstream is down")
        db = pg.get_db()
        try:
            db.execute("INSERT INTO business_units (name, is_active) VALUES (%s, 1)", (f"made by event {kw['event_id']}",))
            db.commit()
            state["writes"] += 1
        finally:
            db.close()

    events.on(event_type)(writes_into_the_tenant)
    try:
        with pg.tenant_context(org, "evtorg", is_super_admin=False):
            event_id = events.emit(event_type, "test", "thing", 3, {"k": "v"})
        stored = _raw_rows("SELECT status, attempts, org_id, next_attempt_at IS NOT NULL FROM public.events WHERE id = %s",
                           (event_id,))
        assert stored == [("failed", 1, org, True)]
        assert _raw_rows("SELECT status, attempts FROM public.event_deliveries WHERE event_id = %s "
                         "AND handler LIKE '%%writes_into%%'", (event_id,)) == [("failed", 1)]
        assert _raw_rows("SELECT status FROM public.event_deliveries WHERE event_id = %s AND handler = 'webhook'",
                         (event_id,)) == [("ok",)], "the webhook handoff is recorded apart from the handlers"

        def make_due():
            conn = _raw_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("UPDATE public.events SET next_attempt_at = '2000-01-01 00:00:00' WHERE id = %s", (event_id,))
            finally:
                conn.close()

        # Retries that keep failing end in a dead letter.
        for _ in range(events.MAX_ATTEMPTS - 1):
            make_due()
            events.deliver_pending()
        assert _raw_rows("SELECT status, attempts, dead_lettered_at IS NOT NULL FROM public.events WHERE id = %s",
                         (event_id,)) == [("dead", events.MAX_ATTEMPTS, True)]
        assert [e["id"] for e in events.list_dead()] == [event_id]
        assert _raw_rows("SELECT count(*) FROM tenant_evtorg.business_units WHERE name LIKE 'made by event%'") == [(0,)]

        # The cause is fixed: a retry from the operator's side runs it in the event's own tenant, outside any request.
        state["fail"] = False
        assert events.retry_dead(event_id) is True
        assert events.deliver_pending()["delivered"] == 1
        assert _raw_rows("SELECT status, next_attempt_at FROM public.events WHERE id = %s", (event_id,)) == [
            ("processed", None)]
        assert _raw_rows("SELECT count(*) FROM tenant_evtorg.business_units WHERE name = %s",
                         (f"made by event {event_id}",)) == [(1,)], "written by the sweep into the tenant schema"
        assert _raw_rows("SELECT count(*) FROM public.business_units WHERE name LIKE 'made by event%'") == [(0,)]
        assert state["writes"] == 1
        assert events.deliver_pending()["delivered"] == 0, "delivered once"
        assert _raw_rows("SELECT status FROM public.event_deliveries WHERE event_id = %s AND handler LIKE '%%writes_into%%'",
                         (event_id,)) == [("ok",)]
    finally:
        events._handlers.get(event_type, []).clear()


def test_an_enqueued_event_commits_with_the_source_change_and_only_one_sweeper_claims_it_on_real_postgres(pg):
    import core.events as events

    pg.init_db()
    org = _make_org(pg, "evtenq")
    event_type = "test.g1b.pg_enqueue"
    seen = []
    events.on(event_type)(lambda **kw: seen.append(kw["entity_id"]))
    try:
        with pg.tenant_context(org, "evtenq", is_super_admin=False):
            db = pg.get_db()
            try:
                db.execute("INSERT INTO business_units (name, is_active) VALUES ('Source change', 1)")
                rolled_back = events.enqueue(db, event_type, "test", "thing", 11)
                db.rollback()
                db.execute("INSERT INTO business_units (name, is_active) VALUES ('Source change', 1)")
                kept = events.enqueue(db, event_type, "test", "thing", 12, dedup_key="pg-enq-1")
                assert events.enqueue(db, event_type, "test", "thing", 12, dedup_key="pg-enq-1") == kept
                db.commit()
            finally:
                db.close()
        assert _raw_rows("SELECT count(*) FROM public.events WHERE id = %s", (rolled_back,)) == [(0,)]
        assert _raw_rows("SELECT status, org_id FROM public.events WHERE id = %s", (kept,)) == [("pending", org)]
        assert events.deliver_pending()["delivered"] == 0, "the caller's grace has not passed"

        conn = _raw_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE public.events SET next_attempt_at = '2000-01-01 00:00:00' WHERE id = %s", (kept,))
        finally:
            conn.close()
        assert events._claim(kept) is True
        assert events._claim(kept) is False, "the lease holds against a second sweeper"
        conn = _raw_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE public.events SET next_attempt_at = '2000-01-01 00:00:00' WHERE id = %s", (kept,))
        finally:
            conn.close()
        assert events.deliver_pending()["delivered"] == 1
        assert seen == [12]
    finally:
        events._handlers.get(event_type, []).clear()


def test_expired_sessions_are_purged_and_the_lease_holds_on_real_postgres(pg, monkeypatch):
    """sessions.expires_at is TEXT here too, so PostgreSQL's own text collation decides which isoformat strings are
    earlier than now (same-day rows and fractional seconds included). The purge runs on the bypass connection and
    takes its lease from public.scheduler_locks."""
    from datetime import datetime

    from core import auth, session_sweeper

    pg.init_db()
    monkeypatch.setattr(auth, "utcnow", lambda: datetime(2026, 10, 21, 12, 0, 0))
    expired = ["2026-01-01T00:00:00.123456", "2026-10-20T23:59:59", "2026-10-21T08:00:00", "2026-10-21T11:59:59.999999"]
    live = ["2026-10-21T12:00:00.500000", "2026-10-21T12:00:01", "2026-10-21T18:00:00", "2026-10-22T09:00:00"]
    conn = pg.get_db_bypass_rls()
    try:
        uid = pg.insert_returning_id(
            conn,
            "INSERT INTO users (username, email, full_name, password_hash) "
            "VALUES ('purge_pg', 'purge_pg@example.test', 'P', 'x')",
            (),
        )
        for expires_at in expired + live:
            conn.execute("INSERT INTO sessions (token, user_id, expires_at) VALUES (%s, %s, %s)",
                         (f"tok-{expires_at}", uid, expires_at))
        conn.commit()
    finally:
        conn.close()

    assert session_sweeper.run_once() == len(expired)
    assert sorted(row[0] for row in _raw_rows("SELECT expires_at FROM public.sessions")) == sorted(live)
    assert session_sweeper.run_once() == 0, "the lease taken by the first run is still held"
    assert _raw_rows("SELECT count(*) FROM public.scheduler_locks WHERE lock_name = %s",
                     (session_sweeper._LOCK_NAME,)) == [(1,)]


# ── Relationship service (AI governance G1a) ─────────────────────────────────

def test_legacy_dpia_guesses_are_quarantined_in_each_tenant_on_real_postgres(pg):
    """An old system link loses confirmed status without changing human decisions."""
    from modules.governance.dpia_controls import quarantine_legacy_guesses

    pg.init_db()
    org = _make_org(pg, "dpia_guess_pg")
    setup = pg.get_db_bypass_rls()
    try:
        reviewer = setup.execute(
            "INSERT INTO users (username,email,full_name,password_hash,org_id) "
            "VALUES ('dpia_reviewer','dpia_reviewer@example.invalid','Reviewer','x',%s) RETURNING id",
            (org,),
        ).fetchone()["id"]
        setup.commit()
    finally:
        setup.close()
    with pg.tenant_context(org, "dpia_guess_pg", is_super_admin=True):
        conn = pg.get_db()
        try:
            old = conn.execute(
                "INSERT INTO cross_module_links (source_module,source_type,source_id,"
                "target_module,target_type,target_id,relationship,provenance,status) "
                "VALUES ('sentinel','dpia',12,'aria','control',34,'mitigates','system','confirmed') "
                "RETURNING id"
            ).fetchone()["id"]
            reviewed = conn.execute(
                "INSERT INTO cross_module_links (source_module,source_type,source_id,"
                "target_module,target_type,target_id,relationship,provenance,status,confirmed_by) "
                "VALUES ('sentinel','dpia',12,'aria','control',35,'mitigates','system','confirmed',%s) "
                "RETURNING id", (reviewer,)
            ).fetchone()["id"]
            conn.commit()
            assert quarantine_legacy_guesses(conn) == 1
            conn.commit()
            assert quarantine_legacy_guesses(conn) == 0
            changed = conn.execute("SELECT status,provenance,target_type FROM cross_module_links WHERE id=%s", (old,)).fetchone()
            assert (changed["status"], changed["provenance"], changed["target_type"]) == (
                "candidate", "system_candidate", "legacy_control"
            )
            assert conn.execute("SELECT status FROM cross_module_links WHERE id=%s", (reviewed,)).fetchone()[0] == "confirmed"
        finally:
            conn.close()
    assert _raw_rows("SELECT status FROM tenant_dpia_guess_pg.cross_module_links WHERE id=%s", (old,)) == [("candidate",)]
    assert _raw_rows("SELECT count(*) FROM public.cross_module_links") == [(0,)]


def test_required_tenant_safety_migration_stops_startup_on_error(pg, monkeypatch):
    """A tenant safety failure may not be logged and skipped during startup."""
    pg.init_db()
    _make_org(pg, "required_migration_failure")

    def broken_reservation(conn):
        raise ValueError("synthetic duplicate open control assignment")

    monkeypatch.setattr(pg, "_ensure_grid_assignment_active_control", broken_reservation)
    with pytest.raises(pg.RequiredTenantMigrationError, match="GRID reservation"):
        pg._migrate_all_tenant_schemas()


def test_typed_ai_edges_candidates_and_scope_run_inside_a_tenant_on_real_postgres(pg):
    """The relationship service on PostgreSQL in a tenant schema: typed edges between an application and its AIIA
    and data asset, the inverse label on the target side, a candidate that stays hidden until confirmed, a rejected
    edge linked again, and both ends scoped by business unit with an unreachable record answering like a missing one."""
    from core import rbac
    from modules.governance import relationships as rel

    pg.init_db()
    org = _make_org(pg, "relorg")
    conn = pg.get_db_bypass_rls()
    try:  # users are shared; their unit is the tenant's, carried on the session user below
        users = {name: pg.insert_returning_id(
            conn, "INSERT INTO users (username, email, full_name, password_hash, org_id) VALUES (%s, %s, %s, 'x', %s)",
            (name, f"{name}@example.test", name, org)) for name in ("rel_dpo", "rel_owner")}
        conn.commit()
    finally:
        conn.close()
    app_ref = ("governance", "application")

    with pg.tenant_context(org, "relorg", is_super_admin=False):
        db = pg.get_db()
        try:
            unit = {tag: pg.insert_returning_id(db, "INSERT INTO business_units (name, is_active) VALUES (%s, 1)", (f"Rel {tag}",))
                    for tag in ("A", "B")}

            def persona(name, role):
                return {"id": users[name], "username": name, "org_id": org, "business_unit_id": unit["A"],
                        "is_super_admin": 0, "roles": [role]}

            dpo, owner = persona("rel_dpo", rbac.DPO), persona("rel_owner", rbac.EMPLOYEE)
            app_a = pg.insert_returning_id(db, "INSERT INTO applications (name, business_unit_id, owner_user_id) "
                                               "VALUES ('Rel app A', %s, %s)", (unit["A"], users["rel_owner"]))
            app_b = pg.insert_returning_id(db, "INSERT INTO applications (name, business_unit_id) VALUES ('Rel app B', %s)",
                                           (unit["B"],))
            aiia = pg.insert_returning_id(db, "INSERT INTO sentinel_aiia (ref_number, title, business_unit_id) "
                                              "VALUES ('AIIA-R', 'Rel aiia', %s)", (unit["A"],))
            asset = pg.insert_returning_id(db, "INSERT INTO data_assets (name, business_unit_id) VALUES ('Rel asset', %s)",
                                           (unit["A"],))
            process = pg.insert_returning_id(db, "INSERT INTO business_processes (name, business_unit_id) "
                                                 "VALUES ('Rel process', %s)", (unit["A"],))
            db.commit()

            # Typed edges, stored once in one direction, read back with the label of each side.
            assessed = rel.create_link(db, dpo, ("sentinel", "aiia", aiia), ("governance", "application", app_a), "assesses")
            using = rel.create_link(db, dpo, ("governance", "application", app_a), ("governance", "data_asset", asset),
                                    "uses_data")
            db.commit()
            assert assessed["created"] and using["created"]
            shown = {(r["entity_type"], r["relationship"]): r for r in rel.list_links(db, dpo, app_ref, app_a)}
            assert shown[("aiia", "assesses")]["label"] == "assessed by" and shown[("aiia", "assesses")]["direction"] == "incoming"
            assert shown[("data_asset", "uses_data")]["label"] == "uses data"
            assert shown[("aiia", "assesses")]["title"] == "Rel aiia"
            assert shown[("aiia", "assesses")]["provenance"] == "manual"

            # A typed verb joins only the kinds it was made for.
            with pytest.raises(rel.LinkError) as wrong_way:
                rel.create_link(db, dpo, ("governance", "application", app_a), ("sentinel", "aiia", aiia), "assesses")
            assert wrong_way.value.status == 400
            db.rollback()

            # The other unit's record looks exactly like a missing one.
            with pytest.raises(rel.LinkError) as hidden:
                rel.create_link(db, dpo, ("sentinel", "aiia", aiia), ("governance", "application", app_b), "assesses")
            with pytest.raises(rel.LinkError) as missing:
                rel.create_link(db, dpo, ("sentinel", "aiia", aiia), ("governance", "application", 987654), "assesses")
            db.rollback()
            assert (hidden.value.status, hidden.value.message) == (missing.value.status, missing.value.message) == (
                404, "Entity not found.")
            assert rel.list_links(db, dpo, app_ref, app_b) == [], "an application the viewer cannot open lists nothing"

            # A candidate stays out of the list until a permitted person confirms it.
            candidate = rel.create_link(db, dpo, ("governance", "application", app_a), ("governance", "process", process),
                                        "supports", provenance="system_candidate")
            db.commit()
            assert [r["entity_type"] for r in rel.list_links(db, dpo, app_ref, app_a)].count("process") == 0
            assert [r["status"] for r in rel.list_links(db, dpo, app_ref, app_a, include_candidates=True)
                    if r["entity_type"] == "process"] == ["candidate"]
            rel.set_link_status(db, dpo, candidate["link_id"], "confirmed")
            db.commit()
            assert [r["status"] for r in rel.list_links(db, dpo, app_ref, app_a) if r["entity_type"] == "process"] == ["confirmed"]

            # A rejected edge linked again by a person is confirmed again, not left rejected.
            rel.set_link_status(db, dpo, candidate["link_id"], "rejected")
            db.commit()
            assert not [r for r in rel.list_links(db, dpo, app_ref, app_a, include_candidates=True)
                        if r["entity_type"] == "process"]
            again = rel.create_link(db, dpo, ("governance", "application", app_a), ("governance", "process", process),
                                    "supports")
            db.commit()
            assert again["created"] and again["link_id"] == candidate["link_id"]
            assert rel.create_link(db, dpo, ("governance", "application", app_a), ("governance", "process", process),
                                   "supports")["created"] is False, "linking what is linked returns the edge"

            # An application edge needs the AI use link capability or ownership of the application.
            by_owner = rel.create_link(db, owner, ("governance", "application", app_a), ("governance", "process", process),
                                       "depends_on")
            db.commit()
            assert by_owner["created"], "its owner may link without the capability"
            stranger = persona("rel_dpo", rbac.EMPLOYEE)
            with pytest.raises(rel.LinkError) as refused:
                rel.create_link(db, stranger, ("governance", "application", app_a), ("governance", "data_asset", asset),
                                "related")
            db.rollback()
            assert refused.value.status == 403

            # The neighbourhood is bounded and carries both directions.
            around = rel.neighbours(db, dpo, app_ref, app_a, depth=2)
            assert {n["entity_type"] for n in around["nodes"]} == {"application", "aiia", "data_asset", "process"}
            assert len(around["edges"]) == 4 and around["truncated"] is False

            removed = rel.remove_link(db, dpo, using["link_id"])
            db.commit()
            assert removed["audit"][0] == "link_delete"
            assert not [r for r in rel.list_links(db, dpo, app_ref, app_a) if r["entity_type"] == "data_asset"]
        finally:
            db.close()

    assert _raw_rows("SELECT count(*) FROM tenant_relorg.cross_module_links") == [(3,)], "edges live in the tenant schema"
    assert _raw_rows("SELECT count(*) FROM public.cross_module_links") == [(0,)]


def test_duplicate_links_are_collapsed_and_one_row_per_edge_is_enforced_on_real_postgres(pg):
    """The unique index behind `ON CONFLICT DO NOTHING` on cross_module_links was only ever created on SQLite, so
    PostgreSQL stored an edge as many times as it was linked. A fresh database has the index in the shared schema and
    in a tenant; an existing database that lacks it has its exact duplicates collapsed (oldest kept) and then enforced."""
    from contextlib import nullcontext

    pg.init_db()
    org = _make_org(pg, "xlinkorg")
    for schema in ("public", "tenant_xlinkorg"):
        assert _raw_rows("SELECT count(*) FROM pg_indexes WHERE schemaname = %s AND indexname = 'idx_xlinks_dedup_uq'",
                         (schema,)) == [(1,)], f"{schema}: a new database has the unique index"

    edge = ("erm", "risk", 1, "grid", "audit", 2, "related")
    other = ("erm", "risk", 1, "grid", "audit", 3, "related")
    insert = ("INSERT INTO cross_module_links (source_module, source_type, source_id, target_module, target_type, "
              "target_id, relationship) VALUES (%s, %s, %s, %s, %s, %s, %s)")
    for schema, scope in (("public", nullcontext()), ("tenant_xlinkorg", pg.tenant_context(org, "xlinkorg", is_super_admin=False))):
        with scope:
            db = pg.get_db()
            try:
                db.execute("DROP INDEX IF EXISTS idx_xlinks_dedup_uq")  # an older database, as production has it
                first, second, third = (pg.insert_returning_id(db, insert, edge) for _ in range(3))
                kept_other = pg.insert_returning_id(db, insert, other)
                db.commit()
                assert second > first and third > second

                pg._ensure_pg_link_dedup_index(db)
                assert [r["id"] for r in db.execute("SELECT id FROM cross_module_links ORDER BY id").fetchall()] == [
                    first, kept_other], f"{schema}: the exact duplicates went, the oldest and the different edge stayed"

                with pytest.raises(pg.IntegrityError):
                    db.execute(insert, edge)
                db.rollback()
                # And the service's own insert now reports the repeat instead of storing it again.
                assert db.execute(insert + " ON CONFLICT DO NOTHING RETURNING id", edge).fetchone() is None
                db.commit()
                pg._ensure_pg_link_dedup_index(db)  # a second run changes nothing
                assert db.execute("SELECT count(*) FROM cross_module_links").fetchone()[0] == 2
            finally:
                db.close()


def test_duplicate_canonical_vendors_are_merged_and_one_row_per_name_is_enforced_on_real_postgres(pg, caplog):
    """idx_canonical_vendors_name_uq, which core.vendor_link.ensure_canonical relies on to survive two concurrent
    creates, was only ever created on SQLite, so PostgreSQL could hold two rows for one company. A new database has the
    index in the shared schema and in a tenant. An existing one that lacks it has each name's duplicates merged into the
    oldest row (every vendor record and application that used a duplicate follows it, a contact field only a duplicate
    had is kept) and then enforced."""
    import logging
    from contextlib import nullcontext

    from core.vendor_link import ensure_canonical

    pg.init_db()
    org = _make_org(pg, "canonvend")
    for schema in ("public", "tenant_canonvend"):
        assert _raw_rows("SELECT count(*) FROM pg_indexes WHERE schemaname = %s "
                         "AND indexname = 'idx_canonical_vendors_name_uq'", (schema,)) == [(1,)], \
            f"{schema}: a new database has the unique index"
        # A foreign key into canonical_vendors that the merge does not repoint would make its delete fail.
        foreign = {(table, column) for table, column in _raw_rows(
            "SELECT t.relname, a.attname FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace "
            "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey) "
            "WHERE c.contype = 'f' AND n.nspname = %s AND c.confrelid = (%s || '.canonical_vendors')::regclass",
            (schema, schema))}
        assert foreign and foreign <= set(pg._CANONICAL_VENDOR_REFS), \
            f"{schema}: the merge does not repoint {sorted(foreign - set(pg._CANONICAL_VENDOR_REFS))}"

    vendor = "INSERT INTO canonical_vendors (name, contact_name, contact_email, website, country) VALUES (%s, %s, %s, %s, %s)"
    for schema, scope in (("public", nullcontext()),
                          ("tenant_canonvend", pg.tenant_context(org, "canonvend", is_super_admin=False))):
        with scope:
            db = pg.get_db()
            try:
                db.execute("DROP INDEX IF EXISTS idx_canonical_vendors_name_uq")  # an older database, as production has it
                # One company stored three times (case and spacing differ), and one that is not a duplicate.
                keep = pg.insert_returning_id(db, vendor, ("Acme Corp", "Ada", None, "", None))
                first = pg.insert_returning_id(db, vendor, ("acme corp ", "Not Ada", "ops@acme.example",
                                                           "https://acme.example", None))
                second = pg.insert_returning_id(db, vendor, ("ACME CORP", None, "other@acme.example", None, "ZW"))
                beta = pg.insert_returning_id(db, vendor, ("Beta Ltd", None, "hi@beta.example", None, None))
                sentinel = pg.insert_returning_id(
                    db, "INSERT INTO sentinel_vendors (name, canonical_id) VALUES ('Acme Corp', %s)", (first,))
                grid = pg.insert_returning_id(
                    db, "INSERT INTO grid_vendors (name, canonical_id) VALUES ('Acme Corp', %s)", (second,))
                bcm = pg.insert_returning_id(
                    db, "INSERT INTO bcm_vendors (name, canonical_id) VALUES ('Acme Corp', %s)", (keep,))
                apps = [pg.insert_returning_id(db, "INSERT INTO applications (name, vendor_id) VALUES (%s, %s)", pair)
                        for pair in (("CRM", first), ("Billing", second), ("Intranet", None), ("Payroll", beta))]
                db.commit()
                assert keep < first < second < beta

                caplog.clear()
                with caplog.at_level(logging.WARNING, logger="oneforall.migrations"):
                    pg._ensure_pg_canonical_vendor_name_index(db)
                assert "Merged 2 duplicate canonical_vendors rows" in caplog.text, schema

                rows = db.execute("SELECT id, name, contact_name, contact_email, website, country "
                                  "FROM canonical_vendors ORDER BY id").fetchall()
                assert [(r["id"], r["name"]) for r in rows] == [(keep, "Acme Corp"), (beta, "Beta Ltd")], \
                    f"{schema}: the oldest row of the name stayed and the other company was left alone"
                assert (rows[0]["contact_name"], rows[0]["contact_email"], rows[0]["website"], rows[0]["country"]) == (
                    "Ada", "ops@acme.example", "https://acme.example", "ZW"), \
                    f"{schema}: its own value wins, a missing or blank one comes from the oldest duplicate that has it"
                assert rows[1]["contact_email"] == "hi@beta.example"
                for table, row_id in (("sentinel_vendors", sentinel), ("grid_vendors", grid), ("bcm_vendors", bcm)):
                    assert db.execute(f"SELECT canonical_id FROM {table} WHERE id = %s", (row_id,)).fetchone()[0] == keep, \
                        f"{schema}: {table} follows the vendor it named to the surviving row"
                assert [r[0] for r in db.execute("SELECT vendor_id FROM applications WHERE id = ANY(%s) ORDER BY id",
                                                 (apps,)).fetchall()] == [keep, keep, None, beta], \
                    f"{schema}: applications.vendor_id has no foreign key, so it must be repointed too"

                assert db.execute("SELECT count(*) FROM pg_indexes WHERE schemaname = current_schema() "
                                  "AND indexname = 'idx_canonical_vendors_name_uq'").fetchone()[0] == 1
                with pytest.raises(pg.IntegrityError):
                    db.execute("INSERT INTO canonical_vendors (name) VALUES (%s)", ("  aCME corp",))
                db.rollback()
                # And the service's own find-or-create resolves any spelling to the surviving row.
                assert ensure_canonical(db, "  ACME corp ") == keep
                db.commit()
                caplog.clear()
                with caplog.at_level(logging.WARNING, logger="oneforall.migrations"):
                    pg._ensure_pg_canonical_vendor_name_index(db)  # a second run changes nothing
                assert not caplog.records
                assert db.execute("SELECT count(*) FROM canonical_vendors").fetchone()[0] == 2
            finally:
                db.close()


def test_a_canonical_vendor_merge_that_cannot_finish_is_undone_and_logged_on_real_postgres(pg, monkeypatch, caplog):
    """A column the merge does not repoint (here bcm_vendors, as a foreign key added later would be) makes the delete of a
    duplicate fail. The whole merge is undone, the failure is logged, and the connection stays usable, so startup goes on."""
    import logging

    pg.init_db()
    monkeypatch.setattr(pg, "_CANONICAL_VENDOR_REFS", tuple(
        pair for pair in pg._CANONICAL_VENDOR_REFS if pair[0] != "bcm_vendors"))
    db = pg.get_db()
    try:
        db.execute("DROP INDEX IF EXISTS idx_canonical_vendors_name_uq")
        keep = pg.insert_returning_id(db, "INSERT INTO canonical_vendors (name) VALUES ('Acme Corp')", ())
        dup = pg.insert_returning_id(db, "INSERT INTO canonical_vendors (name) VALUES ('ACME corp')", ())
        sentinel = pg.insert_returning_id(
            db, "INSERT INTO sentinel_vendors (name, canonical_id) VALUES ('Acme Corp', %s)", (dup,))
        db.execute("INSERT INTO bcm_vendors (name, canonical_id) VALUES ('Acme Corp', %s)", (dup,))
        db.commit()

        with caplog.at_level(logging.WARNING, logger="oneforall.migrations"):
            pg._ensure_pg_canonical_vendor_name_index(db)  # must not raise
        assert "Could not enforce one canonical vendor per name" in caplog.text

        assert [r["id"] for r in db.execute("SELECT id FROM canonical_vendors ORDER BY id").fetchall()] == [keep, dup]
        assert db.execute("SELECT canonical_id FROM sentinel_vendors WHERE id = %s", (sentinel,)).fetchone()[0] == dup, \
            "the repoint that ran before the failing delete was undone with it"
        assert db.execute("SELECT count(*) FROM pg_indexes WHERE schemaname = current_schema() "
                          "AND indexname = 'idx_canonical_vendors_name_uq'").fetchone()[0] == 0
        assert db.execute("SELECT 1").fetchone()[0] == 1
    finally:
        db.close()


def test_audit_log_reads_are_organization_scoped_and_writes_stay_open_for_an_ordinary_role_on_real_postgres(pg):
    """core/rls.py promises that audit_log SELECT is restricted by organization while any request can still write an
    entry (system events have no organization). Both halves, with a role that is subject to the policies."""
    org_a, org_b = _rls_probe_world(pg)
    admin = pg.get_db_bypass_rls()
    try:
        for org_id, label in ((org_a, "A"), (org_b, "B")):
            admin.execute("INSERT INTO audit_log (org_id, module, action, details) VALUES (%s, 'test', 'probe', %s)",
                          (org_id, f"audit row {label}"))
        admin.commit()
    finally:
        admin.close()

    def visible(db):
        return {r["details"] for r in db.execute("SELECT details FROM audit_log WHERE action = 'probe'").fetchall()}

    for org, expected in ((org_a, {"audit row A"}), (org_b, {"audit row B"})):
        with pg.tenant_context(org, "public", is_super_admin=False):
            db = pg.get_db()
            try:
                _become_restricted(db)
                assert visible(db) == expected, "an organization reads only its own audit entries"
            finally:
                _release_role(db)

    with pg.tenant_context(org_a, "public", is_super_admin=False):
        db = pg.get_db()
        try:
            _become_restricted(db)
            db.execute("INSERT INTO audit_log (module, action, details) VALUES ('test', 'probe', 'system event')")
            db.commit()  # an entry with no organization is still accepted
        finally:
            _release_role(db)
    assert _raw_rows("SELECT count(*) FROM audit_log WHERE details = 'system event'") == [(1,)]


# ── AI policy and usage (AI governance G1c) ──────────────────────────────────

def test_ai_policy_allowance_and_usage_run_inside_each_tenant_on_real_postgres(pg, monkeypatch):
    """The policy is a JSON setting and the usage log a table, both in the tenant's own schema. On PostgreSQL the upsert
    of the setting, the month's token sum over a real timestamp column and the per-tenant separation have to hold."""
    import core.ai_client as ai_client
    import core.ai_policy as ai_policy

    pg.init_db()
    org_a, org_b = _make_org(pg, "aipola"), _make_org(pg, "aipolb")
    admin = pg.get_db_bypass_rls()
    try:
        reviewers = {}
        for org_id, suffix in ((org_a, "a"), (org_b, "b")):
            reviewers[org_id] = pg.insert_returning_id(
                admin,
                "INSERT INTO users (username, email, full_name, password_hash, org_id) "
                "VALUES (%s, %s, 'Policy reviewer', 'x', %s)",
                (f"aipol_reviewer_{suffix}", f"aipol_reviewer_{suffix}@example.test", org_id),
            )
        admin.commit()
    finally:
        admin.close()
    monkeypatch.setattr(ai_policy, "_RECORDING", True)
    monkeypatch.setattr(ai_client, "_provider", lambda: "anthropic")
    monkeypatch.setattr(ai_client, "is_configured", lambda: True)
    contacted = []

    def provider(messages, system, max_tokens, model):
        contacted.append(1)
        return {"text": "ok", "model": "m", "input_tokens": 30, "output_tokens": 12}

    monkeypatch.setattr(ai_client, "_dispatch_to_provider", provider)

    def call(feature):
        return ai_client.create_message([{"role": "user", "content": "x"}], feature=feature)

    with pg.tenant_context(org_a, "aipola", is_super_admin=False):
        reservation = ai_client._reservation_size([{"role": "user", "content": "x"}], "", 2000)
        policy = {"enabled": True, "approval_confirmed": True, "categories": ["business"],
                  "monthly_token_budget": reservation + 42}
        ai_policy.save_policy(org_a, policy, user_id=reviewers[org_a])
        ai_policy.save_policy(org_a, policy, user_id=reviewers[org_a])  # an approved upsert
        assert call("aria.ask") == "ok" and call("aria.ask") == "ok"  # 42 then 84 actual tokens
        with pytest.raises(ai_policy.AIPolicyError) as over:
            call("aria.ask")
        assert over.value.reason == "budget_exhausted"
        with pytest.raises(ai_policy.AIPolicyError) as kind:
            call("sentinel.ai_chat")
        assert kind.value.reason == "category_not_allowed"
        assert ai_policy.tokens_used_this_month(org_a) == 84
        summary = ai_policy.usage_summary(org_a)
        assert (summary["calls"], summary["refused"], summary["tokens"]) == (2, 2, 84)

    with pg.tenant_context(org_b, "aipolb", is_super_admin=False):
        assert ai_policy.get_policy(org_b) is None, "another tenant's policy does not exist here"
        with pytest.raises(ai_policy.AIPolicyError) as missing:
            call("sentinel.ai_chat")
        assert missing.value.reason == "policy_missing"
        ai_policy.save_policy(
            org_b, {"enabled": True, "approval_confirmed": True,
                    "categories": ["business", "personal"]}, user_id=reviewers[org_b],
        )
        assert call("sentinel.ai_chat") == "ok"
        assert ai_policy.usage_summary(org_b)["calls"] == 1

    assert len(contacted) == 3, "refusals never reached the provider"
    assert _raw_rows("SELECT count(*) FROM tenant_aipola.settings WHERE key = %s", (f"ai.policy.org{org_a}",)) == [(1,)]
    assert _raw_rows("SELECT count(*) FROM tenant_aipolb.settings WHERE key LIKE 'ai.policy.%'") == [(1,)]
    assert _raw_rows("SELECT status, count(*) FROM tenant_aipola.ai_usage_log GROUP BY status ORDER BY status") == [
        ("ok", 2), ("refused", 2)]
    assert _raw_rows("SELECT count(*) FROM tenant_aipolb.ai_usage_log") == [(2,)]
    assert _raw_rows("SELECT count(*) FROM public.ai_usage_log WHERE org_id IN (%s, %s)", (org_a, org_b)) == [(0,)]

    # No organization context must be refused before contacting a provider.
    with pytest.raises(ai_policy.AIPolicyError) as unbound:
        call("launcher.api_trainer_ask")
    assert unbound.value.reason == "org_unbound"
    assert _raw_rows(
        "SELECT org_id, feature, status FROM public.ai_usage_log WHERE feature='launcher.api_trainer_ask'"
    ) == [(None, "launcher.api_trainer_ask", "refused")]

    with pg.tenant_context(org_a, "aipola", is_super_admin=False):
        ai_policy.save_policy(org_a, {"enabled": False})
        assert ai_client.get_capability_state().state == "disabled_by_policy"


def test_two_workers_cannot_reserve_the_same_ai_allowance_on_real_postgres(pg, monkeypatch):
    """The settings-row lock must serialize admission across PostgreSQL connections."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    import core.ai_policy as ai_policy

    pg.init_db()
    org = _make_org(pg, "aibudget")
    admin = pg.get_db_bypass_rls()
    try:
        reviewer = pg.insert_returning_id(
            admin,
            "INSERT INTO users (username, email, full_name, password_hash, org_id) "
            "VALUES ('aibudget_reviewer', 'aibudget_reviewer@example.test', 'Policy reviewer', 'x', %s)",
            (org,),
        )
        admin.commit()
    finally:
        admin.close()

    monkeypatch.setattr(ai_policy, "_RECORDING", True)
    with pg.tenant_context(org, "aibudget", is_super_admin=False):
        ai_policy.save_policy(
            org,
            {"enabled": True, "approval_confirmed": True, "providers": ["anthropic"],
             "categories": ["business"], "monthly_token_budget": 100},
            user_id=reviewer,
        )

    start = Barrier(2)

    def reserve():
        with pg.tenant_context(org, "aibudget", is_super_admin=False):
            start.wait(timeout=15)
            try:
                return ai_policy.authorize("aria.ask", provider="anthropic", reserve_tokens=100)
            except ai_policy.AIPolicyError as refusal:
                return refusal.reason

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(reserve) for _ in range(2)]
        outcomes = [future.result(timeout=30) for future in futures]

    assert sum(isinstance(outcome, ai_policy.Ticket) for outcome in outcomes) == 1
    assert [outcome for outcome in outcomes if isinstance(outcome, str)] == ["budget_exhausted"]
    assert _raw_rows(
        "SELECT status, count(*) FROM tenant_aibudget.ai_usage_log "
        "WHERE org_id=%s GROUP BY status ORDER BY status", (org,),
    ) == [("refused", 1), ("reserved", 1)]


# ── AI governance intake, inventory and workspace (G2) ───────────────────────

def _ai_governance_world(pg, slug, provision=True, author_role=None):
    """An organization with one unit, an author and two reviewers; returns (org, unit, users, personas).

    A provisioned organization keeps its data in its own schema, where users (a shared table) cannot be assigned a
    unit that only exists there; an unprovisioned one lives in the shared schema and its users do carry the unit."""
    from core import rbac
    author_role = author_role or rbac.COMPLIANCE_MGR

    org = _make_org(pg, slug, provision=provision)
    conn = pg.get_db_bypass_rls()
    try:
        unit = None
        if not provision:
            unit = pg.insert_returning_id(conn, "INSERT INTO business_units (name, is_active) VALUES ('AI unit', 1)", ())
        ids = {name: pg.insert_returning_id(
            conn, "INSERT INTO users (username, email, full_name, password_hash, org_id, business_unit_id) VALUES (%s, %s, %s, 'x', %s, %s)",
            (f"{slug}_{name}", f"{slug}_{name}@example.test", name, org, unit)) for name in ("author", "reviewer", "second")}
        for name, role in (("author", author_role), ("reviewer", rbac.DPO), ("second", rbac.DPO)):
            conn.execute("INSERT INTO user_roles (user_id, role_key) VALUES (%s, %s)", (ids[name], role))
        conn.commit()
    finally:
        conn.close()
    if provision:
        with pg.tenant_context(org, slug, is_super_admin=False):
            db = pg.get_db()
            try:
                unit = pg.insert_returning_id(db, "INSERT INTO business_units (name, is_active) VALUES ('AI unit', 1)", ())
                db.commit()
            finally:
                db.close()
    roles = {"author": author_role, "reviewer": rbac.DPO, "second": rbac.DPO}
    personas = {name: {"id": ids[name], "username": f"{slug}_{name}", "org_id": org, "business_unit_id": unit,
                       "is_super_admin": 0, "roles": [roles[name]]} for name in ids}
    return org, unit, ids, personas


def _grant_ai_reviewers_source_access(pg, ids, who):
    """Give requester and deciders the same source visibility for a comparable brief."""
    from core import rbac

    db = pg.get_db_bypass_rls()
    try:
        db.execute("INSERT INTO user_roles (user_id, role_key) VALUES (%s, %s)",
                   (ids["author"], rbac.DPO))
        who["author"]["roles"].append(rbac.DPO)
        for name in ("reviewer", "second"):
            db.execute("INSERT INTO user_roles (user_id, role_key) VALUES (%s, %s)",
                       (ids[name], rbac.COMPLIANCE_MGR))
            who[name]["roles"].append(rbac.COMPLIANCE_MGR)
        db.commit()
    finally:
        db.close()


_AI_GOOD = {"name": "PG summarizer", "purpose": "Summarize tickets", "deployment": "vendor_service", "provider_name": "Acme AI",
            "data_categories": ["internal"], "intended_users": "Agents", "affected_people": ["none"], "autonomy": "assist_only",
            "affects_decisions": False, "external_access": False}


def test_ai_intake_review_inventory_and_workspace_run_inside_a_tenant_on_real_postgres(pg):
    from modules.ai_governance import service, workspace
    from modules.ai_governance.service import ServiceError

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "aigov")
    author, reviewer = who["author"], who["reviewer"]
    for index in ("uq_ai_intake_idempotency", "uq_notifications_event_user"):  # the per-tenant migration made both
        assert _raw_rows("SELECT count(*) FROM pg_indexes WHERE schemaname = 'tenant_aigov' AND indexname = %s", (index,)) == [(1,)], index

    with pg.tenant_context(org, "aigov", is_super_admin=False):
        db = pg.get_db()
        try:
            first = service.create_draft(db, author, _AI_GOOD, idempotency_key="pg-form-1")
            db.commit()
            again = service.create_draft(db, author, _AI_GOOD, idempotency_key="pg-form-1")
            db.commit()
            assert first["created"] and again["created"] is False and again["intake"]["id"] == first["intake"]["id"]
            intake = first["intake"]

            saved = service.save_draft(db, author, intake["id"], {"purpose": "Summarize support tickets"}, intake["version"])
            db.commit()
            with pytest.raises(ServiceError) as stale:
                service.save_draft(db, author, intake["id"], {"purpose": "Lost"}, intake["version"])
            db.rollback()
            assert stale.value.status == 409
            sent = service.submit(db, author, intake["id"], saved["intake"]["version"])
            db.commit()
            assert sent["intake"]["status"] == "submitted"
            assert [r["id"] for r in service.review_queue(db, reviewer)] == [intake["id"]]
            with pytest.raises(ServiceError):
                service.get_intake(db, {**who["second"], "business_unit_id": None, "roles": [who["second"]["roles"][0]]}, intake["id"])
            db.rollback()
        finally:
            db.close()

    # Two reviewers accept the same request at the same moment: the second waits on the row, then finds the work done.
    import threading

    version = sent["intake"]["version"]
    held, release, outcomes = threading.Event(), threading.Event(), {}

    def accept(name, hold):
        with pg.tenant_context(org, "aigov", is_super_admin=False):
            conn = pg.get_db()
            try:
                result = service.approve(conn, who[name], intake["id"], version, new_application={"vendor_name": "Acme AI"})
                if hold:
                    held.set()
                    release.wait(15)
                conn.commit()
                outcomes[name] = result
            except Exception as exc:  # noqa: BLE001
                conn.rollback()
                outcomes[name] = exc
            finally:
                conn.close()

    first_thread = threading.Thread(target=accept, args=("reviewer", True))
    first_thread.start()
    assert held.wait(15), outcomes
    second_thread = threading.Thread(target=accept, args=("second", False))
    second_thread.start()
    second_thread.join(1.0)
    assert second_thread.is_alive(), "the second reviewer is waiting on the claimed row"
    release.set()
    first_thread.join(15)
    second_thread.join(15)
    won, lost = outcomes["reviewer"], outcomes["second"]
    assert not isinstance(won, Exception) and not isinstance(lost, Exception), outcomes
    assert won["created_application"] is True and lost.get("already") is True and lost["application_id"] == won["application_id"]
    assert _raw_rows("SELECT count(*) FROM tenant_aigov.applications WHERE name = 'PG summarizer'") == [(1,)]
    assert _raw_rows("SELECT count(*) FROM tenant_aigov.ai_use_profiles") == [(1,)]
    assert _raw_rows("SELECT status, application_id FROM tenant_aigov.ai_use_intake_requests") == [("approved", won["application_id"])]
    assert _raw_rows("SELECT count(*) FROM public.ai_use_intake_requests") == [(0,)], "requests live in the tenant's own schema"

    app = won["application_id"]
    with pg.tenant_context(org, "aigov", is_super_admin=False):
        db = pg.get_db()
        try:
            listed = workspace.list_systems(db, reviewer, q="summar", page_size=10)
            assert [i["name"] for i in listed["items"]] == ["PG summarizer"] and listed["total"] == 1
            assert workspace.list_systems(db, reviewer, q="%")["total"] == 0, "a wildcard is just a character"
            assert workspace.list_systems(db, reviewer, state="needs_action")["total"] == 0
            assert workspace.filter_choices(db, reviewer)["business_units"] == [{"id": unit, "name": "AI unit"}]
            shown = workspace.get_system(db, author, app)
            assert shown["profile"]["tier"] == "lower" and shown["application"]["hosting"] == "A vendor's AI service that we call"
            for tab in workspace.TABS:
                got = workspace.get_tab(db, reviewer, app, tab)
                assert got is not None and all(section["state"] != "unavailable" for section in got["sections"]), tab

            profile = service.get_profile(db, reviewer, app)
            edited = service.update_profile(db, reviewer, app, {"data_categories": ["personal"]}, profile["version"])
            db.commit()
            assert edited["profile"]["tier"] == "moderate" and edited["events"]
            adopted = service.adopt_tier(db, reviewer, app, "elevated", "Customer facing.", edited["profile"]["version"])
            db.commit()
            assert adopted["profile"]["tier"] == "elevated"
            retired = service.retire(db, reviewer, app, "Contract ended.")
            db.commit()
            assert workspace.list_systems(db, reviewer)["total"] == 0 and workspace.list_systems(db, reviewer, state="retired")["total"] == 1
            assert retired["events"]
        finally:
            db.close()
    assert _raw_rows("SELECT is_active, retired_reason FROM tenant_aigov.applications WHERE id = %s", (app,)) == [(0, "Contract ended.")]


def test_ai_use_notifications_are_sent_once_per_person_per_event_on_real_postgres(pg):
    import modules.ai_governance.handlers  # noqa: F401
    from core import events
    from modules.ai_governance import service

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "aigovn", provision=False)
    with pg.tenant_context(org, "public", is_super_admin=False):
        db = pg.get_db()
        try:
            created = service.create_draft(db, who["author"], _AI_GOOD)
            db.commit()
            row = created["intake"]
            sent = service.submit(db, who["author"], row["id"], row["version"])
            db.commit()
            service.deliver(sent)
            event = sent["events"][0]
        finally:
            db.close()
    told = lambda: _raw_rows(  # noqa: E731
        "SELECT user_id FROM public.notifications WHERE module = 'ai_governance' ORDER BY user_id")
    assert told() == sorted([(ids["reviewer"],), (ids["second"],)]), "both reviewers, not the author"

    conn = _raw_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.event_deliveries WHERE event_id = %s", (event,))
            cur.execute("UPDATE public.events SET status = 'pending' WHERE id = %s", (event,))
    finally:
        conn.close()
    with pg.tenant_context(org, "public", is_super_admin=False):
        events.deliver(event)
    assert told() == sorted([(ids["reviewer"],), (ids["second"],)]), "delivered again, told nobody twice"
    assert _raw_rows("SELECT count(*) FROM pg_indexes WHERE indexname = 'uq_notifications_event_user' AND schemaname = 'public'") == [(1,)]


def test_ai_guidance_controls_and_quality_checks_run_inside_a_tenant_on_real_postgres(pg):
    from core import rbac
    from modules.ai_governance import controls, guidance, quality, service

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "aiguide")
    reviewer = who["reviewer"]  # a DPO: no right to Operations risk
    owner = {**who["reviewer"], "roles": [rbac.RISK_OWNER]}  # a risk owner: reviews AI uses and reads AI management records
    assert _raw_rows("SELECT count(*) FROM pg_indexes WHERE schemaname = 'tenant_aiguide' "
                     "AND indexname = 'idx_ai_control_mappings_canonical'") == [(1,)]
    for table, column in (("ai_use_profiles", "material_changed_at"), ("ai_use_step_overrides", "fingerprint"),
                          ("ai_use_finding_dismissals", "expires_at"), ("ai_control_mappings", "canonical_control_id")):
        assert _raw_rows("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'tenant_aiguide' "
                         "AND table_name = %s AND column_name = %s", (table, column)) == [(1,)], (table, column)

    with pg.tenant_context(org, "aiguide", is_super_admin=False):
        db = pg.get_db()
        try:
            row = service.create_draft(db, who["author"], _AI_GOOD)["intake"]
            db.commit()
            sent = service.submit(db, who["author"], row["id"], row["version"])
            db.commit()
            app = service.approve(db, reviewer, row["id"], sent["intake"]["version"], new_application={"vendor_name": "Acme AI"})["application_id"]
            db.commit()

            # The checklist reads each owning module's own tables, scoped, inside the tenant's schema.
            steps = {s["key"]: s for s in guidance.get_checklist(db, reviewer, app)["steps"]}
            assert (steps["aiia"]["state"], steps["vendor"]["state"]) == ("not_started", "in_progress")
            assert steps["aims"]["state"] == "no_access" and steps["aiia"]["records"] == []
            db.execute("INSERT INTO sentinel_aiia (ref_number, title, application_id, business_unit_id, status) VALUES (%s, %s, %s, %s, 'completed')",
                       ("AIIA-PG-1", "PG impact", app, unit))
            db.commit()
            steps = {s["key"]: s for s in guidance.get_checklist(db, reviewer, app)["steps"]}
            assert steps["aiia"]["state"] == "complete" and steps["aiia"]["records"][0]["title"] == "AIIA-PG-1: PG impact"

            # A judgement is one row however often it is set again; the profile remembers when a covered fact changed.
            guidance.set_step_not_applicable(db, reviewer, app, "vendor", "Built by us under licence.")
            guidance.set_step_not_applicable(db, reviewer, app, "vendor", "Built by us under licence, reviewed again.")
            db.commit()
            assert db.execute("SELECT count(*), max(reason) FROM ai_use_step_overrides WHERE application_id = %s", (app,)).fetchone()[0] == 1
            profile = service.get_profile(db, reviewer, app)
            assert profile["material_changed_at"] is None
            service.update_profile(db, reviewer, app, {"deployment": "embedded_vendor"}, profile["version"])
            db.commit()
            changed = service.get_profile(db, reviewer, app)
            assert changed["material_changed_at"]
            vendor = next(s for s in guidance.get_checklist(db, reviewer, app)["steps"] if s["key"] == "vendor")
            assert vendor["override"]["out_of_date"] is True and vendor["effective"] == "required"
            guidance.clear_step_judgement(db, reviewer, app, "vendor")
            db.commit()

            # Quality checks: a finding, its dismissal as an upsert, and its reopening.
            db.execute("UPDATE applications SET owner_user_id = NULL WHERE id = %s", (app,))
            db.commit()
            key = f"owner_missing:application:{app}"
            found = {f["key"]: f for f in quality.evaluate(db, reviewer, app)["findings"]}
            assert key in found and found[key]["dismissed"] is None
            quality.dismiss(db, reviewer, app, key, "The owner is being named this week.", expires_at="2999-01-01")
            quality.dismiss(db, reviewer, app, key, "The owner is being named next week.")
            db.commit()
            assert db.execute("SELECT count(*) FROM ai_use_finding_dismissals WHERE application_id = %s", (app,)).fetchone()[0] == 1
            shown = {f["key"]: f for f in quality.evaluate(db, reviewer, app)["findings"]}[key]
            assert shown["dismissed"]["reason"] == "The owner is being named next week." and shown["dismissed"]["expires_at"] is None
            quality.reopen(db, reviewer, app, key)
            db.commit()
            assert {f["key"]: f for f in quality.evaluate(db, reviewer, app)["findings"]}[key]["dismissed"] is None

            # AI controls: the catalogue, the mapping (made once however often it is confirmed) and the proof held in the Vault.
            aims = pg.insert_returning_id(
                db, "INSERT INTO aims_assessments (ref, title, business_unit_id, application_id, status) VALUES (%s, %s, %s, %s, 'draft')",
                ("AIMS-PG-1", "PG management", unit, app))
            ai_control = pg.insert_returning_id(
                db, "INSERT INTO ai_control_catalogue (ref, title, business_unit_id) VALUES (%s, %s, %s)",
                ("AC-PG-1", "Human oversight of model output", unit))
            db.execute("INSERT INTO aims_risks (assessment_id, risk_description, catalogue_control_id, in_scope, implemented) VALUES (%s, %s, %s, 1, 1)",
                       (aims, "oversight", ai_control))
            canonical = pg.insert_returning_id(
                db, "INSERT INTO canonical_controls (ref, title, is_active) VALUES (%s, %s, 1)", ("CC-PG-1", "Human oversight of automated output"))
            evidence = pg.insert_returning_id(db, "INSERT INTO evidence_items (title, status, org_id, business_unit_id, version) "
                                                  "VALUES (%s, 'current', %s, %s, 2)", ("Oversight procedure", org, unit))
            db.execute("INSERT INTO evidence_links (evidence_id, module, entity_type, entity_id) VALUES (%s, 'grid', 'canonical_control', %s)",
                       (evidence, canonical))
            db.commit()

            assert [c["id"] for c in controls.search_canonical(db, owner, "OVERSIGHT")] == [canonical], "case does not matter"
            assert controls.search_canonical(db, owner, "%") == [] and controls.search_canonical(db, owner, "o") == []
            assert [c["id"] for c in controls.suggest_mappings(db, owner, ai_control)] == [canonical]
            assert controls.map_control(db, owner, ai_control, canonical)["created"] is True
            assert controls.map_control(db, owner, ai_control, canonical)["created"] is False
            db.commit()
            only = controls.use_controls(db, owner, app)
            assert len(only) == 1 and only[0]["mapped"] is True
            assert only[0]["proof"]["current"] == 1 and only[0]["proof"]["items"][0]["title"] == "Oversight procedure"
            assert controls.use_controls(db, reviewer, app) == [], "no right to Operations risk"
            controls.unmap_control(db, owner, ai_control, canonical)
            db.commit()
            assert controls.use_controls(db, owner, app)[0]["proof"]["current"] == 0
        finally:
            db.close()


def test_ai_assessments_run_inside_a_tenant_on_real_postgres(pg):
    from modules.ai_governance import assessments
    from modules.ai_governance.service import ServiceError

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "aiassess")
    dpo = who["reviewer"]
    assert _raw_rows("SELECT count(*) FROM pg_indexes WHERE schemaname = 'tenant_aiassess' AND indexname = 'idx_aiia_application'") == [(1,)]
    assert _raw_rows("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'tenant_aiassess' "
                     "AND table_name = 'sentinel_aiia' AND column_name = 'version'") == [(1,)]

    with pg.tenant_context(org, "aiassess", is_super_admin=False):
        db = pg.get_db()
        try:
            app = pg.insert_returning_id(db, "INSERT INTO applications (name, business_unit_id, is_active) VALUES (%s, %s, 1)", ("PG model", unit))
            db.commit()
            made = assessments.create_assessment(db, dpo, {
                "title": "PG assessment", "application_id": app, "status": "in_progress", "data_categories": ["Personal"],
                "impacts": [{"dimension_name": "Financial", "applicable": 1, "likelihood": 3, "impact": 4}]})
            db.commit()
            row = made["assessment"]
            assert row["business_unit_id"] == unit and row["application"]["name"] == "PG model" and row["overall_classification"]
            assert row["version"] == 1 and row["data_categories"] == ["Personal"] and made["events"] == []

            # The list joins the system through its own scope, filters in SQL and pages.
            listed = assessments.list_assessments(db, dpo, q="PG ASSESS", linked="any", status="in_progress", application_id=app)
            assert [i["id"] for i in listed["items"]] == [row["id"]] and listed["items"][0]["application"]["name"] == "PG model"
            assert assessments.list_assessments(db, dpo, q="%")["total"] == 0, "a wildcard is just a character"
            assert assessments.list_assessments(db, dpo, linked="none")["total"] == 0

            # A version check that holds in the database, and one event when it first completes.
            done = assessments.update_assessment(db, dpo, row["id"], {"status": "completed"}, 1)
            db.commit()
            assert done["assessment"]["version"] == 2 and len(done["events"]) == 1
            with pytest.raises(ServiceError) as stale:
                assessments.update_assessment(db, dpo, row["id"], {"title": "Lost"}, 1)
            db.rollback()
            assert stale.value.status == 409 and stale.value.extra["current_version"] == 2

            # Renaming a dimension carries its history; a collision changes nothing.
            dims = {d["name"]: d for d in assessments.list_dimensions(db, dpo)}
            assessments.save_dimensions(db, dpo, [{"id": dims["Financial"]["id"], "name": "Financial exposure", "order_idx": 1, "is_active": True}])
            db.commit()
            names = {i["dimension_name"]: i for i in assessments.get_assessment(db, dpo, row["id"])["impacts"]}
            assert names["Financial exposure"]["likelihood"] == 3 and "Financial" not in names
            with pytest.raises(ServiceError) as clash:
                assessments.save_dimensions(db, dpo, [{"id": dims["Operational"]["id"], "name": "financial exposure"}])
            db.rollback()
            assert clash.value.status == 409

            # The privacy pickers and the delete rule.
            db.execute("INSERT INTO sentinel_ropa (ref_number, processing_name, business_unit_id) VALUES ('ROPA-PG', 'Payroll run', %s)", (unit,))
            db.commit()
            assert [r["ref"] for r in assessments.link_options(db, dpo, "ropa", "PAYROLL")] == ["ROPA-PG"]
            approved = assessments.update_assessment(db, dpo, row["id"], {"status": "approved"}, 2)
            db.commit()
            with pytest.raises(ServiceError) as kept:
                assessments.delete_assessment(db, dpo, row["id"])
            db.rollback()
            assert kept.value.status == 409
            reopened = assessments.update_assessment(db, dpo, row["id"], {"status": "in_progress"}, approved["assessment"]["version"])
            db.commit()
            with pytest.raises(ServiceError) as kept_after_reopen:
                assessments.delete_assessment(db, dpo, row["id"])
            db.rollback()
            assert kept_after_reopen.value.status == 409
            assert reopened["assessment"]["status"] == "in_progress"
        finally:
            db.close()
    assert _raw_rows("SELECT count(*) FROM tenant_aiassess.sentinel_aiia") == [(1,)]
    assert _raw_rows("SELECT count(*) FROM tenant_aiassess.sentinel_aiia_impacts")[0][0] > 0


def test_ai_decisions_hold_one_open_request_and_one_winner_on_real_postgres(pg):
    import threading

    from modules.ai_governance import decisions, guidance, service
    from modules.ai_governance.service import ServiceError
    from modules.launcher import my_work_service

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "aidecide")
    _grant_ai_reviewers_source_access(pg, ids, who)
    author, reviewer, second = who["author"], who["reviewer"], who["second"]
    for index in ("uq_ai_decision_open", "idx_ai_decisions_application", "idx_ai_decision_conditions"):
        assert _raw_rows("SELECT count(*) FROM pg_indexes WHERE schemaname = 'tenant_aidecide' AND indexname = %s", (index,)) == [(1,)], index

    with pg.tenant_context(org, "aidecide", is_super_admin=False):
        db = pg.get_db()
        try:
            row = service.create_draft(db, author, _AI_GOOD)["intake"]
            db.commit()
            sent = service.submit(db, author, row["id"], row["version"])
            db.commit()
            app = service.approve(db, reviewer, row["id"], sent["intake"]["version"], new_application={"vendor_name": "Acme AI"})["application_id"]
            db.commit()
            guidance.set_step_not_applicable(db, reviewer, app, "vendor", "Built by us under licence.")
            db.commit()
        finally:
            db.close()

    # The same person asks twice at the same moment (a double click, a retry): one request opens, the other gets it back.
    gate, results = threading.Barrier(2), {}

    def ask(name, person):
        with pg.tenant_context(org, "aidecide", is_super_admin=False):
            conn = pg.get_db()
            try:
                gate.wait(10)
                done = decisions.request_decision(conn, person, app, f"ask {name}")
                conn.commit()
                results[name] = done
            except Exception as exc:  # noqa: BLE001
                conn.rollback()
                results[name] = exc
            finally:
                conn.close()

    threads = [threading.Thread(target=ask, args=("first", author)), threading.Thread(target=ask, args=("again", author))]
    [t.start() for t in threads]
    [t.join(20) for t in threads]
    assert not any(isinstance(r, Exception) for r in results.values()), results
    assert sorted(r["created"] for r in results.values()) == [False, True]
    assert len({r["decision"]["id"] for r in results.values()}) == 1
    assert _raw_rows("SELECT count(*) FROM tenant_aidecide.ai_use_decisions WHERE status = 'proposed'") == [(1,)]
    decision_id = results["first"]["decision"]["id"]

    # Two deciders sign at the same moment on the same brief: one wins, the other is told it was decided.
    with pg.tenant_context(org, "aidecide", is_super_admin=False):
        db = pg.get_db()
        try:
            brief = decisions.get_brief(db, reviewer, app)
            shown = brief["hash"]
            assert not brief["proposal_access_limited"]
            assert decisions.get_brief(db, second, app)["hash"] == shown, "both are shown the same facts"
            queue = decisions.list_queue(db, reviewer)
            assert [r["id"] for r in queue["requests"]] == [decision_id]
            items = my_work_service._ai_governance_work(db, reviewer, None)
            assert [i["entity_type"] for i in items] == ["ai_decision"]
        finally:
            db.close()

    held, release, outcomes = threading.Event(), threading.Event(), {}

    def sign(name, person, hold):
        with pg.tenant_context(org, "aidecide", is_super_admin=False):
            conn = pg.get_db()
            try:
                result = decisions.decide(conn, person, decision_id, "approve", rationale=f"Approved by {name}.",
                                          brief=shown, expected_version=1,
                                          override_reason=("Review gaps are documented in this test brief."
                                                           if brief["needs_override"] else None))
                if hold:
                    held.set()
                    release.wait(15)
                conn.commit()
                outcomes[name] = result
            except Exception as exc:  # noqa: BLE001
                conn.rollback()
                outcomes[name] = exc
            finally:
                conn.close()

    first = threading.Thread(target=sign, args=("reviewer", reviewer, True))
    first.start()
    assert held.wait(15)
    late = threading.Thread(target=sign, args=("second", second, False))
    late.start()
    late.join(1.0)
    assert late.is_alive(), "the second decider is waiting on the row the first has claimed"
    release.set()
    first.join(15)
    late.join(15)
    won, lost = outcomes["reviewer"], outcomes["second"]
    assert not isinstance(won, Exception) and won["decision"]["status"] == "approved"
    assert isinstance(lost, ServiceError) and lost.status == 409, outcomes
    assert _raw_rows("SELECT status, decided_by, version FROM tenant_aidecide.ai_use_decisions") == [("approved", ids["reviewer"], 2)]

    # The standing state and a covered change, read inside the tenant.
    with pg.tenant_context(org, "aidecide", is_super_admin=False):
        db = pg.get_db()
        try:
            assert decisions.get_decisions(db, author, app)["state"]["state"] == "approved"
            profile = service.get_profile(db, reviewer, app)
            service.update_profile(db, reviewer, app, {"purpose": "A changed purpose"}, profile["version"])
            db.commit()
            state = decisions.get_decisions(db, author, app)
            assert state["state"]["state"] == "needs_re_review" and state["latest"]["id"] == decision_id
            assert [r["application_id"] for r in decisions.list_queue(db, reviewer)["re_reviews"]] == [app]
            assert [i["entity_type"] for i in my_work_service._ai_governance_work(db, author, None)] == ["ai_re_review"]
        finally:
            db.close()


def test_ai_evaluations_regulation_and_monitoring_run_inside_a_tenant_on_real_postgres(pg):
    from modules.ai_governance import decisions, evaluations, guidance, monitoring, regulation, service

    run = {"name": "Citation check", "test_set_name": "aria-citations", "test_set_version": "v3", "rubric_version": "r2",
           "subject_version": "assistant 2026-09", "evaluator": "deterministic", "status": "completed",
           "started_at": "2026-10-01", "finished_at": "2026-10-01 10:30:00",
           "scores": {"citation_validity": 97.5, "no_match": 100}, "thresholds": {"citation_validity": 95}}

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "aimon")
    _grant_ai_reviewers_source_access(pg, ids, who)
    author, reviewer, second = who["author"], who["reviewer"], who["second"]
    for index in ("idx_ai_evaluation_application", "idx_ai_regulatory_queue"):
        assert _raw_rows("SELECT count(*) FROM pg_indexes WHERE schemaname = 'tenant_aimon' AND indexname = %s", (index,)) == [(1,)], index

    with pg.tenant_context(org, "aimon", is_super_admin=False):
        db = pg.get_db()
        try:
            row = service.create_draft(db, author, _AI_GOOD)["intake"]
            db.commit()
            sent = service.submit(db, author, row["id"], row["version"])
            db.commit()
            app = service.approve(db, reviewer, row["id"], sent["intake"]["version"], new_application={"vendor_name": "Acme AI"})["application_id"]
            db.commit()
            profile = service.get_profile(db, reviewer, app)
            service.update_profile(db, reviewer, app, {"jurisdictions": ["EU"]}, profile["version"])
            guidance.set_step_not_applicable(db, reviewer, app, "vendor", "Built by us under licence.")
            db.commit()

            # evaluation records: the reading is computed, the list orders and compares, a failure raises one event
            good = evaluations.record_run(db, reviewer, app, run)
            bad = evaluations.record_run(db, reviewer, app, {**run, "name": "Worse", "scores": {"citation_validity": 70, "no_match": 100},
                                                            "finished_at": "2026-10-05 09:00:00"})
            db.commit()
            assert (good["run"]["state"], bad["run"]["state"], len(bad["events"])) == ("passed", "failed", 1)
            listed = evaluations.list_runs(db, author, app)
            assert [r["name"] for r in listed["runs"]] == ["Worse", "Citation check"] and listed["comparison"]["dimensions"][0]["change"] == -27.5
            accepted = evaluations.review_run(db, reviewer, good["run"]["id"], "accepted", None, 1)
            db.commit()
            assert accepted["run"]["review_outcome"] == "accepted"

            # regulatory impact: candidates are proposed once, confirmed into one task
            db.execute("INSERT INTO regulatory_updates (framework_name, title, status, severity, effective_date) "
                       "VALUES ('EU AI Act', 'Guidance on prohibited practices', 'open', 'high', '2026-12-01')")
            db.commit()
            assert regulation.refresh(db, reviewer)["created"] == 1
            db.commit()
            assert regulation.refresh(db, reviewer)["created"] == 0
            db.commit()
            item = regulation.list_queue(db, reviewer)["items"][0]
            done = regulation.review(db, reviewer, item["id"], "confirm", "EU customers.", item["version"])
            db.commit()
            assert done["item"]["status"] == "confirmed" and len(done["events"]) == 1
            assert db.execute("SELECT COUNT(*) FROM task_board WHERE title LIKE 'Regulatory change%'").fetchone()[0] == 1

            # monitoring reads all of it, and a decision reopens on what was recorded after it was signed
            watched = monitoring.get_monitoring(db, reviewer, app)
            assert {"evaluations", "regulation"} <= set(watched["attention"])
            asked = decisions.request_decision(db, author, app, None)
            db.commit()
            brief = decisions.get_brief(db, second, app)
            assert not brief["proposal_access_limited"]
            signed = decisions.decide(db, second, asked["decision"]["id"], "approve", brief=brief["hash"],
                                      expected_version=1,
                                      override_reason=("Review gaps are documented in this test brief."
                                                       if brief["needs_override"] else None))
            db.commit()
            assert signed["decision"]["status"] == "approved"
            # what was recorded before the signing stands behind it; only what is recorded after reopens it
            db.execute("UPDATE ai_use_decisions SET decided_at = '2026-06-01 00:00:00' WHERE id = %s", (asked["decision"]["id"],))
            db.execute("UPDATE ai_evaluation_runs SET recorded_at = '2026-05-01 00:00:00'")
            db.execute("UPDATE ai_regulatory_impacts SET reviewed_at = '2026-05-01 00:00:00'")
            db.commit()
            assert decisions.get_decisions(db, author, app)["state"]["state"] == "approved"
            evaluations.record_run(db, reviewer, app, {**run, "name": "After signing", "scores": {"citation_validity": 60, "no_match": 100}})
            db.commit()
            reopened = decisions.get_decisions(db, author, app)["state"]
            assert reopened["state"] == "needs_re_review" and any("evaluation failed" in r for r in reopened["reasons"])
        finally:
            db.close()


def test_ai_review_pack_issue_open_revoke_and_issuer_right_on_real_postgres(pg, monkeypatch):
    from core import rbac
    from modules.aria import policy_references
    from modules.ai_governance import review_packs, service

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "aipack")
    shared = pg.get_db_bypass_rls()
    try:
        recipient_id = pg.insert_returning_id(
            shared, "INSERT INTO users (username, email, full_name, password_hash, org_id) VALUES (%s, %s, %s, 'x', %s)",
            ("aipack_auditor", "aipack_auditor@example.test", "Pack auditor", org))
        shared.execute("INSERT INTO user_roles (user_id, role_key) VALUES (%s, %s)", (recipient_id, rbac.EXTERNAL_AUDITOR))
        outsider_id = pg.insert_returning_id(
            shared, "INSERT INTO users (username, email, full_name, password_hash, org_id) VALUES (%s, %s, %s, 'x', %s)",
            ("aipack_employee", "aipack_employee@example.test", "Other employee", org))
        shared.execute("INSERT INTO user_roles (user_id, role_key) VALUES (%s, %s)", (outsider_id, rbac.EMPLOYEE))
        shared.commit()
    finally:
        shared.close()
    recipient = {"id": recipient_id, "username": "aipack_auditor", "org_id": org, "business_unit_id": None,
                 "is_super_admin": 0, "roles": [rbac.EXTERNAL_AUDITOR]}
    outsider = {"id": outsider_id, "username": "aipack_employee", "org_id": org, "business_unit_id": None,
                "is_super_admin": 0, "roles": [rbac.EMPLOYEE]}
    assert _raw_rows("SELECT count(*) FROM pg_indexes WHERE schemaname = 'tenant_aipack' "
                     "AND indexname = 'idx_ai_pack_recipient'") == [(1,)]
    with pg.tenant_context(org, "aipack", is_super_admin=False):
        db = pg.get_db()
        try:
            draft = service.create_draft(db, who["author"], _AI_GOOD)["intake"]
            db.commit()
            sent = service.submit(db, who["author"], draft["id"], draft["version"])
            db.commit()
            app = service.approve(db, who["reviewer"], draft["id"], sent["intake"]["version"],
                                  new_application={"vendor_name": "Acme AI"})["application_id"]
            # This fixture cannot persist a tenant-only unit id in shared users. Keep the use
            # organization wide so the reloaded issuer has the same scope as their session.
            db.execute("UPDATE applications SET business_unit_id = NULL WHERE id = %s", (app,))
            doc_id = pg.insert_returning_id(db, "INSERT INTO aria_documents (doc_id, framework, title, org_id, status) "
                                            "VALUES (%s, %s, %s, %s, %s)",
                                            ("PG-POL-1", "AI", "AI use policy", org, "Approved"))
            db.commit()
            monkeypatch.setattr(policy_references, "resolve_policy_references", lambda *_args, **_kw: [
                {"title": "AI use policy", "version": "1.0", "version_id": 101,
                 "evidence_id": 301, "file_hash": "a" * 64, "anchor": "section 4",
                 "approval": "external_verified"}])
            opts = {"name": "PG AI review", "recipient_id": recipient_id, "expires_days": 14}
            shown = review_packs.preview(db, who["reviewer"], app, opts)
            assert shown["problems"] == {} and shown["recipient"]["id"] == recipient_id
            made = review_packs.issue(db, who["reviewer"], app, opts, shown["hash"])
            db.commit()
            pack_id = made["pack"]["id"]
            pack_row = db.execute("SELECT * FROM ai_review_packs WHERE id = %s", (pack_id,)).fetchone()
            assert review_packs._issuer_problem(db, pack_row) is None, review_packs._issuer_problem(db, pack_row)
            assert review_packs.alert_policy_replacement(db, org_id=org, document_id=doc_id,
                                                         old_version_id=101, new_version_id=102) == 1
            assert review_packs.alert_policy_replacement(db, org_id=org, document_id=doc_id,
                                                         old_version_id=101, new_version_id=102) == 0
            db.commit()
            assert db.execute("SELECT COUNT(*) FROM notifications WHERE title = 'Review pack source changed' "
                              "AND user_id = %s", (ids["reviewer"],)).fetchone()[0] == 1
            assert review_packs.list_mine(db, recipient)["packs"][0]["id"] == pack_id
            opened = review_packs.open_pack(db, recipient, pack_id)
            db.commit()
            assert opened["manifest"]["hash"] == made["pack"]["hash"]
            assert review_packs.access_history(db, who["reviewer"], pack_id)["events"][0]["action"] == "viewed"
            assert review_packs.open_pack(db, outsider, pack_id)["http"] == 404
            db.commit()
            revoked = review_packs.revoke(db, who["reviewer"], pack_id, "Audit ended", made["pack"]["version"])
            db.commit()
            assert revoked["pack"]["state"] == "revoked"
            assert review_packs.list_mine(db, recipient)["packs"] == []
            assert review_packs.open_pack(db, recipient, pack_id)["http"] == 404
            db.commit()

            again = review_packs.preview(db, who["reviewer"], app, opts)
            other = review_packs.issue(db, who["reviewer"], app, opts, again["hash"])["pack"]["id"]
            db.commit()
            db.execute("DELETE FROM user_roles WHERE user_id = %s", (ids["reviewer"],))
            db.execute("INSERT INTO user_roles (user_id, role_key) VALUES (%s, %s)", (ids["reviewer"], rbac.EMPLOYEE))
            db.commit()
            assert review_packs.list_mine(db, recipient)["packs"] == []
            assert review_packs.open_pack(db, recipient, other)["http"] == 404
            db.commit()
        finally:
            db.close()
    assert _raw_rows("SELECT count(*) FROM tenant_aipack.ai_review_packs") == [(2,)]
    assert _raw_rows("SELECT count(*) FROM public.ai_review_packs") == [(0,)]


def test_ai_forms_import_review_desk_and_responses_run_inside_a_tenant_on_real_postgres(pg):
    import threading

    from modules.ai_governance import (decisions, external_responses, guidance, import_rules, imports, monitoring, outstanding,
                                       overview, precedents, questions, service)

    headers = [g["question"] for g in import_rules.FIELD_GUIDE if g["target"] != "response_id"]
    by_question = {g["question"]: g["target"] for g in import_rules.FIELD_GUIDE}

    def export_of(**changes):
        values = {"name": "Imported helper", "purpose": "Summarize support tickets", "requester_name": "Pat Requester",
                  "requester_email": "pat@outside.example", "requester_organization": "Support", "provider_name": "Acme AI",
                  "deployment": "A vendor's AI service that we call", "intended_users": "Support agents",
                  "data_categories": "Internal business information", "affects_decisions": "No", "target_launch": "2026-12-01"}
        values.update(changes)
        lines = [",".join(f'"{h}"' for h in headers),
                 ",".join('"' + str(values.get(by_question[h], "")).replace('"', '""') + '"' for h in headers)]
        return "\r\n".join(lines).encode("utf-8")

    def preview(db, person, **changes):
        done = imports.preview(db, person, data=export_of(**changes), filename="responses.csv", source_system="google_forms",
                               form_name="AI use intake")
        db.commit()
        return done["batch"]

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "aidesk")
    author, reviewer, second = who["author"], who["reviewer"], who["second"]
    assert _raw_rows("SELECT count(*) FROM pg_indexes WHERE schemaname = 'tenant_aidesk' AND indexname = 'uq_ai_intake_source'") == [(1,)]
    for table in ("ai_import_batches", "ai_precedent_verdicts", "ai_request_questions", "ai_external_responses"):
        assert _raw_rows("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'tenant_aidesk' "
                         "AND table_name = %s", (table,)) == [(1,)], table

    with pg.tenant_context(org, "aidesk", is_super_admin=False):
        db = pg.get_db()
        try:
            # A preview creates nothing; confirming creates one draft authored by the importer, with the owner the specialist chose.
            first = preview(db, reviewer)
            assert first["rows"][0]["outcome"] == "new"
            assert db.execute("SELECT COUNT(*) FROM ai_use_intake_requests").fetchone()[0] == 0
            made = imports.confirm(db, reviewer, first["id"], first["version"], {"2": {"owner_user_id": author["id"]}})
            db.commit()
            assert made["summary"]["created"] == 1 and len(made["created"]) == 1
            request_id = made["created"][0]["intake_id"]

            # The same export again is a duplicate and creates nothing.
            again = preview(db, reviewer)
            assert again["rows"][0]["outcome"] == "duplicate"
            nothing = imports.confirm(db, reviewer, again["id"], again["version"])
            db.commit()
            assert nothing["summary"]["duplicates"] == 1 and nothing["created"] == []
            assert db.execute("SELECT COUNT(*) FROM ai_use_intake_requests").fetchone()[0] == 1

            # A correction is a new revision and supersedes the undecided draft; the earlier request is never edited.
            fixed = preview(db, reviewer, purpose="Summarize and route support tickets")
            assert fixed["rows"][0]["outcome"] == "revision"
            revised = imports.confirm(db, reviewer, fixed["id"], fixed["version"], {"2": {"owner_user_id": author["id"]}})
            db.commit()
            assert revised["summary"]["revised"] == 1
            assert [r[0] for r in db.execute("SELECT status FROM ai_use_intake_requests ORDER BY id").fetchall()] == ["superseded", "draft"]
            request_id = revised["created"][0]["intake_id"]
        finally:
            db.close()

    # Two specialists confirm previews of the same new response at the same moment: one request, and neither gets an error.
    with pg.tenant_context(org, "aidesk", is_super_admin=False):
        db = pg.get_db()
        try:
            left, right = preview(db, reviewer, name="Raced helper"), preview(db, second, name="Raced helper")
        finally:
            db.close()
    gate, results = threading.Barrier(2), {}

    def confirm_raced(name, person, batch):
        with pg.tenant_context(org, "aidesk", is_super_admin=False):
            conn = pg.get_db()
            try:
                gate.wait(10)
                results[name] = imports.confirm(conn, person, batch["id"], batch["version"])
                conn.commit()
            except Exception as exc:  # noqa: BLE001
                conn.rollback()
                results[name] = exc
            finally:
                conn.close()

    threads = [threading.Thread(target=confirm_raced, args=("left", reviewer, left)),
               threading.Thread(target=confirm_raced, args=("right", second, right))]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert not any(isinstance(r, Exception) for r in results.values()), results
    assert sorted(r["summary"]["created"] for r in results.values()) == [0, 1]
    assert sorted(r["summary"]["duplicates"] for r in results.values()) == [0, 1]
    assert _raw_rows("SELECT count(*) FROM tenant_aidesk.ai_use_intake_requests WHERE source_kind = 'import' "
                     "AND status != 'superseded'") == [(2,)]

    with pg.tenant_context(org, "aidesk", is_super_admin=False):
        db = pg.get_db()
        try:
            # Questions for a requester with no account: a request with an open one is waiting, and answering ends the wait.
            sent = service.submit(db, reviewer, request_id, db.execute(
                "SELECT version FROM ai_use_intake_requests WHERE id = %s", (request_id,)).fetchone()[0])
            db.commit()
            assert sent["intake"]["status"] == "submitted"
            asked = questions.ask(db, second, request_id, ["Which vendor contract covers this?"])
            db.commit()
            assert service.review_count(db, second, "waiting") == 1 and questions.waiting_ids(db, second) == [request_id]
            assert "1. Which vendor contract covers this?" in questions.export_text(db, second, request_id)["text"]
            questions.answer(db, second, asked["questions"][0]["id"], "Contract ACME-2026.", "Email from Pat", 1)
            db.commit()
            assert service.review_count(db, second, "waiting") == 0

            accepted = service.approve(db, second, request_id, sent["intake"]["version"], new_application={})
            db.commit()
            app = accepted["application_id"]
            twin = service.create_draft(db, author, {**_AI_GOOD, "name": "Imported helper pilot", "provider_name": "Acme AI",
                                                      "purpose": "Summarize support tickets"})["intake"]
            db.commit()
            twin_sent = service.submit(db, author, twin["id"], twin["version"])
            db.commit()
            twin_app = service.approve(db, second, twin["id"], twin_sent["intake"]["version"], new_application={})["application_id"]
            db.commit()

            # Precedents: a similar use is a candidate until a specialist says what it is, and that links nothing.
            found = precedents.for_use(db, second, app)
            assert [c["id"] for c in found["bands"]["possible_match"]] == [twin_app], found["bands"]
            precedents.set_verdict(db, second, "application", app, twin_app, "related", "Same vendor, another team.")
            db.commit()
            again_found = precedents.for_use(db, second, app)
            assert [c["id"] for c in again_found["bands"]["related_precedent"]] == [twin_app]
            assert again_found["bands"]["related_precedent"][0]["verdict"]["verdict"] == "related"

            # Outstanding items read every source inside the tenant; none may come back unreadable.
            left_to_do = outstanding.get_outstanding(db, second, app)
            assert left_to_do["unavailable"] == [] and left_to_do["ready_for_decision"] is False
            assert {line["key"] for line in left_to_do["lines"]} >= {"facts", "owner", "evaluation", "oversight", "decision"}

            # The specialist views read in the tenant and none of their cards is an unreadable source.
            home = overview.get_overview(db, second)
            assert home["cards"] and all(card["state"] != "unavailable" for card in home["cards"]), home["cards"]
            watched = monitoring.get_portfolio(db, second)
            assert watched["state"] == "measured" and {row["application_id"] for row in watched["uses"]} >= {app, twin_app}

            # A response rests on a signed decision: drafted by one person, approved by another, frozen, exported, recorded as sent.
            guidance.set_step_not_applicable(db, second, app, "vendor", "Built by us under licence.")
            db.commit()
            asked_decision = decisions.request_decision(db, reviewer, app, None)
            db.commit()
            brief = decisions.get_brief(db, second, app)
            signed = decisions.decide(
                db, second, asked_decision["decision"]["id"], "approve", rationale="Approved.", brief=brief["hash"], expected_version=1,
                override_reason="The remaining reviews are booked for next month." if brief["needs_override"] else None)
            db.commit()
            assert signed["decision"]["status"] == "approved"

            listed = external_responses.list_for_use(db, reviewer, app)
            assert listed["can_draft"] is True and listed["responses"] == []
            drafted = external_responses.create_draft(db, reviewer, app)
            db.commit()
            draft = drafted["response"]
            assert draft["requester"]["name"] == "Pat Requester" and draft["outcome"] == "approved" and draft["revision"] == 1
            edited = external_responses.update_draft(
                db, reviewer, draft["id"], {"summary": "Approved for the support team.", "response_date": "2026-10-20"}, draft["version"])
            db.commit()
            with pytest.raises(service.ServiceError) as same_person:
                external_responses.approve(db, reviewer, draft["id"], edited["response"]["version"])
            db.rollback()
            assert same_person.value.status in (403, 409)
            approved = external_responses.approve(db, second, draft["id"], edited["response"]["version"])
            db.commit()
            assert approved["response"]["status"] == "approved" and len(approved["response"]["content_hash"]) == 64
            pdf = external_responses.export(db, second, draft["id"], "pdf")
            db.commit()
            assert pdf["body"][:4] == b"%PDF"
            current = external_responses.get_response(db, second, draft["id"])["response"]
            assert current["status"] == "exported" and current["export_count"] == 1
            sent_now = external_responses.mark_sent(db, second, draft["id"], "2026-10-21", "Email to the requester", None, current["version"])
            db.commit()
            assert sent_now["response"]["status"] == "sent" and sent_now["response"]["sent_channel"] == "Email to the requester"
            assert external_responses.list_for_use(db, reviewer, app)["responses"][0]["stands"] is True
        finally:
            db.close()

    assert _raw_rows("SELECT status, export_count FROM tenant_aidesk.ai_external_responses") == [("sent", 1)]
    assert _raw_rows("SELECT count(*) FROM tenant_aidesk.ai_precedent_verdicts") == [(1,)]
    for table in ("ai_import_batches", "ai_precedent_verdicts", "ai_request_questions", "ai_external_responses"):
        assert _raw_rows(f"SELECT count(*) FROM public.{table}") == [(0,)], table


def test_evidence_proof_review_versions_and_library_run_inside_a_tenant_on_real_postgres(pg, monkeypatch):
    import asyncio
    import json
    import types

    import core.middleware as middleware
    import modules.evidence.routes as ev
    from modules.evidence import proof

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "evproof")
    attacher, reviewer, second = who["author"], who["reviewer"], who["second"]
    for column in ("review_status", "reviewed_by", "reviewed_at", "review_note", "carried_from_link_id"):
        assert _raw_rows("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'tenant_evproof' "
                         "AND table_name = 'evidence_links' AND column_name = %s", (column,)) == [(1,)], column
    for column in ("owner_user_id", "review_due_date", "period_start", "period_end"):
        assert _raw_rows("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'tenant_evproof' "
                         "AND table_name = 'evidence_items' AND column_name = %s", (column,)) == [(1,)], column

    async def current_user(request):
        return request.state.user

    monkeypatch.setattr(middleware, "get_current_user", current_user)

    def call(handler, user, *args, **query):
        request = types.SimpleNamespace(state=types.SimpleNamespace(user=user), url=types.SimpleNamespace(path="/x"),
                                        query_params=query)
        return json.loads(asyncio.run(handler(request, *args)).body)

    with pg.tenant_context(org, "evproof", is_super_admin=False):
        db = pg.get_db()
        try:
            def risk(title, business_unit=None):
                return pg.insert_returning_id(db, "INSERT INTO erm_enterprise_risks (title, business_unit_id) VALUES (%s, %s)",
                                              (title, business_unit))

            def item(title, **more):
                fields = {"title": title, "org_id": org, "uploaded_by": ids["author"], "owner_user_id": ids["author"],
                          "status": "current", **more}
                return pg.insert_returning_id(
                    db, f"INSERT INTO evidence_items ({', '.join(fields)}) VALUES ({', '.join(['%s'] * len(fields))})",
                    tuple(fields.values()))

            def link(evidence_id, target, status=None, by=None):
                return pg.insert_returning_id(
                    db, "INSERT INTO evidence_links (evidence_id, module, entity_type, entity_id, linked_by, review_status) "
                        "VALUES (%s, 'erm', 'risk', %s, %s, %s)", (evidence_id, target, by or ids["author"], status))

            claim_a, claim_b, claim_c = risk("PG claim A"), risk("PG claim B"), risk("PG claim C")
            report = item("PG signed test report")
            waiting = link(report, claim_a)
            replaced = item("PG replaced report", status="superseded")
            link(replaced, claim_b, status="accepted")
            lapsed = item("PG lapsed report", expiry_date="2020-01-01")
            link(lapsed, claim_c, status="accepted")
            unfiled = item("PG unfiled report", review_due_date=proof.today())
            db.commit()

            # A reviewer accepts; someone with no right to review cannot; a stale view is told so.
            with pytest.raises(proof.ReviewError) as own:
                proof.review_link(db, attacher, waiting, "accepted")
            db.rollback()
            assert own.value.status == 403
            done = proof.review_link(db, reviewer, waiting, "accepted", "Covers the period.", expected_status="pending")
            db.commit()
            assert done["link"]["review_status"] == "accepted"
            with pytest.raises(proof.ReviewError) as stale:
                proof.review_link(db, second, waiting, "returned", "No.", expected_status="pending")
            db.rollback()
            assert stale.value.status == 409 and stale.value.extra["status_now"] == "accepted"

            # The three measures count the same claims differently, on this engine.
            cov = call(ev.api_evidence_coverage, reviewer)
            entity = next(e for e in cov["erm"]["entities"] if e["type"] == "risk")
            assert (entity["total"], entity["linked"], entity["current"], entity["accepted"]) == (3, 3, 1, 1), entity

            # The library: a row says its state and claims; the work views and stats agree.
            listed = call(ev.api_evidence_list, reviewer)
            rows = {r["title"]: r for r in listed["items"]}
            assert rows["PG signed test report"]["state"]["key"] == "accepted"
            assert rows["PG signed test report"]["claims"][0]["title"] == "PG claim A"
            assert rows["PG lapsed report"]["state"]["key"] == "expired"
            assert rows["PG unfiled report"]["state"]["key"] == "needs_filing" and rows["PG unfiled report"]["review_due"] is True
            assert "PG replaced report" not in rows, "a replaced version is not in the default list"
            stats = call(ev.api_evidence_stats, reviewer)
            for view, key in (("needs_filing", "needs_filing"), ("review_due", "review_due"), ("recent", "recently_updated"),
                              ("for_review", "for_review")):
                assert call(ev.api_evidence_list, reviewer, view=view)["total"] == stats[key], view
            assert stats["needs_filing"] == 1 and stats["review_due"] == 1

            # The inspector and Find evidence run their SQL on this engine too.
            from modules.evidence import inspector
            assert "expired_in_use" in {f["rule"] for f in inspector.inspect(db, reviewer)["findings"]}
            ask = types.SimpleNamespace(state=types.SimpleNamespace(user=reviewer), url=types.SimpleNamespace(path="/x"),
                                        query_params={})

            async def question():
                return {"question": "expired report", "use_ai": False}
            ask.json = question
            answer = json.loads(asyncio.run(ev.api_evidence_find(ask)).body)
            assert answer["mode"] == "rules" and [r["title"] for r in answer["results"]] == ["PG lapsed report"]

            # The person who attached a file or link is not its reviewer, even holding the right to review.
            own_file = item("PG reviewer's own file", uploaded_by=ids["reviewer"])
            own_link = link(own_file, risk("PG claim D"), by=ids["reviewer"])
            db.commit()
            with pytest.raises(proof.ReviewError) as same:
                proof.review_link(db, reviewer, own_link, "accepted")
            db.rollback()
            assert same.value.status == 403

            # A new version proposes its links and never inherits the verdict.
            newer = item("PG signed test report v2", version=2, parent_id=report)
            db.execute("UPDATE evidence_items SET status = 'superseded' WHERE id = %s", (report,))
            carried = proof.carry_forward(db, reviewer, report, newer)
            db.commit()
            assert carried == {"considered": 1, "carried": 1, "not_carried": 0}
            row = db.execute("SELECT review_status, carried_from_link_id FROM evidence_links WHERE evidence_id = %s", (newer,)).fetchone()
            assert (row["review_status"], row["carried_from_link_id"]) == (None, waiting)
            seen = proof.impact(db, reviewer, newer)
            assert seen["summary"] == {"claims": 1, "proposed": 1, "awaiting_review": 1, "accepted_again": 0, "not_carried": 0}
            assert [(c["title"], c["was"], c["now"]) for c in seen["claims"]] == [("PG claim A", "accepted", "pending")]

            # A decision on a collection request is the same verdict, written on this engine too.
            request_row = {"evidence_id": unfiled, "module": "erm", "entity_type": "risk", "entity_id": str(claim_c),
                           "assignee_id": ids["author"]}
            made = proof.record_request_decision(db, request_row, reviewer, True, "Accepted for the request.")
            db.commit()
            verdict = db.execute("SELECT review_status, reviewed_by, linked_by FROM evidence_links WHERE id = %s", (made,)).fetchone()
            assert (verdict["review_status"], verdict["reviewed_by"], verdict["linked_by"]) == ("accepted", ids["reviewer"], ids["author"])
        finally:
            db.close()
    assert _raw_rows("SELECT count(*) FROM public.evidence_links WHERE carried_from_link_id IS NOT NULL") == [(0,)]


def test_change_signals_and_the_connected_view_run_inside_a_tenant_on_real_postgres(pg):
    from modules.governance import change_signals, entity360
    from modules.sentinel import data_service as sentinel

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "chsig")
    reviewer = who["reviewer"]
    for table in ("change_signals", "change_signal_targets"):
        assert _raw_rows("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'tenant_chsig' "
                         "AND table_name = %s", (table,)) == [(1,)], table

    with pg.tenant_context(org, "chsig", is_super_admin=False):
        db = pg.get_db()
        try:
            app = pg.insert_returning_id(
                db, "INSERT INTO applications (name, business_unit_id, criticality, hosting, owner_user_id, is_active) "
                    "VALUES ('PG app', %s, 'medium', 'saas', %s, 1)", (unit, ids["author"]))
            process = pg.insert_returning_id(
                db, "INSERT INTO business_processes (name, business_unit_id, criticality, is_active) VALUES ('PG process', %s, 'high', 1)",
                (unit,))
            vendor = pg.insert_returning_id(db, "INSERT INTO sentinel_vendors (name, risk_level) VALUES ('PG vendor', 'medium')", ())
            for target, relationship in ((("governance", "process", process), "supports"), (("sentinel", "vendor", vendor), "provided_by")):
                db.execute("INSERT INTO cross_module_links (source_module, source_type, source_id, target_module, target_type, "
                           "target_id, relationship, provenance, status) VALUES ('governance', 'application', %s, %s, %s, %s, %s, "
                           "'manual', 'confirmed')", (app, target[0], target[1], target[2], relationship))
            db.commit()

            before = {"name": "PG app", "criticality": "medium", "hosting": "saas"}
            after = {"name": "PG app", "criticality": "critical", "hosting": "saas"}
            signal = change_signals.publish_application_change(db, app, before, after)
            db.commit()
            assert signal is not None
            assert change_signals.publish_application_change(db, app, before, after) is None, "the same change is one signal"
            db.commit()

            seen = change_signals.list_open(db, reviewer)
            assert {e["target"]["title"] for e in seen} == {"PG process", "PG vendor"}
            assert all(e["source"]["title"] == "PG app" and e["can_review"] for e in seen)
            confirmed = change_signals.decide(db, reviewer, next(e["id"] for e in seen if e["target"]["title"] == "PG process"),
                                              "confirmed", "Recovery targets may not hold.")
            db.commit()
            assert confirmed["task_id"]
            dismissed = change_signals.decide(db, reviewer, next(e["id"] for e in seen if e["target"]["title"] == "PG vendor"),
                                              "dismissed", "Provider unchanged.")
            db.commit()
            assert dismissed["status"] == "dismissed" and change_signals.list_open(db, reviewer) == []

            view = entity360.get_connected(db, reviewer, "governance", "application", app)
            assert view["entity"]["title"] == "PG app" and view["unavailable"] == []
            assert {i["title"] for s in view["connections"] for i in s["items"]} == {"PG process", "PG vendor"}
            assert len(view["changes"]["items"]) == 2

            # a vendor edited through its own module's data service tells the application that is provided by it
            sentinel.update_vendor(vendor, {"risk_level": "high"})
            vendor_signal = db.execute("SELECT change_kind, source_module, source_id FROM change_signals "
                                       "WHERE change_kind = 'vendor_changed'").fetchone()
            assert (vendor_signal["change_kind"], vendor_signal["source_module"], vendor_signal["source_id"]) == (
                "vendor_changed", "sentinel", vendor)
            assert [e["target"]["title"] for e in change_signals.list_open(db, reviewer)] == ["PG app"]
        finally:
            db.close()
    assert _raw_rows("SELECT count(*) FROM public.change_signals") == [(0,)]


def test_retained_ai_literacy_history_and_platform_feature_notes_use_their_postgres_schemas(pg):
    from datetime import timedelta
    from core import rbac
    from core.ai_policy import FEATURES
    from core.timeutils import utcnow
    from modules.ai_governance import platform_features
    from modules.ai_governance import platform_evaluations

    pg.init_db()
    org, _unit, ids, who = _ai_governance_world(pg, "g6bc", author_role=rbac.EMPLOYEE)
    feature = next(iter(FEATURES))
    assert _raw_rows("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'tenant_g6bc' "
                     "AND table_name = 'platform_ai_features'") == [(0,)]
    assert _raw_rows("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' "
                     "AND table_name = 'platform_ai_features'") == [(1,)]
    assert _raw_rows("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'tenant_g6bc' "
                     "AND table_name = 'platform_ai_evaluation_runs'") == [(0,)]
    assert _raw_rows("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' "
                     "AND table_name = 'platform_ai_evaluation_runs'") == [(1,)]

    with pg.tenant_context(org, "g6bc", is_super_admin=False):
        db = pg.get_db()
        try:
            # The staff-facing workflow is retired. Historical completions still
            # need a tenant-local home after an upgrade, without reviving its API.
            course_id = pg.insert_returning_id(db,
                "INSERT INTO ai_literacy_courses (title, created_by) VALUES (%s, %s)",
                ("Historical course", who["reviewer"]["id"]))
            db.execute("INSERT INTO ai_literacy_completions "
                       "(course_id, user_id, course_version, score, outcome, completed_at) "
                       "VALUES (%s, %s, 1, 100, 'passed', %s)",
                       (course_id, who["author"]["id"], utcnow().isoformat()))
            db.commit()
            db.execute("INSERT INTO ai_usage_log (org_id, feature, status) VALUES (%s, %s, 'ok')", (org, feature))
            db.commit()
        finally:
            db.close()

    shared = pg.get_db_bypass_rls()
    try:
        operator_id = pg.insert_returning_id(shared,
            "INSERT INTO users (username, email, full_name, password_hash, is_super_admin) "
            "VALUES ('g6bc_operator', 'g6bc_operator@example.test', 'Operator', 'x', 1)", ())
        shared.execute("INSERT INTO user_roles (user_id, role_key) VALUES (%s, %s)",
                       (operator_id, rbac.SUPER_ADMIN))
        shared.commit()
        operator = {"id": operator_id, "is_super_admin": 1, "roles": [rbac.SUPER_ADMIN],
                    "org_id": None, "business_unit_id": None}
        due = (utcnow().date() + timedelta(days=30)).isoformat()
        saved = platform_features.save_notes(shared, operator, feature, {
            "owner": "Platform team", "provider_note": "Provider note",
            "known_limitations": "Check output", "incident_path": "Contact security",
            "deployment": "in_service", "review_due": due,
        }, 0)
        shared.commit()
        assert saved["version"] == 1
        listed = platform_features.list_features(shared, operator)
        row = next(item for item in listed["items"] if item["key"] == feature)
        assert row["owner"] == "Platform team"
        assert row["usage"]["successful"] == 1
        assert platform_features.mark_reviewed(shared, operator, feature, 1)["version"] == 2
        check = platform_evaluations.run(shared, operator, "aria.ask")["run"]
        assert check["status"] == "passed" and check["checks_total"] == 5
        assert platform_evaluations.list_runs(shared, operator, "aria.ask")["runs"][0]["id"] == check["id"]
        shared.commit()
    finally:
        shared.close()
    assert _raw_rows("SELECT count(*) FROM tenant_g6bc.ai_literacy_completions") == [(1,)]
    assert _raw_rows("SELECT count(*) FROM public.platform_ai_features") == [(1,)]
    assert _raw_rows("SELECT count(*) FROM public.platform_ai_evaluation_runs") == [(1,)]


def test_g7_oversight_versions_are_tenant_scoped_on_real_postgres(pg):
    from modules.ai_governance import oversight
    from modules.ai_governance.service import ServiceError

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "g7oversight")
    shared = pg.get_db_bypass_rls()
    try:
        # Users are shared, while the unit belongs to the provisioned tenant schema.
        shared.execute("UPDATE users SET business_unit_id = %s WHERE id IN (%s, %s, %s)",
                       (unit, ids["author"], ids["reviewer"], ids["second"]))
        shared.commit()
    finally:
        shared.close()
    with pg.tenant_context(org, "g7oversight", is_super_admin=False):
        db = pg.get_db()
        try:
            other_unit = pg.insert_returning_id(db,
                "INSERT INTO business_units (name, is_active) VALUES ('Other AI unit', 1)", ())
            app = pg.insert_returning_id(db,
                "INSERT INTO applications (name, business_unit_id, is_active) VALUES ('G7 use', %s, 1)", (unit,))
            hidden_app = pg.insert_returning_id(db,
                "INSERT INTO applications (name, business_unit_id, is_active) VALUES ('Hidden G7 use', %s, 1)",
                (other_unit,))
            db.execute("INSERT INTO ai_use_profiles (application_id, version) VALUES (%s, 1)", (app,))
            db.execute("INSERT INTO ai_use_profiles (application_id, version) VALUES (%s, 1)", (hidden_app,))
            db.commit()
            with pytest.raises(ServiceError) as hidden:
                oversight.get_arrangement(db, who["reviewer"], hidden_app, "operation")
            assert hidden.value.status == 404
            saved = oversight.save_arrangement(db, who["reviewer"], app, "operation", {
                "responsible_user_id": ids["author"],
                "monitoring_method": "Review outputs daily",
                "intervention_method": "Reject a bad output",
                "stop_procedure": "Disable the use",
                "escalation_path": "Notify the incident owner",
            }, 0)["oversight"]
            db.commit()
            assert saved["current"]["version"] == 1
            reviewed = oversight.review_arrangement(db, who["second"], app, "operation", 1)["oversight"]
            db.commit()
            assert reviewed["current"]["status"] == "reviewed"
        finally:
            db.close()
    assert _raw_rows("SELECT count(*) FROM tenant_g7oversight.ai_oversight_versions") == [(1,)]
    assert _raw_rows("SELECT count(*) FROM public.ai_oversight_versions") == [(0,)]


def test_email_outbox_and_the_scheduled_mail_jobs_run_inside_each_tenant_on_real_postgres(pg, monkeypatch):
    """email_outbox is a platform table of every tenant schema. The scheduled jobs visit each organization, ask for one
    message per action, and the worker sends it from that schema with the recipient checked at the moment of sending.
    A bare connection (no tenant bound) would have seen none of the organization's findings."""
    from datetime import timedelta

    from core import email as mail
    from core import email_outbox as outbox
    from core.timeutils import utcnow
    from modules.grid import scheduler as grid

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "mailorg")
    assert _raw_rows("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'tenant_mailorg' "
                     "AND table_name = 'email_outbox'") == [(1,)]
    conn = pg.get_db_bypass_rls()
    try:
        conn.execute("INSERT INTO user_roles (user_id, role_key) VALUES (%s, 'audit_lead')", (ids["second"],))
        conn.commit()
    finally:
        conn.close()

    today = utcnow().date()
    with pg.tenant_context(org, "mailorg", is_super_admin=False):
        db = pg.get_db()
        try:
            audit = pg.insert_returning_id(db, "INSERT INTO grid_audits (name, lead_id) VALUES ('Audit', %s)", (ids["reviewer"],))
            nc = pg.insert_returning_id(
                db, "INSERT INTO grid_non_conformances (audit_id, title, status, assigned_to, response_deadline, cap_status) "
                    "VALUES (%s, 'Private finding title', 'open', %s, %s, 'Open')",
                (audit, ids["second"], (today + timedelta(days=2)).isoformat()))
            db.commit()
        finally:
            db.close()

    grid.process_nc_deadline_reminders()
    grid.process_nc_deadline_reminders()
    rows = _raw_rows("SELECT template_key, recipient_user_id, source_id, status, fields_json "
                     "FROM tenant_mailorg.email_outbox")
    assert len(rows) == 1, "two runs ask for the one message"
    assert rows[0][:4] == ("audit.deadline", ids["second"], nc, "queued")
    assert "Private finding title" not in rows[0][4]
    assert _raw_rows("SELECT count(*) FROM public.email_outbox") == [(0,)], "asked for in the tenant, not the shared schema"

    sent = []

    def accepted(**kwargs):
        sent.append(kwargs)
        return {"status": mail.STATUS_ACCEPTED, "ok": True, "provider": "fake"}

    monkeypatch.setattr(mail, "send_email", accepted)
    monkeypatch.setenv("APP_URL", "https://app.themisiq.net")
    totals = outbox.deliver_all_tenants()
    assert totals.get(outbox.ACCEPTED) == 1, totals
    assert [m["to"] for m in sent] == ["mailorg_second@example.test"]
    assert f"https://app.themisiq.net/grid/?open=nc:{nc}" in sent[0]["body_text"]
    assert _raw_rows("SELECT status, attempts, provider FROM tenant_mailorg.email_outbox") == [("provider_accepted", 1, "fake")]
    assert outbox.deliver_all_tenants().get("examined", 0) == 0, "delivered once"


def test_the_predictive_trace_and_the_team_view_run_inside_a_tenant_on_real_postgres(pg):
    """The trace of a prediction (the collection queries that now keep record ids, the notes table, the lookup of the
    records) and a manager's team view (the unit tree, the people, each person's assigned work) use PostgreSQL syntax
    and a tenant schema."""
    import json
    from datetime import timedelta

    from core import predictive_risk as pr
    from core import rbac
    from core.timeutils import utcnow
    from modules.launcher import my_work_service, predictive_trace

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "traceorg", author_role=rbac.EMPLOYEE)
    assert _raw_rows("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'tenant_traceorg' "
                     "AND table_name = 'ai_risk_prediction_notes'") == [(1,)]
    shared = pg.get_db_bypass_rls()
    try:
        # Users are shared, while the unit belongs to the provisioned tenant schema.
        shared.execute("UPDATE users SET business_unit_id = %s WHERE id IN (%s, %s, %s)",
                       (unit, ids["author"], ids["reviewer"], ids["second"]))
        shared.commit()
    finally:
        shared.close()

    today = utcnow().date()
    admin = {"id": ids["reviewer"], "username": "traceorg_reviewer", "full_name": "reviewer", "org_id": org,
             "business_unit_id": None, "is_super_admin": 1, "roles": ["super_admin"]}
    manager = {**who["reviewer"], "full_name": "reviewer"}

    def part(out, key):
        return next(s for s in out["signals"] if s["key"] == key)

    with pg.tenant_context(org, "traceorg", is_super_admin=False):
        db = pg.get_db()
        try:
            breach = pg.insert_returning_id(
                db, "INSERT INTO sentinel_breaches (ref_number, title, severity, status, discovery_date, business_unit_id) "
                    "VALUES ('BR-PG', 'PG breach', 'critical', 'open', %s, %s)", (today.isoformat(), unit))
            audit = pg.insert_returning_id(
                db, "INSERT INTO grid_audits (name, business_unit_id) VALUES ('PG audit', %s)", (unit,))
            finding = pg.insert_returning_id(
                db, "INSERT INTO grid_non_conformances (audit_id, title, severity, status) "
                    "VALUES (%s, 'PG finding', 'critical', 'open')", (audit,))
            exercise = pg.insert_returning_id(
                db, "INSERT INTO bcm_exercises (title, status, scheduled_date, business_unit_id) "
                    "VALUES ('PG exercise', 'completed', %s, %s)", ((today - timedelta(days=30)).isoformat(), unit))
            event = pg.insert_returning_id(
                db, "INSERT INTO orm_events (title, is_recurring, business_unit_id) VALUES ('PG event', 1, %s)", (unit,))
            framework = pg.insert_returning_id(db, "INSERT INTO frameworks (name) VALUES ('PG framework')", ())
            control = pg.insert_returning_id(
                db, "INSERT INTO controls (framework_id, ref, name, status) VALUES (%s, 'PG-1', 'PG control', 'Not Started')",
                (framework,))
            db.execute("INSERT INTO erm_risk_appetite (category, max_score) VALUES ('cyber', 6)")
            db.execute("INSERT INTO erm_enterprise_risks (title, category, likelihood, impact, status) "
                       "VALUES ('PG cyber risk', 'cyber', 4, 4, 'open')")
            db.commit()

            metrics = pr.collect_telemetry(db)
            trace = metrics["trace"]
            assert trace["breaches"]["count"] == 1 and [r["id"] for r in trace["breaches"]["records"]] == [breach]
            assert [r["id"] for r in trace["non_conformances"]["records"]] == [finding]
            assert [r["id"] for r in trace["bcm_staleness"]["records"]] == [exercise]
            assert [r["id"] for r in trace["orm_recurring"]["records"]] == [event]
            assert trace["compliance_gap"]["count"] == 1 and [r["id"] for r in trace["compliance_gap"]["records"]] == [control]
            assert trace["appetite_breaches"]["categories"] == ["cyber"]

            result = pr.compute_delta_p(metrics)
            prediction = pg.insert_returning_id(
                db, "INSERT INTO ai_risk_predictions (delta_p, delta_cyber, delta_operational, delta_compliance, "
                    "confidence, risk_level, telemetry_json, contributions_json) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (result["delta_p"], result["delta_cyber"], result["delta_operational"], result["delta_compliance"],
                 result["confidence"], result["risk_level"], json.dumps(metrics),
                 json.dumps(result["signal_contributions"])))
            db.commit()

            out = predictive_trace.build(db, admin, prediction)
            assert out["traceable"] is True and out["delta_p"] == result["delta_p"]
            assert [r["title"] for r in part(out, "breaches")["records"]] == ["PG breach"]
            assert [r["title"] for r in part(out, "non_conformances")["records"]] == ["PG finding"]
            assert [r["title"] for r in part(out, "compliance_gap")["records"]] == ["PG control"]

            predictive_trace.add_dispute(db, admin, prediction, "breaches", "Recovered the same day.")
            db.commit()
            again = predictive_trace.build(db, admin, prediction)
            assert [n["body"] for n in part(again, "breaches")["disputes"]] == ["Recovered the same day."]

            # the team view: the reviewer heads the unit, the author has a task that is overdue
            db.execute("UPDATE business_units SET head_user_id = %s WHERE id = %s", (ids["reviewer"], unit))
            task = pg.insert_returning_id(
                db, "INSERT INTO task_board (title, status, priority, due_date, assigned_to, created_by, business_unit_id) "
                    "VALUES ('PG late task', 'todo', 'high', %s, %s, %s, %s)",
                ((today - timedelta(days=4)).isoformat(), ids["author"], ids["author"], unit))
            db.commit()
        finally:
            db.close()

        team = my_work_service.get_team_work(manager)
        assert team["is_manager"] is True and [u["name"] for u in team["units"]] == ["AI unit"]
        by_name = {m["name"]: m for m in team["members"]}
        assert sorted(by_name) == ["author", "second"], "not the manager, and only the people of the unit"
        assert by_name["author"]["counts"]["overdue"] == 1
        assert [(i["title"], i["link"]) for i in by_name["author"]["overdue"]] == [
            ("PG late task", f"/tasks?open={task}")]
        assert by_name["second"]["counts"]["overdue"] == 0
        assert my_work_service.get_team_work(who["author"])["is_manager"] is False

    assert _raw_rows("SELECT count(*) FROM tenant_traceorg.ai_risk_prediction_notes") == [(1,)]
    assert _raw_rows("SELECT count(*) FROM public.ai_risk_prediction_notes") == [(0,)]


def test_bcm_incident_acknowledgement_and_escalation_run_inside_a_tenant_on_real_postgres(pg):
    """The four clock columns exist in a tenant schema; the job claims an overdue incident once, tells the BCM manager
    who can open it in the app and by critical email from that schema, and an acknowledged incident is left alone."""
    from datetime import timedelta

    from core.timeutils import utcnow
    from modules.bcm import data_service as ds
    from modules.bcm import escalation

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "bcmesc")
    columns = {r[0] for r in _raw_rows(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'tenant_bcmesc' "
        "AND table_name = 'bcm_incidents'")}
    assert {"ack_due_at", "acknowledged_at", "acknowledged_by", "escalated_at"} <= columns

    shared = pg.get_db_bypass_rls()
    try:
        shared.execute("INSERT INTO user_roles (user_id, role_key) VALUES (%s, 'bcm_manager')", (ids["second"],))
        shared.execute("UPDATE users SET business_unit_id = %s WHERE id = %s", (unit, ids["second"]))
        shared.commit()
    finally:
        shared.close()

    with pg.tenant_context(org, "bcmesc", is_super_admin=False):
        waiting = ds.create_incident({"title": "Plant room flooded", "description": "x", "severity": "critical",
                                      "business_unit_id": unit}, actor_id=ids["author"])
        acked = ds.create_incident({"title": "Badge system down", "description": "x", "severity": "critical",
                                    "business_unit_id": unit, "commander_user_id": ids["reviewer"]},
                                   actor_id=ids["reviewer"])
        db = pg.get_db()
        try:
            row = db.execute("SELECT ack_due_at, acknowledged_at FROM bcm_incidents WHERE id = %s", (waiting,)).fetchone()
            assert row["ack_due_at"] and row["acknowledged_at"] is None
            assert db.execute("SELECT acknowledged_by FROM bcm_incidents WHERE id = %s",
                              (acked,)).fetchone()["acknowledged_by"] == ids["reviewer"], "named themselves"

            later = utcnow() + timedelta(minutes=16)
            assert escalation.escalate_due(db, org, now=later) == 1
            assert escalation.escalate_due(db, org, now=later + timedelta(minutes=5)) == 0, "once"
            assert db.execute("SELECT escalated_at FROM bcm_incidents WHERE id = %s",
                              (waiting,)).fetchone()["escalated_at"]
        finally:
            db.close()
        assert ds.acknowledge_incident(waiting, ids["second"]) == "recorded"
        assert ds.acknowledge_incident(waiting, ids["second"]) == "already"

    assert _raw_rows("SELECT user_id, module FROM tenant_bcmesc.notifications WHERE module = 'bcm'") == [
        (ids["second"], "bcm")]
    rows = _raw_rows("SELECT template_key, recipient_user_id, priority, source_id FROM tenant_bcmesc.email_outbox")
    assert rows == [("bcm.escalation", ids["second"], "critical", waiting)]
    assert _raw_rows("SELECT count(*) FROM public.email_outbox") == [(0,)]
    # the escalation wrote one note to the timeline; the acknowledgement note belongs to the route, which was not called
    assert _raw_rows("SELECT count(*) FROM tenant_bcmesc.bcm_incident_updates WHERE incident_id = %s", (waiting,)) == [(1,)]


def test_outbox_purge_send_budget_and_task_hand_over_mail_run_inside_a_tenant_on_real_postgres(pg, monkeypatch):
    """The purge deletes ended deliveries older than the retention from the tenant schema and nothing that waits; the
    budget holds ordinary mail and lets critical mail through; a task handed to someone is told from that schema."""
    from datetime import timedelta

    from core import email as mail
    from core import email_outbox as outbox
    from core.timeutils import utcnow
    from modules.launcher.task_service import tell_new_assignee

    pg.init_db()
    org, unit, ids, who = _ai_governance_world(pg, "hardpack")
    monkeypatch.setattr(mail, "send_email", lambda **kw: {"status": mail.STATUS_ACCEPTED, "ok": True, "provider": "fake"})
    monkeypatch.setenv("APP_URL", "https://app.themisiq.net")

    with pg.tenant_context(org, "hardpack", is_super_admin=False):
        db = pg.get_db()
        try:
            task = pg.insert_returning_id(
                db, "INSERT INTO task_board (title, status, assigned_to, created_by, due_date) "
                    "VALUES ('Hand over', 'todo', %s, %s, '2026-12-01')", (ids["author"], ids["author"]))
            other = pg.insert_returning_id(
                db, "INSERT INTO task_board (title, status, assigned_to, created_by) VALUES ('Second', 'todo', %s, %s)",
                (ids["author"], ids["author"]))
            db.commit()

            # a hand over: one task is a task message, a group is one batch message, the person who did it is not told
            tell_new_assignee(db, [task], ids["reviewer"], ids["author"])
            tell_new_assignee(db, [task, other], ids["second"], ids["author"])
            tell_new_assignee(db, [task], ids["author"], ids["author"])
            queued = db.execute(
                "SELECT template_key, recipient_user_id FROM email_outbox ORDER BY id").fetchall()
            assert [(r["template_key"], r["recipient_user_id"]) for r in queued] == [
                ("action.assigned", ids["reviewer"]), ("tasks.assigned", ids["second"])]

            # settle the two hand over messages: the second person's batch is sent, and the first is not, because that
            # task is still its author's (the outbox checks that again at sending)
            settled = outbox.deliver_due(db, budget={"n": 100}, limit=50)
            assert settled[outbox.ACCEPTED] == 1 and settled[outbox.SUPPRESSED] == 1

            # the budget: 3 ordinary messages with a budget of 2, then a critical one that is not held
            for n in range(3):
                outbox.enqueue(db, "tasks.assigned", recipient_user_id=ids["reviewer"], org_id=org, route="/tasks",
                               fields={"count": n + 2}, source=("platform", "task_batch", 700 + n),
                               purpose=f"batch{n}")
            db.commit()
            budget = {"n": 2}
            first = outbox.deliver_due(db, budget=budget, limit=50)
            assert first[outbox.ACCEPTED] == 2 and budget["n"] == 0
            outbox.enqueue(db, "tasks.assigned", recipient_user_id=ids["reviewer"], org_id=org, route="/tasks",
                           fields={"count": 9}, source=("platform", "task_batch", 799), purpose="urgent",
                           priority="critical")
            db.commit()
            assert outbox.deliver_due(db, budget=budget, limit=50)[outbox.ACCEPTED] == 1
            assert db.execute("SELECT COUNT(*) FROM email_outbox WHERE status = 'queued'").fetchone()[0] == 1

            # the purge: an ended delivery from long ago goes, an old one that is still waiting stays
            old = (utcnow() - timedelta(days=outbox.RETENTION_DAYS + 3)).strftime("%Y-%m-%d %H:%M:%S")
            ended = db.execute("SELECT id FROM email_outbox WHERE status = 'provider_accepted' ORDER BY id").fetchone()["id"]
            waiting = db.execute("SELECT id FROM email_outbox WHERE status = 'queued' ORDER BY id").fetchone()["id"]
            db.execute("UPDATE email_outbox SET created_at = %s WHERE id IN (%s, %s)", (old, ended, waiting))
            db.commit()
            assert outbox.purge_old(db) == 1
            db.commit()
            assert db.execute("SELECT COUNT(*) FROM email_outbox WHERE id = %s", (ended,)).fetchone()[0] == 0
            assert db.execute("SELECT COUNT(*) FROM email_outbox WHERE id = %s", (waiting,)).fetchone()[0] == 1
        finally:
            db.close()
    assert _raw_rows("SELECT count(*) FROM public.email_outbox") == [(0,)], "all of it in the tenant schema"


# ── Scenario Studio (plans/2026-10-scenario-studio) ──

def test_scenario_studio_runs_on_real_postgres(pg, monkeypatch):
    """The new scenario columns exist and the studio's reads and writes parse on PostgreSQL: type, owner, review date,
    shock provenance, the impact with a baseline that has no stored residual, the headline, the unit scoped candidate
    picker, the related record registration and the owner's review in My Work."""
    from modules.erm import scenario_support as sup
    from modules.erm import scenarios as sv
    from modules.governance.entity_scope import describe_record
    from modules.launcher import my_work_service

    pg.init_db()
    for module in (sv, sup):
        monkeypatch.setattr(module, "get_db", pg.get_db_bypass_rls)
    db = pg.get_db_bypass_rls()
    try:
        user_id = pg.insert_returning_id(
            db, "INSERT INTO users (username, email, full_name, password_hash, is_active) "
                "VALUES ('studio_pg', 'studio_pg@x.com', 'Studio PG', 'x', 1)", ())
        unit_a = pg.insert_returning_id(db, "INSERT INTO business_units (name, is_active) VALUES ('Unit A', 1)", ())
        unit_b = pg.insert_returning_id(db, "INSERT INTO business_units (name, is_active) VALUES ('Unit B', 1)", ())
        mine = pg.insert_returning_id(
            db, "INSERT INTO erm_enterprise_risks (title, status, likelihood, impact, category, business_unit_id) "
                "VALUES ('Mine', 'open', 2, 3, 'cyber', %s)", (unit_a,))
        theirs = pg.insert_returning_id(
            db, "INSERT INTO erm_enterprise_risks (title, status, likelihood, impact, category, business_unit_id) "
                "VALUES ('Theirs', 'open', 2, 3, 'cyber', %s)", (unit_b,))
        db.commit()
        admin = {"id": user_id, "business_unit_id": None, "is_super_admin": True, "roles": ["super_admin"]}
        scoped = {"id": user_id, "business_unit_id": unit_a, "is_super_admin": False, "roles": ["risk_owner"]}

        sid = sv.create_scenario({"title": "PG scenario", "scenario_type": "Cyber attack", "owner_id": user_id,
                                  "review_date": "2027-01-31", "business_unit_id": unit_a}, admin)
        got = sv.get_scenario(sid)
        assert (got["scenario_type"], got["owner_id"], got["review_date"]) == ("Cyber attack", user_id, "2027-01-31")

        sv.add_scenario_link(sid, "risk", mine, {"likelihood_override": 5, "source": "ai", "reason": "history"}, admin)
        impact = sv.compute_scenario_impact(sid)
        row = impact["per_risk"][0]
        assert row["baseline"]["rrr"] is not None and row["scenario"]["irr"] > row["baseline"]["irr"]
        assert "get worse" in sup.headline(impact)["sentence"]
        assert sv.list_scenario_links(sid)[0]["delta"]["source"] == "ai"

        assert [r["id"] for r in sup.candidates("risk", scoped)] == [mine]
        assert {r["id"] for r in sup.candidates("risk", admin)} == {mine, theirs}
        assert sup.context(sid, admin)["orm_events"]["count"] == 0

        assert describe_record(db, ("erm", "scenario"), sid, admin)["title"] == "PG scenario"
        owner = {"id": user_id, "org_id": None, "business_unit_id": None, "is_super_admin": True, "roles": ["super_admin"]}
        items = my_work_service._erm_scenarios(db, owner, None)
        assert [i["entity_id"] for i in items] == [sid] and items[0]["due_date"] == "2027-01-31"
    finally:
        db.close()


# ── Sentinel DPIA form fields (ported from the DPIA form fork) ──



def test_the_dpia_form_fields_and_the_due_date_column_run_on_real_postgres(pg):
    """The four things the DPIA form sends (description, owner, due date, mitigations) are stored and read back on
    PostgreSQL. due_date is a nullable text column in the public schema and in a tenant schema; a DPIA saved before the
    column existed comes through the upgrade untouched with no due date, and starting again changes nothing."""
    import modules.sentinel.data_service as sentinel_ds

    pg.init_db()
    _make_org(pg, "dpiaform")
    schemas = ("public", "tenant_dpiaform")

    def due_date_column(schema):
        return _raw_rows(
            "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = 'sentinel_dpias' AND column_name = 'due_date'", (schema,))

    for schema in schemas:
        assert due_date_column(schema) == [("text", "YES", None)], schema

    typed = {"description": "Scoring of customers for credit limits", "owner": "Privacy office, T. Moyo",
             "due_date": "2026-11-30", "mitigations": "Scores are pseudonymised and access is reviewed every quarter"}
    changed = {"description": "Scoring for credit and card limits", "owner": "Data protection officer",
               "due_date": "2027-02-01", "mitigations": "A person reviews every refusal"}
    read = lambda row: {field: row[field] for field in typed}  # noqa: E731

    dpia_id = sentinel_ds.create_dpia({"title": "Credit scoring", **typed})
    assert read(sentinel_ds.get_dpia(dpia_id)) == typed
    sentinel_ds.update_dpia(dpia_id, dict(changed))
    assert read(sentinel_ds.get_dpia(dpia_id)) == changed
    assert read(next(row for row in sentinel_ds.list_dpias() if row["id"] == dpia_id)) == changed
    sentinel_ds.update_dpia(dpia_id, {"due_date": ""})
    assert sentinel_ds.get_dpia(dpia_id)["due_date"] is None
    assert _raw_rows("SELECT due_date FROM public.sentinel_dpias WHERE id = %s", (dpia_id,)) == [(None,)]

    # the database as it was before the column: an old DPIA in each schema
    old = {}
    for schema in schemas:
        _pg_one(f"ALTER TABLE {schema}.sentinel_dpias DROP COLUMN due_date")
        assert due_date_column(schema) == [], schema
        old[schema] = _pg_one(
            f"INSERT INTO {schema}.sentinel_dpias (ref_number, title, status, owner, mitigations) "
            "VALUES (%s, 'Old DPIA', 'in_progress', 'Legal', 'Existing measures') RETURNING id", (f"DPIA-OLD-{schema}",))
    for _ in range(2):  # the second start finds nothing to do
        pg.init_db()
        for schema, row_id in old.items():
            assert due_date_column(schema) == [("text", "YES", None)], schema
            assert _raw_rows(
                f"SELECT due_date, title, status, owner, mitigations FROM {schema}.sentinel_dpias WHERE id = %s",
                (row_id,)) == [(None, "Old DPIA", "in_progress", "Legal", "Existing measures")], schema
    assert _raw_rows("SELECT count(*) FROM tenant_dpiaform.sentinel_dpias") == [(1,)]


def test_a_group_dpo_reviews_from_the_parent_and_notice_is_deemed_on_real_postgres(pg):
    """The parent-side review update passes row level security as an ordinary role; a sibling cannot touch the edge."""
    from modules.evidence import group_documents as group

    pg.init_db()
    parent = _make_org(pg, "group_parent_notice", provision=False)
    child = _make_org(pg, "group_child_notice", provision=False)
    sibling = _make_org(pg, "group_sibling_notice", provision=False)
    setup = pg.get_db_bypass_rls()
    try:
        relation = setup.execute(
            "INSERT INTO public.org_relationships (parent_org_id,child_org_id,purpose,review_due_at,created_at) "
            "VALUES (%s,%s,'Group review','2099-01-01T00:00:00','2020-01-01 00:00:00') RETURNING id",
            (parent, child)).fetchone()["id"]
        dpo = pg.insert_returning_id(setup,
            "INSERT INTO public.users (org_id,username,email,full_name,password_hash,is_active) "
            "VALUES (%s,'group_dpo_pg','group_dpo_pg@example.invalid','Group DPO','x',1)", (parent,))
        setup.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '" + _RLS_PROBE_ROLE + "') THEN "
            "CREATE ROLE " + _RLS_PROBE_ROLE + " NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$")
        setup.execute("GRANT USAGE ON SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.execute("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.commit()
    finally:
        setup.close()
    actor = {"id": dpo, "org_id": parent, "roles": ["dpo"], "is_super_admin": False, "business_unit_id": None}
    with pg.tenant_context(parent, "public", is_super_admin=False):
        conn = pg.get_db()
        try:
            _become_restricted(conn)
            group.record_relationship_decision(conn, actor, relation, "privacy")
            group.record_relationship_decision(conn, actor, relation, "legal")
            conn.commit()
        finally:
            _release_role(conn)
    with pg.tenant_context(sibling, "public", is_super_admin=False):
        conn = pg.get_db()
        try:
            _become_restricted(conn)
            assert conn.execute("UPDATE public.org_relationships SET notice_deemed_at='x' WHERE id=%s RETURNING id",
                                (relation,)).fetchone() is None
            conn.commit()
        finally:
            _release_role(conn)
    with pg.tenant_context(parent, "public", is_super_admin=True):
        conn = pg.get_db()
        try:
            platform = {"id": dpo, "org_id": parent, "roles": ["super_admin"], "is_super_admin": True}
            assert group.deem_notice(conn, platform, relation)["status"] == "active"
            conn.commit()
        finally:
            conn.close()
    check = pg.get_db_bypass_rls()
    try:
        row = check.execute("SELECT status, child_ack_by, notice_deemed_at, privacy_review_by, legal_review_by "
                            "FROM public.org_relationships WHERE id=%s", (relation,)).fetchone()
    finally:
        check.close()
    assert (row["status"], row["child_ack_by"], row["privacy_review_by"], row["legal_review_by"]) == ("active", None, dpo, dpo)
    assert row["notice_deemed_at"]


def test_group_figures_publish_and_row_level_security_on_real_postgres(pg):
    """A tenant publishes its own Command Centre figures from its own schema; the parent of an active relationship
    reads its child's rows, a sibling reads none, a child never reads its parent's, and nobody can rewrite history."""
    import psycopg2
    from modules.governance import group_figures as gf

    pg.init_db()
    parent = _make_org(pg, "fig_parent_pg")
    child = _make_org(pg, "fig_child_pg")
    sibling = _make_org(pg, "fig_sibling_pg")
    setup = pg.get_db_bypass_rls()
    try:
        setup.execute(
            "INSERT INTO public.org_relationships (parent_org_id,child_org_id,status,purpose,child_ack_by,"
            "privacy_review_by,legal_review_by,terms_json,review_due_at) "
            "VALUES (%s,%s,'active','Group',1,2,3,%s,'2099-01-01T00:00:00')",
            (parent, child, __import__("json").dumps({"figure_measures": list(gf.PUBLISHABLE)})))
        setup.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '" + _RLS_PROBE_ROLE + "') THEN "
            "CREATE ROLE " + _RLS_PROBE_ROLE + " NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$")
        setup.execute("GRANT USAGE ON SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.execute("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.commit()
    finally:
        setup.close()
    # The builders run on PostgreSQL inside each tenant schema.
    written = {org: gf.publish_tenant(org, slug) for org, slug in (
        (parent, "fig_parent_pg"), (child, "fig_child_pg"), (sibling, "fig_sibling_pg"))}
    assert all(n > 5 for n in written.values()), written

    def visible(org, where=""):
        with pg.tenant_context(org, "public", is_super_admin=False):
            conn = pg.get_db()
            try:
                _become_restricted(conn)
                rows = conn.execute("SELECT DISTINCT source_org_id FROM public.group_figure_snapshots " + where).fetchall()
                return sorted(r["source_org_id"] for r in rows)
            finally:
                _release_role(conn)
    assert visible(parent) == sorted([parent, child]), "the parent reads itself and its child"
    assert visible(child) == [child], "a child never reads its parent's rows"
    assert visible(sibling) == [sibling], "a sibling reads only itself"
    # No tenant can write another's rows, rewrite history or delete it.
    with pg.tenant_context(child, "public", is_super_admin=False):
        conn = pg.get_db()
        try:
            _become_restricted(conn)
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                conn.execute("INSERT INTO public.group_figure_snapshots (source_org_id,measure_key,state,value,"
                             "method_version,as_of,content_hash) VALUES (%s,'cc.open_breaches','measured',0,'x','x','x')",
                             (parent,))
            conn.rollback()
            assert conn.execute("UPDATE public.group_figure_snapshots SET value=-1 WHERE source_org_id=%s", (child,)).rowcount == 0
            assert conn.execute("DELETE FROM public.group_figure_snapshots WHERE source_org_id=%s", (child,)).rowcount == 0
            conn.commit()
        finally:
            _release_role(conn)
    check = pg.get_db_bypass_rls()
    try:
        assert check.execute("SELECT COUNT(*) FROM public.group_figure_snapshots WHERE source_org_id=%s AND value=-1",
                             (child,)).fetchone()[0] == 0
    finally:
        check.close()


def test_group_band_restatement_and_lineage_row_level_security_on_real_postgres(pg):
    """The banded score is readable by the parent and by each subsidiary of an active relationship, but a subsidiary
    reads only its own viewer row and never the exact mean or cohort. Lineage and restatements belong to their source."""
    import psycopg2
    from modules.governance import group_band as gb

    pg.init_db()
    parent = _make_org(pg, "band_parent_pg")
    child = _make_org(pg, "band_child_pg")
    child2 = _make_org(pg, "band_child2_pg")
    outsider = _make_org(pg, "band_outsider_pg")
    from core.timeutils import utcnow
    now = utcnow().isoformat()
    setup = pg.get_db_bypass_rls()
    try:
        for kid in (child, child2):
            setup.execute(
                "INSERT INTO public.org_relationships (parent_org_id,child_org_id,status,purpose,child_ack_by,"
                "privacy_review_by,legal_review_by,terms_json,review_due_at) "
                "VALUES (%s,%s,'active','Group',1,2,3,'{}','2099-01-01T00:00:00')", (parent, kid))
        setup.execute("INSERT INTO public.group_band_publications (parent_org_id,period_key,status,band,scale,trend,computed_at) "
                      "VALUES (%s,'2026-W44','published',2,3,'new',%s)", (parent, now))
        setup.execute("INSERT INTO public.group_band_internal (parent_org_id,period_key,cohort_hash,cohort_size,mean_score) "
                      "VALUES (%s,'2026-W44','h',3,64.3)", (parent,))
        setup.execute("INSERT INTO public.group_band_viewers (parent_org_id,period_key,child_org_id,visible) "
                      "VALUES (%s,'2026-W44',%s,1)", (parent, child))
        setup.execute("INSERT INTO public.group_band_viewers (parent_org_id,period_key,child_org_id,visible) "
                      "VALUES (%s,'2026-W44',%s,0)", (parent, child2))
        snapshot = setup.execute(
            "INSERT INTO public.group_figure_snapshots (source_org_id,measure_key,state,value,method_version,as_of,content_hash) "
            "VALUES (%s,'cc.open_breaches','measured',4,'x','x','band-pg') RETURNING id", (child,)).fetchone()["id"]
        setup.execute(
            "INSERT INTO public.group_figure_restatements (source_org_id,measure_key,original_snapshot_id,old_value,new_value,"
            "reason,proposed_by) VALUES (%s,'cc.open_breaches',%s,4,5,'Corrected after review',1)", (child, snapshot))
        setup.execute(
            "INSERT INTO public.group_figure_lineage (run_id,source_org_id,measure_key,state,value,reconciliation,built_at) "
            "VALUES ('run1',%s,'cc.open_breaches','measured',4,'ok','x')", (child,))
        setup.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '" + _RLS_PROBE_ROLE + "') THEN "
            "CREATE ROLE " + _RLS_PROBE_ROLE + " NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$")
        setup.execute("GRANT USAGE ON SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.execute("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.commit()
    finally:
        setup.close()

    def count(org, table):
        with pg.tenant_context(org, "public", is_super_admin=False):
            conn = pg.get_db()
            try:
                _become_restricted(conn)
                return conn.execute(f"SELECT COUNT(*) FROM public.{table}").fetchone()[0]
            finally:
                _release_role(conn)

    for table, expected in (
        ("group_band_publications", {parent: 1, child: 1, child2: 1, outsider: 0}),
        ("group_band_internal", {parent: 1, child: 0, child2: 0, outsider: 0}),
        ("group_band_viewers", {parent: 2, child: 1, child2: 1, outsider: 0}),
        ("group_figure_restatements", {parent: 0, child: 1, child2: 0, outsider: 0}),
        ("group_figure_lineage", {parent: 0, child: 1, child2: 0, outsider: 0}),
    ):
        assert {org: count(org, table) for org in expected} == expected, table

    # A subsidiary cannot write a band, and the real read path works for an ordinary role.
    with pg.tenant_context(child, "public", is_super_admin=False):
        conn = pg.get_db()
        try:
            _become_restricted(conn)
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                conn.execute("INSERT INTO public.group_band_publications (parent_org_id,period_key,status,band,scale,trend,"
                             "computed_at) VALUES (%s,'2026-W45','published',3,3,'up','x')", (parent,))
            conn.rollback()
            actor = {"id": 1, "org_id": child, "roles": ["grc_officer"], "is_super_admin": False}
            seen = gb.read(conn, actor)
            assert seen["state"] == "shown" and (seen["band"], seen["of"]) == (2, 3)
            assert set(seen) == {"state", "band", "of", "label", "trend", "period", "as_of"}
        finally:
            _release_role(conn)
    with pg.tenant_context(child2, "public", is_super_admin=False):
        conn = pg.get_db()
        try:
            _become_restricted(conn)
            assert gb.read(conn, {"id": 1, "org_id": child2, "roles": ["grc_officer"], "is_super_admin": False}) == {
                "state": "not_available"}
        finally:
            _release_role(conn)


def test_group_issue_register_row_level_security_on_real_postgres(pg):
    """The parent of an active relationship reads its children's register rows, a child reads only its own, an outsider
    nothing, and no ordinary role can add, change or prune rows."""
    import psycopg2
    from modules.governance import group_issues as gi

    pg.init_db()
    parent = _make_org(pg, "iss_parent_pg")
    child = _make_org(pg, "iss_child_pg")
    child2 = _make_org(pg, "iss_child2_pg")
    outsider = _make_org(pg, "iss_outsider_pg")
    setup = pg.get_db_bypass_rls()
    try:
        for kid in (child, child2):
            setup.execute(
                "INSERT INTO public.org_relationships (parent_org_id,child_org_id,status,purpose,child_ack_by,"
                "privacy_review_by,legal_review_by,terms_json,review_due_at) "
                "VALUES (%s,%s,'active','Group',1,2,3,%s,'2099-01-01T00:00:00')",
                (parent, kid, __import__("json").dumps({"issue_types": ["dsr"]})))
            run = setup.execute(
                "INSERT INTO public.group_issue_runs (source_org_id,issue_type,published_at,row_count,content_hash) "
                "VALUES (%s,'dsr','2026-10-29T00:00:00',1,'h') RETURNING id", (kid,)).fetchone()["id"]
            setup.execute(
                "INSERT INTO public.group_issue_rows (run_id,source_org_id,issue_type,ref_number,fields_json) "
                "VALUES (%s,%s,'dsr','DSR-1','{}')", (run, kid))
        setup.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '" + _RLS_PROBE_ROLE + "') THEN "
            "CREATE ROLE " + _RLS_PROBE_ROLE + " NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$")
        setup.execute("GRANT USAGE ON SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.execute("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.commit()
    finally:
        setup.close()

    def count(org, table):
        with pg.tenant_context(org, "public", is_super_admin=False):
            conn = pg.get_db()
            try:
                _become_restricted(conn)
                return conn.execute(f"SELECT COUNT(*) FROM public.{table}").fetchone()[0]
            finally:
                _release_role(conn)

    for table in ("group_issue_runs", "group_issue_rows"):
        assert {org: count(org, table) for org in (parent, child, child2, outsider)} == {
            parent: 2, child: 1, child2: 1, outsider: 0}, table

    with pg.tenant_context(child, "public", is_super_admin=False):
        conn = pg.get_db()
        try:
            _become_restricted(conn)
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                conn.execute("INSERT INTO public.group_issue_runs (source_org_id,issue_type,published_at,content_hash) "
                             "VALUES (%s,'dsr','x','x')", (child,))
            conn.rollback()
            assert conn.execute("DELETE FROM public.group_issue_rows WHERE source_org_id=%s", (child,)).rowcount == 0
            assert conn.execute("DELETE FROM public.group_issue_runs WHERE source_org_id=%s", (child,)).rowcount == 0
            conn.commit()
        finally:
            _release_role(conn)
    # The platform's own publish and prune path works on real PostgreSQL.
    check = pg.get_db_bypass_rls()
    try:
        before = check.execute("SELECT COUNT(*) FROM public.group_issue_runs WHERE source_org_id=%s", (child,)).fetchone()[0]
        gi.publish_tenant(child, "iss_child_pg")
        after = check.execute("SELECT COUNT(*) FROM public.group_issue_runs WHERE source_org_id=%s", (child,)).fetchone()[0]
    finally:
        check.close()
    assert after == before + 1, "one run for the one approved type, written from inside the tenant schema"


def test_a_decided_group_pack_cannot_change_and_belongs_to_its_parent_on_real_postgres(pg):
    """The parent creates a pack and decides it once; after that no ordinary role can alter it, and nobody else reads it."""
    pg.init_db()
    parent = _make_org(pg, "pack_parent_pg")
    child = _make_org(pg, "pack_child_pg")
    setup = pg.get_db_bypass_rls()
    try:
        setup.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '" + _RLS_PROBE_ROLE + "') THEN "
            "CREATE ROLE " + _RLS_PROBE_ROLE + " NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$")
        setup.execute("GRANT USAGE ON SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.execute("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.commit()
    finally:
        setup.close()
    with pg.tenant_context(parent, "public", is_super_admin=False):
        conn = pg.get_db()
        try:
            _become_restricted(conn)
            pack = conn.execute(
                "INSERT INTO public.group_packs (parent_org_id,title,period_text,manifest_json,content_hash,created_by,created_at) "
                "VALUES (%s,'Board pack','Q4','[]','h',1,'2026-10-29T00:00:00') RETURNING id", (parent,)).fetchone()["id"]
            assert conn.execute("UPDATE public.group_packs SET status='issued', reviewed_by=2 WHERE id=%s", (pack,)).rowcount == 1
            assert conn.execute("UPDATE public.group_packs SET title='Changed' WHERE id=%s", (pack,)).rowcount == 0, \
                "an issued pack is immutable"
            assert conn.execute("UPDATE public.group_packs SET status='rejected' WHERE id=%s", (pack,)).rowcount == 0
            assert conn.execute("DELETE FROM public.group_packs WHERE id=%s", (pack,)).rowcount == 0
            conn.commit()
        finally:
            _release_role(conn)
    with pg.tenant_context(child, "public", is_super_admin=False):
        conn = pg.get_db()
        try:
            _become_restricted(conn)
            assert conn.execute("SELECT COUNT(*) FROM public.group_packs").fetchone()[0] == 0
            with __import__("pytest").raises(__import__("psycopg2").errors.InsufficientPrivilege):
                conn.execute("INSERT INTO public.group_packs (parent_org_id,title,manifest_json,content_hash,created_by,created_at) "
                             "VALUES (%s,'x','[]','h',1,'x')", (parent,))
            conn.rollback()
        finally:
            _release_role(conn)
    check = pg.get_db_bypass_rls()
    try:
        row = check.execute("SELECT title, status FROM public.group_packs WHERE parent_org_id=%s", (parent,)).fetchone()
    finally:
        check.close()
    assert (row["title"], row["status"]) == ("Board pack", "issued")


def test_plan_22_tables_keep_each_organization_to_its_own_rows_on_real_postgres(pg):
    """Reminders, adoption control links, pack runs and retention, audit rooms and staged files: an ordinary role sees
    and writes only its own organization's rows (the parent's for group rooms and packs, the child's for its links)."""
    import psycopg2
    import pytest
    pg.init_db()
    parent = _make_org(pg, "p22_parent_pg")
    child = _make_org(pg, "p22_child_pg")
    setup = pg.get_db_bypass_rls()
    try:
        setup.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '" + _RLS_PROBE_ROLE + "') THEN "
            "CREATE ROLE " + _RLS_PROBE_ROLE + " NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$")
        setup.execute("GRANT USAGE ON SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        setup.execute("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO " + _RLS_PROBE_ROLE)
        relation = setup.execute(
            "INSERT INTO public.org_relationships (parent_org_id,child_org_id,status,purpose,terms_json,review_due_at,"
            "created_by) VALUES (%s,%s,'active','Group','{}','2099-01-01T00:00:00',1) RETURNING id",
            (parent, child)).fetchone()["id"]
        rights = setup.execute(
            "INSERT INTO public.group_document_rights (source_org_id,evidence_id,file_hash,rights_state,permit_group_view,"
            "basis,reviewed_by) VALUES (%s,1,'h','owned',1,'Owned',1) RETURNING id", (parent,)).fetchone()["id"]
        publication = setup.execute(
            "INSERT INTO public.group_document_publications (relationship_id,source_org_id,viewer_org_id,evidence_id,"
            "version,file_hash,title,category,classification,purpose,rights_id,expires_at,approved_by) "
            "VALUES (%s,%s,%s,1,1,'h','Policy','policy','internal','Group',%s,'2099-01-01',2) RETURNING id",
            (relation, parent, child, rights)).fetchone()["id"]
        adoption = setup.execute(
            "INSERT INTO public.group_policy_adoptions (publication_id,source_org_id,viewer_org_id,proposed_state,state,"
            "reason,review_due_at,proposed_by) VALUES (%s,%s,%s,'adopted','adopted','Checked','2099-01-01',3) "
            "RETURNING id", (publication, parent, child)).fetchone()["id"]
        pack = setup.execute(
            "INSERT INTO public.group_packs (parent_org_id,title,period_text,manifest_json,content_hash,created_by,"
            "created_at) VALUES (%s,'Pack','Q4','[]','h',1,'2026-11-03T00:00:00') RETURNING id", (parent,)).fetchone()["id"]
        setup.commit()
    finally:
        setup.close()

    def as_org(org):
        context = pg.tenant_context(org, "public", is_super_admin=False)
        context.__enter__()
        conn = pg.get_db()
        _become_restricted(conn)
        return context, conn

    def done(context, conn):
        _release_role(conn)
        context.__exit__(None, None, None)


    # Each organization writes its own rows.
    context, conn = as_org(parent)
    try:
        conn.execute("INSERT INTO public.group_reminders_sent (org_id,kind,ref_id,stage,sent_at) "
                     "VALUES (%s,'grant',1,'due','2026-11-03')", (parent,))
        conn.execute("INSERT INTO public.group_pack_runs (pack_id,parent_org_id,run_id) VALUES (%s,%s,1)", (pack, parent))
        conn.execute("INSERT INTO public.group_pack_retention (pack_id,parent_org_id,retain_until,legal_hold,reason,set_by,"
                     "set_at) VALUES (%s,%s,'2033-01-01',1,'Board records',1,'2026-11-03')", (pack, parent))
        room = conn.execute(
            "INSERT INTO public.group_audit_rooms (parent_org_id,title,auditor_user_id,starts_at,ends_at,proposed_by,"
            "created_at) VALUES (%s,'Room',5,'2026-11-01','2026-12-01',1,'2026-11-03') RETURNING id",
            (parent,)).fetchone()["id"]
        for sql in ("INSERT INTO public.group_audit_room_items (room_id,parent_org_id,kind,ref_id,added_by,added_at) "
                    "VALUES (%s,%s,'pack',1,1,'2026-11-03')",
                    "INSERT INTO public.group_audit_room_messages (room_id,parent_org_id,author_id,kind,body,created_at) "
                    "VALUES (%s,%s,5,'question','Why?','2026-11-03')",
                    "INSERT INTO public.group_audit_room_events (room_id,parent_org_id,actor_id,action,created_at) "
                    "VALUES (%s,%s,1,'proposed','2026-11-03')"):
            conn.execute(sql, (room, parent))
        assert conn.execute("UPDATE public.group_audit_rooms SET status='open' WHERE id=%s", (room,)).rowcount == 1
        conn.execute("INSERT INTO public.evidence_staging (org_id,user_id,filing_scope,file_name,mime_type,file_size,"
                     "file_hash,status,created_at,expires_at) VALUES (%s,1,'organization','a.txt','text/plain',1,'h',"
                     "'staged','2026-11-03','2026-11-10')", (parent,))
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM public.group_adoption_controls").fetchone()[0] == 0
    finally:
        done(context, conn)
    context, conn = as_org(child)
    try:
        conn.execute("INSERT INTO public.group_adoption_controls (adoption_id,viewer_org_id,module,entity_type,entity_id,"
                     "linked_by,linked_at) VALUES (%s,%s,'aria','control',1,3,'2026-11-03')", (adoption, child))
        conn.commit()
        # Nothing of the parent's is visible to the child.
        for table in ("group_reminders_sent", "group_pack_runs", "group_pack_retention", "group_audit_rooms",
                      "group_audit_room_items", "group_audit_room_messages", "group_audit_room_events",
                      "evidence_staging"):
            assert conn.execute(f"SELECT COUNT(*) FROM public.{table}").fetchone()[0] == 0, table
        assert conn.execute("UPDATE public.group_audit_rooms SET status='closed' WHERE id=%s", (room,)).rowcount == 0
        for sql, args in (
                ("INSERT INTO public.group_audit_rooms (parent_org_id,title,auditor_user_id,starts_at,ends_at,proposed_by,"
                 "created_at) VALUES (%s,'x',5,'a','b',1,'c')", (parent,)),
                ("INSERT INTO public.group_reminders_sent (org_id,kind,ref_id,stage,sent_at) VALUES (%s,'grant',2,'due','x')",
                 (parent,)),
                ("INSERT INTO public.evidence_staging (org_id,user_id,filing_scope,file_name,mime_type,file_size,file_hash,"
                 "status,created_at,expires_at) VALUES (%s,1,'o','a','t',1,'h','staged','x','y')", (parent,)),
                ("INSERT INTO public.group_pack_retention (pack_id,parent_org_id,retain_until,reason,set_by,set_at) "
                 "VALUES (%s,%s,'x','y',1,'z')", (pack, parent))):
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                conn.execute(sql, args)
            conn.rollback()
    finally:
        done(context, conn)
    context, conn = as_org(parent)
    try:
        assert conn.execute("SELECT COUNT(*) FROM public.group_adoption_controls").fetchone()[0] == 0, \
            "a subsidiary's control links never reach the parent"
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO public.group_adoption_controls (adoption_id,viewer_org_id,module,entity_type,"
                         "entity_id,linked_by,linked_at) VALUES (%s,%s,'aria','control',2,1,'x')", (adoption, child))
        conn.rollback()
    finally:
        done(context, conn)


def test_assignments_and_needs_attention_run_as_an_ordinary_role_in_tenant_schemas_on_real_postgres(pg):
    """Plan 24: the whole assignment round and Needs attention, in a provisioned tenant schema, as a role that row
    level security applies to. Another organization sees neither the assignment (its own schema) nor the review (RLS)."""
    import psycopg2
    import pytest
    from datetime import date, timedelta
    from modules.governance import attention
    from modules.grid import assignments as ga
    pg.init_db()
    org, other = _make_org(pg, "ciso_a"), _make_org(pg, "ciso_b")
    setup = pg.get_db_bypass_rls()
    people = {}
    try:
        setup.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '" + _RLS_PROBE_ROLE + "') THEN "
            "CREATE ROLE " + _RLS_PROBE_ROLE + " NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$")
        for schema in ("public", "tenant_ciso_a", "tenant_ciso_b"):
            setup.execute(f"GRANT USAGE ON SCHEMA {schema} TO {_RLS_PROBE_ROLE}")
            setup.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {schema} TO {_RLS_PROBE_ROLE}")
            setup.execute(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA {schema} TO {_RLS_PROBE_ROLE}")
        for key, role, org_id in (("lead", "audit_lead", org), ("owner", "control_owner", org),
                                  ("uploader", "compliance_manager", org), ("far", "compliance_manager", other)):
            uid = setup.execute("INSERT INTO public.users (username,email,full_name,password_hash,org_id,is_active) "
                                "VALUES (%s,%s,%s,'x',%s,1) RETURNING id",
                                (f"ciso_{key}", f"ciso_{key}@example.invalid", key, org_id)).fetchone()["id"]
            setup.execute("INSERT INTO public.user_roles (user_id,role_key) VALUES (%s,%s)", (uid, role))
            people[key] = {"id": uid, "org_id": org_id, "business_unit_id": None, "roles": [role],
                           "is_super_admin": False}
        setup.commit()
    finally:
        setup.close()
    with pg.tenant_context(org, "ciso_a", is_super_admin=True):
        seed = pg.get_db()
        try:
            audit = seed.execute("INSERT INTO grid_audits (name) VALUES ('PG audit') RETURNING id").fetchone()["id"]
            controls = [seed.execute("INSERT INTO grid_controls (audit_id,control_id,name,status) VALUES (%s,%s,%s,%s) "
                                     "RETURNING id", (audit, ref, "Control " + ref, status)).fetchone()["id"]
                        for ref, status in (("P.1", "Not Started"), ("P.2", "Complete"))]
            evidence = seed.execute(
                "INSERT INTO evidence_items (title,status,version,file_hash,org_id,uploaded_by) "
                "VALUES ('PG review log','current',1,'pg-hash',%s,%s) RETURNING id",
                (org, people["uploader"]["id"])).fetchone()["id"]
            seed.commit()
        finally:
            seed.close()

    context = pg.tenant_context(org, "ciso_a", is_super_admin=False)
    context.__enter__()
    conn = pg.get_db()
    _become_restricted(conn)
    try:
        lead, owner = people["lead"], people["owner"]

        def version(assignment):
            return conn.execute("SELECT version FROM grid_assignments WHERE id=%s", (assignment,)).fetchone()[0]
        assignment = ga.create(conn, lead, audit, [controls[0]], owner["id"], None,
                               (date.today() + timedelta(days=5)).isoformat(), "PG questions")
        conn.commit()
        # The reservation is enforced by PostgreSQL even if another writer
        # bypasses the application precheck. Its failed transaction is rolled
        # back before the ordinary assignment round resumes.
        second = conn.execute(
            "INSERT INTO grid_assignments (org_id,audit_id,title,assignee_id,reviewer_id,due_date,created_by,"
            "created_at,updated_at) VALUES (%s,%s,'Competing round',%s,%s,%s,%s,'2026-11-05','2026-11-05') "
            "RETURNING id",
            (org, audit, owner["id"], lead["id"], (date.today() + timedelta(days=5)).isoformat(), lead["id"]),
        ).fetchone()["id"]
        with pytest.raises(psycopg2.errors.UniqueViolation):
            conn.execute("INSERT INTO grid_assignment_items "
                         "(assignment_id,control_id,active_control_id) VALUES (%s,%s,%s)",
                         (second, controls[0], controls[0]))
        conn.rollback()
        ga.launch(conn, lead, assignment, version(assignment))
        conn.commit()
        item = ga.detail(conn, owner, assignment)["items"][0]["id"]
        assert [f["title"] for f in ga.proof_choices(conn, owner, assignment, "review")] == ["PG review log"]
        ga.add_proof(conn, owner, assignment, item, version(assignment), evidence)
        ga.save_item(conn, owner, assignment, item, version(assignment), "Reviewed every quarter")
        ga.submit(conn, owner, assignment, version(assignment))
        conn.commit()
        assert ga.review_item(conn, lead, assignment, item, version(assignment), "accept")["state"] == "closed"
        conn.commit()
        assert conn.execute("SELECT review_status FROM evidence_links WHERE evidence_id=%s",
                            (evidence,)).fetchone()[0] == "accepted"
        found = attention.needs_attention(conn, lead, state="all")
        issue = next(i for i in found["issues"] if i["title"] == "P.2 Control P.2")
        assert issue["rule"] == "proof_missing" and all(s["state"] == "checked" for s in found["sources"])
        attention.review(conn, lead, issue["rule"], issue["source_type"], issue["source_id"], issue["fingerprint"],
                         "false_positive", "Proof sits with the auditor in paper form")
        conn.commit()
    finally:
        _release_role(conn)
        context.__exit__(None, None, None)


    context = pg.tenant_context(other, "ciso_b", is_super_admin=False)
    context.__enter__()
    conn = pg.get_db()
    _become_restricted(conn)
    try:
        assert conn.execute("SELECT COUNT(*) FROM grid_assignments").fetchone()[0] == 0, "its own tenant schema"
        assert conn.execute("SELECT COUNT(*) FROM public.assurance_issue_reviews").fetchone()[0] == 0
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO public.assurance_issue_reviews (org_id,rule,source_type,source_id,fingerprint,"
                         "decision,reason,reviewed_by,reviewed_at) VALUES (%s,'proof_missing','grid.control',1,'f',"
                         "'false_positive','Trying to hide it','1','x')", (org,))
        conn.rollback()
    finally:
        _release_role(conn)
        context.__exit__(None, None, None)


def test_document_register_source_is_filed_in_the_correct_tenant_on_real_postgres(pg, tmp_path, monkeypatch):
    """A confirmed claim retains exact XLSX bytes in its tenant's scoped Vault."""
    from io import BytesIO
    from openpyxl import Workbook
    from modules.aria import document_register_intake as intake

    pg.init_db()
    org = _make_org(pg, "register_source_a")
    other = _make_org(pg, "register_source_b")
    setup = pg.get_db_bypass_rls()
    try:
        setup.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '" + _RLS_PROBE_ROLE + "') THEN "
            "CREATE ROLE " + _RLS_PROBE_ROLE + " NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$")
        for schema in ("public", "tenant_register_source_a", "tenant_register_source_b"):
            setup.execute(f"GRANT USAGE ON SCHEMA {schema} TO {_RLS_PROBE_ROLE}")
            setup.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {schema} TO {_RLS_PROBE_ROLE}")
            setup.execute(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA {schema} TO {_RLS_PROBE_ROLE}")
        user_id = setup.execute(
            "INSERT INTO public.users (username,email,full_name,password_hash,org_id,is_active) "
            "VALUES ('reg_source','reg_source@example.invalid','Register Author','x',%s,1) RETURNING id",
            (org,)).fetchone()["id"]
        setup.commit()
    finally:
        setup.close()
    actor = {"id": user_id, "org_id": org, "roles": ["super_admin"], "is_super_admin": True,
             "username": "reg_source", "full_name": "Register Author"}
    wb = Workbook()
    sheet = wb.active
    sheet.title = "Document Register"
    sheet.append(["Register"])
    sheet.append(["Version 1.0"])
    sheet.append(list(intake.HEADINGS))
    sheet.append([1, "POL-001", "One policy", "Policy", "1.0", "", "", "", "Current", "Owner", "", "", "Pending"])
    stream = BytesIO()
    wb.save(stream)
    original = stream.getvalue()
    monkeypatch.setenv("EVIDENCE_DIR", str(tmp_path))
    with pg.tenant_context(org, "register_source_a", is_super_admin=False):
        db = pg.get_db()
        _become_restricted(db)
        try:
            preview = intake.preview(db, actor, original, "register.xlsx", org_wide=True)
            result = intake.confirm(db, actor, preview["batch_id"], 1,
                                    [f"{w['code']}:{w.get('ref','')}" for w in preview["warnings"]])
            db.commit()
            assert result["_created_source_path"].read_bytes() == original
            assert db.execute("SELECT source_bytes FROM aria_document_register_batches WHERE id=%s",
                              (preview["batch_id"],)).fetchone()[0] is None
            stored = db.execute("SELECT file_hash,org_id FROM evidence_items WHERE id=%s",
                                (result["source_evidence_id"],)).fetchone()
            assert stored["file_hash"] == preview["file_sha256"] and stored["org_id"] == org
            # Its retention record lives in the tenant schema; with no chosen period it is kept.
            kept = db.execute("SELECT delete_after,hold_reason FROM register_source_retention WHERE evidence_id=%s",
                              (result["source_evidence_id"],)).fetchone()
            assert kept is not None and kept["delete_after"] is None and kept["hold_reason"] is None
            db.execute("UPDATE register_source_retention SET delete_after='2020-01-01' WHERE evidence_id=%s",
                       (result["source_evidence_id"],))
            db.commit()
        finally:
            _release_role(db)
    from modules.aria import register_source_retention
    with pg.tenant_context(other, "register_source_b", is_super_admin=False):
        assert register_source_retention.purge_due(other) == 0
        db = pg.get_db()
        _become_restricted(db)
        try:
            assert db.execute("SELECT COUNT(*) FROM evidence_items WHERE file_hash=%s",
                              (preview["file_sha256"],)).fetchone()[0] == 0
            assert db.execute("SELECT COUNT(*) FROM register_source_retention").fetchone()[0] == 0
        finally:
            _release_role(db)
    assert result["_created_source_path"].exists(), "another tenant's pass leaves this file alone"
    with pg.tenant_context(org, "register_source_a", is_super_admin=False):
        assert register_source_retention.purge_due(org) == 1
        db = pg.get_db()
        try:
            gone = db.execute("SELECT purged_hash FROM register_source_retention WHERE evidence_id=%s",
                              (result["source_evidence_id"],)).fetchone()
            assert gone["purged_hash"] == preview["file_sha256"]
            assert db.execute("SELECT file_path FROM evidence_items WHERE id=%s",
                              (result["source_evidence_id"],)).fetchone()["file_path"] is None
        finally:
            db.close()
    assert not result["_created_source_path"].exists()


def test_report_retention_hold_after_scan_is_respected_on_real_postgres(pg, monkeypatch):
    """A concurrent hold committed after the due scan wins before the purge row lock."""
    import threading

    from modules.launcher import report_retention

    pg.init_db()
    with pg.tenant_context(1, "public", is_super_admin=True):
        seed = pg.get_db()
        try:
            definition = seed.execute(
                "INSERT INTO report_definitions (name) VALUES ('PG retention race') RETURNING id"
            ).fetchone()["id"]
            run = seed.execute(
                "INSERT INTO report_runs (definition_id,status,result_json,snapshot_hash) "
                "VALUES (%s,'completed','{\"summary\":\"keep\"}','pg-hash') RETURNING id",
                (definition,),
            ).fetchone()["id"]
            seed.execute(
                "INSERT INTO report_run_retention (run_id,delete_after) VALUES (%s,'2020-01-01')",
                (run,),
            )
            seed.commit()
        finally:
            seed.close()

    scanned = threading.Event()
    release = threading.Event()
    outcomes = {}
    original_background = report_retention.get_db_background

    class PauseAfterScan:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, query, params=()):
            result = self.connection.execute(query, params)
            if query.startswith("SELECT r.run_id"):
                scanned.set()
                if not release.wait(15):
                    raise AssertionError("The hold was not set after the purge scan")
            return result

        def __getattr__(self, name):
            return getattr(self.connection, name)

    monkeypatch.setattr(report_retention, "get_db_background",
                        lambda: PauseAfterScan(original_background()))

    def purge():
        with pg.tenant_context(1, "public", is_super_admin=False):
            outcomes["purged"] = report_retention.purge_due(1)

    worker = threading.Thread(target=purge)
    worker.start()
    try:
        assert scanned.wait(15), "The due report was not scanned"
        with pg.tenant_context(1, "public", is_super_admin=True):
            admin = pg.get_db()
            try:
                admin.execute("UPDATE report_run_retention SET hold_reason='Legal hold' WHERE run_id=%s", (run,))
                admin.commit()
            finally:
                admin.close()
    finally:
        release.set()
        worker.join(15)
    assert not worker.is_alive()
    assert outcomes["purged"] == 0
    with pg.tenant_context(1, "public", is_super_admin=True):
        check = pg.get_db()
        try:
            saved = check.execute(
                "SELECT status,result_json,snapshot_hash FROM report_runs WHERE id=%s", (run,)
            ).fetchone()
            assert (saved["status"], saved["result_json"], saved["snapshot_hash"]) == (
                "completed", '{"summary":"keep"}', "pg-hash"
            )
        finally:
            check.close()

def test_reusing_an_earlier_audit_runs_as_an_ordinary_role_in_a_tenant_schema_on_real_postgres(pg):
    """Plan 25: preview, apply, mapping review and undo, in a provisioned tenant schema (the mapping review columns
    are migrated there too), as a role that row level security applies to."""
    from modules.grid import reuse
    pg.init_db()
    org = _make_org(pg, "reuse_a")
    setup = pg.get_db_bypass_rls()
    try:
        setup.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '" + _RLS_PROBE_ROLE + "') THEN "
            "CREATE ROLE " + _RLS_PROBE_ROLE + " NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$")
        for schema in ("public", "tenant_reuse_a"):
            setup.execute(f"GRANT USAGE ON SCHEMA {schema} TO {_RLS_PROBE_ROLE}")
            setup.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {schema} TO {_RLS_PROBE_ROLE}")
            setup.execute(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA {schema} TO {_RLS_PROBE_ROLE}")
        lead = setup.execute("INSERT INTO public.users (username,email,full_name,password_hash,org_id,is_active) "
                             "VALUES ('reuse_lead','reuse_lead@example.invalid','Lead','x',%s,1) RETURNING id",
                             (org,)).fetchone()["id"]
        setup.execute("INSERT INTO public.user_roles (user_id,role_key) VALUES (%s,'audit_lead')", (lead,))
        setup.commit()
    finally:
        setup.close()
    user = {"id": lead, "org_id": org, "business_unit_id": None, "roles": ["audit_lead"], "is_super_admin": False}
    with pg.tenant_context(org, "reuse_a", is_super_admin=True):
        seed = pg.get_db()
        try:
            columns = {r[0] for r in seed.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema='tenant_reuse_a' "
                "AND table_name='grid_control_mappings'").fetchall()}
            assert {"review_kind", "reviewed_by", "reviewed_at"} <= columns
            earlier = seed.execute("INSERT INTO grid_audits (name) VALUES ('2025') RETURNING id").fetchone()["id"]
            new = seed.execute("INSERT INTO grid_audits (name) VALUES ('2026') RETURNING id").fetchone()["id"]
            source = seed.execute("INSERT INTO grid_controls (audit_id,framework_id,control_id,name,status) "
                                  "VALUES (%s,3,'A.1','Access','Complete') RETURNING id", (earlier,)).fetchone()["id"]
            mapped = seed.execute("INSERT INTO grid_controls (audit_id,framework_id,control_id,name,status) "
                                  "VALUES (%s,3,'Z.9','Other','Complete') RETURNING id", (earlier,)).fetchone()["id"]
            target = seed.execute("INSERT INTO grid_controls (audit_id,framework_id,control_id,name) "
                                  "VALUES (%s,3,'A.1','Access') RETURNING id", (new,)).fetchone()["id"]
            other_target = seed.execute("INSERT INTO grid_controls (audit_id,framework_id,control_id,name) "
                                        "VALUES (%s,3,'B.2','Backups') RETURNING id", (new,)).fetchone()["id"]
            mapping = seed.execute("INSERT INTO grid_control_mappings (source_control_id,target_control_id,mapping_type) "
                                   "VALUES (%s,%s,'equivalent') RETURNING id", (other_target, mapped)).fetchone()["id"]
            item = seed.execute("INSERT INTO evidence_items (title,status,version,file_hash,org_id) "
                                "VALUES ('2025 review','current',1,'pg-reuse',%s) RETURNING id", (org,)).fetchone()["id"]
            seed.execute("INSERT INTO evidence_links (evidence_id,module,entity_type,entity_id,review_status) "
                         "VALUES (%s,'grid','control',%s,'accepted')", (item, source))
            seed.commit()
        finally:
            seed.close()
    context = pg.tenant_context(org, "reuse_a", is_super_admin=False)
    context.__enter__()
    conn = pg.get_db()
    _become_restricted(conn)
    try:
        rows = {r["target"]["ref"]: r for r in reuse.preview(conn, user, new, earlier)["rows"]}
        assert rows["A.1"]["relation"] == "full" and rows["A.1"]["carry"] == [item]
        assert rows["B.2"]["relation"] == "partial"
        reuse.review_mapping(conn, user, mapping, "equivalent")
        conn.commit()
        assert reuse.preview(conn, user, new, earlier)["counts"]["full"] == 2
        done = reuse.apply(conn, user, new, earlier,
                           [{"target_control_id": target, "fingerprint": rows["A.1"]["fingerprint"]}])
        conn.commit()
        assert done["links"] == 1
        assert reuse.undo(conn, user, done["decision_id"], "Checking undo on PostgreSQL")["links_removed"] == 1
        conn.commit()
        assert [h["undone_at"] is not None for h in reuse.history(conn, user, new)] == [True]
    finally:
        _release_role(conn)
        context.__exit__(None, None, None)


def test_grid_mentions_and_audit_records_are_tenant_isolated_for_an_ordinary_role_on_real_postgres(pg):
    """Mention and audit rows stay in the current tenant schema for a non-bypass role."""
    pg.init_db()
    first = _make_org(pg, "phase1first")
    second = _make_org(pg, "phase1second")
    setup = pg.get_db_bypass_rls()
    try:
        setup.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '" + _RLS_PROBE_ROLE + "') THEN "
            "CREATE ROLE " + _RLS_PROBE_ROLE + " NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$")
        for schema in ("public", "tenant_phase1first", "tenant_phase1second"):
            setup.execute(f"GRANT USAGE ON SCHEMA {schema} TO {_RLS_PROBE_ROLE}")
            setup.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {schema} TO {_RLS_PROBE_ROLE}")
            setup.execute(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA {schema} TO {_RLS_PROBE_ROLE}")
        user_id = setup.execute("INSERT INTO public.users (username,email,full_name,password_hash,org_id,is_active) "
                                "VALUES ('phase1_lead','phase1@example.invalid','Lead','x',%s,1) RETURNING id",
                                (first,)).fetchone()["id"]
        setup.commit()
    finally:
        setup.close()
    with pg.tenant_context(first, "phase1first", is_super_admin=True):
        db = pg.get_db()
        try:
            audit = db.execute("INSERT INTO grid_audits (name) VALUES ('Phase 1') RETURNING id").fetchone()["id"]
            nc = db.execute("INSERT INTO grid_non_conformances (audit_id,title) VALUES (%s,'PG finding') "
                            "RETURNING id", (audit,)).fetchone()["id"]
            comment = db.execute("INSERT INTO grid_nc_comments (nc_id,user_id,content,created_at) "
                                 "VALUES (%s,%s,'Review','2026-12-14') RETURNING id",
                                 (nc, user_id)).fetchone()["id"]
            db.execute("INSERT INTO grid_nc_mentions (comment_id,user_id) VALUES (%s,%s)", (comment, user_id))
            db.commit()
        finally:
            db.close()
    for org, slug, expected in ((first, "phase1first", 1), (second, "phase1second", 0)):
        context = pg.tenant_context(org, slug, is_super_admin=False)
        context.__enter__()
        db = pg.get_db()
        _become_restricted(db)
        try:
            assert db.execute("SELECT COUNT(*) FROM grid_audits").fetchone()[0] == expected
            assert db.execute("SELECT COUNT(*) FROM grid_nc_mentions").fetchone()[0] == expected
        finally:
            _release_role(db)
            context.__exit__(None, None, None)
