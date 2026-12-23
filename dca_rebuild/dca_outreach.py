"""Private, current DCA nomination-to-final-vote contact matching."""
from sqlalchemy import text

NOMINATION_ONLY_SQL = """
WITH entries AS (
    SELECT n.submitter_hash, n.submitter_email
    FROM ledger_dca_nomination_entries n
    JOIN ledger_dca_editions e ON e.id=n.edition_id
    WHERE e.year=2026
), nominee_hashes AS (
    SELECT submitter_hash FROM entries
    UNION
    SELECT n.submitter_hash FROM ledger_dca_nomination_submissions n
    JOIN ledger_dca_editions e ON e.id=n.edition_id WHERE e.year=2026
), mailboxes AS (
    SELECT submitter_hash, lower(trim(email_address)) AS email
    FROM ledger_dca_nomination_contacts WHERE email_address IS NOT NULL
    UNION
    SELECT submitter_hash, lower(trim(submitter_email)) AS email
    FROM entries WHERE submitter_email IS NOT NULL
), nominated AS (
    SELECT DISTINCT m.email
    FROM nominee_hashes n JOIN mailboxes m ON m.submitter_hash=n.submitter_hash
    WHERE m.email <> '' AND NOT EXISTS (
        SELECT 1 FROM dca_final_ballot_2026 b WHERE b.voter=n.submitter_hash
    )
), voted AS (
    SELECT DISTINCT m.email
    FROM dca_final_ballot_2026 b JOIN mailboxes m ON m.submitter_hash=b.voter
)
SELECT email FROM nominated WHERE NOT EXISTS (
    SELECT 1 FROM voted WHERE voted.email=nominated.email
)
"""

def nomination_only_emails(db):
    """Use actual 2026 submissions, not verification alone; exclude any recorded ballot."""
    return set(db.execute(text(NOMINATION_ONLY_SQL)).scalars())
