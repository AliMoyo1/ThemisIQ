# Audit workflow improvements: auditor rights, findings tracker, control tracking

## Delivery snapshot: 2026-12-14

The original status below is historical. Workstream A was merged in PR #60; its NC decision and locked sign-off guards are on master. Workstreams B/C (PR #62, `afb29f8f`) were folded into PR #63 together with E (audit package), D (bulk assignment and mentions) and F (finding heatmap, one-year analytics); PR #63 merged on 2026-12-17 as `10779784` and PR #62 was closed as superseded (updated 2026-12-19). See the [Phase 1 build log](2026-12-audit-phase1-build-log.md). Merged is not deployed: do not claim this audit workflow is production ready or customer accepted. The [current build ledger](CURRENT-BUILD-STATUS-2026-11-05.md) tracks the cross-product release gates.

Status: owner adopted every recommendation on 2026-12-01 ("go with your recommendations, start with the auditor
changes"; chat confirmation, not sign-off). Workstream A is being built on branch `claude/audit-auditor-roles`
(section 14). Written 2026-11-30.

Sources:
- the owner's GRACE screenshots (13 images: CISO dashboard, evidence checklist, bulk assign, notifications, project
  overview with ageing, item drawer, upload panel, action tracker with history);
- a code check of this repository at origin/master ea63b579 (after PR 59). Every "today" statement below cites the file
  it was read from.

GRACE is used only as a source of ideas. Nothing is copied from it: no names, layout, wording or code.

## 1. Summary

| Workstream | What it fixes | Value | Effort | Risk |
| --- | --- | --- | --- | --- |
| A. Auditor roles and the audit lifecycle | An audit cannot always run from start to finish; Internal/External is not a toggle | High (blocks real audits) | M | Medium (permissions) |
| B. Findings tracker | Findings have no history, tiles, CSV or owner answers | High | M | Low |
| C. Control tracking | Nobody can see how long a control has waited or who holds it | High | M | Low |
| D. Assignment and collaboration | Bulk assign, silent assignee changes, no @mentions | Medium | M | Medium (notifications, user lists) |
| E. Audit package and exports | The audit zip has no button and no index; no checklist CSV | Medium | S | Low |
| F. Dashboards | No findings heatmap, no scope selector, no 1-year range | Medium | S to M | Low |

Recommended order: A, then B and C together, then E, D, F. Section 9 has the PR slicing.

## 2. Workstream A: auditor roles and the audit lifecycle

### 2.1 What exists today

Three separate roles (`core/rbac.py`):
- **Audit Lead** (`audit_lead`): creates audits, assigns controls, approves evidence, manages findings, writes the
  report, signs off and locks.
- **Auditor** (`auditor`): works on controls, uploads evidence, comments, runs gap analysis, reminders, cross mapping.
- **External Auditor** (`external_auditor`): read-only everywhere plus comments on controls and messages in the
  auditor room (`READ_ONLY_ROLES`, owner rule 2026-11-09).

Roles are granted one at a time on the users page (`modules/launcher/routes_admin.py:191`), with no rule about which
roles can be held together.

### 2.2 Walk through an audit, stage by stage

