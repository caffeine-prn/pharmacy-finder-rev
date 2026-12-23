"""Cloudflare D1 HTTP API client and drop-in persistence operations for pharmacy sync."""
import json
import os
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

from load.r2_storage import download_mois_raw_snapshot, r2_configured, upload_mois_raw_snapshot
from utils.redaction import redact_secrets

MAX_SQL_BATCH_BYTES = 75_000


def is_d1_enabled() -> bool:
    return bool(
        os.environ.get("CF_D1_DATABASE_ID", "").strip()
        and os.environ.get("CF_API_TOKEN", "").strip()
        and os.environ.get("CF_ACCOUNT_ID", "").strip()
    )


def _sql_lit(val) -> str:
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, (dict, list)):
        text = json.dumps(val, ensure_ascii=False)
    else:
        text = str(val)
    text = text.replace("\x00", "")
    return "'" + text.replace("'", "''") + "'"


class D1Client:
    """Minimal Cloudflare D1 REST API client."""

    def __init__(
        self,
        account_id: str | None = None,
        api_token: str | None = None,
        database_id: str | None = None,
    ):
        self.account_id = (account_id or os.environ["CF_ACCOUNT_ID"]).strip()
        self.api_token = (api_token or os.environ["CF_API_TOKEN"]).strip()
        self.database_id = (database_id or os.environ["CF_D1_DATABASE_ID"]).strip()
        self.url = (
            f"https://api.cloudflare.com/client/v4/accounts/{self.account_id}"
            f"/d1/database/{self.database_id}/query"
        )

    def execute(self, sql: str, params: list | None = None, max_retries: int = 3) -> dict:
        payload: dict = {"sql": sql}
        if params is not None:
            payload["params"] = params
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
        }
        last_err: Exception | None = None
        for attempt in range(max_retries):
            try:
                req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=90) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                if not parsed.get("success"):
                    errs = "; ".join(str(e.get("message", e)) for e in (parsed.get("errors") or []))
                    raise RuntimeError(f"Cloudflare D1 error: {errs or parsed}")
                results = parsed.get("result") or []
                return results[0] if results else {"results": [], "meta": {}}
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", errors="replace")[:400]
                last_err = RuntimeError(f"Cloudflare D1 HTTP {e.code}: {raw}")
                if e.code in (429, 500, 502, 503, 504) and attempt + 1 < max_retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise last_err
            except Exception as e:
                last_err = e
                if attempt + 1 < max_retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
        raise last_err or RuntimeError("Cloudflare D1 query failed")

    def query(self, sql: str, params: list | None = None) -> list[dict]:
        return self.execute(sql, params=params).get("results") or []

    def execute_statements(self, statements: list[str]) -> int:
        """Send SQL statements in size-bounded batches to D1."""
        if not statements:
            return 0
        buf: list[str] = []
        buf_bytes = 0
        executed = 0
        for stmt in statements:
            s = stmt.strip()
            if not s:
                continue
            if not s.endswith(";"):
                s += ";"
            sb = len(s.encode("utf-8")) + 1
            if buf and buf_bytes + sb > MAX_SQL_BATCH_BYTES:
                self.execute("\n".join(buf))
                executed += len(buf)
                buf = []
                buf_bytes = 0
            buf.append(s)
            buf_bytes += sb
        if buf:
            self.execute("\n".join(buf))
            executed += len(buf)
        return executed


def _date_yyyymmdd_to_iso(value: str | None):
    if not value:
        return None
    value = str(value).strip()
    if len(value) == 8 and value.isdigit():
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return value


def _is_existing_closed(row: dict) -> bool:
    if row.get("mois_closed_date"):
        return True
    if row.get("business_status_code") in ("02", "03"):
        return True
    return row.get("business_status") in ("휴업", "폐업")


def _normalize_bool_fields(row: dict) -> dict:
    for key in ("has_ykiho", "is_animal_pharmacy", "is_herbal_pharmacy", "is_cross_employed"):
        if key in row and row[key] is not None:
            row[key] = bool(row[key])
    return row


PHARMACY_COMPARE_COLS = (
    "ykiho", "name", "sido", "sigungu", "address", "road_address", "phone",
    "open_date", "mois_license_date", "mois_closed_date",
    "mois_detail_status_code", "mois_detail_status_name", "mois_data_updated_at",
    "hira_open_date", "hira_last_event_type", "hira_last_event_date",
    "longitude", "latitude", "business_status", "business_status_code",
    "has_ykiho", "is_animal_pharmacy", "is_herbal_pharmacy", "is_cross_employed",
    "pharmacist_count", "herbal_pharmacist_count",
    "hira_staff_fetched_at", "hira_staff_total_count",
    "hours_mon", "hours_tue", "hours_wed", "hours_thu",
    "hours_fri", "hours_sat", "hours_sun", "hours_hol",
    "localdata_id", "nmc_id", "source",
)
_BOOL_COLS = frozenset({"has_ykiho", "is_animal_pharmacy", "is_herbal_pharmacy", "is_cross_employed"})
_INT_COLS = frozenset({"pharmacist_count", "herbal_pharmacist_count", "hira_staff_total_count"})
_FLOAT_COLS = frozenset({"longitude", "latitude"})


