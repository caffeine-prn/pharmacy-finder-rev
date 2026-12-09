"""Regression tests for daily sync integrity guards and HIRA outage recovery."""
from pathlib import Path
from unittest.mock import Mock

import pytest

import sync_daily
from sources.hira_pharmacy import load_hira_snapshot_csv


def _sample_localdata():
    return [
        {
            "id": "PHM1",
            "name": "한약사랑약국",
            "sido": "서울",
            "sigungu": "강남구",
            "address": "서울특별시 강남구 테헤란로 1",
            "road_address": "서울특별시 강남구 테헤란로 1",
            "phone": "02-111-1111",
            "longitude": 127.0276,
            "latitude": 37.4979,
            "business_status": "영업/정상",
            "business_status_code": "01",
        },
        {
            "id": "PHM2",
            "name": "일반행복약국",
            "sido": "서울",
            "sigungu": "강남구",
            "address": "서울특별시 강남구 테헤란로 2",
            "road_address": "서울특별시 강남구 테헤란로 2",
            "phone": "02-222-2222",
            "longitude": 127.0286,
            "latitude": 37.4989,
            "business_status": "영업/정상",
            "business_status_code": "01",
        },
    ]


def test_hira_api_failure_aborts_before_db_and_markers_write(monkeypatch, tmp_path):
    markers_path = tmp_path / "markers.json"
    markers_path.write_text('{"keep":"existing"}', encoding="utf-8")
    monkeypatch.setenv("DRUG_API_KEY", "test-key")
    monkeypatch.setenv("MARKERS_JSON_PATH", str(markers_path))
    monkeypatch.setenv("HIRA_ALLOW_SNAPSHOT_FALLBACK", "false")
    monkeypatch.setenv("MIN_HIRA_PHARMACIES", "2")

    monkeypatch.setattr(
        sync_daily,
        "_load_mois_or_localdata",
        Mock(return_value=(_sample_localdata(), [], [], ["mois_api"])),
    )
    monkeypatch.setattr(sync_daily, "convert_batch", Mock())
    monkeypatch.setattr(
        sync_daily,
        "fetch_all_hira_pharmacies",
        Mock(side_effect=RuntimeError("HTTP Error 504: Gateway Timeout")),
    )
    client = Mock()
    monkeypatch.setattr(sync_daily, "get_client", Mock(return_value=client))
    detect = Mock()
    upsert = Mock()
    gen_markers = Mock()
    log_sync_mock = Mock()
    monkeypatch.setattr(sync_daily, "detect_changes", detect)
    monkeypatch.setattr(sync_daily, "upsert_pharmacies", upsert)
    monkeypatch.setattr(sync_daily, "generate_markers_json", gen_markers)
    monkeypatch.setattr(sync_daily, "log_sync", log_sync_mock)

    exit_code = sync_daily.main()

    assert exit_code == 1
    assert detect.call_count == 0
    assert upsert.call_count == 0
    assert gen_markers.call_count == 0
    assert markers_path.read_text(encoding="utf-8") == '{"keep":"existing"}'
    assert log_sync_mock.call_count == 1
    assert log_sync_mock.call_args.args[3] == "failed"
    assert log_sync_mock.call_args.kwargs["metadata"]["aborted_by_guard"] is True


def test_herbal_count_drop_aborts_before_db_and_markers_write(monkeypatch, tmp_path):
    markers_path = tmp_path / "markers.json"
    markers_path.write_text('{"keep":"existing"}', encoding="utf-8")
    monkeypatch.setenv("DRUG_API_KEY", "test-key")
    monkeypatch.setenv("MARKERS_JSON_PATH", str(markers_path))
    monkeypatch.setenv("MIN_HIRA_PHARMACIES", "2")
    monkeypatch.setenv("MIN_HIRA_MATCH_RATIO", "0.5")
    monkeypatch.setenv("MIN_HERBAL_PHARMACIES", "1")
    monkeypatch.setenv("STAFF_XLSX_PATH", str(tmp_path / "missing.xlsx"))

    hira_rows = [
        {
            "ykiho": "YK1",
            "name": "한약사랑약국",
            "sido": "서울",
            "sigungu": "강남구",
            "address": "서울특별시 강남구 테헤란로 1",
            "longitude": 127.0276,
            "latitude": 37.4979,
        },
        {
            "ykiho": "YK2",
            "name": "일반행복약국",
            "sido": "서울",
            "sigungu": "강남구",
            "address": "서울특별시 강남구 테헤란로 2",
            "longitude": 127.0286,
            "latitude": 37.4989,
        },
    ]
    monkeypatch.setattr(
        sync_daily,
        "_load_mois_or_localdata",
        Mock(return_value=(_sample_localdata(), [], [], ["mois_api"])),
    )
    monkeypatch.setattr(sync_daily, "convert_batch", Mock())
    monkeypatch.setattr(sync_daily, "fetch_all_hira_pharmacies", Mock(return_value=hira_rows))
    monkeypatch.setattr(sync_daily, "fetch_hira_opclo_events", Mock(return_value=[]))
    monkeypatch.setattr(sync_daily, "fetch_all_nmc_pharmacies", Mock(return_value=[]))
    monkeypatch.setattr(sync_daily, "get_client", Mock(return_value=Mock()))
    monkeypatch.setattr(sync_daily, "fetch_pharmacy_staff_map", Mock(return_value={}))
    upsert = Mock()
    gen_markers = Mock()
    log_sync_mock = Mock()
    monkeypatch.setattr(sync_daily, "upsert_pharmacies", upsert)
    monkeypatch.setattr(sync_daily, "generate_markers_json", gen_markers)
    monkeypatch.setattr(sync_daily, "log_sync", log_sync_mock)

    exit_code = sync_daily.main()

    assert exit_code == 1
    assert upsert.call_count == 0
    assert gen_markers.call_count == 0
    assert markers_path.read_text(encoding="utf-8") == '{"keep":"existing"}'
    assert log_sync_mock.call_args.args[3] == "failed"