| Stage | Capability today | Who can | Problem |
| --- | --- | --- | --- |
| Create the audit, add the framework, populate controls | `grid.audit.create` | Lead | None |
| Assign controls, AI checklist | `grid.control.assign` | Lead | None |
| Fieldwork: edit a control | `grid.control.update_own` | Lead, Auditor | The name says "own", but the route checks only business unit scope (`modules/grid/routes.py:702`). Any Auditor can edit any control in the unit |
| Upload evidence | `grid.evidence.upload` | Lead, Auditor | None |
| Accept or reject evidence | `grid.evidence.approve` | Lead only | An internal auditor cannot record the result of their own testing |
| Accept or reject: rules | `routes.py:818` | | **The status is taken from the request body without a check** (any text is stored), **the uploader may approve their own file**, and **no reason is required on reject** |
| See findings, raise a finding | `grid.nc.manage` | Lead only | An auditor cannot record what they find, and cannot even read the findings list |
| Remote audit session findings | `grid.audits.manage` | Lead only | Same |
| Finding owner writes root cause, corrective action and proof | `grid.nc.manage` | Lead only | The person who owns the fix cannot write it; the lead types it in |
| Management accepts or rejects the corrective action plan | `grid.nc.manage` (`routes.py:1413`) | Lead only | Management cannot record its own decision |
| Report: generate, download, saved reports | `grid.ai.report` | Lead only | Auditors and external auditors cannot download the final report |
| Sign-off: lead, then reviewer | `grid.audit.edit`, and the two must be different people (`data_service.py:2475`) | Lead only | **Blocker:** the reviewer must be a second Audit Lead. An organization with one Audit Lead can never lock an audit, and the platform super admin belongs to no organization (owner rule), so cannot step in |
| Unlock | `grid.audit.delete` | Super admin only | Acceptable (rare, deliberate) |
| External auditor reading | various | | Reads audits, controls, evidence and the audit log; **cannot see findings or the report** of the audit they are reviewing |
| External auditor scope | `bu_scope_ids` | | Sees every audit in their business unit, not only the audits they were engaged for |
| Holding roles together | none | | A person holding Auditor and External Auditor is no longer read-only: `is_read_only` needs every role to be read-only (`core/rbac.py:415`) |

### 2.3 Proposed changes

**A1. Internal/External toggle on the Auditor role**
- On the users page, "Auditor" becomes one role row with a switch: Internal or External. Internally it still maps to
  `auditor` or `external_auditor`, so no permission code has to change shape.
- New route `POST /admin/users/{uid}/auditor-type` with `internal`, `external` or `none`. It swaps the role in one
  transaction, writes one audit-log line ("Auditor type changed from Internal to External"), and checks CSRF and
  `platform.manage_users` or `platform.manage_org_users` like the grant route.
- The grant route and the bulk user import refuse `external_auditor` together with `auditor`.
- Decision D1 below: whether External should also exclude every other role.
- Existing users who hold both are NOT changed automatically (production rule: never change users or roles). The users
  page shows a warning chip on such accounts, so an admin fixes them by hand.

**A2. A proper audit team per audit**
- New table `grid_audit_team (audit_id, user_id, team_role CHECK IN ('lead','auditor','external'), added_by,
  added_at, UNIQUE(audit_id, user_id))`.
- The audit's `lead_id` is seeded as the lead on creation. Existing audits are back-filled from `lead_id` once per
  schema.
- The audit page gets a "Team" card where the lead adds or removes people. The picker offers only people in the
  organization holding the matching role.
- What it changes:
  - an Auditor edits controls, reviews evidence and raises findings only on audits where they are on the team (this
    fixes the "update_own" gap);
  - an External Auditor sees only audits where they are on the team (decision D2).
- An Audit Lead keeps unit-wide rights, as today.