def _norm_compare_val(col: str, val):
    if col in _BOOL_COLS:
        return bool(val)
    if col in _INT_COLS:
        if val is None or val == "":
            return None if col == "hira_staff_total_count" else 0
        return int(val)
    if col in _FLOAT_COLS:
        if val is None or val == "":
            return None
        return round(float(val), 6)
    if val is None:
        return ""
    return str(val).strip()


def _pharmacy_row_changed(incoming: dict, existing: dict | None) -> bool:
    """Return True if row is new or any data column (excluding updated_at) differs."""
    if existing is None:
        return True
    for col in PHARMACY_COMPARE_COLS:
        if _norm_compare_val(col, incoming.get(col)) != _norm_compare_val(col, existing.get(col)):
            return True
    return False


def d1_fetch_existing_hira_candidates(client: D1Client) -> list[dict]:
    """Load already-matched HIRA pharmacies from D1 sorted deterministically by id."""
    rows = client.query(
        "SELECT id, ykiho, name, sido, sigungu, address, road_address, phone, "
        "hira_open_date, open_date, longitude, latitude "
        "FROM pharmacies WHERE ykiho IS NOT NULL ORDER BY id ASC"
    )
    candidates = []
    for r in rows:
        yk = (r.get("ykiho") or "").strip()
        if not yk:
            continue
        open_date = (r.get("hira_open_date") or r.get("open_date") or "").replace("-", "").strip()
        candidates.append({
            "ykiho": yk,
            "name": (r.get("name") or "").strip(),
            "category": "약국",
            "sido": (r.get("sido") or "").strip(),
            "sigungu": (r.get("sigungu") or "").strip(),
            "address": (r.get("road_address") or r.get("address") or "").strip(),
            "phone": (r.get("phone") or "").strip(),
            "open_date": open_date,
            "longitude": r.get("longitude"),
            "latitude": r.get("latitude"),
            "source": "d1_existing",
        })
    return candidates


def d1_upsert_pharmacies(client: D1Client, pharmacies: list[dict], batch_size: int = 25) -> int:
    now = datetime.now(timezone.utc).isoformat()
    rows = []
    for p in pharmacies:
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
            "longitude": p.get("longitude"),
            "latitude": p.get("latitude"),
            "business_status": p.get("business_status", "영업중"),
            "business_status_code": p.get("business_status_code", "01"),
            "has_ykiho": bool(p.get("has_ykiho", False)),
            "is_animal_pharmacy": bool(p.get("is_animal_pharmacy", False)),
            "is_herbal_pharmacy": bool(p.get("is_herbal_pharmacy", False)),
            "is_cross_employed": bool(p.get("is_cross_employed", False)),
            "pharmacist_count": int(p.get("pharmacist_count", 0) or 0),
            "herbal_pharmacist_count": int(p.get("herbal_pharmacist_count", 0) or 0),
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
            "updated_at": now,
        })

    select_cols = ", ".join(["id", *PHARMACY_COMPARE_COLS])
    existing_all = client.query(f"SELECT {select_cols} FROM pharmacies ORDER BY id ASC")
    existing_by_id = {r["id"]: r for r in existing_all if r.get("id")}
    existing_by_ykiho = {r["ykiho"]: r for r in existing_all if r.get("ykiho") and r.get("id")}

    for row in rows:
        existing_same_id = existing_by_id.get(row.get("id"))
        if existing_same_id:
            # Preserve existing NMC operating hours if NMC API failed or omitted this pharmacy
            hour_cols = (
                "hours_mon", "hours_tue", "hours_wed", "hours_thu",
                "hours_fri", "hours_sat", "hours_sun", "hours_hol",
            )
            if not row.get("nmc_id") and not any(row.get(c) for c in hour_cols):
                if existing_same_id.get("nmc_id") or any(existing_same_id.get(c) for c in hour_cols):
                    row["nmc_id"] = existing_same_id.get("nmc_id")
                    for c in hour_cols:
                        row[c] = existing_same_id.get(c)

        existing = existing_by_ykiho.get(row.get("ykiho"))
        if existing:
            if row.get("id") != existing.get("id"):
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
                row["pharmacist_count"] = int(existing.get("pharmacist_count") or 0)
                row["herbal_pharmacist_count"] = int(existing.get("herbal_pharmacist_count") or 0)
                row["is_herbal_pharmacy"] = bool(existing.get("is_herbal_pharmacy"))
                row["is_cross_employed"] = bool(existing.get("is_cross_employed"))
                row["hira_staff_fetched_at"] = existing.get("hira_staff_fetched_at")
                row["hira_staff_total_count"] = existing.get("hira_staff_total_count")

    seen_ykiho = set()
    for row in rows:
        yk = row.get("ykiho")
        if not yk:
            continue
        if yk in seen_ykiho:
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
        seen_ykiho.add(yk)

    deduped = {r["id"]: r for r in rows if r.get("id")}
    all_rows = [deduped[pid] for pid in sorted(deduped.keys())]
    changed_rows = [
        r for r in all_rows
        if _pharmacy_row_changed(r, existing_by_id.get(r["id"]))
    ]

    if not changed_rows:
        print(f"  D1 diff upsert: 0 changed/new rows (skipped {len(all_rows)} unchanged)")
        return len(all_rows)

    cols = list(changed_rows[0].keys())
    col_list = ", ".join(cols)
    update_cols = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "id")

    statements = []
    for i in range(0, len(changed_rows), batch_size):
        chunk = changed_rows[i:i + batch_size]
        vals = [
            "(" + ", ".join(_sql_lit(r.get(c)) for c in cols) + ")"
            for r in chunk
        ]
        statements.append(
            f"INSERT INTO pharmacies ({col_list}) VALUES "
            + ", ".join(vals)
            + f" ON CONFLICT(id) DO UPDATE SET {update_cols};"
        )

    client.execute_statements(statements)
    skipped = len(all_rows) - len(changed_rows)
    print(f"  D1 diff upsert: wrote {len(changed_rows)} changed/new rows (skipped {skipped} unchanged out of {len(all_rows)})")
    return len(all_rows)


