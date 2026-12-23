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


def test_hira_rolling_14_day_partition_covers_all_86_regions_without_gaps():
    from datetime import date, timedelta
    from sources.hira_pharmacy import get_hira_region_units, select_rolling_region_units

    all_units = get_hira_region_units()
    assert len(all_units) == 86

    base = date(2026, 12, 10)
    seen = []
    for offset in range(14):
        _, chunk = select_rolling_region_units(base + timedelta(days=offset), cycle_days=14)
        assert 6 <= len(chunk) <= 7
        seen.extend(chunk)

    assert len(seen) == 86
    assert set(seen) == set(all_units)


def test_d1_diff_upsert_skips_unchanged_and_writes_changed_or_new_rows():
    existing = {
        "id": "P1",
        "ykiho": "YK1",
        "name": "테스트약국",
        "sido": "서울",
        "sigungu": "강남구",
        "address": "서울 강남구 1",
        "road_address": "서울 강남구 테헤란로 1",
        "phone": "02-111-1111",
        "open_date": "2020-01-01",
        "mois_license_date": "2020-01-01",
        "mois_closed_date": None,
        "mois_detail_status_code": "13",
        "mois_detail_status_name": "영업중",
        "mois_data_updated_at": None,
        "hira_open_date": "2020-01-01",
        "hira_last_event_type": None,
        "hira_last_event_date": None,
        "longitude": 127.0276,
        "latitude": 37.4979,
        "business_status": "영업/정상",
        "business_status_code": "01",
        "has_ykiho": 1,
        "is_animal_pharmacy": 0,
        "is_herbal_pharmacy": 1,
        "is_cross_employed": 0,
        "pharmacist_count": 0,
        "herbal_pharmacist_count": 1,
        "hira_staff_fetched_at": None,
        "hira_staff_total_count": None,
        "hours_mon": "09:00-18:00",
        "hours_tue": None,
        "hours_wed": None,
        "hours_thu": None,
        "hours_fri": None,
        "hours_sat": None,
        "hours_sun": None,
        "hours_hol": None,
        "localdata_id": "P1",
        "nmc_id": "N1",
        "source": "both",
    }
    client = _FakeD1Client({"FROM pharmacies": [existing]})

    # 1. Identical row -> 0 SQL statements written
    unchanged_in = {**existing, "has_ykiho": True, "is_animal_pharmacy": False, "is_herbal_pharmacy": True, "is_cross_employed": False}
    d1_client.d1_upsert_pharmacies(client, [unchanged_in])
    assert client.batches == []

    # 2. Single-column change (phone) + 1 brand-new row -> writes both
    changed_in = {**unchanged_in, "phone": "02-999-9999"}
    new_in = {**unchanged_in, "id": "P2", "ykiho": "YK2", "name": "신규약국", "localdata_id": "P2"}
    d1_client.d1_upsert_pharmacies(client, [changed_in, new_in])
    joined = "\n".join(client.batches)
    assert "02-999-9999" in joined
    assert "'P2'" in joined


def test_audit_missing_ykiho_deterministic_rotation_covers_all_remainder():
    from datetime import date, timedelta
    import audit_missing_ykiho

    rows = [
        {"id": f"P{i:03d}", "mois_license_date": f"2026-01-{(i % 28) + 1:02d}"}
        for i in range(40)
    ]
    base = date(2026, 12, 10)
    day0 = audit_missing_ykiho._select_deterministic_audit_slice(rows, limit=10, rotating=True, today=base)
    day1 = audit_missing_ykiho._select_deterministic_audit_slice(rows, limit=10, rotating=True, today=base + timedelta(days=1))
    assert len(day0) == 10
    assert len(day1) == 10
    # First 5 (newest) stay stable; next 5 rotate
    assert [r["id"] for r in day0[:5]] == [r["id"] for r in day1[:5]]
    assert [r["id"] for r in day0[5:]] != [r["id"] for r in day1[5:]]
    # Over enough days, every remainder row is covered
    covered = set()
    for d in range(10):
        sl = audit_missing_ykiho._select_deterministic_audit_slice(rows, limit=10, rotating=True, today=base + timedelta(days=d))
        covered.update(r["id"] for r in sl)
    assert len(covered) == 40


def test_update_freshness_redacts_service_key():
    client = _FakeD1Client()
    supabase_loader.update_freshness(
        client,
        "mois_pharmacy_api",
        "2026-12-10",
        100,
        notes="429 for https://apis.data.go.kr/1741000/pharmacies/info?serviceKey=SECRET123&pageNo=1",
    )
    sql, params = client.executed[-1]
    assert "INSERT INTO data_freshness" in sql
    assert "SECRET123" not in params[4]
    assert "serviceKey=[REDACTED]" in params[4]