**A3. Internal auditor rights (on their team's audits)**

New capabilities replace the single `grid.nc.manage` gate, so delete and management decisions stay narrow:

| Capability | Roles | Covers |
| --- | --- | --- |
| `grid.finding.view` | Lead, Auditor, External Auditor, Compliance Manager | list and read findings, their evidence and history |
| `grid.finding.raise` | Lead, Auditor | raise a finding, edit its text, severity and due date, link evidence |
| `grid.finding.verify` | Lead, Auditor | advance or revert the stage, verify and close |
| `grid.nc.manage` (kept) | Lead | delete a finding, cross-cycle view, policy requests |
| `grid.finding.mgmt_decide` | Lead, Compliance Manager | accept or reject a corrective action plan (decision D4) |

- Evidence review: add Auditor to `grid.evidence.approve`. In the same change, fix the approve route for everyone:
  - only `approved` or `rejected` is accepted;
  - the uploader can never review their own file (the same rule the Vault proof model already has,
    `modules/evidence/proof.py`);
  - a reject needs a reason, which is shown to the uploader and notifies them.
- Reports: Auditor gets read and download of saved reports. Generating stays with the lead.

**A4. Reviewer sign-off without a second Audit Lead**
- New capability `grid.audit.review_signoff`. It is still a different person from the lead signer, and must be on the
  audit team.
- Who holds it is decision D3.
- The lead sign-off and the lock stay with the lead.

**A5. Finding owners answer their own findings**
- An object-level check like assignments (`grid.assignment.respond`): the person in `assigned_to` may:
  - write the root cause and corrective action;
  - link proof;
  - mark the finding "ready for verification".
- No new role is needed. External Auditors are excluded (read-only rule).
- The lead or a team auditor then verifies and closes (A3).

**A6. External auditor reading**
- `grid.finding.view` (A3).
- Download of the final report and the audit package (E1), only for audits they are on the team of, and only once
  the lead has signed off. Before sign-off the report is a draft and stays internal.
- Still no writes of any kind, which keeps the 2026-11-09 rule.

**A7. Small read gaps (optional)**
- Internal auditors cannot open ARIA, so they cannot read the policy they are auditing against. GRID's own policy list
  (`/grid/api/aria-policies`) partly covers it.
- Option: give Auditor read-only ARIA access (`module.aria.access`, no edit or approve capabilities). Decision D5.

### 2.4 Security notes for A
- Every new route checks: capability, then business unit scope, then audit team membership, then that the audit is
  not locked (`_check_locked`).
- The team picker lists only same-organization users with the matching role. It returns names and ids only, never
  emails.
- Tests: an ordinary-role row-level-security test on real PostgreSQL for `grid_audit_team`, as for every new table.
- An External Auditor who is also given any write role is refused at grant time (A1). `is_read_only` stays as is.
- The approve-route fix (A3) closes a real gap today: self-approval and free-text status.

## 3. Workstream B: findings tracker (GRACE "Action Tracker")

### 3.1 What exists today
- Findings (`grid_non_conformances`, `database.py:4435`): title, severity, status, CAP stage (stepper in the UI),
  assignee, root cause, corrective action, due date.
- Evidence links (`grid_nc_evidence`), email on assignment, deadline reminders and escalation (`scheduler.py:352`).
- The findings page lists them with a CAP-stage filter (`static/js/grid_index.js:1263`).
- Missing:
  - a per-finding history;
  - comments on a finding;
  - summary tiles;
  - CSV export;
  - bulk actions;
  - a stable per-audit reference number.
- Activity goes to the general `audit_log` (`data_service.py:2005`). It records "advance_cap" with the new stage only,
  not from-to, and there is no per-finding view of it.

### 3.2 Proposed changes

**B1. History tab on the finding drawer**
- New table `grid_nc_events (id, nc_id, actor_id, action, from_value, to_value, detail, created_at)`. This follows the
  precedent of `grid_assignment_events`.
- It is written in the same transaction as each change: created, field edited (which field, not the old text),
  assigned, stage advanced or reverted (from and to), management decision, evidence linked or unlinked, comment added.
- The drawer gets tabs: Details, Comments, Evidence, History. Newest is shown last, with person, action, time (CAT) and
  a short detail.
- Readers: anyone with `grid.finding.view` on that audit.

**B2. Comments on findings**
- Table `grid_nc_comments`, the same shape as `grid_control_comments`. It supports @mentions (D4).
- External Auditors may comment. This extends the existing comment exception in `_READ_ONLY_WRITES` by one route.

**B3. Summary tiles on the findings page**
- Past due, Due in 7 days, Unassigned, High severity open (major and critical), Closed this week, Closure rate.
- Each tile filters the list through URL parameters, so a filtered view can be shared as a link.

**B4. A rejected evidence file leads to a re-submit action, not an automatic finding**
- GRACE creates an action item automatically on every rejection. Recommendation: do not raise a formal finding
  automatically, because a rejected file is not a nonconformity. Instead:
  - the uploader gets a notification with the reason;
  - a "Re-submit evidence" item appears in their My Work;
  - the reviewer sees a "Raise a finding from this rejection" button that pre-fills a finding.
- Decision D6.

**B5. CSV export, sorting, bulk actions**
- CSV of the current filter, through `static/js/csv_export.js`, which already neutralises spreadsheet formulas.
- Sort by number and by date.
- Bulk select for assign and set due date. This uses the existing bulk engine in
  `modules/saved_views/data_service.py:209`, which checks access per id and is idempotent.

**B6. Reference numbers**
- Per-audit sequence `ref_no`, shown as `F-001`. It is back-filled by creation order once per schema, and never
  re-used after a delete.

## 4. Workstream C: control tracking (GRACE overview, ageing, "pending with")

### 4.1 What exists today
- Controls carry a status (Not Started, In Progress, Complete, N/A), an assignee and a due date
  (`database.py:4324`). They have no "status changed at" date.
- Per-audit stats include overdue (`data_service.py:1978`). Evidence completeness cards show pending, rejected and
  "missing evidence" (`grid_index.js:3351`).
- Tiles do not click through to a filtered list. There is no "due soon".
- My Work has "waiting on others" but no age (`modules/launcher/my_work_service.py`).

### 4.2 Proposed changes

**C1. `status_changed_at` on controls**
- A new column, set on every status change, including the automatic change after a file review
  (`_auto_status_control`).
- Back-fill: existing rows get `created_at`, and the page labels them "at least N days".

**C2. "Waiting on" for each open control**

Derived, not stored:

| State of the control | Waiting on |
| --- | --- |
| No assignee | Unassigned |
| Assignee set, no files, or a rejected file is the latest | The assignee (contributor) |
| A file awaits review | The reviewer (audit team: lead or auditor) |
| Answered in an assignment, awaiting review | The assignment reviewer |
| Complete or N/A | Nobody (not counted) |

**C3. Ageing and longest waiting**
- On the audit overview: three buckets for time in current status (under 7 days, 7 to 30, over 30); four counts by
  who it is waiting on; and the ten longest-waiting controls, each opening the control.

**C4. Clickable tiles**
- Progress, Needs attention (rejected or awaiting review), Overdue, Due in 7 days (new), and Open with no files.
- Each opens the control list filtered by URL parameters, which also become shareable links.

**C5. Evidence status breakdown**
- Counts of files by review state, each clickable to the filtered list, with an overall progress bar.

Security: these are counts over rows the person can already open (business unit scope plus audit team). They add no
access.

## 5. Workstream D: assignment and collaboration

**D1. Bulk assign on the control list**
- Tick controls, or choose "select all N matching this filter". The server re-runs the filter within the caller's
  scope, capped at 500 ids. It does not trust a client-sent list for "all".
- Pick an assignee and an optional due date.
- Uses the existing bulk engine (per-id access check, idempotency key).

**D2. Assignee picker grouped by role**
- Groups: audit team, contributors (people who can respond to assignments), others with GRID access.
- With search. It shows names only and only same-organization people who can open the control.

**D3. Notify on assignee change**
- Today, changing a control's assignee notifies nobody (`data_service.py:650`).
- Add an in-app notice and an email through the outbox, respecting each person's email preferences and quiet hours.
  The outbox already checks access at send time.

**D4. @mentions in control and finding comments**
- Typing `@` opens the same picker as D2.
- The comment stores mention ids next to the text. The server resolves each id again and notifies only people who can
  open that control or finding. Anyone else stays plain text and is not told.
- The text is rendered with `textContent`, never HTML (strict CSP stays intact).
- Rate limit: at most 10 mentions per comment.

## 6. Workstream E: audit package and exports

**E1. Audit package button**
- The zip route exists (`routes.py:1061`), but no page calls it, and it has no index.
- Add:
  - a button on the audit page;
  - `index.csv` (control reference, name, status, assignee, file name, SHA-256, review state, reviewer, review date,
    expiry);
  - `README.txt` (audit name, scope, who exported, when in CAT).
- Readers: the audit team, the Lead, and External Auditors after sign-off (A6). The export is streamed, with a size cap
  and a clear message when the cap is hit.

**E2. Checklist CSV**
- The control list under the current filter, through `csv_export.js`.

**E3. Findings CSV**
- Covered in B5.

## 7. Workstream F: dashboards

**F1. Findings heatmap**
- Severity (rows) by stage (Open, In progress, Closed) on the GRID dashboard. Each cell opens the filtered findings
  list. Only likelihood-by-impact risk heatmaps exist today.

**F2. Analytics scope and range**
- A scope selector (company-wide, or one audit or framework) and a 1-year range on the Analytics page
  (`static/js/analytics.js`). Today it offers 7, 30, 60 and 90 days.

**F3. Trend against the previous period (optional)**
- "Overdue 19, up from 9 last month" on the GRID dashboard, from the existing compliance score history.

## 8. Not taking, and why

| GRACE idea | Reason |
| --- | --- |
| Separate status per evidence item | Our unit of work is the control, which already has status, assignee and due date. A second status layer would duplicate it and make the two disagree |
| "Make reusable across frameworks" checkbox on upload | Already covered better: cross mapping, integrated audits and reuse from an earlier audit (`modules/grid/reuse.py`) |
| Link existing evidence | Already there: attach from the Vault (`routes.py:2701`) |
| File name rules on upload | Names are already sanitised server side; telling users to rename files adds friction |
| Shared tags and notes for a batch | Low value; the Vault batch upload already sets title and scope per file |
| Notification bell and panel | Already there |
| Automatic action item on every rejection | See B4: a rejected file is not a nonconformity |

## 9. Delivery order (one PR each, tests green on SQLite, real PostgreSQL and browser before each push)

1. **A-core**: A1 toggle, A2 audit team, A3 capabilities and the approve-route fix, A4 reviewer sign-off, A5 owner
   answers, A6 external reading.
2. **B and C**: findings history, comments, tiles, reference numbers; control ageing, waiting on, clickable tiles.
3. **E**: audit package button and index, checklist CSV, findings CSV.
4. **D**: bulk assign, grouped picker, assignee notice, @mentions.
5. **F**: findings heatmap, Analytics scope and 1-year range.

Each PR updates `docs/generated/capability_inventory.*` and gets its own ledger section.

## 10. Tests to add (per slice)
- Permissions matrix for each stage of 2.2 and each role (Lead, Auditor on team, Auditor off team, External on team,
  External off team, Compliance Manager, Employee), including refusals.
- Self-approval refused; free-text status refused; reject without a reason refused.
- Reviewer sign-off by a second eligible person, then lock; the same person refused.
- External auditor: cannot write anything except comments; sees findings and the signed report only on their audits.
- Role exclusivity: grant and import refuse Auditor together with External Auditor.
- History rows written in the same transaction as each change (a failed change leaves no history row).
- @mention of someone without access: no notice, plain text.
- Bulk "select all matching": the server re-runs the filter within scope; ids out of scope are refused.
- Audit package index: SHA-256 values match the stored files; path traversal is impossible (names from the database,
  not from user input).
- Browser tests under the strict CSP for every new page part.
- Real PostgreSQL: row-level security on `grid_audit_team`, `grid_nc_events` and `grid_nc_comments` with an ordinary
  role.

## 11. Research before building (owner instruction in CLAUDE.md)

Before any code, compare how open source GRC tools handle the three unfamiliar parts:
- audit team membership and auditor independence;
- @mentions with access-checked notifications;
- time-in-status reporting.

Candidates to read:
- CISO Assistant (intuitem): check its licence, which is believed to be AGPL. Ideas only if so; no code.
- Eramba community edition.
- VerifyWise: earlier feature briefs exist under PLAN-37.

Check each for licence, maintenance and supply-chain risk, and record the findings in this file. No dependency is
expected; all of this fits the current stack.

## 12. Decisions for the owner

Each has a recommendation. Nothing is decided until the owner says so.

| # | Question | Recommendation | Why | Cost |
| --- | --- | --- | --- | --- |
| D1 | Should External Auditor exclude every other role, not only Auditor? | Yes, exclude all | An outside person should never hold staff rights; it keeps read-only simple and certain | Someone who really needs both needs two accounts |
| D2 | Should an External Auditor see only the audits they are on the team of? | Yes | Least privilege: an external firm engaged for PCI DSS should not read the ISO 27001 audit | The lead must add them to each audit |
| D3 | Who may sign as reviewer? | Audit Lead or Auditor on the audit team, never the lead signer | Lets a one-lead organization close audits; keeps two different people | A team auditor reviewing the lead is less independent than a second lead |
| D4 | Who accepts or rejects a corrective action plan? | Audit Lead and Compliance Manager | Management decides on the fix; auditors verify it later | Compliance Manager gains one GRID write |
| D5 | Give internal auditors read-only ARIA access? | Yes, read only | They audit against the policies | One more module visible to auditors |
| D6 | Automatic finding on every evidence rejection? | No: notify plus re-submit item, with a one-click "raise a finding" | Keeps the findings register to real nonconformities | One extra click when a rejection is serious |
| D7 | Build order | Section 9 | The sign-off blocker stops real audits from closing | Dashboards come last |

### 12.1 Decisions adopted (2026-12-01, chat confirmation, not sign-off)

The owner wrote "go with your recommendations". Each decision below is what was built, why, what it costs and how to
change it later.

| # | Adopted | Why | Cost | How to change it |
| --- | --- | --- | --- | --- |
| D1 | External Auditor is held alone. Granting it to someone who holds only Employee swaps Employee out; any other combination is refused on grant, on the switch and on import. Existing double grants are flagged on the users page ("Roles to fix"), never changed automatically | Keeps read-only certain: `is_read_only` needs every role to be read-only, so Employee + External Auditor was silently able to write | A person who needs both needs two accounts | `EXCLUSIVE_ROLES` in `core/rbac.py` |
| D2 | A person whose only GRID access is External Auditor reads only the audits they are on the team of: GRID routes, the program dashboard, activity, reports, and every reader that goes through `entity_scope_sql` (search, related records, the Vault module rule) | Least privilege for an outside firm | The lead adds each external auditor to each audit | `modules/grid/team.py` `reads_team_audits_only` |
| D3 | The reviewer signature may come from an Audit Lead or an auditor on the audit team; never the lead signer. Lead signature and lock stay with the Audit Lead | An organization with one Audit Lead could never lock an audit | A team auditor reviewing the lead is less independent than a second lead | `grid.audit.review_signoff` in `core/rbac.py` |
| D4 | Audit Lead and Compliance Manager accept or reject a corrective action plan | Management decides the fix; auditors verify it later | Compliance Manager gains one GRID write | `grid.finding.mgmt_decide` |
| D5 | Internal auditors read ARIA (`module.aria.access`, no edit, approve or create capability) | They audit against the policies | One more module visible to auditors | `module.aria.access` |
| D6 | Not in this slice (workstream B). The reject path already notifies the uploader with the reason | | | |
| D7 | Build order of section 9, auditor changes first | | | |

Decisions taken while building (same status, recorded so they can be reversed):
- **The uploader never reviews their own file**, for everyone including the Audit Lead. Cost: in an organization where
  the lead also uploads, someone else on the team must review. Change: `_review` in `modules/grid/data_service.py`.
- **An internal auditor changes only a control's status and notes**; naming, assigning and dating stay with the lead.
  Before, any Auditor could rename or reassign any control in the unit.
- **The control's assignee may work on it without being on the team** (upload, attach, move status). That keeps the
  existing way contributors work. Reviewing a file still needs the team.
- **Finding owners answer from the "Audit questions" page** (`/grid/assignments/`, which respondents can already open),
  not from GRID itself, so a control owner without GRID access can answer. They do not link proof yet; that comes with
  workstream B.
- **A named lead, a finding assignee and a staged approver must be active people of the caller's organization** (and
  the lead must hold Audit Lead). Before, any user id was stored and the assignee was emailed.