def d1_upsert_staff(
    client: D1Client,
    staff: dict[str, dict],
    data_period: str,
    skip_ykihos: set[str] | None = None,
) -> int:
    skip_ykihos = skip_ykihos or set()
    now = datetime.now(timezone.utc).isoformat()
    rows = []
    for ykiho, info in staff.items():
        if ykiho in skip_ykihos:
            continue
        if info.get("pharmacist", 0) > 0:
            rows.append((ykiho, "071", "약사", int(info["pharmacist"]), data_period, now))
        if info.get("herbal_pharmacist", 0) > 0:
            rows.append((ykiho, "072", "한약사", int(info["herbal_pharmacist"]), data_period, now))

    statements = []
    for i in range(0, len(rows), 40):
        chunk = rows[i:i + 40]
        vals = ["(" + ", ".join(_sql_lit(x) for x in r) + ")" for r in chunk]
        statements.append(
            "INSERT INTO pharmacy_staff (ykiho, staff_type_code, staff_type_name, staff_count, data_period, updated_at) VALUES "
            + ", ".join(vals)
            + " ON CONFLICT(ykiho, staff_type_code) DO UPDATE SET "
            "staff_type_name=excluded.staff_type_name, staff_count=excluded.staff_count, "
            "data_period=excluded.data_period, updated_at=excluded.updated_at;"
        )
    client.execute_statements(statements)
    return len(rows)


def d1_upsert_mois_raw(_client: D1Client, rows: list[dict]) -> int:
    """Store MOIS raw snapshot in private R2 bucket instead of bloating D1."""
    if not rows or not r2_configured():
        return 0
    return upload_mois_raw_snapshot(rows)


def d1_upsert_hira_opclo_raw(client: D1Client, rows: list[dict]) -> int:
    now = datetime.now(timezone.utc).isoformat()
    deduped = {}
    for row in rows:
        ykiho = row.get("ykiho")
        event_type = row.get("event_type")
        event_date = _date_yyyymmdd_to_iso(row.get("event_date"))
        if not ykiho or not event_type or not event_date:
            continue
        deduped[(ykiho, event_type, event_date)] = {
            "ykiho": ykiho,
            "name": row.get("name", ""),
            "category": row.get("category", ""),
            "sido": row.get("sido", ""),
            "sido_code": row.get("sido_code", ""),
            "address": row.get("address", ""),
            "phone": row.get("phone", ""),
            "event_type": event_type,
            "event_date": event_date,
            "crtr_ym": row.get("crtr_ym", ""),
            "raw": json.dumps(row.get("raw", row), ensure_ascii=False),
            "updated_at": now,
        }
    db_rows = list(deduped.values())
    if not db_rows:
        return 0
    cols = list(db_rows[0].keys())
    col_list = ", ".join(cols)
    upd = ", ".join(f"{c}=excluded.{c}" for c in cols if c not in ("ykiho", "event_type", "event_date"))
    statements = []
    for i in range(0, len(db_rows), 20):
        chunk = db_rows[i:i + 20]
        vals = ["(" + ", ".join(_sql_lit(r.get(c)) for c in cols) + ")" for r in chunk]
        statements.append(
            f"INSERT INTO hira_opclo_raw ({col_list}) VALUES "
            + ", ".join(vals)
            + f" ON CONFLICT(ykiho, event_type, event_date) DO UPDATE SET {upd};"
        )
    client.execute_statements(statements)
    return len(db_rows)


