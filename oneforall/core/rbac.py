"""
One For All — Unified Role-Based Access Control.

Capability-based permission system.  Users hold roles; roles grant
capabilities.  Route guards check capabilities, never role strings directly.
"""
from __future__ import annotations
import re
from typing import Iterable

# ── Platform Role Keys ───────────────────────────────────────────────────────
SUPER_ADMIN       = "super_admin"
COMPLIANCE_MGR    = "compliance_manager"
POLICY_AUTHOR     = "policy_author"
POLICY_APPROVER   = "policy_approver"
CONTROL_OWNER     = "control_owner"
RISK_OWNER        = "risk_owner"
AUDIT_LEAD        = "audit_lead"
AUDITOR           = "auditor"
BCM_MANAGER       = "bcm_manager"
INCIDENT_COMMANDER = "incident_commander"
BCM_RESPONDER     = "bcm_responder"
DPO               = "dpo"
PRIVACY_ANALYST   = "privacy_analyst"
EMPLOYEE          = "employee"
EXTERNAL_AUDITOR  = "external_auditor"
GRC_OFFICER       = "grc_officer"  # CGRCO persona — cross-module governance oversight
ORG_ADMIN         = "org_admin"    # tenant-scoped user administrator

ALL_ROLES = [
    SUPER_ADMIN, COMPLIANCE_MGR, POLICY_AUTHOR, POLICY_APPROVER,
    CONTROL_OWNER, RISK_OWNER, AUDIT_LEAD, AUDITOR,
    BCM_MANAGER, INCIDENT_COMMANDER, BCM_RESPONDER,
    DPO, PRIVACY_ANALYST, EMPLOYEE, EXTERNAL_AUDITOR, GRC_OFFICER,
    ORG_ADMIN,
]

ROLE_LABELS = {
    SUPER_ADMIN:        "Super Administrator",
    COMPLIANCE_MGR:     "Compliance Manager",
    POLICY_AUTHOR:      "Policy Author",
    POLICY_APPROVER:    "Policy Approver",
    CONTROL_OWNER:      "Control Owner",
    RISK_OWNER:         "Risk Owner",
    AUDIT_LEAD:         "Audit Lead",
    AUDITOR:            "Auditor",
    BCM_MANAGER:        "BCM Manager",
    INCIDENT_COMMANDER: "Incident Commander",
    BCM_RESPONDER:      "BCM Responder",
    DPO:                "Data Protection Officer",
    PRIVACY_ANALYST:    "Privacy Analyst",
    EMPLOYEE:           "Employee",
    EXTERNAL_AUDITOR:   "External Auditor",
    GRC_OFFICER:        "Chief GRC Officer",
    ORG_ADMIN:          "Organization Administrator",
}

ROLE_DESCRIPTIONS = {
    SUPER_ADMIN:        "Full platform access across all modules. User management.",
    COMPLIANCE_MGR:     "Full ARIA access; read access to other modules.",
    POLICY_AUTHOR:      "Drafts and edits policies in ARIA.",
    POLICY_APPROVER:    "Reviews and approves policies in ARIA.",
    CONTROL_OWNER:      "Updates assigned controls in ARIA.",
    RISK_OWNER:         "Updates assigned risks in ARIA and BCM.",
    AUDIT_LEAD:         "Creates and manages audits in GRID.",
    AUDITOR:            "Works on audit controls and evidence in GRID.",
    BCM_MANAGER:        "Full BCM module access.",
    INCIDENT_COMMANDER: "Manages incident response in BCM.",
    BCM_RESPONDER:      "Updates incidents and executes plans in BCM.",
    DPO:                "Full Data Protection Sentinel access.",
    PRIVACY_ANALYST:    "Manages RoPA, DPIA, DSR in Sentinel.",
    EMPLOYEE:           "Read-only on approved content; can use AI assistants.",
    EXTERNAL_AUDITOR:   "Read-only access to controls, evidence, and audit logs.",
    GRC_OFFICER:        "Chief GRC Officer — cross-module oversight, org structure, "
                        "business unit assignment, executive reporting.",
    ORG_ADMIN:          "Manages users, roles, and password resets within their own "
                        "organisation only. Cannot access other tenants or "
                        "platform-wide settings (API keys, webhooks, security).",
}