## 14. Build log, workstream A (branch `claude/audit-auditor-roles`, from origin/master ea63b579)

Research (CLAUDE.md): CISO Assistant (intuitem) uses domain-scoped built-in groups with an Auditor group; community
edition believed AGPL, enterprise directory commercial. Eramba names an auditor and an evidence owner on each audit
record. Neither has code worth reusing here, and no dependency is added; the per-audit team follows Eramba's
per-record idea.

| Part | Where |
| --- | --- |
| Roles, capabilities, `role_combination_error` | `core/rbac.py` |
| `grid_audit_team` table and once-per-schema lead backfill | `database.py` |
| Team service and access rules | `modules/grid/team.py` |
| Route checks (team read, team work, review rules, finding capabilities, sign-off, reports, team and owner routes) | `modules/grid/routes.py` |
| One-step review with reason, bulk review rules, lock on finding stages, owner answers | `modules/grid/data_service.py` |
| Team rule for search and related records | `modules/governance/entity_scope.py` |
| Grant rule, Internal/External switch, import rule, "Roles to fix" chip | `modules/launcher/routes_admin.py`, `_route_helpers.py`, `_user_import.py`, `admin_users.html` |
| Team card, one-step reject, bulk reject reason | `static/js/grid_index.js`, `modules/grid/templates/index.html` |
| Findings assigned to you | `static/js/grid_my_findings.js`, `modules/grid/templates/assignments.html` |
| Tests | `tests/test_grid_audit_team_roles.py`, `tests/test_auditor_type_toggle.py` |