def d1_fetch_staff_lookup_candidates(
    client: D1Client,
    baseline_date: date,
    until_date: date,
    limit: int | None = None,
) -> list[dict]:
    rows = client.query(
        "SELECT id, name, ykiho, open_date, mois_license_date, hira_open_date, "
        "hira_staff_fetched_at, business_status, mois_closed_date, has_ykiho "
        "FROM pharmacies WHERE has_ykiho = 1 AND hira_staff_fetched_at IS NULL"
    )
    candidates = []
    for row in rows:
        _normalize_bool_fields(row)
        if not row.get("ykiho") or row.get("mois_closed_date"):
            continue
        if row.get("business_status") not in (None, "", "영업/정상", "영업중"):
            continue
        raw_open = row.get("mois_license_date") or row.get("hira_open_date") or row.get("open_date")
        if not raw_open:
            continue
        open_date = datetime.strptime(str(raw_open)[:10], "%Y-%m-%d").date()
        if open_date < baseline_date or open_date > until_date:
            continue
        row["staff_lookup_open_date"] = open_date.isoformat()
        candidates.append(row)
        if limit and len(candidates) >= limit:
            return candidates
    return candidates


def _is_herbal_priority_row(row: dict) -> bool:
    return (
        bool(row.get("is_herbal_pharmacy"))
        or bool(row.get("is_cross_employed"))
        or int(row.get("herbal_pharmacist_count") or 0) > 0
    )


def d1_fetch_staff_lookup_due_candidates(
    client: D1Client,
    limit: int,
    refresh_days: int = 1,
    parse_timestamp=None,
    herbal_refresh_days: int | None = None,
) -> list[dict]:
    def _parse_ts(value) -> datetime | None:
        if not value:
            return None
        if parse_timestamp:
            return parse_timestamp(value)
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None

    now = datetime.now(timezone.utc)
    general_cutoff = now - timedelta(days=refresh_days)
    herbal_days = refresh_days if herbal_refresh_days is None else herbal_refresh_days
    herbal_cutoff = now - timedelta(days=herbal_days)
    rows = client.query(
        "SELECT id, name, ykiho, sido, sigungu, address, road_address, phone, "
        "longitude, latitude, open_date, mois_license_date, hira_open_date, "
        "hira_staff_fetched_at, business_status, mois_closed_date, has_ykiho, "
        "is_herbal_pharmacy, is_cross_employed, pharmacist_count, herbal_pharmacist_count "
        "FROM pharmacies WHERE has_ykiho = 1 AND mois_closed_date IS NULL ORDER BY id"
    )
    candidates = [
        _normalize_bool_fields(r)
        for r in rows
        if r.get("ykiho") and r.get("business_status") in (None, "", "영업/정상", "영업중")
    ]
    missing_ykihos = {r["ykiho"] for r in candidates if not r.get("hira_staff_fetched_at")}
    fallback: dict[str, datetime] = {}
    if missing_ykihos:
        for table, col, where in (
            ("hira_staff_lookup_raw", "fetched_at", ""),
            ("pharmacy_staff", "updated_at", " WHERE data_period = 'on_demand'"),
        ):
            ts_rows = client.query(f"SELECT ykiho, MAX({col}) AS ts FROM {table}{where} GROUP BY ykiho")
            for tr in ts_rows:
                yk = tr.get("ykiho")
                if yk in missing_ykihos and tr.get("ts") and yk not in fallback:
                    ts = _parse_ts(tr["ts"])
                    if ts:
                        fallback[yk] = ts

    effective = {}
    for r in candidates:
        ts = _parse_ts(r.get("hira_staff_fetched_at"))
        effective[r["id"]] = ts or fallback.get(r["ykiho"])

    def _is_due(row: dict) -> bool:
        ts = effective[row["id"]]
        if ts is None:
            return True
        cutoff = herbal_cutoff if _is_herbal_priority_row(row) else general_cutoff
        return ts <= cutoff

    candidates = [r for r in candidates if _is_due(r)]
    candidates.sort(
        key=lambda r: (
            0 if effective[r["id"]] is None else (1 if _is_herbal_priority_row(r) else 2),
            effective[r["id"]] or datetime.min.replace(tzinfo=timezone.utc),
            r.get("mois_license_date") or r.get("hira_open_date") or r.get("open_date") or "",
            r.get("id") or "",
        )
    )
    return candidates[:limit]


