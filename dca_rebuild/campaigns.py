"""Private newsletter campaign composer and delivery history."""
import os
import re
import json
import secrets
from datetime import datetime
import requests
from flask import abort, flash, redirect, render_template, request, url_for, session
from itsdangerous import URLSafeSerializer, BadSignature
from sqlalchemy import Column, Integer, String, Text, DateTime, text
from dca_rebuild.models import Base
from dca_rebuild.dca_outreach import nomination_only_emails
from dca_rebuild.dca_campaign_audience import DCA_AUDIENCES, dca_participant_emails

class VaultCampaign(Base):
    __tablename__ = "vault_email_campaigns"
    id = Column(Integer, primary_key=True)
    subject = Column(String(200), nullable=False)
    body = Column(Text, nullable=False)
    status = Column(String(30), nullable=False, default="draft")
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    sent_count = Column(Integer, nullable=False, default=0)
    audience = Column(String(30), nullable=False, default="all")
    provider_result = Column(Text, nullable=True)

class VaultCampaignDelivery(Base):
    __tablename__ = "vault_campaign_deliveries"
    campaign_id = Column(Integer, primary_key=True)
    email = Column(String(255), primary_key=True)
    status = Column(String(30), nullable=False, default="pending")
    provider_id = Column(String(100), nullable=True)
    accepted_at = Column(DateTime, nullable=True)
    delivered_at = Column(DateTime, nullable=True)

class VaultCampaignSelection(Base):
    __tablename__ = "vault_campaign_selections"
    key = Column(String(80), primary_key=True)
    emails_json = Column(Text, nullable=False)

