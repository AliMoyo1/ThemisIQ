# ARIA document templates: extract design, generate correct content

Status: proposed implementation plan. Prepared 29 November 2026. This document is a build specification, not a claim that the feature is implemented.

## 1. Problem and outcome

An uploaded sample template can say "ISO 42001" on its cover while the user is generating a PCI DSS audit document. The current ARIA renderer keeps the template body and changes only a few fields, so the incorrect sample heading can appear in the output. The intended outcome is that a user can reuse the visual design of an existing DOCX while every substantive word in the generated document comes from the selected, authorized ThemisIQ record or an explicitly reviewed user input.

The feature has two distinct modes:

1. **Extract design** (default): retain a bounded visual profile: page dimensions, margins, theme colours, font roles, headings, table and border styles, spacing, header/footer layout, and a reviewed logo. Never copy sample paragraphs, framework titles, approvals, dates, or other content from the uploaded document.
2. **Mapped layout** (advanced): preserve a deliberately curated DOCX layout only after its content-bearing regions are tagged with supported slots and reviewed. Every non-slot text region must be classified as approved static text, or removed. No arbitrary template expressions.

Existing policy import and composition remains a separate path. A user who imports a completed subsidiary policy retains the original and may explicitly make a new branded candidate; applying a design profile must not silently rewrite the imported approved artifact.

### Non-negotiable rules

- The selected framework and control set come from authorized ThemisIQ records. The upload supplies appearance, not compliance claims.
- A template never supplies an approver, signature, effective date, version, document owner, organization, business unit, or framework name unless a reviewer explicitly enters that value into the draft's governed metadata.
- A preview is generated from the same renderer and input snapshot as the final candidate. Approval refers to the preview's exact DOCX and PDF hashes.
- Existing approved documents and historical template files remain immutable and downloadable within their scope.
- Unsupported Word features result in a visible warning or a blocked build. They never silently disappear or appear with stale text.
- Template extraction is deterministic and uses no AI tokens. Optional AI suggestions would need their own privacy and accuracy review.

## 2. Current code to inspect before editing

| Area | Current behaviour | Required change |
| --- | --- | --- |
| oneforall/modules/aria/branding_engine.py, apply_template around line 248 | Opens the uploaded template, keeps its body, updates a heuristic title/version/table, then deep-copies source paragraphs and tables. The framework argument is unused. | Replace this call for new managed builds with a clean renderer driven by a validated design profile. Keep the legacy function only for historical compatibility until migration is complete. |
| oneforall/modules/aria/routes.py, api_templates_upload around line 1862 | Reads full upload before size check, saves raw DOCX, and can reset defaults for every tenant using an unscoped update by doc_type. | Stream to a bounded staging file; validate in the isolated worker; require scope and review; clear defaults only within the same org, BU, doc_type and mode. |
| oneforall/modules/aria/policy_access.py, template_scope_sql around line 119 | Rows with null org_id are visible to all tenants as legacy templates. | Do not create further null-org templates. Limit use of legacy rows to historical reads and explicit conversion; new builds require an approved scoped profile. |
| oneforall/modules/aria/policy_workflow_service.py, build_draft around line 605 | Generated markdown documents use apply_template; composed DOCX rejects template_id and retains its own presentation. Fingerprint includes source template hash. | Add profile version/hash, style mapping and renderer version to fingerprint; snapshot the exact approved profile; keep imported-doc path explicit. |
| oneforall/modules/aria/policy_composition.py | Imported document composition supports replacing cover/body/both and diagrams, with layout checks. | Add an optional, explicit new-candidate design application that preserves original/revision history and reuses layout checks. |
| oneforall/modules/aria/policy_layout_check.py | Compares sections, headers, footers, images, links and fields. | Extend result checks to required semantic content and any leftover sample identifiers. |
| oneforall/modules/aria/policy_docx_validation.py and policy_extract_protocol.py | OOXML ZIP guard exists. Separate socket worker accepts DOCX/PDF bytes with a 25 MiB source limit and 1.5 MB response limit. | Extend the worker with a style-profile operation; do not parse untrusted templates in the web process. Add external-relationship and active-content rejection. |
| oneforall/modules/aria/templates/templates.html | One-step upload modal promises formatting merge, with no mapping or preview. | Make a staged upload, mapping, preview, and approval wizard. |
| oneforall/database.py, aria_doc_templates | Template row includes file metadata and later org/BU/active/hash fields. | Add versioned profile and review state storage and indexes in both SQLite and PostgreSQL initialization/migration paths. |