def d1_fetch_staff_lookup_updates(client: D1Client) -> dict[str, dict]:
    rows = client.query(
        "SELECT ykiho, pharmacist_count, herbal_pharmacist_count, "
        "is_herbal_pharmacy, is_cross_employed, hira_staff_fetched_at, hira_staff_total_count "
        "FROM pharmacies WHERE ykiho IS NOT NULL AND hira_staff_fetched_at IS NOT NULL"
    )
    return {r["ykiho"]: _normalize_bool_fields(r) for r in rows if r.get("ykiho")}


def d1_fetch_pharmacy_staff_map(client: D1Client) -> dict[str, dict]:
    staff_map: dict[str, dict] = {}
    rows = client.query(
        "SELECT ykiho, staff_type_code, staff_count, data_period, updated_at FROM pharmacy_staff"
    )
    for row in rows:
        yk = row.get("ykiho")
        if not yk:
            continue
        entry = staff_map.setdefault(yk, {"pharmacist": 0, "herbal_pharmacist": 0, "hira_staff_fetched_at": None})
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

    for row in client.query("SELECT ykiho, MAX(fetched_at) AS fetched_at FROM hira_staff_lookup_raw GROUP BY ykiho"):
        yk = row.get("ykiho")
        fa = row.get("fetched_at")
        if not yk or not fa:
            continue
        entry = staff_map.setdefault(yk, {"pharmacist": 0, "herbal_pharmacist": 0, "hira_staff_fetched_at": None})
        prev = entry.get("hira_staff_fetched_at")
        if not prev or str(fa) > str(prev):
            entry["hira_staff_fetched_at"] = fa
    return staff_map


def d1_fetch_hira_opclo_open_candidates(client: D1Client) -> list[dict]:
    rows = client.query(
        "SELECT ykiho, name, category, sido, address, phone, event_type, event_date "
        "FROM hira_opclo_raw WHERE event_type = '개업'"
    )
    return [
        {
            "ykiho": (r.get("ykiho") or "").strip(),
            "name": (r.get("name") or "").strip(),
            "category": (r.get("category") or "약국").strip(),
            "sido": (r.get("sido") or "").strip(),
            "sigungu": "",
            "address": (r.get("address") or "").strip(),
            "phone": (r.get("phone") or "").strip(),
            "open_date": (r.get("event_date") or "").replace("-", "").strip(),
            "longitude": None,
            "latitude": None,
            "source": "hira_opclo_raw",
        }
        for r in rows
        if (r.get("ykiho") or "").strip()
    ]


def d1_fetch_mois_cached_records(client: D1Client) -> tuple[list[dict], list[dict]]:
    """Fallback loader reading active MOIS records from private R2 snapshot + active D1 IDs."""
    from sources.mois_api import normalize_mois_record

    active_rows = client.query(
        "SELECT id, business_status, business_status_code, mois_closed_date FROM pharmacies"
    )
    active_ids = {r["id"] for r in active_rows if r.get("id") and not _is_existing_closed(r)}
    raw_rows = download_mois_raw_snapshot()
    pharmacies, animals = [], []
    for row in raw_rows:
        source = row.get("source")
        if row.get("status_code") != "01":
            continue
        raw = row.get("raw")
        if isinstance(raw, str):
            raw = json.loads(raw)
        if not isinstance(raw, dict):
            continue
        if source == "pharmacy":
            if active_ids and row.get("mng_no") not in active_ids:
                continue
            rec = normalize_mois_record(raw, source="pharmacy")
            if rec:
                pharmacies.append(rec)
        elif source == "animal_pharmacy":
            rec = normalize_mois_record(raw, source="animal_pharmacy")
            if rec:
                animals.append(rec)
    return pharmacies, animals