### 14.1 Review fixes before merge (2026-12-02)

A review of the branch found two workflow integrity holes. Both are fixed, with tests.

1. **A finding could skip its management decision.** `PUT /grid/api/ncs/{id}` with `cap_status` Closed or Approved,
   or the old `status: closed`, moved the stage directly. Now:
   - the plain edit refuses `cap_status` and `status` (422);
   - `update_nc` no longer writes them;
   - advance stops at CAP Submitted (409);
   - the management decision applies only to a submitted plan (409).

   On the finding page, the old Open/Closed select is gone, and the Approve/Reject form shows only at CAP Submitted.
   - Cost: a lead cannot close a finding in one click any more; they step it through.
   - How to change: allow a lead-only close step in `advance_cap_status`.
2. **A locked audit's signature could be replaced.** `sign_off_audit` overwrote a signature without checking the lock.
   Now a locked audit refuses new or changed signatures (423). Even before the lock, one person's signature is not
   replaced by another's (409); an Audit Lead revokes it first, which also unlocks.
   - Cost: a second reviewer cannot silently take over.
   - How to change: the `held` check in `sign_off_audit`.

Two backend failures from the first full run are also fixed:
- `test_entity_scope` needed the Compliance Manager on its hand-written finding list (D4);
- one AI governance test used a fixed due date of 2026-12-01, which became a past date on 2026-12-02.

