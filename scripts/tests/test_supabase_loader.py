from load.supabase_loader import (
    _parse_timestamp,
    detect_changes,
    prune_old_changelog,
    upsert_mois_raw,
    upsert_pharmacies,
    upsert_staff,
)


class _ExecuteResult:
    data = []


class _Query:
    def __init__(self, table_name, calls):
        self.table_name = table_name
        self.calls = calls
        self.data = []

    def select(self, columns):
        self.columns = columns
        return self

    def range(self, start, end):
        self.calls.append((self.table_name, "select", start, end))
        self.data = [{"id": "existing-localdata-id", "ykiho": "Y1"}]
        return self

    def in_(self, column, values):
        self.calls.append((self.table_name, "select", column, values))
        self.data = [
            {"id": "existing-localdata-id", "ykiho": "Y1"}
            for value in values
            if value == "Y1"
        ]
        return self

    def upsert(self, rows, on_conflict):
        self.calls.append((self.table_name, rows, on_conflict))
        return self

    def insert(self, rows):
        self.calls.append((self.table_name, "insert", rows))
        return self

    def update(self, patch):
        self.calls.append((self.table_name, "update", patch))
        return self

    def execute(self):
        return self


class _DetectQuery:
    def __init__(self, table_name, client):
        self.table_name = table_name
        self.client = client
        self.data = []

    def select(self, _columns):
        return self

    def range(self, start, _end):
        self.data = self.client.existing if start == 0 else []
        return self

    def insert(self, rows):
        self.client.calls.append((self.table_name, "insert", rows))
        return self

    def update(self, patch):
        self.client.calls.append((self.table_name, "update", patch))
        return self

    def in_(self, column, values):
        self.client.calls.append((self.table_name, "in", column, values))
        return self

    def execute(self):
        return self


class _Client:
    def __init__(self):
        self.calls = []

    def table(self, table_name):
        return _Query(table_name, self.calls)


class _DetectClient:
    def __init__(self, existing):
        self.existing = existing
        self.calls = []

    def table(self, table_name):
        return _DetectQuery(table_name, self)


def test_upsert_mois_raw_batches_source_rows():
    client = _Client()
    rows = [
        {"source": "pharmacy", "mng_no": "P1", "raw": {"MNG_NO": "P1"}},
        {"source": "pharmacy", "mng_no": "P2", "raw": {"MNG_NO": "P2"}},
        {"source": "pharmacy", "mng_no": "P3", "raw": {"MNG_NO": "P3"}},
    ]

    count = upsert_mois_raw(client, rows, batch_size=2)

    assert count == 3
    assert client.calls[0][0] == "mois_facility_raw"
    assert client.calls[0][2] == "source,mng_no"
    assert [row["mng_no"] for row in client.calls[0][1]] == ["P1", "P2"]
    assert [row["mng_no"] for row in client.calls[1][1]] == ["P3"]


def test_upsert_mois_raw_dedupes_composite_conflict_key():
    client = _Client()
    rows = [
        {"source": "pharmacy", "mng_no": "P1", "raw": {"old": True}},
        {"source": "pharmacy", "mng_no": "P1", "raw": {"new": True}},
        {"source": "animal", "mng_no": "P1", "raw": {"animal": True}},
    ]

    count = upsert_mois_raw(client, rows, batch_size=500)

    assert count == 2
    upsert_call = client.calls[0]
    assert upsert_call[0] == "mois_facility_raw"
    assert upsert_call[2] == "source,mng_no"
    assert [(row["source"], row["mng_no"]) for row in upsert_call[1]] == [
        ("pharmacy", "P1"),
        ("animal", "P1"),
    ]
    assert upsert_call[1][0]["raw"] == {"new": True}


def test_upsert_hira_opclo_raw_dedupes_composite_conflict_key():
    client = _Client()
    rows = [
        {"ykiho": "Y1", "event_type": "개업", "event_date": "20260501", "name": "이전"},
        {"ykiho": "Y1", "event_type": "개업", "event_date": "20260501", "name": "최신"},
        {"ykiho": "Y1", "event_type": "휴업", "event_date": "20260501", "name": "휴업"},
    ]

    from load.supabase_loader import upsert_hira_opclo_raw

    count = upsert_hira_opclo_raw(client, rows, batch_size=500)

    assert count == 2
    upsert_call = client.calls[0]
    assert upsert_call[0] == "hira_opclo_raw"
    assert upsert_call[2] == "ykiho,event_type,event_date"
    assert [(row["ykiho"], row["event_type"], row["event_date"]) for row in upsert_call[1]] == [
        ("Y1", "개업", "2026-05-01"),
        ("Y1", "휴업", "2026-05-01"),
    ]
    assert upsert_call[1][0]["name"] == "최신"


