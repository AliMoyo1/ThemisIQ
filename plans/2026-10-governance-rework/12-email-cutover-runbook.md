# 12. Email provider cutover runbook (plan 06, phase E4)

**Status:** Written 2026-10-15; updated 2026-12-14. The owner now reports that `admin@themisiq.net` is available. This
supersedes the earlier "no managed sender identity" assumption; the provider, send-as rights, DNS authentication, service
credentials, monitored inbox and live delivery have not been verified. No cutover is evidenced by this document. See the
[holistic email build and assurance sequence](../2026-12-holistic-build-and-assurance-plan.md#phase-3a--email-identity-account-recovery-and-delivery).

**Current source gaps:** the login page links to `/forgot-password`, but there is no self-service reset route in the inspected
master; the demo endpoint can return success after its database insert fails. Complete and verify E1/E2 in the holistic plan
before claiming password recovery or reliable demo capture. The owner-reported mailbox does not close either code gap.

## Before the day

1. Confirm who hosts `admin@themisiq.net`, who monitors it, and whether its mailbox or service identity may send as the
   From address. Inventory current MX/SPF/DKIM/DMARC before changing DNS. Publish the chosen provider's SPF/DKIM and
   monitor DMARC alignment without clobbering other authorized senders. Keep app-scoped credentials in the root-owned
   service environment and recovery store (`SMTP_PASS`, `MS_CLIENT_SECRET` or `SENDGRID_API_KEY` as appropriate). Do not
   type secrets into the settings page or send them in chat.
2. Decide the From and Reply-To addresses and who reads replies and bounces (owner questions 1 and 2 in
   [09](09-email-inventory.md)). Set `SMTP_REPLY_TO` if replies are monitored.
3. Check `APP_URL=https://app.themisiq.net`, `ADMIN_EMAIL=admin@themisiq.net`, the authorized `SMTP_FROM` and the
   monitored `SMTP_REPLY_TO=admin@themisiq.net`. The settings-table `email_provider` overrides `EMAIL_PROVIDER` in the
   environment, so inspect the effective provider first. The current `SMTP_REPLY_TO` header is built on the SMTP path;
   if the chosen provider is Microsoft Graph or SendGrid, verify its Reply-To behavior before cutover.
4. Note the count of messages by provider for the last 30 days (Email Settings, Delivery queue). That is the baseline.

## Cutover

1. **Pause sending** (Email Settings, Delivery queue, Pause sending). Critical messages still go, so a deadline alert is not
   held. Everything else waits.
2. Wait until no message is in the state *sending* and the queue shows nothing you expect to leave under the old identity.
   A message already accepted by the old provider stays under it in the comparison.
3. Change the non-secret provider/sender settings and the private service environment as appropriate. Restart the service
   if you changed environment values. Recheck effective provider, credential source, sender and app origin without
   printing secrets. Critical messages can bypass a paused ordinary outbox; keep live reset/demo testing controlled.
4. Press **Send test email**. The page says whether the new provider accepted it, and asks you to say whether it arrived.
   Confirm receipt in an internal mailbox and at a different email domain. Look at the message headers: SPF, DKIM and
   DMARC should pass with the expected From domain alignment. Confirm Reply-To reaches the monitored inbox. Provider
   acceptance alone does not prove receipt.
5. **Resume sending.** Watch the comparison: the new provider's accepted count should rise and its failed count should stay
   at zero. A permanent failure shows in the attention list with its reason class and code.
6. After a few days with no unexplained failures, revoke the old credential (for the temporary Gmail account, the app
   password) and use **Clear stored secrets** if a copy was ever saved in the database.

## What not to do

- Do not change the From identity while a message for an outside recipient (an audit share, a review pack) is in flight.
  Those are sent at once and are not in the queue; do the cutover when none is being issued.
- Do not leave sending paused. A pause is a tool for the switch, not a setting. The page shows a notice while it is on.
- Do not delete queued messages to "clear" them. Use *Send again* on a message after the cause is fixed, or leave it:
  a message whose work is done is suppressed when it comes due.

## If it goes wrong

- Set the provider back and resume. Messages that failed under the new provider are in the attention list and can be sent
  again from there.
- A provider that accepts mail it then drops is not visible to the application: the comparison shows acceptance, not
  arrival. That is what the test message and the mailbox check are for.
