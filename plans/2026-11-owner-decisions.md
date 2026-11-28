# Owner decisions after the 2026-11-16 release (2026-11-18)

Owner request in chat: "apply best practices to the decisions i need to make". Each entry records the adopted decision, why, its cost and how to change it. These are chat confirmation, not sign-off. Follows [2026-11-deploy-wait-and-backups.md](2026-11-deploy-wait-and-backups.md).

## O1 Main checkout: archive the edits, then move it to master

Facts checked 2026-11-18:
- The main checkout is on `codex/security-remediation-2026-10-21` (470a6d0b), 191 commits behind master.
- Its one commit is already on master: `git cherry` shows it as equivalent to 9e272912.
- Of its 45 uncommitted edits, 4 match master exactly and 4 delete files that master also removed. The other 37 are drafts of work that master finished differently: the AI literacy retirement (7f20bb89, PR 14), reports and the Evidence Vault.

**Decision.** Keep the edits in git as a reference and move the checkout to master. Do not merge the drafts.
- Done 2026-11-18: local branch `archive/main-checkout-edits-2026-11-16` (03261a33) holds all 45 edits on top of 470a6d0b. It was built from the saved patch with a temporary index, so no working tree changed. It is not pushed.
- Owner step: run the switch commands in chat on the laptop.

**Why.**
- An outdated checkout invites a later session to build on 191-commit-old code.
- The archive keeps the drafts as a real commit, which `git show` and `git diff` can read, so nothing is lost.

**Cost.**
- Uncommitted edits in the checkout are discarded once the archive exists.
- Untracked files there stay; `git switch` stops rather than overwrite one.

**Change.**
- To bring back any draft: `git checkout archive/main-checkout-edits-2026-11-16 -- <path>`.
- To keep the archive off the laptop too, push the branch. That needs the owner's go-ahead.

## O2 Offsite backup copy (deferred gate, deployment guide section 10)

**Decision.**
- Copy each verified nightly dump to a Hetzner Storage Box in a different Hetzner location from the VPS.
- Encrypt it on the VPS before upload with restic, installed from the Ubuntu archive (apt), not from a downloaded script.
- Connect with an SSH key only.
- Turn on the Storage Box's automatic snapshots, which are managed from the Hetzner console and cannot be deleted with the VPS's key.

**Why.**
- 3-2-1: today every copy sits on the one disk it protects.
- Same provider and same jurisdiction as the VPS, so no new data processor and no new cross-border transfer to assess for Econet data.
- Client-side encryption means the provider holds only ciphertext.
- Snapshots the VPS cannot delete protect against an attacker who takes the VPS.
- The old app-side rclone/R2 path in `modules/grid/scheduler.py` is disabled ("host backup service is authoritative") and would add a new processor. Do not revive it.