def test_sqlite_r2_client_roundtrip_and_public_bundle_exports(monkeypatch, tmp_path):
    import load.sqlite_r2_client as sqlite_r2

    stored = {}

    def fake_upload(bucket, key, data, content_type, cache_control=None, max_retries=3):
        stored[(bucket, key)] = (data, content_type)
        return len(data)

    def fake_download_opt(bucket, key, max_retries=3):
        item = stored.get((bucket, key))
        return item[0] if item else None

    monkeypatch.setenv("CF_API_TOKEN", "tok")
    monkeypatch.setenv("CF_ACCOUNT_ID", "acct")
    monkeypatch.setenv("STORAGE_BACKEND", "sqlite_r2")
    monkeypatch.setattr(r2_storage, "upload_r2_bytes", fake_upload)
    monkeypatch.setattr(r2_storage, "download_r2_bytes_optional", fake_download_opt)

    db_path1 = tmp_path / "master1.db"
    client = sqlite_r2.LocalSqliteR2Client(db_path=db_path1)
    assert isinstance(client, d1_client.D1Client)
    assert client.downloaded_from_r2 is False

    supabase_loader.upsert_pharmacies(
        client,
        [
            {
                "id": "P1",
                "ykiho": "YK1",
                "name": "테스트약국",
                "sido": "서울",
                "sigungu": "강남구",
                "address": "서울 강남구 1",
                "road_address": "서울 강남구 테헤란로 1",
                "phone": "02-111-1111",
                "open_date": "2020-01-01",
                "mois_license_date": "2020-01-01",
                "longitude": 127.0276,
                "latitude": 37.4979,
                "business_status": "영업/정상",
                "business_status_code": "01",
                "has_ykiho": True,
                "is_herbal_pharmacy": True,
                "herbal_pharmacist_count": 1,
                "hours_mon": "09:00-18:00",
                "nmc_id": "NMC1",
                "source": "both",
            }
        ],
    )
    # Upserting again without NMC hours preserves existing hours (no spurious wipe)
    supabase_loader.upsert_pharmacies(
        client,
        [
            {
                "id": "P1",
                "ykiho": "YK1",
                "name": "테스트약국",
                "sido": "서울",
                "sigungu": "강남구",
                "address": "서울 강남구 1",
                "road_address": "서울 강남구 테헤란로 1",
                "phone": "02-111-1111",
                "open_date": "2020-01-01",
                "mois_license_date": "2020-01-01",
                "longitude": 127.0276,
                "latitude": 37.4979,
                "business_status": "영업/정상",
                "business_status_code": "01",
                "has_ykiho": True,
                "is_herbal_pharmacy": True,
                "herbal_pharmacist_count": 1,
                "source": "both",
            }
        ],
    )
    row = client.query("SELECT hours_mon, nmc_id FROM pharmacies WHERE id = ?", ["P1"])[0]
    assert row["hours_mon"] == "09:00-18:00"
    assert row["nmc_id"] == "NMC1"

    supabase_loader.upsert_staff_lookup_result(
        client,
        {"id": "P1", "ykiho": "YK1", "name": "테스트약국"},
        [{"ykiho": "YK1", "staff_type_code": "072", "staff_type_name": "한약사", "staff_count": 1}],
        total_count=1,
        fetched_at="2026-12-17T00:00:00+00:00",
    )
    supabase_loader.update_freshness(client, "mois_pharmacy_api", "2026-12-17", 1)
    supabase_loader.log_sync(client, "daily", "2026-12-17T00:00:00+00:00", "success", pharmacy_count=1)

    markers_file = tmp_path / "markers.json"
    stats = sqlite_r2.export_public_r2_bundles(client, markers_output_path=markers_file)
    assert stats["catalog_count"] == 1
    assert stats["staff_ykiho_count"] == 1
    assert markers_file.exists()

    flushed = client.flush(close=True)
    assert flushed > 0

    # Verify fresh client downloads the persisted master DB from R2
    db_path2 = tmp_path / "master2.db"
    client2 = sqlite_r2.LocalSqliteR2Client(db_path=db_path2)
    assert client2.downloaded_from_r2 is True
    rows2 = client2.query("SELECT id, name, herbal_pharmacist_count FROM pharmacies")
    assert len(rows2) == 1
    assert rows2[0]["name"] == "테스트약국"
    assert rows2[0]["herbal_pharmacist_count"] == 1
    client2.close()

    # Verify exported public bundles are valid JSON / gzip JSON
    cat_raw, cat_ct = stored[("pharmacy-finder-public", "pharmacies-catalog.json.gz")]
    assert cat_ct == "application/gzip"
    cat_json = json.loads(gzip.decompress(cat_raw).decode("utf-8"))
    assert cat_json["count"] == 1
    assert cat_json["pharmacies"][0]["id"] == "P1"

    staff_raw, _ = stored[("pharmacy-finder-public", "staff-lookup.json.gz")]
    staff_json = json.loads(gzip.decompress(staff_raw).decode("utf-8"))
    assert staff_json["by_ykiho"]["YK1"]["r"] == [["072", "한약사", 1]]

    sync_raw, _ = stored[("pharmacy-finder-public", "sync-status.json")]
    sync_json = json.loads(sync_raw.decode("utf-8"))
    assert len(sync_json["freshness"]) == 1
    assert len(sync_json["syncLogs"]) == 1