def test_upsert_pharmacies_does_not_blend_new_license_into_existing_ykiho_row():
    client = _Client()
    pharmacies = [
        {
            "id": "new-localdata-id",
            "ykiho": "Y1",
            "name": "테스트약국",
            "longitude": 127.1,
            "latitude": 37.5,
            "mois_license_date": "2026-04-03",
            "mois_closed_date": "",
            "mois_detail_status_name": "영업중",
            "hira_open_date": "20260403",
            "hira_last_event_type": "개업",
            "hira_last_event_date": "20260403",
        }
    ]

    count = upsert_pharmacies(client, pharmacies)

    assert count == 1
    upsert_call = [call for call in client.calls if call[0] == "pharmacies" and call[2] == "id"][0]
    assert upsert_call[1][0]["id"] == "new-localdata-id"
    assert upsert_call[1][0]["localdata_id"] == "new-localdata-id"
    assert upsert_call[1][0]["ykiho"] is None
    assert upsert_call[1][0]["has_ykiho"] is False
    assert upsert_call[1][0]["pharmacist_count"] == 0
    assert upsert_call[1][0]["herbal_pharmacist_count"] == 0
    assert upsert_call[1][0]["mois_license_date"] == "2026-04-03"
    assert upsert_call[1][0]["mois_closed_date"] is None
    assert upsert_call[1][0]["hira_open_date"] is None
    assert upsert_call[1][0]["hira_last_event_date"] is None


def test_upsert_pharmacies_keeps_distinct_mois_rows_when_ykiho_conflicts_existing_id():
    client = _Client()
    pharmacies = [
        {
            "id": "first-localdata-id",
            "ykiho": "Y1",
            "name": "첫번째약국",
            "mois_license_date": "2026-04-03",
        },
        {
            "id": "second-localdata-id",
            "ykiho": "Y1",
            "name": "두번째약국",
            "mois_license_date": "2026-04-04",
        },
    ]

    count = upsert_pharmacies(client, pharmacies)

    assert count == 2
    upsert_call = [call for call in client.calls if call[0] == "pharmacies" and call[2] == "id"][0]
    assert len(upsert_call[1]) == 2
    assert upsert_call[1][0]["id"] == "first-localdata-id"
    assert upsert_call[1][0]["ykiho"] is None
    assert upsert_call[1][1]["id"] == "second-localdata-id"
    assert upsert_call[1][1]["ykiho"] is None


def test_upsert_pharmacies_preserves_existing_ykiho_row_and_splits_new_license_duplicate():
    client = _Client()
    pharmacies = [
        {
            "id": "existing-localdata-id",
            "ykiho": "Y1",
            "name": "기존약국",
            "mois_license_date": "2016-03-08",
            "hira_open_date": "20160308",
        },
        {
            "id": "new-localdata-id",
            "ykiho": "Y1",
            "name": "기존약국",
            "mois_license_date": "2026-06-01",
            "hira_open_date": "20160308",
        },
    ]

    count = upsert_pharmacies(client, pharmacies)

    assert count == 2
    upsert_call = [call for call in client.calls if call[0] == "pharmacies" and call[2] == "id"][0]
    rows_by_id = {row["id"]: row for row in upsert_call[1]}
    assert rows_by_id["existing-localdata-id"]["ykiho"] == "Y1"
    assert rows_by_id["existing-localdata-id"]["mois_license_date"] == "2016-03-08"
    assert rows_by_id["new-localdata-id"]["ykiho"] is None
    assert rows_by_id["new-localdata-id"]["has_ykiho"] is False
    assert rows_by_id["new-localdata-id"]["pharmacist_count"] == 0
    assert rows_by_id["new-localdata-id"]["mois_license_date"] == "2026-06-01"


def test_upsert_staff_skips_api_refreshed_ykihos():
    client = _Client()
    staff = {
        "Y1": {"pharmacist": 1, "herbal_pharmacist": 1},
        "Y2": {"pharmacist": 2, "herbal_pharmacist": 0},
    }

    count = upsert_staff(client, staff, "2025.6", skip_ykihos={"Y1"})

    assert count == 1
    upsert_call = client.calls[0]
    assert upsert_call[0] == "pharmacy_staff"
    assert upsert_call[2] == "ykiho,staff_type_code"
    assert [row["ykiho"] for row in upsert_call[1]] == ["Y2"]
    assert upsert_call[1][0]["staff_count"] == 2


def test_parse_timestamp_accepts_supabase_fractional_timezone_variants():
    assert _parse_timestamp("2026-05-15T12:11:45.93187+00:00").isoformat() == (
        "2026-05-15T12:11:45.931870+00:00"
    )
    assert _parse_timestamp("2026-05-15 12:11:45.93187+00").isoformat() == (
        "2026-05-15T12:11:45.931870+00:00"
    )


