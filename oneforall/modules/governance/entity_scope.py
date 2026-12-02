"""Which records of each kind a user may see, for the features that read across modules.

Topbar search, Related Items and the cross-module vendor views must never show more than the
owning module's own list and detail routes do. That means the same capability, and the same
business unit rule: a NULL unit is organization wide, anything else has to sit inside the
caller's own subtree (so a parent unit sees its children and a child does not see its parent).
One definition here so those features cannot drift apart from the modules. An unknown kind is
invisible.

This is the one registry of linkable records: Related Items and the relationship service, the
Evidence Vault (EVIDENCE_TARGETS) and the platform's own links (core/links.py) all read it.
"""
from typing import NamedTuple

from core.rbac import has_capability, user_modules
from modules.aria.policy_access import document_scope_sql
from modules.evidence.scope import evidence_scope_sql
from modules.governance.data_service import bu_scope_ids


class _Kind(NamedTuple):
    module: str               # licence module the capability belongs to ("" when none)
    capability: str           # what the owning module's own routes require ("" when only a sign-in)
    bu: str = ""              # business unit column ("" when the table has none)
    via_audit: bool = False   # no unit of its own: follows its grid audit's
    table: str = ""           # the table: on every kind that has (or follows) a unit and on every kind with a title
    title: str = ""           # display column; "" when the kind cannot be shown as a related record
    url: str = ""             # deep link; {id} is the row id and {doc_id} a policy reference