# Module the role primarily belongs to (for UI grouping)
ROLE_MODULE = {
    SUPER_ADMIN:        "platform",
    COMPLIANCE_MGR:     "aria",
    POLICY_AUTHOR:      "aria",
    POLICY_APPROVER:    "aria",
    CONTROL_OWNER:      "aria",
    RISK_OWNER:         "platform",
    AUDIT_LEAD:         "grid",
    AUDITOR:            "grid",
    BCM_MANAGER:        "bcm",
    INCIDENT_COMMANDER: "bcm",
    BCM_RESPONDER:      "bcm",
    DPO:                "sentinel",
    PRIVACY_ANALYST:    "sentinel",
    EMPLOYEE:           "platform",
    EXTERNAL_AUDITOR:   "platform",
    GRC_OFFICER:        "platform",
    ORG_ADMIN:          "platform",
}

# Visual tone for role badges in admin UI
ROLE_CHIP_TONE = {
    SUPER_ADMIN:        "bad",       # red — powerful, rare
    COMPLIANCE_MGR:     "info",      # blue
    POLICY_AUTHOR:      "good",      # green
    POLICY_APPROVER:    "purple",
    CONTROL_OWNER:      "warn",      # amber
    RISK_OWNER:         "warn",
    AUDIT_LEAD:         "info",
    AUDITOR:            "info",
    BCM_MANAGER:        "warn",
    INCIDENT_COMMANDER: "bad",
    BCM_RESPONDER:      "good",
    DPO:                "purple",
    PRIVACY_ANALYST:    "info",
    EMPLOYEE:           "neutral",
    EXTERNAL_AUDITOR:   "neutral",
    GRC_OFFICER:        "purple",
    ORG_ADMIN:          "warn",       # amber — elevated but not full-privilege
}

# ── Capabilities ─────────────────────────────────────────────────────────────
# Maps capability name → set of roles that hold it.