## 15. Build log, workstreams B and C (branch `claude/audit-findings-control-tracking`, from origin/master 3dd8dd7b)

Owner instruction 2026-12-03: "start workstream B and C" (chat confirmation, not sign-off). Scope is slice 2 of
section 9 plus B4 (D6 was adopted on 2026-12-01). CSV export goes with workstream E, bulk actions with D.

Research (CLAUDE.md): nothing here is new to this codebase. Finding history follows `grid_assignment_events`, finding
comments follow `grid_control_comments`, and time in status is one column. CISO Assistant and Eramba were read for
workstream A (section 14); no dependency is added.

### 15.1 What is built

| Part | What | Where |
| --- | --- | --- |
| B1 | `grid_nc_events`: one row per change, written in the same transaction as the change; History tab | `database.py`, `modules/grid/data_service.py`, `static/js/grid_index.js` |
| B2 | `grid_nc_comments`; Comments tab; external auditors may comment (read-only exception) | same, plus `core/rbac.py` |
| B3 | Six tiles on the findings page; each sets a URL parameter (`?view=past_due` and so on) | `static/js/grid_index.js`, `modules/grid/templates/index.html` |
| B4 | A rejected file the uploader has not replaced shows as "Re-submit evidence" in their My Work; the control drawer offers "Raise a finding from this rejection" | `modules/launcher/my_work_service.py`, `static/js/grid_index.js` |
| B6 | Per-audit reference `F-001`: a counter on the audit, never re-used; back-filled once per schema | `database.py`, `modules/grid/data_service.py` |
| C1 | `grid_controls.status_changed_at`, set on every status change including the automatic one after a review | `modules/grid/data_service.py` |
| C2 to C5 | `/grid/api/audits/{id}/tracking`: tiles, ageing buckets, waiting on, ten longest waiting, file review counts; tiles filter the control list through `?controls=` | `modules/grid/tracking.py`, `static/js/grid_index.js` |