def test_staff_history_records_only_real_transitions_and_backfills_archive(monkeypatch, tmp_path):
    import load.sqlite_r2_client as sqlite_r2
    from backfill_staff_history import extract_archive_transitions

    stored = {}
    monkeypatch.setenv("CF_API_TOKEN", "tok")
    monkeypatch.setenv("CF_ACCOUNT_ID", "acct")
    monkeypatch.setenv("STORAGE_BACKEND", "sqlite_r2")
    monkeypatch.setattr(
        r2_storage,
        "upload_r2_bytes",
        lambda bucket, key, data, content_type, cache_control=None, max_retries=3: (stored.__setitem__((bucket, key), data) or len(data)),
    )
    monkeypatch.setattr(r2_storage, "download_r2_bytes_optional", lambda b, k, max_retries=3: None)

    client = sqlite_r2.LocalSqliteR2Client(db_path=tmp_path / "hist.db")
    supabase_loader.upsert_pharmacies(
        client,
        [{
            "id": "P1", "ykiho": "YK1", "name": "이력약국",
            "sido": "서울", "sigungu": "강남구", "address": "서울", "road_address": "서울",
            "phone": "02-000-0000", "business_status": "영업/정상", "business_status_code": "01",
            "has_ykiho": True, "pharmacist_count": 0, "herbal_pharmacist_count": 0,
        }],
    )
    # 1. Initial lookup from uninitialized 0,0 -> 1,0 should NOT emit spurious change
    supabase_loader.upsert_staff_lookup_result(
        client,
        {"id": "P1", "ykiho": "YK1", "name": "이력약국"},
        [{"ykiho": "YK1", "staff_type_code": "071", "staff_type_name": "약사", "staff_count": 1}],
        total_count=1,
        fetched_at="2026-12-20T00:00:00+00:00",
    )
    assert client.query("SELECT * FROM pharmacy_staff_history") == []

    # 2. Subsequent real change 1,0 -> 2,1 MUST emit history + changelog
    supabase_loader.upsert_staff_lookup_result(
        client,
        {"id": "P1", "ykiho": "YK1", "name": "이력약국"},
        [
            {"ykiho": "YK1", "staff_type_code": "071", "staff_type_name": "약사", "staff_count": 2},
            {"ykiho": "YK1", "staff_type_code": "072", "staff_type_name": "한약사", "staff_count": 1},
        ],
        total_count=2,
        fetched_at="2026-12-21T00:00:00+00:00",
    )
    hist = client.query("SELECT * FROM pharmacy_staff_history WHERE ykiho = 'YK1'")
    assert len(hist) == 1
    assert (hist[0]["prev_pharmacist_count"], hist[0]["new_pharmacist_count"]) == (1, 2)
    assert (hist[0]["prev_herbal_pharmacist_count"], hist[0]["new_herbal_pharmacist_count"]) == (0, 1)

    stats = sqlite_r2.export_public_r2_bundles(
        client, include_markers=False, include_catalog=False, include_staff=False, include_sync_status=False, include_staff_history=True
    )
    assert stats["staff_history_events"] == 1
    parsed = json.loads(gzip.decompress(stored[("pharmacy-finder-public", "staff-history.json.gz")]).decode("utf-8"))
    assert parsed["by_ykiho"]["YK1"][0][:5] == ["2026-12-21T00:00:00+00:00", 1, 2, 0, 1]
    # 3. Updating staff to 0 (or removing a staff type) MUST clear stale raw/staff rows
    supabase_loader.upsert_staff_lookup_result(
        client,
        {"id": "P1", "ykiho": "YK1", "name": "이력약국"},
        [],
        total_count=0,
        fetched_at="2026-12-22T00:00:00+00:00",
    )
    assert client.query("SELECT * FROM hira_staff_lookup_raw WHERE ykiho = 'YK1'") == []
    assert client.query("SELECT * FROM pharmacy_staff WHERE ykiho = 'YK1'") == []

    # 4. Rotated ykiho replaces pharmacies.ykiho, clears old raw rows, and migrates history ykiho
    supabase_loader.upsert_staff_lookup_result(
        client,
        {"id": "P1", "ykiho": "YK1", "name": "이력약국"},
        [{"ykiho": "YK1_NEW", "staff_type_code": "072", "staff_type_name": "한약사", "staff_count": 1}],
        total_count=1,
        fetched_at="2026-12-23T00:00:00+00:00",
        new_ykiho="YK1_NEW",
    )
    p_after = client.query("SELECT ykiho, pharmacist_count, herbal_pharmacist_count FROM pharmacies WHERE id = 'P1'")[0]
    assert (p_after["ykiho"], p_after["pharmacist_count"], p_after["herbal_pharmacist_count"]) == ("YK1_NEW", 0, 1)
    assert client.query("SELECT * FROM pharmacy_staff_history WHERE ykiho = 'YK1'") == []
    assert len(client.query("SELECT * FROM pharmacy_staff_history WHERE ykiho = 'YK1_NEW'")) == 3

    client.close()

    # 3. Archive trigger reconstruction preserves untouched staff type when only one code updates
    archive_lines = [
        json.dumps({"id": 1, "ykiho": "YK2", "pharmacy_name": "아카이브약국", "staff_type_code": "071", "staff_count": 2, "data_period": "2025.6", "observed_at": "2026-05-15T00:00:00+00:00"}),
        json.dumps({"id": 2, "ykiho": "YK2", "pharmacy_name": "아카이브약국", "staff_type_code": "072", "staff_count": 1, "data_period": "2025.6", "observed_at": "2026-05-15T00:00:00+00:00"}),
        # Same count different period -> ignored
        json.dumps({"id": 3, "ykiho": "YK2", "pharmacy_name": "아카이브약국", "staff_type_code": "071", "staff_count": 2, "data_period": "on_demand", "observed_at": "2026-06-01T00:00:00+00:00"}),
        # Only 071 changes 2 -> 3 while 072 stays 1
        json.dumps({"id": 4, "ykiho": "YK2", "pharmacy_name": "아카이브약국", "staff_type_code": "071", "staff_count": 3, "data_period": "on_demand", "observed_at": "2026-07-01T00:00:00+00:00"}),
    ]
    evs = extract_archive_transitions(archive_lines, {"YK2": ("P2", "아카이브약국")})
    assert len(evs) == 1
    assert evs[0][3:7] == (2, 3, 1, 1)

    # 4. 2025.6 baseline comparison catches missed herbal->cross and pre-archive shifts
    from backfill_staff_history import extract_2025_baseline_transitions
    baseline_evs = extract_2025_baseline_transitions(
        {"YK2": (1, 1), "YK3": (0, 1), "YK4": (1, 0)},
        {
            "YK2": {"id": "P2", "name": "아카이브약국", "pharmacist_count": 3, "herbal_pharmacist_count": 1, "hira_staff_fetched_at": "2026-12-01T00:00:00+00:00"},
            "YK3": {"id": "P3", "name": "신규교차약국", "pharmacist_count": 1, "herbal_pharmacist_count": 1, "hira_staff_fetched_at": "2026-09-01T00:00:00+00:00"},
            "YK4": {"id": "P4", "name": "미조회약국", "pharmacist_count": 0, "herbal_pharmacist_count": 0, "hira_staff_fetched_at": None},
        },
        evs,
    )
    by_yk = {e[1]: e for e in baseline_evs}
    # YK2 changed 1->2 before archive's 2->3
    assert by_yk["YK2"][3:7] == (1, 2, 1, 1)
    # YK3 changed (0,1)->(1,1) with no archive event
    assert by_yk["YK3"][3:7] == (0, 1, 1, 1)
    # YK4 unqueried 0,0 is skipped (no false drop)
    assert "YK4" not in by_yk
