from datetime import date
import time

from dca_rebuild.calendar_holidays import us_holidays, holidays_near
from dca_rebuild.calendar_birthdays import CalendarBirthday
from dca_rebuild.upcoming_calendar import upcoming_calendar


def test_federal_dates_and_cross_year_observance():
    holidays = us_holidays(2027)
    assert any(h['date'] == date(2027, 1, 18) and 'King' in h['name'] for h in holidays)
    assert any(h['date'] == date(2027, 6, 18) and h['observed'] and 'Juneteenth' in h['name'] for h in holidays)
    assert any(h['date'] == date(2027, 12, 31) and h['observed'] and 'New Year' in h['name'] for h in holidays)
    assert any(h['date'] == date(2027, 6, 19) and not h['observed'] and 'Juneteenth' in h['name'] for h in holidays)
    assert any(h['date'] == date(2027, 3, 28) and h['kind'] == 'US observance' for h in holidays)
    assert any('New Year' in h['name'] for h in holidays_near(date(2027, 12, 26)))


def test_weekly_session_notice_only_near_holiday(database):
    result = upcoming_calendar(today=date(2027, 11, 24), window_days=8, session_factory=database[1])
    weekly = [e for e in result['events'] if e.get('recurrence_rule') == 'weekly']
    assert any(e.get('holiday_notice') for e in weekly if e['date'] == '2027-11-24')
    assert all(not e.get('holiday_notice') for e in weekly if e['date'] == '2027-11-29')


def test_birthday_opt_in_edit_remove_and_public_calendar(website, database):
    client = website.test_client()
    assert client.get('/calendar/birthday').status_code == 303
    with client.session_transaction() as session:
        session['lf9e_verified_hash'] = 'a' * 64
        session['lf9e_verified_at'] = int(time.time())
    assert client.get('/calendar/birthday').status_code == 200
    with client.session_transaction() as session:
        token = session['lfv_verify_csrf']
    data = dict(action='save', csrf_token=token, display_name='Tee', month='5', day='17')
    assert client.post('/calendar/birthday', data=data).status_code == 400
    assert client.post('/calendar/birthday', data=dict(data, consent='yes', day='32')).status_code == 400
    assert client.post('/calendar/birthday', data=dict(data, consent='yes')).status_code == 303
    public = website.test_client().get('/calendar?date=2027-05-01').get_data(as_text=True)
    assert 'Tee’s birthday' in public
    assert 'a' * 64 not in public
    assert client.post('/calendar/birthday', data=dict(data, consent='yes', month='2', day='29')).status_code == 303
    assert 'Tee’s birthday' not in website.test_client().get('/calendar?date=2027-02-01').get_data(as_text=True)
    assert 'Tee’s birthday' in website.test_client().get('/calendar?date=2028-02-01').get_data(as_text=True)
    assert client.post('/calendar/birthday', data=dict(action='remove', csrf_token=token)).status_code == 303
    with database[1]() as db:
        assert db.query(CalendarBirthday).count() == 0


def test_calendar_and_session_detail_show_holiday_notice(website):
    client = website.test_client()
    html = client.get('/calendar?date=2027-11-01').get_data(as_text=True)
    assert 'Thanksgiving Day' in html
    assert 'Holiday scheduling may affect this session' in html
    detail = client.get('/calendar/events/2027-11-24/let-s-lab-at-the-arc')
    assert detail.status_code in (200, 301)
    detail = client.get('/calendar/events/2027-11-24/let-s-lab-at-the-arc', follow_redirects=True)
    assert 'contact the organizer' in detail.get_data(as_text=True)


def test_holiday_notice_window_is_seven_days_before_through_holiday():
    def thanksgiving_on(day):
        return any(h['name'] == 'Thanksgiving Day' for h in holidays_near(day))

    assert not thanksgiving_on(date(2027, 11, 17))
    assert thanksgiving_on(date(2027, 11, 18))
    assert thanksgiving_on(date(2027, 11, 25))
    assert not thanksgiving_on(date(2027, 11, 26))
