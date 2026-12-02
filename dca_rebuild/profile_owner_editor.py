"""Owner-managed presentation for modern LiteFeet Vault public profiles.

Presentation is independent from the preserved archive and public award index.
Only verified, explicitly approved profile owners can propose changes. Nothing
goes public until an administrator approves a pending edit.
"""
from datetime import datetime
import json
from io import BytesIO
from PIL import Image, ImageOps, UnidentifiedImageError
import re
import secrets
from urllib.parse import urlsplit

from flask import abort, flash, redirect, render_template, request, session, url_for, Response
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text, LargeBinary

from dca_rebuild.models import Base
from dca_rebuild.email_verification import verified_nominator_hash
from dca_rebuild.profile_wall import VaultProfileWallOwner, _owner_for, _profile_for_path

FIELD_LIMITS = {
    "status_line": 140,
    "about_me": 1600,
    "dance_style": 360,
    "interests": 400,
    "influences": 400,
    "photo_url": 1200,
}
FIELDS = tuple(FIELD_LIMITS)


class VaultProfilePicture(Base):
    __tablename__ = "vault_profile_pictures"
    profile_href = Column(String(280), primary_key=True)
    image = Column(LargeBinary, nullable=False)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)


def _process_picture(raw, x=0.5, y=0.5):
    with Image.open(BytesIO(raw)) as source:
        if source.format not in ("JPEG", "PNG", "WEBP") or source.width * source.height > 20000000:
            raise ValueError("Choose a JPG, PNG or WEBP image under 20 megapixels.")
        image = ImageOps.exif_transpose(source).convert("RGB")
        image = ImageOps.fit(image, (512, 512), method=Image.Resampling.LANCZOS, centering=(x, y))
        output = BytesIO()
        image.save(output, "JPEG", quality=85, optimize=True)
        return output.getvalue()


class VaultProfilePresentation(Base):
    __tablename__ = "vault_profile_presentations"
    id = Column(Integer, primary_key=True)
    profile_href = Column(String(280), nullable=False, unique=True, index=True)
    status_line = Column(String(140), nullable=False, default="")
    about_me = Column(Text, nullable=False, default="")
    dance_style = Column(Text, nullable=False, default="")
    interests = Column(Text, nullable=False, default="")
    influences = Column(Text, nullable=False, default="")
    photo_url = Column(String(1200), nullable=False, default="")
    featured_json = Column(Text, nullable=False, default="[]")
    approved_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class VaultProfileEditRequest(Base):
    __tablename__ = "vault_profile_edit_requests"
    id = Column(Integer, primary_key=True)
    profile_href = Column(String(280), nullable=False, index=True)
    claimant_hash = Column(String(64), nullable=False, index=True)
    proposed_json = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, default="pending", index=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    resolved_at = Column(DateTime, nullable=True)
    admin_note = Column(Text, nullable=True)


class VaultProfileEditAudit(Base):
    __tablename__ = "vault_profile_edit_audit"
    id = Column(Integer, primary_key=True)
    edit_id = Column(Integer, ForeignKey("vault_profile_edit_requests.id"), nullable=False, index=True)
    action = Column(String(24), nullable=False)
    actor = Column(String(24), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class VaultProfileEditReview(Base):
    """Immutable review snapshot; the owner's proposed_json is never overwritten."""
    __tablename__ = "vault_profile_edit_reviews"
    edit_id = Column(Integer, ForeignKey("vault_profile_edit_requests.id"), primary_key=True)
    before_json = Column(Text, nullable=False)
    approved_json = Column(Text, nullable=True)


def _changed_fields(before, proposed):
    return [key for key in _blank() if before.get(key) != proposed.get(key)]


def _photo_url(value):
    """Only direct HTTPS image URLs, never script/data/blob/local URLs."""
    value = (value or "").strip()
    if not value:
        return ""
    if len(value) > FIELD_LIMITS["photo_url"] or any(ord(c) < 32 for c in value):
        raise ValueError("Photo link is too long or contains invalid characters.")
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or
            parsed.username or parsed.password or parsed.port is not None or
            not re.search(r"\.(?:png|jpe?g|webp|gif)$", parsed.path, re.I)):
        raise ValueError("Use a direct HTTPS image link ending in .jpg, .jpeg, .png, .webp, or .gif.")
    return value


