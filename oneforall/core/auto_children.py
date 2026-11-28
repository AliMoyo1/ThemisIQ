"""
Records the platform created automatically from another record (core/event_handlers.py) outlive that record when it
is deleted: a deleted breach left open risks, an open BCM incident and pending regulator notification deadlines.

retire_auto_children() is called when a source record is deleted:
- risk register entries and ERM risks raised from it are closed, with a note saying why;
- a BCM incident escalated from a breach is closed, with the same note;
- regulator notification obligations created from a breach are removed while still pending (nobody acted on them),
  and kept with a note once someone has.
Nothing a person wrote is deleted; every change carries the reason. Source
deletion and retirement must run in one transaction, so neither can succeed
alone.
"""
from __future__ import annotations

import logging

log = logging.getLogger("oneforall.auto_children")


def _note(module: str, etype: str, eid: int) -> str:
    return f" [Closed automatically: the source {module} {etype.replace('_', ' ')} #{eid} was deleted.]"


def assert_no_active_workflow(db, module: str, entity_types: tuple[str, ...], entity_id: int) -> None:
    """An active human approval flow cannot point at a deleted source."""
    marks = ",".join("%s" for _ in entity_types)
    if db.execute(
        "SELECT 1 FROM workflow_instances WHERE entity_module=%s "
        f"AND entity_type IN ({marks}) AND entity_id=%s AND status='active' LIMIT 1",
        (module, *entity_types, entity_id),
    ).fetchone():
        raise ValueError("An active workflow uses this record; complete or cancel the workflow first")


def retire_auto_children(db, module: str, etype: str, eid: int) -> dict:
    """Close or remove what was created automatically from (module, etype, eid). The caller commits."""
    note = _note(module, etype, eid)
    done = {"risks": 0, "enterprise_risks": 0, "incidents": 0, "obligations_removed": 0, "obligations_noted": 0}

    done["risks"] = db.execute(
        "UPDATE risk_register SET status='closed', description=COALESCE(description,'') || %s, "
        "updated_at=CURRENT_TIMESTAMP "
        "WHERE source_module=%s AND source_entity_type=%s AND source_entity_id=%s AND status <> 'closed'",
        (note, module, etype, eid),
    ).rowcount or 0

    # ERM keeps the source id only (source_risk_id): a Sentinel breach, a GRID non-conformance or a BCM incident.
    if (module, etype) in {("sentinel", "breach"), ("grid", "non_conformance"), ("bcm", "incident")}:
        done["enterprise_risks"] = db.execute(
            "UPDATE erm_enterprise_risks SET status='closed', description=COALESCE(description,'') || %s, "
            "updated_at=CURRENT_TIMESTAMP "
            "WHERE source_module=%s AND source_risk_id=%s AND status <> 'closed'",
            (note, module, eid),
        ).rowcount or 0

    if (module, etype) == ("sentinel", "breach"):
        # The text these handlers write is the only tie back to the breach; the trailing "." or ":" keeps #1 from
        # matching #12.
        done["incidents"] = db.execute(
            "UPDATE bcm_incidents SET status='closed', description=COALESCE(description,'') || %s, "
            "updated_at=CURRENT_TIMESTAMP "
            "WHERE description LIKE %s AND COALESCE(status,'') NOT IN ('resolved','closed')",
            (note, f"Automatically escalated from Sentinel breach #{eid}. %"),
        ).rowcount or 0
        prefix = f"Auto-created from Sentinel breach #{eid}: %"
        done["obligations_removed"] = db.execute(
            "DELETE FROM erm_regulatory_obligations WHERE notes LIKE %s AND status='pending'",
            (prefix,),
        ).rowcount or 0
        done["obligations_noted"] = db.execute(
            "UPDATE erm_regulatory_obligations SET notes=COALESCE(notes,'') || %s, updated_at=CURRENT_TIMESTAMP "
            "WHERE notes LIKE %s AND status <> 'pending' AND notes NOT LIKE %s",
            (note, prefix, "%[Closed automatically: the source sentinel breach #" + str(eid) + " %"),
        ).rowcount or 0

    if any(done.values()):
        log.info("Retired records created from %s %s #%s: %s", module, etype, eid, done)
    return done
