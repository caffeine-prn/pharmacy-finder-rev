#!/usr/bin/env python3
"""One-shot migration: snapshot all public/batch tables from Cloudflare D1 (read-only)
into a local SQLite master DB, upload to private R2 (master/pharmacy-finder.db.gz),
and export public JSON bundles to R2 public bucket.
"""
import argparse
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from load.d1_client import D1Client
from load.sqlite_r2_client import LocalSqliteR2Client, export_public_r2_bundles

TABLES_TO_MIGRATE = (
    ("pharmacies", "id"),
    ("pharmacy_staff", "id"),
    ("hira_staff_lookup_raw", "rowid"),
    ("hira_opclo_raw", "rowid"),
    ("pharmacy_changelog", "id"),
    ("data_freshness", "source"),
    ("sync_log", "id"),
)


def _fetch_all_d1_rows(d1: D1Client, table: str, order_col: str, page_size: int = 2000) -> list[dict]:
    total = int(d1.query(f"SELECT COUNT(*) AS c FROM {table}")[0]["c"])
    rows: list[dict] = []
    offset = 0
    while offset < total:
        batch = d1.query(
            f"SELECT * FROM {table} ORDER BY {order_col} ASC LIMIT ? OFFSET ?",
            [page_size, offset],
        )
        if not batch:
            break
        rows.extend(batch)
        offset += len(batch)
    return rows


def migrate(upload: bool = True, out_db: str | None = None, markers_out: str | None = None) -> dict:
    d1 = D1Client()
    db_path = Path(out_db) if out_db else Path(tempfile.gettempdir()) / "pharmacy-finder-migrate.db"
    if db_path.exists():
        db_path.unlink()

    local = LocalSqliteR2Client(db_path=db_path, auto_download=False)
    conn = local._ensure_open()

    counts = {}
    for table, order_col in TABLES_TO_MIGRATE:
        rows = _fetch_all_d1_rows(d1, table, order_col)
        if rows:
            cols = list(rows[0].keys())
            col_list = ", ".join(cols)
            placeholders = ", ".join("?" for _ in cols)
            sql = f"INSERT OR REPLACE INTO {table} ({col_list}) VALUES ({placeholders})"
            with conn:
                conn.executemany(sql, [[r.get(c) for c in cols] for r in rows])
            local.dirty = True
        local_cnt = int(local.query(f"SELECT COUNT(*) AS c FROM {table}")[0]["c"])
        if local_cnt != len(rows):
            raise RuntimeError(f"Row count mismatch for {table}: d1={len(rows)} vs sqlite={local_cnt}")
        counts[table] = local_cnt
        print(f"  Migrated {table}: {local_cnt:,} rows", flush=True)

    result = {"counts": counts, "db_path": str(db_path)}
    if upload:
        bundle_stats = export_public_r2_bundles(
            local,
            markers_output_path=markers_out,
            include_markers=True,
            include_catalog=True,
            include_staff=True,
            include_sync_status=True,
        )
        db_gz_bytes = local.flush(force=True, close=True)
        result["master_db_gz_bytes"] = db_gz_bytes
        result["bundle_stats"] = bundle_stats
        print(f"  Uploaded master/pharmacy-finder.db.gz ({db_gz_bytes:,} B)", flush=True)
        print(f"  Uploaded public bundles: {bundle_stats}", flush=True)
    else:
        local.close()
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Build SQLite locally without uploading to R2")
    parser.add_argument("--out-db", default="", help="Optional local SQLite destination path")
    parser.add_argument("--markers-out", default="", help="Optional local markers.json path")
    args = parser.parse_args()
    migrate(
        upload=not args.dry_run,
        out_db=args.out_db or None,
        markers_out=args.markers_out or None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
