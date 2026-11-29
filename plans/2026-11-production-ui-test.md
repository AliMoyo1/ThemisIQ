# Production test of every page and button (2026-11-24)

Owner request in chat: test all functions and buttons in the system, as the super admin signed in on Chrome, to prepare for a real audit. Update this plan with each result. Decisions below are chat confirmation, not sign-off.

Target: https://app.themisiq.net, running 6084f9e (all PRs through 55). PR 56 and the Sentinel AI error fix (branch `claude/sentinel-ai-errors`) are not deployed, so the known Sentinel findings A2 to A7 still apply there.

## Safety rules for this test

- **Tier 1 (running now): read-only.**
  - Open every page and sub-page.
  - Use controls that do not change data: tabs, filters, search, sort, pagination, opening and closing record drawers and modals, view toggles, and the help panel.
  - Record per page: whether it loads, console errors, failed requests (4xx/5xx), and visible error text.
- **Tier 2 (needs the owner's choice): actions that write.**
  - Covers create, edit, delete, workflow moves, AI buttons, exports and downloads, and anything that sends mail or notifications.
  - Production is the audit's evidence. Every test record and every deletion stays in the immutable audit trail that an auditor will read.
  - Recommended: run Tier 2 on a local copy of the same code with seeded data. Only if the owner chooses, run a small set in production on clearly labelled `ZZ TEST 2026-11-24` records that are removed afterwards.
- **Never in this test:**
  - changing users, roles, passwords, MFA, API keys, webhooks, email settings, the AI policy or organization settings;
  - deleting or editing real records;
  - signing out;
  - sending mail to real people.
- **Privacy:** results record page names, status codes and error text only, never personal data from records.

## Inventory

87 server pages, plus the sub-pages each module's page script routes to:
- Sentinel: 19
- BCM: 16
- ERM: 13
- ORM: 9
- GRID: 9

Admin and super-admin pages are tested read-only.

## Results

Legend:
- OK: loads, with no console errors and no failed requests.
- WARN: loads, with a non-blocking problem.
- FAIL: broken.

### Tier 1: pages

| Area | Page | Result | Notes |
| --- | --- | --- | --- |
| Platform | every page | FAIL | `/api/notifications` 500 on every page (the bell). P1. |
| Platform | / Command Centre | WARN | Loads; only the bell fails. |
| Platform | /my-work | WARN | Loads; only the bell fails. |
| Platform | /my-dashboard | OK | Redirects to Command Centre. |
| Platform | /projects | OK | Removed 2026-11-24 |
| Platform | /tasks | FAIL | `/api/tasks/stats` 500, so the board's counts are missing. P2. |
| Platform | /workflows | OK | Removed 2026-11-24 |
| Platform | /calendar | OK | |
| Platform | /reports | OK | Removed 2026-11-24 |
| Platform | /analytics | OK | |
| Platform | /metrics | OK | Removed 2026-11-24 |
| Platform | /timeline | FAIL | `/api/timeline` 500, so the governance timeline is empty. P3. |
| Platform | /risk-register | OK | Removed 2026-11-24 |
| Platform | /vendors | OK | |
| Platform | /people | OK | Removed 2026-11-24 |
| Platform | /profile | OK | |
| Governance | /governance/, /attention/, /changes | OK | |
| Governance | /group/figures/, /group/rooms/ | By design | 404 for an account without group roles. The super admin holds none. |
| ARIA | /, /documents, /frameworks, /mapping, /risks, /templates, /ask, /ai-generator, /audit-log | OK | Removed 2026-11-24 |
| Evidence | /, /batch/, /companies/, /group/ | OK | |
| Evidence | /group/adoption/, /group/cases/, /group/requests/ | By design | 403 without group roles. |
| GRID | /, /audits, /controls, /evidence, /findings, /frameworks, /reports, /vendors, /assignments/, /reuse/ | OK | Removed 2026-11-24 |
| Sentinel | /ropa | FAIL | "Failed to load records". See P4. |
| Sentinel | dashboard, dpia, breaches, dsr, vendors, consent, reports, controllers, dataflows, jurisdictions, lia, notices, policies, retention, security, training, transfers, chat | OK | AI buttons still refused by the AI policy (personal data not allowed). |
| BCM | all 16 pages | OK | Removed 2026-11-24 |
| ERM | all 13 pages and Scenario Studio | OK | |
| ORM | /, events, indicators, assessment, ai-controls, aims, reports, chat | OK | Removed 2026-11-24 |
| ORM | /orm/rcsa | WARN | The menu link works, but reloading or opening the address directly gives 404. See P5. |
| AI Governance | all 14 list pages, plus new assessment | OK | |
| Admin | users, ai-policy, api-keys, connectors, diagnostics, email, frameworks, logs, security, webhooks | OK | Read only. Diagnostics: email NOT CONFIGURED, backup freshness not visible to the app (host-managed), worker and scheduler available. |
| Other | /super-admin/, /readiness, /evidence-campaigns | OK | |

### Tier 2: actions (production, test records only)

| Area | Action | Result | Notes |
| --- | --- | --- | --- |
| GRID | New Audit form, create | OK | Audit 10 created with 11 controls; the page opened the new audit. Framework list limited by P7. |
| GRID | Control drawer: status, due date, notes, comment, checklist item | OK | All saved (200/201). Counters stale (P9). |
| GRID | Control drawer: suggested ARIA policies | FAIL | 500 (P8). |
| GRID | Evidence upload | OK | 201; file listed with uploader and date. |
| GRID | Evidence approve | OK | Status Approved; activity logged. |
| GRID | Evidence approval history | WARN | Empty after approval (P10). |
| GRID | Audit stage Planning to Active | OK | Clicking the step label works. The steps are clickable boxes, not buttons, so they cannot be reached by keyboard (accessibility). |
| GRID | New Finding, edit (assignee, due date, RCA, CAP, preventive), advance Open to Closed | OK | All 7 stages advanced with 200s. The same account raised, approved and closed it. |
| GRID | Conclusion, lead sign-off, reviewer sign-off, lock | WARN | All worked, but the same person signed both roles (P11). After the lock, a change is refused (423). |
| GRID | Reports: PDF, Word, board PDF, board Word for audit 10 | OK | Valid files (about 290 KB), 4 to 5 s each. |
| ARIA | Add Document (form post) | OK | DOC-0005 listed. |
| ARIA | Edit: upload revision (DOCX), apply branding template | OK | Revision v1.00.2 recorded; template applied, download offered. |
| ARIA | Edit: status Approved, Save | WARN | Accepted with no approver (P13). |
| ARIA | Ask ARIA | FAIL as super admin | "Temporarily unavailable" in 389 ms (P14). |
| Sentinel | New DPIA panel, create | OK | Toast "DPIA created"; listed. |
| Sentinel | DPIA update (status, necessity, risk), DPIA PDF | OK | Valid PDF of about 297 KB. |
| Sentinel, ERM, BCM, ORM, Platform | Create, read and update: RoPA, breach, ERM risk, BCM plan, BCM incident, ORM event, task | OK | Each listed on its page. Cross-module tasks appear automatically (breach response, finding, evidence review). |
| Platform | Calendar event create | Refused | 400 "organization required" for the org-less super admin (P16). |
| Evidence Vault | Upload (filing scope, title, description) | OK | Duplicate detection: the same file as the GRID upload gave 409 and the dialog offered the existing copy. GRID evidence, findings, breaches and incidents appear in the Vault automatically. |
| GRID | Delete audit (locked and signed) | WARN | Deleted (P17); the finding and GRID evidence cascaded. |
| ARIA | Del document | OK | Removed from the register. |
| All | Delete DPIA, RoPA, breach, ERM risk, BCM plan, BCM incident, ORM event, tasks | OK | Each 404 afterwards. Vault delete archives (status `archived`), by design. |

### Tier 3: connections, reports, resilience (2026-11-24, owner asked "did you also test the connections within the modules, test the reports, and every other functional thing like dependencies in resilience")

| Area | Action | Result | Notes |
| --- | --- | --- | --- |
| Reports page | Quick run of all 18 report types (compliance summary, risk, audit status, privacy overview, BCM readiness, SLA, executive brief and summary, 5 BCM reports, 3 audience presets, 2 AI registers) | OK | 16 complete in under 1 s. The 2 AI registers queue as background jobs and completed. A 3rd register job is refused while 2 are queued (by design). |
| Reports page | For each run: PDF document, CSV export, print view | OK | All valid. `?format=xlsx` on a run export returns CSV. |
| Module exports | BCM, ERM, ORM board report PDF; BCM, ERM, ORM CSV; Sentinel RoPA, breach and compliance PDF and Excel; Sentinel audit pack and audit CSV; ARIA Excel register | OK | All valid files. Board reports offer PDF or Excel only. |
| BCM dependencies | Create process, system and vendor nodes; connect; graph; impact analysis | OK | A vendor failure flags the system and the process. Direction is "dependency → affected", as the form says. Two BCM dialogs show "?" instead of a close "×" (P18). |
| BCM BIA | Create with RTO, RPO, MTPD and financial impact; seed standard rows; add a resource; calculate | OK | Composite score and MTPD guidance returned. |
| BCM exercises | Create, readiness checklist, participants, confirm, ready, running, inject, corrective action, completed awaiting review | OK | Controls enforced: no "ready" before readiness and confirmations; no sign-off before actions are verified by the assigned reviewer with Vault evidence; no report before closure. |
| BCM | Contact, comms template, incident linked to a plan | OK | |
| Connections | Link a BCM plan to an ERM risk ("mitigates") and a RoPA to the risk ("related") | OK | Both sides show the link. The Connected view lists both. |
| Connections | RoPA spawn DPIA | OK | The DPIA is created and linked back (`dpia_id`). |
| Connections | Automatic: breach → ERM risk, BCM incident, risk-register entry; finding → ERM risk and NC escalation risk; incident → risk entry, Vault record, response task | OK | These work, but deleting the source leaves the children behind (P19). |
| Search | Topbar search for the test records | OK | Finds records across modules, including the automatic ones. |
| Cleanup | Delete all Tier 3 test records | WARN | Started exercises cannot be deleted or cancelled (by design). Deleting its plan and its action task gives a 500 (P20). The plan is archived and the task marked done. |

### Not covered, and why

- **AI features:** every AI call from the super admin is refused because the account has no organization (P14). Sentinel AI for org users is refused by the AI policy (personal data not allowed), as found on 2026-11-19.
- **Role-based views:** business unit scoping, read-only auditor, DPO and other role limits. The super admin bypasses unit scope, so an org user must check these. Production passwords cannot be used by the tester.
- **Org-only features:** calendar events, the AI policy page, group oversight (P14, P16).
- **Excluded by the safety rules:** users, roles, MFA, passwords, API keys, webhooks, email settings, connectors, the AI policy, organization and framework activation, super-admin organization changes.
- **Not reached in the time:** AI Governance writes (register an AI use, assessment, decision, review pack), workflow designer, projects, vendor directory add, ERM Scenario Studio writes, BCM exercises and BIA writes, Sentinel DSR, consent, LIA, transfer and notice writes. All of these pages load cleanly (Tier 1).

### Tier 1: in-page controls

| Area | Control | Result | Notes |
| --- | --- | --- | --- |

## Findings

| # | Severity | Where | Finding | Status |
| --- | --- | --- | --- | --- |
| P1 | High | `modules/launcher/routes_platform.py:48` `/api/notifications` | The SQL text has a literal `LIKE '/ai-governance/literacy%'` while also passing parameters. The PostgreSQL driver reads `%'` as a placeholder and fails, so notifications never load on any page. SQLite accepts it, so tests passed. Fix: pass the pattern as a parameter. | Fixed on branch (fix log F-P1) |
| P2 | Medium | `routes_platform.py:755` `/api/tasks/stats` | `t.due_date < CURRENT_DATE`: `due_date` is TEXT, and PostgreSQL has no text-to-date comparison. Fix: compare with today's ISO date as a parameter. | Fixed on branch (fix log F-P2) |
| P4 | High | `static/js/sentinel_index.js:622` RoPA register | The overdue count compares with `now`, which is not defined in that function (`today` is). Once any record has a review date, the code throws, and the whole register shows "Failed to load records". Production has such records, so the RoPA register cannot be opened. | Fixed on branch (`now` to `today`) |
| P5 | Low | `modules/orm/routes.py:42` | `rcsa` is missing from the server's ORM page list, so reloading the RCSA page or opening a saved link gives 404. | Fixed on branch |
| P6 | High (configuration) | Production | Email delivery is not configured (Diagnostics). No reminders, escalations, assignment or approval mail reach anyone. An auditor asking how owners are alerted will see none sent. Owner step: set up the managed sender identity. | Open, owner |
| P7 | High (configuration) | Admin, Framework Management | 13 of 16 frameworks are inactive, including ISO 27001:2022, PCI DSS v4.0, SOC 2 Type II, Zimbabwe CDPA, ISO 42001 and GDPR. New audits can only pick ISO 31000, 45001 or 50001. Dashboards and compliance statistics count only active frameworks; the Command Centre shows 0% overall. The two existing audits use PCI DSS, SOC 2 and CDPA. Owner decision: turn on the frameworks in scope for the audit. | Open, owner |
| P8 | Medium | `modules/grid/data_service.py:2820` suggested policies | Uses `INSTR`, which PostgreSQL lacks. Every GRID control drawer gets a 500 for its suggested ARIA policies, so no suggestions ever show. | Fixed on branch (fix log F-P8) |
| P9 | Low | GRID control drawer | After an upload or a comment, the headings still read "Evidence Files (0)" and "Comments (0)" while one of each is listed. | Fixed on branch (fix log F-P9) |
| P10 | Medium | GRID evidence, Approval history | The quick Approve sets the file's status and writes the activity log, but the Approval History dialog lists only staged approvals (`grid_approvals`). Right after approving, it says "No approval history for this file". An auditor would read that as unapproved evidence. | Fixed on branch (fix log F-P10) |
| P11 | High | `modules/grid/data_service.py:2373` `sign_off_audit` | The reviewer sign-off checks only that a lead has signed, not that the reviewer is a different person. One account signed audit 10 as both lead and reviewer, then locked it. There is no four-eyes control on audit sign-off. | Fixed on branch (fix log F-P11) |
| P12 | Low | ARIA, Edit Document | The Review Cycle is only a helper for the next review date and is not stored, so the edit form always shows "Manual" even when the document was created as Annually. | Fixed on branch (fix log F-P12) |
| P13 | High | ARIA legacy documents | A document created through Add Document can be saved as "Approved" by its own creator, with no approver and no approval record. Only documents brought in through guided import use the managed submit and approve workflow. An auditor would find "Approved" policies with no approval trail. | Fixed on branch (fix log F-P13) |
| P14 | Medium | AI, as the super admin | The super admin has no organization (`/api/admin/ai-policy` answers "Choose an organization"). Every AI call from this account is refused and shows "temporarily unavailable", while the AI capability badge says "available". AI cannot be tested from this account; it needs an org user. | Re-diagnosed (F-P14) |
| P15 | High (privacy) | `static/js/shell_telemetry.js`, live PostHog EU project | Inside the signed-in app, PostHog loads with autocapture on, session recording on (`posthog-recorder.js`, uploads to `eu.i.posthog.com/s/`), exception and dead-click capture and surveys. Each user is identified with email, name and role. Recordings and autocapture send screen content (DPIAs, breaches, RoPA, people's names) to a third-party processor. Cloudflare Web Analytics is also injected at the edge. This needs a RoPA and processor entry, a transfer assessment and a privacy notice at least. Recommended: turn off session recording and autocapture in the app, identify by an opaque ID only, or remove PostHog from signed-in pages. | Code fixed on branch (F-P15); owner steps remain |
| P16 | Low | Calendar and other org features, as the super admin | Creating a calendar event as the super admin gives 400 "organization required", because this account has no org (as P14). Expected, but it means this account cannot exercise org-only features. | Note |
| P17 | Medium | GRID, Delete audit | A locked audit signed by lead and reviewer was deleted with one click and one confirm. Its finding and GRID evidence went with it; the Vault copy stayed until archived by hand. The lock stops edits (423) but not deletion. A signed audit should be retained or need a second person to delete. | Fixed on branch (fix log F-P17) |
| P18 | Low | `static/js/bcm_index.js` (2 dialogs) | The close button shows "?" instead of "×" (a character lost in encoding). | Fixed on branch (fix log F-P18) |
| P19 | Medium | Cross-module automation | Deleting a source record (breach, finding, incident) leaves its automatic children: ERM risks such as "Data Breach Risk: …" and "Audit Finding Risk: …", BCM "DATA BREACH" incidents, risk-register entries (one open "NC Escalation"), and Vault records. In the audit these read as open risks for things that no longer exist. Either cascade, or flag the children "source deleted". | Fixed on branch (fix log F-P19) |
| P20 | Medium | BCM plan delete, task delete | When a started exercise references a plan or an action task, deleting the plan or the task gives a 500 "Something went wrong", not a clear refusal (a foreign key). | Fixed on branch (fix log F-P20) |
| P3 | Medium | `routes_platform.py:1360` `/api/timeline` | Uses `sql_date_offset` (text) against `audit_log.created_at`, which is TIMESTAMPTZ on PostgreSQL. Fix: `sql_date_ts`. | Fixed on branch (fix log F-P3) |

## Fix log (2026-11-28, branch `claude/production-readiness` from master 7b21a437)

Owner request in chat: "check the results from the test records, start the fixes and do ALL necessary tests, we are now getting ready for deployment." Then, mid-work: "the main super admin account which manages everything including org creation should not be under any organization", and "each org has a super admin account". Decisions are chat confirmation, not sign-off.

| Fix | Finding | Change | Test |
| --- | --- | --- | --- |
| F-P1 | P1 bell 500 | The literacy pattern is a parameter in `/api/notifications` and in My Work's unread notifications (`my_work_service.py`, same bug, failing quietly). | `test_p1_*` (a connection that formats like psycopg2), real-PG crawl |
| F-P2 | P2 task counts 500 | Overdue compares the TEXT `due_date` with today's ISO date as a parameter. | `test_p2_*`, crawl |
| F-P3 | P3 timeline 500 | `sql_date_ts` (date) instead of `sql_date_offset` (text) for `audit_log.created_at`. | `test_p3_*`, crawl |
| F-P4 | P4 RoPA register | `now` to `today` (done 2026-11-24). | `test_p4_*` |
| F-P5 | P5 RCSA reload 404 | `rcsa` added to the ORM page list. | `test_p5_*` |
| F-P8 | P8 suggested policies 500 | Attached ARIA ids parsed in Python; no `INSTR`. | `test_p8_*`, crawl |
| F-P9 | P9 stale counts | The drawer counts update when the evidence and comment lists re-render. | browser check |
| F-P10 | P10 empty approval history | The history adds the file's direct decision (who, when, outcome) when no stage decided it. The reject flow picks the newest staged approval by id. | `test_p10_*` |
| F-P11 | P11 no four eyes | The lead and the reviewer must be different people, whichever signs second (409 with the reason). The GRID page shows the server's reason. | `test_p11_*` |
| F-P12 | P12 "Manual" label | The edit option reads "Keep the date below" under "Recalculate the next review date": the field was always a helper. | none (label) |
| F-P13 | P13 self-approval | The creating account (`owner_user_id`) can never approve. An approval records the approver's name, `reviewed_by` and `reviewed_at`, and writes "Approved document" to the audit log. A typed approver is ignored. | `test_p13_*` |
| F-P14 | P14 AI as super admin | Re-diagnosed. The AI badge said "available", so the account was bound to an organization: startup bound every org-less user, super admins included, to the default org on every start (see F-SA). Ask ARIA hid every refusal as "temporarily unavailable"; it now shows the policy's own sentence, and its browser-sent history is limited to user and assistant turns. | crawl; `test_assistants_*` |
| F-P15 | P15 analytics | Signed-in pages: no session recording, no autocapture, no surveys, no dead-click or exception capture, query strings stripped, a person identified by opaque id and role only (no email, no name). Pageview counts remain. | `test_p15_*` |
| F-P17 | P17 signed audit deleted | A locked audit, or one with any sign-off, cannot be deleted (409). Removing one now means revoking sign-offs first, which is logged. | `test_p17_*` |
| F-P18 | P18 "?" close | `&times;` in both BCM dialogs. | `test_p18_*` |
| F-P19 | P19 orphans | `core/auto_children.py`. Deleting a breach, GRID finding or BCM incident closes the risk-register entries, ERM risks and the escalated BCM incident made from it, with a note. Regulator deadlines made from a breach are removed while still pending and noted once acted on. Called from the four delete routes, including audit delete. | `test_p19_*` |
| F-P20 | P20 500 on delete | App-wide handler: a foreign-key conflict is a 409 that says the record is still used (PostgreSQL and SQLite). | `test_p20_*` |
| F-SA | Platform super admin bound to an org | `main.bind_users_to_default_org`. Ordinary org-less users still join the default org. The platform super admin (`is_super_admin=1`) is never bound, and is released from the default org where earlier starts bound it (only there). Each organization's own super admin holds the role with `is_super_admin=0` and keeps its organization. | `test_the_platform_super_admin_*`, crawl (org_id None after startup) |
| F-AI | Canned AI content | BCM plan generator and the BCM, ERM and ORM chats raise "AI unavailable" or the policy refusal instead of returning invented text (the stub plan could be saved as a real plan). Board narratives keep a labelled fallback that no longer blames a missing API key. The BCM and ORM pages show the server's sentence. | `test_assistants_*`, `test_board_narrative_*` |
| F-MFA | New, found by the real-PG crawl: Admin, Security could not save the MFA requirement | `PUT /api/admin/security-settings` saved through Sentinel's `set_setting`, which since an earlier change accepts only Privacy keys, so every save was a 500 and MFA could not be required. It now writes the one setting itself. | `test_an_administrator_can_save_the_mfa_requirement` |
| F-SEN | New, found by the crawl (P21, high): five Sentinel registers could never save a record | The create helpers for privacy notices, international transfers, retention rules, security measures and Sentinel policies write columns no table had (`recipient_name`, `safeguard`, `regulation`, `disposal_method`, `owner`, `policy_type`, `description`, `audience`, `content`, `published_date`). Every create failed on SQLite and PostgreSQL alike; production pages loaded only because the lists were empty. The columns are added by migration. The policy type filter and the retention review reminder read the new and the legacy column. | `test_the_five_sentinel_registers_can_save_a_record`, `test_policies_filter_*` |
| F-DEC | New, found by the crawl (P22): ERM dashboard 500 on PostgreSQL | psycopg2 returns NUMERIC/AVG/ROUND as `Decimal`, which JSON cannot serialise. The PG row wrapper now returns int or float as SQLite does, for every endpoint. | `test_postgresql_numeric_values_*` |
| F-NN | New, found by the crawl (P23): a missing required field was a 500 | App-wide: a NOT NULL violation (PostgreSQL or SQLite) is a 400 that names the field. 30 create routes in ERM, ORM, Sentinel and Readiness reached the database with an empty body. | `test_a_missing_required_field_*` |
| F-LEG | New, found by the crawl (P24): legacy evidence refusal was a 500 | The legacy reconciliation refusal is its own exception, answered with 403 app-wide (5 routes in GRID, BCM and the Vault). | `test_legacy_evidence_refusal_*` |
| F-RPT | New, found by crawl 4 (P25): reports failed when run by the org-less platform super admin | The report envelope added the Needs Attention summary for anyone with the capability, but that view refuses an author with no organization, so the whole report (and the executive summary) failed with 500. The section is now left out for an author without an organization. | crawl 5 |
| F-UNIQ | New, found by crawl 4 (P26): a duplicate value was a 500 on PostgreSQL | App-wide: a unique violation is a 409 "already exists" (SQLite already answered 409 through F-NN's handler). Seen on framework controls with a repeated reference. | crawl 5 |
| F-CACHE | Browsers keep old scripts for 7 days | Version tags on the changed scripts: `sentinel_index.js?v=2`, `grid_index.js?v=2`, `bcm_index.js?v=2`, `orm_index.js?v=2`, `shell_telemetry.js?v=2`. | `test_changed_page_scripts_*` |

Decisions (chat confirmation, not sign-off):

- **D-F1: Children of a deleted record are closed, not deleted.**
  - Why: a person may have worked on them, and the closure note keeps the trail. Pending regulator deadlines are the exception: nobody acted on them, and an open deadline for a breach that does not exist misleads.
  - Cost: closed rows remain in the registers.
  - Change: `core/auto_children.py`.
- **D-F2: A signed audit is kept.**
  - Why: sign-off is the audit's evidence.
  - Cost: removing one now takes revoking sign-offs (logged) then deleting.
  - Change: `audit_is_signed_or_locked` in `modules/grid/data_service.py`.
- **D-F3: Analytics stay, with the privacy defaults above.**
  - Why: pageview counts are useful; screen recording of compliance records is not proportionate.
  - Cost: no click heatmaps or replays.
  - Change: `static/js/shell_telemetry.js`.
  - Owner: disable recording in the PostHog project too, add PostHog and Cloudflare to the RoPA as processors, and decide on Cloudflare Web Analytics (an edge setting, not in the code).
- **D-F4: The super admin is released only from the default organization.**
  - Why: that is the only place the startup bug put it.
  - Cost: none expected.
  - Change: `bind_users_to_default_org` in `main.py`.
  - Owner: run the read-only check before deploying (handoff below).

### Test results (2026-11-28)

| Suite | Result | Notes |
| --- | --- | --- |
| New regression tests | `tests/test_production_readiness_fixes.py` 36 passed, `tests/test_sentinel_ai_errors.py` 5 passed | One or more per fix. |
| Full backend suite | 3596 passed, 2 failed, 102 skipped (57 min) | Both failures came from this change and were fixed in c75d40ec. The AI register still called four assistants "labelled", and the cleanup helper used the retired table's name as a key. Re-run: 53 passed. The 102 skips are real-PostgreSQL lane tests. |
| Full browser suite | 829 passed, 1 failed, 2 skipped (45 min) | The failure was a test that looked for `orm_index.js` by its exact address; the version tag changed it. It now matches the prefix. Re-run: 7 passed. |
| Real-PostgreSQL lane (`tests/test_postgres_init.py`, PG18) | 101 passed (11 min) | |
| Route inventory (`capability_inventory.py --check`) | matches | No route added or removed. |
| `git diff --check` | clean | |
| Real-PostgreSQL crawl | no unhandled exception on 1,309 routes x 10 personas | See below. |

### Real-PostgreSQL crawl (2026-11-28)

The real app (startup, migrations, schedulers) runs against a throwaway PostgreSQL 18 container. The script is `pg_crawl.py` in the session scratchpad, not committed.

Personas:
- the platform super admin;
- org admin, DPO, compliance manager, risk owner, BCM manager, audit lead, external auditor and employee, in a business unit;
- a second organization created through `/super-admin/api/orgs`, with its own super admin by role.

Records are seeded through the app's own API, one per module. Then:
- every one of the 1,309 routes is called with GET by every persona;
- every POST and PUT gets an empty body, and every DELETE a non-existent id, by every role that can write.

| Run | Code | Server errors (5xx) | Notes |
| --- | --- | --- | --- |
| crawl 2 | before F-SEN | 0 on GET, 2 AI 503 | Seeding refused: the seeding persona lacked module rights, so this measured only empty pages. |
| crawl 3 | commit 06cd729d minus later fixes | 135 (50 of them designed AI 503s) | Found F-MFA, F-SEN, F-DEC, F-NN, F-LEG. |
| crawl 4 | plus F-SEN, F-DEC, F-NN, F-LEG, F-MFA | 16 | Remaining: designed AI answers (no key locally), F-RPT, F-UNIQ. |
| crawl 5 | plus F-RPT, F-UNIQ | 11, all designed AI answers | No unhandled exception on any route for any persona. The 11 are AI features explaining themselves with no key in the local copy ("not configured", "AI features require an organization context", "an administrator must approve your organization's AI policy"). GRID and BCM answer some of these with 502 where 503 or 403 would be more exact; the sentence shown is correct (low, left as is). |

Confirmed on PostgreSQL in crawl 4:
- the platform super admin has `org_id=None` after startup;
- an organization's own super admin created through the super-admin route keeps `org_id=2` with `is_super_admin=0`.

## Change log

- 2026-11-24: plan written; Tier 1 started.
- 2026-11-24: Tier 1 pages done.
  - Every page was visited in Chrome as the super admin, recording failed requests and visible error text.
  - The site refuses to load inside frames (anti-clickjacking header), which is correct, so pages were visited one by one.
  - The browser console tool captured nothing on this site, so script errors that a page catches show up only as on-page error text.
- 2026-11-24: owner in chat: "you can create test data, audits, policies or what ever is necessary to conduct all tests. just make sure to delete or archive."
  - Tier 2 runs in production on records named `ZZ TEST 2026-11-24`, owned by the System account only.
  - Every record created is listed below and removed at the end.

- 2026-11-24: Tier 2 done for GRID, ARIA, Sentinel, ERM, BCM, ORM, Evidence Vault and tasks.
  - The owner clicked OK on one native Lock confirmation. After that, page confirmations were auto-accepted on test pages only.
  - Cleanup finished: every test record deleted or archived (table below).
  - What stays: immutable audit trail entries for the test actions, and the one Ask ARIA question log entry.

## Test records created (to remove)

| Module | Kind | ID | Removed |
| --- | --- | --- | --- |
| GRID | Audit "ZZ TEST 2026-11-24 audit" (ISO 31000, 11 controls) | 10 | Removed 2026-11-24 |
| GRID | Evidence file ZZ-TEST-evidence-2026-11-24.txt on control 358 | 6 | |
| GRID | Checklist item, note and comment on control 358 | n/a | Removed with the audit 2026-11-24 |
| GRID | Finding "ZZ TEST finding" (closed) | NC 1 | Removed 2026-11-24 |
| GRID | Audit 10 is locked and signed by lead and reviewer | 10 | Deleted through the audit's Delete button (see P17) |
| ARIA | Document "ZZ TEST 2026-11-24 policy" DOC-0005, with uploaded revision and branded file | doc 12 | Removed 2026-11-24 |
| ARIA | Ask ARIA chat "ZZ TEST: which policies cover risk management?" | chat | |
| Sentinel | DPIA "ZZ TEST 2026-11-24 DPIA" | 3 | Removed 2026-11-24 |
| Sentinel | RoPA "ZZ TEST 2026-11-24 RoPA" | 3 | |
| Sentinel | Breach "ZZ TEST 2026-11-24 breach" | 7 | Removed 2026-11-24 |
| ERM | Risk "ZZ TEST 2026-11-24 risk" | 50 | |
| BCM | Plan "ZZ TEST 2026-11-24 plan" | 1 | Removed 2026-11-24 |
| BCM | Incident "ZZ TEST 2026-11-24 incident" | 6 | |
| ORM | Event "ZZ TEST 2026-11-24 event" | 5 | Removed 2026-11-24 |
| Platform | Task "ZZ TEST 2026-11-24 task" | 23 | |
| Tier 3 | Dependency nodes 3, 4, 5 and their links; BIA 1; contact; comms template; incidents 5 and 7; ERM risks 48, 49, 51; RoPA 4; DPIA 4; links 42, 43; Vault 21; task 24 | various | Removed 2026-11-24 |
| Tier 3 | Risk-register entries 5, 6, 7, 8 (automatic) | various | Closed 2026-11-24 (delete closes them) |
| Tier 3 | BCM plan 2 "ZZ TEST 2026-11-24 plan" | 2 | Archived; delete gives a 500 (P20) |
| Tier 3 | BCM exercise 2 "ZZ TEST 2026-11-24 tabletop", completed awaiting review, and its action task 25 | 2 / 25 | KEPT: started exercises cannot be deleted or cancelled. Task marked done. Owner can leave it as a labelled test record. |
| Tier 3 | Report runs 14 to 31 | 14-31 | Scheduled for deletion on 2026-12-25 (the earliest allowed is 30 days) |
| Platform | Auto-created tasks: "BREACH: ZZ TEST... incident", "BREACH RESPONSE: ZZ TEST... breach", "Review evidence for: ZZ TEST... policy", "Address finding: ZZ TEST finding" | various | Removed 2026-11-24 |

## Post-merge integration review (2026-11-28)

PR #57 was merged into `origin/master` at `c9b0810fbec5ba33191e764dda5d9bd21a3d5e1e` while the earlier audit repair worktree was in progress. This section records only new checks and changes against that merged base. The earlier full-suite figures above belong to PR #57 and must not be described as a full green run on this integration branch.

| Area | Finding and repair | Verification |
| --- | --- | --- |
| GRID signed audit retention | PR #57 blocked deletion while a sign-off exists, but revoking both sign-offs and unlocking made the signed audit deletable again. Added a persistent `first_signed_at` marker, migration/backfill from historical sign-offs, lock time, or surviving revoke/lock activity log entries, and a delete guard for signed, locked, completed or closed audits and their findings. Locking also requires two distinct signers. | Signed/unlocked/changed-status, signed-finding and historical-revocation regressions passed in focused suite. |
| Generated children of deleted sources | PR #57 retired generated risk, incident and obligation rows after source deletion, on a separate best-effort connection. If retirement failed, live orphaned children remained. Moved retirement into the source deletion transaction for GRID, BCM and Sentinel. Active workflows now block source deletion until the flow is completed or cancelled. | Rollback-on-error and active-workflow regressions passed in focused suite. |
| GRID policy evidence | Manual suggestion and automatic ARIA policy attachment could include draft or out-of-scope documents. Enforced Approved state and actor scope on both the policy and target control, including automatic attachment and suggestions. | Approved/draft/foreign-organization and foreign-business-unit-control regressions passed in focused suite. |
| BCM advisory | The last-exercise signal included planned exercises. It now reads the latest completed exercise and reports none when no exercise is completed. | Planned-only and completed-exercise regressions passed. |
| Workflow source links | A missing source ID generated a broken `?open=:null` link. It now displays unavailable text; valid links encode the source type and ID. | Code review complete; full browser lane rerunning after a separate batch-upload race fix. |
| Sentinel copy | Broad GDPR wording on multi-jurisdiction pages could mislead users about the applicable law. Replaced it with jurisdiction-neutral copy. | Code review complete; live page review pending. |
| PostgreSQL audit migration | The first real-PostgreSQL run failed at schema initialization: `COALESCE` mixed a timestamp sign-off with a text lock time. Cast sign-off time to text in the historical backfill and the new-signoff write. | Full disposable PostgreSQL 18 lane: **102 passed**, exit 0, including historical sign-off and revoked-log regression. |
| Batch Vault filing scope | The batch page could receive an old staging response after the user cleared or changed the filing scope. That response replaced the scope warning and could leave a stale server copy attached to the row. The client now discards stale staged copies, retries staging for a newly chosen scope, and preserves the current action message. | Batch browser file: **11 passed**, including a new controlled late-response/discard regression. JavaScript syntax check passed. |

**Current test state:** focused backend suites `test_audit_post57_gaps.py`, `test_grid_nc_bu_isolation.py`, `test_production_readiness_fixes.py` and `test_advisor.py`: **55 passed** before the migration cast and historical-log additions; the final `test_audit_post57_gaps.py`: **7 passed**. The full disposable PostgreSQL 18 lane: **102 passed, exit 0**. Capability inventory, `pip check`, all **115** static JavaScript syntax checks, and the **4** Node unit tests: pass. `git diff --check`: clean after removing trailing whitespace. The first two local full browser runs exposed the test assertions and staging race described below; the third, after all three repairs, reached **100% with exit 0** and two expected skips. GitHub Actions on commit `c9592d65` passed the full backend suite with **68.21% coverage** (43% required), real-PostgreSQL security, PostgreSQL schema safety, Python compile/dependency audit, secret scan, JavaScript checks and browser smoke. The final browser-race change has not yet received its own exact-head CI at the time of this entry. Early full-suite runs were interrupted after further code-review findings; they are not results. A later parallel full backend/browser attempt was stopped because three long suites contended for this Windows test environment; it is also not a result. The slower local backend coverage duplicate was stopped when CI ran the exact branch head. A broad local `compileall` attempt collided with bytecode writes from concurrent test processes; the CI compile job passed. The live Chrome audit remains unverified because the browser usage gate previously refused further automation; these local regressions do not replace an end-to-end audit of every production button.

**Owner and release gates still open:** managed mail sender, active-framework selection, AI policy discrepancy, PostHog/Cloudflare processor review and edge analytics decision, live data reconciliation, production preflight, and an observed deployment health check. See `plans/2026-11-owner-decisions.md` and the deployment handoff. No production change was made by this integration review.

The audit-signature backfill can recognize current sign-offs, a stored lock time, and surviving lock/revoke activity log entries. A signature revoked before this migration with all corresponding log entries already purged cannot be inferred safely; include any such audits in the live-data review rather than inventing a signature date.

### Draft PR #58 verification update

The follow-up fixes were committed as `bde8daca` on `codex/audit-post57-gaps-2026-11-28` and opened as draft PR #58. On that exact commit, GitHub Actions passed the full backend test suite with **68.21% coverage** (43% required), real-PostgreSQL security checks, the PostgreSQL schema-safety workflow, Python compile/dependency audit, secret scan, JavaScript checks and browser smoke. The local disposable PostgreSQL lane passed **102 tests**. The full browser lane is skipped by CI on a pull request, so it runs locally.

The first local full browser run reached 100% with **two failed assertions**: ARIA dashboard report test expected no Chrome console error after deliberately returning HTTP 422, and vendor drawer test inspected text before its asynchronous profile request finished. Both tests passed when rerun alone. The ARIA fixture now returns a handled application refusal with HTTP 200, and the vendor assertion waits for the loaded text. Neither failure established a reproducible application defect.

The second full local browser run reached 100% with **one failure**: `test_batch_extracts_reviewable_source_anchored_docx_suggestions` saw a late staging response overwrite the message for a cleared filing scope. This was a real client race. The batch JavaScript now discards a stale staged copy, preserves the current message and retries staging only for the current scope. The failing test passed alone and the entire batch browser file passed **11 tests**, including the new deterministic late-response regression. The third full local browser run reached **100% and exited 0**, with two expected skips and no failures. PR #58 remains draft pending exact-head CI and the owner release gates above.

### Additions to PR #58 (2026-11-29, Claude, on the owner's go-ahead)

| Area | Change | Verification |
| --- | --- | --- |
| Script caching | `evidence_batch.js` changed in this PR but kept `?v=9`; `workflows.js` had no version at all. `/static` is cached as immutable for 7 days, so browsers would have kept the old batch race and broken-link code. Now `?v=10` and `?v=2`; the workflows browser test matches the script by prefix. | `tests/ui/test_workflows_csp_ui.py` and `tests/ui/test_evidence_batch_page.py`: **12 passed**, exit 0. |
| ARIA template default | Marking an uploaded template as default ran `UPDATE aria_doc_templates SET is_default=0 WHERE doc_type=%s` with no scope, clearing that document type's default in every organization. It now clears only the uploader's own organization and unit (legacy shared rows untouched). | New `tests/test_aria_template_default_scope.py` with `tests/test_aria_policy_access.py`: **18 passed**. |
| Upload size (not changed) | The template plan says uploads read the whole file before the size check. `BodySizeLimitMiddleware` and nginx already cap request bodies, so there is no unbounded read; left as is. | Code read. |
| Owner decision recorded | Retention: an audit that was ever signed, or is completed or closed, can only be archived, never deleted, test audits included. Why: a signed audit is an attestation. Cost: test audits that were signed stay as labelled records. To change: relax `delete_audit` and `audit_is_signed_or_locked` in `modules/grid/data_service.py`. Chat confirmation, not sign-off. | n/a |
