"""Control tracking for one audit (audit workflow plan, C2 to C5): how long each open control has been in its status,
who it is waiting on, and the counts behind the audit page's tiles.

Everything here is derived from rows the caller may already open (the route checks the audit's unit and team first);
nothing is stored. Each control carries the tile keys it belongs to, so a tile filters the control list on the page.
"""
from datetime import date, timedelta

from core.timeutils import to_dt, utcnow
from database import get_db

DONE_STATUSES = ("Complete", "N/A", "Not Applicable")
_PENDING = (None, "", "Uploaded", "pending", "Pending")
WAITING_KEYS = ("unassigned", "assignee", "reviewer", "assignment_reviewer")


def _day(value) -> "date | None":
    try:
        dt = to_dt(value)
    except (TypeError, ValueError):
        return None
    return dt.date() if dt else None


def waiting_on(*, done: bool, assignee_id, pending_files: int, answer_awaits_review: bool) -> "str | None":
    """Who must act next on a control. A file or an answer awaiting review is held by the reviewer even when nobody is
    assigned, since the reviewer is the one who can move it; then no assignee; then the assignee (no files yet, or the
    latest was rejected)."""
    if done:
        return None
    if answer_awaits_review:
        return "assignment_reviewer"
    if pending_files:
        return "reviewer"
    if not assignee_id:
        return "unassigned"
    return "assignee"


def audit_tracking(audit_id: int, today: "date | None" = None) -> dict:
    today = today or utcnow().date()
    soon = today + timedelta(days=7)
    db = get_db()
    try:
        controls = db.execute(
            "SELECT c.id, c.control_id, c.name, c.status, c.assignee_id, c.due_date, c.created_at, "
            "c.status_changed_at, u.full_name AS assignee_name FROM grid_controls c "
            "LEFT JOIN users u ON u.id=c.assignee_id WHERE c.audit_id=%s ORDER BY c.id", (audit_id,)).fetchall()
        files = db.execute(
            "SELECT ef.id, ef.control_id, ef.status FROM grid_evidence_files ef "
            "JOIN grid_controls c ON c.id=ef.control_id WHERE c.audit_id=%s ORDER BY ef.id", (audit_id,)).fetchall()
        answered = {r[0] for r in db.execute(
            "SELECT i.active_control_id FROM grid_assignment_items i JOIN grid_assignments a ON a.id=i.assignment_id "
            "WHERE a.audit_id=%s AND a.state='submitted' AND i.review_state IN ('unreviewed','resubmitted') "
            "AND i.active_control_id IS NOT NULL", (audit_id,)).fetchall()}
    finally:
        db.close()

    per_file: dict = {}
    file_counts = {"total": 0, "approved": 0, "pending": 0, "rejected": 0}
    for f in files:
        st = f["status"]
        kind = "approved" if st in ("approved", "Approved") else "rejected" if st in ("rejected", "Rejected") \
            else "pending" if st in _PENDING else "other"
        entry = per_file.setdefault(f["control_id"], {"total": 0, "approved": 0, "pending": 0, "rejected": 0,
                                                       "latest": None})
        entry["total"] += 1
        if kind in entry:
            entry[kind] += 1
        entry["latest"] = kind  # files come ordered by id, so the last one seen is the newest
        file_counts["total"] += 1
        if kind in file_counts:
            file_counts[kind] += 1

    tiles = {"total": 0, "complete": 0, "attention": 0, "overdue": 0, "due_soon": 0, "no_files": 0}
    ageing = {"lt7": 0, "d7_30": 0, "gt30": 0}
    waiting = {k: 0 for k in WAITING_KEYS}
    rows: dict = {}
    open_rows = []
    for c in controls:
        tiles["total"] += 1
        fs = per_file.get(c["id"], {"total": 0, "approved": 0, "pending": 0, "rejected": 0, "latest": None})
        done = (c["status"] or "") in DONE_STATUSES
        flags = []
        for kind in ("approved", "pending", "rejected"):
            if fs[kind]:
                flags.append(f"files_{kind}")
        if (c["status"] or "") == "Complete":
            tiles["complete"] += 1
            flags.append("complete")
        who = waiting_on(done=done, assignee_id=c["assignee_id"], pending_files=fs["pending"],
                         answer_awaits_review=c["id"] in answered)
        info = {"waiting_on": who, "days": None, "at_least": False, "flags": flags}
        if not done:
            changed = _day(c["status_changed_at"])
            since = changed or _day(c["created_at"])
            if since:
                info["days"] = max((today - since).days, 0)
                info["at_least"] = changed is None
                bucket = "lt7" if info["days"] < 7 else "d7_30" if info["days"] <= 30 else "gt30"
                ageing[bucket] += 1
                flags.append(f"age_{bucket}")
            waiting[who] += 1
            flags.append(f"waiting_{who}")
            due = _day(c["due_date"])
            if due and due < today:
                tiles["overdue"] += 1
                flags.append("overdue")
            elif due and due <= soon:
                tiles["due_soon"] += 1
                flags.append("due_soon")
            if fs["pending"] or fs["latest"] == "rejected":
                tiles["attention"] += 1
                flags.append("attention")
            if not fs["total"]:
                tiles["no_files"] += 1
                flags.append("no_files")
            open_rows.append((c, info))
        rows[str(c["id"])] = info

    open_rows.sort(key=lambda pair: (-(pair[1]["days"] if pair[1]["days"] is not None else -1), pair[0]["id"]))
    longest = [{
        "id": c["id"], "ref": c["control_id"] or "", "name": c["name"], "status": c["status"],
        "assignee_name": c["assignee_name"], "days": info["days"], "at_least": info["at_least"],
        "waiting_on": info["waiting_on"],
    } for c, info in open_rows[:10]]
    return {"tiles": tiles, "ageing": ageing, "waiting": waiting, "files": file_counts, "longest": longest,
            "controls": rows, "as_of": today.isoformat()}