def d1_upsert_staff_lookup_result(
    client: D1Client,
    pharmacy: dict,
    rows: list[dict],
    total_count: int,
    fetched_at: str | None = None,
    new_ykiho: str | None = None,
) -> int:
    fetched_at = fetched_at or datetime.now(timezone.utc).isoformat()
    old_ykiho = pharmacy["ykiho"]
    target_ykiho = (new_ykiho or old_ykiho or "").strip()
    ykiho_changed = bool(new_ykiho and old_ykiho and target_ykiho != old_ykiho)
    statements = []

    # Always remove stale raw/staff rows for this ykiho so zero-result or removed
    # staff types (e.g., pharmacist/herbal leaving) never linger as zombie rows.
    for yk_clean in ({old_ykiho, target_ykiho} - {None, ""}):
        statements.append(f"DELETE FROM hira_staff_lookup_raw WHERE ykiho={_sql_lit(yk_clean)};")
        statements.append(f"DELETE FROM pharmacy_staff WHERE ykiho={_sql_lit(yk_clean)};")

    raw_count = 0
    for row in rows:
        code = row.get("staff_type_code")
        if not code:
            continue
        yk = row.get("ykiho") or target_ykiho
        pname = row.get("pharmacy_name") or pharmacy.get("name", "")
        sname = row.get("staff_type_name")
        scount = int(row.get("staff_count") or 0)
        raw_json = json.dumps(row.get("raw", row), ensure_ascii=False)
        statements.append(
            "INSERT INTO hira_staff_lookup_raw (ykiho, staff_type_code, staff_type_name, staff_count, pharmacy_name, raw, fetched_at, updated_at) "
            f"VALUES ({_sql_lit(yk)}, {_sql_lit(code)}, {_sql_lit(sname)}, {_sql_lit(scount)}, {_sql_lit(pname)}, {_sql_lit(raw_json)}, {_sql_lit(fetched_at)}, {_sql_lit(fetched_at)}) "
            "ON CONFLICT(ykiho, staff_type_code) DO UPDATE SET "
            "staff_type_name=excluded.staff_type_name, staff_count=excluded.staff_count, "
            "pharmacy_name=excluded.pharmacy_name, raw=excluded.raw, fetched_at=excluded.fetched_at, updated_at=excluded.updated_at;"
        )
        statements.append(
            "INSERT INTO pharmacy_staff (ykiho, pharmacy_name, staff_type_code, staff_type_name, staff_count, data_period, updated_at) "
            f"VALUES ({_sql_lit(yk)}, {_sql_lit(pname)}, {_sql_lit(code)}, {_sql_lit(sname)}, {_sql_lit(scount)}, 'on_demand', {_sql_lit(fetched_at)}) "
            "ON CONFLICT(ykiho, staff_type_code) DO UPDATE SET "
            "pharmacy_name=excluded.pharmacy_name, staff_type_name=excluded.staff_type_name, "
            "staff_count=excluded.staff_count, data_period='on_demand', updated_at=excluded.updated_at;"
        )
        raw_count += 1

    pharmacist_count = sum(
        int(r.get("staff_count") or 0) for r in rows
        if r.get("staff_type_code") == "071" or r.get("staff_type_name") == "약사"
    )
    herbal_count = sum(
        int(r.get("staff_count") or 0) for r in rows
        if r.get("staff_type_code") == "072" or r.get("staff_type_name") == "한약사"
    )

    if ykiho_changed:
        statements.append(
            f"UPDATE pharmacy_staff_history SET ykiho={_sql_lit(target_ykiho)} "
            f"WHERE pharmacy_id={_sql_lit(pharmacy['id'])} OR ykiho={_sql_lit(old_ykiho)};"
        )

    prev_rows = client.query(
        "SELECT id, name, pharmacist_count, herbal_pharmacist_count, hira_staff_fetched_at "
        "FROM pharmacies WHERE id = ?",
        [pharmacy["id"]],
    )
    if prev_rows:
        prev = prev_rows[0]
        old_p = int(prev.get("pharmacist_count") or 0)
        old_h = int(prev.get("herbal_pharmacist_count") or 0)
        had_baseline = bool(prev.get("hira_staff_fetched_at")) or old_p > 0 or old_h > 0
        if had_baseline and (old_p != pharmacist_count or old_h != herbal_count):
            pname = pharmacy.get("name") or prev.get("name") or ""
            statements.append(
                "INSERT OR IGNORE INTO pharmacy_staff_history "
                "(pharmacy_id, ykiho, pharmacy_name, prev_pharmacist_count, new_pharmacist_count, "
                "prev_herbal_pharmacist_count, new_herbal_pharmacist_count, source, observed_at) "
                f"VALUES ({_sql_lit(pharmacy['id'])}, {_sql_lit(target_ykiho)}, {_sql_lit(pname)}, "
                f"{old_p}, {pharmacist_count}, {old_h}, {herbal_count}, 'hira_staff_lookup', {_sql_lit(fetched_at)});"
            )
            diffs = {}
            if old_p != pharmacist_count:
                diffs["pharmacist_count"] = {"old": old_p, "new": pharmacist_count}
            if old_h != herbal_count:
                diffs["herbal_pharmacist_count"] = {"old": old_h, "new": herbal_count}
            statements.append(
                "INSERT INTO pharmacy_changelog (pharmacy_id, pharmacy_name, event_type, details, detected_at) "
                f"VALUES ({_sql_lit(pharmacy['id'])}, {_sql_lit(pname)}, 'staff_changed', "
                f"{_sql_lit(json.dumps(diffs, ensure_ascii=False))}, {_sql_lit(fetched_at)});"
            )

    ykiho_sql = f"ykiho={_sql_lit(target_ykiho)}, " if ykiho_changed else ""
    statements.append(
        "UPDATE pharmacies SET "
        f"{ykiho_sql}"
        f"pharmacist_count={pharmacist_count}, herbal_pharmacist_count={herbal_count}, "
        f"is_herbal_pharmacy={1 if herbal_count > 0 else 0}, "
        f"is_cross_employed={1 if (pharmacist_count > 0 and herbal_count > 0) else 0}, "
        f"hira_staff_fetched_at={_sql_lit(fetched_at)}, hira_staff_total_count={_sql_lit(total_count)}, "
        f"updated_at={_sql_lit(fetched_at)} WHERE id={_sql_lit(pharmacy['id'])};"
    )
    client.execute_statements(statements)
    return raw_count


