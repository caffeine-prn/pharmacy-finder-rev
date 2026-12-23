import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from supabase import create_client
from load.d1_client import (
    D1Client,
    d1_detect_changes,
    d1_fetch_active_pharmacies_for_markers,
    d1_fetch_existing_hira_candidates,
    d1_fetch_hira_opclo_open_candidates,
    d1_fetch_mois_cached_records,
    d1_fetch_pharmacy_staff_map,
    d1_fetch_staff_lookup_candidates,
    d1_fetch_staff_lookup_due_candidates,
    d1_fetch_staff_lookup_updates,
    d1_log_sync,
    d1_prune_old_changelog,
    d1_update_freshness,
    d1_upsert_hira_opclo_raw,
    d1_upsert_mois_raw,
    d1_upsert_pharmacies,
    d1_upsert_staff,
    d1_upsert_staff_lookup_result,
    is_d1_enabled,
)
from load.sqlite_r2_client import LocalSqliteR2Client, is_sqlite_r2_enabled
from utils.redaction import redact_secrets


def _chunks(items, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _dedupe_rows_by_key(rows: list[dict], key: str) -> list[dict]:
    """Keep one row per upsert key so Postgres ON CONFLICT sees each row once."""
    deduped_by_key = {}
    for row in rows:
        value = row.get(key)
        if value:
            deduped_by_key[value] = row
    return list(deduped_by_key.values())


def _dedupe_rows_by_keys(rows: list[dict], keys: tuple[str, ...]) -> list[dict]:
    """Keep one row per composite upsert key inside a single PostgREST request."""
    deduped_by_key = {}
    for row in rows:
        value = tuple(row.get(key) for key in keys)
        if all(value):
            deduped_by_key[value] = row
    return list(deduped_by_key.values())


def _date_yyyymmdd_to_iso(value: str | None):
    if not value:
        return None
    value = str(value).strip()
    if len(value) == 8 and value.isdigit():
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return value


def get_client():
    if is_sqlite_r2_enabled():
        return LocalSqliteR2Client()
    if is_d1_enabled():
        return D1Client()
    url = os.environ["SUPABASE_URL"]
    key = os.environ["SUPABASE_SERVICE_KEY"]
    return create_client(url, key)


def upsert_pharmacies(client, pharmacies: list[dict], batch_size: int = 500) -> int:
    if isinstance(client, D1Client):
        return d1_upsert_pharmacies(client, pharmacies)
    rows = []
    for p in pharmacies:
        lng, lat = p.get("longitude"), p.get("latitude")
        location = f"POINT({lng} {lat})" if lng and lat else None
        rows.append({
            "id": p["id"],
            "ykiho": p.get("ykiho"),
            "name": p["name"],
            "sido": p.get("sido", ""),
            "sigungu": p.get("sigungu", ""),
            "address": p.get("address", ""),
            "road_address": p.get("road_address", ""),
            "phone": p.get("phone", ""),
            "open_date": p.get("open_date"),
            "mois_license_date": _date_yyyymmdd_to_iso(p.get("mois_license_date") or p.get("open_date")),
            "mois_closed_date": _date_yyyymmdd_to_iso(p.get("mois_closed_date")),
            "mois_detail_status_code": p.get("mois_detail_status_code"),
            "mois_detail_status_name": p.get("mois_detail_status_name"),
            "mois_data_updated_at": p.get("mois_data_updated_at"),
            "hira_open_date": _date_yyyymmdd_to_iso(p.get("hira_open_date")),
            "hira_last_event_type": p.get("hira_last_event_type"),
            "hira_last_event_date": _date_yyyymmdd_to_iso(p.get("hira_last_event_date")),
            "longitude": lng,
            "latitude": lat,
            "location": location,
            "business_status": p.get("business_status", "영업중"),
            "business_status_code": p.get("business_status_code", "01"),
            "has_ykiho": p.get("has_ykiho", False),
            "is_animal_pharmacy": p.get("is_animal_pharmacy", False),
            "is_herbal_pharmacy": p.get("is_herbal_pharmacy", False),
            "is_cross_employed": p.get("is_cross_employed", False),
            "pharmacist_count": p.get("pharmacist_count", 0),
            "herbal_pharmacist_count": p.get("herbal_pharmacist_count", 0),
            "hira_staff_fetched_at": p.get("hira_staff_fetched_at"),
            "hira_staff_total_count": p.get("hira_staff_total_count"),
            "hours_mon": p.get("hours_mon"),
            "hours_tue": p.get("hours_tue"),
            "hours_wed": p.get("hours_wed"),
            "hours_thu": p.get("hours_thu"),
            "hours_fri": p.get("hours_fri"),
            "hours_sat": p.get("hours_sat"),
            "hours_sun": p.get("hours_sun"),
            "hours_hol": p.get("hours_hol"),
            "localdata_id": p.get("localdata_id", p["id"]),
            "nmc_id": p.get("nmc_id"),
            "source": p.get("source", "localdata"),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })

    ykihos = {row["ykiho"] for row in rows if row.get("ykiho")}
    existing_by_ykiho = {}
    offset = 0
    while ykihos:
        resp = (
            client.table("pharmacies")
            .select(
                "id,ykiho,pharmacist_count,herbal_pharmacist_count,"
                "is_herbal_pharmacy,is_cross_employed,hira_staff_fetched_at,"
                "hira_staff_total_count"
            )
            .range(offset, offset + 999)
            .execute()
        )
        for existing in resp.data or []:
            ykiho = existing.get("ykiho")
            if ykiho in ykihos and existing.get("id"):
                existing_by_ykiho[ykiho] = existing
        if len(resp.data or []) < 1000:
            break
        if ykihos <= existing_by_ykiho.keys():
            break
        offset += 1000

    for row in rows:
        existing = existing_by_ykiho.get(row.get("ykiho"))
        if existing:
            if row.get("id") != existing.get("id"):
                # A new MOIS license row can look identical to an older HIRA
                # provider row. Do not blend the new license date/address into
                # the existing pharmacy just because the fuzzy matcher attached
                # the same ykiho.
                row["ykiho"] = None
                row["has_ykiho"] = False
                row["hira_open_date"] = None
                row["hira_last_event_type"] = None
                row["hira_last_event_date"] = None
                row["pharmacist_count"] = 0
                row["herbal_pharmacist_count"] = 0
                row["is_herbal_pharmacy"] = False
                row["is_cross_employed"] = False
                row["hira_staff_fetched_at"] = None
                row["hira_staff_total_count"] = None
                continue
            row["id"] = existing["id"]
            if existing.get("hira_staff_fetched_at"):
                row["pharmacist_count"] = existing.get("pharmacist_count") or 0
                row["herbal_pharmacist_count"] = existing.get("herbal_pharmacist_count") or 0
                row["is_herbal_pharmacy"] = existing.get("is_herbal_pharmacy") or False
                row["is_cross_employed"] = existing.get("is_cross_employed") or False
                row["hira_staff_fetched_at"] = existing.get("hira_staff_fetched_at")
                row["hira_staff_total_count"] = existing.get("hira_staff_total_count")

    # The DB has a unique ykiho constraint. If multiple incoming rows still
    # claim the same ykiho after reconciling known existing rows, keep the first
    # confident match and leave the others as MOIS-only candidates.
    seen_ykiho = set()
    for row in rows:
        ykiho = row.get("ykiho")
        if not ykiho:
            continue
        if ykiho in seen_ykiho:
            row["ykiho"] = None
            row["has_ykiho"] = False
            row["hira_open_date"] = None
            row["hira_last_event_type"] = None
            row["hira_last_event_date"] = None
            row["pharmacist_count"] = 0
            row["herbal_pharmacist_count"] = 0
            row["is_herbal_pharmacy"] = False
            row["is_cross_employed"] = False
            row["hira_staff_fetched_at"] = None
            row["hira_staff_total_count"] = None
            continue
        seen_ykiho.add(ykiho)

    rows = _dedupe_rows_by_key(rows, "id")

    count = 0
    for batch in _chunks(rows, batch_size):
        client.table("pharmacies").upsert(batch, on_conflict="id").execute()
        count += len(batch)
        print(f"  Upserted {count}/{len(rows)} pharmacies")
    return count


def upsert_staff(
    client,
    staff: dict[str, dict],
    data_period: str,
    skip_ykihos: set[str] | None = None,
) -> int:
    if isinstance(client, D1Client):
        return d1_upsert_staff(client, staff, data_period, skip_ykihos=skip_ykihos)
    skip_ykihos = skip_ykihos or set()
    rows = []
    for ykiho, info in staff.items():
        if ykiho in skip_ykihos:
            continue
        if info.get("pharmacist", 0) > 0:
            rows.append({
                "ykiho": ykiho,
                "staff_type_code": "071",
                "staff_type_name": "약사",
                "staff_count": info["pharmacist"],
                "data_period": data_period,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            })
        if info.get("herbal_pharmacist", 0) > 0:
            rows.append({
                "ykiho": ykiho,
                "staff_type_code": "072",
                "staff_type_name": "한약사",
                "staff_count": info["herbal_pharmacist"],
                "data_period": data_period,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            })
    if rows:
        client.table("pharmacy_staff").upsert(rows, on_conflict="ykiho,staff_type_code").execute()
    return len(rows)


def upsert_mois_raw(client, rows: list[dict], batch_size: int = 500) -> int:
    if isinstance(client, D1Client):
        return d1_upsert_mois_raw(client, rows)
    rows = _dedupe_rows_by_keys(rows, ("source", "mng_no"))
    count = 0
    for batch in _chunks(rows, batch_size):
        client.table("mois_facility_raw").upsert(
            batch,
            on_conflict="source,mng_no",
        ).execute()
        count += len(batch)
        print(f"  Upserted {count}/{len(rows)} MOIS raw rows")
    return count


def upsert_hira_opclo_raw(client, rows: list[dict], batch_size: int = 500) -> int:
    if isinstance(client, D1Client):
        return d1_upsert_hira_opclo_raw(client, rows)
    db_rows = []
    for row in rows:
        ykiho = row.get("ykiho")
        event_type = row.get("event_type")
        event_date = row.get("event_date")
        if not ykiho or not event_type or not event_date:
            continue
        db_rows.append({
            "ykiho": ykiho,
            "name": row.get("name", ""),
            "category": row.get("category", ""),
            "sido": row.get("sido", ""),
            "sido_code": row.get("sido_code", ""),
            "address": row.get("address", ""),
            "phone": row.get("phone", ""),
            "event_type": event_type,
            "event_date": _date_yyyymmdd_to_iso(event_date),
            "crtr_ym": row.get("crtr_ym", ""),
            "raw": row.get("raw", row),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })

    db_rows = _dedupe_rows_by_keys(db_rows, ("ykiho", "event_type", "event_date"))

    count = 0
    for batch in _chunks(db_rows, batch_size):
        client.table("hira_opclo_raw").upsert(
            batch,
            on_conflict="ykiho,event_type,event_date",
        ).execute()
        count += len(batch)
        print(f"  Upserted {count}/{len(db_rows)} HIRA op/clo rows")
    return count


def _parse_iso_date(value):
    if not value:
        return None
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _coalesced_open_date(row: dict):
    return _parse_iso_date(
        row.get("mois_license_date")
        or row.get("hira_open_date")
        or row.get("open_date")
    )


def fetch_staff_lookup_candidates(
    client,
    baseline_date: date,
    until_date: date,
    limit: int | None = None,
) -> list[dict]:
    if isinstance(client, D1Client):
        return d1_fetch_staff_lookup_candidates(client, baseline_date, until_date, limit=limit)
    """Find active ykiho pharmacies opened after the staff CSV baseline.

    These are pharmacies missing post-CSV staff composition and should receive
    the on-demand HIRA staff lookup once.
    """
    candidates = []
    offset = 0
    while True:
        resp = (
            client.table("pharmacies")
            .select(
                "id,name,ykiho,open_date,mois_license_date,hira_open_date,"
                "hira_staff_fetched_at,business_status,mois_closed_date,has_ykiho"
            )
            .eq("has_ykiho", True)
            .is_("hira_staff_fetched_at", "null")
            .range(offset, offset + 999)
            .execute()
        )
        rows = resp.data or []
        for row in rows:
            if not row.get("ykiho"):
                continue
            if row.get("mois_closed_date"):
                continue
            if row.get("business_status") not in (None, "", "영업/정상", "영업중"):
                continue
            open_date = _coalesced_open_date(row)
            if not open_date:
                continue
            if open_date < baseline_date or open_date > until_date:
                continue
            row["staff_lookup_open_date"] = open_date.isoformat()
            candidates.append(row)
            if limit and len(candidates) >= limit:
                return candidates
        if len(rows) < 1000:
            break
        offset += 1000
    return candidates


def _parse_timestamp(value: str | None):
    if not value:
        return None
    normalized = str(value).strip().replace(" ", "T").replace("Z", "+00:00")
    normalized = re.sub(r"([+-]\d{2})$", r"\1:00", normalized)
    normalized = re.sub(
        r"\.(\d{1,6})([+-]\d{2}:\d{2})$",
        lambda match: f".{match.group(1).ljust(6, '0')}{match.group(2)}",
        normalized,
    )
    return datetime.fromisoformat(normalized)


def _fetch_staff_lookup_fallback_timestamps(client, ykihos: set[str]) -> dict[str, datetime]:
    """Recover actual API lookup dates when the pharmacy summary lost its date."""
    timestamps: dict[str, datetime] = {}
    for table, column in (("hira_staff_lookup_raw", "fetched_at"), ("pharmacy_staff", "updated_at")):
        missing = ykihos - timestamps.keys()
        if not missing:
            break
        offset = 0
        while True:
            query = client.table(table).select(f"ykiho,{column}")
            if table == "pharmacy_staff":
                query = query.eq("data_period", "on_demand")
            rows = query.order("ykiho").order("staff_type_code").range(offset, offset + 999).execute().data or []
            for row in rows:
                ykiho = row.get("ykiho")
                if ykiho not in missing:
                    continue
                timestamp = _parse_timestamp(row.get(column))
                if timestamp and (ykiho not in timestamps or timestamp > timestamps[ykiho]):
                    timestamps[ykiho] = timestamp
            if len(rows) < 1000:
                break
            offset += 1000
    return timestamps


def fetch_staff_lookup_due_candidates(
    client,
    limit: int,
    refresh_days: int = 1,
    herbal_refresh_days: int | None = None,
) -> list[dict]:
    if isinstance(client, D1Client):
        return d1_fetch_staff_lookup_due_candidates(
            client,
            limit=limit,
            refresh_days=refresh_days,
            parse_timestamp=_parse_timestamp,
            herbal_refresh_days=herbal_refresh_days,
        )
    """Find active ykiho pharmacies due for rolling HIRA staff lookup.

    Priority is:
    1. No summary, raw API cache, or on-demand staff lookup evidence (never queried)
    2. Herbal / cross-employed pharmacies due for refresh (oldest lookup timestamp first)
    3. General pharmacies due for refresh (oldest lookup timestamp first)

    This keeps newly opened and herbal/cross-employed pharmacies fresh on the
    configured refresh cadence while cycling through all remaining pharmacies.
    """
    now = datetime.now(timezone.utc)
    general_cutoff = now - timedelta(days=refresh_days)
    herbal_days = refresh_days if herbal_refresh_days is None else herbal_refresh_days
    herbal_cutoff = now - timedelta(days=herbal_days)
    candidates = []
    offset = 0
    while True:
        resp = (
            client.table("pharmacies")
            .select(
                "id,name,ykiho,open_date,mois_license_date,hira_open_date,"
                "hira_staff_fetched_at,business_status,mois_closed_date,has_ykiho,"
                "is_herbal_pharmacy,is_cross_employed,herbal_pharmacist_count"
            )
            .eq("has_ykiho", True)
            .order("id")
            .range(offset, offset + 999)
            .execute()
        )
        rows = resp.data or []
        for row in rows:
            if not row.get("ykiho"):
                continue
            if row.get("mois_closed_date"):
                continue
            if row.get("business_status") not in (None, "", "영업/정상", "영업중"):
                continue
            candidates.append(row)
        if len(rows) < 1000:
            break
        offset += 1000

    fallback = _fetch_staff_lookup_fallback_timestamps(
        client, {row["ykiho"] for row in candidates if not row.get("hira_staff_fetched_at")},
    )
    effective = {
        row["id"]: _parse_timestamp(row.get("hira_staff_fetched_at")) or fallback.get(row["ykiho"])
        for row in candidates
    }
    def _is_herbal_priority(row: dict) -> bool:
        return (
            bool(row.get("is_herbal_pharmacy"))
            or bool(row.get("is_cross_employed"))
            or int(row.get("herbal_pharmacist_count") or 0) > 0
        )

    candidates = [
        row
        for row in candidates
        if effective[row["id"]] is None
        or effective[row["id"]] <= (herbal_cutoff if _is_herbal_priority(row) else general_cutoff)
    ]

    candidates.sort(
        key=lambda row: (
            0 if effective[row["id"]] is None else (1 if _is_herbal_priority(row) else 2),
            effective[row["id"]] or datetime.min.replace(tzinfo=timezone.utc),
            row.get("mois_license_date") or row.get("hira_open_date") or row.get("open_date") or "",
            row.get("id") or "",
        )
    )
    return candidates[:limit]


def fetch_staff_lookup_updates(client) -> dict[str, dict]:
    if isinstance(client, D1Client):
        return d1_fetch_staff_lookup_updates(client)
    updates = {}
    offset = 0
    while True:
        resp = (
            client.table("pharmacies")
            .select(
                "ykiho,pharmacist_count,herbal_pharmacist_count,"
                "is_herbal_pharmacy,is_cross_employed,hira_staff_fetched_at,"
                "hira_staff_total_count"
            )
            .range(offset, offset + 999)
            .execute()
        )
        rows = resp.data or []
        for row in rows:
            ykiho = row.get("ykiho")
            if ykiho and row.get("hira_staff_fetched_at"):
                updates[ykiho] = row
        if len(rows) < 1000:
            break
        offset += 1000
    return updates


def fetch_pharmacy_staff_map(client) -> dict[str, dict]:
    if isinstance(client, D1Client):
        return d1_fetch_pharmacy_staff_map(client)
    """Load persisted staff counts from pharmacy_staff (+ fetched_at from hira_staff_lookup_raw).

    Returns {ykiho: {pharmacist: int, herbal_pharmacist: int, hira_staff_fetched_at?: str}}.
    """
    staff_map: dict[str, dict] = {}
    offset = 0
    while True:
        resp = (
            client.table("pharmacy_staff")
            .select("ykiho,staff_type_code,staff_count,data_period,updated_at")
            .order("ykiho")
            .order("staff_type_code")
            .range(offset, offset + 999)
            .execute()
        )
        rows = resp.data or []
        for row in rows:
            ykiho = row.get("ykiho")
            if not ykiho:
                continue
            entry = staff_map.setdefault(
                ykiho,
                {"pharmacist": 0, "herbal_pharmacist": 0, "hira_staff_fetched_at": None},
            )
            code = str(row.get("staff_type_code") or "").strip()
            count = int(row.get("staff_count") or 0)
            if code == "071":
                entry["pharmacist"] = count
            elif code == "072":
                entry["herbal_pharmacist"] = count
            if row.get("data_period") == "on_demand" and row.get("updated_at"):
                prev = entry.get("hira_staff_fetched_at")
                if not prev or str(row["updated_at"]) > str(prev):
                    entry["hira_staff_fetched_at"] = row["updated_at"]
        if len(rows) < 1000:
            break
        offset += 1000

    # Enrich hira_staff_fetched_at from hira_staff_lookup_raw when accessible
    try:
        offset = 0
        while True:
            resp = (
                client.table("hira_staff_lookup_raw")
                .select("ykiho,fetched_at")
                .order("ykiho")
                .order("staff_type_code")
                .range(offset, offset + 999)
                .execute()
            )
            rows = resp.data or []
            for row in rows:
                ykiho = row.get("ykiho")
                fetched_at = row.get("fetched_at")
                if not ykiho or not fetched_at:
                    continue
                entry = staff_map.setdefault(
                    ykiho,
                    {"pharmacist": 0, "herbal_pharmacist": 0, "hira_staff_fetched_at": None},
                )
                prev = entry.get("hira_staff_fetched_at")
                if not prev or str(fetched_at) > str(prev):
                    entry["hira_staff_fetched_at"] = fetched_at
            if len(rows) < 1000:
                break
            offset += 1000
    except Exception:
        pass

    return staff_map


def fetch_existing_hira_candidates(client) -> list[dict]:
    """Load already-matched HIRA pharmacies from DB sorted deterministically by id."""
    if isinstance(client, D1Client):
        return d1_fetch_existing_hira_candidates(client)
    candidates = []
    offset = 0
    while True:
        resp = (
            client.table("pharmacies")
            .select("id,ykiho,name,sido,sigungu,address,road_address,phone,hira_open_date,open_date,longitude,latitude")
            .not_.is_("ykiho", "null")
            .order("id")
            .range(offset, offset + 999)
            .execute()
        )
        rows = resp.data or []
        for r in rows:
            yk = (r.get("ykiho") or "").strip()
            if not yk:
                continue
            candidates.append({
                "ykiho": yk,
                "name": (r.get("name") or "").strip(),
                "category": "약국",
                "sido": (r.get("sido") or "").strip(),
                "sigungu": (r.get("sigungu") or "").strip(),
                "address": (r.get("road_address") or r.get("address") or "").strip(),
                "phone": (r.get("phone") or "").strip(),
                "open_date": (r.get("hira_open_date") or r.get("open_date") or "").replace("-", "").strip(),
                "longitude": r.get("longitude"),
                "latitude": r.get("latitude"),
                "source": "db_existing",
            })
        if len(rows) < 1000:
            break
        offset += 1000
    return candidates


def fetch_hira_opclo_open_candidates(client) -> list[dict]:
    if isinstance(client, D1Client):
        return d1_fetch_hira_opclo_open_candidates(client)
    """Load persisted HIRA opening events from hira_opclo_raw as matcher candidates."""
    candidates = []
    offset = 0
    while True:
        resp = (
            client.table("hira_opclo_raw")
            .select("ykiho,name,category,sido,address,phone,event_type,event_date")
            .eq("event_type", "개업")
            .range(offset, offset + 999)
            .execute()
        )
        rows = resp.data or []
        for row in rows:
            ykiho = (row.get("ykiho") or "").strip()
            if not ykiho:
                continue
            candidates.append({
                "ykiho": ykiho,
                "name": (row.get("name") or "").strip(),
                "category": (row.get("category") or "약국").strip(),
                "sido": (row.get("sido") or "").strip(),
                "sigungu": "",
                "address": (row.get("address") or "").strip(),
                "phone": (row.get("phone") or "").strip(),
                "open_date": (row.get("event_date") or "").replace("-", "").strip(),
                "longitude": None,
                "latitude": None,
                "source": "hira_opclo_raw",
            })
        if len(rows) < 1000:
            break
        offset += 1000
    return candidates


def fetch_mois_cached_records(client) -> tuple[list[dict], list[dict]]:
    if isinstance(client, D1Client):
        return d1_fetch_mois_cached_records(client)
    """Fallback loader reading active MOIS pharmacy/animal records persisted in Supabase."""
    from sources.mois_api import normalize_mois_record

    active_ids: set[str] = set()
    offset = 0
    while True:
        resp = (
            client.table("pharmacies")
            .select("id,business_status,business_status_code,mois_closed_date")
            .range(offset, offset + 999)
            .execute()
        )
        rows = resp.data or []
        for row in rows:
            if not _is_existing_closed(row) and row.get("id"):
                active_ids.add(row["id"])
        if len(rows) < 1000:
            break
        offset += 1000

    def _load_source(source: str, allowed_ids: set[str] | None = None) -> list[dict]:
        records: list[dict] = []
        off = 0
        while True:
            resp = (
                client.table("mois_facility_raw")
                .select("mng_no,raw")
                .eq("source", source)
                .eq("status_code", "01")
                .order("mng_no")
                .range(off, off + 999)
                .execute()
            )
            batch = resp.data or []
            for row in batch:
                mng_no = row.get("mng_no")
                if allowed_ids is not None and mng_no not in allowed_ids:
                    continue
                raw = row.get("raw")
                if isinstance(raw, dict):
                    rec = normalize_mois_record(raw, source=source)
                    if rec:
                        records.append(rec)
            if len(batch) < 1000:
                break
            off += 1000
        return records

    pharmacies = _load_source("pharmacy", allowed_ids=active_ids if active_ids else None)
    animals = _load_source("animal_pharmacy", allowed_ids=None)
    return pharmacies, animals


def upsert_staff_lookup_result(
    client,
    pharmacy: dict,
    rows: list[dict],
    total_count: int,
    fetched_at: str | None = None,
    new_ykiho: str | None = None,
) -> int:
    if isinstance(client, D1Client):
        return d1_upsert_staff_lookup_result(
            client, pharmacy, rows, total_count, fetched_at=fetched_at, new_ykiho=new_ykiho
        )
    fetched_at = fetched_at or datetime.now(timezone.utc).isoformat()
    ykiho = pharmacy["ykiho"]

    raw_rows = []
    for row in rows:
        if not row.get("ykiho"):
            row["ykiho"] = ykiho
        if not row.get("staff_type_code"):
            continue
        raw_rows.append({
            "ykiho": row["ykiho"],
            "staff_type_code": row.get("staff_type_code"),
            "staff_type_name": row.get("staff_type_name"),
            "staff_count": row.get("staff_count", 0),
            "pharmacy_name": row.get("pharmacy_name") or pharmacy.get("name", ""),
            "raw": row.get("raw", row),
            "fetched_at": fetched_at,
            "updated_at": fetched_at,
        })

    if raw_rows:
        client.table("hira_staff_lookup_raw").upsert(
            raw_rows,
            on_conflict="ykiho,staff_type_code",
        ).execute()

        staff_rows = [
            {
                "ykiho": row["ykiho"],
                "pharmacy_name": row.get("pharmacy_name") or pharmacy.get("name", ""),
                "staff_type_code": row.get("staff_type_code"),
                "staff_type_name": row.get("staff_type_name"),
                "staff_count": row.get("staff_count", 0),
                "data_period": "on_demand",
                "updated_at": fetched_at,
            }
            for row in raw_rows
        ]
        client.table("pharmacy_staff").upsert(
            staff_rows,
            on_conflict="ykiho,staff_type_code",
        ).execute()

    pharmacist_count = sum(
        int(row.get("staff_count") or 0)
        for row in rows
        if row.get("staff_type_code") == "071" or row.get("staff_type_name") == "약사"
    )
    herbal_pharmacist_count = sum(
        int(row.get("staff_count") or 0)
        for row in rows
        if row.get("staff_type_code") == "072" or row.get("staff_type_name") == "한약사"
    )

    client.table("pharmacies").update({
        "pharmacist_count": pharmacist_count,
        "herbal_pharmacist_count": herbal_pharmacist_count,
        "is_herbal_pharmacy": herbal_pharmacist_count > 0,
        "is_cross_employed": pharmacist_count > 0 and herbal_pharmacist_count > 0,
        "hira_staff_fetched_at": fetched_at,
        "hira_staff_total_count": total_count,
        "updated_at": fetched_at,
    }).eq("id", pharmacy["id"]).execute()

    return len(raw_rows)


def update_freshness(client, source: str, data_date: str, record_count: int, notes: str = ""):
    safe_notes = redact_secrets(notes or "")
    if isinstance(client, D1Client):
        return d1_update_freshness(client, source, data_date, record_count, notes=safe_notes)
    client.table("data_freshness").upsert({
        "source": source,
        "last_sync": datetime.now(timezone.utc).isoformat(),
        "data_date": data_date,
        "record_count": record_count,
        "notes": safe_notes,
    }, on_conflict="source").execute()


def fetch_active_pharmacies_for_markers(client, batch_size: int = 1000) -> list[dict]:
    if isinstance(client, D1Client):
        return d1_fetch_active_pharmacies_for_markers(client)
    """Load the post-upsert public pharmacy rows used to build markers.json."""
    rows = []
    offset = 0
    columns = (
        "id,name,longitude,latitude,is_herbal_pharmacy,is_animal_pharmacy,"
        "is_cross_employed,has_ykiho,sido,sigungu,phone,mois_license_date,"
        "hira_open_date,open_date,mois_closed_date,business_status"
    )
    while True:
        resp = (
            client.table("pharmacies")
            .select(columns)
            .range(offset, offset + batch_size - 1)
            .execute()
        )
        batch = resp.data or []
        rows.extend(batch)
        if len(batch) < batch_size:
            break
        offset += batch_size
    return rows


DEFAULT_MAX_CHANGELOG_DIFF_ROWS = 2000


def detect_changes(
    client,
    new_pharmacies: list[dict],
    max_change_log_rows: int | None = None,
) -> dict:
    """Compare new data with existing DB to detect opened/closed/changed pharmacies.
    Returns {new_count, closed_count, changed_count, changed_changelog_skipped}.
    """
    if max_change_log_rows is None:
        raw_cap = os.environ.get("MAX_CHANGELOG_DIFF_ROWS", "").strip()
        max_change_log_rows = int(raw_cap) if raw_cap else DEFAULT_MAX_CHANGELOG_DIFF_ROWS
    if isinstance(client, D1Client):
        return d1_detect_changes(client, new_pharmacies, max_change_log_rows=max_change_log_rows)

    # Fetch existing IDs from DB
    existing = {}
    offset = 0
    while True:
        resp = (
            client.table("pharmacies")
            .select(
                "id, name, pharmacist_count, herbal_pharmacist_count, "
                "hira_staff_fetched_at, is_animal_pharmacy, business_status, "
                "business_status_code, mois_closed_date"
            )
            .range(offset, offset + 999)
            .execute()
        )
        for r in resp.data:
            existing[r["id"]] = r
        if len(resp.data) < 1000:
            break
        offset += 1000

    new_ids_set = {p["id"] for p in new_pharmacies}
    active_existing = {
        pid: row
        for pid, row in existing.items()
        if not _is_existing_closed(row)
    }
    active_existing_ids_set = set(active_existing.keys())

    # Detect new (opened)
    opened = new_ids_set - active_existing_ids_set
    # Detect closed (in DB but not in new data)
    closed = active_existing_ids_set - new_ids_set

    # Detect changes in key fields
    changed = []
    for p in new_pharmacies:
        pid = p["id"]
        if pid not in active_existing or pid in opened:
            continue
        old = active_existing[pid]
        diffs = {}
        # upsert_pharmacies preserves existing staff counts whenever
        # hira_staff_fetched_at is set on the DB row; skip false staff diffs.
        preserve_existing_staff = bool(old.get("hira_staff_fetched_at")) and (
            not p.get("hira_staff_fetched_at")
            or str(p.get("hira_staff_fetched_at")) <= str(old.get("hira_staff_fetched_at"))
        )
        if not preserve_existing_staff:
            if p.get("pharmacist_count", 0) != (old.get("pharmacist_count") or 0):
                diffs["pharmacist_count"] = {"old": old.get("pharmacist_count", 0), "new": p.get("pharmacist_count", 0)}
            if p.get("herbal_pharmacist_count", 0) != (old.get("herbal_pharmacist_count") or 0):
                diffs["herbal_pharmacist_count"] = {"old": old.get("herbal_pharmacist_count", 0), "new": p.get("herbal_pharmacist_count", 0)}
        if p.get("is_animal_pharmacy", False) != (old.get("is_animal_pharmacy") or False):
            diffs["is_animal_pharmacy"] = {"old": old.get("is_animal_pharmacy", False), "new": p.get("is_animal_pharmacy", False)}
        if diffs:
            changed.append({"id": pid, "name": p.get("name", ""), "diffs": diffs})

    # Build pharmacy name lookup for changelog
    new_by_id = {p["id"]: p.get("name", "") for p in new_pharmacies}

    # Insert changelog entries (always preserve opened/closed; guard mass diff waves)
    changelog_rows = []
    for pid in opened:
        changelog_rows.append({
            "pharmacy_id": pid,
            "pharmacy_name": new_by_id.get(pid, ""),
            "event_type": "opened",
            "details": None,
        })
    for pid in closed:
        changelog_rows.append({
            "pharmacy_id": pid,
            "pharmacy_name": active_existing.get(pid, {}).get("name", ""),
            "event_type": "closed",
            "details": None,
        })

    changed_changelog_skipped = len(changed) > max_change_log_rows
    if changed_changelog_skipped:
        print(
            f"  Skipping bulk changelog insert for {len(changed)} changed rows "
            f"(exceeds cap {max_change_log_rows}); opened/closed rows still recorded"
        )
    else:
        for c in changed:
            changelog_rows.append({
                "pharmacy_id": c["id"],
                "pharmacy_name": c["name"],
                "event_type": "staff_changed" if any(k in c["diffs"] for k in ("pharmacist_count", "herbal_pharmacist_count")) else "info_changed",
                "details": c["diffs"],
            })

    if changelog_rows:
        # Batch insert
        for i in range(0, len(changelog_rows), 500):
            client.table("pharmacy_changelog").insert(changelog_rows[i:i+500]).execute()

    _mark_closed_pharmacies(client, sorted(closed))

    return {
        "new_count": len(opened),
        "closed_count": len(closed),
        "changed_count": len(changed),
        "changed_changelog_skipped": changed_changelog_skipped,
    }


def prune_old_changelog(client, retention_days: int = 90) -> int:
    """Delete aged staff_changed/info_changed changelog rows while preserving all opened/closed history."""
    if isinstance(client, D1Client):
        return d1_prune_old_changelog(client, retention_days=retention_days)
    if retention_days <= 0:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    resp = (
        client.table("pharmacy_changelog")
        .delete()
        .in_("event_type", ["staff_changed", "info_changed"])
        .lt("detected_at", cutoff)
        .execute()
    )
    return len(resp.data or [])


def _is_existing_closed(row: dict) -> bool:
    if row.get("mois_closed_date"):
        return True
    if row.get("business_status_code") in ("02", "03"):
        return True
    return row.get("business_status") in ("휴업", "폐업")


def _mark_closed_pharmacies(client, closed_ids: list[str], batch_size: int = 500):
    if not closed_ids:
        return
    now = datetime.now(timezone.utc).isoformat()
    patch = {
        "business_status": "폐업",
        "business_status_code": "03",
        "updated_at": now,
    }
    for batch in _chunks(closed_ids, batch_size):
        client.table("pharmacies").update(patch).in_("id", batch).execute()


def log_sync(client, sync_type: str, started_at, status: str,
             pharmacy_count: int = 0, animal_count: int = 0,
             staff_count: int = 0, errors=None, metadata=None,
             new_pharmacies: int = 0, closed_pharmacies: int = 0, changed_pharmacies: int = 0):
    if isinstance(client, D1Client):
        return d1_log_sync(
            client, sync_type, started_at, status,
            pharmacy_count=pharmacy_count, animal_count=animal_count,
            staff_count=staff_count, errors=errors, metadata=metadata,
            new_pharmacies=new_pharmacies, closed_pharmacies=closed_pharmacies,
            changed_pharmacies=changed_pharmacies,
        )
    client.table("sync_log").insert({
        "sync_type": sync_type,
        "started_at": started_at,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "pharmacy_count": pharmacy_count,
        "animal_count": animal_count,
        "staff_count": staff_count,
        "errors": json.loads(redact_secrets(json.dumps(errors))),
        "metadata": json.loads(redact_secrets(json.dumps(metadata))),
        "new_pharmacies": new_pharmacies,
        "closed_pharmacies": closed_pharmacies,
        "changed_pharmacies": changed_pharmacies,
    }).execute()
