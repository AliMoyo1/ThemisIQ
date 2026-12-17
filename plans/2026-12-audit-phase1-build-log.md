# Audit Phase 1 build log

Baseline: PR #62 at `afb29f8f1353e06b633b69d49b2091ec0dc05991`, based on master `3dd8dd7b`. Work is in an isolated worktree; the main checkout and its uncommitted plans are untouched.

## Research before implementation

On 2026-12-14 I compared public audit workflow approaches. [CISO Assistant Community](https://github.com/intuitem/ciso-assistant-community) links audits, evidence, findings and review, and is actively maintained, but its AGPL-3.0 community licence and separate commercial components make source reuse inappropriate here. [SimpleRisk](https://github.com/simplerisk/code) is MPL-2.0 and has risk and audit workflow concepts, but is PHP and not a fit for this FastAPI/PostgreSQL stack. The public [eramba](https://github.com/eramba) organization primarily exposes helpers and templates; licensing and integration fit could not be established. I am taking only workflow ideas, not installing packages or copying code. This avoids postinstall scripts, telemetry and new data egress. The implementation uses existing GRID scope/RBAC, report-kit CSV guards and Python standard-library ZIP handling.

## Verification ledger

| Item | Finding, change and evidence | Status |
| --- | --- | --- |
| A1 | PR #62's backend job was cancelled, including the rerun; its PostgreSQL, browser, security, JS and schema jobs passed. Finding-reference backfill was inside a best-effort wrapper, allowing startup after failed numbering. It now propagates the error and has a regression test. Added an ordinary-role two-tenant test for GRID mention rows. | Focused SQLite passed; new exact-head PostgreSQL and full backend CI pending |
| A2 | Existing audit `download-all` silently omitted inaccessible and missing files. It now serves a complete, scoped review ZIP with manifest, index for every control and file, checklist, findings, hashes, CSV injection guard, 1,000 file and 256 MiB limits, and an audit-download event. Missing or mismatched bytes fail before response. | Focused route/package tests passed; exact-head CI pending |
| A3 | Existing `/api/users` exposed every active organization user to a GRID reader. Picker is now audit scoped and omits email. Bulk assignment reruns server filters, caps at 500, refuses cross-unit and locked audits, is idempotent, and creates one in-app notice per changed batch. Comment mentions use separate IDs and recheck current access before notice. | Focused role/browser tests passed; exact-head CI pending |
| A4 | Analytics offered only 7/30/60/90 days. Added a validated 365-day option with coverage state, plus a GRID finding heatmap whose cells link to the exact scoped finding filters. | Focused route/browser tests passed; exact-head CI pending |

Local verification on 2026-12-14: seven new backend cases passed; GRID finding/team/report regression selection passed. The new GRID browser journey and the Analytics browser cases passed after fixing a missing `showToast` call. The full backend suite is still running. Docker Desktop is unavailable locally, so the disposable PostgreSQL test is queued in CI. None of these results establishes production deployment or audit sign-off.

First PR #63 CI head `e088737b`: PostgreSQL ordinary-role/security, browser smoke, secret scan, JS and dependency jobs passed. The backend job stopped at the capability-inventory drift gate before running pytest. Regenerated the inventory for the new routes. An additional archive review found quadratic checklist grouping and no metadata-row cap; the builder now groups checklist items once and refuses over 10,000 combined records without truncation. These updates require a new exact-head CI run.

On head `39734b70`, PostgreSQL, browser smoke, secret scan, JS and dependency checks passed; full backend was still running at this log update. A legacy export-safety test assumed an audit ZIP would include a nonexistent file. The new contract returns HTTP 409 for that case. Updated the test to use an actual scoped file and assert the stricter report permission and ASCII filename behavior; the targeted test passed locally. The GRID audit team/finding/Phase 1 browser selection also passed locally. A new exact-head CI run remains required after this test change.

A4 review: the heatmap briefly counted a historical finding with a NULL stage in the Open cell while the linked finding filter uses exact `cap_status='Open'`. It now reports that record as unclassified, so the linked set and number agree. A regression test with a NULL stage passed locally. This correction also requires exact-head CI.

Final package review added checklist descriptions and the finding's recorded description, cause, actions, management response, verification and dates to `findings.csv`; the previous summary-only columns would have required an auditor to return to the app. CSV cells remain formula guarded. PostgreSQL bulk assignment now locks the audit row before checking `is_locked`, serializing with a concurrent audit lock. The updated focused package, export-safety and assignment tests pass locally. Final exact-head CI is pending.

Do not mark a phase complete from local focused checks. Browser, PostgreSQL, full backend and exact-head CI evidence belong in this ledger when run.