CAPABILITIES: dict[str, set[str]] = {
    # ── Platform ─────────────────────────────────────────────────
    "platform.manage_users":      {SUPER_ADMIN},
    "platform.workflow.author":   {SUPER_ADMIN, COMPLIANCE_MGR, GRC_OFFICER},
    "platform.report.signoff":   {SUPER_ADMIN, COMPLIANCE_MGR, GRC_OFFICER},
    "platform.report.retention.manage": {SUPER_ADMIN, ORG_ADMIN, COMPLIANCE_MGR, GRC_OFFICER},
    "platform.manage_org_users":  {SUPER_ADMIN, ORG_ADMIN},
    "platform.manage_settings":   {SUPER_ADMIN},
    "platform.view_audit_log":    {SUPER_ADMIN, COMPLIANCE_MGR, DPO, EXTERNAL_AUDITOR, GRC_OFFICER},
    "manage_frameworks":          {SUPER_ADMIN, COMPLIANCE_MGR, AUDIT_LEAD, GRC_OFFICER},

    # ── PLAN-36 P04: data-readiness and integrity centre ────────
    # view is broader (oversight roles); acknowledging/suppressing a real
    # finding is a more consequential action than seeing it, so it's
    # restricted to roles actually accountable for compliance outcomes.
    "platform.view_readiness":    {SUPER_ADMIN, ORG_ADMIN, COMPLIANCE_MGR, GRC_OFFICER, AUDIT_LEAD},
    "platform.manage_readiness":  {SUPER_ADMIN, COMPLIANCE_MGR, GRC_OFFICER},

    # ── Governance Graph (Tier 1 T1.1): shared org structure ────
    # `view` is broad — most roles need to see BUs/departments/processes to
    # scope their own work. `manage` is restricted to admin roles. `bu.assign`
    # is the specific right to move an entity between business units, which
    # matters for federation across SBUs.
    "governance.entities.view":   set(ALL_ROLES),
    "governance.entities.manage": {SUPER_ADMIN, GRC_OFFICER, COMPLIANCE_MGR, RISK_OWNER, ORG_ADMIN},
    "governance.bu.assign":       {SUPER_ADMIN, GRC_OFFICER, COMPLIANCE_MGR, ORG_ADMIN},

    # ── Module access ────────────────────────────────────────────
    # GRC_OFFICER gets cross-module read access for oversight.
    "module.aria.access":     {SUPER_ADMIN, COMPLIANCE_MGR, POLICY_AUTHOR, POLICY_APPROVER,
                               CONTROL_OWNER, RISK_OWNER, EMPLOYEE, EXTERNAL_AUDITOR,
                               AUDIT_LEAD, AUDITOR, DPO, GRC_OFFICER},
    "module.grid.access":     {SUPER_ADMIN, AUDIT_LEAD, AUDITOR, COMPLIANCE_MGR,
                               EXTERNAL_AUDITOR, DPO, GRC_OFFICER},
    "module.bcm.access":      {SUPER_ADMIN, BCM_MANAGER, INCIDENT_COMMANDER, BCM_RESPONDER,
                               RISK_OWNER, COMPLIANCE_MGR, EMPLOYEE, GRC_OFFICER},
    "module.sentinel.access": {SUPER_ADMIN, DPO, PRIVACY_ANALYST, COMPLIANCE_MGR, GRC_OFFICER},

    # ── ARIA capabilities ────────────────────────────────────────
    "aria.policy.create":       {SUPER_ADMIN, COMPLIANCE_MGR, POLICY_AUTHOR},
    "aria.policy.edit_own":     {SUPER_ADMIN, COMPLIANCE_MGR, POLICY_AUTHOR},
    "aria.policy.edit_any":     {SUPER_ADMIN, COMPLIANCE_MGR},
    "aria.policy.approve":      {SUPER_ADMIN, COMPLIANCE_MGR, POLICY_APPROVER},
    "aria.policy.delete":       {SUPER_ADMIN, COMPLIANCE_MGR},
    "aria.policy.generate_ai":  {SUPER_ADMIN, COMPLIANCE_MGR, POLICY_AUTHOR},
    "aria.control.update_own":  {SUPER_ADMIN, COMPLIANCE_MGR, CONTROL_OWNER},
    "aria.control.update_any":  {SUPER_ADMIN, COMPLIANCE_MGR},
    "aria.risk.add":            {SUPER_ADMIN, COMPLIANCE_MGR, RISK_OWNER},
    "aria.risk.update_own":     {SUPER_ADMIN, COMPLIANCE_MGR, RISK_OWNER},
    "aria.risk.update_any":     {SUPER_ADMIN, COMPLIANCE_MGR},
    "aria.documents.export":    {SUPER_ADMIN, COMPLIANCE_MGR, POLICY_AUTHOR, POLICY_APPROVER,
                                 EXTERNAL_AUDITOR},
    "aria.ask_ai":              set(ALL_ROLES),

    # ── GRID capabilities ────────────────────────────────────────
    "grid.audits.view":             {SUPER_ADMIN, AUDIT_LEAD, AUDITOR, COMPLIANCE_MGR,
                                     EXTERNAL_AUDITOR},
    "grid.audits.manage":           {SUPER_ADMIN, AUDIT_LEAD},
    "grid.audit.create":            {SUPER_ADMIN, AUDIT_LEAD},
    "grid.audit.edit":              {SUPER_ADMIN, AUDIT_LEAD},
    "grid.audit.delete":            {SUPER_ADMIN},
    "grid.control.assign":        {SUPER_ADMIN, AUDIT_LEAD},
    "grid.control.update_own":    {SUPER_ADMIN, AUDIT_LEAD, AUDITOR},
    # An outside auditor comments on the controls they review; it is the one GRID write they may make.
    "grid.control.comment":       {SUPER_ADMIN, AUDIT_LEAD, AUDITOR, EXTERNAL_AUDITOR},
    "grid.control.update_any":    {SUPER_ADMIN, AUDIT_LEAD},
    "grid.evidence.upload":       {SUPER_ADMIN, AUDIT_LEAD, AUDITOR},
    # Reviewing a file is the result of testing, so an internal auditor on the audit team may do it (never on a file
    # they uploaded themselves; the route checks the team and the uploader).
    "grid.evidence.approve":      {SUPER_ADMIN, AUDIT_LEAD, AUDITOR},
    "grid.evidence.delete":       {SUPER_ADMIN},
    "grid.ai.parse_checklist":    {SUPER_ADMIN, AUDIT_LEAD},
    "grid.ai.gap_analysis":       {SUPER_ADMIN, AUDIT_LEAD, AUDITOR},
    "grid.ai.report":             {SUPER_ADMIN, AUDIT_LEAD},
    "grid.reminder.manage":       {SUPER_ADMIN, AUDIT_LEAD, AUDITOR},
    "grid.nc.manage":             {SUPER_ADMIN, AUDIT_LEAD},
    # Findings (audit workflow plan, A3). Reading is wide; raising and verifying belong to the audit team (the route
    # checks the team for an auditor); deleting stays with grid.nc.manage. Management accepts or rejects a corrective
    # action plan. The person a finding is assigned to answers it through grid.finding.respond (A5).
    "grid.finding.view":          {SUPER_ADMIN, AUDIT_LEAD, AUDITOR, EXTERNAL_AUDITOR, COMPLIANCE_MGR},
    "grid.finding.raise":         {SUPER_ADMIN, AUDIT_LEAD, AUDITOR},
    "grid.finding.verify":        {SUPER_ADMIN, AUDIT_LEAD, AUDITOR},
    "grid.finding.mgmt_decide":   {SUPER_ADMIN, AUDIT_LEAD, COMPLIANCE_MGR},
    "grid.finding.respond":       set(ALL_ROLES) - {EXTERNAL_AUDITOR},
    # Discussing a finding (B2): whoever may read it, an external auditor included; the route checks the audit's unit
    # and team, and refuses once the audit is locked.
    "grid.finding.comment":       {SUPER_ADMIN, AUDIT_LEAD, AUDITOR, EXTERNAL_AUDITOR, COMPLIANCE_MGR},
    # The second signature on an audit (A4): a different person from the lead signer, on the audit team.
    "grid.audit.review_signoff":  {SUPER_ADMIN, AUDIT_LEAD, AUDITOR},
    # Saved audit reports: reading and downloading. Generating and deleting stay with grid.ai.report. An external
    # auditor reads only the reports of audits they are on the team of, once the lead has signed (the route checks).
    "grid.report.view":           {SUPER_ADMIN, AUDIT_LEAD, AUDITOR, EXTERNAL_AUDITOR},
    "grid.vendor.manage":         {SUPER_ADMIN, AUDIT_LEAD},
    "grid.share.manage":          {SUPER_ADMIN, AUDIT_LEAD},
    "grid.cross_mapping.manage":  {SUPER_ADMIN, AUDIT_LEAD, AUDITOR},
    # Respondent assignments (plan 24, CISO 03). The audit lead hands controls to a named person and reviews the answers
    # (accepting an answer accepts its proof, so the reviewer also needs evidence.link.review, which the audit lead has).
    # Answering opens nothing by itself: only the assignments that name the person.
    "grid.assignment.manage":     {SUPER_ADMIN, AUDIT_LEAD},
    "grid.assignment.review":     {SUPER_ADMIN, AUDIT_LEAD},
    "grid.assignment.respond":    set(ALL_ROLES) - {EXTERNAL_AUDITOR},

    # Needs attention (plan 24, CISO 01): fixed checks over the records a person may already open in each module.
    # Viewing adds no access; reviewing records a false positive or an accepted exception, never changes the record.
    "assurance.attention.view":   {SUPER_ADMIN, COMPLIANCE_MGR, GRC_OFFICER, AUDIT_LEAD, BCM_MANAGER, RISK_OWNER, DPO},
    "assurance.attention.review": {SUPER_ADMIN, COMPLIANCE_MGR, GRC_OFFICER, AUDIT_LEAD},

    # ── BCM capabilities ─────────────────────────────────────────
    "bcm.bia.manage":             {SUPER_ADMIN, BCM_MANAGER},
    "bcm.risk.manage":            {SUPER_ADMIN, BCM_MANAGER, RISK_OWNER},
    "bcm.plan.create":            {SUPER_ADMIN, BCM_MANAGER},
    "bcm.plan.edit":              {SUPER_ADMIN, BCM_MANAGER},
    "bcm.plan.approve":           {SUPER_ADMIN, BCM_MANAGER},
    "bcm.plan.manage":            {SUPER_ADMIN, BCM_MANAGER},
    "bcm.incident.declare":       {SUPER_ADMIN, BCM_MANAGER, INCIDENT_COMMANDER},
    "bcm.incident.manage":        {SUPER_ADMIN, BCM_MANAGER, INCIDENT_COMMANDER},
    "bcm.incident.update":        {SUPER_ADMIN, BCM_MANAGER, INCIDENT_COMMANDER, BCM_RESPONDER},
    "bcm.exercise.manage":        {SUPER_ADMIN, BCM_MANAGER},
    "bcm.vendor.manage":          {SUPER_ADMIN, BCM_MANAGER},
    "bcm.report.generate":        {SUPER_ADMIN, BCM_MANAGER},
    "bcm.compliance.manage":      {SUPER_ADMIN, BCM_MANAGER, COMPLIANCE_MGR},
    "bcm.training.manage":        {SUPER_ADMIN, BCM_MANAGER},
    "bcm.document.manage":        {SUPER_ADMIN, BCM_MANAGER},
    "bcm.dependency.manage":      {SUPER_ADMIN, BCM_MANAGER},
    "bcm.ai.use":                 {SUPER_ADMIN, BCM_MANAGER, INCIDENT_COMMANDER, BCM_RESPONDER},
    "bcm.ai.chat":                {SUPER_ADMIN, BCM_MANAGER, INCIDENT_COMMANDER, BCM_RESPONDER},

    # ── Evidence Vault capabilities ─────────────────────────────
    "evidence.delete":            {SUPER_ADMIN, COMPLIANCE_MGR},
    # Changing what a Vault file is linked to through Related Items (plan 25): everyone who files evidence, which is
    # everyone but an outside auditor, who only reads.
    "evidence.item.change":       set(ALL_ROLES) - {EXTERNAL_AUDITOR},
    "evidence.file.org_wide":     {SUPER_ADMIN, COMPLIANCE_MGR, GRC_OFFICER},
    "evidence.company.manage":   {SUPER_ADMIN, COMPLIANCE_MGR, GRC_OFFICER},
    "evidence.company.review":   {SUPER_ADMIN, COMPLIANCE_MGR, GRC_OFFICER},
    # Group roles never grant access by themselves. Each viewer also needs an
    # exact, unexpired relationship grant and a source-approved publication.
    "group.relationship.manage": {SUPER_ADMIN},
    "group.relationship.ack":    {ORG_ADMIN, GRC_OFFICER},
    "group.terms.privacy":       {DPO},
    "group.terms.legal":         {DPO, COMPLIANCE_MGR},  # legal review sits with the DPO (owner, 2026-10-28)
    "group.grant.manage":        {ORG_ADMIN, GRC_OFFICER},
    "group.rights.review":       {DPO, COMPLIANCE_MGR},
    "group.document.publish":    {GRC_OFFICER, COMPLIANCE_MGR},
    "group.document.view":       {GRC_OFFICER, COMPLIANCE_MGR, AUDIT_LEAD, DPO},
    "group.document.download":   {GRC_OFFICER, COMPLIANCE_MGR, AUDIT_LEAD, DPO},
    # Exact figures of the subsidiaries a named, unexpired figure.view grant covers (plan 21). The role never grants
    # access by itself, and the modules a role sees are limited in modules/governance/group_figures.py.
    "group.figure.view_exact":   {GRC_OFFICER, COMPLIANCE_MGR, AUDIT_LEAD, DPO},
    # A published figure is corrected by its own organization: one person proposes, a different one approves.
    # The banded group score a subsidiary may see: a band and a trend only (modules/governance/group_band.py).
    # The register of individual breaches, requests and assessments a subsidiary approved for its group (group_issues.py).
    # A pack freezes what its author can see; a different person signs it off; readers still see only what their own
    # grants and role allow (modules/governance/group_packs.py).
    "group.pack.create":         {GRC_OFFICER, COMPLIANCE_MGR},
    "group.pack.approve":        {COMPLIANCE_MGR, AUDIT_LEAD, DPO},
    "group.pack.view":           {GRC_OFFICER, COMPLIANCE_MGR, AUDIT_LEAD, DPO},
    "group.issue.view":          {GRC_OFFICER, COMPLIANCE_MGR, DPO},
    "group.figure.view_band":    {GRC_OFFICER, COMPLIANCE_MGR, AUDIT_LEAD, DPO},
    # The auditor room (plan 22, C9): staff propose and answer, a different person approves, the named auditor enters.
    "group.room.manage":         {GRC_OFFICER, COMPLIANCE_MGR},
    "group.room.approve":        {COMPLIANCE_MGR, AUDIT_LEAD, DPO},
    "group.room.enter":          {EXTERNAL_AUDITOR},
    "group.figure.restate":      {GRC_OFFICER, COMPLIANCE_MGR},
    "group.figure.restate_review": {COMPLIANCE_MGR, AUDIT_LEAD, DPO},
    "group.request.create":      {GRC_OFFICER, COMPLIANCE_MGR, AUDIT_LEAD, DPO},
    # Accepting or returning released proof is a compliance judgement, not user administration.
    "group.request.manage":      {GRC_OFFICER, COMPLIANCE_MGR, DPO},
    "group.request.review":      {COMPLIANCE_MGR, AUDIT_LEAD, DPO},
    "group.request.fulfill":     {GRC_OFFICER, COMPLIANCE_MGR},
    "group.case.manage":         {GRC_OFFICER, COMPLIANCE_MGR, DPO},
    "group.case.review":         {COMPLIANCE_MGR, AUDIT_LEAD, DPO},
    "group.policy.propose":      {GRC_OFFICER, COMPLIANCE_MGR},
    "group.policy.review":       {COMPLIANCE_MGR, DPO},
    # Saying that a version of an item supports a claim. The person who attached the file never reviews it, and the
    # reviewer must also be able to open the claim.
    "evidence.link.review":       {SUPER_ADMIN, COMPLIANCE_MGR, GRC_OFFICER, AUDIT_LEAD, DPO, BCM_MANAGER, RISK_OWNER},
    # Deciding that a record connected to a changed one needs a second look, or does not (a connected record's own owner
    # may decide without this).
    "governance.change.review":   {SUPER_ADMIN, COMPLIANCE_MGR, GRC_OFFICER, AUDIT_LEAD, DPO, BCM_MANAGER, RISK_OWNER, ORG_ADMIN},

    # ── PLAN-36 P05: evidence collection campaigns ───────────────
    # Submitting/starting-review on one's own assigned/reviewer-of request
    # is an object-level check (are you this request's assignee/reviewer),
    # not a role capability -- matching aria.policy's own
    # _draft_can_edit_document pattern. These two gate the management
    # actions: creating/closing campaigns and requests, and deciding
    # (accept/return) a submission.
    "evidence.campaign.manage":   {SUPER_ADMIN, COMPLIANCE_MGR, GRC_OFFICER},
    "evidence.request.review":    {SUPER_ADMIN, COMPLIANCE_MGR, GRC_OFFICER, AUDIT_LEAD},

    # ── Sentinel capabilities ────────────────────────────────────
    "sentinel.ropa.manage":           {SUPER_ADMIN, DPO, PRIVACY_ANALYST},
    "sentinel.dpia.manage":           {SUPER_ADMIN, DPO, PRIVACY_ANALYST},
    "sentinel.breach.manage":         {SUPER_ADMIN, DPO},
    "sentinel.jurisdiction.draft":    {SUPER_ADMIN, DPO, PRIVACY_ANALYST},
    "sentinel.jurisdiction.approve":  {DPO},
    "sentinel.dsr.manage":            {SUPER_ADMIN, DPO, PRIVACY_ANALYST},
    "sentinel.consent.manage":        {SUPER_ADMIN, DPO, PRIVACY_ANALYST},
    "sentinel.vendor.manage":         {SUPER_ADMIN, DPO},
    "sentinel.privacy_notice.manage": {SUPER_ADMIN, DPO, PRIVACY_ANALYST},
    "sentinel.controller.manage":     {SUPER_ADMIN, DPO},
    "sentinel.transfer.manage":       {SUPER_ADMIN, DPO, PRIVACY_ANALYST},
    "sentinel.retention.manage":      {SUPER_ADMIN, DPO, PRIVACY_ANALYST},
    "sentinel.ai.assess":             {SUPER_ADMIN, DPO, PRIVACY_ANALYST},

    # ── ERM capabilities ──────────────────────────────────────────────
    "module.erm.access":         {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR, AUDIT_LEAD, BCM_MANAGER, DPO, GRC_OFFICER},
    "erm.risk.manage":           {SUPER_ADMIN, RISK_OWNER},
    "erm.acceptance.propose":    {SUPER_ADMIN, RISK_OWNER},
    "erm.acceptance.decide":     {SUPER_ADMIN, COMPLIANCE_MGR, GRC_OFFICER},
    "erm.risk.view":             {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR, AUDIT_LEAD, BCM_MANAGER, DPO, GRC_OFFICER},
    "erm.appetite.manage":       {SUPER_ADMIN, RISK_OWNER},
    "erm.library.manage":        {SUPER_ADMIN, RISK_OWNER},
    "erm.obligations.manage":    {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR, DPO},
    "erm.assessment.manage":     {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR},
    "erm.ai.use":                {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR},
    "erm.report.generate":       {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR},
    "erm.kri.manage":            {SUPER_ADMIN, RISK_OWNER},
    "erm.statements.manage":     {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR},
    "erm.framework.manage":      {SUPER_ADMIN, RISK_OWNER},
    # PLAN-36 P07: scenario analysis and board-pack snapshots
    "erm.scenario.manage":       {SUPER_ADMIN, RISK_OWNER},
    "erm.scenario.view":         {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR, AUDIT_LEAD, BCM_MANAGER, DPO, GRC_OFFICER},
    "erm.boardpack.generate":    {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR},
    "erm.boardpack.publish":     {SUPER_ADMIN, RISK_OWNER},
    "erm.boardpack.view":        {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR, AUDIT_LEAD, BCM_MANAGER, DPO, GRC_OFFICER},

    # ── ORM capabilities ──────────────────────────────────────────────
    "module.orm.access":         {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR, BCM_MANAGER, AUDIT_LEAD},
    "orm.event.log":             {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR, BCM_MANAGER, INCIDENT_COMMANDER, EMPLOYEE},
    "orm.event.manage":          {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR},
    "orm.kri.manage":            {SUPER_ADMIN, RISK_OWNER},
    "orm.report.generate":       {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR},
    "orm.ai.use":                {SUPER_ADMIN, RISK_OWNER, COMPLIANCE_MGR},

    # ── AI Governance (plans/ai-governance, ledger 05) ────────────────
    # AI Governance is for specialist roles (owner decision, 2026-10-20): nothing in it opens for a general employee or
    # an outside auditor. Only a narrow set reviews, links and decides. Review is the five governance.entities.manage
    # roles plus the DPO. Decide excludes the org admin: a decision is a compliance judgement, not a tenant
    # administration task. Existing specialist authors keep access to their own historical requests through
    # ai_use.submit. New requests and edits use a separate specialist gate.
    "ai_use.submit":             set(ALL_ROLES) - {EXTERNAL_AUDITOR, EMPLOYEE},
    "ai_use.intake_create":      {SUPER_ADMIN, GRC_OFFICER, COMPLIANCE_MGR, RISK_OWNER, ORG_ADMIN, DPO},
    "ai_use.view":               {SUPER_ADMIN, GRC_OFFICER, COMPLIANCE_MGR, RISK_OWNER, ORG_ADMIN, DPO, PRIVACY_ANALYST},
    "ai_use.review":             {SUPER_ADMIN, GRC_OFFICER, COMPLIANCE_MGR, RISK_OWNER, ORG_ADMIN, DPO},
    "ai_use.link":               {SUPER_ADMIN, GRC_OFFICER, COMPLIANCE_MGR, RISK_OWNER, ORG_ADMIN, DPO},
    "ai_use.decide":             {SUPER_ADMIN, GRC_OFFICER, COMPLIANCE_MGR, RISK_OWNER, DPO},
    # Review packs (plans/ai-governance/09). Issuing and revoking sit with the people who decide uses. Receiving also covers
    # the audit roles, who need no other AI governance access to read a pack addressed to them.
    "ai_pack.manage":            {SUPER_ADMIN, GRC_OFFICER, COMPLIANCE_MGR, RISK_OWNER, DPO},
    "ai_pack.receive":           {SUPER_ADMIN, GRC_OFFICER, COMPLIANCE_MGR, RISK_OWNER, DPO, AUDIT_LEAD, AUDITOR, EXTERNAL_AUDITOR},
    # The platform's own AI features: platform operators only.
    "ai_governance.platform.manage": {SUPER_ADMIN},
    "ai_governance.policy.manage": {SUPER_ADMIN, ORG_ADMIN},
    # The AI impact assessment, moved from Sentinel into AI Governance (plans/ai-governance/06). View and manage are the
    # union of the privacy team (module.sentinel.access, sentinel.dpia.manage) and the people who review AI uses
    # (ai_use.review). Configure changes how every assessment is scored, so it stays with the privacy team plus the
    # organization admin.
    "ai_assessment.view":        {SUPER_ADMIN, DPO, PRIVACY_ANALYST, COMPLIANCE_MGR, GRC_OFFICER, RISK_OWNER, ORG_ADMIN},
    "ai_assessment.manage":      {SUPER_ADMIN, DPO, PRIVACY_ANALYST, COMPLIANCE_MGR, GRC_OFFICER, RISK_OWNER, ORG_ADMIN},
    "ai_assessment.configure":   {SUPER_ADMIN, DPO, PRIVACY_ANALYST, ORG_ADMIN},
}


