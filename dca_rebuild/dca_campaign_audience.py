"""Private contact lists derived from recorded DCA 2026 participation."""
from sqlalchemy import text

DCA_AUDIENCES = ("dca_2026", "dca_2026_nominators", "dca_2026_voters")

# Verification alone is never participation. Hash-only records without a
# recorded mailbox cannot be contacted.
PARTICIPANTS_SQL = """
WITH entries AS (
  SELECT n.submitter_hash, n.submitter_email
  FROM ledger_dca_nomination_entries n
  JOIN ledger_dca_editions e ON e.id=n.edition_id WHERE e.year=2026
), nominators AS (
  SELECT submitter_hash FROM entries
  UNION
  SELECT n.submitter_hash FROM ledger_dca_nomination_submissions n
  JOIN ledger_dca_editions e ON e.id=n.edition_id WHERE e.year=2026
), mailboxes AS (
  SELECT submitter_hash, email_address AS email FROM ledger_dca_nomination_contacts
  UNION
  SELECT submitter_hash, submitter_email AS email FROM entries
), participants AS (
  SELECT m.email, 'nominator' AS role FROM nominators n
  JOIN mailboxes m ON m.submitter_hash=n.submitter_hash
  UNION
  SELECT m.email, 'voter' AS role FROM dca_final_ballot_2026 b
  JOIN mailboxes m ON m.submitter_hash=b.voter
  UNION
  SELECT email, 'category' AS role FROM dca_category_round_submissions
  WHERE award_year='2026' AND status='submitted'
  UNION
  SELECT s.email_address, 'category' AS role FROM ledger_dca_category_suggestion_submissions s
  JOIN ledger_dca_editions e ON e.id=s.edition_id WHERE e.year=2026
)
SELECT DISTINCT lower(trim(email)) AS email FROM participants
WHERE email IS NOT NULL AND trim(email) <> ''
AND (:role='all' OR role=:role)
"""


def dca_participant_emails(db, audience="dca_2026"):
    """Return recorded mailboxes for the requested participation type."""
    role = {"dca_2026": "all", "dca_2026_nominators": "nominator",
            "dca_2026_voters": "voter"}[audience]
    return set(db.execute(text(PARTICIPANTS_SQL), {"role": role}).scalars())
