# Current build status and plan reconciliation

## Current snapshot: 2026-12-14

The consolidated execution order and cross-track acceptance gates are in the [holistic build and assurance plan](2026-12-holistic-build-and-assurance-plan.md).

This snapshot supersedes the 2026-11-05 checkout description below. It is based on `origin/master` `3dd8dd7b13a9352d75c2ed940cb769241a210c88` and the reviewed open PR #62; it is **not** a production deployment or customer acceptance claim. Older "in this working tree" rows below are historical and must be rechecked against current master before use.

| Area | Verified code/review state | Remaining work |
| --- | --- | --- |
| GRID audit workflow | Workstream A fixes for NC decision and locked sign-off were merged in PR #60. ARIA template image/edit guards were merged in PR #61. | Update 2026-12-19: PR #62 (B/C) was folded into PR #63 with exports (E), bulk assignment and mentions (D) and dashboards (F); PR #63 merged on 2026-12-17 as `10779784` with exact-head CI green. Not deployed. Three small defects found in review on 2026-12-19 are fixed on `claude/holistic-e1-e2-fixes` (see the [holistic plan](2026-12-holistic-build-and-assurance-plan.md) section 7). |
| ARIA template design | PR #61 merged into master. | Production deployment, representative PDF visual comparison and customer acceptance are unverified; see the [template ledger](2026-11-aria-template-build-ledger.md). |
| External AI PII minimization | Existing AI policy authorizes data categories but does not detect or remove PII. The attached architecture is a proposal. | Inventory all provider-bound fields, implement and pilot the small local gate described in the [PII plan](2026-12-pii-egress-minimization.md), then verify permitted disclosures, refusals and tenant isolation. No sanitizer is installed by this documentation change. |
| Operations and specialist approval | Historical plans record previously completed code work and earlier operator observations. | Verify current VPS revision and service health, backup/restore and offsite retention, worker capacity, licensed-source rights, and jurisdiction/legal and customer sign-offs separately before representing the build as production ready. On 2026-12-14 the owner reported `admin@themisiq.net` is available; provider, DNS, service credentials and live delivery remain unverified. |
| Email account recovery and demo | Email provider/outbox/settings infrastructure exists. Inspected master links login to `/forgot-password` without a self-service route; demo persistence failure can still return success. | Build and verify E1/E2; use the owner-reported mailbox only after O2 sender/DNS/receipt pilot. See [Phase 3A](2026-12-holistic-build-and-assurance-plan.md#phase-3a--email-identity-account-recovery-and-delivery). |

Do not interpret a merged commit as deployed code. Do not interpret cancelled or focused CI as a complete application test.

Checked against local `origin/master` `2221a273` on 2026-11-05 and the uncommitted `codex/finish-assurance-security-2026-11-05` working tree. This is a **code inventory**, not a production attestation. Historical plans describe what was intended at their dates; this ledger is the entry point for whether a build still needs work. A row is complete only when its code and acceptance evidence are identified. Legal approval, a customer's live-data review, and email-domain cutover cannot be inferred from source code.

## Status vocabulary

- **Built on master:** implementation exists in the checked master commit; current production deployment remains separately unverified.
- **Built in this working tree:** source exists here and is not yet committed or released; gates below remain.
- **Open build:** a concrete behavior or safety acceptance is still missing.
- **Operational gate:** code is present but a customer, legal reviewer or operator must supply evidence or configuration.
- **Superseded / conditional:** do not build this older solution merely because its historical plan says `OPEN`.

## Active product tracks

| Track and source plans | Current code state | Remaining work or gate |
| --- | --- | --- |
| AI Governance G1–G7, specialist workspace, decisions, AIIA and exports (`ai-governance/`, governance rework 01) | **Built on master:** inventory, intake, assessment, oversight, decisions, review packs, registers and scoped exports. **In this working tree:** AIIA control review and unit-scoped canonical mapping reads/writes; an operator-only synthetic citation-contract run for Ask ARIA, stored in public with independent review. The old plans' `proposed` headings are historical. | Real pilot with named specialists and approved organization policies is an operational gate. Customer-system evaluation execution and checks of other first-party AI features are still open; `evaluations.py` records customer runs but does not execute them. The Ask ARIA synthetic check does not validate model prose. No customer AI data may be sent to a provider by default. |
| Evidence Vault, legal entities, group figures and oversight (governance rework 02, 19, 21–23; Vault design plan) | **Built on master:** company facet, explicit grants, group figures, issue register, request/release flow, synthetic PostgreSQL pilot and 500/5,000 item search timings (PRs 40–43). | Customer group privacy approval and real-user task time measurement are operational gates. New module-specific figures are an optional extension, not a missing base feature. |
| GRID respondent assignments and cross-framework reuse (CISO 01–03; governance rework 24–25) | **Built on master:** question assignment, evidence review, reuse preview/apply/undo, old AIIA link suggestions (PRs 44–45). **Built in this working tree:** active-control reservation, report provenance, Command Centre attention card and frozen report acknowledgement. | Focused browser and disposable PostgreSQL scope/migration checks passed here. Full CI and release review remain; this stage is not merged or released. |
| DPIA, BCM and AIIA connections (governance rework 17) | **In this working tree:** unsafe DPIA completion matching removed; historical auto-links are quarantined as `legacy_control` candidates because their IDs came from `aria_controls`, not canonical `controls`. Scoped DPIA suggestions require specialist accept/dismiss. BCM activation rejects unapproved/repeated plans and hidden, closed or cross-unit incidents. Its checklist derives visible confirmed controls through BIA, process, application and BCM-control links, pages beyond the former 200-record caps using stable ID cursors, records each review result in the activation audit, and raises a review signal for a reported failure without changing the control's attested status. AIIA approval history survives a reopen. The mitigation step now offers confirmed ARIA links from the AI system and privacy records for specialist accept/dismiss, including links after a hidden first page, and shows scoped AIMS canonical mappings as separate context. | Disposable PostgreSQL migration, DPIA, BCM and AIIA browser checks passed; a 202-control/201-BIA capacity check and hidden-first-page checks passed on SQLite. AIIA provider-assisted draft and unverified equivalence between AIMS canonical and ARIA controls remain open. No legacy control ID may be accepted as canonical without a verified crosswalk. |
| Authority accuracy and auditor registers (authority-and-registers 01–04) | **Built on master:** guarded source registry/fetch, reviewable differences, framework document/evidence register, AI systems and AI risk registers, reviewed imports, complete scoped exports. **In this working tree:** confirmed register workbooks are retained as exact-hash, scoped Vault source artifacts; duplicate bytes in the same scope reuse the current artifact, unconfirmed preview bytes expire after seven days, and an artifact referenced by claims cannot be permanently deleted through the Vault route. Source files and tests are in `core/source_*`, `modules/launcher/register_reports.py`, `modules/aria/document_register_intake.py` and AI Governance register services. | Six focused SQLite checks and one disposable PostgreSQL tenant check under a non-superuser, non-bypass role passed. Pilot a licensed framework import and measure production-like worker capacity before calling the release operationally complete. Human approval of legal effect remains required. |
| Policy intake and document composition (governance rework 18) | **Built on master:** metadata extraction, versioned original, cover replacement, diagram support, reviewed control suggestions. **In this working tree:** the local worker bounds its output; Linux non-debug import uses a per-request systemd worker over a private UNIX socket, with a distinct dynamic UID, network denial and fail-closed 503 if unavailable. DOCX archive validation now runs in that worker before document parsing; it no longer opens the archive in the web process. AI review packs freeze exact authorized policy version, Vault artifact and hash citations, and their existing changes-since-issued view flags a subsequent revision. Independently verified externally approved replacements now publish a material-change signal to connected records and confirmed canonical controls for scoped review. A pack issuer with current policy and use access also gets one in-app review notice for an exact cited replacement even without a connected-record edge; revoked, expired, inaccessible and tampered packs are skipped. A temporary local WSL systemd service parsed a synthetic DOCX, rejected a malformed one, and a matching sandbox blocked IP sockets; the test script exited successfully after its cleanup trap. | Install and exercise the exact [isolated worker units](../oneforall/docs/policy-extract-service.md) on the VPS before release; WSL is not that host. A separate post-cleanup check was rejected by automatic approval review and remains unverified. Complex-layout rendered comparison and customer pilot visual approval remain open. OCR or provider analysis must remain opt-in under an approved data policy. |
| Reports, retention and sign-off (governance rework 04, 10–14; report plans) | **Built on master:** scoped immutable snapshots, independent sign-off, sharing, customer-editable retention and holds. **In this working tree:** explicit acknowledgement of partial/open assurance; approval refuses unmeasured assurance; a hold set after the purge scan prevents deletion. | Focused SQLite race and sign-off, disposable PostgreSQL concurrent-hold, and browser acknowledgement checks passed. Customers choose their own schedule; no universal legal retention period is asserted. The frozen snapshot contains a count and limitations, so acknowledgement does not claim each issue was reviewed. Full stage and CI remain unverified. |
| Themis assistant (Themis work plan) | **Built on master:** bounded selected-record help. **In this working tree:** permission-checked one-hop local retrieval and exact current-version citations or abstention. Accepted Vault links are searched beyond the connected panel's first 50 and across candidate batches. | Scoped/hash, 5,000-file retrieval and browser citation checks passed. Provider-assisted synthesis of connected records remains a privacy/citation review gate. Full stage and CI remain unverified. |
| Global CSP (CSP plan) | **Built on master:** strict scripts for AI Governance and Reports. **In this working tree:** report-only observation on legacy pages; MFA setup, password change, Profile, administrator MFA settings, Metrics, Diagnostics, API key management, Audit Log, webhook administration, Framework Management, Connectors, Email Settings, the central Risk Register, Governance Timeline and seven ARIA pages (Dashboard, Risk Register, Document Templates, Framework Library, Audit Trail, Policy Imports and Ask ARIA) now use same-origin scripts and strict script policy. The API key page uses delegated revoke actions with a numeric ID, and its browser generate/reveal and revoke flows passed. Diagnostics escapes quote characters in generated links and allowlists badge classes. Audit Log escapes dynamic table attributes; list and CSV now share the same scoped action/user filters. Webhook actions use validated numeric IDs and delegated listeners. Timeline creates safe text nodes and restricts event colors before applying them. Three small navigation actions use native links/forms instead of inline handlers. The shared ARIA Ask drawer uses a same-origin script and a native button. Ask ARIA's list renderer now escapes model content before markdown formatting and uses delegated feedback/copy actions. | The earlier baseline scan found 25 HTML templates with common inline handlers. After the migrations documented in the CSP plan, a fresh common-handler scan finds four live module index templates: BCM, ERM, Sentinel and GRID. Script-tag counts include legitimate external files and are not a parsed CSP audit. Migrate module by module and browser-test before removing the enforced global `unsafe-inline` allowance. The seven ARIA pages, Audit Log, Webhook and Timeline browser checks passed after loopback access was enabled; a synthetic DOCX import still prefills and refreshes under strict CSP. The Windows audit-export and webhook route tests stalled and remain unverified. Report-only is observation, not closure. |
| Evidence Vault, ORM, BCM and Sentinel script policy (CSP plan) | **Built in this working tree:** each index loads a same-origin script and enforces strict script CSP on its HTML routes. Generated actions use constrained listeners. | Focused Vault, ORM, BCM and Sentinel browser journeys passed. GRID has an unverified extraction/handler draft and is not under strict CSP; ERM still has inline handlers. Full-stage and CI verification remain open. |
| Email and Sentinel legal rules (email plan, operational closeout, Sentinel living law) | **Built on master:** outbox, templates, tenant cadence, pinned source capture, DPO reviewable rule cards. | Mailbox/domain/DNS and live delivery pilot postponed by owner. Legal applicability and wording require an independent specialist; source change alone never approves a deadline. |

## Superseded or conditional plans

1. **AI literacy (VerifyWise 07): removed from the governance specialist module at the owner's direction.** Staff training belongs to a separate staff-facing product, so do not recreate its old page here.
2. **Historical GRID/BCM file migration as a release blocker:** superseded by the owner's preproduction-data decision in `2026-10-operational-assurance-closeout.md`. The guarded migration path remains for clients whose records must be preserved. Do not delete historical records without a separate cleanup request.
3. **Second generic evidence store, task board, regulatory inbox or relationship table:** unnecessary because Vault, My Work, Sentinel/Governance and `cross_module_links` already own those records. Reuse their scoped APIs.
4. **Accountless external questionnaire upload (CISO 06) and shadow-AI gateway (VerifyWise 09):** conditional discovery, not an outstanding release promise. Existing form import and scoped assignments cover the current use case. Require a named customer demand and threat model before implementation.
5. **Original PLAN-23–28 specifications and other paired `PLAN-*-active.md` files:** active records document delivery; the original specs remain as historical acceptance contracts. Do not count their old `OPEN` text as new work without checking the paired record and current code.
6. **Old source-accuracy and register plan statuses:** their `proposed` wording predates the build. `2026-10-authority-and-registers/04-implementation-and-release.md` records implementation and remaining release gates; use this ledger for current classification.

## Recommended defaults for open decisions

- Keep unreviewed system-created DPIA control edges as **candidates**, never confirmed. Preserve human-confirmed links; review candidates in the DPIA itself.
- Run internal AI evaluation on synthetic cases only until provider routing, data classes, expected citations and retention are approved per organization.
- Retain an imported source workbook as a scoped Vault artifact **only after** a reviewer confirms the import and its hash. The current implementation reuses the identical current artifact within the same scope and expires preview bytes after seven days. Customer-specific source-workbook retention and hold handling still needs review; a preview does not file a copy.
- Treat external invitation forms, runtime shadow-AI detection, deeper framework mapping and module-specific group figures as demand-led extensions. They are not required to use the currently built registers and oversight.
- Keep all Sentinel rule cards in draft until a legal/privacy reviewer confirms current primary text and customer applicability. Never infer approval from a source hash change.

## Current working-tree release gates

1. Complete the full stage suite and CI. Focused DPIA, GRID, AIIA, BCM, report, workbook, CSP and Themis checks passed; Command Centre, DPIA, BCM, AIIA, report sign-off, authentication CSP and Themis citation browser checks passed. The full 3,520-test backend run stopped at an existing `asyncio.run` Windows harness hang after about 100 tests; it did not pass or reach later tests. Run that lane in Linux CI or repair the harness. Browser checks confirmed login, password strength, MFA setup script loading and two inert MFA handlers under CSP; real MFA verification and enrollment remain untested.
2. The complete disposable PostgreSQL initialization module exited 0, including tenant DPIA quarantine, fail-closed required migration, GRID assignment scope and audit reuse, report retention racing a hold, scoped register-source filing and explicit non-superuser, non-bypass RLS probes. Before release, inspect historical collisions against the intended customer data; this local suite is not a production migration.
3. Review and reconcile the dirty main checkout; do not reset, stash or delete unrelated work. A merge of this branch is not a production deploy.

### Focused regression follow-up, 2026-11-06

A 47-case combined backend run initially exposed five failures at the laptop's local midnight. The GRID assignment and Needs attention fixtures used local `date.today()`, while the application compares dates in UTC. Both test helpers now use the application's `utcnow().date()`. The 17 affected GRID/attention cases and the full 47-case combined set then passed. This repairs test clock alignment; it does not change production date rules or establish a full-suite pass.

The Profile email-preference script was moved to a same-origin static asset, and `/profile` now enforces strict script policy. Its four browser flows and a fifth unscoped-administrator check passed. The browser run also exposed an unrelated attention-card request from an unscoped platform administrator: the shell offered a card that its endpoint correctly refused. Navigation and card visibility now require a selected organization as well as the role capability. This preserves the endpoint's 403 rule and prevents an unreadable card and a spurious browser error.

Administrator MFA settings, Metrics definitions and Diagnostics also moved to static scripts and strict script policy. Their four focused browser flows passed, including a disconnected MFA save that now re-enables its control and reports the failure. The Diagnostics regression includes a quote-bearing remediation URL and a hostile state string; neither becomes an executable attribute or CSS class. Other legacy pages remain under the report-only probe.

This ledger supersedes stale status headers only; it does not erase historical decisions or test evidence in the underlying plans.

### Continuation evidence, 2026-11-06

- External policy verification publishes `policy_approved` for an adopted replacement and targets its confirmed canonical control links. An initial verified import publishes no revision signal. The imported-replacement regression and the issued-review-pack citation regression passed together; a later focused policy-intake, pack, extraction-protocol, deploy, audit-filter and CSP batch also exited 0 (one UNIX-socket-only case skipped on Windows).
- The Audit Log and webhook administration are further static-script CSP slices. The Audit Log's displayed and exported rows now use the same scoped filter builder, with action and user filters carried into CSV; a two-organization SQLite check passed. Static CSP checks and Node syntax checks passed. An initial browser attempt stopped at `[WinError 10013]`; a later three-case Audit Log and Webhook browser run passed after loopback access was enabled. The Windows audit-export and webhook route harnesses stalled and were stopped; neither is reported as passing.
- A Linux backend suite reached approximately 30% with no failure before it was intentionally stopped for continued implementation. A disposable PostgreSQL full init run was likewise stopped early. Independent WSL cleanup verification and further escalated runs were rejected by automatic approval review after its usage limit was reached. WSL later became available again, but its temporary Python test environment was absent after a restart. Full-stage, broad browser, disposable PostgreSQL and CI remain unverified. This is a test-access blocker, not evidence that the code passed.
- Exact-version AI review-pack issuer alerts now run within the verified external replacement, independent of connected-record edges. The notice omits policy content, checks current issuer and source access, skips revoked/expired/tampered packs and records a per-pack revision event to avoid duplicate notices. Focused issuer, access-loss and intake-wiring tests passed on SQLite; the existing review-pack test extended with exact-version alerts passed on disposable PostgreSQL. The frozen pack remains unchanged; the reviewer must inspect changes before reuse. The full PostgreSQL or browser lane remains unverified.
- Governance Timeline now renders through a same-origin static script and enforces strict script CSP. It no longer inserts a dynamic inline pagination handler or interpolates event values into HTML. A browser test passed for hostile event fields, allowed color fallback, filtering, pagination and keyboard chip behavior. Node syntax and CSP source checks passed. The full backend lane was intentionally stopped at about 28% without a reported failure to finish more code; no full-suite pass is claimed.
- Ask ARIA now matches every proposed citation to the exact currently authorized retrieved type, title, section and same-origin path. A missing, mixed or fabricated citation makes the entire answer abstain; it no longer logs an invented source as a covered answer. This verifies identity, not the semantic truth of the prose. Focused Ask ARIA scoping/grounding tests passed (23 cases). The Windows unprivileged event-loop attempt stalled in socketpair creation; the focused rerun with local loopback access passed.
- A public-only platform evaluation table now records an operator-triggered, provider-free five-case synthetic citation check for `aria.ask`: test-set and rubric versions, answer-path/verifier/fixture source hash, case pass/fail metadata and an independent operator review. A changed test set, rubric or checked code marks old runs stale and prevents their acceptance. It stores no prompt, answer or tenant content, and it does not claim to evaluate a customer AI application. Three service/API checks, one browser journey and the public-versus-tenant disposable PostgreSQL check passed. Other feature checks, provider-backed evaluation and model-prose quality remain open.
- A full Windows backend attempt reached 32% before a fixture teardown error: handler tests had replaced the connection's `close()` method through fixture teardown, so Windows could not delete the SQLite WAL. The three patches are now scoped to their handler calls and the focused tests passed; a full rerun is underway. Native links/forms replaced inline handlers for the ARIA Ask sidebar card, the legacy launcher sign-out and framework project cards. This removes three handlers and gives the cards normal keyboard link behavior, but those inherited legacy pages are not yet strict-CSP-ready.
- The shared ARIA Ask drawer script was moved out of its template and its floating trigger became a button. The Risk Register and Document Templates dialogs now use static listeners; their pages omit the Chart.js CDN and enforce strict script CSP. The Framework Library's nested action links no longer use inline handlers. Framework Library, Audit Trail and Policy Imports also enforce strict script CSP, with Chart.js omitted on the latter two. A three-case browser check covered all five pages, opened and closed the Ask, risk and template dialogs, submitted a synthetic risk and template upload through intercepted requests, and found no inline event attributes or console errors. A separate synthetic DOCX intake browser check still passed. The focused citation, synthetic evaluation and CSP tests passed together (22 tests). Other ARIA pages still inherit or contain inline code and retain report-only observation.
- The Ask ARIA full page now uses a static same-origin script and strict script CSP. Its answer-list renderer previously inserted unescaped model text into `innerHTML`; it now escapes content before adding bounded markdown tags. Dynamic copy and feedback buttons use delegated listeners and validated numeric IDs, and citation links are checked for same-origin paths. A four-case browser check including a synthetic `<img onerror>` list item confirmed no injected image, a functional feedback action, and no console errors. Other ARIA pages still contain inline code and retain report-only observation.
- The ARIA Dashboard also uses a static script and strict script CSP. Its status-ring counts come from escaped numeric attributes rather than an executable inline JSON block; onboarding and report buttons use listeners. Dashboard/chart browser checks passed, including an intercepted report action. The full backend rerun reached 65% before the platform-guide contract found that its webhook `Test` label had moved to a static script. The guide now cites that script, and all platform-guide tests passed in a focused rerun; another full backend run is underway.
- Administrator Framework Management now uses a same-origin script and strict script policy for seed, create, toggle and modal actions. Persisted colors are reduced to six-digit hex values for rendering, and the create endpoint rejects arbitrary CSS. The shared modal contract and a browser check of the strict header, intercepted seed request, malicious color rejection, open/close and absence of inline handlers passed. This is one page of the remaining global CSP migration, not a claim that `unsafe-inline` can yet be removed globally.
- Administrator Connectors now uses a same-origin script and strict script policy. A browser check intercepted the connector status and test-message requests, confirmed the visible state and feedback, and found no inline scripts or handlers. The test did not contact Slack, Teams or WhatsApp. A text search still finds 27 module HTML templates with common inline handlers; global enforcement remains open.
- The central Risk Register now uses a same-origin script and strict script policy. Pager controls no longer generate inline handlers, and summary counts are constrained to integers. A browser check covered forward/back paging, the risk modal and a synthetic `<img onerror>` title that remained inert. The text search now finds 26 module HTML templates with common inline handlers; global enforcement remains open.
- Email Settings now uses a same-origin script and strict script policy. Provider cards are accessible buttons, and configuration, test, receipt, secret-clearing and queue actions use listeners. Ten focused browser cases passed, including provider selection, masked deployment secrets, error handling, reset and an intercepted pause action; no email was sent. The text scan now finds 25 module HTML templates with common inline handlers; global enforcement remains open.
- The complete disposable PostgreSQL initialization test module exited 0 after updating one stale test expectation. An AIIA that was approved once remains retained after reopening; the old test expected deletion and now asserts the 409 guard and preserved row instead. This passed under the disposable test database, not against production data. The full backend and browser lanes are separate gates.
- The first full backend rerun stopped at 63% because an older page test still required the Risk Register's removed inline `onclick`. It now checks the named button and same-origin script, plus the absence of that handler; its full page-test module passed. The first broad browser lane stopped at 69% because the exact sidebar name also matched a new Command Centre card under Playwright's partial-name lookup. The selector now requests the exact sidebar name and the two Needs attention browser cases passed. Both broad lanes require reruns to establish complete passes.
- Framework colors now pass through one six-digit hexadecimal validator in the shared framework service and on direct ARIA reads, including historical rows, project cards, dashboards, detail pages and framework APIs. Creation already rejects malformed colors. Two focused backend checks and two Playwright checks passed; the latter include an HTTP route inspection showing a previously stored CSS URL payload absent from the page markup. This hardens those framework surfaces; it does not imply all dynamic styles elsewhere have been audited.
- Analytics now uses a same-origin static script and strict script CSP. Its five inline handlers became listeners. Six focused browser cases passed for charts, trend changes, export, intercepted snapshot, local question entry and display behavior; no provider call was made. A current common-handler source scan finds 22 remaining module HTML templates. The global `unsafe-inline` allowance remains open for those legacy routes.
- ARIA framework detail now uses a same-origin static script and strict script CSP. A focused browser check passed for control update, modal save and filtering with mocked writes; it found no inline handlers or console errors. A fresh source scan finds 21 remaining module HTML templates with common event attributes. The interim broad backend and browser runs were deliberately stopped while more CSP code work proceeded; they are not counted as passes.
- ARIA control mapping now uses a same-origin static script and strict script CSP. Generated review buttons carry checked numeric IDs rather than inline JavaScript. A focused browser test passed for an intercepted independent review and a two-framework view, with no inline handlers or console errors. A fresh common-handler scan finds 20 remaining module HTML templates. The global allowance remains open.
- Calendar now uses a same-origin static script and strict script CSP. A focused browser case and the shared modal contract passed for event navigation, keyboard selection, create and HTML escaping in event details. A fresh common-handler source scan finds 19 remaining module templates. Full backend and browser lanes still require complete reruns.
- People Directory now uses a same-origin static script and strict script CSP. A focused browser check and the existing drawer focus tests passed. Generated person IDs are checked, and profile phone/status fields no longer form HTML or class injection. The common-handler source scan finds 18 remaining module templates. Full-stage checks remain pending.
- Vendor Directory now uses a same-origin static script and strict script CSP. Browser checks passed for profile, registration and add actions; its permission tests passed in a separate pytest process. A mixed browser/legacy route process fails at the route tests' `asyncio.run()` call and is a harness ordering issue, not a pass. Generated vendor IDs, risk classes and DPA status text are constrained. The common-handler source scan finds 17 remaining module templates.
- Task Board now uses a same-origin static script and strict script CSP. Existing modal/task checks and a focused browser case passed for generated cards, bulk changes, drag/drop and inert AI suggestions. The common-handler source scan finds 16 remaining module templates. Full backend and browser lanes still need complete green runs.
- Administrator User Management now uses a same-origin script and strict script CSP. Its focused browser case passed for filters, modals, keyboard group headings, an intercepted import preview/commit and profile edit. Four base templates not referenced by current GRID, BCM, Sentinel or Launcher pages were removed as obsolete. ARIA's policy generator and Document Register also use external scripts and strict CSP; focused generator, register and three existing editor checks passed. The register test found a time-zone-dependent one-day review-date error, now fixed with UTC arithmetic. An unused ARIA Chart.js CDN include was removed. A current common-handler scan finds nine remaining module templates; the global allowance and complete stage suite remain open.
- Platform Super Admin now uses a same-origin script and strict script CSP. Its focused browser test passed keyboard filters, a mocked module toggle, creation modal controls and a mocked demo-request action without making real administrative writes. Generated IDs are checked before actions, and dates and seat counts are escaped or coerced before entering markup. Eight module templates still have common inline handlers; the global script allowance and full-stage checks remain open.
- Governance Entities now uses a same-origin script and strict script CSP. A browser check covered tab switching, modal close, an intercepted control edit and inert synthetic HTML in a control title. Generated row IDs and score/date fields are checked or escaped before entering markup. Seven module templates still have common inline handlers; global enforcement and full-stage checks remain open.
- Workflows now uses a same-origin script and strict script CSP. Its focused browser authoring check and existing API smoke lane passed, including tabs, steps, an intercepted definition create and notification placeholders. Generated action IDs are checked before use, and literal template placeholders survive extraction. Six large module index templates still have common inline handlers; the global exception and full-stage checks remain open.
- Evidence Vault and ORM now use same-origin scripts with strict script CSP on their HTML routes. Vault's existing browser checks and new edit/modal check passed. ORM's event, KRI, AIMS, AI Controls and nested RCSA journeys passed. A nested ORM modal was found behind the drawer and moved above it. Four large module index templates remain with common inline handlers: BCM, ERM, Sentinel and GRID. These focused checks do not establish a full backend, browser or CI pass.
- BCM now loads a same-origin script and enforces strict script CSP on its HTML routes. Fixed controls and generated actions use listeners with a restricted action grammar. Focused dependency, communications, activation, incident and BIA browser checks passed, including a BIA test that verifies the strict policy and no click attributes. Three large module templates remain with common handlers: ERM, Sentinel and GRID. These checks do not establish a complete stage or CI pass.
- Sentinel now loads a same-origin script and enforces strict script CSP on its HTML routes. Fixed and generated controls use a restricted action grammar, with subject values kept as escaped data. Focused DPIA, living-law and source-workspace browser checks passed; DPIA checks assert the policy and no generated click handlers. ERM and GRID remain in the common-handler scan. A full stage and CI pass remains outstanding.

## Paused build handoff, 2026-11-08

The owner asked to stop and record remaining work. This working tree remains uncommitted and unreleased. The latest common-handler source scan finds ERM only; that scan does **not** mean GRID is complete. GRID's template now points to `static/js/grid_index.js` and its fixed/generated HTML handler names were changed to data attributes. The script has a draft restricted dispatcher and passes `node --check`, but there has been **no GRID browser, route-policy, security or PostgreSQL check** since extraction. Strict CSP is **not enabled** for GRID. Treat the GRID page as an unverified in-progress edit; do not commit, merge or deploy it until its controls are exercised and failures repaired.

Remaining code work, in order:

1. Complete GRID: review each generated action and its data escaping, especially checklist import labels, audit/NC/control detail actions, evidence upload/replacement, report downloads, sign-off and nested modal closure. Exercise real browser journeys and negative injection cases; then enable strict script CSP for its HTML routes and rerun those journeys. The four `overlay.onclick = function` property listeners are JavaScript listeners, not HTML attributes, but need browser coverage. Avoid treating an empty inline-handler source scan as acceptance.
2. Migrate ERM's fixed and generated controls to a same-origin script, move its server-rendered role and organization flags into escaped data attributes, test scenario/risk/acceptance workflows and enforce strict script CSP on ERM HTML routes. ERM remains the last known large module template with executable inline handlers.
3. Audit other rendered HTML, generated DOM, third-party scripts and CSP reports before removing the application-wide script `unsafe-inline` fallback. Test representative routes with CSP enforcement and confirm no required interaction is blocked. This is separate from the `style-src 'unsafe-inline'` allowance.
4. Run the full backend, browser, security and disposable PostgreSQL stage gates, repair any failures, review the dirty main checkout and reconcile this uncommitted worktree. The earlier 3,520-test Windows backend run hung at the legacy `asyncio.run` harness; it is not a pass. Use a Linux CI run or repair the harness and record the exact results.
5. The active-track table still records open product work: customer AI evaluation execution, AIIA provider-assisted draft and canonical-control equivalence, provider-assisted Themis synthesis privacy/citation review, and production-like policy-worker capacity. Keep these distinct from CSP and the human release gates; do not mark them built from this handoff.

### GRID and ERM takeover, 2026-11-08 (Claude, at the owner's request after Codex stopped)

Before any change, the uncommitted worktree was saved outside the repository: a binary patch of every tracked change (checked to reverse-apply cleanly) and a zip of the 93 untracked files. A Codex pytest process started 2026-11-05 (6 seconds of CPU in three days, the known `asyncio.run` hang) was still alive; stopping it was refused by the permission check, so it was left running.

- **GRID: done.** Strict script CSP now covers every GRID HTML route: `/grid`, `/grid/...` except `/grid/api/`, and the share-link view `/grid/api/share-links/validate/{token}`, which renders HTML with no inline code. Codex's dispatcher design was kept: a fixed allowlist of 70 functions and a closed argument grammar, never `eval`. A static check run against the dispatcher's own code dispatches all 140 generated action strings.
  - Found and fixed:
    - The two audit-chain links rendered an action the grammar refused, so they did nothing. They also used `javascript:` URLs, which strict CSP blocks. They are now real links.
    - Four `onmouseover`/`onmouseout` hover handlers and the Vault picker's `onkeyup` search were missed by the earlier scan; under strict CSP the Vault search would have stopped filtering. Hover is now CSS (`grid-pick-row`, `grid-directory-link`) and the search is a dispatched input action.
    - Record text that could reach markup unescaped: an unrecognized audit status, the IMS status (class, title and text), the approval history's approver name, status and stage, and six date values written into `value="..."`.
      - Because the dispatcher acts on any element with `data-grid-click`, planted markup could otherwise have triggered a real GRID action on click; strict CSP does not stop that.
      - All are escaped, numeric or allowlisted now.
    - Fixed while testing:
      - a malformed SVG already on master (`x1="9 15"`), which logged errors whenever a control opened;
      - the breach banner, which asked Sentinel even for people without Sentinel access and so logged a refused request.
  - Verified:
    - `tests/ui/test_grid_strict_csp.py`, 4 browser journeys with zero console errors and zero failed requests. They cover the strict headers, the dashboard filter, the new-audit modal and IMS toggle, an audit card, the status stepper (checked in the database), the checklist import modal, the audit-chain link, control detail (status change, Vault search filtering and attach), a finding's detail (severity change, close), sign-off, evidence upload, a new-version replacement, and a PDF report download.
    - Hostile titles and a quote-bearing date stayed inert; the planted `lockAudit` never ran.
    - The 32 existing GRID browser tests pass. `tests/test_csp_report_only.py` now lists GRID's strict routes and checks the GRID templates and generated markup; 3 tests pass.

- **ERM: converted, strict CSP on.** The page's 3,370-line inline script is now `static/js/erm_index.js`. Its six server flags travel as escaped data attributes on `#ermPageConfig`.
  - All 250 inline handlers became `data-erm-click/-change/-input/-keydown` actions: 60 in fixed markup and 190 generated by the script. A new dispatcher at the top of the script reads them with a closed grammar:
    - ten statement forms, and calls to 129 allowlisted window functions;
    - arguments limited to numbers, booleans, null, plain quoted words, numeric lists, the element, its value or files, or the event;
    - nothing evaluated, and refusals reported in the console.
  - Nine multi-statement handlers became named functions. Scenario Studio's inline script is `static/js/erm_scenario_studio.js`, with its five flags as data attributes. `/erm` and `/erm/...` except `/erm/api/` enforce strict script CSP.
  - Bugs found and fixed:
    - The framework editor's text fields assigned to `fwEditorState`, and the drawer's Edit button passed `_drawerRisk`. Both are local to the page script, while the old inline handlers ran in the global scope. So typing in the editor fields threw errors and saved nothing, and Edit from the drawer failed. Both now go through functions inside the script (`fwEditorSet`, `fwEditorSetBand`, `ermEditDrawerRisk`).
    - The alert panel's "Fix" link put a server-provided `link` raw into executable handler code. It is now escaped, and the dispatcher only follows plain `/erm/` paths.
    - Unescaped values fixed: the workflow step (class and text), the AI remediation plan's step numbers (model output), and the KRI unit. `fmtDate` no longer returns an unparsable date string as HTML.
  - The same "Directory" hover handler was also in the BCM and Sentinel headers, both already under strict CSP, where it was blocked and logged a violation on hover. All three pages now use one CSS class (`module-directory-link`, theme stylesheet version 4).
  - Checks:
    - A static check runs all 247 double-quoted action strings through the dispatcher's own code: all are accepted except the "Fix" link's test value, a stand-in where real links are `/erm/` paths.
    - The three single-quoted taxonomy actions take numeric path lists, which the grammar accepts.
    - Node syntax checks pass. `tests/test_csp_report_only.py` covers the ERM routes and scripts; the Command Centre (`/`) is now its legacy example.
    - Browser verification: `tests/ui/test_erm_strict_csp.py` passes 4 journeys with zero console errors and zero failed requests. They cover:
      - strict headers on four ERM routes;
      - register search filtering, the risk drawer and a workflow step (checked through the API);
      - the drawer's Edit button opening the risk with its title;
      - a new framework renamed in the editor and saved (checked through the API);
      - Scenario Studio loading its flags.

      A hostile risk title stayed inert.
  - The first run of the 20 browser test files that visit ERM found three real problems in the conversion:
    - The new named helpers had been placed in the script's last wrapper, a deep-link block that returns early, so they were never defined and their buttons were refused. They now sit in the main wrapper.
    - A theme rule styled the library Retire button through its `onclick` attribute; it now uses the data attribute.
    - Scenario Studio's route test still looked for the inline flag.

    A fourth failure predates this work: the icon test looked in the Sentinel page HTML for strings that Codex's Sentinel slice had moved into its static script. Those four tests and the new journeys then passed (66 tests). A full browser suite run follows.

### Global strict script policy, 2026-11-08 (Claude, continuing after commit 0936f03d)

The owner asked to commit, open a PR when green, and complete the remaining work. The full backend suite on `0936f03d` was started first (in a separate test checkout). This section covers what was built while it ran.

- **Command Centre (`/`): converted.**
  - Its 970-line inline script is now `static/js/command_centre.js`. The one server value (`is_admin`, used by the export button) is a data attribute on `#ccPageConfig`.
  - All 37 inline handlers became data attributes read by one click listener:
    - `data-cc-action` names one of nine fixed actions;
    - `data-cc-href` is followed only when it is an application path (starts with one `/`), so a planted `//other.site` link is refused;
    - `data-cc-filter` accepts lower-case words only;
    - `data-cc-ack` accepts digits only;
    - `data-cc-stop` replaces `event.stopPropagation()`.
  - Hover handlers became CSS (`cc-hover-row`, `cc-hover-chip`).
  - Two values were written into markup unescaped: the module link in the overdue table, and the chip link from the server. Both are escaped now, and the chip link must be an application path.
  - The page's `esc()` copied text through a DOM node, which escapes `<` and `&` but not quotes. A value containing `"` inside `title="..."` or `href="..."` could therefore add attributes, including a `data-cc-action`.
    - Fixed: `esc()` now escapes quotes too.
    - The same quote-blind helper was in the policy workbench, evidence campaigns and data readiness scripts, which write values into `href`, `value` and `data-name`. Fixed there as well.
    - GRID, ERM and Scenario Studio already escape quotes.
- **Report print view (`/reports/runs/{id}/print`).** Its browser-support check and print button now live in `static/js/report_print.js`.
- **Remaining inline scripts moved to static files** (each already used listeners, so only the move was needed):
  - policy workbench: `aria_policy_workbench.js`, with the document id as a data attribute, and the pdf.js loader as `aria_pdfjs_module.mjs`;
  - evidence campaigns: `evidence_campaigns.js`;
  - data readiness: `readiness_index.js`.
- **Connected records page.** The start-up call is gone: `governance_connected.js` starts itself from `#gcRoot` (`data-kind="entity"` or the changes list).
- **Error page.** The "Go Back" link was a `javascript:` URL. It is now a link home, stepped back by `static/js/error_page.js` when there is history.
- **Global fallback removed.** `core/middleware.py` now sends one script policy on every response:
  - same-origin scripts plus the existing analytics hosts;
  - no `'unsafe-inline'` and no CDN hosts;
  - `script-src-attr 'none'`;
  - the Report-Only probe is gone because nothing is left to observe.

  `style-src 'unsafe-inline'` stays, because inline style attributes are used throughout.
- **Decision (chat confirmation, not sign-off): the API explorer at `/docs` keeps the old policy, only when DEBUG is on.**
  - Why: FastAPI builds that page from an inline script and a jsdelivr bundle. It does not exist in production (`docs_url` is `None` unless DEBUG), so the exception never applies on the VPS.
  - Cost: in a DEBUG run, `/docs` alone is less strict.
  - How to change: delete the `settings.DEBUG and path == "/docs"` condition in `security_headers_middleware`; `/docs` then stops working under DEBUG unless its assets are self-hosted.
- **Source scan before removal.** Every template, every static script and every Python-built HTML string was searched for inline script blocks, inline handlers, `javascript:` URLs and CDN script hosts. Nothing remains. The old `test_csp_report_only.py` is rewritten to hold that line:
  - it asserts the strict policy on every page;
  - it scans every template (96 today) and every static script (114) for inline handlers, `javascript:`, `eval(` and `new Function`.
- **Tests updated.**
  - Two acceptance tests that read the Command Centre template source now also read its script.
  - New browser journeys, `tests/ui/test_strict_csp_last_pages.py`, cover:
    - the Command Centre listener: predictive bar toggle, filter chip, planted off-site link refused, navigation;
    - the print button;
    - readiness and campaigns loading;
    - the error page going back.
- **Backend suite on commit `0936f03d`: 3,429 passed, 14 failed, 101 skipped (57 minutes).**
  - All 14 failures were tests that read page source for text the module conversions had moved into static scripts:
    - twelve platform guide entries whose button labels now live in `workflows.js`, `vendor_directory.js`, `aria_mapping.js`, `grid_index.js`, `bcm_index.js`, `sentinel_index.js` or `erm_scenario_studio.js`;
    - the BCM report-kinds check;
    - the DPIA form-keys check.
  - No product behavior was wrong.
  - Fixed: the guide entries now list the scripts, and the two tests read them. A thirteenth guide entry (revise a policy) needed the new policy workbench script after this round's move.
  - Rerun of the affected and changed files: 159 tests pass, 110 of them platform guide tests. Security, nginx, policy browser workflow and CSP tests: 65 pass.
- **Full browser suite with the global strict policy: 754 passed, 4 failed, 2 skipped (38 minutes).**
  - Two failures were mistakes in the new test file, not the app:
    - The predictive risk panel is already open on load for a super administrator, so the first click closes it.
    - Playwright calls a function that an evaluated expression returns, so the test's own `window.print` stand-in was called once during setup.

    Both tests are corrected.
  - The Evidence Vault and Vendor Directory strict-policy tests timed out under full-suite load, as in the previous full run.
  - Rerun alone: those two plus the four new journeys pass (6 of 6).
- PostgreSQL lane (`tests/test_postgres_init.py` on the disposable PG container): exited 0, so it passed. The pass count was lost: the output filter captured nothing.

Operational gates remain distinct: independent Sentinel legal wording/applicability review, customer AI/provider policy and real pilot approval, chosen retention schedules, and the postponed sender domain/mailbox and live delivery pilot. Historical GRID/BCM files are not a release blocker under the owner's preproduction-data decision. No production deploy or database migration was performed during this build continuation.

## Owner decisions adopted, 2026-11-08 (chat confirmation, not sign-off)

The owner said in chat to go with the recommended defaults for the eight owner gates. This records what was adopted, why, what it costs and how to change it. It is a chat confirmation, not a signed approval; a customer, legal reviewer or DPO still owns the gates marked as theirs.

| Gate | Adopted decision | Why | Cost | How to change it |
| --- | --- | --- | --- | --- |
| Customer AI evaluation | Evaluate synthetic cases only. `evaluations.py` keeps recording customer runs without executing them. | Executing a customer's AI sends its prompts and data to a system or provider nobody has approved. | No customer can have its own AI system tested inside ThemisIQ yet. | The owner names, per organization, the provider, data kinds, expected citations and result retention; then the execution path is built against those rules. |
| AIIA assisted drafting | Not built. AI impact assessments stay written by people. | A draft sends details of the customer's AI system to a provider, which needs that organization's AI policy to allow business data and a provider first. | Specialists draft by hand. | Build after an organization saves an AI policy allowing it, using the existing `core/ai_policy` feature registry so the policy can switch it off. |
| Canonical control equivalence | No ARIA control ID is treated as an AIMS canonical control. Old automatic links stay `legacy_control` candidates for specialist accept or dismiss. | Only a crosswalk confirmed by someone who knows both frameworks can say two controls match; code would be guessing. | Specialists review each candidate by hand. | A framework specialist supplies and signs a crosswalk table; it is then imported as reviewed mappings. |
| Themis synthesis | Retrieval only: permission-checked records, exact citations or abstention. No provider writes summaries. | Synthesis sends records to a provider and needs a check that every claim is backed by a citation. | No written summary across records. | The owner approves it per organization with a provider, and a claim-to-citation check is built before it is switched on. |
| AI policy | Use the existing per-organization policy page (`/admin/ai-policy`). No organization data reaches a provider until a policy is saved; this was already enforced by `core/ai_policy.authorize`. Recommended starting policy for a new customer: one named provider, `public` and `business` data only, `personal` and `evidence` off until the customer's DPO approves them. | The control already exists; what was missing was a prompt to use it. | Until a customer saves a policy, every AI feature is refused for that customer. With `personal` off, Sentinel's AI helpers stay refused. | The customer's administrator edits the policy; every change is stored with who changed it and when. |
| Retention schedules | Each customer chooses its own period for saved reports. The product starting point of 2,555 days stays in force until it does. No universal legal period is asserted. Source-workbook retention per customer remains a review item. | Legal periods differ by country and industry. | A customer that never chooses keeps the starting point. | The customer sets the period on `/reports` (30 to 3,650 days, with a recorded reason); holds and per-run dates still apply. |
| Legal review | Sentinel rule cards stay draft until an independent legal or privacy reviewer confirms the primary text and applicability. Imported registers need human approval of legal effect. | Code cannot confirm what the law says or whether it applies. | Rule-card deadlines are not presented as approved. | Each customer, or the owner for shared cards, names a reviewer per jurisdiction. |
| Sender email domain (historical decision, superseded 2026-12-14) | The owner had postponed the domain and mailbox. The owner now reports `admin@themisiq.net` is available; that changes the input to the plan, not the operational status. | Provider, DNS, send-as, credentials and live receipt remain unverified. | In-app notices remain the verified path. | Follow [Phase 3A](2026-12-holistic-build-and-assurance-plan.md#phase-3a--email-identity-account-recovery-and-delivery), then the updated [email cutover runbook](2026-10-governance-rework/12-email-cutover-runbook.md). |
| Policy worker install and capacity | Install session booked for 2026-11-09 09:00 CAT with the runbook [vps-policy-worker-install-2026-11-09.md](vps-policy-worker-install-2026-11-09.md). The units go in before PR 46 is deployed. Capacity is measured during the first licensed framework import pilot (at most 4 parses at once, 1 GB and 45 seconds each). | After PR 46, policy import on Linux refuses with 503 without the worker. | A short owner session on the console. | Unit limits change through the repo and a release, never by a hand edit on the host. |

Build change made for these decisions: the getting-started checklist in the Themis panel now asks whoever can change each setting to "Choose what your AI features may send" (links to `/admin/ai-policy`) and "Choose how long saved reports are kept" (links to `/reports`), next to the existing DPO item. A saved policy counts even if it switches AI off; an unreadable policy counts as not done. Staff without the capability are not asked. Files: `oneforall/core/onboarding.py`, `oneforall/modules/launcher/routes_platform.py` (`_ai_policy_saved`, `_retention_set`), test in `oneforall/tests/test_onboarding.py`. Evidence: onboarding, AI policy and platform guide tests 154 passed; onboarding browser tests 14 passed.

## Build after PR 46, 2026-11-08

Owner asked in chat to build the three items that needed no one else. Details, decisions and evidence: [2026-11-mfa-ai-checks-workbook-retention.md](2026-11-mfa-ai-checks-workbook-retention.md).

- **Two-step sign-in browser journeys:** enrollment, sign-in with a code, replay refusal, single-use backup codes, turning it off, and enrollment forced by policy now run in a real browser. This found a bug: forced enrollment always failed, because a background API call during the pending session was redirected to an MFA page that replaced the CSRF cookie. Pending sessions now get a 401 on API paths, and `/mfa/verify` sends an unenrolled person to setup. The release gate "real MFA verification and enrollment remain untested" is closed.
- **AI feature checks:** every registered AI feature now has a provider-free policy refusal fixture set, beside Ask ARIA's citation set. Model output stays not measured; customer-system evaluation remains an owner gate.
- **Source workbook retention:** confirmed register workbooks follow the customer's chosen period (none until chosen), a per-workbook date and a legal hold. A due workbook loses its file only; record, hash and claims stay. The "customer-specific source-workbook retention and hold handling" item is built; choosing the period stays with each customer.

## Build after PR 47, 2026-11-08 (chat confirmation, not sign-off)

Owner asked in chat to go with the recommendations and build items 1 and 2. Details, decisions and evidence: [2026-11-vault-current-proof-policy-layout.md](2026-11-vault-current-proof-policy-layout.md).

| Decision adopted | Why | Cost | How to change it |
| --- | --- | --- | --- |
| Evidence Vault Phase 0: "current proof", version links and expiry reminders are taken as already settled by `modules/evidence/proof.py` (current proof excludes expired, replaced, archived and turned-down files; a new version proposes its links for fresh review; reminders stay on the Task Board and email). | The later governance rework built them; the design plan's "open" text was stale. | None new. | Change `proof.current_sql` or `proof.carry_forward`. |
| A file linked to a Privacy record or AI impact assessment is visible only to people who may open one kind of record it is linked to, or who uploaded it. Other modules' links never hide a file. | Such files can hold personal data. A rule over every module hid audit answers people attach from My Work without a GRID licence. | Someone without breach access no longer sees breach-only files they did not upload. | `modules/evidence/scope.py` `RESTRICTING_MODULES`. |
| ARIA framework and control evidence counts, ERM risk-control evidence counts and the scoped Command Centre evidence counts now count current proof the viewer may open. | They counted expired, replaced and archived files and ignored the viewer's scope. | Numbers drop where proof has lapsed. | The queries name `proof.current_sql` and `evidence_scope_sql`. |
| Composing an imported policy DOCX runs a layout check; a candidate with a lost or check finding is created only with the author's reason (10 to 500 characters), stored in its renderer manifest. | Plan 18 P3: any loss is shown before confirmation and blocks publication. | One more step for complex layouts. | `modules/aria/policy_layout_check.py` `BLOCKING`. |

Security fix found on the way: four ERM risk-control routes (list, link, unlink, suggest ICE) did not check the risk's business unit, so a unit-scoped user could read or change another unit's risk controls by ID. They now refuse with 404.

Still open from these plans: the Vault redesign's library layout (Phase 1b) and the remaining Phase 0 product copy; a rendered page-by-page comparison of policy candidates stays a human step on the PDF preview and in the customer pilot.

## Vault library acceptance, 2026-11-09 (chat confirmation, not sign-off)

PR 48 merged as 53fe8351 (not deployed). The owner asked to build item 1 of the next list: the Evidence Vault Phase 1b gate. The library layout itself was already built; the gate (keyboard and zoom review, every metric drills into its filtered list) was run in a real browser. Plan and evidence: [2026-11-vault-library-acceptance.md](2026-11-vault-library-acceptance.md).

| Decision | Why | Cost | How to change |
| --- | --- | --- | --- |
| An Insights number clears every other filter before opening its list; work view counts are hidden while a filter narrows the list. | A number must be the length of the list it opens. | While filtering, only the pager's total is shown. | Return per-view counts for the current filters from `/evidence/api/items`. |
| The Links figure and the coverage figures open no list. | They count links and other modules' records, not Vault files. | Three figures without a drill-down. | Add lists for them if wanted. |
| Only the Vault's page bar grows and wraps at 200% zoom. | The shared bar is used by 11 other module pages, each needing its own check. | Other crowded module bars may still overflow at 200% zoom. | Move the rule into `templates/base_shell.html` `.topbar`. |

Also fixed: the breadcrumb and browser tab now say Evidence Vault; Clear filters now clears a company view and a status filter, and both show a chip. Evidence: Vault browser tests 73 passed (two new), backend Vault and CSP tests 259 passed, 6 skipped. With this, the Vault's Phase 1b is no longer open; the remaining Phase 0 product copy is a wording review for the owner.

## Page bars at 200% zoom and the style policy, 2026-11-09 (chat confirmation, not sign-off)

The owner asked to build items 1 and 2 of the next list. Plan and evidence: [2026-11-zoom-and-style-policy.md](2026-11-zoom-and-style-policy.md).

| Decision | Why | Cost | How to change |
| --- | --- | --- | --- |
| The shared page bar grows and wraps on every page (the Vault rule above moved into `templates/base_shell.html`). A page without its own breadcrumb is named by its title. | A probe of 33 pages at 200% zoom found the Risk Register's buttons below its bar, and 16 templates said "Command Centre" in the breadcrumb. | None seen: at 1280 wide only the breadcrumb text changed. | `.topbar`, `.topbar-left`, `.topbar-actions` and the default breadcrumb block in `templates/base_shell.html`. |
| `<style>` elements need the response's nonce (`style-src-elem 'self' 'nonce-...'`). | An injected `<style>` is the strong CSS attack (selectors read attributes, `@import` loads a stylesheet). | None for users; a new `<style>` must carry `request.state.csp_nonce` or the browser refuses it, and a test fails. | `security_headers_middleware` in `core/middleware.py`. |
| `style="..."` attributes stay allowed (`style-src-attr 'unsafe-inline'`), with `style-src 'self' 'unsafe-inline'` as the older-browser fallback. | About 5,800 places build them, nearly all at run time; the earlier chat estimate (2,400) missed about 3,400 built by scripts. The attribute route to send data out is closed by `img-src`, `font-src` and `connect-src`. | An injected `style=` attribute can still restyle or cover parts of a page, which needs an HTML injection bug first. | Convert module by module, then set `style-src-attr 'none'`. |

Also fixed: ARIA Policy Imports crashed with a server error for a platform super administrator outside any organization (found by the new browser test).

Then the owner said to start removing style attributes with the smallest module. Slice 1 converted AI Governance (one attribute) and the shared shell every page sits in (about 130), and AI Governance pages now refuse every style attribute (`STRICT_STYLE_PREFIXES` in `core/middleware.py`). The AI Registers page's card grid works again: a nested style tag had been dropping it. Next by size: Data Readiness (4), Evidence campaigns (9), Governance (40), then the large modules.

## Every module free of style attributes, 2026-11-09 (chat confirmation, not sign-off)

PR 50 merged as 577e1578 (not deployed). The owner then said "do all modules". Plan part 4, decisions D4.1 to D4.6 and evidence: [2026-11-zoom-and-style-policy.md](2026-11-zoom-and-style-policy.md).

| Decision | Why | Cost | How to change |
| --- | --- | --- | --- |
| The remaining 5,600 style attributes were converted by a script, not by hand: fixed styles became generated `data-s` tokens in `static/css/style-tokens.css`; a starting `display` and run-time values became `data-sd` and `data-sv`, applied through `element.style` by `static/js/style_tokens.js`. | Hand slicing would take weeks. Checked three ways: every token against its original style (0 differences), the computed style of every element on 139 pages before and after, and the full browser suite under the strict rule. | Token names say nothing about intent; new markup must use ordinary classes (a test refuses new `style=`). | Rename tokens into classes module by module; the tests still hold. |
| `style-src-attr 'none'` on every page; `STRICT_STYLE_PREFIXES` is gone. | It was the last style exception in the policy. | A page that writes `style=` loses that style; the guard test and the browser suite catch it first. | `security_headers_middleware` in `core/middleware.py`. |
| Run-time values (`data-sv`) are checked before they apply: listed properties only, no URL, no fixed positioning. | Some come from stored colours; the old attribute applied whatever was stored. | A property not on the list is dropped. | The list in `static/js/style_tokens.js`. |

Also fixed: the ARIA AI Generator page returned a server error once a policy document without a framework or control existed (S6). Two import result cards now show the padding their markup always asked for (S3).

## One registry for linkable records, 2026-11-09 (chat confirmation, not sign-off)

PR 51 merged as 78ddafb4 (not deployed). The owner said "build 1 and 2" (PLAN-37 Slice 1 leftovers). Plan, findings F1 to F6 and decisions D1 to D6: [2026-11-relationship-service-fold.md](2026-11-relationship-service-fold.md).

- The picker mismatch (item 2) was already fixed in PR 44 and has a test; nothing to build.
- Automatic links stored as `platform/risk_register` and `erm/enterprise_risk` were never shown anywhere. They are now read as the platform and ERM risks they are, under the same scope rule. Stored rows are unchanged.
- `core/links.py`, the Evidence Vault and Related Items now read one registry. The platform no longer stores a link to a kind nobody could see.
- Security: the Vault's own link, unlink and upload-claim routes now need the right to change the file or the record, like Related Items. A read-only External Auditor could link and unlink evidence there before.
- Reported, not changed (F5): the Vault's other writes (upload, edit, confidence verification) have no capability check, so an External Auditor can file and edit evidence, and anyone can mark their own file `auditor_signed`. Needs an owner decision.

## External auditor reads and comments only, 2026-11-09 (chat confirmation, not sign-off)

PR 52 merged as b26c9536 (not deployed). The owner said an external auditor should only be able to put comments and not file anything. Plan and evidence: [2026-11-read-only-auditor.md](2026-11-read-only-auditor.md).

- One check in `require_auth` and `require_capability` refuses every write from a person whose only role is External Auditor, except their own sign-in and settings, reading forms (guide, Ask ARIA, Vault search) and comments (auditor room questions, GRID control comments). About 240 write routes were reachable before.
- External auditors may now comment on GRID controls in their scope (`grid.control.comment`).
- The Vault hides Upload, Batch upload and the drawer's edit controls for them. Other modules still show buttons that now answer with the read-only message.
- Still open: staff can mark their own file `auditor_signed`.

## Remaining work after PR 53, 2026-11-10 (chat confirmation, not sign-off)

PR 53 merged as 1185dfaa (not deployed). The owner said to finish all remaining work. Plan, decisions and evidence: [2026-11-remaining-after-53.md](2026-11-remaining-after-53.md).

- Control effectiveness: proof filed on a GRID audit control now counts for the canonical control it is mapped to. Before, nothing in the product could earn the two evidence factors (35 of 100 points). Scores rise where such proof exists, and ERM residual risk can fall with them. The ERM risk-control view counts the same proof.
- An external auditor is no longer offered ARIA's Add Document, Import, Add Risk and Generate Report or GRID's New Audit.
- Recorded without change: `auditor_signed` describes the document; generated style token names stay.
- Owner step: close the superseded PR 12 (the session's approval check refused it).

## Production release and policy worker install, 2026-11-16 (chat confirmation, not sign-off)

PRs 40 to 55 are now live on the VPS: `/project` fast-forwarded from fb2d0aa (PR 39) to 6084f9e (PR 55), first start at 17:36 CAT. Session log, commands and evidence: [vps-policy-worker-install-2026-11-09.md](vps-policy-worker-install-2026-11-09.md).

- Release backup PASS before the switch (1180 tables, 82 MB). Rollback point fb2d0aa; do not restore the backup over newer accepted records.
- Pilot preflight passed (org 1, private Docker daemon; preview worker and extraction worker PASS). Health, ready, no error-level log entries.
- Policy extraction worker proven: a synthetic DOCX gave suggestions with source anchors through a per-request sandboxed instance (1 GB cap, no network, dynamic user, read-only system); with the socket stopped, the import was refused with 503.
- Decision (owner, 2026-11-16): one parse at a time (`MaxConnections=1`, PR 55). Why: 3.8 GB host, about 1.9 GB free, no swap, each parse may use 1 GB. Cost: a second concurrent import gets a 503 and must retry. Change: raise `MaxConnections` in the repo after measuring the licensed import pilot, then release.
- Finding: `deploy.py --apply --restart` waits only 20 s for `/health`; the first start after this release took about 2 minutes (about 20 s per tenant schema). The probe failed, the restore path restarted the app and systemd killed the start mid-migration; the next start completed cleanly. Follow-up: lengthen the probe window.
- Still open: durable backup schedule (runbook section 7), capacity measurement during the licensed import pilot, the Sentinel unit-access audit script on the VPS, close PR 12.

## Deploy startup wait and release follow-ups, 2026-11-16 (chat confirmation, not sign-off)

The owner said "do these fixes". Plan, findings F1 to F5 and decisions D1 to D5: [2026-11-deploy-wait-and-backups.md](2026-11-deploy-wait-and-backups.md).

- `deploy.py --apply --restart` now waits up to 600 s for `/health` and `/ready` with progress lines, stops early only if the service fails, and no longer restores and restarts an unchanged unit (which interrupted the 2026-11-16 schema updates).
- Backups stay on root cron; section 7 of the deployment guide now checks the crontab and the next nightly file. Server steps pending.
- Watch: PR 54 can raise control effectiveness and lower ERM residual risk where mapped GRID proof exists, at the next rescoring.
