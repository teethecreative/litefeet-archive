"""Moderated ownership claims for modern public Vault profiles.

Email verification proves control of a mailbox, not ownership of a cultural
identity. An administrator must approve every claim. Approved owners receive
the same access used to moderate their public profile Wall.
"""
from datetime import datetime, timedelta
import secrets
import os
import requests

from flask import abort, flash, redirect, render_template, request, session, url_for
from sqlalchemy import Column, DateTime, Integer, String, Text, inspect, text, func

from dca_rebuild.models import Base, DCANominationContact
from dca_rebuild.profile_wall import (
    VaultProfileWallOwner, VaultProfileWallOwnerAudit,
    _mask_email, _profile_for_path,
)
from dca_rebuild.email_verification import verified_nominator_hash


class VaultProfileClaim(Base):
    __tablename__ = "vault_profile_claims"

    id = Column(Integer, primary_key=True)
    profile_href = Column(String(280), nullable=False, index=True)
    claimant_hash = Column(String(64), nullable=False, index=True)
    masked_email = Column(String(254), nullable=False)
    relationship = Column(String(32), nullable=False)
    explanation = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, default="pending", index=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    resolved_at = Column(DateTime, nullable=True)
    admin_note = Column(Text, nullable=True)


class VaultProfileClaimIdentity(Base):
    __tablename__ = "vault_profile_claim_identities"
    claim_id = Column(Integer, primary_key=True)
    first_name = Column(String(100), nullable=False)
    last_name = Column(String(100), nullable=False)


