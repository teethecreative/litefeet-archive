"""Opt-in public birthdays. Only month, day and a chosen name are stored."""
from datetime import date, datetime
import unicodedata
from zoneinfo import ZoneInfo

from flask import abort, flash, redirect, render_template, request, url_for
from sqlalchemy import Column, Integer, String

from dca_rebuild.models import Base
from dca_rebuild.email_verification import verified_nominator_hash
from dca_rebuild.sitewide_accounts import _csrf, _validate_csrf


class CalendarBirthday(Base):
    __tablename__ = "vault_calendar_birthdays"
    identity = Column(String(64), primary_key=True)
    display_name = Column(String(80), nullable=False)
    month = Column(Integer, nullable=False)
    day = Column(Integer, nullable=False)


def birthdays_in_month(factory, month):
    with factory() as db:
        from dca_rebuild.profile_wall import VaultProfileWallOwner
        rows = db.query(CalendarBirthday).filter(CalendarBirthday.month == month).order_by(
            CalendarBirthday.day, CalendarBirthday.display_name).all()
        owners = dict(db.query(VaultProfileWallOwner.verified_email_hash, VaultProfileWallOwner.profile_href)
                      .filter(VaultProfileWallOwner.revoked_at.is_(None)).order_by(VaultProfileWallOwner.profile_href).all())
        return [dict(name=row.display_name, day=row.day, profile=owners.get(row.identity)) for row in rows]


def install_calendar_birthdays(app, ns):
    CalendarBirthday.__table__.create(bind=ns["SessionLocal"].kw["bind"], checkfirst=True)

    @app.route("/calendar/birthday", methods=["GET", "POST"])
    def vault_calendar_birthday():
        identity = verified_nominator_hash()
        if not identity:
            if request.method == "POST":
                abort(403)
            return redirect(url_for("dca_verify_email", next=url_for("vault_calendar_birthday")), code=303)
        factory = ns["SessionLocal"]
        with factory.begin() as db:
            row = db.get(CalendarBirthday, identity)
            if request.method == "POST":
                _validate_csrf()
                action = request.form.get("action")
                if action == "remove":
                    if row:
                        db.delete(row)
                    flash("Your birthday was removed from the calendar.")
                    return redirect(url_for("legacy_calendar"), code=303)
                if action != "save":
                    abort(400)
                name = request.form.get("display_name", "").strip()
                try:
                    month = int(request.form.get("month", ""))
                    day = int(request.form.get("day", ""))
                    date(2000, month, day)  # Allow February 29 without storing a birth year.
                except (ValueError, OverflowError):
                    abort(400, "Choose a valid month and day.")
                if not 1 <= len(name) <= 80 or any(unicodedata.category(c).startswith("C") for c in name):
                    abort(400, "Enter a public name of up to 80 characters.")
                if request.form.get("consent") != "yes":
                    abort(400, "Confirm that you want this birthday displayed publicly.")
                if row is None:
                    row = CalendarBirthday(identity=identity)
                    db.add(row)
                row.display_name, row.month, row.day = name, month, day
                from dca_rebuild.visitor_actions import record_action
                db.commit()
                record_action(factory, "Birthday updated")
                flash("Your birthday was added to the calendar.")
                today = datetime.now(ZoneInfo("America/New_York")).date()
                year = today.year + (month < today.month)
                return redirect(url_for("legacy_calendar", date=f"{year}-{month:02d}-01"), code=303)
            values = dict(name=row.display_name, month=row.month, day=row.day) if row else {}
        return render_template("vault_calendar_birthday.html", birthday=values, csrf_token=_csrf())
