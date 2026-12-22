"""Local SQLite + Cloudflare R2 master DB client and public R2 JSON bundle exporter.

Replaces Cloudflare D1 as the batch ETL warehouse so bulk public-data syncs incur
zero D1 row writes while keeping exact SQLite SQL compatibility with D1Client.
"""
import json
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from load.cdn_json import generate_markers_json
from load.d1_client import (
    D1Client,
    _normalize_bool_fields,
    d1_fetch_active_pharmacies_for_markers,
    is_d1_enabled,
)
from load.r2_storage import (
    CATALOG_JSON_GZ_KEY,
    MASTER_DB_KEY,
    STAFF_HISTORY_JSON_GZ_KEY,
    STAFF_LOOKUP_JSON_GZ_KEY,
    SYNC_STATUS_JSON_KEY,
    download_master_sqlite,
    r2_configured,
    upload_master_sqlite,
    upload_public_gzip_json,
    upload_public_json,
    upload_public_json_obj,
)

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "d1_schema.sql"
DEFAULT_LOCAL_DB_PATH = "/tmp/pharmacy-finder-master.db"


def is_sqlite_r2_enabled() -> bool:
    backend = os.environ.get("STORAGE_BACKEND", "").strip().lower()
    if backend in ("sqlite_r2", "r2_sqlite", "r2", "sqlite"):
        return True
    if backend in ("d1", "supabase"):
        return False
    # Default to SQLite+R2 when R2 credentials are configured without D1 database ID
    return r2_configured() and not is_d1_enabled()


def _parse_json_safe(value, fallback):
    if value is None or value == "":
        return fallback
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except Exception:
        return fallback