def _clean_fields(data, path, resolve_profile):
    """Validate only presentation fields, never archives/awards/role data."""
    out = {}
    for name, max_len in FIELD_LIMITS.items():
        value = str(data.get(name) or "").strip()
        if len(value) > max_len:
            raise ValueError(name.replace("_", " ").title() + " is too long.")
        if any(ord(c) < 32 and c not in "\n\t\r" for c in value):
            raise ValueError("Unsupported characters in profile fields.")
        out[name] = value
    out["photo_url"] = _photo_url(out["photo_url"])

    featured = str(data.get("featured_connections") or "").strip()
    lines = [v.strip() for v in featured.splitlines() if v.strip()]
    if len(lines) > 8:
        raise ValueError("Choose no more than eight featured profiles.")
    if len(set(lines)) != len(lines):
        raise ValueError("Remove duplicate featured profiles.")
    for link in lines:
        if link == path or not link.startswith("/people/") and not link.startswith("/archive/records/"):
            raise ValueError("Featured connections must be other Vault profile paths.")
        if not resolve_profile(link):
            raise ValueError("One of the featured connections is not a published Vault profile.")
    out["featured_connections"] = lines
    return out


def _blank():
    return {**{name: "" for name in FIELDS}, "featured_connections": []}


def _published(db, path):
    entry = db.query(VaultProfilePresentation).filter_by(profile_href=path).first()
    if not entry:
        return _blank()
    value = {name: getattr(entry, name) or "" for name in FIELDS}
    try:
        value["featured_connections"] = json.loads(entry.featured_json or "[]")
    except (ValueError, TypeError):
        value["featured_connections"] = []
    return value


def _pending(db, path):
    return (db.query(VaultProfileEditRequest)
            .filter_by(profile_href=path, status="pending")
            .order_by(VaultProfileEditRequest.created_at.desc()).first())


def _csrf():
    return session.setdefault("vault_profile_editor_csrf", secrets.token_urlsafe(32))


def _require_csrf():
    expected = session.get("vault_profile_editor_csrf")
    given = request.form.get("csrf_token", "")
    if not expected or not given or not secrets.compare_digest(expected, given):
        abort(400, "This form expired. Reload the page.")


def _active_owner_paths(db, who):
    if not who:
        return []
    return [row.profile_href for row in db.query(VaultProfileWallOwner).filter(
        VaultProfileWallOwner.verified_email_hash == who,
        VaultProfileWallOwner.revoked_at.is_(None)).order_by(
        VaultProfileWallOwner.profile_href.asc()).all()]