def test_snapshot_fallback_recovers_herbal_from_csv_and_db_staff(monkeypatch, tmp_path):
    csv_path = tmp_path / "hira.csv"
    csv_path.write_text(
        "암호화요양기호,요양기관명,종별코드,종별코드명,시도코드,시도코드명,시군구코드,시군구코드명,읍면동,우편번호,주소,전화번호,개설일자,좌표(X),좌표(Y)\n"
        "YK1,한약사랑약국,81,약국,110000,서울,110001,강남구,역삼동,06000,서울특별시 강남구 테헤란로 1,02-111-1111,2020-01-01,127.0276,37.4979\n"
        "YK2,일반행복약국,81,약국,110000,서울,110001,강남구,역삼동,06000,서울특별시 강남구 테헤란로 2,02-222-2222,2020-01-02,127.0286,37.4989\n",
        encoding="utf-8-sig",
    )
    loaded = load_hira_snapshot_csv(str(csv_path))
    assert len(loaded) == 2
    assert loaded[0]["ykiho"] == "YK1"

    markers_path = tmp_path / "markers.json"
    monkeypatch.setenv("DRUG_API_KEY", "test-key")
    monkeypatch.setenv("MARKERS_JSON_PATH", str(markers_path))
    monkeypatch.setenv("HIRA_ALLOW_SNAPSHOT_FALLBACK", "true")
    monkeypatch.setenv("HIRA_SNAPSHOT_CSV_PATH", str(csv_path))
    monkeypatch.setenv("MIN_HIRA_PHARMACIES", "2")
    monkeypatch.setenv("MIN_HIRA_MATCH_RATIO", "0.8")
    monkeypatch.setenv("MIN_HERBAL_PHARMACIES", "1")
    monkeypatch.setenv("STAFF_XLSX_PATH", str(tmp_path / "missing.xlsx"))
    monkeypatch.setenv("STAFF_LOOKUP_ENABLED", "false")

    monkeypatch.setattr(
        sync_daily,
        "_load_mois_or_localdata",
        Mock(return_value=(_sample_localdata(), [], [], ["mois_api"])),
    )
    monkeypatch.setattr(sync_daily, "convert_batch", Mock())
    monkeypatch.setattr(
        sync_daily,
        "fetch_all_hira_pharmacies",
        Mock(side_effect=RuntimeError("ResourceLimitException")),
    )
    monkeypatch.setattr(sync_daily, "fetch_hira_opclo_events", Mock(return_value=[]))
    monkeypatch.setattr(sync_daily, "fetch_all_nmc_pharmacies", Mock(return_value=[]))
    monkeypatch.setattr(sync_daily, "get_client", Mock(return_value=Mock()))
    monkeypatch.setattr(sync_daily, "fetch_hira_opclo_open_candidates", Mock(return_value=[]))
    monkeypatch.setattr(
        sync_daily,
        "fetch_pharmacy_staff_map",
        Mock(
            return_value={
                "YK1": {
                    "pharmacist": 0,
                    "herbal_pharmacist": 1,
                    "hira_staff_fetched_at": "2026-11-01T00:00:00+00:00",
                },
                "YK2": {
                    "pharmacist": 2,
                    "herbal_pharmacist": 0,
                    "hira_staff_fetched_at": None,
                },
            }
        ),
    )
    monkeypatch.setattr(
        sync_daily,
        "detect_changes",
        Mock(return_value={"new_count": 0, "closed_count": 0, "changed_count": 1}),
    )
    captured_rows = []

    def fake_upsert(_client, rows):
        captured_rows.extend(rows)
        return len(rows)

    monkeypatch.setattr(sync_daily, "upsert_pharmacies", fake_upsert)
    monkeypatch.setattr(sync_daily, "fetch_staff_lookup_updates", Mock(return_value={}))
    monkeypatch.setattr(sync_daily, "update_freshness", Mock())
    monkeypatch.setattr(sync_daily, "log_sync", Mock())
    monkeypatch.setattr(
        sync_daily,
        "fetch_active_pharmacies_for_markers",
        Mock(side_effect=lambda _client: captured_rows),
    )

    exit_code = sync_daily.main()

    assert exit_code == 0
    by_id = {r["id"]: r for r in captured_rows}
    assert by_id["PHM1"]["ykiho"] == "YK1"
    assert by_id["PHM1"]["is_herbal_pharmacy"] is True
    assert by_id["PHM1"]["herbal_pharmacist_count"] == 1
    assert by_id["PHM1"]["hira_staff_fetched_at"] == "2026-11-01T00:00:00+00:00"
    assert by_id["PHM2"]["is_herbal_pharmacy"] is False
    assert markers_path.exists()


