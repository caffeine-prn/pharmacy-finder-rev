#!/usr/bin/env python3
"""Backfill pharmacy_staff_history in R2 master SQLite from the 2026-12-09 archive
and recent pharmacy_changelog staff_changed entries, then export staff-history.json.gz.
"""
import argparse
import gzip
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from load.r2_storage import (
    DEFAULT_BACKUP_BUCKET,
    STAFF_HISTORY_ARCHIVE_KEY,
    download_r2_bytes_optional,
)
from load.sqlite_r2_client import LocalSqliteR2Client, export_public_r2_bundles


def extract_archive_transitions(
    lines: list[str],
    ykiho_to_meta: dict[str, tuple[str | None, str]],
) -> list[tuple]:
    """Reconstruct real (pharmacist, herbal_pharmacist) transitions from trigger-based archive rows."""
    by_ykiho: dict[str, list[dict]] = defaultdict(list)
    for line in lines:
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        yk = (row.get("ykiho") or "").strip()
        code = str(row.get("staff_type_code") or "").strip()
        if not yk or code not in ("071", "072"):
            continue
        by_ykiho[yk].append(row)

    events: list[tuple] = []
    for yk, rows in by_ykiho.items():
        rows.sort(key=lambda r: (str(r.get("observed_at") or ""), int(r.get("id") or 0)))

        # Group trigger rows from the same update instant + data_period
        batches: list[tuple[str, str, list[dict]]] = []
        for r in rows:
            obs = str(r.get("observed_at") or "")
            bucket_key = obs[:19]
            period = str(r.get("data_period") or "")
            if batches and batches[-1][0] == bucket_key and batches[-1][1] == period:
                batches[-1][2].append(r)
            else:
                batches.append((bucket_key, period, [r]))

        pid, fallback_name = ykiho_to_meta.get(yk, (None, ""))
        state = {"071": 0, "072": 0}
        seen_initial = False

        for _, _, batch in batches:
            prev_p = state["071"]
            prev_h = state["072"]
            obs_ts = str(batch[-1].get("observed_at") or "")
            pname = next((str(r.get("pharmacy_name") or "").strip() for r in batch if r.get("pharmacy_name")), fallback_name)

            new_p = prev_p
            new_h = prev_h
            for r in batch:
                code = str(r.get("staff_type_code") or "").strip()
                cnt = int(r.get("staff_count") or 0)
                if code == "071":
                    new_p = cnt
                elif code == "072":
                    new_h = cnt

            if seen_initial and (new_p != prev_p or new_h != prev_h):
                events.append((
                    pid,
                    yk,
                    pname,
                    prev_p,
                    new_p,
                    prev_h,
                    new_h,
                    "archive_20261209",
                    obs_ts,
                ))

            state["071"] = new_p
            state["072"] = new_h
            seen_initial = True

    return events


def extract_changelog_transitions(client: LocalSqliteR2Client) -> list[tuple]:
    """Extract genuine post-2026-12-09 staff_changed entries from pharmacy_changelog."""
    pharm_rows = client.query("SELECT id, ykiho, name FROM pharmacies WHERE ykiho IS NOT NULL")
    by_id = {r["id"]: (r["ykiho"], r.get("name") or "") for r in pharm_rows if r.get("id") and r.get("ykiho")}

    logs = client.query(
        "SELECT pharmacy_id, pharmacy_name, details, detected_at "
        "FROM pharmacy_changelog "
        "WHERE event_type = 'staff_changed' AND detected_at >= '2026-12-10' "
        "ORDER BY detected_at ASC, id ASC"
    )
    events: list[tuple] = []
    for row in logs:
        pid = row.get("pharmacy_id")
        if not pid or pid not in by_id:
            continue
        yk, fallback_name = by_id[pid]
        raw_det = row.get("details")
        try:
            det = json.loads(raw_det) if isinstance(raw_det, str) else (raw_det or {})
        except Exception:
            continue
        if not isinstance(det, dict):
            continue
        p_diff = det.get("pharmacist_count")
        h_diff = det.get("herbal_pharmacist_count")
        old_p = int(p_diff.get("old", 0)) if isinstance(p_diff, dict) else 0
        new_p = int(p_diff.get("new", old_p)) if isinstance(p_diff, dict) else old_p
        old_h = int(h_diff.get("old", 0)) if isinstance(h_diff, dict) else 0
        new_h = int(h_diff.get("new", old_h)) if isinstance(h_diff, dict) else old_h

        # Skip uninitialized 0->N initial loads; keep genuine changes (old > 0 or herbal shift)
        if old_p == 0 and old_h == 0:
            continue
        if old_p == new_p and old_h == new_h:
            continue
        events.append((
            pid,
            yk,
            row.get("pharmacy_name") or fallback_name,
            old_p,
            new_p,
            old_h,
            new_h,
            "daily_sync",
            row.get("detected_at") or "",
        ))
    return events


def run_backfill(upload: bool = True) -> dict:
    client = LocalSqliteR2Client(auto_download=True)
    pharm_rows = client.query("SELECT id, ykiho, name FROM pharmacies WHERE ykiho IS NOT NULL")
    ykiho_to_meta = {r["ykiho"]: (r["id"], r.get("name") or "") for r in pharm_rows if r.get("ykiho")}

    backup_bucket = os.environ.get("CF_R2_BACKUP_BUCKET", "").strip() or DEFAULT_BACKUP_BUCKET
    gz_bytes = download_r2_bytes_optional(backup_bucket, STAFF_HISTORY_ARCHIVE_KEY)
    archive_events: list[tuple] = []
    if gz_bytes:
        lines = gzip.decompress(gz_bytes).decode("utf-8").splitlines()
        archive_events = extract_archive_transitions(lines, ykiho_to_meta)

    changelog_events = extract_changelog_transitions(client)
    all_events = archive_events + changelog_events

    conn = client._ensure_open()
    with conn:
        conn.executemany(
            "INSERT OR IGNORE INTO pharmacy_staff_history "
            "(pharmacy_id, ykiho, pharmacy_name, prev_pharmacist_count, new_pharmacist_count, "
            "prev_herbal_pharmacist_count, new_herbal_pharmacist_count, source, observed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            all_events,
        )
    client.dirty = True

    total_rows = int(client.query("SELECT COUNT(*) AS c FROM pharmacy_staff_history")[0]["c"])
    total_pharmacies = int(client.query("SELECT COUNT(DISTINCT ykiho) AS c FROM pharmacy_staff_history")[0]["c"])
    result = {
        "archive_events_extracted": len(archive_events),
        "changelog_events_extracted": len(changelog_events),
        "stored_rows": total_rows,
        "stored_pharmacies": total_pharmacies,
    }

    if upload:
        bundle_stats = export_public_r2_bundles(
            client,
            include_markers=False,
            include_catalog=False,
            include_staff=False,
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
    res = run_backfill(upload=not args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