# ── Helpers ───────────────────────────────────────────────────────────────────

def _role_set(user: dict | None) -> set[str]:
    """Extract role keys from a user dict."""
    if not user:
        return set()
    roles = user.get("roles") or []
    return set(roles)


def has_role(user: dict | None, *role_keys: str) -> bool:
    """True if user holds any of the given roles."""
    return bool(_role_set(user) & set(role_keys))


def has_capability(user: dict | None, capability: str) -> bool:
    """True if any of the user's roles grants this capability."""
    allowed = CAPABILITIES.get(capability)
    if allowed is None:
        return False  # Unknown capability — deny
    return bool(_role_set(user) & allowed)


# Roles that read and comment but never file or change a record (owner, 2026-11-09: "an external auditor should only be
# able to put comments and not file anything"). Someone who also holds another role writes as that role allows.
READ_ONLY_ROLES = frozenset({EXTERNAL_AUDITOR})

# Roles held alone (owner decision D1, 2026-12-01): an outside auditor never also holds a staff role, so read-only stays
# certain. Granting one of these to someone else, or anything else to a holder, is refused; Employee, which every new
# account starts with, is swapped out instead.
EXCLUSIVE_ROLES = frozenset({EXTERNAL_AUDITOR})


def role_combination_error(roles: Iterable[str]) -> str | None:
    """Why this set of roles may not be held together, or None when it may."""
    held = set(roles)
    for role in EXCLUSIVE_ROLES & held:
        if held - {role}:
            return f"{ROLE_LABELS[role]} cannot be combined with any other role."
    return None