def install_profile_claims(app, session_factory):
    Base.metadata.create_all(bind=session_factory.kw["bind"],
                             tables=[VaultProfileClaim.__table__, VaultProfileClaimIdentity.__table__])

    def csrf():
        return session.setdefault("vault_profile_claim_csrf", secrets.token_urlsafe(32))

    def require_csrf():
        given = request.form.get("csrf_token", "")
        expected = session.get("vault_profile_claim_csrf", "")
        if not given or not expected or not secrets.compare_digest(given, expected):
            abort(400, "This form expired. Refresh the page and try again.")

    def current_owner(db, profile_href):
        return db.query(VaultProfileWallOwner).filter(
            VaultProfileWallOwner.profile_href == profile_href,
            VaultProfileWallOwner.revoked_at.is_(None),
        ).first()

    @app.context_processor
    def profile_claim_display():
        def status_for(profile):
            path = profile.get("href") if isinstance(profile, dict) else None
            if not path:
                return "unknown"
            who = verified_nominator_hash()
            with session_factory() as db:
                owner = current_owner(db, path)
                if owner:
                    return "owned_by_you" if who and owner.verified_email_hash == who else "claimed"
                if who and db.query(VaultProfileClaim.id).filter_by(
                    profile_href=path, claimant_hash=who,
                ).filter(VaultProfileClaim.status.in_(("pending", "deferred"))).first():
                    return "pending"
            return "unclaimed"
        return {"vault_profile_claim_status": status_for}

    @app.route("/profile-claims", methods=["GET", "POST"], endpoint="vault_profile_claim")
    def claim_profile():
        path = (request.form.get("profile_href") if request.method == "POST"
                else request.args.get("profile")) or ""
        profile = _profile_for_path(path, session_factory)
        if profile is None:
            from dca_rebuild.legacy_profile_routes import legacy_dancer_profile
            profile = legacy_dancer_profile(path, session_factory)
            if profile is None:
                abort(404)
            path = profile["href"]
            if request.method == "GET":
                return redirect(url_for("vault_profile_claim", profile=path), code=302)
        who = verified_nominator_hash()
        csrf_token = csrf()

        if request.method == "POST":
            require_csrf()
            if not who:
                flash("Verify your email first, then return here to submit your claim.", "claim")
                return redirect(url_for("vault_profile_claim", profile=path), code=303)
            relationship = (request.form.get("relationship") or "").strip()
            allowed = ("representative", "other") if profile["is_team"] else ("self", "other")
            if relationship not in allowed:
                abort(400, "Select a valid relationship to this profile.")
            explanation = " ".join((request.form.get("explanation") or "").split())
            first_name = (request.form.get("first_name") or "").strip()
            last_name = (request.form.get("last_name") or "").strip()
            if not (1 <= len(first_name) <= 100 and 1 <= len(last_name) <= 100):
                abort(400, "Enter your first and last name.")
            if relationship == "other" and not 1 <= len(explanation) <= 1500:
                abort(400, "Please specify your relationship.")
            if relationship != "other":
                explanation = ""

            with session_factory.begin() as db:
                owner = current_owner(db, path)
                if owner and owner.verified_email_hash == who:
                    flash("You already have approved owner access.", "claim")
                elif db.query(VaultProfileClaim.id).filter_by(
                    profile_href=path, claimant_hash=who,
                ).filter(VaultProfileClaim.status.in_(("pending", "deferred"))).first():
                    flash("Your existing claim is awaiting review.", "claim")
                else:
                    recent = db.query(VaultProfileClaim.id).filter(
                        VaultProfileClaim.claimant_hash == who,
                        VaultProfileClaim.created_at >= datetime.utcnow() - timedelta(days=1),
                    ).count()
                    if recent >= 5:
                        abort(429, "Too many claims today. Please try again later.")
                    contact = db.get(DCANominationContact, who)
                    if not contact or not contact.email_address:
                        abort(403, "Verify your email again before claiming a profile.")
                    claim = VaultProfileClaim(
                        profile_href=path, claimant_hash=who,
                        masked_email=_mask_email(contact.email_address),
                        relationship=relationship, explanation=explanation,
                        status="pending", created_at=datetime.utcnow(),
                    )
                    if (request.form.get("email") or "").strip().casefold() != contact.email_address.strip().casefold():
                        abort(400, "Use your verified email address.")
                    db.add(claim)
                    db.flush()
                    db.add(VaultProfileClaimIdentity(claim_id=claim.id, first_name=first_name, last_name=last_name))
                    flash("Claim submitted for administrator review. Your profile is unchanged.", "claim")
            return redirect(url_for("vault_profile_claim", profile=path), code=303)

        with session_factory() as db:
            contact = db.get(DCANominationContact, who) if who else None
            email = contact.email_address if contact else ""
            owner = current_owner(db, path)
            own_claim = (db.query(VaultProfileClaim)
                         .filter_by(profile_href=path, claimant_hash=who)
                         .order_by(VaultProfileClaim.created_at.desc())
                         .first() if who else None)
            status = ("owned_by_you" if owner and who and
                      owner.verified_email_hash == who else
                      "claimed" if owner else "unclaimed")
            existing_claim = dict(status=own_claim.status,
                                  admin_note=own_claim.admin_note,
                                  created_at=own_claim.created_at) if own_claim else None
        response = render_template(
            "profile_claim_request.html", profile=profile, owner_status=status,
            own_claim=existing_claim, verified=bool(who), csrf_token=csrf_token, email=email,
        )
        return response, 200, {"Cache-Control": "private, no-store",
                               "X-Robots-Tag": "noindex, nofollow"}

    def legacy_pending_claims(db, only_id=None, lock=False):
        # Legacy deployments and clean installations may not have these tables.
        if not all(inspect(db.get_bind()).has_table(name) for name in
                   ("profile_account_links", "archive_users", "dancer_profiles")):
            return []
        from dca_rebuild.legacy_profile_routes import legacy_dancer_profile
        sql = """
            SELECT l.id, l.requested_at, u.display_name, u.email, d.profile_slug
            FROM profile_account_links l
            JOIN archive_users u ON u.id=l.user_id
            JOIN dancer_profiles d ON d.id=l.profile_id
            WHERE l.status='pending' AND l.profile_type='dancer'
              AND u.account_status='approved'
        """
        if only_id is not None:
            sql += " AND l.id=:legacy_id"
        sql += " ORDER BY l.id"
        if lock and db.get_bind().dialect.name == "postgresql":
            sql += " FOR UPDATE OF l"
        rows = db.execute(text(sql), {"legacy_id": only_id} if only_id is not None else {}).mappings()
        result = []
        for row in rows:
            profile = legacy_dancer_profile("/dancers/" + str(row["profile_slug"]), session_factory)
            email = (row["email"] or "").strip()
            contacts = db.query(DCANominationContact).filter(
                func.lower(func.trim(DCANominationContact.email_address)) == email.casefold()
            ).limit(2).all() if email else []
            contact = contacts[0] if len(contacts) == 1 else None
            existing = None
            if profile and contact:
                existing = db.query(VaultProfileClaim).filter_by(
                    profile_href=profile["href"], claimant_hash=contact.submitter_hash
                ).order_by(VaultProfileClaim.created_at.desc()).first()
            result.append(dict(id=row["id"], display_name=row["display_name"],
                               requested_at=row["requested_at"],
                               profile_href=profile["href"] if profile else None,
                               email=email, contact=contact,
                               existing_status=existing.status if existing else None,
                               eligible=bool(profile and contact and not existing)))
        return result

    def recover_legacy_pending_claims():
        """Idempotent migration of submitted requests, never ownership grants."""
        with app.app_context():
            with session_factory.begin() as db:
                rows = legacy_pending_claims(db, lock=True)
                for row in rows:
                    if not row["eligible"]:
                        continue
                    try:
                        original_date = datetime.fromisoformat(str(row["requested_at"]))
                    except (TypeError, ValueError):
                        original_date = datetime.utcnow()
                    if original_date.tzinfo is not None:
                        from datetime import timezone
                        original_date = original_date.astimezone(timezone.utc).replace(tzinfo=None)
                    db.add(VaultProfileClaim(
                        profile_href=row["profile_href"],
                        claimant_hash=row["contact"].submitter_hash,
                        masked_email=_mask_email(row["email"]),
                        relationship="self",
                        explanation="Recovered legacy account-link request #" + str(row["id"])
                                    + "; originally submitted " + str(row["requested_at"])
                                    + ". Verify identity and ownership before approval.",
                        status="pending", created_at=original_date))
                    app.logger.info("Recovered pending legacy profile-link request %s", row["id"])

    app.extensions["recover_legacy_pending_claims"] = recover_legacy_pending_claims

    @app.get("/admin/profile-claims", endpoint="admin_profile_claims")
    def admin_claims():
        if not session.get("ledger_admin_authenticated"):
            return redirect(url_for("admin_login"))
        view = request.args.get("view", "pending")
        if view not in ("pending", "approved", "rejected", "deferred", "all"):
            abort(400)
        with session_factory() as db:
            q = db.query(VaultProfileClaim)
            if view != "all":
                q = q.filter_by(status=view)
            rows = q.order_by(VaultProfileClaim.created_at.desc()).limit(200).all()
            claims = [dict(id=x.id, profile_href=x.profile_href,
                           masked_email=x.masked_email, relationship=x.relationship,
                           identity=db.get(VaultProfileClaimIdentity, x.id),
                           email=(contact.email_address if (contact := db.get(DCANominationContact, x.claimant_hash)) else x.masked_email),
                           explanation=x.explanation, status=x.status,
                           created_at=x.created_at, resolved_at=x.resolved_at,
                           admin_note=x.admin_note,
                           conflicting_owner=bool(
                               (owner := current_owner(db, x.profile_href)) and
                               owner.verified_email_hash != x.claimant_hash))
                      for x in rows]
        return render_template("admin_profile_claims.html", claims=claims,
                               view=view, csrf_token=csrf())

    @app.post("/admin/profile-claims/<int:claim_id>/decision",
              endpoint="admin_profile_claim_decision")
    def decide_claim(claim_id):
        if not session.get("ledger_admin_authenticated"):
            abort(403)
        require_csrf()
        decision = request.form.get("decision")
        if decision not in ("approved", "rejected", "deferred"):
            abort(400)
        note = (request.form.get("admin_note") or "").strip()[:1000]
        now = datetime.utcnow()
        with session_factory.begin() as db:
            claim = db.get(VaultProfileClaim, claim_id)
            if claim is None:
                abort(404)
            if claim.status not in ("pending", "deferred"):
                flash("This claim has already been resolved.", "claim")
                return redirect(url_for("admin_profile_claims", view="all"), code=303)
            if _profile_for_path(claim.profile_href, session_factory) is None:
                abort(404, "The profile is no longer published.")
            owner = current_owner(db, claim.profile_href)
            if decision == "approved":
                if owner and owner.verified_email_hash != claim.claimant_hash:
                    flash("Another owner is assigned. Review and revoke existing access before approving.", "claim")
                    return redirect(url_for("admin_profile_claims"), code=303)
                if owner is None:
                    inactive = db.query(VaultProfileWallOwner).filter_by(
                        profile_href=claim.profile_href).first()
                    if inactive:
                        inactive.verified_email_hash = claim.claimant_hash
                        inactive.masked_email = claim.masked_email
                        inactive.assigned_at = now
                        inactive.revoked_at = None
                    else:
                        db.add(VaultProfileWallOwner(
                            profile_href=claim.profile_href,
                            verified_email_hash=claim.claimant_hash,
                            masked_email=claim.masked_email, assigned_at=now))
                    db.add(VaultProfileWallOwnerAudit(
                        profile_href=claim.profile_href, action="granted",
                        masked_email=claim.masked_email, created_at=now))
            claim.status = decision
            claim.resolved_at = now
            claim.admin_note = note or None
            contact = db.get(DCANominationContact, claim.claimant_hash)
            recipient = contact.email_address if contact else None
            profile_path = claim.profile_href
        # Deliver only after the decision transaction has committed.
        status_text = {"approved": "approved", "rejected": "declined", "deferred": "still under review"}[decision]
        try:
            key = os.getenv("RESEND_API_KEY", "").strip()
            sender = os.getenv("RESEND_FROM_EMAIL", "").strip()
            if not recipient or not key or not sender:
                raise ValueError("Missing delivery configuration")
            response = requests.post("https://api.resend.com/emails",
                json={"from": sender, "to": [recipient],
                      "subject": "LiteFeet Vault profile claim update",
                      "text": f"Your claim for {profile_path} is {status_text}.\n\nAdministrator note: {note or 'No additional note.'}"},
                headers={"Authorization": "Bearer " + key}, timeout=10)
            response.raise_for_status()
        except (requests.RequestException, ValueError):
            app.logger.warning("Profile claim decision email delivery failed for claim %s", claim_id)
            flash("Decision saved, but the email could not be sent. Contact the claimant directly.", "claim")
        flash("Profile claim " + decision + ".", "claim")
        return redirect(url_for("admin_profile_claims"), code=303)