def d1_update_freshness(client: D1Client, source: str, data_date: str, record_count: int, notes: str = ""):
    now = datetime.now(timezone.utc).isoformat()
    safe_notes = redact_secrets(notes or "")
    client.execute(
        "INSERT INTO data_freshness (source, last_sync, data_date, record_count, notes) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(source) DO UPDATE SET last_sync=excluded.last_sync, data_date=excluded.data_date, "
        "record_count=excluded.record_count, notes=excluded.notes",
        [source, now, data_date, record_count, safe_notes],
    )


def d1_fetch_active_pharmacies_for_markers(client: D1Client) -> list[dict]:
    rows = client.query(
        "SELECT id, name, longitude, latitude, is_herbal_pharmacy, is_animal_pharmacy, "
        "is_cross_employed, has_ykiho, sido, sigungu, phone, mois_license_date, "
        "hira_open_date, open_date, mois_closed_date, business_status "
        "FROM pharmacies ORDER BY sido ASC, sigungu ASC, name ASC, id ASC"
    )
    return [_normalize_bool_fields(r) for r in rows]


def d1_detect_changes(
    client: D1Client,
    new_pharmacies: list[dict],
    max_change_log_rows: int = 2000,
) -> dict:
    existing_rows = client.query(
        "SELECT id, ykiho, name, pharmacist_count, herbal_pharmacist_count, "
        "hira_staff_fetched_at, is_animal_pharmacy, business_status, "
        "business_status_code, mois_closed_date FROM pharmacies"
    )
    existing = {r["id"]: _normalize_bool_fields(r) for r in existing_rows}
    new_ids_set = {p["id"] for p in new_pharmacies}
    active_existing = {pid: row for pid, row in existing.items() if not _is_existing_closed(row)}
    active_existing_ids_set = set(active_existing.keys())

    opened = new_ids_set - active_existing_ids_set
    closed = active_existing_ids_set - new_ids_set

    changed = []
    staff_history_rows = []
    now = datetime.now(timezone.utc).isoformat()
    for p in new_pharmacies:
        pid = p["id"]
        if pid not in active_existing or pid in opened:
            continue
        old = active_existing[pid]
        diffs = {}
        preserve_existing_staff = bool(old.get("hira_staff_fetched_at")) and (
            not p.get("hira_staff_fetched_at")
            or str(p.get("hira_staff_fetched_at")) <= str(old.get("hira_staff_fetched_at"))
        )
        if not preserve_existing_staff:
            old_p = int(old.get("pharmacist_count") or 0)
            new_p = int(p.get("pharmacist_count") or 0)
            old_h = int(old.get("herbal_pharmacist_count") or 0)
            new_h = int(p.get("herbal_pharmacist_count") or 0)
            if new_p != old_p:
                diffs["pharmacist_count"] = {"old": old_p, "new": new_p}
            if new_h != old_h:
                diffs["herbal_pharmacist_count"] = {"old": old_h, "new": new_h}
            yk = (p.get("ykiho") or old.get("ykiho") or "").strip()
            had_baseline = bool(old.get("hira_staff_fetched_at")) or old_p > 0 or old_h > 0
            if yk and had_baseline and (old_p != new_p or old_h != new_h):
                staff_history_rows.append((
                    pid, yk, p.get("name", ""), old_p, new_p, old_h, new_h, "daily_sync", now,
                ))
        if bool(p.get("is_animal_pharmacy", False)) != bool(old.get("is_animal_pharmacy", False)):
            diffs["is_animal_pharmacy"] = {"old": bool(old.get("is_animal_pharmacy", False)), "new": bool(p.get("is_animal_pharmacy", False))}
        if diffs:
            changed.append({"id": pid, "name": p.get("name", ""), "diffs": diffs})

    new_by_id = {p["id"]: p.get("name", "") for p in new_pharmacies}
    changelog_rows = []
    for pid in opened:
        changelog_rows.append((pid, new_by_id.get(pid, ""), "opened", None, now))
    for pid in closed:
        changelog_rows.append((pid, active_existing.get(pid, {}).get("name", ""), "closed", None, now))

    changed_changelog_skipped = len(changed) > max_change_log_rows
    if changed_changelog_skipped:
        print(
            f"  Skipping bulk changelog insert for {len(changed)} changed rows "
            f"(exceeds cap {max_change_log_rows}); opened/closed rows still recorded"
        )
    else:
        for c in changed:
            etype = "staff_changed" if any(k in c["diffs"] for k in ("pharmacist_count", "herbal_pharmacist_count")) else "info_changed"
            changelog_rows.append((c["id"], c["name"], etype, json.dumps(c["diffs"], ensure_ascii=False), now))

    statements = []
    for i in range(0, len(changelog_rows), 40):
        chunk = changelog_rows[i:i + 40]
        vals = ["(" + ", ".join(_sql_lit(x) for x in r) + ")" for r in chunk]
        statements.append(
            "INSERT INTO pharmacy_changelog (pharmacy_id, pharmacy_name, event_type, details, detected_at) VALUES "
            + ", ".join(vals) + ";"
        )
    if not changed_changelog_skipped and staff_history_rows:
        for i in range(0, len(staff_history_rows), 40):
            chunk = staff_history_rows[i:i + 40]
            vals = ["(" + ", ".join(_sql_lit(x) for x in r) + ")" for r in chunk]
            statements.append(
                "INSERT OR IGNORE INTO pharmacy_staff_history "
                "(pharmacy_id, ykiho, pharmacy_name, prev_pharmacist_count, new_pharmacist_count, "
                "prev_herbal_pharmacist_count, new_herbal_pharmacist_count, source, observed_at) VALUES "
                + ", ".join(vals) + ";"
            )
    if closed:
        closed_sorted = sorted(closed)
        for i in range(0, len(closed_sorted), 80):
            id_list = ", ".join(_sql_lit(pid) for pid in closed_sorted[i:i + 80])
            statements.append(
                f"UPDATE pharmacies SET business_status='폐업', business_status_code='03', updated_at={_sql_lit(now)} "
                f"WHERE id IN ({id_list});"
            )
    client.execute_statements(statements)

    return {
        "new_count": len(opened),
        "closed_count": len(closed),
        "changed_count": len(changed),
        "changed_changelog_skipped": changed_changelog_skipped,
    }


