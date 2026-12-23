#!/usr/bin/env python3
"""Repair stale zombie hira_staff_lookup_raw rows and recover rotated HIRA ykihos
for affected herbal/cross-employed pharmacies in R2 master SQLite.
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from load.d1_client import _sql_lit, d1_upsert_staff_lookup_result
from load.sqlite_r2_client import LocalSqliteR2Client, export_public_r2_bundles
from run_staff_lookup_batch import _try_recover_rotated_ykiho


def run_repair(upload: bool = True, recover_herbal_limit: int = 30) -> dict:
    api_key = os.environ.get("DRUG_API_KEY", "").strip()
    client = LocalSqliteR2Client(auto_download=True)

    # 1. Identify herbal/cross zombie rows where pharmacies=(0,0) but raw still has 072
    herbal_zombies = client.query(
        """
        SELECT p.id, p.ykiho, p.name, p.sido, p.sigungu, p.address, p.road_address,
               p.phone, p.longitude, p.latitude, p.hira_staff_fetched_at
        FROM pharmacies p
        WHERE p.hira_staff_fetched_at IS NOT NULL
          AND p.pharmacist_count = 0 AND p.herbal_pharmacist_count = 0
          AND p.business_status IN ('영업/정상', '영업중')
          AND p.mois_closed_date IS NULL
          AND EXISTS (
            SELECT 1 FROM hira_staff_lookup_raw r
            WHERE r.ykiho = p.ykiho AND r.staff_type_code = '072' AND r.staff_count > 0
          )
        ORDER BY p.hira_staff_fetched_at DESC
        LIMIT ?
        """,
        [recover_herbal_limit],
    )

    recovered = []
    if api_key and herbal_zombies:
        for p in herbal_zombies:
            old_yk = p["ykiho"]
            stale_raw = client.query(
                "SELECT staff_type_code, staff_count FROM hira_staff_lookup_raw WHERE ykiho = ?",
                [old_yk],
            )
            stale_p = sum(int(r["staff_count"] or 0) for r in stale_raw if r["staff_type_code"] == "071")
            stale_h = sum(int(r["staff_count"] or 0) for r in stale_raw if r["staff_type_code"] == "072")

            rec_yk, rec_rows, rec_total = _try_recover_rotated_ykiho(
                api_key, client, p, max_retries=2, timeout=30.0
            )
            if rec_yk and rec_rows is not None and rec_total is not None:
                # Remove bogus (stale_p, stale_h) -> (0, 0) history rows created by the dead ykiho
                client.execute_statements([
                    f"DELETE FROM pharmacy_staff_history WHERE (pharmacy_id={_sql_lit(p['id'])} OR ykiho={_sql_lit(old_yk)}) "
                    "AND new_pharmacist_count=0 AND new_herbal_pharmacist_count=0;",
                    # Restore pre-zero baseline on pharmacies so upsert records ONLY the true delta
                    f"UPDATE pharmacies SET pharmacist_count={stale_p}, herbal_pharmacist_count={stale_h} "
                    f"WHERE id={_sql_lit(p['id'])};",
                ])
                now = datetime.now(timezone.utc).isoformat()
                d1_upsert_staff_lookup_result(
                    client,
                    p,
                    rec_rows,
                    rec_total,
                    fetched_at=now,
                    new_ykiho=rec_yk,
                )
                new_p = sum(int(r.get("staff_count") or 0) for r in rec_rows if r.get("staff_type_code") == "071")
                new_h = sum(int(r.get("staff_count") or 0) for r in rec_rows if r.get("staff_type_code") == "072")
                recovered.append({
                    "id": p["id"],
                    "name": p["name"],
                    "old": [stale_p, stale_h],
                    "new": [new_p, new_h],
                    "new_ykiho_prefix": rec_yk[:12],
                })
                print(f"  RECOVERED {p['name']} ({p['id']}): ({stale_p},{stale_h}) -> ({new_p},{new_h})", flush=True)
            time.sleep(0.5)

    # 2. Clean ALL remaining stale zombie rows in hira_staff_lookup_raw & pharmacy_staff
    # Case A: pharmacies refreshed to (0, 0) -> delete all stale raw/staff rows for that ykiho
    zero_yk_rows = client.query(
        """
        SELECT p.ykiho FROM pharmacies p
        WHERE p.hira_staff_fetched_at IS NOT NULL
          AND p.pharmacist_count = 0 AND p.herbal_pharmacist_count = 0
          AND EXISTS (SELECT 1 FROM hira_staff_lookup_raw r WHERE r.ykiho = p.ykiho)
        """
    )
    zero_ykihos = [r["ykiho"] for r in zero_yk_rows if r.get("ykiho")]
    stmts = []
    for yk in zero_ykihos:
        stmts.append(f"DELETE FROM hira_staff_lookup_raw WHERE ykiho={_sql_lit(yk)};")
        stmts.append(f"DELETE FROM pharmacy_staff WHERE ykiho={_sql_lit(yk)};")

    # Case B: partial stale rows (e.g., pharmacist_count=0 but raw still has 071>0, or herbal=0 but raw has 072>0)
    stmts.append(
        """
        DELETE FROM hira_staff_lookup_raw
        WHERE staff_type_code = '071' AND staff_count > 0
          AND ykiho IN (
            SELECT ykiho FROM pharmacies
            WHERE ykiho IS NOT NULL AND hira_staff_fetched_at IS NOT NULL AND pharmacist_count = 0
          );
        """
    )
    stmts.append(
        """
        DELETE FROM hira_staff_lookup_raw
        WHERE staff_type_code = '072' AND staff_count > 0
          AND ykiho IN (
            SELECT ykiho FROM pharmacies
            WHERE ykiho IS NOT NULL AND hira_staff_fetched_at IS NOT NULL AND herbal_pharmacist_count = 0
          );
        """
    )
    stmts.append(
        """
        DELETE FROM pharmacy_staff
        WHERE staff_type_code = '071' AND staff_count > 0
          AND ykiho IN (
            SELECT ykiho FROM pharmacies
            WHERE ykiho IS NOT NULL AND hira_staff_fetched_at IS NOT NULL AND pharmacist_count = 0
          );
        """
    )
    stmts.append(
        """
        DELETE FROM pharmacy_staff
        WHERE staff_type_code = '072' AND staff_count > 0
          AND ykiho IN (
            SELECT ykiho FROM pharmacies
            WHERE ykiho IS NOT NULL AND hira_staff_fetched_at IS NOT NULL AND herbal_pharmacist_count = 0
          );
        """
    )
    client.execute_statements(stmts)

    remaining_zombies = client.query(
        """
        SELECT COUNT(*) AS c FROM pharmacies p
        WHERE p.hira_staff_fetched_at IS NOT NULL
          AND p.pharmacist_count = 0 AND p.herbal_pharmacist_count = 0
          AND EXISTS (SELECT 1 FROM hira_staff_lookup_raw r WHERE r.ykiho = p.ykiho)
        """
    )[0]["c"]

    result = {
        "herbal_zombies_checked": len(herbal_zombies),
        "recovered_rotated_ykiho": recovered,
        "cleared_zero_zombie_pharmacies": len(zero_ykihos),
        "remaining_zombies": remaining_zombies,
    }

    if upload:
        bundle_stats = export_public_r2_bundles(
            client,
            include_markers=True,
            include_catalog=True,
            include_staff=True,
            include_staff_history=True,
            include_sync_status=False,
        )
        db_bytes = client.flush(force=True, close=True)
        result["master_db_gz_bytes"] = db_bytes
        result["bundle_stats"] = bundle_stats
    else:
        client.close()
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    res = run_repair(upload=not args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