**Cost.**
- A few euros a month.
- A restic password that must be stored outside the VPS (owner's password manager). Without it the copy cannot be restored.
- One more scheduled step to watch.

**Change.**
- Any S3-compatible target works with restic. A different provider needs a processor and transfer review first.

**Owner gate.** Buy the Storage Box and pick its location. I then follow the research-first rule (compare restic, borg and rclone-crypt, and check supply chain), build `scripts/offsite_backup.sh` with tests, update the guide and open a PR. Nothing runs on the server without the owner.

## O3 Backup retention

**Decision.**
- Offsite: `restic forget --keep-daily 30 --keep-weekly 12 --keep-monthly 12`.
- Local: keep 14 nightly dumps.
- Local pruning starts only after the offsite copy has run green for 7 nights in a row.
- Pruning pauses while any legal hold is active.

**Why.**
- Grandfather-father-son retention covers recent mistakes (daily), slow-noticed corruption (weekly) and audit look-back (monthly) at small cost (about 6.7 MB a night).
- Never delete the only copies before a second copy exists.
- Backups hold personal data, so they need an end date. A deletion request stays in backups for at most 12 months. That limit belongs in the platform's own RoPA and privacy notice.

**Cost.**
- Restoring to a day older than 30 days is only possible at weekly or monthly points.
- Restoring anything older than 12 months is not possible.

**Change.** The `--keep-*` flags and the local count in the backup script.

## O4 Prove the backups keep working

**Decision.**
- Add a freshness alert: the backup script writes a timestamp-only status file. The app tells admins when the newest verified backup is more than 26 hours old.
- Once the offsite copy exists, run a restore from it once a month into a temporary database. Record row-count parity in the ledger.
- Build both with O2.

**Why.**
- Cron failures are silent, and a backup never restored is a hope, not a backup.
- The nightly script already restores each dump locally. The gap is the offsite copy and noticing a missed night.
- `scripts/weekly_restore_drill.py` targets the retired zip backups and postgres:16. Replace it rather than reuse it.

**Cost.** One small script change and one scheduler check. Monthly drill time.

**Change.** The 26-hour threshold and the drill frequency.

## O5 Import throughput: keep one worker, measure during the pilot

**Decision.**
- Keep `MaxConnections=1`.
- During the licensed import pilot, run the two read-only checks in chat once a week:
  - 503s on `/api/policy-imports`;
  - worker start-to-stop times and memory peaks from the PID 1 journal.
- Review if either of these happens:
  - more than one collision (503) a week;
  - a worker's memory peak above 600 MB.

**Why.**
- Each worker may use up to 1 GB (`MemoryMax`). The host has about 1.9 GB free and no swap, so two parsers at once could push the out-of-memory killer onto PostgreSQL or the app.
- Raising the limit without measured peaks would trade a rare, retryable 503 for an outage risk.

**Cost.** Users who collide retry by hand (decision D4).

**Change.**
- More workers need measured headroom: a larger host (8 GB) or a lower `MemoryMax` backed by the measured peaks.
- Change `MaxConnections` through the repo and a release, never by a hand edit on the host.

## O6 Sentinel unit-access audit: run it now

**Decision.**
- Run `scripts/audit_sentinel_unit_access.py` on the VPS before the pilot. It is read-only and prints counts only.
- Paste the output into chat. I record it here.
- Any record with no unit or an out-of-scope unit gets a fix plan before the pilot widens.

**Why.** The unit rule shipped in rounds 1 to 5. The audit is the only proof that existing production records follow it.

**Cost.** One command, a few seconds of read load.

**Change.** Not applicable. Rerun after any unit reassignment.

## O7 PR 12: close without merging

**Decision.**
- Close PR 12 with a comment saying it is superseded. Keep its branch.

**Why.**
- It is a docs-only status snapshot from 2026-10-20. Later ledgers, mainly `plans/CURRENT-BUILD-STATUS-2026-11-05.md`, and PRs 13 to 56 replaced it.
- Its 46 browser failures predate many later full-browser runs on master.
- Merging stale status text would contradict the current ledgers.

**Cost.** None. The branch and discussion stay readable.

**Change.** Reopen it on GitHub.

**Owner step.** Run the close command in chat, or tell me to close it.

## O8 PR 54 effectiveness and ERM residual changes

Facts:
- Rescoring is event driven, not a batch. A control is rescored when an audit finishes, its status changes, an ORM event fires, or evidence is unlinked or archived. See `core/event_handlers.py` and `_rescore_controls` in `modules/evidence/routes.py`.
- Scores therefore move one control at a time from 2026-11-16 onward, each with the usual audit trail.

**Decision.**
- Do not force a bulk rescore.
- Tell risk owners and the CISO, in one short note, that a higher effectiveness score after 2026-11-16 can come from GRID proof now being counted, not from a change in the control.
- Review residual risk changes at the next risk committee as normal.

**Why.**
- A bulk rescore would change every score on one day with no reviewer.
- Event-driven changes come with context.
- Explaining the change up front stops owners from treating an accounting change as a control improvement.

**Cost.** Scores stay mixed (old and new method) until each control is next touched.

**Change.**
- A bulk recompute script can be written if the committee wants one consistent baseline. It would have to be a reviewed, one-off run.

## Change log

- 2026-11-18: ledger written.
  - Main checkout patch classified against origin/master (script in the session scratchpad, read-only).
  - Archive branch `archive/main-checkout-edits-2026-11-16` created at 03261a33 (local only).
  - `git switch --discard-changes master` in the main checkout stopped: 8 untracked plan files share paths with master. 1 matches master; 7 are older drafts. All 8 copied to `C:\Users\isadmin\main-checkout-untracked-2026-11-18`, and the 7 drafts added to the archive branch (tip 63990e0a). Next step: `git checkout -f master`, which overwrites only those 8 paths; other untracked files stay.
  - Facts checked: backup jobs in `modules/grid/scheduler.py` (disabled), the old restore drill, the Sentinel audit script docstring, the import route, the rescoring triggers, and PR 12's body and age.