# (module, type) -> rule. Capabilities are the ones the module's list and detail routes require.
# Every kind with a title is a record the relationship service can link, list and describe.
_KINDS = {
    ("aria", "control"):      _Kind("aria", "module.aria.access", table="controls", title="name",
                                    url="/aria/frameworks"),
    # org and legacy rules: document_scope_sql, which is also why `bu` is not what limits it
    ("aria", "document"):     _Kind("aria", "module.aria.access", "business_unit_id", table="aria_documents",
                                    title="title", url="/aria/documents?open={doc_id}"),
    ("aria", "risk"):         _Kind("aria", "module.aria.access", table="aria_risks", title="description",
                                    url="/aria/risks"),
    ("aria", "framework"):    _Kind("aria", "module.aria.access", table="frameworks", title="name",
                                    url="/aria/frameworks"),
    # org and unit rules: evidence_scope_sql
    ("evidence", "item"):     _Kind("", "", table="evidence_items", title="title", url="/evidence/?open=item:{id}"),
    ("sentinel", "ropa"):     _Kind("sentinel", "module.sentinel.access", "business_unit_id", table="sentinel_ropa",
                                    title="processing_name", url="/sentinel/?open=ropa:{id}"),
    ("sentinel", "breach"):   _Kind("sentinel", "sentinel.breach.manage", "business_unit_id",
                                    table="sentinel_breaches", title="title", url="/sentinel/?open=breach:{id}"),
    ("sentinel", "dpia"):     _Kind("sentinel", "sentinel.dpia.manage", "business_unit_id", table="sentinel_dpias",
                                    title="title", url="/sentinel/?open=dpia:{id}"),
    ("sentinel", "dsr"):      _Kind("sentinel", "sentinel.dsr.manage", "business_unit_id", table="sentinel_dsr",
                                    title="requester_name", url="/sentinel/?open=dsr:{id}"),
    ("sentinel", "vendor"):   _Kind("sentinel", "sentinel.vendor.manage", table="sentinel_vendors", title="name",
                                    url="/sentinel/vendors"),
    # Owned by AI Governance since G3b: its own capability, no Privacy licence, and its own pages. The stored
    # identity (this key and the table) is unchanged so saved links and evidence references keep working.
    ("sentinel", "aiia"):     _Kind("", "ai_assessment.view", "business_unit_id", table="sentinel_aiia",
                                    title="title", url="/ai-governance/assessments/{id}"),
    ("grid", "audit"):        _Kind("grid", "module.grid.access", "business_unit_id", table="grid_audits",
                                    title="name", url="/grid/audits/{id}"),
    ("grid", "nc"):           _Kind("grid", "grid.finding.view", via_audit=True, table="grid_non_conformances",
                                    title="title", url="/grid/?open=nc:{id}"),
    ("grid", "control"):      _Kind("grid", "module.grid.access", via_audit=True, table="grid_controls",
                                    title="name", url="/grid/controls"),
    ("grid", "vendor"):       _Kind("grid", "grid.vendor.manage", table="grid_vendors", title="name",
                                    url="/grid/vendors"),
    ("bcm", "plan"):          _Kind("bcm", "module.bcm.access", "business_unit_id", table="bcm_plans", title="title",
                                    url="/bcm/plans"),
    ("bcm", "incident"):      _Kind("bcm", "module.bcm.access", "business_unit_id", table="bcm_incidents",
                                    title="title", url="/bcm/?open=incident:{id}"),
    ("bcm", "exercise"):      _Kind("bcm", "module.bcm.access", "business_unit_id", table="bcm_exercises",
                                    title="title", url="/bcm/exercises"),
    ("bcm", "vendor"):        _Kind("bcm", "module.bcm.access", table="bcm_vendors", title="name",
                                    url="/bcm/vendors"),
    ("bcm", "risk"):          _Kind("bcm", "module.bcm.access", table="bcm_risks", title="title", url="/bcm/risks"),
    ("bcm", "bia"):           _Kind("bcm", "module.bcm.access", "business_unit_id", table="bcm_bia_records",
                                    title="process_name", url="/bcm/bia"),
    ("bcm", "compliance_control"): _Kind("bcm", "module.bcm.access", table="bcm_compliance_controls",
                                         title="title", url="/bcm/compliance"),
    ("erm", "risk"):          _Kind("erm", "erm.risk.view", "business_unit_id", table="erm_enterprise_risks",
                                    title="title", url="/erm/register?open=risk:{id}"),
    ("erm", "scenario"):      _Kind("erm", "erm.scenario.view", "business_unit_id", table="erm_scenarios",
                                    title="title", url="/erm/scenario-studio?open={id}"),
    ("erm", "pillar"):        _Kind("erm", "erm.risk.view", "business_unit_id", table="erm_pillars",
                                    title="name", url="/erm/objectives"),
    ("erm", "objective"):     _Kind("erm", "erm.risk.view", "business_unit_id", table="erm_objectives",
                                    title="title", url="/erm/objectives"),
    ("erm", "obligation"):    _Kind("erm", "module.erm.access", table="erm_regulatory_obligations",
                                    title="regulation_name", url="/erm/"),
    # The register behind ERM and ORM, and the SLA clocks and workflow instances: all three store the unit
    # of the record they are about, or of whoever created them (see owner_unit). SLA clocks and workflow
    # instances need only a sign-in, like the Workflows module itself.
    ("platform", "risk"):     _Kind("erm", "erm.risk.view", "business_unit_id", table="risk_register",
                                    title="title", url="/risk-register"),
    ("platform", "sla"):      _Kind("", "", "business_unit_id", table="sla_instances"),
    ("platform", "workflow"): _Kind("", "", "business_unit_id", table="workflow_instances"),
    ("orm", "event"):         _Kind("orm", "module.orm.access", "business_unit_id", table="orm_events",
                                    title="title", url="/orm/?open=event:{id}"),
    ("orm", "kri"):           _Kind("orm", "module.orm.access", table="orm_kris", title="name",
                                    url="/orm/indicators"),
    ("orm", "aims"):          _Kind("orm", "module.orm.access", "business_unit_id", table="aims_assessments",
                                    title="title", url="/orm/aims"),
    ("orm", "ai_control"):    _Kind("orm", "module.orm.access", "business_unit_id", table="ai_control_catalogue",
                                    title="title", url="/orm/ai-controls"),
    ("platform", "task"):     _Kind("", "", "business_unit_id", table="task_board"),
    # Governance structure. Anyone may open these in the Governance module; reads here are unit scoped.
    ("governance", "application"): _Kind("", "governance.entities.view", "business_unit_id",
                                         table="applications", title="name", url="/ai-governance/systems/{id}"),
    ("governance", "data_asset"):  _Kind("", "governance.entities.view", "business_unit_id",
                                         table="data_assets", title="name", url="/governance/"),
    ("governance", "process"):     _Kind("", "governance.entities.view", "business_unit_id",
                                         table="business_processes", title="name", url="/governance/"),
}


def may_view_kind(user: dict, key: tuple) -> bool:
    """True when the user holds what the owning module requires to open records of this kind."""
    kind = _KINDS.get(key)
    if kind is None:
        return False
    if kind.capability and not has_capability(user, kind.capability):
        return False
    return not kind.module or kind.module in user_modules(user)


def kinds_by_access(user: dict) -> tuple[dict, dict]:
    """Every registered kind, under each spelling a stored link may use, split into the kinds this user may open and
    the kinds they may not: two dicts of module -> set of entity types. Read by the Evidence Vault's module rule."""
    allowed, denied = {}, {}
    for key in _KINDS:
        bucket = allowed if may_view_kind(user, key) else denied
        for module, entity_type in spellings(key):
            bucket.setdefault(module, set()).add(entity_type)
    return allowed, denied