# What a read-only person may still send: their own sign-in and settings, reading through a form, and comments.
# (method, path pattern); the pattern must match the whole path.
_READ_ONLY_WRITES = tuple((method, re.compile(pattern)) for method, pattern in (
    ("POST", r"/logout"), ("POST", r"/change-password"), ("POST", r"/mfa/(enable|disable)"),
    ("PUT", r"/api/my-email-preferences"), ("PUT", r"/api/my-dashboard/preferences"),
    ("PUT", r"/api/command-centre/layout"),
    ("POST", r"/api/notifications/(\d+/read|read-all)"), ("DELETE", r"/api/notifications/\d+"),
    # reading: the platform guide, Ask ARIA and its rating, and the Vault's question search
    ("POST", r"/api/trainer/ask"), ("POST", r"/aria/api/ask"), ("POST", r"/aria/api/ask/feedback"),
    ("POST", r"/evidence/api/find"),
    # comments: questions in an auditor room, comments on an audit control or on a finding
    ("POST", r"/governance/api/group/rooms/\d+/messages"), ("POST", r"/grid/api/controls/\d+/comments"),
    ("POST", r"/grid/api/ncs/\d+/comments"),
))


def is_read_only(user: dict | None) -> bool:
    """True for a person whose every role is read-only."""
    roles = _role_set(user)
    return bool(roles) and roles <= READ_ONLY_ROLES and not (user or {}).get("is_super_admin")