Read current branch and tests first. Rebase or reconcile with any newer work before changing these files. Do not overwrite unrelated changes in the main checkout.

## 3. Open-source evaluation and dependency decision

Repository instructions require comparison before an unfamiliar implementation.

| Project | Licence, maintenance and fit | Decision |
| --- | --- | --- |
| [python-docx](https://github.com/python-openxml/python-docx), [styles guide](https://python-docx.readthedocs.io/en/latest/user/styles-using.html), [headers guide](https://python-docx.readthedocs.io/en/latest/user/hdrftr.html) | MIT; upstream release history and current docs are available. Already pinned as version 1.1.0 in oneforall/requirements.txt. Reads styles and writes clean DOCX. Some advanced OOXML requires bounded lxml code. | Reuse pinned dependency and existing lxml. Verify each API against version 1.1.0, since current upstream docs may describe newer behaviour. |
| [python-docx-template](https://github.com/elapouya/python-docx-template), [manifest](https://github.com/elapouya/python-docx-template/blob/master/setup.py) | LGPL-2.1-only, Jinja2 templating, requires a newer python-docx than this repo currently pins. Useful for trusted authored templates, but arbitrary uploaded expressions increase review and supply-chain surface. | Do not add for this build. Use an allowlisted slot grammar with no expression evaluation. Reconsider only after licensing, package and privacy review. |
| [docxcompose](https://github.com/4teamwork/docxcompose/blob/master/README.rst), [licence](https://github.com/4teamwork/docxcompose/blob/master/LICENSE) | MIT; maintained repository. Appends DOCXs using the first document's styles and headers. That preserves exactly the sample front matter that caused the incident. | Do not use to merge an arbitrary uploaded template with generated content. |
| [Microsoft Word content controls](https://learn.microsoft.com/en-us/office/client-developer/word/content-controls-in-word) | A native way to mark semantic slots in curated Word documents; no new Python package. | Use a small allowlisted subset for advanced mapped layouts, with server-side validation and explicit review. |

Initial source and package-manifest review only; no new package has been installed or exhaustively audited. Before any future dependency is added, inspect the exact pinned distribution and transitive dependencies for obfuscation, install hooks, unsolicited network or credential access, typosquatting, abandonment and release anomalies. Record licence approval and hashes. This build is designed to require no new package.

## 4. Data model and storage contract

Create a versioned design profile, rather than mutating a template row in place. Recommended table: aria_template_versions. Keep aria_doc_templates as the logical template identity and parent, or migrate to a new identity table if that is less intrusive after reviewing all references. The chosen schema must support:

- id, template_id, version_number, org_id, business_unit_id, doc_type, mode (design_profile or mapped_layout), state (staged, needs_mapping, ready_for_review, approved, rejected, retired).
- source_file_path, source_sha256, profile_json, profile_sha256, extractor_version, renderer_version, schema_version, created_by/at, reviewed_by/at, review_decision, review_note, approval_snapshot_sha256.
- preview_docx_path/hash and preview_pdf_path/hash for the exact review candidate; issue_manifest_json with severity, code, location and suggested action.
- A unique current approved version per template identity and explicit default selection scoped to organization, nullable BU, document type and mode. Null BU means intentionally organization-wide; it is not a missing value.
- Immutable version rows after approval. Correction creates a new version. Soft-retire, do not delete referenced files.
- Indexes on org/BU/state, template/version, and scoped default selection. Add matching SQLite and PostgreSQL schema and migration tests. Never rely on SQLite-only behaviour for tenant isolation.

Canonical profile JSON, schema_version 1, is strict and size-bounded. Example shape:

~~~json
{
  "schema_version": 1,
  "mode": "design_profile",
  "page": {"width_twips": 12240, "height_twips": 15840, "margins_twips": {"top": 1440, "right": 1200, "bottom": 1440, "left": 1200}},
  "theme": {"text": "253235", "accent": "8A6C31", "rule": "D4D9D4"},
  "roles": {
    "body": {"font": "Aptos", "size_half_points": 22, "color": "253235"},
    "title": {"font": "Aptos Display", "size_half_points": 36, "bold": true},
    "heading_1": {"font": "Aptos Display", "size_half_points": 30, "bold": true},
    "heading_2": {"font": "Aptos", "size_half_points": 26, "bold": true}
  },
  "table": {"header_fill": "E8EAE6", "border_color": "BBC5C0", "border_size_eighth_points": 4},
  "header": {"layout": "logo_left_title_right", "logo_asset_id": null},
  "footer": {"layout": "page_number_and_classification"},
  "mapping": {"source_style_ids": {"title": "Title", "heading_1": "Heading1"}},
  "warnings": []
}
~~~

This is illustrative, not permission to accept arbitrary JSON. Implement a typed validator with allowlisted keys, bounded arrays/strings/numbers, approved fonts/fallbacks, RGB hex colours, sane page/margin ranges, and a maximum serialized profile size. No literal sample paragraphs, framework names, comments, embedded fonts, external URLs, field instructions, arbitrary XML, scripts, or binary data may be stored in the profile. A candidate logo is stored separately as a normalized PNG, only after review of ownership/usage rights. Reuse the existing 2 MiB and 2-megapixel logo limits in policy_composition.py.

The original uploaded DOCX remains private and scoped for audit/conversion; the renderer must read only the approved profile and approved optional assets. Store private files beneath the existing ARIA organization storage root using generated names, path containment checks, restrictive permissions, hashes, and atomic rename. Never serve by a user-supplied path.

## 5. Exact build sequence

### Slice A: safety gates and schema

1. Inventory references to aria_doc_templates, template_id and apply_template. Record exact behaviour for draft creation, preview, approval, legacy document application, defaults, download and archive.
2. Add a strict, bounded upload helper that streams a DOCX into a private staging file, stops beyond the smaller of the route limit and worker 25 MiB limit, and removes the staging file on error. Do not call file.read() without a bound. Verify declared MIME only as a hint; validate actual ZIP/OOXML bytes.
3. Extend policy_docx_validation.py to reject external relationships, remote template references, external images/links where they could fetch or track on rendering, unexpected custom XML/active parts and duplicate ZIP names. Allow ordinary links as text only if they cannot be dereferenced by the renderer. Test traversal, case variants and encoded relationship targets. Preserve existing macro/OLE/ActiveX/size guards.
4. Extend policy_extract_protocol.py with an operation discriminator while keeping version 1 parse requests compatible. New operation style_profile accepts DOCX only, validates before parsing, and returns a bounded typed profile proposal and issue manifest. Update the worker entry point, socket tests and deployment health check. The web process fails closed when the worker is absent or returns malformed data.
5. Add schema and indexes. Implement an explicit migration for existing rows: mark as legacy_unreviewed; preserve source bytes, existing document references and historical downloads; do not automatically approve or make them available to new managed builds. Existing approved document versions remain unchanged.
6. Fix scoped default selection as part of this slice. Reset defaults only for the exact org/BU/doc_type/mode key; use a transaction and uniqueness protection so concurrent approvals cannot produce two defaults. Ensure create/approve/retire routes use server-derived org/BU scope and return 404 for inaccessible IDs.

### Slice B: deterministic style extraction

1. In the worker, inspect theme1.xml, styles.xml, numbering.xml, settings.xml, section properties, header/footer parts and representative paragraphs/tables through python-docx plus bounded lxml where necessary. Count and cap styles, sections, images, table cells and total XML nodes before traversing.
2. Infer role candidates from style IDs/names and actual usage: body, title, subtitle, heading 1-3, list, caption, table header/body. Record confidence and provenance (part, style ID, paragraph index) for each proposed mapping. Treat direct formatting as a suggestion; do not infer a semantic role solely from large font size.
3. Extract normalized visual tokens only. Resolve theme colours into RGB, font aliases/fallbacks, border width/style/colour, shading, alignment, indentation, line/paragraph spacing, page dimensions and header/footer geometry. Never return body or header/footer text in the profile. The worker may return short redacted labels for the review UI separately; do not save those as reusable tokens.
4. Detect unsupported features: floating shapes/text boxes, SmartArt, embedded charts, unusual fields, tracked changes, section changes and unrecognized numbering. Record whether each is blocking or reviewable. Do not claim visual fidelity when the renderer cannot reproduce it.
5. Extract candidate logos as isolated images; identify placement and hash. Require user choice and licence confirmation before storing a normalized approved logo. Do not reuse a subsidiary's logo in another organization's output by default.
6. Preserve source hash and extractor version. Running extraction twice on identical input and version must produce equivalent canonical profile JSON and issue codes.

### Slice C: clean renderer and mapped layout

1. Create a new module, for example oneforall/modules/aria/policy_design_renderer.py. Input: authorized semantic document data, approved template-version snapshot and optional approved assets. Output: fresh DOCX. Do not open the uploaded source DOCX in this renderer.
2. Start from a clean document/package, define named paragraph/table styles from the profile, set page and section properties, and render semantic blocks in order. Title, framework names, document number, owner, approver, version, dates, review cycle, classification and body come from the governed draft fields. If a required field is absent, display a review placeholder in preview but block final approval. Never invent an approver or effective date.
3. Link diagrams, images and approved logo through normal package relationships. Reuse the existing deterministic diagram input and image verification; eliminate the current need to add images as a special fix after copying raw paragraphs.
4. For mapped_layout mode, accept only explicitly tagged Word content controls or a narrowly specified literal slot syntax. Allow slots for document.title, document.id, document.version, framework.names, organization.name, business_unit.name, owner, approver, effective_date, review_date, body, table_of_contents and approved_logo. Define which slots may repeat and which are required. Reject unknown tags, nested conflicting slots, missing required slots, raw Jinja/expression syntax and duplicate single-value slots.
5. At mapping review, show every non-slot text block in body, headers, footers, tables, drawings and text boxes. Require the reviewer to mark it approved static text or remove it. Block an unmappable text-bearing region. No bulk "approve all sample text" button. If the implementation cannot enumerate a text-bearing Word feature, mapped_layout is unavailable for that upload; design_profile remains possible.
6. Render mapped_layout into a fresh candidate package; replace slot content with escaped plain text or supported rich blocks. Copy only reviewed structural elements and approved assets, with explicit relationship rewriting. Do not run a general templating engine over user XML. The easiest safe first release may support only the subset of content controls the renderer can fully verify; document unsupported controls in the UI.
7. Remove or deprecate the unused framework parameter in the legacy brander. The new renderer must receive selected framework IDs and resolve labels under the actor's org/BU authorization. Support multiple selected frameworks without silently choosing one.

### Slice D: UI, preview and review

1. Replace the current one-step template upload in templates.html with four steps: Upload and scope; Design extraction; Map and adjust; Preview and approve. Keep drafts private to the authorized org/BU. Show source filename/hash and profile version.
2. Upload step: choose document type, organization or business unit scope, mode, name and description. Default design_profile. Require an explicit organization-wide choice from a user with the matching capability.
3. Extraction step: compare a cropped source view with a generated design-only sample. Present role mappings, colour swatches, typography, table/border styles, margins, header/footer layout and logo candidates. Display confidence and issue location. Let users correct mappings and remove elements.
4. Preview step: generate a DOCX and PDF using synthetic sample data including a PCI DSS title, a long title, multiple headings, a table, a diagram and a different organization name. Show side-by-side source and output plus a machine-readable difference report. The source is evidence of design only, not content authority.
5. When applied to a real draft, show a second content-specific preview and checklist: selected framework(s), document title, organization, BU, owner, approver, version, dates, old labels detected, missing slots, clipped content, layout differences, logo rights. Reviewer can download exact DOCX/PDF before approval.
6. Approval action records reviewer, timestamp, exact preview/output hashes and issue resolution. Enforce existing policy approval and segregation rules for the document candidate; template approval capability should be separate from document approval. Editing mapping/profile after approval creates a new template version and invalidates old previews.
7. Provide clear errors: invalid DOCX, worker unavailable, unsupported layout, unresolved slots, stale sample text, changed profile, expired preview, out-of-scope template. Avoid returning source contents in API errors or logs.

### Slice E: workflow integration and compatibility

1. Change policy_workflow_service.build_draft for generated markdown to require an approved scoped design profile or mapped layout. Pin template_version_id, profile SHA-256, renderer version, semantic input hash and approved asset hashes in the build fingerprint.
2. Copy the exact profile JSON and permitted assets to an immutable build snapshot. Populate or replace the currently unused template_snapshot_path field with a real snapshot reference. Recheck file hashes before rendering and before recording the build.
3. Keep composed/imported DOCX path unchanged by default. Add a separate "Create branded revision" action that asks the user to choose retain current layout, apply design_profile, or compose a new cover. It creates a new candidate; it never edits the registered original or an approved version in place.
4. Update the legacy apply-template document route so it cannot create an unreviewed output with retained sample content. Route it to the approved new flow, or remove it from the UI with a clear migration message while preserving historical downloads.
5. Update templates list/default behaviour so only approved active versions are selectable for new builds. Legacy rows show "Needs design review"; conversion runs extraction and human approval. Do not expose global null-org rows across tenants in the new selection endpoint.
6. Update provenance metadata and audit logs: source template ID/version/hash, profile hash, selected framework IDs, renderer version, asset hashes, build hash, preview PDF hash, reviewer and approval decision. Log identifiers and issue codes, not extracted policy text.

## 6. Output validation and residue detection

Validation is a gate, not a promise that text extraction sees every Word construct.

1. Validate the new DOCX package with the existing OOXML guard. Reopen it and extract visible text from document body, tables, headers, footers, footnotes/endnotes where supported, comments, fields and text boxes. Extract PDF text from the actual preview as an independent check.
2. Build a comparison manifest from the selected framework/organization labels and the source template's observed framework identifiers. Scan output for old sample identifiers, unresolved slot markers, placeholder examples and duplicated front matter. Normalise whitespace/case/punctuation and inspect XML text nodes as well as rendered PDF text. Block on an old, unselected framework name such as ISO 42001 when the authorized selection is PCI DSS, unless the reviewed policy body legitimately discusses it and the reviewer explicitly resolves the location.
3. Check required positive content: chosen framework label(s), correct document title, body headings, version, organization, mandatory metadata and expected diagram captions. Compare important body text counts/section count against the source semantic model so no content is silently dropped.
4. Compare output layout manifest with the approved profile and run policy_layout_check.py. Block missing diagrams or image relationships, missing title, unreadable pages, overflow that the converter can detect, broken TOC/fields and conversion failure. A visual PDF preview remains required for human review of issues machine checks cannot prove.
5. Return a structured issue list with code, severity, location, expected/observed and whether manual resolution is allowed. Warnings remain visible on the candidate and approval record. No automatic approval on "no issues."

## 6A. Endpoint and state contracts for the implementer

Keep the existing /aria route prefix and existing CSRF/session conventions. Confirm the route names against routes.py before coding; these are proposed contracts, not current endpoints. Every response carries template_version_id, state, lock_version and issue_codes where applicable. Never return private file paths or full source text in a list response.

| Proposed endpoint | Input and success | Authorization and conflict behaviour |
| --- | --- | --- |
| POST /aria/api/template-versions | Multipart DOCX, name, doc_type, mode, requested BU or explicit organization-wide flag. Return 202 with version ID and staged state. | aria.policy.create plus authorized BU; 413 for oversize, 422 invalid DOCX, 503 worker unavailable. Upload is private and not selectable yet. |
| GET /aria/api/template-versions/{id} | Scoped metadata, proposed profile, role confidence, issue manifest, asset candidates and lock_version. | ARIA module read plus scoped template management. Out-of-scope ID returns 404. |
| PATCH /aria/api/template-versions/{id}/mapping | Versioned profile edits, selected logo asset, issue resolutions and expected lock_version. Return new lock_version and state. | aria.policy.edit_own or edit_any as appropriate; only staged/needs_mapping; 409 on stale lock or immutable state. Revalidate entire profile server-side. |
| POST /aria/api/template-versions/{id}/preview | Expected lock_version, synthetic or authorized draft context. Return exact preview IDs, hashes and issue list. | Scoped edit capability, bounded render job, no storage-public URL. Rebuild preview after any profile/input change. |
| GET /aria/api/template-versions/{id}/preview/{preview_id}/{format} | Stream scoped DOCX or PDF from immutable preview. | Same scope as version; 404 on mismatch/expired preview; Content-Disposition attachment; do not expose source. |
| POST /aria/api/template-versions/{id}/submit-review | Expected lock_version and exact preview hashes. State becomes ready_for_review. | Editor capability; requires zero blocking issues and a live preview. |
| POST /aria/api/template-versions/{id}/decision | approve/reject, reason, expected lock_version and exact preview/profile hashes. | Separate template-approve capability; reviewer eligibility/segregation check; atomic state transition; 409 if any input changed. |
| POST /aria/api/templates/{id}/default | Approved version ID, scope key and expected lock_version. | Scoped manager capability. Transactionally clear/reassign only the exact org/BU/doc_type/mode key, then verify one default. |
| POST /aria/api/templates/{id}/retire | Reason and expected lock_version. | Scoped management capability; preserves existing builds/history and clears scoped default if applicable. |

State machine:

~~~text
staged -> needs_mapping -> ready_for_review -> approved -> retired
   |           |                  |
   +------> rejected <------------+
~~~

Extraction completion moves staged to needs_mapping. A user mapping edit to a submitted version returns it to needs_mapping and invalidates the preview; an approved version is never edited. A rejection is terminal for that version; the user can create a successor version from the same source if authorized. A temporary worker/render failure does not advance the state.

Suggested structured error codes: INVALID_DOCX, ARCHIVE_TOO_LARGE, EXTERNAL_RELATIONSHIP, UNSUPPORTED_LAYOUT, WORKER_UNAVAILABLE, PROFILE_INVALID, UNKNOWN_SLOT, UNCLASSIFIED_TEXT, STALE_SAMPLE_TEXT, MISSING_REQUIRED_FIELD, PREVIEW_STALE, TEMPLATE_OUT_OF_SCOPE, IMMUTABLE_VERSION. Follow existing response conventions where they are already standardized; do not create two incompatible error formats.

Storage transaction rule: write and fsync the staged file first, validate/extract it, then insert the scoped version row. When a later database operation fails, remove only newly staged unreferenced files. When replacing a preview, keep the old preview referenced by any submitted/approved decision. The approval transaction locks and rechecks version, profile, preview hash and actor scope before changing state. If PostgreSQL and SQLite differ in lock syntax, use existing repository helpers and cover both in tests.

## 7. Security, privacy and scope

- Treat uploaded DOCX as hostile. No template parsing in the web process, no network access from the extraction worker, no external image fetch, no macro/ActiveX/OLE/remote-template support, no arbitrary XML expression evaluation. Keep worker resource limits, sandbox and socket permissions; check actual systemd unit before release.
- Authenticate and authorize every list, upload, preview, edit, approve, download, default and retire route. Server determines org/BU; no client-supplied org override. Return 404 for an inaccessible template/version/preview. Tests must include parent/subsidiary and cross-BU cases.
- Limit upload bytes, ZIP entries/expansion, XML nodes, styles, sections, images, profile JSON, worker response, rendering time and PDF page count. The existing worker source ceiling is 25 MiB; keep frontend and backend limits consistent.
- Escape all text written to DOCX/XML or HTML. Never include a private original in a public static path or a tenant-neutral cache key. Prevent path traversal and symlink escape in stored files and download routes.
- Keep original source private for audit. Review retention settings and legal holds before deletion; no silent purge of historical templates or approved documents.
- Make logo ownership explicit. A subsidiary sample logo is not automatically reusable by its parent or another organization.

## 8. Test plan with concrete fixtures

Create minimal DOCX fixtures programmatically in tests and one reviewed visual fixture. Avoid uploading real client documents to CI.

| ID | Fixture/action | Required result |
| --- | --- | --- |
| T01 | Sample template cover/title/header/table says ISO 42001; build PCI DSS audit document in design_profile mode. | Output DOCX and PDF contain PCI DSS and selected metadata; no copied ISO 42001 sample cover/title/header/table. Colours, fonts, border and page dimensions match approved profile within stated tolerances. |
| T02 | Source has a large first body heading and a complex body table. | All semantic content is retained once, in order; no heuristic first-heading loss; table cells and relationships render. |
| T03 | Source has diagram and approved logo. | Both appear in DOCX and PDF, with working image relationships; logo has approved asset ID and usage scope. |
| T04 | Selected document legitimately mentions ISO 42001 in its own body while primary framework is PCI DSS. | Residue scanner reports exact location; reviewer can resolve only with an explicit reason and authorization. No silent blanket suppression. |
| T05 | Mapped layout has unknown slot, duplicate title slot, unclassified static ISO text, text in shape, or unsupported field. | Preview/approval blocked with issue and location; no partial output recorded as ready. |
| T06 | Same approved profile and semantic inputs rebuilt twice. | Deterministic fingerprint and idempotent result. A changed profile/version/assets creates a new build, never rewrites the old one. |
| T07 | Upload malformed ZIP, ZIP bomb, macro/OLE, path traversal, external relationship, missing worker or oversized response. | Rejected with safe error, staging cleaned, no database-approved version, no outbound fetch. |
| T08 | Parent org user, subsidiary user, unrelated tenant user and two BU users access templates/previews/defaults. | Only authorized scope visible/useable; denied IDs return 404; default reset cannot affect another scope. Real PostgreSQL and RLS paths pass. |
| T09 | Legacy template rows with null org_id and already approved documents. | Historical downloads remain intact; new build cannot use unreviewed legacy template; conversion produces a new version. |
| T10 | Imported original plus explicit branded revision. | Original hash and approval history unchanged; new candidate has profile/version provenance and its own review gate. |
| T11 | Concurrent approve/default actions and stale preview approval. | One scoped default, one immutable approved version; stale hash/lock returns conflict. |
| T12 | Long title, multipage table, footer page numbers and PDF preview. | No clipping/blank pages/broken TOC by visual and document checks; unresolved overflow blocks approval. |

Implement focused backend tests, worker protocol/validation tests, route permission tests, browser upload/map/preview/approve tests, PDF/DOCX inspection, and disposable PostgreSQL schema/RLS tests. Run them separately and record their exit codes. Then run the repository's required full backend and browser CI lanes on the exact commit to be merged. A skipped browser lane is not a pass.

## 9. Delivery, release and rollback

1. Land the work in an isolated worktree/branch. Keep the current dirty main checkout untouched. Separate PRs by safety/schema, extraction/renderer, and UI/integration if the complete feature cannot be reviewed safely in one PR; never enable new template selection before all gates exist.
2. Before release, inventory template counts by state and scope, references from drafts/approved versions, and the isolated worker's deployed version. Back up and restore-test PostgreSQL plus private ARIA template/profile files. Check disk space, worker socket and PDF preview worker.
3. Deploy the backward-compatible database migration and worker operation before the web app. Health-check the new protocol. Roll out design_profile behind an organization-scoped flag, convert one synthetic template, and run T01/T08 against the staging or pilot organization.
4. Enable for selected organizations only after successful preview and signed template review. Do not change existing approved document bytes. Preserve legacy rows for historical access.
5. Rollback plan: disable the new selection flag and restore prior app/worker binaries; leave additive schema and immutable new rows intact. If new drafts were built, retain their files and mark their state for review, not silent deletion. Never restore a whole database over later client work without a separate recovery decision.
6. Record exact migration checks, deployed SHA, backup ID, worker version, health results and any remaining warnings in the release ledger.

## 10. Done means

- A user can upload an ISO 42001 sample document, approve its design for a PCI DSS output, and generate a PCI DSS DOCX/PDF that keeps the approved visual traits while all framework/organization/approval content comes from authorized draft data.
- The same holds for header, footer, cover, tables, shapes and PDF text, or the affected feature is clearly unsupported and blocks approval.
- Tenant and BU scope, template defaults, review states, immutable history, downloads and audit logs pass SQLite, disposable PostgreSQL, browser and security tests.
- Imported originals and prior approved versions remain unchanged; a branded imported revision requires a new explicit action and approval.
- Every required CI check passes on the exact merge head, and release/rollback instructions are updated. Until then this plan remains proposed.
