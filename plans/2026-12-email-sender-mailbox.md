# Email Settings keeps a sender's name and address (2026-12-19)

**Problem.** During the ZeptoMail setup the owner typed `ThemisIQ <admin@themisiq.net>` as the From address in Email
Settings; after Save it read `ThemisIQ`, and the test email failed with "No sender address is configured". Every JSON
request passes through two cleaners that delete anything in angle brackets (`SanitizeJsonMiddleware` in
`core/middleware.py` and `sanitize_dict` in `core/sanitize.py`, which the launcher routes call), so the address was
removed as if it were a tag. Workaround used on the day: `admin@themisiq.net (ThemisIQ)`.

**Decision (chat confirmation, not sign-off).** Both cleaners share one check, `core.sanitize.is_mailbox`: a value that
is, as a whole, one sender (`Name <local@domain>`) keeps its brackets. Everything else is stripped as before.
- Why: the fix stays in one place and covers every From field (Google, Microsoft, Graph, custom SMTP) and any other
  field where a person types a sender. The bracketed part allows only address characters, so it cannot carry an
  attribute, a handler or a script; the name may not contain brackets, quotes or control characters; extra text after
  the address, a second tag, or a quote in the name means the value is not a sender and is stripped.
- Cost: a field holding exactly `Name <a@b.example>` is stored with its brackets. Pages show stored text escaped or
  through `.value`; were one to insert it raw, the result is an unknown empty element, not script.
- How to change: remove `is_mailbox` from `strip_tags` and `_strip_tags_deep`, or narrow it to named fields.

**Checks (local).** `tests/test_email_sender_mailbox.py` (12, kept and stripped cases for both cleaners and the From
header); `tests/ui/test_email_sender_mailbox_ui.py` (real save and reload in the browser; fails on master with
`ThemisIQ`, passes with the fix); the input-cleaning, email and security files: 267 passed.