def entity_scope_sql(key: tuple, user: dict, alias: str = "") -> tuple[str, list]:
    """Parenthesized WHERE fragment and params for the rows of `key` this user may see.

    "(1 = 0)" when the user lacks the capability or the kind is unknown. `alias` is the table
    alias used in the query ("" when the query has a single unaliased table)."""
    if alias and not alias.isidentifier():
        raise ValueError("alias must be a plain SQL identifier")
    kind = _KINDS.get(key)
    if kind is None or not may_view_kind(user, key):
        return "(1 = 0)", []
    if key == ("aria", "document"):
        scope, params = document_scope_sql(user)  # unqualified columns, like the module's own queries
        if alias:  # joined to other tables that also have org_id and business_unit_id: keep the columns apart
            return f"({alias}.id IN (SELECT id FROM aria_documents WHERE {scope}))", params
        return scope, params
    if key == ("evidence", "item"):
        return evidence_scope_sql(user, alias or "evidence_items")
    if key == ("erm", "obligation"):
        # Obligations with no linked risk are organization-wide. A linked
        # obligation follows the risk's unit, including in search and links.
        units = bu_scope_ids(user)
        if units is None:
            return "(1 = 1)", []
        prefix = f"{alias}." if alias else ""
        marks = ",".join(["%s"] * len(units))
        return (
            f"({prefix}linked_erm_risk_id IS NULL OR {prefix}linked_erm_risk_id IN "
            "(SELECT id FROM erm_enterprise_risks WHERE business_unit_id IS NULL "
            f"OR business_unit_id IN ({marks})))",
            list(units),
        )
    unit_sql, unit_params = _unit_scope_sql(kind, user, alias)
    if key in _GRID_TEAM_KINDS:
        from modules.grid.team import reads_team_audits_only
        if reads_team_audits_only(user):
            # An external auditor reads only the audits they are on the team of (owner decision D2).
            column = (f"{alias}." if alias else "") + ("id" if key == ("grid", "audit") else "audit_id")
            return (f"({unit_sql} AND {column} IN (SELECT audit_id FROM grid_audit_team WHERE user_id=%s))",
                    [*unit_params, int(user["id"])])
    return unit_sql, unit_params


_GRID_TEAM_KINDS = (("grid", "audit"), ("grid", "control"), ("grid", "nc"))


def _unit_scope_sql(kind: _Kind, user: dict, alias: str) -> tuple[str, list]:
    if not (kind.bu or kind.via_audit):
        return "(1 = 1)", []
    scope = bu_scope_ids(user)
    if scope is None:  # super admin
        return "(1 = 1)", []
    prefix = f"{alias}." if alias else ""
    marks = ",".join(["%s"] * len(scope))
    if kind.via_audit:
        return (
            f"({prefix}audit_id IN (SELECT id FROM grid_audits "
            f"WHERE business_unit_id IS NULL OR business_unit_id IN ({marks})))",
            list(scope),
        )
    column = prefix + kind.bu
    return f"({column} IS NULL OR {column} IN ({marks}))", list(scope)


# ── Showing a record to someone who may open it ─────────────────────────────

_MAX_ID = 2 ** 31 - 1  # an INTEGER primary key; a larger number is not a record and would only raise in PostgreSQL
# Other spellings of a registered kind. Search names Vault files platform/evidence (search_service.RESULT_NAME), so
# a file picked from search must link as the Vault file it is (plan 25, the PLAN-37 picker mismatch). The event
# handlers store platform risks as risk_register and ERM risks as enterprise_risk, and code that reads those rows
# queries that spelling, so the rows keep it and are read through these aliases.
_KEY_ALIASES = {
    ("grid", "non_conformance"): ("grid", "nc"), ("platform", "evidence"): ("evidence", "item"),
    ("platform", "risk_register"): ("platform", "risk"), ("erm", "enterprise_risk"): ("erm", "risk"),
}

# The kinds a Vault file can be linked to as proof (a subset of the linkable kinds).
EVIDENCE_TARGETS = frozenset({
    ("aria", "control"), ("aria", "document"), ("aria", "risk"), ("aria", "framework"),
    ("grid", "audit"), ("grid", "control"), ("grid", "nc"),
    ("bcm", "plan"), ("bcm", "incident"), ("bcm", "risk"), ("bcm", "bia"), ("bcm", "compliance_control"),
    ("sentinel", "ropa"), ("sentinel", "dpia"), ("sentinel", "breach"), ("sentinel", "dsr"), ("sentinel", "vendor"),
    ("erm", "risk"), ("erm", "scenario"),
    ("governance", "application"),  # proof for an AI use: shown on the Evidence tab of its workspace
})


def canonical_key(module, entity_type) -> tuple:
    """The registry key for a (module, type) pair as callers spell it. An unknown pair is returned as it is."""
    key = (str(module or "").strip().lower(), str(entity_type or "").strip().lower())
    return _KEY_ALIASES.get(key, key)


def is_registered(module, entity_type) -> bool:
    """True when (module, type), under any spelling, names a kind this registry knows."""
    return canonical_key(module, entity_type) in _KINDS