def test_detect_changes_marks_missing_active_pharmacies_closed_once():
    client = _DetectClient([
        {
            "id": "P1",
            "name": "닫힌약국",
            "business_status": "영업/정상",
            "business_status_code": "01",
            "mois_closed_date": None,
        },
        {
            "id": "P2",
            "name": "이미폐업약국",
            "business_status": "폐업",
            "business_status_code": "03",
            "mois_closed_date": None,
        },
        {
            "id": "P3",
            "name": "계속영업약국",
            "business_status": "영업/정상",
            "business_status_code": "01",
            "mois_closed_date": None,
            "pharmacist_count": 1,
            "herbal_pharmacist_count": 0,
            "is_animal_pharmacy": False,
        },
    ])

    stats = detect_changes(client, [{"id": "P3", "name": "계속영업약국"}])

    assert stats["closed_count"] == 1
    assert stats["new_count"] == 0
    insert_call = next(call for call in client.calls if call[0] == "pharmacy_changelog" and call[1] == "insert")
    assert insert_call[2][0]["pharmacy_id"] == "P1"
    assert insert_call[2][0]["event_type"] == "closed"
    update_call = next(call for call in client.calls if call[0] == "pharmacies" and call[1] == "update")
    assert update_call[2]["business_status"] == "폐업"
    assert update_call[2]["business_status_code"] == "03"
    assert update_call[2]["updated_at"]
    assert ("pharmacies", "in", "id", ["P1"]) in client.calls


def test_detect_changes_skips_false_staff_diff_when_on_demand_fetched():
    client = _DetectClient([
        {
            "id": "P1",
            "name": "온디맨드약국",
            "business_status": "영업/정상",
            "business_status_code": "01",
            "mois_closed_date": None,
            "pharmacist_count": 3,
            "herbal_pharmacist_count": 1,
            "hira_staff_fetched_at": "2026-11-15T00:00:00+00:00",
            "is_animal_pharmacy": False,
        },
    ])

    stats = detect_changes(client, [{
        "id": "P1",
        "name": "온디맨드약국",
        "pharmacist_count": 1,
        "herbal_pharmacist_count": 0,
        "hira_staff_fetched_at": None,
        "is_animal_pharmacy": False,
    }])

    assert stats["changed_count"] == 0
    assert stats["changed_changelog_skipped"] is False
    assert not any(call[0] == "pharmacy_changelog" and call[1] == "insert" for call in client.calls)


def test_detect_changes_skips_mass_changed_rows_but_preserves_opened_closed():
    client = _DetectClient([
        {
            "id": "P_CLOSED",
            "name": "폐업약국",
            "business_status": "영업/정상",
            "business_status_code": "01",
            "mois_closed_date": None,
            "pharmacist_count": 1,
            "herbal_pharmacist_count": 0,
            "is_animal_pharmacy": False,
        },
        {
            "id": "P1",
            "name": "약국1",
            "business_status": "영업/정상",
            "business_status_code": "01",
            "mois_closed_date": None,
            "pharmacist_count": 1,
            "herbal_pharmacist_count": 0,
            "is_animal_pharmacy": False,
        },
        {
            "id": "P2",
            "name": "약국2",
            "business_status": "영업/정상",
            "business_status_code": "01",
            "mois_closed_date": None,
            "pharmacist_count": 1,
            "herbal_pharmacist_count": 0,
            "is_animal_pharmacy": False,
        },
    ])

    stats = detect_changes(
        client,
        [
            {"id": "P_NEW", "name": "신규약국", "pharmacist_count": 1, "herbal_pharmacist_count": 0},
            {"id": "P1", "name": "약국1", "pharmacist_count": 2, "herbal_pharmacist_count": 0},
            {"id": "P2", "name": "약국2", "pharmacist_count": 2, "herbal_pharmacist_count": 0},
        ],
        max_change_log_rows=1,
    )

    assert stats["new_count"] == 1
    assert stats["closed_count"] == 1
    assert stats["changed_count"] == 2
    assert stats["changed_changelog_skipped"] is True
    insert_call = next(call for call in client.calls if call[0] == "pharmacy_changelog" and call[1] == "insert")
    inserted_types = {row["event_type"] for row in insert_call[2]}
    assert inserted_types == {"opened", "closed"}


def test_prune_old_changelog_deletes_only_staff_and_info_events():
    calls = []

    class _PruneQuery:
        def delete(self):
            calls.append(("delete",))
            return self

        def in_(self, col, vals):
            calls.append(("in_", col, vals))
            return self

        def lt(self, col, val):
            calls.append(("lt", col, val))
            return self

        def execute(self):
            return type("Resp", (), {"data": [{"id": 1}, {"id": 2}]})()

    class _PruneClient:
        def table(self, name):
            calls.append(("table", name))
            return _PruneQuery()

    pruned = prune_old_changelog(_PruneClient(), retention_days=90)
    assert pruned == 2
    assert ("table", "pharmacy_changelog") in calls
    assert ("in_", "event_type", ["staff_changed", "info_changed"]) in calls
    assert any(c[0] == "lt" and c[1] == "detected_at" for c in calls)
    assert prune_old_changelog(_PruneClient(), retention_days=0) == 0
