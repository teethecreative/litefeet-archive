"""Permanent community opinion polls for source-confirmed two-sided LiteFeet battles.

The advertised historical lineup remains immutable. Administrators can attach a
sourced occurrence/result to each advertised matchup; only confirmed ties and
YouTube Decides offer a vote alongside documented unjudged matchups. Polls have no end date, and votes never change
the historical outcome.
"""
from datetime import datetime
import hashlib
import re
import secrets

from flask import abort, flash, redirect, request, session, url_for
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from dca_rebuild.archive_catalog import find_record
from dca_rebuild.email_verification import verified_nominator_hash
from dca_rebuild.models import VaultBattleOutcome, VaultBattleOutcomeHistory, VaultBattleVote, VaultBattleVideo, VaultAddedBattle, VaultBattleInterruptionReason

OCCURRENCE = {"unconfirmed", "scheduled", "happened", "did_not_happen", "postponed"}
RESULTS = {"unknown", "a", "b", "tie", "youtube_decide", "no_contest"}
POLL_RESULTS = {"tie", "youtube_decide", "unjudged"}
RESULT_LABELS = {
    "unknown": "Result unconfirmed",
    "unjudged": "Unjudged",
    "tie": "Official tie",
    "youtube_decide": "YouTube Decide",
    "no_contest": "No contest",
}


def matchups(record, added_battles=None):
    """Derive stable matchup keys without mistaking promotional names for results."""
    if not record or record.get("record_type") != "event":
        return []
    groups = []
    for group_index, group in enumerate(record.get("battles") or []):
        items = []
        for item_index, text in enumerate(group.get("items") or []):
            label = str(text)
            # The two team labels on Massacre Pt. 2 are references for the
            # following tag-team battles, not independent matchups.
            if (record["slug"] == "litefeet-massacre-pt2-2026"
                    and label in ("Tok City vs Gotham City", "Groove Fam vs Lyve Fam")):
                continue
            fingerprint = f'{record["slug"]}\0{group_index}\0{item_index}\0{label}'
            key = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()
            parts = [p.strip() for p in re.split(r"\s+vs\.?\s+", label, flags=re.I)]
            contestants = parts if len(parts) == 2 and all(parts) else []
            items.append(dict(key=key, label=label, contestants=contestants))
        groups.append(dict(section=group.get("section") or "Announced matchups", items=items))
    if added_battles:
        items = [
            dict(key=row.battle_key, label=row.side_a + " vs " + row.side_b,
                 contestants=[row.side_a, row.side_b], added=True,
                 added_by=row.created_by)
            for row in added_battles if row.event_slug == record["slug"]
        ]
        if items:
            groups.append(dict(section="Added at the event", items=items, added=True))
    return groups


def find_matchup(record, key, added_battles=None):
    if not re.fullmatch(r"[a-f0-9]{64}", key or ""):
        abort(404)
    for group in matchups(record, added_battles):
        for item in group["items"]:
            if item["key"] == key:
                return item
    abort(404)


def _battle_status(record, matchup, outcome):
    if outcome and outcome.event_slug == record["slug"]:
        return outcome.occurred, outcome.result
    if matchup["label"] in record.get("reported_not_held", ()) and not matchup.get("added"):
        return "did_not_happen", "unknown"
    if matchup["label"] in record.get("reported_unjudged", ()) and not matchup.get("added"):
        return "happened", "unjudged"
    return "unconfirmed", "unknown"


def build_battle_rows(record, factory, voter_hash=None):
    if not record or record.get("record_type") != "event":
        return []
    with factory() as db:
        added = db.query(VaultAddedBattle).filter_by(event_slug=record["slug"]).order_by(
            VaultAddedBattle.created_at, VaultAddedBattle.battle_key).all()
        groups = matchups(record, added)
        keys = [item["key"] for group in groups for item in group["items"]]
        if not keys:
            return groups
        outcomes = {
            r.battle_key: r for r in db.query(VaultBattleOutcome)
            .filter(VaultBattleOutcome.battle_key.in_(keys)).all()
        }
        videos = {
            r.battle_key: r.youtube_url for r in db.query(VaultBattleVideo)
            .filter(VaultBattleVideo.battle_key.in_(keys)).all()
        }
        interruptions = {
            r.battle_key: (r.occurrence, r.reason) for r in db.query(VaultBattleInterruptionReason)
            .filter(VaultBattleInterruptionReason.battle_key.in_(keys)).all()
        }
        tally = {
            (key, choice): count for key, choice, count in db.query(
                VaultBattleVote.battle_key, VaultBattleVote.choice,
                func.count(VaultBattleVote.id)
            ).filter(VaultBattleVote.battle_key.in_(keys)).group_by(
                VaultBattleVote.battle_key, VaultBattleVote.choice
            ).all()
        }
        already_voted = set()
        if voter_hash:
            already_voted = {
                r.battle_key for r in db.query(VaultBattleVote)
                .filter(VaultBattleVote.battle_key.in_(keys),
                        VaultBattleVote.voter_hash == voter_hash).all()
            }
    for group in groups:
        for item in group["items"]:
            row = outcomes.get(item["key"])
            item["occurred"], item["result"] = _battle_status(record, item, row)
            item["source_note"] = row.source_note if row else ""
            item["youtube_url"] = videos.get(item["key"], "")
            interruption = interruptions.get(item["key"])
            item["interruption_reason"] = (
                interruption[1] if interruption and interruption[0] == item["occurred"]
                else ""
            )
            item["active_poll"] = (
                item["occurred"] == "happened"
                and item["result"] in POLL_RESULTS
                and len(item["contestants"]) == 2
            )
            if item["result"] in ("a", "b") and len(item["contestants"]) == 2:
                item["outcome_label"] = "Winner: " + item["contestants"][item["result"] == "b"]
            else:
                item["outcome_label"] = RESULT_LABELS.get(item["result"], "Result unconfirmed")
            item["votes_a"] = tally.get((item["key"], "a"), 0)
            item["votes_b"] = tally.get((item["key"], "b"), 0)
            item["total_votes"] = item["votes_a"] + item["votes_b"]
            item["percent_a"] = round(item["votes_a"] * 100 / item["total_votes"]) if item["total_votes"] else 0
            item["percent_b"] = 100 - item["percent_a"] if item["total_votes"] else 0
            item["already_voted"] = item["key"] in already_voted
    if record["slug"] == "litefeet-awards-battle-day-2026":
        order = {"Main event · Three rounds": 0, "Two rounds · 1v1": 1, "Bad One Battle": 2,
                 "One round · 1v1": 3, "Two rounds · 1v2": 4}
        groups.sort(key=lambda group: order.get(group["section"], 5))
    return groups