def read_only_may_send(method: str, path: str) -> bool:
    """True when a read-only person may send this request: a read, or one of the few writes listed above."""
    method = method.upper()
    if method in ("GET", "HEAD", "OPTIONS"):
        return True
    return any(method == m and pattern.fullmatch(path) for m, pattern in _READ_ONLY_WRITES)


def any_capability(user: dict | None, caps: Iterable[str]) -> bool:
    return any(has_capability(user, c) for c in caps)


def user_modules(user: dict | None) -> list[str]:
    """Return list of module keys the user can access.

    Combines the role-based capability check with the org's licensed modules:
    a user only sees a module if their role grants access AND their tenant has
    a licence for it. Super admins bypass the licence check.
    """
    role_grants = []
    for mod in ("aria", "grid", "bcm", "sentinel", "erm", "orm"):
        if has_capability(user, f"module.{mod}.access"):
            role_grants.append(mod)
    if not user or user.get("is_super_admin"):
        return role_grants
    licensed = user.get("licensed_modules")
    if licensed is None:
        return role_grants
    licensed_set = set(licensed)
    return [m for m in role_grants if m in licensed_set]


def user_capabilities(user: dict | None) -> set[str]:
    """Return all capabilities the user holds."""
    roles = _role_set(user)
    caps = set()
    for cap, allowed_roles in CAPABILITIES.items():
        if roles & allowed_roles:
            caps.add(cap)
    return caps
