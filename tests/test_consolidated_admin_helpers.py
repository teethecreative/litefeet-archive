"""Regression coverage for consolidated administration helpers."""
import pytest
from dca_rebuild.models import (
    DCAEdition, DCACategory, DCACategorySuggestionSubmission,
    DCAReturnCategoryVote,
)


@pytest.mark.parametrize("changes, expected", [
    ({"year": "bad"}, "Choose a valid year."),
    ({"year": "2022"}, "Choose a valid year."),
    ({"record_type": "invalid"}, "Choose a valid record type."),
    ({"category_name": " "}, "Category/Honor and Person are required."),
    ({"person_name": ""}, "Category/Honor and Person are required."),
])
def test_shared_lfa_form_validation(website, changes, expected):
    from dca_rebuild.app import _lfa_record_form_values
    form = dict(year="2026", record_type="award_winner",
                category_name="Test category", person_name="Test person")
    form.update(changes)
    assert _lfa_record_form_values(form) == (None, expected)


def test_shared_lfa_form_normalization(website):
    from dca_rebuild.app import _lfa_record_form_values
    values, error = _lfa_record_form_values(dict(
        year=" 2026 ", record_type=" award_winner ",
        category_name=" Test category ", person_name=" Test person ",
        team_name=" ", additional_details=" note ", source_information=""))
    assert error is None
    assert values == dict(year=2026, record_type="award_winner",
                          category_name="Test category", person_name="Test person",
                          team_name=None, additional_details="note", source_information=None)


def test_grouped_round1_counts_preserve_zeroes_and_edition_scope(website, database):
    from dca_rebuild.app import _round1_category_summary
    with database[1].begin() as db:
        historical = DCAEdition(year=2023, title="Historical", phase="archived")
        db.add(historical)
        db.flush()
        categories = [
            DCACategory(edition_id=historical.id, name=name, normalized_name=name.lower(),
                        source_type="new", status="official")
            for name in ("Alpha", "Beta")
        ]
        db.add_all(categories)
        db.flush()
        edition_id = database[2]
        for i, (scope, vote) in enumerate([(edition_id, True), (edition_id, True),
                                           (edition_id, False), (historical.id, True)]):
            submission = DCACategorySuggestionSubmission(
                edition_id=scope, email_hash=f"test-{i}", category_count_preference="all")
            db.add(submission)
            db.flush()
            db.add(DCAReturnCategoryVote(submission_id=submission.id,
                                         category_id=categories[0].id, bring_back=vote))
        db.flush()
        _, rows, methods, labels = _round1_category_summary(
            db, edition_id, historical.id, 3, include_details=True)
        assert [(r["name"], r["yes"], r["no"]) for r in rows] == [
            ("Alpha", 2, 1), ("Beta", 0, 0)]
        assert rows[0]["id"] == categories[0].id
        assert methods == {"all": 3}
        assert labels["threshold"] == "Threshold: 3 Votes"
