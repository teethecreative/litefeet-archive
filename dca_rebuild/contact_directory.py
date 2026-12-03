"""Shared contact directory for admin communications and campaign selection."""
import json
import os
from collections import defaultdict
from sqlalchemy import text

HISTORICAL_SOURCE = "Historical Vault & DCA Community"
IDENTITY_FIELDS = ("first_name", "last_name", "dance_name", "location", "team")
SOURCE_SQL = """SELECT email, 'Registered account' AS source, 0 AS verified, 0 AS subscribed, 0 AS suppressed FROM archive_users
            UNION ALL SELECT email_address, 'Verification', CASE WHEN used_at IS NOT NULL THEN 1 ELSE 0 END, 0, 0 FROM vault_email_verification_codes
            UNION ALL SELECT email_address, 'Nomination contact', 0, 0, 0 FROM ledger_dca_nomination_contacts
            UNION ALL SELECT submitter_email, 'Nomination entry', 0, 0, 0 FROM ledger_dca_nomination_entries
            UNION ALL SELECT email, 'DCA round submission', 0, 0, 0 FROM dca_category_round_submissions
            UNION ALL SELECT email, 'Newsletter', 0, CASE WHEN is_active IS TRUE AND unsubscribed_at IS NULL THEN 1 ELSE 0 END, CASE WHEN is_active IS NOT TRUE OR unsubscribed_at IS NOT NULL THEN 1 ELSE 0 END FROM ledger_newsletter_subscribers

            UNION ALL SELECT contact_email, 'Archive contribution', 0, 0, 0 FROM vault_archive_contributions
            UNION ALL SELECT contact_email, 'Website feedback', 0, 0, 0 FROM vault_development_feedback
            UNION ALL SELECT contact_email, 'Event submission', 0, 0, 0 FROM vault_gathering_submissions
            UNION ALL SELECT submitter_email, 'LFA archive', 0, 0, 0 FROM ledger_lfa_archive_submissions
            UNION ALL SELECT submitter_email, 'LFA archive', 0, 0, 0 FROM lfa_archive_submissions
            UNION ALL SELECT email, 'Beta feedback', 0, 0, 0 FROM ledger_beta_feedback
            UNION ALL SELECT email, 'World record interest', 0, 0, 0 FROM vault_world_record_interests
            UNION ALL SELECT email_address, 'DCA category suggestion', 0, 0, 0 FROM ledger_dca_category_suggestion_submissions
            UNION ALL SELECT contact_email, 'Lock In request', 0, 0, 0 FROM vault_lock_in_card_requests
            UNION ALL SELECT email, 'Host account', 0, 0, 0 FROM vault_host_accounts
            UNION ALL SELECT v.email_address, 'Profile claim', 0, 0, 0 FROM vault_profile_claims c JOIN vault_email_verification_codes v ON v.email_hash=c.claimant_hash AND v.used_at IS NOT NULL
"""
IDENTITY_SQL = """SELECT lower(trim(v.email_address)) AS email, i.first_name, i.last_name, NULL AS dance_name, NULL AS location, NULL AS team
          FROM vault_profile_claim_identities i JOIN vault_profile_claims c ON c.id=i.claim_id
          JOIN vault_email_verification_codes v ON v.email_hash=c.claimant_hash AND v.used_at IS NOT NULL
          UNION ALL SELECT lower(trim(u.email)), NULL, NULL, p.dance_name, p.borough_scene, p.team_affiliation
          FROM archive_users u JOIN dancer_profiles p ON p.claimed_by_user_id=u.id OR p.user_id=u.id
          UNION ALL SELECT lower(trim(email)), NULL, NULL, dance_name, borough, team FROM vault_world_record_interests
"""

def configured_addresses(name):
    return json.loads(os.environ.get(name, "[]"))

def load_contacts(db, *, identities=False):
    """Normalize and deduplicate contacts without database-specific aggregation."""
    contacts = {}
    def add(email, source, verified=0, subscribed=0, suppressed=0):
        if not isinstance(email, str) or not email.strip():
            return
        email = email.strip().lower()
        row = contacts.setdefault(email, dict(email=email, sources=set(), verified=0, subscribed=0, suppressed=0))
        row["sources"].add(source)
        for key, value in (("verified", verified), ("subscribed", subscribed), ("suppressed", suppressed)):
            row[key] = max(row[key], int(bool(value)))
    for row in db.execute(text(SOURCE_SQL)):
        add(*row)
    for email in configured_addresses("VAULT_HISTORICAL_CONTACTS_JSON"):
        add(email, HISTORICAL_SOURCE)
    for email in configured_addresses("VAULT_BOUNCED_CONTACTS_JSON"):
        add(email, "Delivery failure", suppressed=1)
    details = defaultdict(lambda: defaultdict(set))
    if identities:
        for email, *values in db.execute(text(IDENTITY_SQL)):
            for field, value in zip(IDENTITY_FIELDS, values):
                if isinstance(value, str) and value.strip():
                    details[email][field].add(value.strip())
    for row in contacts.values():
        row["sources"] = ", ".join(sorted(row["sources"]))
        for field in IDENTITY_FIELDS:
            row[field] = " / ".join(sorted(details[row["email"]][field]))
    return sorted(contacts.values(), key=lambda row: row["email"])