def install_profile_owner_editor(app, session_factory, admin_required):
    bind = session_factory.kw["bind"]
    Base.metadata.create_all(bind=bind, tables=[
        VaultProfilePresentation.__table__, VaultProfileEditRequest.__table__,
        VaultProfileEditAudit.__table__, VaultProfileEditReview.__table__, VaultProfilePicture.__table__,
    ])

    @app.context_processor
    def profile_presentation_context():
        def presentation_for(profile):
            path = profile["href"]
            with session_factory() as db:
                data = _published(db, path)
                picture = db.get(VaultProfilePicture, path)
                if picture:
                    data["photo_url"] = url_for("vault_profile_picture", profile=path)
            # Never let stale or unrecognized paths become arbitrary links.
            links = []
            for href in data.pop("featured_connections", [])[:8]:
                if not isinstance(href, str):
                    continue
                related = _profile_for_path(href, session_factory)
                if related:
                    links.append({"href": href, "name": related["name"]})
            data["connections"] = links
            return data
        return {"vault_profile_presentation": presentation_for}

    @app.get("/my/profile", endpoint="vault_owner_profile_editor")
    def owner_editor():
        who = verified_nominator_hash()
        if not who:
            return redirect(url_for("dca_verify_email"), code=302)
        requested = (request.args.get("profile") or "").strip()
        with session_factory() as db:
            paths = _active_owner_paths(db, who)
            path = requested if requested else (paths[0] if paths else "")
            if requested and requested not in paths:
                abort(403, "You don't have editing access to that profile.")
            if not path:
                values, pending, last = _blank(), None, None
            else:
                values = _published(db, path)
                pending = _pending(db, path)
                last = (db.query(VaultProfileEditRequest)
                        .filter_by(profile_href=path, claimant_hash=who)
                        .order_by(VaultProfileEditRequest.id.desc()).first())
            has_picture = bool(path and db.get(VaultProfilePicture, path))
            pending_info = ({"created_at": pending.created_at,
                             "data": json.loads(pending.proposed_json)}
                            if pending else None)
            last_info = ({"status": last.status, "admin_note": last.admin_note,
                          "resolved_at": last.resolved_at} if last else None)
        names = []
        for href in paths:
            profile = _profile_for_path(href, session_factory)
            if profile:
                names.append({"href": href, "name": profile["name"]})
        return render_template("profile_owner_dashboard.html",
                               profiles=names, selected=path, fields=values,
                               pending=pending_info, last=last_info, has_picture=has_picture,
                               csrf_token=_csrf()), 200, {
                                   "Cache-Control": "private, no-store",
                                   "X-Robots-Tag": "noindex, nofollow",
                               }

    @app.get("/profile-picture.jpg", endpoint="vault_profile_picture")
    def public_picture():
        path = request.args.get("profile", "")
        if not _profile_for_path(path, session_factory):
            abort(404)
        with session_factory() as db:
            picture = db.get(VaultProfilePicture, path)
            if not picture:
                abort(404)
            return Response(picture.image, mimetype="image/jpeg",
                            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})

    @app.post("/my/profile/picture", endpoint="vault_owner_picture")
    def owner_picture():
        if request.content_length is None or request.content_length > 6 * 1024 * 1024:
            abort(413)
        _require_csrf()
        path = request.form.get("profile_href", "")
        who = verified_nominator_hash()
        with session_factory.begin() as db:
            if not _owner_for(db, path, who):
                abort(403)
            if not _profile_for_path(path, session_factory):
                abort(404)
            picture = db.get(VaultProfilePicture, path)
            action = request.form.get("action")
            if action == "remove":
                if picture:
                    db.delete(picture)
            elif action == "upload":
                file = request.files.get("picture")
                if not file:
                    abort(400)
                raw = file.read(5 * 1024 * 1024 + 1)
                if len(raw) > 5 * 1024 * 1024:
                    abort(413)
                try:
                    x, y = (float(request.form.get(k, "0.5")) for k in ("crop_x", "crop_y"))
                    if not 0 <= x <= 1 or not 0 <= y <= 1:
                        raise ValueError("Invalid crop")
                    data = _process_picture(raw, x, y)
                except (ValueError, OSError, Image.DecompressionBombError, UnidentifiedImageError):
                    flash("Invalid image. Choose a JPG, PNG or WEBP under 5 MB and 20 megapixels.", "profile-edit")
                    return redirect(url_for("vault_owner_profile_editor", profile=path), code=303)
                if picture:
                    picture.image = data
                    picture.updated_at = datetime.utcnow()
                else:
                    db.add(VaultProfilePicture(profile_href=path, image=data))
            else:
                abort(400)
        flash("Profile picture updated.", "profile-edit")
        return redirect(url_for("vault_owner_profile_editor", profile=path), code=303)

    @app.post("/admin/profile-picture/remove", endpoint="admin_remove_profile_picture")
    @admin_required
    def admin_remove_picture():
        _require_csrf()
        path = request.form.get("profile_href", "")
        with session_factory.begin() as db:
            picture = db.get(VaultProfilePicture, path)
            if picture:
                db.delete(picture)
        flash("Uploaded profile picture removed.", "profile-edit")
        return redirect(url_for("admin_profile_edits"), code=303)

    @app.post("/my/profile/edit", endpoint="vault_owner_profile_submit")
    def submit_profile_edit():
        if request.content_length and request.content_length > 16000:
            abort(413)
        _require_csrf()
        who = verified_nominator_hash()
        if not who:
            abort(403, "Verify your email before editing a profile.")
        path = (request.form.get("profile_href") or "").strip()
        if _profile_for_path(path, session_factory) is None:
            abort(404)
        with session_factory.begin() as db:
            if not _owner_for(db, path, who):
                abort(403, "Only the approved profile owner can edit this page.")
            if _pending(db, path):
                flash("Your previous edits are still awaiting review.", "profile-edit")
                return redirect(url_for("vault_owner_profile_editor", profile=path), code=303)
            try:
                data = _clean_fields(
                    {**request.form.to_dict(), "photo_url": _published(db, path)["photo_url"]}, path,
                    lambda target: _profile_for_path(target, session_factory),
                )
            except ValueError as exc:
                flash(str(exc), "profile-edit")
                return redirect(url_for("vault_owner_profile_editor", profile=path), code=303)
            if data == _published(db, path):
                flash("No changes to submit.", "profile-edit")
                return redirect(url_for("vault_owner_profile_editor", profile=path), code=303)
            entry = VaultProfileEditRequest(
                profile_href=path, claimant_hash=who,
                proposed_json=json.dumps(data, ensure_ascii=False),
                status="pending", created_at=datetime.utcnow(),
            )
            db.add(entry)
            db.flush()
            db.add(VaultProfileEditAudit(
                edit_id=entry.id, action="submitted", actor="profile owner"))
        flash("Profile edits submitted for admin approval. Your public page is unchanged until approved.", "profile-edit")
        return redirect(url_for("vault_owner_profile_editor", profile=path), code=303)

    @app.get("/admin/profile-edits", endpoint="admin_profile_edits")
    @admin_required
    def admin_profile_edits():
        view = request.args.get("view", "pending")
        if view not in ("pending", "approved", "rejected", "all"):
            abort(400)
        with session_factory() as db:
            query = db.query(VaultProfileEditRequest)
            if view != "all":
                query = query.filter_by(status=view)
            rows = query.order_by(VaultProfileEditRequest.created_at.desc(),
                                  VaultProfileEditRequest.id.desc()).limit(200).all()
            items = []
            for x in rows:
                proposed = json.loads(x.proposed_json)
                review = db.get(VaultProfileEditReview, x.id)
                current = (json.loads(review.before_json) if review
                           else _published(db, x.profile_href))
                approved = (json.loads(review.approved_json)
                            if review and review.approved_json else None)
                profile = _profile_for_path(x.profile_href, session_factory)
                legacy = x.status != "pending" and review is None
                changed = (_changed_fields(current, proposed) if not legacy else
                           [key for key in _blank() if proposed.get(key)])
                items.append(dict(
                    id=x.id, profile_href=x.profile_href,
                    profile_name=profile["name"] if profile else x.profile_href.rstrip("/").split("/")[-1].replace("-", " ").title(),
                    status=x.status, proposed=proposed, created_at=x.created_at,
                    resolved_at=x.resolved_at, admin_note=x.admin_note,
                    current=current, approved=approved, changed=changed, legacy=legacy,
                    owner_active=_owner_for(db, x.profile_href, x.claimant_hash),
                ))
        return render_template("admin_profile_edits.html",
                               edits=items, view=view, csrf_token=_csrf())

    @app.post("/admin/profile-edits/<int:edit_id>/decision",
              endpoint="admin_profile_edit_decision")
    @admin_required
    def admin_decide_profile_edit(edit_id):
        _require_csrf()
        action = request.form.get("decision")
        if action not in ("approved", "rejected"):
            abort(400)
        note = (request.form.get("admin_note") or "").strip()[:600]
        now = datetime.utcnow()
        with session_factory.begin() as db:
            entry = db.query(VaultProfileEditRequest).filter(
                VaultProfileEditRequest.id == edit_id).with_for_update().first()
            if entry is None:
                abort(404)
            if entry.status != "pending":
                flash("This edit has already been reviewed.", "profile-edit")
                return redirect(url_for("admin_profile_edits", view="all"), code=303)
            before = _published(db, entry.profile_href)
            original = json.loads(entry.proposed_json)
            approved_data = None
            if action == "approved":
                if not _owner_for(db, entry.profile_href, entry.claimant_hash):
                    abort(403, "The claimant no longer has owner access.")
                if _profile_for_path(entry.profile_href, session_factory) is None:
                    abort(404, "The target profile is no longer public.")
                # Only submitted changes may be copyedited; other fields remain as published.
                changed = _changed_fields(before, original)
                candidate = dict(before)
                for key in changed:
                    fallback = original[key]
                    if key == "featured_connections":
                        fallback = "\n".join(fallback)
                    candidate[key] = request.form.get("review_" + key, fallback)
                if "featured_connections" not in changed:
                    candidate["featured_connections"] = "\n".join(before["featured_connections"])
                try:
                    data = _clean_fields(candidate, entry.profile_href,
                                         lambda target: _profile_for_path(target, session_factory))
                except ValueError as exc:
                    flash(str(exc), "profile-edit")
                    return redirect(url_for("admin_profile_edits"), code=303)
                approved_data = data
                current = db.query(VaultProfilePresentation).filter_by(
                    profile_href=entry.profile_href).first()
                if not current:
                    current = VaultProfilePresentation(profile_href=entry.profile_href)
                    db.add(current)
                for key in FIELDS:
                    setattr(current, key, data[key])
                current.featured_json = json.dumps(data["featured_connections"])
                current.approved_at = now
            db.add(VaultProfileEditReview(
                edit_id=entry.id, before_json=json.dumps(before, ensure_ascii=False),
                approved_json=json.dumps(approved_data, ensure_ascii=False) if approved_data is not None else None,
            ))
            if approved_data is not None and approved_data != original:
                db.add(VaultProfileEditAudit(
                    edit_id=entry.id, action="admin_copyedited", actor="administrator", created_at=now))
            entry.status = action
            entry.resolved_at = now
            entry.admin_note = note or None
            db.add(VaultProfileEditAudit(
                edit_id=entry.id, action=action, actor="administrator", created_at=now))
        flash("Profile edit " + action + ".", "profile-edit")
        return redirect(url_for("admin_profile_edits"), code=303)