class VaultProfileClaimInvite(Base):
    """Private outreach association, never a verified ownership relationship."""
    __tablename__ = "vault_profile_claim_invites"
    campaign_id = Column(Integer, primary_key=True)
    email = Column(String(255), nullable=False, index=True)
    profile_href = Column(String(280), nullable=False, index=True)
    profile_name = Column(String(255), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


def install_campaigns(app, ns, admin_required, token, require_token):
    VaultProfileClaimInvite.__table__.create(bind=ns["SessionLocal"].kw["bind"], checkfirst=True)
    VaultCampaign.__table__.create(bind=ns["SessionLocal"].kw["bind"], checkfirst=True)
    VaultCampaignSelection.__table__.create(bind=ns["SessionLocal"].kw["bind"], checkfirst=True)
    VaultCampaignDelivery.__table__.create(bind=ns["SessionLocal"].kw["bind"], checkfirst=True)
    def blocked_contacts(db):
        blocked = {x.lower().strip() for x in json.loads(os.getenv("VAULT_BOUNCED_CONTACTS_JSON", "[]"))}
        blocked.update(db.execute(text("SELECT lower(trim(email)) FROM ledger_newsletter_subscribers WHERE is_active IS NOT TRUE OR unsubscribed_at IS NOT NULL")).scalars())
        return blocked
    def clean_selection(db, values):
        if not isinstance(values,list) or len(values)>10000: abort(400)
        blocked = blocked_contacts(db)
        known = set(json.loads(os.getenv("VAULT_HISTORICAL_CONTACTS_JSON","[]")))
        sql = """SELECT email FROM archive_users UNION SELECT email_address FROM vault_email_verification_codes
          UNION SELECT email_address FROM ledger_dca_nomination_contacts UNION SELECT submitter_email FROM ledger_dca_nomination_entries
          UNION SELECT email FROM dca_category_round_submissions UNION SELECT email FROM ledger_newsletter_subscribers
          UNION SELECT contact_email FROM vault_archive_contributions UNION SELECT contact_email FROM vault_development_feedback
          UNION SELECT contact_email FROM vault_gathering_submissions UNION SELECT submitter_email FROM ledger_lfa_archive_submissions
          UNION SELECT submitter_email FROM lfa_archive_submissions UNION SELECT email FROM ledger_beta_feedback
          UNION SELECT email FROM vault_world_record_interests UNION SELECT email_address FROM ledger_dca_category_suggestion_submissions
          UNION SELECT contact_email FROM vault_lock_in_card_requests UNION SELECT email FROM vault_host_accounts"""
        known.update(db.execute(text(sql)).scalars())
        known = {x.strip().lower() for x in known if isinstance(x,str)}
        return sorted({x.strip().lower() for x in values if isinstance(x,str) and len(x)<=255 and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",x.strip())} & known - blocked)
    def selection_data(db, key):
        record=db.get(VaultCampaignSelection,key) if key else None
        payload=json.loads(record.emails_json) if record else []
        # Existing campaign selections are plain email lists.
        if isinstance(payload,dict):
            return payload.get("emails",[]), payload.get("cohort")
        return payload, None
    def selection(db, key):
        values, cohort=selection_data(db,key)
        recipients=clean_selection(db,values) if values else []
        if cohort=="nomination_only":
            allowed=nomination_only_emails(db)
            recipients=[email for email in recipients if email in allowed]
        return recipients
    def save_selection(db,key,recipients,cohort=None):
        payload={"emails":recipients,"cohort":cohort} if cohort else recipients
        db.merge(VaultCampaignSelection(key=key,emails_json=json.dumps(payload)))
    @app.post("/admin/communications/campaigns/selection", endpoint="admin_vault_campaign_selection")
    @admin_required
    def select_recipients():
        require_token()
        try: values=json.loads(request.form.get("recipients","[]"))
        except ValueError: abort(400)
        invite = request.form.get("intent") == "claim_invite"
        participation=request.form.get("participation","all")
        if participation not in ("all","nomination_only"): abort(400)
        cohort="nomination_only" if participation=="nomination_only" else None
        with ns["SessionLocal"].begin() as db:
            recipients=clean_selection(db,values)
            if cohort:
                allowed=nomination_only_emails(db)
                before=len(recipients)
                recipients=[email for email in recipients if email in allowed]
                if len(recipients)!=before:
                    flash("Contacts who have since voted were removed from your selection.","admin")
            if invite and (not isinstance(values, list) or len(values) != 1 or len(recipients) != 1):
                flash("Select one eligible contact for a profile claim invitation.", "admin")
                return redirect(url_for("admin_vault_communications"), code=303)
            if not recipients:
                flash("No eligible selected contacts.","admin")
                return redirect(url_for("admin_vault_communications"),code=303)
            key=session.get("vault_campaign_selection") or secrets.token_hex(24)
            session["vault_campaign_selection"]=key
            save_selection(db,key,recipients,cohort)
        return redirect(url_for("admin_vault_campaigns", **({"claim_invite":1} if invite else {})),code=303)

    @app.post("/admin/communications/campaigns/profile-claim-invite", endpoint="admin_vault_claim_invite")
    @admin_required
    def create_claim_invite():
        require_token()
        from dca_rebuild.profile_wall import _profile_for_path, VaultProfileWallOwner
        href = request.form.get("profile_href", "")
        profile = _profile_for_path(href, ns["SessionLocal"])
        if not profile:
            abort(400, "Select an existing published profile.")
        with ns["SessionLocal"].begin() as db:
            recipients = selection(db, session.get("vault_campaign_selection"))
            submitted = request.form.get("recipient", "").strip().lower()
            if recipients != [submitted]:
                abort(400, "The selected recipient changed. Choose the contact again.")
            if db.query(VaultProfileWallOwner).filter_by(profile_href=href, revoked_at=None).first():
                flash("This profile already has an approved owner.", "admin")
                return redirect(url_for("admin_vault_campaigns", claim_invite=1), code=303)
            link = "https://thelitefeetvault.com" + url_for("vault_profile_claim", profile=href)
            subject = "Have You Claimed Your Profile?"
            body = ("Hey " + profile["name"] + ",\n\n"
                    "Your profile is listed in The LiteFeet Vault! Have you claimed it yet? "
                    "You can request ownership to manage your profile and share updates with the community.\n\n"
                    "Claim your profile here: " + link + "\n\n"
                    "Verify your email and submit your request for administrator review. "
                    "If this is not your profile or you have already submitted a claim, please disregard this message.")
            campaign = VaultCampaign(subject=subject, body=body, audience="selected", status="draft")
            db.add(campaign)
            db.flush()
            campaign_id = campaign.id
            db.add(VaultProfileClaimInvite(campaign_id=campaign_id, email=submitted,
                                           profile_href=href, profile_name=profile["name"]))
            db.merge(VaultCampaignSelection(key="campaign-"+str(campaign_id), emails_json=json.dumps([submitted])))
        return redirect(url_for("admin_vault_campaigns", edit=campaign_id), code=303)

    def eligible(db, audience="all", campaign_id=None):
        if audience in DCA_AUDIENCES:
            blocked = blocked_contacts(db)
            return sorted(email for email in dca_participant_emails(db, audience)
                          if len(email) <= 255 and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)
                          and email not in blocked)
        if audience=="selected":
            return selection(db,"campaign-"+str(campaign_id) if campaign_id else session.get("vault_campaign_selection"))

        bounced = {x.lower().strip() for x in json.loads(os.getenv("VAULT_BOUNCED_CONTACTS_JSON", "[]"))}
        historic = {x.lower().strip() for x in json.loads(os.getenv("VAULT_HISTORICAL_CONTACTS_JSON", "[]"))}
        rows = db.execute(text("""SELECT lower(trim(email)) AS email FROM ledger_newsletter_subscribers
          WHERE email IS NOT NULL GROUP BY lower(trim(email))
          HAVING min(CASE WHEN is_active IS TRUE AND unsubscribed_at IS NULL THEN 1 ELSE 0 END)=1 ORDER BY email""")).scalars()
        return [x for x in rows if x not in bounced and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", x) and (audience!="historical" or x in historic)]
    def signer():
        return URLSafeSerializer(app.secret_key, salt="vault-newsletter-unsubscribe-v1")
    def configured():
        return bool(os.getenv("RESEND_API_KEY","").strip() and os.getenv("RESEND_FROM_EMAIL","").strip())
    def send_messages(subject, body, recipients, key, test=False):
        api_key = os.getenv("RESEND_API_KEY", "").strip()
        sender = os.getenv("RESEND_FROM_EMAIL", "").strip()
        address = os.getenv("VAULT_CAMPAIGN_POSTAL_ADDRESS", "").strip()
        if not api_key or not sender:
            raise ValueError("Email service not configured")
        payload = []
        for recipient in recipients:
            link = "https://thelitefeetvault.com" + url_for("vault_campaign_unsubscribe", token=signer().dumps(recipient))
            payload.append({"from":sender,"to":[recipient],"subject":subject,
                "text":body+"\n\nThe LiteFeet Vault\n"+(address+"\n" if address else "")+"Unsubscribe: "+link,
                "headers":{"List-Unsubscribe":"<"+link+">"}})
        response = requests.post("https://api.resend.com/emails/batch", json=payload,
            headers={"Authorization":"Bearer "+api_key,"Idempotency-Key":key}, timeout=12)
        response.raise_for_status()
        data = response.json().get("data", [])
        if len(data) != len(payload):
            raise ValueError("Unexpected provider response")
        return [str(item.get("id","")) for item in data]
    def private_page(template, **kwargs):
        response = app.make_response(render_template(template, **kwargs))
        response.headers["Cache-Control"]="private, no-store"
        response.headers["Referrer-Policy"]="no-referrer"
        return response
    @app.route("/admin/communications/campaigns", methods=["GET","POST"], endpoint="admin_vault_campaigns")
    @admin_required
    def campaigns():
        if request.method == "POST":
            require_token()
            subject = request.form.get("subject","").strip()
            body = request.form.get("body","").strip()
            audience=request.form.get("audience","all")
            if not subject or len(subject)>200 or "\n" in subject or "\r" in subject or not body or len(body)>12000 or audience not in ("all","historical","selected") + DCA_AUDIENCES:
                abort(400)
            edit_id=request.form.get("campaign_id",type=int)
            with ns["SessionLocal"].begin() as db:
                if edit_id:
                    item=db.query(VaultCampaign).filter_by(id=edit_id).with_for_update().first()
                    if not item or item.status!="draft": abort(400)
                    invite = db.get(VaultProfileClaimInvite, edit_id)
                    if invite:
                        if audience != "selected":
                            abort(400, "Profile invitations must stay attached to their selected recipient.")
                        link = "https://thelitefeetvault.com" + url_for("vault_profile_claim", profile=invite.profile_href)
                        if link not in body:
                            body += "\n\nClaim your profile: " + link
                        if len(body) > 12000:
                            abort(400)
                    item.subject,item.body,item.audience=subject,body,audience
                else:
                    item=VaultCampaign(subject=subject,body=body,audience=audience,status="draft")
                    db.add(item)
                db.flush()
                item_id=item.id
                if audience=="selected":
                    source_key="campaign-"+str(item_id) if edit_id else session.get("vault_campaign_selection")
                    recipients=selection(db,source_key)
                    if not recipients: abort(400)
                    _, cohort=selection_data(db,source_key)
                    save_selection(db,"campaign-"+str(item_id),recipients,cohort)
            return redirect(url_for("admin_vault_campaigns",edit=item_id),code=303)
        edit_id=request.args.get("edit",type=int)
        page=max(1,request.args.get("page",1,type=int))
        with ns["SessionLocal"]() as db:
            total=db.query(VaultCampaign).count()
            pages=max(1,(total+24)//25)
            page=min(page,pages)
            records=db.query(VaultCampaign).order_by(VaultCampaign.id.desc()).offset((page-1)*25).limit(25).all()
            selected=db.get(VaultCampaign,edit_id) if edit_id else None
            claim_invitation = db.get(VaultProfileClaimInvite, edit_id) if edit_id else None
            invite_mode = request.args.get("claim_invite") == "1" and not selected
            invite_recipient = selection(db, session.get("vault_campaign_selection")) if invite_mode else []
            recipients=eligible(db,selected.audience if selected else "selected",selected.id if selected else None)
            _, selected_cohort=selection_data(db,"campaign-"+str(selected.id) if selected and selected.audience=="selected" else session.get("vault_campaign_selection") if not selected else None)
            audiences={a:len(eligible(db,a)) for a in ("all","historical") + DCA_AUDIENCES}
            audiences["selected"]=len(eligible(db,"selected",selected.id if selected and selected.audience=="selected" else None))
        profile_choices = []
        if invite_mode and len(invite_recipient) == 1:
            from dca_rebuild.public_profiles import profile_index
            from dca_rebuild.profile_wall import VaultProfileWallOwner
            with ns["SessionLocal"]() as db:
                owned = {row[0] for row in db.query(VaultProfileWallOwner.profile_href).filter_by(revoked_at=None).all()}
            profile_choices = [entry for entry in profile_index(ns["SessionLocal"]).published_profiles()
                               if entry["href"] not in owned]
        return private_page("admin_campaigns.html",records=records,selected=selected,recipients=recipients,claim_invitation=claim_invitation,invite_mode=invite_mode,invite_recipient=invite_recipient,profile_choices=profile_choices,selected_cohort=selected_cohort,audiences=audiences,csrf_token=token(),configured=configured(),sender_ready=bool(os.getenv("RESEND_API_KEY","").strip() and os.getenv("RESEND_FROM_EMAIL","").strip()),postal_ready=bool(os.getenv("VAULT_CAMPAIGN_POSTAL_ADDRESS","").strip()),page=page,pages=pages)
    @app.post("/admin/communications/campaigns/<int:campaign_id>/action",endpoint="admin_vault_campaign_action")
    @admin_required
    def action(campaign_id):
        require_token()
        mode=request.form.get("action")
        if mode not in ("test","send"): abort(400)
        with ns["SessionLocal"].begin() as db:
            campaign=db.query(VaultCampaign).filter_by(id=campaign_id).with_for_update().first()
            if not campaign: abort(404)
            subject,body=campaign.subject,campaign.body
            if mode=="send":
                if campaign.status!="draft" or request.form.get("confirm")!="SEND": abort(400)
                recipients=eligible(db,campaign.audience,campaign.id)
                invite=db.get(VaultProfileClaimInvite,campaign_id)
                if invite:
                    from dca_rebuild.profile_wall import VaultProfileWallOwner, _profile_for_path
                    if (recipients != [invite.email] or campaign.audience != "selected"
                        or not _profile_for_path(invite.profile_href, ns["SessionLocal"])
                        or db.query(VaultProfileWallOwner).filter_by(profile_href=invite.profile_href, revoked_at=None).first()):
                        flash("Invitation blocked: the profile or recipient is no longer eligible.", "admin")
                        return redirect(url_for("admin_vault_campaigns",edit=campaign_id),code=303)
                if not configured() or not recipients or request.form.get("expected_count",type=int)!=len(recipients):
                    flash("Sending blocked: configuration, recipient count or eligibility changed. Review again.","admin")
                    return redirect(url_for("admin_vault_campaigns",edit=campaign_id),code=303)
                if campaign.audience in ("selected",) + DCA_AUDIENCES and request.form.get("permission")!="yes": abort(400)
                campaign.status="sending"
                for recipient in recipients:
                    db.add(VaultCampaignDelivery(campaign_id=campaign_id,email=recipient,status="pending"))
            else:
                recipient=request.form.get("test_email","").strip().lower()
                if len(recipient)>255 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",recipient): abort(400)
                recipients=[recipient]
        ids=[]
        status="accepted"
        try:
            for offset in range(0,len(recipients),100):
                batch=recipients[offset:offset+100]
                if mode=="send":
                    with ns["SessionLocal"].begin() as db:
                        for email in batch:
                            db.get(VaultCampaignDelivery,(campaign_id,email)).status="submitting"
                batch_ids=send_messages(("[TEST] " if mode=="test" else "")+subject,body,batch,
                    "vault-campaign-"+str(campaign_id)+("-test-"+secrets.token_hex(12) if mode=="test" else "-send-"+str(offset)), test=mode=="test")
                ids.extend(batch_ids)
                if mode=="send":
                    with ns["SessionLocal"].begin() as db:
                        for email,provider_id in zip(batch,batch_ids):
                            delivery=db.get(VaultCampaignDelivery,(campaign_id,email))
                            delivery.status="accepted"
                            delivery.provider_id=provider_id
                            delivery.accepted_at=datetime.utcnow()
                        row=db.get(VaultCampaign,campaign_id)
                        row.sent_count=len(ids)
                        row.provider_result=json.dumps(ids)
            flash(str(len(ids))+" message(s) accepted by email provider; delivery is not confirmed.","admin")
        except (requests.RequestException, ValueError):
            status="partially_sent" if ids else "needs_review"
            if mode=="send":
                with ns["SessionLocal"].begin() as db:
                    for delivery in db.query(VaultCampaignDelivery).filter_by(campaign_id=campaign_id,status="submitting"):
                        delivery.status="needs_review"
            flash("Sending stopped. Accepted recipients were saved; check provider logs before retrying.","admin")
        if mode=="send":
            with ns["SessionLocal"].begin() as db:
                row=db.get(VaultCampaign,campaign_id)
                row.status=status
                row.sent_count=len(ids)
                row.provider_result=json.dumps(ids)
        return redirect(url_for("admin_vault_campaigns",edit=campaign_id),code=303)
    @app.route("/newsletter/unsubscribe/<token>", methods=["GET","POST"], endpoint="vault_campaign_unsubscribe")
    def unsubscribe(token):
        try: email=signer().loads(token)
        except BadSignature: abort(404)
        if not isinstance(email,str): abort(404)
        if request.method=="POST":
            with ns["SessionLocal"].begin() as db:
                from dca_rebuild.models import NewsletterSubscriber
                result=db.execute(text("UPDATE ledger_newsletter_subscribers SET is_active=false, unsubscribed_at=CURRENT_TIMESTAMP WHERE lower(trim(email))=:email"),{"email":email})
                if not result.rowcount:
                    db.add(NewsletterSubscriber(email=email,is_active=False,unsubscribed_at=datetime.utcnow()))
            return "You have been unsubscribed from The LiteFeet Vault newsletter."
        return private_page("newsletter_unsubscribe.html",token=token)
