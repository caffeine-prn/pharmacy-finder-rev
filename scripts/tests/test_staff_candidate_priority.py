from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from load.d1_client import d1_fetch_staff_lookup_due_candidates
from load.supabase_loader import fetch_staff_lookup_due_candidates


class Query:
    def __init__(self, rows):
        self.rows = rows

    def select(self, columns):
        return self

    def eq(self, key, value):
        self.rows = [row for row in self.rows if row.get(key) == value]
        return self

    def order(self, key):
        self.rows = sorted(self.rows, key=lambda row: row.get(key, ''))
        return self

    def range(self, start, end):
        self.rows = self.rows[start:end + 1]
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows)


class Client:
    def __init__(self, pharmacies, raw=(), staff=()):
        self.tables = {'pharmacies': pharmacies, 'hira_staff_lookup_raw': list(raw), 'pharmacy_staff': list(staff)}

    def table(self, name):
        return Query(self.tables[name])


class FakeD1Client:
    def __init__(self, pharmacies, raw=(), staff=()):
        self.pharmacies = list(pharmacies)
        self.raw = list(raw)
        self.staff = list(staff)

    def query(self, sql, params=None):
        if 'FROM pharmacies' in sql:
            return list(self.pharmacies)
        if 'FROM hira_staff_lookup_raw' in sql:
            return list(self.raw)
        if 'FROM pharmacy_staff' in sql:
            return list(self.staff)
        return []


def pharmacy(ykiho, fetched=None, *, herbal=False, cross=False, herbal_count=0):
    return {
        'id': ykiho,
        'ykiho': ykiho,
        'has_ykiho': True,
        'hira_staff_fetched_at': fetched,
        'is_herbal_pharmacy': herbal,
        'is_cross_employed': cross,
        'herbal_pharmacist_count': herbal_count,
    }


def test_true_unseen_precedes_null_summary_with_raw_api_evidence():
    # Given a null summary with old API evidence and an actually unseen pharmacy.
    client = Client([pharmacy('a-seen'), pharmacy('z-unseen')], [{'ykiho': 'a-seen', 'fetched_at': '2020-01-01T00:00:00+00:00'}])
    # When selecting the next pharmacy.
    result = fetch_staff_lookup_due_candidates(client, 1)
    # Then only the truly unseen pharmacy receives first priority.
    assert [row['ykiho'] for row in result] == ['z-unseen']


def test_latest_raw_evidence_excludes_recently_queried_null_summary():
    # Given multiple raw staff rows with one recent lookup.
    recent = datetime.now(timezone.utc).isoformat()
    client = Client([pharmacy('seen')], [{'ykiho': 'seen', 'fetched_at': '2020-01-01T00:00:00+00:00'}, {'ykiho': 'seen', 'fetched_at': recent}])
    # When the daily cutoff applies, then no redundant query is selected.
    assert fetch_staff_lookup_due_candidates(client, 10) == []


def test_on_demand_staff_is_fallback_but_quarterly_staff_is_not_api_evidence():
    # Given an on-demand lookup and a quarterly-only pharmacy.
    client = Client([pharmacy('a-api'), pharmacy('z-quarterly')], staff=[{'ykiho': 'a-api', 'data_period': 'on_demand', 'updated_at': '2020-01-01T00:00:00+00:00'}, {'ykiho': 'z-quarterly', 'data_period': '2020Q1', 'updated_at': '2020-01-01T00:00:00+00:00'}])
    # When prioritizing unseen pharmacies, then quarterly data does not count as an API query.
    assert fetch_staff_lookup_due_candidates(client, 1)[0]['ykiho'] == 'z-quarterly'


def test_summary_timestamp_keeps_zero_result_lookup_out_of_unseen_priority():
    # Given successful zero-result summary and an older cached pharmacy.
    client = Client([pharmacy('a-zero', '2022-01-01T00:00:00+00:00'), pharmacy('z-older')], [{'ykiho': 'z-older', 'fetched_at': '2021-01-01T00:00:00+00:00'}])
    # When sorting due lookups, then effective lookup age determines priority.
    assert [row['ykiho'] for row in fetch_staff_lookup_due_candidates(client, 10)] == ['z-older', 'a-zero']


def test_three_tier_priority_orders_unseen_then_herbal_due_then_general_due():
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(days=3)).isoformat()
    due_herbal_newer = (now - timedelta(days=20)).isoformat()
    due_cross_older = (now - timedelta(days=25)).isoformat()
    due_general_oldest = (now - timedelta(days=60)).isoformat()
    rows = [
        pharmacy('general-oldest', due_general_oldest),
        pharmacy('herbal-recent', recent, herbal=True),
        pharmacy('herbal-due', due_herbal_newer, herbal=True),
        pharmacy('cross-due', due_cross_older, cross=True),
        pharmacy('new-unseen', None),
    ]
    supa_result = fetch_staff_lookup_due_candidates(Client(rows), limit=10, refresh_days=14)
    assert [r['ykiho'] for r in supa_result] == [
        'new-unseen',
        'cross-due',
        'herbal-due',
        'general-oldest',
    ]

    d1_rows = [
        {
            **r,
            'has_ykiho': 1,
            'is_herbal_pharmacy': 1 if r['is_herbal_pharmacy'] else 0,
            'is_cross_employed': 1 if r['is_cross_employed'] else 0,
            'business_status': '영업중',
            'mois_closed_date': None,
        }
        for r in rows
    ]
    d1_result = d1_fetch_staff_lookup_due_candidates(FakeD1Client(d1_rows), limit=10, refresh_days=14)
    assert [r['ykiho'] for r in d1_result] == [
        'new-unseen',
        'cross-due',
        'herbal-due',
        'general-oldest',
    ]


def test_herbal_refresh_days_rechecks_herbal_sooner_than_general():
    now = datetime.now(timezone.utc)
    six_days_ago = (now - timedelta(days=6)).isoformat()
    two_days_ago = (now - timedelta(days=2)).isoformat()
    rows = [
        pharmacy('general-6d', six_days_ago),
        pharmacy('herbal-6d', six_days_ago, herbal=True),
        pharmacy('cross-6d', six_days_ago, cross=True),
        pharmacy('herbal-2d', two_days_ago, herbal=True),
    ]
    supa_result = fetch_staff_lookup_due_candidates(
        Client(rows), limit=10, refresh_days=14, herbal_refresh_days=5
    )
    assert [r['ykiho'] for r in supa_result] == ['cross-6d', 'herbal-6d']

    d1_rows = [
        {
            **r,
            'has_ykiho': 1,
            'is_herbal_pharmacy': 1 if r['is_herbal_pharmacy'] else 0,
            'is_cross_employed': 1 if r['is_cross_employed'] else 0,
            'business_status': '영업중',
            'mois_closed_date': None,
        }
        for r in rows
    ]
    d1_result = d1_fetch_staff_lookup_due_candidates(
        FakeD1Client(d1_rows), limit=10, refresh_days=14, herbal_refresh_days=5
    )
    assert [r['ykiho'] for r in d1_result] == ['cross-6d', 'herbal-6d']
