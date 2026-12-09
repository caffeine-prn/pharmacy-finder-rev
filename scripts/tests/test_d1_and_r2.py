"""Unit tests for Cloudflare D1 client dispatch and R2 storage helpers."""
import gzip
import json
from unittest.mock import Mock

import load.d1_client as d1_client
import load.r2_storage as r2_storage
import load.supabase_loader as supabase_loader


class _FakeD1Client(d1_client.D1Client):
    def __init__(self, rows_by_fragment=None):
        self.account_id = "acct"
        self.api_token = "tok"
        self.database_id = "db"
        self.url = "https://example.invalid"
        self.rows_by_fragment = rows_by_fragment or {}
        self.executed = []
        self.batches = []

    def query(self, sql, params=None):
        self.executed.append((sql, params))
        for frag, rows in self.rows_by_fragment.items():
            if frag in sql:
                return [dict(r) for r in rows]
        return []

    def execute(self, sql, params=None, max_retries=3):
        self.executed.append((sql, params))
        return {"results": [], "meta": {"changes": 3}}

    def execute_statements(self, statements):
        self.batches.extend(statements)
        return len(statements)


def test_get_client_returns_d1_when_cf_env_set(monkeypatch):
    monkeypatch.setenv("CF_ACCOUNT_ID", "acct-1")
    monkeypatch.setenv("CF_API_TOKEN", "tok-1")
    monkeypatch.setenv("CF_D1_DATABASE_ID", "db-1")
    client = supabase_loader.get_client()
    assert isinstance(client, d1_client.D1Client)
    assert client.database_id == "db-1"


def test_d1_detect_changes_skips_false_staff_diff_and_guards_mass_changes():
    client = _FakeD1Client({
        "FROM pharmacies": [
            {
                "id": "P_ONDEMAND",
                "name": "온디맨드약국",
                "pharmacist_count": 2,
                "herbal_pharmacist_count": 1,
                "hira_staff_fetched_at": "2026-12-01T00:00:00+00:00",
                "is_animal_pharmacy": 0,
                "business_status": "영업/정상",
                "business_status_code": "01",
                "mois_closed_date": None,
            },
            {
                "id": "P_CLOSE",
                "name": "폐업약국",
                "pharmacist_count": 1,
                "herbal_pharmacist_count": 0,
                "hira_staff_fetched_at": None,
                "is_animal_pharmacy": 0,
                "business_status": "영업/정상",
                "business_status_code": "01",
                "mois_closed_date": None,
            },
        ]
    })

    stats = supabase_loader.detect_changes(
        client,
        [
            {
                "id": "P_ONDEMAND",
                "name": "온디맨드약국",
                "pharmacist_count": 1,
                "herbal_pharmacist_count": 0,
                "hira_staff_fetched_at": None,
                "is_animal_pharmacy": False,
            },
            {
                "id": "P_NEW",
                "name": "신규약국",
                "pharmacist_count": 1,
                "herbal_pharmacist_count": 0,
            },
        ],
    )
    assert stats == {
        "new_count": 1,
        "closed_count": 1,
        "changed_count": 0,
        "changed_changelog_skipped": False,
    }
    sql_joined = "\n".join(client.batches)
    assert "'opened'" in sql_joined
    assert "'closed'" in sql_joined
    assert "'staff_changed'" not in sql_joined
    assert "UPDATE pharmacies SET business_status='폐업'" in sql_joined


def test_d1_prune_old_changelog_targets_only_staff_and_info():
    client = _FakeD1Client()
    deleted = supabase_loader.prune_old_changelog(client, retention_days=90)
    assert deleted == 3
    sql, params = client.executed[-1]
    assert "DELETE FROM pharmacy_changelog" in sql
    assert "'staff_changed', 'info_changed'" in sql
    assert len(params) == 1


def test_r2_mois_snapshot_roundtrip(monkeypatch):
    stored = {}

    def fake_upload(bucket, key, data, content_type, cache_control=None, max_retries=3):
        stored[(bucket, key)] = (data, content_type)
        return len(data)

    def fake_download(bucket, key, max_retries=3):
        return stored[(bucket, key)][0]

    monkeypatch.setenv("CF_API_TOKEN", "tok")
    monkeypatch.setenv("CF_ACCOUNT_ID", "acct")
    monkeypatch.setattr(r2_storage, "upload_r2_bytes", fake_upload)
    monkeypatch.setattr(r2_storage, "download_r2_bytes", fake_download)

    rows = [{"source": "pharmacy", "mng_no": "M1", "status_code": "01", "raw": {"BPLC_NM": "테스트약국"}}]
    count = r2_storage.upload_mois_raw_snapshot(rows)
    assert count == 1
    loaded = r2_storage.download_mois_raw_snapshot()
    assert loaded == rows