class LocalSqliteR2Client(D1Client):
    """Drop-in D1Client-compatible local SQLite client backed by R2 backup snapshot."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        bucket: str | None = None,
        key: str = MASTER_DB_KEY,
        auto_download: bool = True,
    ):
        self.account_id = os.environ.get("CF_ACCOUNT_ID", "").strip()
        self.api_token = os.environ.get("CF_API_TOKEN", "").strip()
        self.database_id = "sqlite-r2"
        self.url = ""
        self.bucket = bucket
        self.key = key
        self.db_path = Path(
            db_path or os.environ.get("R2_MASTER_SQLITE_PATH", "").strip() or DEFAULT_LOCAL_DB_PATH
        )
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.dirty = False
        self.downloaded_from_r2 = False
        self.conn: sqlite3.Connection | None = None

        if auto_download and r2_configured():
            self.downloaded_from_r2 = download_master_sqlite(
                self.db_path, bucket=self.bucket, key=self.key
            )

        self._open_connection()
        self._ensure_schema()

    def _open_connection(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute("PRAGMA synchronous=OFF;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        self.conn = conn

    def _ensure_schema(self) -> None:
        if SCHEMA_PATH.exists():
            assert self.conn is not None
            self.conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            self.conn.commit()

    def _ensure_open(self) -> sqlite3.Connection:
        if self.conn is None:
            self._open_connection()
        assert self.conn is not None
        return self.conn

    def execute(self, sql: str, params: list | None = None, max_retries: int = 3) -> dict:
        conn = self._ensure_open()
        cur = conn.execute(sql, params or [])
        stripped = sql.lstrip().upper()
        is_read = stripped.startswith("SELECT") or stripped.startswith("PRAGMA") or stripped.startswith("WITH")
        if cur.description is not None:
            results = [dict(row) for row in cur.fetchall()]
        else:
            results = []
        if not is_read:
            conn.commit()
            self.dirty = True
        changes = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
        return {
            "results": results,
            "meta": {
                "changes": changes,
                "last_row_id": cur.lastrowid or 0,
            },
        }

    def query(self, sql: str, params: list | None = None) -> list[dict]:
        return self.execute(sql, params=params).get("results") or []

    def execute_statements(self, statements: list[str]) -> int:
        if not statements:
            return 0
        conn = self._ensure_open()
        executed = 0
        with conn:
            for stmt in statements:
                s = stmt.strip()
                if not s:
                    continue
                conn.execute(s)
                executed += 1
        if executed:
            self.dirty = True
        return executed

    def flush(self, force: bool = False, close: bool = False) -> int:
        """Commit local SQLite and upload gzipped snapshot to R2 private bucket."""
        if self.conn is not None:
            self.conn.commit()
            if self.dirty or force:
                self.conn.execute("PRAGMA optimize;")
                self.conn.commit()
            self.conn.close()
            self.conn = None

        uploaded_bytes = 0
        if (self.dirty or force) and r2_configured():
            uploaded_bytes = upload_master_sqlite(self.db_path, bucket=self.bucket, key=self.key)
            self.dirty = False

        if not close:
            self._open_connection()
        return uploaded_bytes

    def close(self) -> None:
        if self.conn is not None:
            self.conn.commit()
            self.conn.close()
            self.conn = None


CATALOG_COLUMNS = (
    "id", "ykiho", "name", "category", "sido", "sigungu",
    "address", "road_address", "phone", "open_date",
    "mois_license_date", "mois_closed_date", "mois_detail_status_code",
    "mois_detail_status_name", "mois_data_updated_at",
    "hira_open_date", "hira_last_event_type", "hira_last_event_date",
    "hira_staff_fetched_at", "hira_staff_total_count",
    "longitude", "latitude", "business_status", "business_status_code",
    "has_ykiho", "is_animal_pharmacy", "is_herbal_pharmacy", "is_cross_employed",
    "pharmacist_count", "herbal_pharmacist_count",
    "hours_mon", "hours_tue", "hours_wed", "hours_thu",
    "hours_fri", "hours_sat", "hours_sun", "hours_hol",
    "source", "created_at", "updated_at",
)


def build_pharmacies_catalog_payload(client: D1Client) -> dict:
    cols = ", ".join(CATALOG_COLUMNS)
    rows = client.query(
        f"SELECT {cols} FROM pharmacies ORDER BY sido ASC, sigungu ASC, name ASC, id ASC"
    )
    normalized = []
    for row in rows:
        item = _normalize_bool_fields(dict(row))
        item["pharmacist_count"] = int(item.get("pharmacist_count") or 0)
        item["herbal_pharmacist_count"] = int(item.get("herbal_pharmacist_count") or 0)
        normalized.append(item)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(normalized),
        "pharmacies": normalized,
    }


def build_staff_lookup_payload(client: D1Client) -> dict:
    rows = client.query(
        "SELECT ykiho, pharmacy_name, staff_type_code, staff_type_name, staff_count, fetched_at "
        "FROM hira_staff_lookup_raw ORDER BY ykiho ASC, staff_type_code ASC"
    )
    by_ykiho: dict[str, dict] = {}
    for row in rows:
        yk = (row.get("ykiho") or "").strip()
        if not yk:
            continue
        entry = by_ykiho.setdefault(yk, {"f": None, "p": "", "r": []})
        fa = row.get("fetched_at")
        if fa and (not entry["f"] or str(fa) > str(entry["f"])):
            entry["f"] = fa
        if not entry["p"] and row.get("pharmacy_name"):
            entry["p"] = row["pharmacy_name"]
        entry["r"].append([
            row.get("staff_type_code") or "",
            row.get("staff_type_name") or "",
            int(row.get("staff_count") or 0),
        ])
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(by_ykiho),
        "by_ykiho": by_ykiho,
    }


def build_staff_history_payload(client: D1Client, max_per_pharmacy: int = 30) -> dict:
    """Export per-ykiho staff count change history sorted newest-first."""
    rows = client.query(
        "SELECT ykiho, prev_pharmacist_count, new_pharmacist_count, "
        "prev_herbal_pharmacist_count, new_herbal_pharmacist_count, source, observed_at "
        "FROM pharmacy_staff_history "
        "WHERE prev_pharmacist_count != new_pharmacist_count "
        "   OR prev_herbal_pharmacist_count != new_herbal_pharmacist_count "
        "ORDER BY ykiho ASC, observed_at DESC, id DESC"
    )
    by_ykiho: dict[str, list] = {}
    event_count = 0
    for row in rows:
        yk = (row.get("ykiho") or "").strip()
        if not yk:
            continue
        bucket = by_ykiho.setdefault(yk, [])
        if len(bucket) >= max_per_pharmacy:
            continue
        bucket.append([
            row.get("observed_at") or "",
            int(row.get("prev_pharmacist_count") or 0),
            int(row.get("new_pharmacist_count") or 0),
            int(row.get("prev_herbal_pharmacist_count") or 0),
            int(row.get("new_herbal_pharmacist_count") or 0),
            row.get("source") or "hira_staff_lookup",
        ])
        event_count += 1
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(by_ykiho),
        "event_count": event_count,
        "by_ykiho": by_ykiho,
    }


def build_sync_status_payload(client: D1Client) -> dict:
    freshness = client.query(
        "SELECT source, last_sync, data_date, record_count, notes "
        "FROM data_freshness ORDER BY last_sync DESC"
    )
    raw_logs = client.query(
        "SELECT id, sync_type, started_at, completed_at, status, pharmacy_count, "
        "animal_count, staff_count, errors, metadata, new_pharmacies, "
        "closed_pharmacies, changed_pharmacies "
        "FROM sync_log ORDER BY started_at DESC LIMIT 20"
    )
    sync_logs = []
    for row in raw_logs:
        item = dict(row)
        item["errors"] = _parse_json_safe(item.get("errors"), None)
        item["metadata"] = _parse_json_safe(item.get("metadata"), None)
        sync_logs.append(item)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "freshness": freshness,
        "syncLogs": sync_logs,
    }


def export_public_r2_bundles(
    client: D1Client,
    markers_output_path: str | Path | None = None,
    include_markers: bool = True,
    include_catalog: bool = True,
    include_staff: bool = True,
    include_staff_history: bool = True,
    include_sync_status: bool = True,
) -> dict:
    """Export all public static JSON bundles from master DB to Cloudflare R2 public bucket."""
    stats: dict[str, int] = {}

    if include_markers:
        marker_pharmacies = d1_fetch_active_pharmacies_for_markers(client)
        stats["markers_source_rows"] = len(marker_pharmacies)
        if markers_output_path:
            target = Path(markers_output_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            generate_markers_json(marker_pharmacies, str(target))
            if r2_configured():
                stats["markers_bytes"] = upload_public_json(target, "markers.json")
        else:
            with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
                tmp_path = Path(tf.name)
            try:
                generate_markers_json(marker_pharmacies, str(tmp_path))
                if r2_configured():
                    stats["markers_bytes"] = upload_public_json(tmp_path, "markers.json")
            finally:
                tmp_path.unlink(missing_ok=True)

    if include_catalog and r2_configured():
        catalog = build_pharmacies_catalog_payload(client)
        stats["catalog_count"] = catalog["count"]
        stats["catalog_bytes"] = upload_public_gzip_json(catalog, CATALOG_JSON_GZ_KEY)

    if include_staff and r2_configured():
        staff_payload = build_staff_lookup_payload(client)
        stats["staff_ykiho_count"] = staff_payload["count"]
        stats["staff_bytes"] = upload_public_gzip_json(staff_payload, STAFF_LOOKUP_JSON_GZ_KEY)

    if include_staff_history and r2_configured():
        history_payload = build_staff_history_payload(client)
        stats["staff_history_pharmacies"] = history_payload["count"]
        stats["staff_history_events"] = history_payload["event_count"]
        stats["staff_history_bytes"] = upload_public_gzip_json(history_payload, STAFF_HISTORY_JSON_GZ_KEY)

    if include_sync_status and r2_configured():
        sync_status = build_sync_status_payload(client)
        stats["sync_status_bytes"] = upload_public_json_obj(sync_status, SYNC_STATUS_JSON_KEY)

    return stats