def test_workflow_blocks_markers_deploy_on_sync_failure():
    workflow_text = (
        Path(__file__).resolve().parents[2] / ".github" / "workflows" / "sync-daily.yml"
    ).read_text(encoding="utf-8")
    assert "steps.daily_sync.outputs.exit_code == '0'" in workflow_text
    assert "git checkout -- frontend/public/markers.json" in workflow_text
    assert "deploy_needed=false" in workflow_text
    assert "steps.commit_data.outputs.deploy_needed == 'true'" in workflow_text


def test_mois_falls_back_to_supabase_cache_when_api_and_zip_fail(monkeypatch):
    monkeypatch.setenv("MOIS_USE_DB_CACHE", "false")
    monkeypatch.setattr(
        sync_daily,
        "fetch_mois_records",
        Mock(side_effect=RuntimeError("429 Too Many Requests")),
    )
    monkeypatch.setattr(
        sync_daily,
        "download_and_parse_pharmacy",
        Mock(side_effect=RuntimeError("Download failed: HTTP 000")),
    )
    monkeypatch.setattr(sync_daily, "get_client", Mock(return_value=Mock()))
    monkeypatch.setattr(
        sync_daily,
        "fetch_mois_cached_records",
        Mock(return_value=(_sample_localdata(), [])),
    )

    pharmacies, animals, raw_rows, notes = sync_daily._load_mois_or_localdata("test-key")
    assert len(pharmacies) == 2
    assert animals == []
    assert raw_rows == []
    assert any("mois_db_cache_fallback" in n for n in notes)


def test_duplicate_hira_ykiho_pages_trigger_integrity_guard(monkeypatch, tmp_path):
    markers_path = tmp_path / "markers.json"
    markers_path.write_text('{"keep":"existing"}', encoding="utf-8")
    monkeypatch.setenv("DRUG_API_KEY", "test-key")
    monkeypatch.setenv("MARKERS_JSON_PATH", str(markers_path))
    monkeypatch.setenv("MIN_HIRA_PHARMACIES", "2")
    monkeypatch.setenv("HIRA_ALLOW_SNAPSHOT_FALLBACK", "false")

    # 2 raw rows, but only 1 unique ykiho (simulates HIRA Oracle paging drift)
    dup_hira = [
        {"ykiho": "YK1", "name": "한약사랑약국", "sido": "서울", "sigungu": "강남구", "address": "서울특별시 강남구 테헤란로 1"},
        {"ykiho": "YK1", "name": "한약사랑약국", "sido": "서울", "sigungu": "강남구", "address": "서울특별시 강남구 테헤란로 1"},
    ]
    monkeypatch.setattr(
        sync_daily,
        "_load_mois_or_localdata",
        Mock(return_value=(_sample_localdata(), [], [], ["mois_api"])),
    )
    monkeypatch.setattr(sync_daily, "convert_batch", Mock())
    monkeypatch.setattr(sync_daily, "fetch_all_hira_pharmacies", Mock(return_value=dup_hira))
    monkeypatch.setattr(sync_daily, "get_client", Mock(return_value=Mock()))
    upsert = Mock()
    monkeypatch.setattr(sync_daily, "upsert_pharmacies", upsert)
    monkeypatch.setattr(sync_daily, "log_sync", Mock())

    exit_code = sync_daily.main()

    assert exit_code == 1
    assert upsert.call_count == 0
    assert markers_path.read_text(encoding="utf-8") == '{"keep":"existing"}'