def install_battle_polls(app, ns):
    @app.post("/archive/records/<slug>/battles/<battle_key>/vote", endpoint="vault_battle_vote")
    def vote(slug, battle_key):
        record = find_record(slug)
        with ns["SessionLocal"]() as db:
            added = db.get(VaultAddedBattle, battle_key)
            matchup = find_matchup(record, battle_key, [added] if added and added.event_slug == slug else [])
        expected = session.get("vault_archive_csrf")
        if not expected or not secrets.compare_digest(expected, request.form.get("csrf_token") or ""):
            abort(400, "Invalid voting token")
        identity = verified_nominator_hash()
        if not identity:
            abort(403, "Verify your email before voting")
        choice = (request.form.get("choice") or "").strip()
        if choice not in ("a", "b") or len(matchup["contestants"]) != 2:
            abort(400)
        with ns["SessionLocal"].begin() as db:
            outcome = db.get(VaultBattleOutcome, battle_key)
            occurred, result = _battle_status(record, matchup, outcome)
            if occurred != "happened" or result not in POLL_RESULTS:
                abort(403, "Community voting is unavailable for this battle")
            existing = db.query(VaultBattleVote).filter_by(
                battle_key=battle_key, voter_hash=identity
            ).first()
            if existing:
                abort(409, "You have already voted in this battle")
            db.add(VaultBattleVote(battle_key=battle_key, voter_hash=identity, choice=choice))
            try:
                db.flush()
            except IntegrityError:
                abort(409, "You have already voted in this battle")
        flash("Your community vote was recorded. The official battle result is unchanged.", "battle")
        destination = url_for("lfa_year", year=2026) if slug == "litefeet-awards-battle-day-2026" else url_for("vault_archive_record", slug=slug)
        return redirect(destination + "#battle-" + battle_key[:12], code=303)

    @app.post("/admin/archive/records/<slug>/battles/<battle_key>/outcome",
              endpoint="vault_battle_outcome")
    @ns["admin_login_required"]
    def update_outcome(slug, battle_key):
        record = find_record(slug)
        with ns["SessionLocal"]() as db:
            added = db.get(VaultAddedBattle, battle_key)
            matchup = find_matchup(record, battle_key, [added] if added and added.event_slug == slug else [])
        expected = session.get("vault_archive_csrf")
        if not expected or not secrets.compare_digest(expected, request.form.get("csrf_token") or ""):
            abort(400, "Invalid editorial token")
        occurred = (request.form.get("occurred") or "").strip()
        result = (request.form.get("result") or "").strip()
        source_note = (request.form.get("source_note") or "").strip()
        if occurred not in OCCURRENCE or result not in RESULTS or len(source_note) > 500:
            abort(400, "Invalid outcome")
        if occurred != "happened" and result != "unknown":
            abort(400, "A result requires a confirmed occurrence")
        if result in ("a", "b", "tie", "youtube_decide") and len(matchup["contestants"]) != 2:
            abort(400, "This lineup needs two clear sides before recording a result")
        if (occurred not in ("unconfirmed", "scheduled") or result != "unknown") and len(source_note) < 5:
            abort(400, "Record the source for this editorial decision")
        now = datetime.utcnow()
        with ns["SessionLocal"].begin() as db:
            row = db.get(VaultBattleOutcome, battle_key)
            previous = dict(occurred=row.occurred, result=row.result,
                            source_note=row.source_note) if row else None
            if row:
                row.occurred, row.result, row.source_note, row.updated_at = (
                    occurred, result, source_note or None, now
                )
            else:
                db.add(VaultBattleOutcome(
                    battle_key=battle_key, event_slug=slug,
                    lineup_label=matchup["label"][:500], occurred=occurred,
                    result=result, source_note=source_note or None,
                    updated_at=now
                ))
            db.add(VaultBattleOutcomeHistory(
                battle_key=battle_key, event_slug=slug,
                previous_occurrence=previous["occurred"] if previous else None,
                previous_result=previous["result"] if previous else None,
                occurred=occurred, result=result,
                source_note=source_note or None, updated_at=now
            ))
        flash("Battle record updated with a preserved edit history.", "battle")
        return redirect(url_for("vault_archive_record", slug=slug) + "#battle-" + battle_key[:12], code=303)