def d1_prune_old_changelog(client: D1Client, retention_days: int = 90) -> int:
    if retention_days <= 0:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    res = client.execute(
        "DELETE FROM pharmacy_changelog WHERE event_type IN ('staff_changed', 'info_changed') AND detected_at < ?",
        [cutoff],
    )
    return int((res.get("meta") or {}).get("changes") or 0)


def d1_log_sync(
    client: D1Client,
    sync_type: str,
    started_at: str,
    status: str,
    pharmacy_count: int = 0,
    animal_count: int = 0,
    staff_count: int = 0,
    errors=None,
    metadata=None,
    new_pharmacies: int = 0,
    closed_pharmacies: int = 0,
    changed_pharmacies: int = 0,
):
    now = datetime.now(timezone.utc).isoformat()
    errors_json = redact_secrets(json.dumps(errors, ensure_ascii=False)) if errors is not None else None
    meta_json = redact_secrets(json.dumps(metadata, ensure_ascii=False)) if metadata is not None else None
    client.execute(
        "INSERT INTO sync_log (sync_type, started_at, completed_at, status, pharmacy_count, "
        "animal_count, staff_count, errors, metadata, new_pharmacies, closed_pharmacies, changed_pharmacies) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            sync_type, started_at, now, status, pharmacy_count, animal_count,
            staff_count, errors_json, meta_json, new_pharmacies, closed_pharmacies, changed_pharmacies,
        ],
    )