### 15.2 Decisions taken while building (chat confirmation, not sign-off)

Each one says what was chosen, why, what it costs and how to change it.

| Decision | Why | Cost | How to change it |
| --- | --- | --- | --- |
| Comments on a finding are refused once the audit is locked (423) | A locked audit is the signed record; the review asked for locked means unchanged | An outside auditor cannot ask a question on a signed audit; they use the auditor room | the lock check in `add_nc_comment` |
| Who may comment: anyone who may read the finding (`grid.finding.comment`, the same roles as `grid.finding.view`) | The Compliance Manager decides plans and needs to discuss them; the external auditor reviews them | Compliance Managers gain one GRID write | `grid.finding.comment` in `core/rbac.py` |
| History stores which field changed, never the old text | Old text can hold personal data the editor meant to remove | You cannot see what a description said before | `_nc_event` callers |
| Waiting on: a file or an answer awaiting review counts first, then no assignee, then the assignee | Whoever must act next is the one who holds it; an unassigned control with a file awaiting review is held by the reviewer | none known | `waiting_on` in `modules/grid/tracking.py` |
| Controls changed before this release show "at least N days" (their creation date) | The real date of their last change was never recorded | Old ageing reads high | none needed; it corrects itself on the next change |
| Comments are capped at 4,000 characters | A comment is a note, not a document | Long notes must be split | `_COMMENT_MAX` |

