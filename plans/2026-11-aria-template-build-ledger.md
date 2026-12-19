# ARIA template design build: ledger

## Current status: 2026-12-14

The template design and subsequent image/edit guards were merged in PR #61 at master `3dd8dd7b`. The branch description and test notes below record the build sequence, not current production state. Representative generated PDF visual comparison, customer acceptance and deployment of this exact revision remain unverified. No PII sanitizer is part of this work; see [the PII minimization plan](2026-12-pii-egress-minimization.md).

Spec: `plans/2026-11-aria-template-design-extraction.md` (Codex, 2026-11-29). This ledger records what is built, the
decisions taken where the spec leaves a choice, and every change as it is made.

Branch: `claude/aria-template-design`, stacked on PR 58 (`codex/audit-post57-gaps-2026-11-28`). Started 2026-11-29 on
the owner's go-ahead ("start the aria template build").

## Open-source research

Done in the spec (section 3): python-docx (MIT, already pinned 1.1.0) is reused; docxtpl (LGPL, runs expressions in
uploaded files) and docxcompose (keeps the sample front matter that caused the incident) are rejected; Word content
controls are kept for the later mapped-layout mode. No new package is added by this build.

## Scope of this first release

Design profile mode, end to end: upload, isolated extraction, review, preview, approval, and generated drafts rendered
by a clean renderer that never opens the uploaded file. This is the fix for the incident (T01).

## Decisions (owner said "go with recommendations"; chat confirmation, not sign-off)