def spellings(key) -> list:
    """Every (module, type) a registered kind may be stored under, its own spelling first."""
    return [key] + [alias for alias, canon in _KEY_ALIASES.items() if canon == key]


def is_linkable(key) -> bool:
    """True for a kind that can be listed as a related record: it names a table and a title."""
    kind = _KINDS.get(key)
    return bool(kind and kind.table and kind.title)


def kind_table(key) -> str:
    """The table that holds the records of a registered kind."""
    return _KINDS[key].table


def linkable_keys() -> list:
    return sorted(key for key, kind in _KINDS.items() if kind.table and kind.title)


def _record_ids(ids) -> list:
    clean = set()
    for value in ids:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if 0 < number <= _MAX_ID:
            clean.add(number)
    return sorted(clean)


def describe_records(db, key, ids, user) -> dict:
    """{id: {"title", "url"}} for those of `ids` this user may open in the owning module.

    Every other id is simply absent, so a caller cannot tell a record the user may not open from one that
    does not exist. A kind with no title, an unknown kind and a user without the kind's capability give {}."""
    kind = _KINDS.get(key)
    wanted = _record_ids(ids)
    if not (kind and kind.table and kind.title) or not wanted:
        return {}
    scope, params = entity_scope_sql(key, user, "t")
    extra = ", t.doc_id AS doc_id" if "{doc_id}" in kind.url else ""
    rows = db.execute(
        f"SELECT t.id AS id, t.{kind.title} AS title{extra} FROM {kind.table} t "
        f"WHERE t.id IN ({','.join(['%s'] * len(wanted))}) AND {scope}",
        [*wanted, *params],
    ).fetchall()
    described = {}
    for row in rows:
        url = kind.url.replace("{id}", str(row["id"]))
        if extra:
            from urllib.parse import quote
            url = url.replace("{doc_id}", quote(str(row["doc_id"] or ""), safe=""))
        described[row["id"]] = {"title": row["title"] or "(untitled)", "url": url}
    return described


def describe_record(db, key, record_id, user):
    """{"title", "url"} when this user may open the record, else None."""
    return next(iter(describe_records(db, key, [record_id], user).values()), None)


# ── Who owns a new row ──────────────────────────────────────────────────────

# Names callers use for a registered kind: the event handlers say non_conformance and enterprise_risk,
# the workflow form offers policy. A name nothing registers is simply unknown.
_TYPE_ALIASES = {"non_conformance": "nc", "enterprise_risk": "risk", "policy": "document"}


def record_unit(db, module, entity_type, entity_id, user=None) -> tuple[bool, "int | None"]:
    """(known, business_unit_id) of the record a platform risk, SLA clock or workflow instance is about.

    `known` is False when the reference names nothing we can place: a kind that is not registered, no usable
    id, a row that is not there, or (when `user` is given) a record that user cannot open. A record that is
    organization wide is (True, None). Nothing here raises for a bad reference, because the workflow form
    takes a free-text type and an optional id and must keep working.
    """
    module = str(module or "").strip().lower()
    entity_type = str(entity_type or "").strip().lower()
    key = (module, _TYPE_ALIASES.get(entity_type, entity_type))
    kind = _KINDS.get(key)
    if kind is None or not kind.table or not (kind.bu or kind.via_audit):
        return False, None
    try:
        record_id = int(entity_id)
    except (TypeError, ValueError):
        return False, None
    if not 0 < record_id <= _MAX_ID:
        return False, None
    scope, params = ("(1 = 1)", []) if user is None else entity_scope_sql(key, user, "t")
    if kind.via_audit:
        source, unit = f"{kind.table} t JOIN grid_audits a ON a.id = t.audit_id", "a.business_unit_id"
    else:
        source, unit = f"{kind.table} t", f"t.{kind.bu}"
    row = db.execute(f"SELECT {unit} FROM {source} WHERE t.id = %s AND {scope}", [record_id, *params]).fetchone()
    return (True, row[0]) if row else (False, None)


def owner_unit(db, module, entity_type, entity_id, *, user=None, user_id=None) -> "int | None":
    """The business unit a new platform risk, SLA clock or workflow instance belongs to.

    The unit of the record it is about, when that is a registered kind (and, if `user` is given, one that
    user can open); otherwise the unit of whoever created it; otherwise None, which is organization wide.
    Pass `user` from a request, so nobody can place a row in a unit they cannot see by naming its record.
    Pass `user_id` from a background handler, which acts for a user it has already authorized.
    """
    known, unit = record_unit(db, module, entity_type, entity_id, user)
    if known:
        return unit
    if user is not None:
        return user.get("business_unit_id") or None
    if user_id is None:
        return None
    row = db.execute("SELECT business_unit_id FROM users WHERE id = %s", (user_id,)).fetchone()
    return (row[0] or None) if row else None
