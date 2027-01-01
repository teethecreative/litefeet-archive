# DCA 2026 closure and release

Regular voting stops at **January 1, 2027 00:00 America/New_York** (05:00 UTC).
Use the final-voting admin workspace and the public results status page to
review the election. Results are not published automatically.

## Before production deployment
- Confirm a recent restorable Render Postgres backup or point-in-time recovery.
- Review the changes and CI; merge to main only with owner deployment approval.
- Main is configured for automatic Render deployment. A merge is a deployment.
- The additional tables are created at app startup. No legacy vote, nomination,
  or historical archive table is dropped or rewritten.

## After regular voting
- First request to the ballot, home or results/admin page checks runoff rules.
  Best Event of the Year and Best Out of NY Dancer include all eligible
  finalists (four in each category). In other categories, a sole first-place
  write-in runs against the runner-up, including any tied runners-up.
  First-place ties continue to trigger a runoff. If an earlier runoff has a
  different finalist list, a fresh 72-hour round opens and prior ballots remain
  in the audit record. Repeated ties open another
  round. No winner is released while an open runoff, unresolved tie, or pause
  remains. Activation is request-driven, not a separately scheduled job.
- Review category totals, disqualifications, merges, and audit history. Private
  vote totals are not published. A category with no valid votes for a sole
  remaining candidate receives no award; the existing tie behavior still applies
  if multiple candidates have equal totals, including zero.
- Only check the explicit release confirmation after reviewing the winners.
  Released winner records are immutable; profiles consume only those records.
- Verify the public results, archived 2023 link, and profile award links.
- Certificates are digital by default. An approved owner can submit imagery
  or request a printed certificate; an administrator can record verified offline
  requests and upload imagery. Images are sanitized and previewed privately
  before approval. Owners of non-profile awards should contact the Vault.
- Review winner notification drafts and verify recipients individually before
  sending; the application does not automatically send email. A printed request
  does not promise mailing, payment, or completion.

The 2027 cycle is described as planned for September–December; exact dates
and the next season's implementation require a separate confirmation.