| ID | Decision | Why | Cost | How to change |
| --- | --- | --- | --- | --- |
| D1 | Mapped layout mode (spec slice C steps 4 to 6) is deferred to a later release. | The spec calls it advanced; design profile alone fixes the incident and is far smaller to make safe. | A curated Word layout cannot be kept exactly; only its look is reused. | Build slice C 4 to 6 on top of this profile and renderer. |
| D2 | A template row is the version. Its profile is fixed once approved; a correction is a new upload. No separate `aria_template_versions` table. | Same guarantees (immutable approved profile, history kept, retire not delete) with columns on the existing table, no second identity to keep in step. | No version chain under one template name: a corrected template is a new row. | Add the versions table and point drafts at it; the columns move across one to one. |
| D3 | ~~The logo is not carried over in this release.~~ **Reversed 2026-11-29 by the owner ("logos need to be there"):** logos are carried over. The worker finds pictures in the header and on the cover and returns them as clean PNGs (re-encoded, at most 2 megapixels and 300 KB); a person picks one (or uploads a PNG, JPEG or GIF when the template's logo is a vector drawing), says where it goes (header, cover or both) and confirms the organization may use it, or records "no logo". Approval waits for that decision. The logo's hash is part of the approved profile, so the approval covers the exact picture; each build keeps a copy. | The spec's conditions for reusing a logo (rights check, per organization, reviewed) are met by the confirmation and the approval. | One more step in each review. An uploaded logo is decoded in the web process with the same bounded decoder the policy cover logo already uses there. | Remove the logo key from a design by choosing "No logo"; the confirmation text is in `aria_templates.js`. |
| D4 | Approving a template design needs a new capability, `aria.template.approve` (super admin, compliance manager, policy approver), and the approver must not be the uploader. | The spec separates template approval from document approval; the four-eyes rule matches policy approval since PR 57. | A one-person organization cannot approve its own templates. | Change the role set in `core/rbac.py`, or drop the uploader check in the review route. |
| D5 | New generated drafts need an approved design profile. Existing templates show "Needs design review" and are converted by running extraction on the stored file and approving it. | The old merge keeps sample text; leaving it selectable would keep the incident possible. | After deploy, each existing template must be reviewed once before drafts can use it. | Allow unreviewed templates in `build_draft` (not recommended). |
| D6 | Stricter package checks (external images, remote templates, frames, sub-documents, OLE links) apply to template uploads only; ordinary hyperlinks are allowed. Duplicate ZIP names are refused everywhere. | Policy imports may legitimately hold linked content and are rendered by the separate preview worker; templates are never rendered, so refusing their external parts costs nothing. | none for users | Move the check into `validate_docx_stream` to apply it to imports. |
| D7 | The leftover-label check compares the output against every framework name the platform knows, not against text read from the sample. | The renderer never reads sample text, and the profile stores no text, so a source-independent check is both possible and stronger. | A policy body that legitimately names another framework shows a warning the reviewer reads. | Extend `residue_issues` with source-observed labels if mapped layout arrives. |
| D8 | The legacy "apply template" action restyles only an editable draft, using the template's design but none of its sample body. Approved and pending artifacts keep their existing file. | The old merge inserted sample content, and direct replacement of a reviewed file would bypass the document review trail. | Rebranding a reviewed legacy document requires a new draft before review. | Use a managed revision workflow for reviewed policies. |

## Rework 2026-11-30: no approval chain (owner instruction)

Owner, 2026-11-30: "uploader can approve ... let who ever has access to it be able to upload a logo, store it, have it
accessible to people in the same organization, store templates for reuse. There is no need for an approver chain here,
its complicating a feature." Chat instruction, not sign-off. This supersedes D3 (confirmation and approval parts), D4
and D5.

Plan:
1. A template is ready to use as soon as its design is read (state `ready`). No review, no approver, no rejection.
   The `aria.template.approve` capability, the review route, the four-eyes rule and the review columns are removed.
2. Organization logo library (new table `aria_logos`): anyone who can use the policy generator (`aria.policy.create`)
   uploads a logo, which every member of the same organization can then pick. Logos found in an uploaded template
   join the library automatically as unselected candidates. A person chooses one in Design and logo before it appears in a generated document; no second-person approval is required.
3. Anyone with `aria.policy.create` changes a template's logo (pick from the library, or none) and can remove a logo
   from the library.
4. Old templates (design not read) are read automatically the first time a document is built with them, so no deploy
   step is needed. The Templates page can also read one on demand.
5. The preview stays, as an optional check.

| ID | Decision | Why | Cost | How to change |
| --- | --- | --- | --- | --- |
| D9 | No approval: a template is usable the moment its design is read. | Owner instruction. The safety fix (no sample text in documents) comes from the clean renderer and the leftover-label check, not from the approval, so both stay. | No second person looks at a template before use. | Bring back a state between read and ready. |
| D10 | Logos live in one library per organization (`aria_logos`), shared across its units. Uploading, picking and removing need `aria.policy.create`. No right-of-use confirmation. | Owner instruction: reusable by everyone in the organization. Templates stay scoped to their unit as before. | Any policy author can change the logo every template of the organization uses. | Add a capability check on the logo routes. |
| D11 | Removing a logo from the library takes it off the organization's templates that use it. Documents already built keep theirs (each build keeps its own copy). | People expect a removed logo to stop appearing. | none | Leave templates untouched in `remove_logo`. |
| D12 | A shared template (no organization) carries no logo. | A logo of one organization must never show on another's documents. | Shared templates have no logo; upload a copy for the organization to get one. | none planned |
| D13 | Old templates are read on first build (and on demand). | Removes the deploy chore D5 created. | The first build with an old template takes a few seconds longer. | Remove the read from `build_draft`. |

## Change log

| When (CAT) | Change |
| --- | --- |
| 2026-11-29 | Ledger created; inventory below. |
| 2026-11-29 | `policy_template_profile.py` (new): `extract_profile` (worker only; lxml with entities, network and DTDs off; part size and node caps) reads page, theme colours and fonts, the body/title/subtitle/heading 1-3/caption styles through `basedOn` and document defaults, table borders and header fill, header title and footer page number; never text. `validate_profile` is the strict schema (allowlisted keys, ranges, six digit colours, safe font names, 16 KB cap). Issues: text boxes, shapes, SmartArt, charts, tracked changes, content controls, extra sections, pictures. |
| 2026-11-29 | `policy_docx_validation.py`: duplicate ZIP entry names refused for every DOCX (D6); `reject_external_parts` refuses external relationships other than hyperlinks for templates. |
| 2026-11-29 | `policy_extract_protocol.py`: `style_profile` operation (DOCX only); a request without an operation is a parse, as before. A rejection reply carries a fixed code (`REJECTION_CODES`), never text. `check_result` shared by socket and local paths. `policy_extract_worker.py` takes the operation as an optional fourth argument; `policy_intake._extract_isolated` passes it through. |
| 2026-11-29 | `database.py`: template columns `design_state`, `profile_json`, `profile_sha256`, `profile_issues_json`, `extractor_version`, `preview_path`, `preview_sha256`, `reviewed_by`, `reviewed_at`, `review_note` (SQLite and PostgreSQL migrations). Existing rows stay `design_state` NULL (D5). |
| 2026-11-29 | `policy_design_renderer.py` (new): `render_policy` builds a fresh document from the draft body, a cover from governed details only (title, document ID, version, frameworks, type, organization, dates, status; missing title, ID or version blocks), applies the profile, header title and footer page number; `apply_profile`; `residue_issues` refuses any known framework name the draft did not choose outside its own body (D7). |
| 2026-11-29 | `policy_workflow_service.build_draft`: needs an approved, revalidated, rehashed profile (`approved_profile`); renders with the new renderer; runs the residue gate; writes `template_profile.json` into the build and records `template_snapshot_path` on the draft and its version; fingerprint names the profile hash and renderer version. |
| 2026-11-29 | `branding_engine.apply_template` and its helpers removed (the merger that kept sample text), with its four tests in `test_aria_policy_builder.py`. |
| 2026-11-29 | `policy_template_service.py` (new) and routes: upload reads the design in the worker (25 MB limit, file removed on refusal); `GET design`, `POST extract` (legacy rows of one organization only), `POST preview` (sample PCI DSS content for another organization, PDF kept, earlier previews kept), `GET preview.pdf`, `POST review` (`aria.template.approve`, not the uploader, names the exact preview hash, reason needed to reject, conditional update). Legacy "apply template" restyles the document with the approved design (D8). |
| 2026-11-29 | `core/rbac.py`: `aria.template.approve` (D4). Capability inventory regenerated (1,317 routes). |
| 2026-11-29 | Templates page: design state badge, review panel (page, text styles with colour swatches, tables, what is not carried over, preview, approve or reject), honest copy. Pickers in `aria_policy_workflow.js` and `aria_documents.js` disable templates whose design is not approved; scripts versioned (`aria_templates.js?v=2`, `aria_policy_workflow.js?v=5`, `aria_documents.js?v=2`). |
| 2026-11-29 | Tests: `tests/test_aria_template_design.py` (23), `tests/ui/test_aria_template_design_ui.py` (3); build fixtures approve their template's design through `tests/aria_template_helpers.py`; protocol test expects the fixed rejection code. |

| 2026-11-29 | Logos (D3 reversed): `policy_template_profile` finds header and cover pictures, `normalize_logo` (Pillow, worker side) re-encodes them, `validate_logos` checks the reply; extractor version 2. Profile gains `logo` {sha256, width_mm, header, cover}. Columns `logo_candidates_json`, `logo_confirmed_by`, `logo_confirmed_at`. Service: `store_logo(s)`, `load_logo` (hash-checked, fingerprint-named path only), `add_uploaded_logo`, `choose_logo` (candidate of this template only, confirmation required, clears the preview, conditional update); `decide` refuses approval until the logo is decided. Renderer version 2: logo on the cover and in every header (title against the right margin), refused when the bytes differ from the approved hash. `build_draft` loads and checks the logo and keeps `template_logo.png` with the build. Routes: logo image (only hashes listed on a template the person can see), choose logo, upload logo. Preview, logo choice and upload accept `aria.policy.create` or `aria.template.approve` (an approver must be able to make the preview the panel asks them to open). Legacy restyle adds the logo to an empty header. Panel: logo choices with images, placement, confirmation, upload. Inventory 1,320 routes. |
| 2026-11-29 | Tests: 10 logo tests in `test_aria_template_design.py`, a browser test of choosing and confirming a logo; review fixtures record a logo decision. |
| 2026-11-30 | Rework (D9 to D13): `aria.template.approve`, the review route, `decide`, the four-eyes rule and the columns `reviewed_by`, `reviewed_at`, `review_note`, `logo_candidates_json`, `logo_confirmed_by`, `logo_confirmed_at` removed (never deployed). Upload sets `design_state='ready'`. New table `aria_logos` (org, sha256, name, source, width, active; unique per org and hash); service `list_logos`, `add_logo`, `remove_logo` (also takes the logo off the organization's templates), `logo_visible`, `choose_logo` (active logo of the template's organization only; shared templates refused); `design_columns` files logos found in a template into the library. The first image was initially auto-selected, then corrected in the PR review entry below. Routes: `GET/POST /aria/api/logos`, `DELETE /aria/api/logos/{id}`, `GET /aria/api/logos/{sha}.png` (organization members only); template logo upload, template logo image and review routes removed; preview and logo choice need `aria.policy.create`. `build_draft` and the legacy restyle read an old template's design on first use (`read_template_design`, `template_profile`). Templates page: logo library card (upload, remove), "Ready to use" badge, "Design and logo" panel without approval. Picker scripts and their version bumps returned to master (nothing is disabled any more). User delete clears `aria_logos.created_by`. Inventory 1,321 routes. |
| 2026-11-30 | Tests: template design file rewritten for the library (34 tests, including first-build read of an old template, organization-only logo serving, library limit, removal), PG lane test of the library, browser tests (pick a library logo, upload and remove a logo, read-only view for a person without `aria.policy.create`, old template). |
| 2026-11-30 | PR review corrections: `apply-template` now requires document edit rights and hides out-of-scope/foreign-owned legacy rows; only Draft may be restyled, with a conditional write that refuses a document approved or reassigned during rendering. The direct action is hidden on reviewed records. The adjacent legacy upload-revision path also checks document edit rights and masks foreign-owned unscoped rows. Extracted header/cover pictures enter the logo library but never become the profile logo automatically, including when an old template is first read. Removed logos are no longer served, and logo responses are not cached. The uploader and design panel explain that image selection is manual. This supersedes the earlier auto-selection behavior in the 2026-11-30 rework entry. |

## Test results

| When (CAT) | Run | Result |
| --- | --- | --- |
| 2026-11-29 | ARIA policy suites (build, approvals, legacy, publication, versions, workbench, workflow routes, intake, schema) | 158 passed |
| 2026-11-29 | `test_aria_template_design.py` | 23 passed |
| 2026-11-29 | `tests/ui/test_aria_template_design_ui.py` | 3 passed (review panel screenshot checked) |
| 2026-11-29 | 29 extraction, intake, permission, registry and ARIA files | 3 failures (two upload tests sent fake bytes, one protocol test expected the old reply), fixed; rerun of those files passed |
| 2026-11-29 | Capability inventory check | matches |
| 2026-11-29 | `node --check` on the three changed scripts | pass |
| 2026-11-29 | Real-PostgreSQL lane (PG18, own container), with the new template review test | 103 passed |
| 2026-11-29 | Full backend suite | 3,621 passed, 104 skipped, 5 errors: the readiness rule fixture built a draft with an unreviewed template; fixed (500ab533), `test_readiness_rules.py` 17 passed |
| 2026-11-29 | Full browser suite (`tests/ui`) after the fix | 834 passed, 2 skipped, exit 0 (48 min) |
| 2026-11-29 | After logos: ARIA, template, builder, protocol and readiness files (15 files) | 228 passed, 1 skipped (Unix socket, Windows) |
| 2026-11-29 | After logos: `tests/ui/test_aria_template_design_ui.py` | 4 passed; logo section screenshot checked (checkbox layout fixed) |
| 2026-11-29 | PDF look of a rendered document | Not checked on this laptop (no converter installed); the production preview service converts it |
| 2026-11-29 21:38 | After logos: real-PostgreSQL lane (PG18, own container) | 103 passed |
| 2026-11-29 22:47 | After logos: full backend suite | 3,636 passed, 104 skipped, exit 0 (68 min) |
| 2026-11-29 23:30 | After logos: full browser suite (`tests/ui`) | 835 passed, 2 skipped, exit 0 (43 min) |
| 2026-11-30 09:53 | Rework (no approval chain, logo library, 056f3aa5): real-PostgreSQL lane (PG18, own container) | 103 passed |
| 2026-11-30 11:30 | Rework: full backend suite | 3,637 passed, 104 skipped, exit 0 (97 min) |
| 2026-11-30 12:23 | Rework: full browser suite (`tests/ui`) | 835 passed, 2 skipped, exit 0 (52 min) |
| 2026-11-30 | Review corrections: `test_aria_template_design.py` and `test_aria_policy_legacy.py` | 62 passed in separate focused runs; includes image-label exclusion, logo removal, ownership/scope, reviewed-file immutability, and approval-during-render race. |
| 2026-11-30 | Review corrections: seven related ARIA backend suites on the updated branch | 140 passed, exit 0. |
| 2026-11-30 | Adjacent legacy revision permission guard: `test_aria_policy_legacy.py` | 29 passed, exit 0; the seven-suite result above predates these two added regression cases. |
| 2026-11-30 | Review corrections: `node --check` on both changed scripts; `git diff --check` | Passed. |
| 2026-11-30 | Review corrections: `tests/ui/test_aria_template_design_ui.py` | 4 skipped on this checkout because `playwright.sync_api` is not installed; no browser pass claimed for this revision. |
| 2026-11-30 | Review corrections: disposable PostgreSQL lane | Not rerun locally: Docker Desktop API denied access. Earlier 103-pass PostgreSQL result belongs to the prior branch head. |

PR 58 (base of this branch) merged 2026-11-29 19:42 CAT as f420fbab on the owner's go-ahead, after CI passed on 4badcd29.

## Inventory (spec slice A step 1)

- `branding_engine.apply_template`: opens the template, keeps its whole body (cover, tables, sample headings), edits a
  title found by font size, a version line and a "Reference" table, then appends the source. Callers:
  `policy_workflow_service.build_draft` (generated drafts) and `routes.apply_template_to_document` (legacy uploads).
- `policy_workflow_service._load_scoped_template`: org and unit check, retired check; `build_draft` hashes the template
  file into the fingerprint and writes `template_id`, `template_sha256` on the draft.
- `routes`: templates page, list, upload, retire, download, apply. `static/js/aria_documents.js` and
  `aria_policy_workflow.js` pick a template by id.
- Isolated worker: `policy_extract_protocol` (socket, systemd unit with no network, 1 GB, 45 s), `policy_extract_worker`
  (local subprocess fallback for development), `policy_intake._extract_isolated` (chooses between them).
- Elsewhere: readiness rule counts active templates; super admin org purge and governance retention list the table.