### 15.3 Found while building, fixed in this branch

- **Evidence could be linked to or unlinked from a finding of a locked audit.** Both now refuse with 423, like every
  other change to a locked audit.
- **Clearing a finding's assignee sent an empty string into an integer column** (refused by PostgreSQL). An empty choice
  now means unassigned.
- **A workstream A browser test** looked for any "Reject" button on the audit page; the new "Rejected" count matched
  it. The test now looks inside the control drawer.

### 15.4 Verification (2026-12-03)

| Check | Result |
| --- | --- |
| New backend tests `tests/test_grid_findings_tracking.py` | 10 passed |
| Existing GRID, My Work, role, read-only, entity scope and readiness tests (35 files) | 265 passed |
| All GRID browser tests, strict CSP, with axe on the new parts (`tests/ui/*grid*`) | 44 passed (4 new) |
| Real PostgreSQL 18 lane `tests/test_postgres_init.py` (own container, removed after) | 105 passed, including the new lane test |
| `scripts/capability_inventory.py --check`, `node --check` | clean |

Not run locally: the full backend suite and the full browser suite (CI runs the backend suite on the pull request).

## 13. Change log

| Date (CAT) | Change |
| --- | --- |
| 2026-11-30 | Plan drafted from the GRACE screenshots and a code check at ea63b579. Nothing built. |
| 2026-12-01 | Owner adopted all recommendations. Workstream A built on `claude/audit-auditor-roles` (section 14). |
| 2026-12-02 | Review fixes: finding stage only through its own steps; locked sign-offs immutable (section 14.1). |
| 2026-12-03 | Workstreams B and C started on `claude/audit-findings-control-tracking` (section 15). |
