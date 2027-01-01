"""DCA 2026 digital certificates and owner image submissions.

A winner is never inferred from nominations or standings. Images require
approval, and print requests are tracked privately; no mail is sent here.
"""
from datetime import datetime
from io import BytesIO
import secrets
import warnings

from flask import abort, redirect, render_template, request, session, url_for, Response
from sqlalchemy import Column, DateTime, Integer, LargeBinary, String
from sqlalchemy.orm import deferred
from PIL import Image, ImageOps, UnidentifiedImageError

from dca_rebuild.models import Base, DCANominationContact
from dca_rebuild.final_voting import Audit, Election, OfficialWinner, official_winners
from dca_rebuild.email_verification import verified_nominator_hash

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000


class WinnerCertificate(Base):
    __tablename__ = "dca_winner_certificate_2026"
    category_id = Column(Integer, primary_key=True)
    image = deferred(Column(LargeBinary, nullable=True))
    image_status = Column(String(20), nullable=False, default="missing")
    submitted_at = Column(DateTime)
    submitted_by = Column(String(128))
    print_requested_at = Column(DateTime)
    print_fulfilled_at = Column(DateTime)


def clean_image(upload):
    if not upload:
        abort(400, "Choose an image.")
    data = upload.stream.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        abort(400, "Maximum image size is 5 MB.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as im:
                if im.format not in ("JPEG", "PNG", "WEBP") or im.width*im.height > MAX_IMAGE_PIXELS:
                    abort(400,"Choose a JPG, PNG or WebP image up to 20 megapixels.")
                im = ImageOps.exif_transpose(im)
                im.thumbnail((1600,1600))
                im = im.convert("RGBA")
                bg = Image.new("RGB", im.size, "white")
                bg.paste(im, mask=im.getchannel("A"))
                out = BytesIO()
                bg.save(out, format="JPEG", quality=88, optimize=True)
                return out.getvalue()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        abort(400,"Invalid or unsupported image.")


def profile_path(winner,factory):
    from dca_rebuild.public_profiles import profile_index,is_person_or_team_category
    if not is_person_or_team_category(winner.category_name):
        return None
    return profile_index(factory).href(winner.winner_name)


def owner_for(db,winner,factory):
    from dca_rebuild.profile_wall import _owner_for
    path=profile_path(winner,factory)
    return bool(path and _owner_for(db,path,verified_nominator_hash()))


def public_result_rows(db,factory):
    rows=[]
    for w in official_winners(db):
        cert=db.get(WinnerCertificate,w.category_id)
        rows.append(dict(id=w.category_id, category=w.category_name, name=w.winner_name,
                         writein=w.writein, profile=profile_path(w,factory),
                         certificate=bool(cert and cert.image_status=="approved")))
    return rows


def install_certificates(app,ns):
    factory=ns["SessionLocal"]
    admin_required=ns["admin_login_required"]
    WinnerCertificate.__table__.create(ns["engine"],checkfirst=True)

    def csrf():
        return session.setdefault("dca_certificate_csrf",secrets.token_urlsafe(32))

    def require_csrf():
        expected=session.get("dca_certificate_csrf","")
        if not expected or not secrets.compare_digest(request.form.get("csrf_token",""),expected):
            abort(400,"The form expired.")

    def winner(db,category_id):
        e=db.get(Election,1)
        w=db.get(OfficialWinner,category_id)
        if not e or not e.released or not w:
            abort(404)
        return w

    def cert_for(db,category_id,lock=False):
        if lock:
            # The immutable winner row is a serialization point even before
            # the first certificate row exists (Postgres).
            db.query(OfficialWinner).filter_by(category_id=category_id).with_for_update().one()
        c=db.get(WinnerCertificate,category_id)
        if not c and lock:
            c=WinnerCertificate(category_id=category_id)
            db.add(c);db.flush()
        return c

    def private_response(template,**context):
        response=app.make_response(render_template(template,**context))
        response.headers["Cache-Control"]="private, no-store"
        response.headers["X-Robots-Tag"]="noindex, nofollow"
        return response

    def image_response(c,private=False):
        if not c or not c.image or (not private and c.image_status!="approved"):
            abort(404)
        return Response(c.image,mimetype="image/jpeg",headers={
            "Cache-Control":"private, no-store" if private else "public, max-age=300",
            "X-Content-Type-Options":"nosniff"})

    @app.get("/awards/dancers-choice/2026/certificate/<int:category_id>")
    def dca_certificate(category_id):
        with factory() as db:
            w=winner(db,category_id);c=cert_for(db,category_id)
            if not c or c.image_status!="approved" or not c.image:abort(404)
            return render_template("dca_certificate.html",winner=w,
                image_url=url_for("dca_certificate_image",category_id=category_id),preview=False)

    @app.get("/awards/dancers-choice/2026/certificate/<int:category_id>/image")
    def dca_certificate_image(category_id):
        with factory() as db:
            winner(db,category_id)
            return image_response(cert_for(db,category_id))

    @app.route("/awards/dancers-choice/2026/certificate/<int:category_id>/request",methods=["GET","POST"])
    def dca_certificate_request(category_id):
        with factory.begin() as db:
            w=winner(db,category_id)
            if not owner_for(db,w,factory):
                # A verified mailbox alone does not establish winner identity.
                abort(403,"Claim your winning profile and have the claim approved first.")
            c=cert_for(db,category_id,lock=request.method=="POST")
            if request.method=="POST":
                require_csrf()
                action=request.form.get("action")
                if action=="image":
                    if c.image_status=="approved":abort(409,"An approved certificate already exists. Contact the Vault for edits.")
                    c.image=clean_image(request.files.get("image"))
                    c.image_status="pending";c.submitted_at=datetime.utcnow()
                    c.submitted_by=verified_nominator_hash()
                    db.add(Audit(action="certificate_submitted",detail=f"Category {category_id}; owner image awaiting review."))
                elif action=="print":
                    if not c.print_requested_at:
                        c.print_requested_at=datetime.utcnow()
                        db.add(Audit(action="certificate_print_request",detail=f"Category {category_id}; owner requested printed certificate."))
                else:abort(400)
                return redirect(url_for("dca_certificate_request",category_id=category_id),code=303)
            return private_response("dca_certificate_request.html",winner=w,cert=c,csrf_token=csrf())

    @app.get("/awards/dancers-choice/2026/certificate/<int:category_id>/private-preview")
    def dca_certificate_owner_preview(category_id):
        with factory() as db:
            w=winner(db,category_id)
            if not owner_for(db,w,factory):abort(403)
            c=cert_for(db,category_id)
            if not c or not c.image:abort(404)
            return private_response("dca_certificate.html",winner=w,
                image_url=url_for("dca_certificate_owner_image",category_id=category_id),preview=True)

    @app.get("/awards/dancers-choice/2026/certificate/<int:category_id>/private-image")
    def dca_certificate_owner_image(category_id):
        with factory() as db:
            w=winner(db,category_id)
            if not owner_for(db,w,factory):abort(403)
            return image_response(cert_for(db,category_id),private=True)

    @app.route("/admin/dca/certificates",methods=["GET","POST"])
    @admin_required
    def admin_dca_certificates():
        from dca_rebuild.profile_wall import VaultProfileWallOwner
        from dca_rebuild.seo import SITE_URL
        with factory.begin() as db:
            if request.method=="POST":
                require_csrf()
                category_id=request.form.get("category_id",type=int)
                if category_id is None:abort(400)
                w=winner(db,category_id);c=cert_for(db,category_id,lock=True)
                action=request.form.get("action")
                if action=="image":
                    if c.image_status=="approved":abort(409,"Approved certificates are locked.")
                    c.image=clean_image(request.files.get("image"))
                    c.image_status="pending";c.submitted_at=datetime.utcnow();c.submitted_by="admin"
                elif action=="approve" and c.image_status=="pending" and c.image:
                    c.image_status="approved"
                elif action=="reject" and c.image_status=="pending":
                    c.image_status="rejected";c.image=None
                elif action=="print_request" and not c.print_requested_at:
                    c.print_requested_at=datetime.utcnow()
                elif action=="fulfilled" and c.print_requested_at and c.image_status=="approved" and not c.print_fulfilled_at:
                    c.print_fulfilled_at=datetime.utcnow()
                else:abort(400,"This certificate action is not available.")
                db.add(Audit(action="certificate_"+action,detail=f"Category {category_id}; admin action."))
                return redirect(url_for("admin_dca_certificates"),code=303)
            rows=[]
            for w in official_winners(db):
                c=cert_for(db,w.category_id)
                path=profile_path(w,factory)
                owner=db.query(VaultProfileWallOwner).filter_by(profile_href=path,revoked_at=None).first() if path else None
                contact=db.query(DCANominationContact).filter_by(submitter_hash=owner.verified_email_hash).first() if owner else None
                result_link=SITE_URL+url_for("dca_final_results")+"#category-"+str(w.category_id)
                subject="Dancer's Choice Awards 2026 — Congratulations!"
                body=f"Congratulations, {w.winner_name}! The community selected you as the 2026 Dancer's Choice Awards winner for {w.category_name}. Your official award record: {result_link}\n\nYou can submit your preferred image for your digital certificate and request a printed copy from the award page.\n\nThe LiteFeet Vault"
                # Do not use a nominator's address as a winner's address. The
                # only permitted suggested recipient is an approved profile owner.
                rows.append(dict(winner=w,cert=c,profile=path,
                    email=contact.email_address if contact else None,
                    subject=subject,body=body))
            return private_response("admin_dca_certificates.html",rows=rows,csrf_token=csrf())

    @app.get("/admin/dca/certificates/<int:category_id>/preview")
    @admin_required
    def admin_dca_certificate_preview(category_id):
        with factory() as db:
            w=winner(db,category_id);c=cert_for(db,category_id)
            if not c or not c.image:abort(404)
            return private_response("dca_certificate.html",winner=w,
                image_url=url_for("admin_dca_certificate_image",category_id=category_id),preview=True)

    @app.get("/admin/dca/certificates/<int:category_id>/image")
    @admin_required
    def admin_dca_certificate_image(category_id):
        with factory() as db:
            winner(db,category_id)
            return image_response(cert_for(db,category_id),private=True)
