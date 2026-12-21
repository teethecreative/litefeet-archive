from datetime import date

from dca_rebuild.models import VaultGatheringSubmission
from dca_rebuild.timeline_catalog import special_event_entries


def test_timeline_includes_one_off_events_without_weekly_sessions(database):
    with database[1].begin() as db:
        db.add_all([
            VaultGatheringSubmission(title="Special Battle", gathering_type="battle",
                start_date="2026-12-19", recurrence_rule="none", status="approved",
                hosts="HypeItUpTV"),
            VaultGatheringSubmission(title="Weekly Lab", gathering_type="lab",
                start_date="2026-12-19", recurrence_rule="weekly", status="approved"),
            VaultGatheringSubmission(title="Private Draft", gathering_type="battle",
                start_date="2026-12-19", recurrence_rule="none", status="pending"),
        ])
    events = special_event_entries(database[1], today=date(2026, 12, 21))
    titles = {event["title"] for event in events}
    assert "Special Battle" in titles
    assert "Weekly Lab" not in titles
    assert "Private Draft" not in titles
    assert any("Arte Gera Lite" in title for title in titles)
