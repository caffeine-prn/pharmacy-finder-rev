#!/usr/bin/env python3
"""Daily pharmacy data sync orchestrator."""
import os
import sys
import time
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from utils.logger import setup_logger
from utils.redaction import redact_secrets
from sources.localdata import download_and_parse_pharmacy, download_and_parse_animal
from sources.mois_api import fetch_mois_records
from sources.hira_pharmacy import (
    DEFAULT_HIRA_DELAY_SECONDS,
    DEFAULT_HIRA_MAX_RETRIES,
    DEFAULT_HIRA_MAX_WORKERS,
    DEFAULT_HIRA_TIMEOUT_SECONDS,
    fetch_all_hira_pharmacies,
    fetch_hira_opclo_events,
    fetch_hira_region_slice,
    load_hira_snapshot_csv,
    opclo_events_as_hira_candidates,
    select_rolling_region_units,
)
from sources.nmc_pharmacy import fetch_all_nmc_pharmacies
from sources.hira_staff import (
    DEFAULT_STAFF_MAX_RETRIES,
    DEFAULT_STAFF_TIMEOUT_SECONDS,
    HiraStaffAPIError,
    fetch_staff_lookup,
    parse_staff_xlsx,
    sum_staff_count,
)
from transform.coordinate import convert_batch
from transform.matcher import (
    apply_hira_opclo_status,
    match_localdata_to_hira,
    match_to_animal,
    classify_herbal,
)
from transform.normalizer import normalize_name, extract_sido_sigungu
from load.supabase_loader import (
    get_client, upsert_pharmacies, upsert_staff,
    update_freshness, log_sync, detect_changes, upsert_mois_raw,
    upsert_hira_opclo_raw, fetch_staff_lookup_candidates,
    fetch_staff_lookup_updates, upsert_staff_lookup_result,
    fetch_active_pharmacies_for_markers,
    fetch_existing_hira_candidates,
    fetch_pharmacy_staff_map, fetch_hira_opclo_open_candidates,
    fetch_mois_cached_records, prune_old_changelog,
)
from load.cdn_json import generate_markers_json
from load.r2_storage import r2_configured, upload_public_json
from load.sqlite_r2_client import LocalSqliteR2Client, export_public_r2_bundles

log = setup_logger()

DEFAULT_STAFF_XLSX_PATH = "asset/12.의료기관별상세정보서비스_10_기타인력정보 2026.9.csv"
DEFAULT_HIRA_SNAPSHOT_CSV_PATH = "asset/2.약국정보서비스 2026.9.csv"
DEFAULT_STAFF_LOOKUP_BASELINE_DATE = "2026-10-01"
DEFAULT_MIN_HIRA_PHARMACIES = 20000
DEFAULT_MIN_HIRA_MATCH_RATIO = 0.85
DEFAULT_MIN_HERBAL_PHARMACIES = 650


class StageLog:
    def __init__(self):
        self.rows = []

    def start(self, key: str, label: str, **metadata):
        row = {
            "key": key,
            "label": label,
            "status": "running",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "_started_perf": time.perf_counter(),
        }
        if metadata:
            row["metadata"] = metadata
        self.rows.append(row)
        return row

    def success(self, row: dict, count: int | None = None, **metadata):
        self._finish(row, "success", count=count, metadata=metadata)

    def partial(self, row: dict, count: int | None = None, error: str | None = None, **metadata):
        self._finish(row, "partial", count=count, error=error, metadata=metadata)

    def failed(self, row: dict, error: Exception | str, count: int | None = None, **metadata):
        self._finish(row, "failed", count=count, error=str(error), metadata=metadata)

    def _finish(
        self,
        row: dict,
        status: str,
        count: int | None = None,
        error: str | None = None,
        metadata: dict | None = None,
    ):
        row["status"] = status
        row["completed_at"] = datetime.now(timezone.utc).isoformat()
        started_perf = row.pop("_started_perf", None)
        if started_perf is not None:
            row["duration_ms"] = int((time.perf_counter() - started_perf) * 1000)
        if count is not None:
            row["count"] = count
        if error:
            row["error"] = error
        if metadata:
            row.setdefault("metadata", {}).update(metadata)

    def public_rows(self):
        return [{k: v for k, v in row.items() if not k.startswith("_")} for row in self.rows]


def _github_run_url() -> str | None:
    server = os.environ.get("GITHUB_SERVER_URL", "").rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return None


def _current_quarter_start(today: date) -> date:
    quarter_month = ((today.month - 1) // 3) * 3 + 1
    return date(today.year, quarter_month, 1)


def _parse_baseline_date(today: date) -> date:
    configured = os.environ.get("HIRA_BASELINE_DATE", "").strip()
    if configured:
        return datetime.strptime(configured, "%Y-%m-%d").date()
    return _current_quarter_start(today)


def _parse_date_env(name: str, default: str) -> date:
    return datetime.strptime(os.environ.get(name, default).strip(), "%Y-%m-%d").date()


def _parse_int_env(name: str, default: int | None = None) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    return int(raw)


def _parse_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


def _attach_operating_hours(pharmacies, nmc_data):
    nmc_by_name = {}
    for n in nmc_data:
        key = normalize_name(n["name"])
        nmc_by_name.setdefault(key, []).append(n)
    matched = 0
    for p in pharmacies:
        p_name = normalize_name(p["name"])
        candidates = nmc_by_name.get(p_name, [])
        for c in candidates:
            if (p.get("longitude") and c.get("longitude") and
                abs(p["longitude"] - c["longitude"]) < 0.002 and
                abs(p["latitude"] - c["latitude"]) < 0.002):
                for key in ("hours_mon", "hours_tue", "hours_wed", "hours_thu",
                           "hours_fri", "hours_sat", "hours_sun", "hours_hol"):
                    p[key] = c.get(key)
                p["nmc_id"] = c.get("hpid")
                matched += 1
                break
    log.info(f"Operating hours matched: {matched}/{len(pharmacies)}")


def _is_active_without_ykiho(pharmacy: dict) -> bool:
    return (
        not pharmacy.get("has_ykiho")
        and pharmacy.get("business_status_code") in (None, "", "01")
        and not pharmacy.get("mois_closed_date")
    )


def _missing_ykiho_watchlist(pharmacies: list[dict], limit: int = 20) -> list[dict]:
    watchlist = []
    for p in pharmacies:
        if not _is_active_without_ykiho(p):
            continue
        watchlist.append({
            "id": p.get("id") or p.get("localdata_id"),
            "name": p.get("name"),
            "sido": p.get("sido"),
            "sigungu": p.get("sigungu"),
            "open_date": p.get("mois_license_date") or p.get("open_date"),
            "road_address": p.get("road_address") or p.get("address"),
        })
    watchlist.sort(key=lambda row: (row.get("open_date") or "", row.get("name") or ""))
    return watchlist[:limit]


def _run_initial_staff_lookup(client, api_key: str, today_date: date, all_pharmacies: list[dict]) -> dict:
    if os.environ.get("STAFF_LOOKUP_ENABLED", "true").lower() in ("0", "false", "no"):
        log.info("  HIRA staff lookup backfill disabled")
        return {"candidates": 0, "looked_up": 0, "rows": 0, "errors": 0, "updates": {}}
    if not api_key:
        log.info("  HIRA staff lookup skipped: DRUG_API_KEY is not configured")
        return {"candidates": 0, "looked_up": 0, "rows": 0, "errors": 0, "updates": {}}

    baseline_date = _parse_date_env("STAFF_LOOKUP_BASELINE_DATE", DEFAULT_STAFF_LOOKUP_BASELINE_DATE)
    limit = _parse_int_env("STAFF_LOOKUP_LIMIT")
    delay = _parse_float_env("STAFF_LOOKUP_DELAY_SECONDS", 0.5)
    timeout = _parse_float_env("STAFF_LOOKUP_TIMEOUT_SECONDS", DEFAULT_STAFF_TIMEOUT_SECONDS)
    max_retries = _parse_int_env("STAFF_LOOKUP_MAX_RETRIES", DEFAULT_STAFF_MAX_RETRIES) or DEFAULT_STAFF_MAX_RETRIES
    cooldown_after = _parse_int_env("STAFF_LOOKUP_COOLDOWN_AFTER", 3) or 3
    cooldown_seconds = _parse_float_env("STAFF_LOOKUP_COOLDOWN_SECONDS", 30.0)
    circuit_breaker_threshold = _parse_int_env("STAFF_LOOKUP_CIRCUIT_BREAKER_THRESHOLD", 10) or 10

    candidates = fetch_staff_lookup_candidates(
        client,
        baseline_date=baseline_date,
        until_date=today_date,
        limit=limit,
    )
    log.info(
        "  HIRA staff lookup candidates: "
        f"{len(candidates)} (baseline={baseline_date.isoformat()}, limit={limit or 'none'})"
    )

    looked_up = 0
    raw_rows = 0
    failed = 0
    consecutive_errors = 0
    updates_by_ykiho = {}
    for index, pharmacy in enumerate(candidates, start=1):
        try:
            rows, total_count = fetch_staff_lookup(
                api_key,
                pharmacy["ykiho"],
                max_retries=max_retries,
                timeout=timeout,
            )
            row_count = upsert_staff_lookup_result(client, pharmacy, rows, total_count)
            pharmacist_count = sum_staff_count(rows, "071", "약사")
            herbal_pharmacist_count = sum_staff_count(rows, "072", "한약사")
            updates_by_ykiho[pharmacy["ykiho"]] = {
                "pharmacist_count": pharmacist_count,
                "herbal_pharmacist_count": herbal_pharmacist_count,
                "is_herbal_pharmacy": herbal_pharmacist_count > 0,
                "is_cross_employed": pharmacist_count > 0 and herbal_pharmacist_count > 0,
            }
            looked_up += 1
            raw_rows += row_count
            consecutive_errors = 0
            if index % 25 == 0 or index == len(candidates):
                log.info(f"  HIRA staff lookup progress: {index}/{len(candidates)}")
            if delay:
                time.sleep(delay)
        except Exception as e:
            failed += 1
            consecutive_errors += 1
            log.warning(
                "  HIRA staff lookup failed "
                f"for {pharmacy.get('name', '')} ({pharmacy.get('id', '')}): {e}"
            )
            if isinstance(e, HiraStaffAPIError) and e.permanent:
                log.error("  HIRA staff lookup stopped: permanent upstream error")
                break
            if consecutive_errors >= circuit_breaker_threshold:
                log.error(
                    f"  HIRA staff lookup stopped: {consecutive_errors} consecutive errors"
                )
                break
            if consecutive_errors % cooldown_after == 0 and cooldown_seconds > 0:
                log.warning(
                    f"  HIRA staff lookup cooling down for {cooldown_seconds:.1f}s "
                    f"after {consecutive_errors} consecutive errors"
                )
                time.sleep(cooldown_seconds)

    if updates_by_ykiho:
        for pharmacy in all_pharmacies:
            update = updates_by_ykiho.get(pharmacy.get("ykiho"))
            if update:
                pharmacy.update(update)

    log.info(
        "  HIRA staff lookup completed: "
        f"{looked_up} pharmacies, {raw_rows} raw rows, {failed} errors"
    )
    return {
        "candidates": len(candidates),
        "looked_up": looked_up,
        "rows": raw_rows,
        "errors": failed,
        "updates": updates_by_ykiho,
        "baseline_date": baseline_date.isoformat(),
    }


def _merge_staff_maps(
    xlsx_staff: dict[str, dict],
    db_staff: dict[str, dict],
    baseline_date: str = DEFAULT_STAFF_LOOKUP_BASELINE_DATE,
) -> dict[str, dict]:
    """Merge latest quarterly staff file with persisted DB pharmacy_staff.

    Quarterly CSV/XLSX is authoritative for pharmacies present in it unless DB has
    an on-demand HIRA API lookup newer than `baseline_date`; pharmacies missing
    from the quarterly file (opened afterwards) fall back to DB rows.
    """
    merged = {
        ykiho: {
            "pharmacist": info.get("pharmacist", 0),
            "herbal_pharmacist": info.get("herbal_pharmacist", 0),
        }
        for ykiho, info in (xlsx_staff or {}).items()
    }
    for ykiho, info in (db_staff or {}).items():
        fetched_at = info.get("hira_staff_fetched_at")
        is_newer_api = bool(fetched_at and str(fetched_at)[:10] >= baseline_date)
        if ykiho not in merged or is_newer_api:
            merged[ykiho] = {
                "pharmacist": info.get("pharmacist", 0),
                "herbal_pharmacist": info.get("herbal_pharmacist", 0),
                "hira_staff_fetched_at": fetched_at,
            }
        elif fetched_at:
            merged[ykiho]["hira_staff_fetched_at"] = fetched_at
    return merged


def _apply_staff_timestamps(pharmacies: list[dict], staff_map: dict[str, dict]) -> None:
    for pharmacy in pharmacies:
        ykiho = pharmacy.get("ykiho")
        if not ykiho:
            continue
        fetched_at = (staff_map.get(ykiho) or {}).get("hira_staff_fetched_at")
        if fetched_at and not pharmacy.get("hira_staff_fetched_at"):
            pharmacy["hira_staff_fetched_at"] = fetched_at


def _dedupe_hira_candidates(candidates: list[dict]) -> list[dict]:
    seen = set()
    result = []
    for item in candidates:
        ykiho = (item.get("ykiho") or "").strip()
        if not ykiho or ykiho in seen:
            continue
        seen.add(ykiho)
        result.append(item)
    return result


def _validate_sync_integrity(
    *,
    localdata_count: int,
    hira_candidate_count: int,
    matched_hira_count: int,
    herbal_count: int,
    min_hira_pharmacies: int,
    min_hira_match_ratio: float,
    min_herbal_pharmacies: int,
) -> list[str]:
    """Return a list of integrity failures that must block destructive DB/CDN overwrites."""
    failures = []
    if hira_candidate_count < min_hira_pharmacies:
        failures.append(
            f"HIRA candidate count too low: {hira_candidate_count} < {min_hira_pharmacies}"
        )
    if localdata_count > 0:
        match_ratio = matched_hira_count / localdata_count
        if match_ratio < min_hira_match_ratio:
            failures.append(
                f"HIRA match ratio too low: {matched_hira_count}/{localdata_count} "
                f"({match_ratio:.1%} < {min_hira_match_ratio:.0%})"
            )
    if herbal_count < min_herbal_pharmacies:
        failures.append(
            f"Herbal pharmacy count too low: {herbal_count} < {min_herbal_pharmacies}"
        )
    return failures


def _load_mois_or_localdata(api_key: str):
    raw_rows = []
    source_notes = []
    if not _parse_bool_env("MOIS_USE_DB_CACHE", False):
        try:
            log.info("Step 1: Fetching MOIS pharmacy APIs...")
            pharmacies, pharmacy_raw = fetch_mois_records(
                api_key,
                source="pharmacy",
                filters={"cond[SALS_STTS_CD::EQ]": "01"},
            )
            log.info(f"  MOIS pharmacies (active): {len(pharmacies)}")
            animals, animal_raw = fetch_mois_records(
                api_key,
                source="animal_pharmacy",
                filters={"cond[SALS_STTS_CD::EQ]": "01"},
            )
            log.info(f"  MOIS animal pharmacies (active): {len(animals)}")
            raw_rows = pharmacy_raw + animal_raw
            source_notes.append("mois_api")
            return pharmacies, animals, raw_rows, source_notes
        except Exception as e:
            safe_err = redact_secrets(str(e))
            log.warning(f"  MOIS APIs failed, falling back to LOCALDATA ZIPs: {safe_err}")
            source_notes.append(f"localdata_zip_fallback: {safe_err}")

        try:
            log.info("Step 1 fallback: Downloading LOCALDATA CSVs...")
            pharmacies = download_and_parse_pharmacy()
            log.info(f"  Pharmacies (active): {len(pharmacies)}")
            animals = download_and_parse_animal()
            log.info(f"  Animal pharmacies (active): {len(animals)}")
            return pharmacies, animals, raw_rows, source_notes
        except Exception as e:
            safe_err = redact_secrets(str(e))
            log.warning(f"  LOCALDATA ZIP fallback failed, falling back to R2/DB mois_facility_raw cache: {safe_err}")
            source_notes.append(f"mois_db_cache_fallback: {safe_err}")
    else:
        source_notes.append("mois_db_cache_requested")

    log.info("Step 1 fallback 2: Loading active MOIS records from Supabase mois_facility_raw...")
    client = get_client()
    pharmacies, animals = fetch_mois_cached_records(client)
    if not pharmacies:
        raise RuntimeError("Supabase mois_facility_raw cache returned 0 active pharmacies")
    log.info(f"  Cached MOIS pharmacies (active): {len(pharmacies)}")
    log.info(f"  Cached MOIS animal pharmacies (active): {len(animals)}")
    return pharmacies, animals, raw_rows, source_notes


def main():
    started_at = datetime.now(timezone.utc).isoformat()
    api_key = os.environ.get("DRUG_API_KEY", "")
    today_date = datetime.now(timezone.utc).date()
    today = today_date.strftime("%Y-%m-%d")
    hira_baseline_date = _parse_baseline_date(today_date)
    errors = []
    stages = StageLog()
    client = None
    pharmacy_count = 0
    staff_count = 0
    sync_metadata = {}

    log.info("=== Daily Pharmacy Sync Started ===")

    stage = stages.start("mois_source", "행안부 약국/동물약국 수집")
    localdata_pharmacies, localdata_animals, mois_raw_rows, source_notes = _load_mois_or_localdata(api_key)
    stages.success(
        stage,
        count=len(localdata_pharmacies),
        animal_count=len(localdata_animals),
        raw_rows=len(mois_raw_rows),
        source_notes=source_notes,
    )

    stage = stages.start("coordinates", "좌표 변환/지역 추출")
    log.info("  Converting EPSG:5174 → WGS84...")
    convert_batch(localdata_pharmacies)
    convert_batch(localdata_animals)

    for p in localdata_pharmacies:
        sido, sigungu = extract_sido_sigungu(p.get("road_address") or p.get("address", ""))
        p["sido"] = sido
        p["sigungu"] = sigungu
    stages.success(stage, count=len(localdata_pharmacies) + len(localdata_animals))

    # Step 2: HIRA Pharmacy API
    min_hira_pharmacies = _parse_int_env("MIN_HIRA_PHARMACIES", DEFAULT_MIN_HIRA_PHARMACIES) or DEFAULT_MIN_HIRA_PHARMACIES
    min_hira_match_ratio = _parse_float_env("MIN_HIRA_MATCH_RATIO", DEFAULT_MIN_HIRA_MATCH_RATIO)
    min_herbal_pharmacies = _parse_int_env("MIN_HERBAL_PHARMACIES", DEFAULT_MIN_HERBAL_PHARMACIES) or DEFAULT_MIN_HERBAL_PHARMACIES
    allow_hira_snapshot_fallback = _parse_bool_env("HIRA_ALLOW_SNAPSHOT_FALLBACK", False)
    skip_hira_api_for_snapshot = allow_hira_snapshot_fallback and _parse_bool_env("HIRA_SKIP_API_FOR_SNAPSHOT", False)
    hira_sync_mode = os.environ.get("HIRA_SYNC_MODE", "").strip().lower()
    if hira_sync_mode not in ("rolling", "full"):
        hira_sync_mode = "full"
    hira_rolling_cycle_days = _parse_int_env("HIRA_ROLLING_CYCLE_DAYS", 14) or 14
    hira_fetch_by_sido = _parse_bool_env("HIRA_FETCH_BY_SIDO", True)
    hira_max_workers = _parse_int_env("HIRA_MAX_WORKERS", DEFAULT_HIRA_MAX_WORKERS) or DEFAULT_HIRA_MAX_WORKERS
    hira_max_retries = _parse_int_env("HIRA_MAX_RETRIES", 2 if (allow_hira_snapshot_fallback or hira_sync_mode == "rolling") else DEFAULT_HIRA_MAX_RETRIES) or 2
    hira_delay = _parse_float_env("HIRA_DELAY_SECONDS", DEFAULT_HIRA_DELAY_SECONDS)
    hira_timeout = _parse_float_env("HIRA_TIMEOUT_SECONDS", DEFAULT_HIRA_TIMEOUT_SECONDS)
    used_hira_snapshot_fallback = False
    rolling_meta: dict = {}

    log.info(f"Step 2: Fetching HIRA pharmacy API (mode={hira_sync_mode})...")
    stage = stages.start(
        "hira_pharmacy",
        "HIRA 약국 기본목록 수집",
        mode=hira_sync_mode,
        by_sido=hira_fetch_by_sido,
        max_workers=hira_max_workers,
        max_retries=hira_max_retries,
        delay_seconds=hira_delay,
        timeout_seconds=hira_timeout,
        skipped_for_snapshot=skip_hira_api_for_snapshot,
    )
    if skip_hira_api_for_snapshot:
        log.info("  Skipping HIRA primary API (HIRA_SKIP_API_FOR_SNAPSHOT=true); using quarterly snapshot")
        hira_pharmacies = []
        stages.success(stage, count=0, skipped_for_snapshot=True)
    elif hira_sync_mode == "rolling":
        cycle_day, rolling_regions = select_rolling_region_units(today_date, cycle_days=hira_rolling_cycle_days)
        region_labels = [r[1] for r in rolling_regions]
        log.info(
            f"  HIRA 14-day rolling refresh day {cycle_day + 1}/{hira_rolling_cycle_days}: "
            f"{len(rolling_regions)} regions ({', '.join(region_labels)})"
        )
        raw_hira_pharmacies, succeeded_regions, failed_regions = fetch_hira_region_slice(
            api_key,
            rolling_regions,
            delay=hira_delay,
            max_retries=hira_max_retries,
            timeout=hira_timeout,
        )
        hira_pharmacies = _dedupe_hira_candidates(raw_hira_pharmacies)
        rolling_meta = {
            "cycle_day": cycle_day + 1,
            "cycle_days": hira_rolling_cycle_days,
            "target_regions": region_labels,
            "succeeded_regions": succeeded_regions,
            "failed_regions": failed_regions,
        }
        if failed_regions:
            errors.append(f"HIRA rolling partial ({len(failed_regions)}/{len(rolling_regions)} failed): {failed_regions[0]}")
            stages.partial(
                stage,
                count=len(hira_pharmacies),
                error=f"{len(failed_regions)}/{len(rolling_regions)} regions failed",
                **rolling_meta,
            )
        else:
            stages.success(stage, count=len(hira_pharmacies), **rolling_meta)
    else:
        try:
            raw_hira_pharmacies = fetch_all_hira_pharmacies(
                api_key,
                delay=hira_delay,
                max_retries=hira_max_retries,
                max_workers=hira_max_workers,
                timeout=hira_timeout,
                by_sido=hira_fetch_by_sido,
            )
            hira_pharmacies = _dedupe_hira_candidates(raw_hira_pharmacies)
            log.info(
                f"  HIRA pharmacies: {len(hira_pharmacies)} unique "
                f"(raw={len(raw_hira_pharmacies)})"
            )
            stages.success(
                stage,
                count=len(hira_pharmacies),
                raw_count=len(raw_hira_pharmacies),
            )
        except Exception as e:
            log.error(f"  HIRA API failed: {e}")
            hira_pharmacies = []
            errors.append(f"HIRA: {e}")
            stages.failed(stage, e)

    # Guard immediately in full mode if HIRA primary list failed and snapshot fallback is not requested
    if hira_sync_mode != "rolling" and len(hira_pharmacies) < min_hira_pharmacies and not allow_hira_snapshot_fallback:
        guard_msg = (
            f"Sync aborted before DB/markers write: HIRA pharmacy list incomplete "
            f"({len(hira_pharmacies)} < {min_hira_pharmacies}). Existing DB and markers.json preserved."
        )
        log.error(f"  {guard_msg}")
        errors.append(guard_msg)
        stage = stages.start("integrity_guard", "데이터 무결성 가드")
        stages.failed(stage, guard_msg, hira_count=len(hira_pharmacies), min_required=min_hira_pharmacies)
        try:
            client = get_client()
            sync_metadata = {
                "source_notes": source_notes,
                "aborted_by_guard": True,
                "guard_reason": guard_msg,
                "hira_count": len(hira_pharmacies),
                "min_hira_pharmacies": min_hira_pharmacies,
                "github_run_url": _github_run_url(),
                "github_run_id": os.environ.get("GITHUB_RUN_ID"),
                "github_run_number": os.environ.get("GITHUB_RUN_NUMBER"),
                "stage_logs": stages.public_rows(),
            }
            log_sync(
                client,
                "daily",
                started_at,
                "failed",
                pharmacy_count=0,
                animal_count=0,
                staff_count=0,
                errors=errors,
                metadata=sync_metadata,
            )
            if isinstance(client, LocalSqliteR2Client):
                export_public_r2_bundles(
                    client,
                    include_markers=False,
                    include_catalog=False,
                    include_staff=False,
                    include_sync_status=True,
                )
                client.flush(close=True)
        except Exception as log_err:
            log.error(f"  Failed to record aborted sync_log: {log_err}")
        log.info(f"=== Sync aborted (failed): {guard_msg} ===")
        return 1

    log.info(f"Step 2b: Fetching HIRA open/close events since {hira_baseline_date.isoformat()}...")
    stage = stages.start("hira_opclo", "HIRA 개폐업 이벤트 수집", baseline_date=hira_baseline_date.isoformat())
    try:
        hira_opclo_events = fetch_hira_opclo_events(
            api_key,
            since=hira_baseline_date,
            until=today_date,
            delay=hira_delay,
            max_retries=hira_max_retries,
            max_workers=hira_max_workers,
            timeout=hira_timeout,
        )
        hira_opclo_candidates = opclo_events_as_hira_candidates(hira_opclo_events)
        hira_pharmacies_for_match = hira_pharmacies + hira_opclo_candidates
        open_events = sum(1 for e in hira_opclo_events if e.get("event_type") == "개업")
        closed_events = sum(1 for e in hira_opclo_events if e.get("event_type") == "폐업")
        suspended_events = sum(1 for e in hira_opclo_events if e.get("event_type") == "휴업")
        log.info(
            "  HIRA op/clo events: "
            f"{len(hira_opclo_events)} total, {open_events} opened, "
            f"{closed_events} closed, {suspended_events} suspended"
        )
        stages.success(
            stage,
            count=len(hira_opclo_events),
            opened=open_events,
            closed=closed_events,
            suspended=suspended_events,
        )
    except Exception as e:
        log.warning(f"  HIRA open/close API failed (non-critical): {e}")
        hira_opclo_events = []
        hira_pharmacies_for_match = hira_pharmacies
        errors.append(f"HIRA op/clo: {e}")
        stages.failed(stage, e)

    # Connect Supabase early so recovery fallback & persisted pharmacy_staff merge can use DB
    try:
        stage = stages.start("supabase_connect", "Supabase 연결")
        client = get_client()
        stages.success(stage)
    except Exception as e:
        log.error(f"  Supabase connection failed: {e}")
        errors.append(f"Supabase: {e}")
        stages.failed(stage, e)
        return 1

    if hira_sync_mode == "rolling" or (len(hira_pharmacies) < min_hira_pharmacies and allow_hira_snapshot_fallback):
        stage_label = "HIRA 기준선(분기파일+DB+개폐업) 병합" if hira_sync_mode == "rolling" else "HIRA 스냅샷 복구 후보 로드"
        stage = stages.start("hira_baseline_merge", stage_label)
        snapshot_csv_path = os.environ.get("HIRA_SNAPSHOT_CSV_PATH", "").strip()
        if not snapshot_csv_path and os.path.exists(DEFAULT_HIRA_SNAPSHOT_CSV_PATH):
            snapshot_csv_path = DEFAULT_HIRA_SNAPSHOT_CSV_PATH
        snapshot_rows = load_hira_snapshot_csv(snapshot_csv_path) if snapshot_csv_path and os.path.exists(snapshot_csv_path) else []
        db_opclo_candidates = fetch_hira_opclo_open_candidates(client)
        db_existing_candidates = fetch_existing_hira_candidates(client) if hira_sync_mode == "rolling" else []
        # Precedence: live rolling slice > live opclo > quarterly CSV > DB opclo > existing DB ykiho
        hira_pharmacies_for_match = _dedupe_hira_candidates(
            hira_pharmacies + hira_pharmacies_for_match + snapshot_rows + db_opclo_candidates + db_existing_candidates
        )
        used_hira_snapshot_fallback = hira_sync_mode != "rolling"
        if hira_sync_mode == "rolling":
            source_notes.append(
                f"hira_rolling(day={rolling_meta.get('cycle_day')}/{rolling_meta.get('cycle_days')},"
                f"live={len(hira_pharmacies)},csv={len(snapshot_rows)},db_existing={len(db_existing_candidates)})"
            )
            log.info(
                "  Merged HIRA rolling baseline: "
                f"live_slice={len(hira_pharmacies)}, csv={len(snapshot_rows)}, "
                f"db_opclo={len(db_opclo_candidates)}, db_existing={len(db_existing_candidates)}, "
                f"merged_unique={len(hira_pharmacies_for_match)}"
            )
        else:
            source_notes.append(f"hira_snapshot_fallback(csv={len(snapshot_rows)},db_opclo={len(db_opclo_candidates)})")
            log.warning(
                "  Using HIRA snapshot fallback for recovery: "
                f"csv={len(snapshot_rows)}, db_opclo={len(db_opclo_candidates)}, "
                f"merged_candidates={len(hira_pharmacies_for_match)}"
            )
        stages.success(
            stage,
            count=len(hira_pharmacies_for_match),
            live_slice_rows=len(hira_pharmacies),
            csv_rows=len(snapshot_rows),
            db_opclo_rows=len(db_opclo_candidates),
            db_existing_rows=len(db_existing_candidates),
        )

    # Step 3: NMC API
    log.info("Step 3: Fetching 국립중앙의료원 API...")
    stage = stages.start("nmc_hours", "공공 심야/휴일 약국 수집")
    try:
        nmc_data = fetch_all_nmc_pharmacies(api_key)
        log.info(f"  NMC pharmacies: {len(nmc_data)}")
        stages.success(stage, count=len(nmc_data))
    except Exception as e:
        log.warning(f"  NMC API failed (non-critical): {e}")
        nmc_data = []
        errors.append(f"NMC: {e}")
        stages.failed(stage, e)

    # Step 4: Match & merge
    log.info("Step 4: Matching sources...")
    stage = stages.start("match_sources", "데이터 소스 매칭/분류")
    matched, unmatched = match_localdata_to_hira(localdata_pharmacies, hira_pharmacies_for_match)
    log.info(f"  LOCALDATA↔HIRA matched: {len(matched)}, unmatched: {len(unmatched)}")

    all_pharmacies = matched + unmatched
    apply_hira_opclo_status(all_pharmacies, hira_opclo_events)

    all_pharmacies, unmatched_animals = match_to_animal(all_pharmacies, localdata_animals)
    animal_count = sum(1 for p in all_pharmacies if p.get("is_animal_pharmacy"))
    log.info(f"  Animal matched: {animal_count}, unmatched: {len(unmatched_animals)}")

    staff_path = os.environ.get("STAFF_XLSX_PATH", "")
    if not staff_path and os.path.exists(DEFAULT_STAFF_XLSX_PATH):
        staff_path = DEFAULT_STAFF_XLSX_PATH
    staff_data = {}
    if staff_path and os.path.exists(staff_path):
        log.info(f"  Loading staff from {staff_path}")
        staff_data = parse_staff_xlsx(staff_path)
    else:
        log.info("  Staff file not configured; herbal/cross flags will rely on DB pharmacy_staff")

    db_staff_data = {}
    try:
        db_staff_data = fetch_pharmacy_staff_map(client)
        log.info(f"  Loaded {len(db_staff_data)} persisted pharmacy_staff ykiho records from DB")
    except Exception as e:
        log.warning(f"  Could not load persisted pharmacy_staff from DB (continuing with XLSX): {e}")

    staff_baseline_date = os.environ.get("STAFF_LOOKUP_BASELINE_DATE", DEFAULT_STAFF_LOOKUP_BASELINE_DATE).strip()
    effective_staff_data = _merge_staff_maps(staff_data, db_staff_data, baseline_date=staff_baseline_date)
    classify_herbal(all_pharmacies, effective_staff_data)
    _apply_staff_timestamps(all_pharmacies, effective_staff_data)
    herbal_count = sum(1 for p in all_pharmacies if p.get("is_herbal_pharmacy"))
    cross_count = sum(1 for p in all_pharmacies if p.get("is_cross_employed"))
    log.info(f"  Herbal: {herbal_count}, Cross-employed: {cross_count}")

    if nmc_data:
        _attach_operating_hours(all_pharmacies, nmc_data)

    for p in all_pharmacies:
        p["source"] = "both" if p.get("has_ykiho") else "localdata"
    missing_ykiho_count = sum(1 for p in all_pharmacies if _is_active_without_ykiho(p))
    missing_ykiho_watchlist = _missing_ykiho_watchlist(all_pharmacies)
    if missing_ykiho_count:
        log.warning(
            "  Active pharmacies without HIRA ykiho: "
            f"{missing_ykiho_count}; samples={missing_ykiho_watchlist[:5]}"
        )
    stages.success(
        stage,
        count=len(all_pharmacies),
        matched_hira=len(matched),
        unmatched_hira=len(unmatched),
        missing_ykiho_active=missing_ykiho_count,
        missing_ykiho_samples=missing_ykiho_watchlist,
        animal_count=animal_count,
        unmatched_animals=len(unmatched_animals),
        herbal_count=herbal_count,
        cross_count=cross_count,
    )

    # Pre-write integrity gate: validate UNIQUE ykiho counts (not duplicate collisions)
    unique_hira_candidates = len({(h.get("ykiho") or "").strip() for h in hira_pharmacies_for_match if h.get("ykiho")})
    seen_matched_ykihos = set()
    deduped_herbal_count = 0
    for p in matched:
        yk = (p.get("ykiho") or "").strip()
        if not yk or yk in seen_matched_ykihos:
            continue
        seen_matched_ykihos.add(yk)
        if p.get("is_herbal_pharmacy"):
            deduped_herbal_count += 1
    unique_matched_hira = len(seen_matched_ykihos)
    log.info(
        f"  Integrity metrics: unique_hira={unique_hira_candidates}, "
        f"unique_matched={unique_matched_hira}/{len(localdata_pharmacies)}, "
        f"deduped_herbal={deduped_herbal_count}"
    )

    integrity_stage = stages.start("integrity_guard", "데이터 무결성 가드")
    integrity_failures = _validate_sync_integrity(
        localdata_count=len(localdata_pharmacies),
        hira_candidate_count=unique_hira_candidates,
        matched_hira_count=unique_matched_hira,
        herbal_count=deduped_herbal_count,
        min_hira_pharmacies=min_hira_pharmacies,
        min_hira_match_ratio=min_hira_match_ratio,
        min_herbal_pharmacies=min_herbal_pharmacies,
    )
    if integrity_failures:
        guard_msg = "Sync aborted by integrity guard: " + "; ".join(integrity_failures)
        log.error(f"  {guard_msg}")
        errors.append(guard_msg)
        stages.failed(
            integrity_stage,
            guard_msg,
            matched_hira=len(matched),
            localdata_count=len(localdata_pharmacies),
            herbal_count=herbal_count,
        )
        sync_metadata = {
            "source_notes": source_notes,
            "aborted_by_guard": True,
            "guard_failures": integrity_failures,
            "matched_hira": len(matched),
            "unmatched_hira": len(unmatched),
            "herbal_count": herbal_count,
            "github_run_url": _github_run_url(),
            "github_run_id": os.environ.get("GITHUB_RUN_ID"),
            "github_run_number": os.environ.get("GITHUB_RUN_NUMBER"),
            "stage_logs": stages.public_rows(),
        }
        try:
            log_sync(
                client,
                "daily",
                started_at,
                "failed",
                pharmacy_count=0,
                animal_count=animal_count,
                staff_count=0,
                errors=errors,
                metadata=sync_metadata,
            )
            if isinstance(client, LocalSqliteR2Client):
                export_public_r2_bundles(
                    client,
                    include_markers=False,
                    include_catalog=False,
                    include_staff=False,
                    include_sync_status=True,
                )
                client.flush(close=True)
        except Exception as log_err:
            log.error(f"  Failed to record integrity-guard sync_log: {log_err}")
        log.info(f"=== Sync aborted (failed): {guard_msg} ===")
        return 1
    stages.success(
        integrity_stage,
        matched_hira=len(matched),
        herbal_count=herbal_count,
        cross_count=cross_count,
    )

    # Step 5: Detect changes + Upsert to Supabase
    log.info("Step 5: Upserting to Supabase...")
    change_stats = {"new_count": 0, "closed_count": 0, "changed_count": 0}
    staff_lookup_stats = {"candidates": 0, "looked_up": 0, "rows": 0, "errors": 0}
    try:
        if mois_raw_rows:
            stage = stages.start("upsert_mois_raw", "행안부 원천행 저장")
            log.info("  Upserting MOIS raw source rows...")
            raw_count = upsert_mois_raw(client, mois_raw_rows)
            log.info(f"  Upserted {raw_count} MOIS raw rows")
            stages.success(stage, count=raw_count)

        if hira_opclo_events:
            stage = stages.start("upsert_hira_opclo", "HIRA 개폐업 원천행 저장")
            log.info("  Upserting HIRA op/clo source rows...")
            opclo_count = upsert_hira_opclo_raw(client, hira_opclo_events)
            log.info(f"  Upserted {opclo_count} HIRA op/clo rows")
            stages.success(stage, count=opclo_count)

        # Detect changes before upsert
        stage = stages.start("detect_changes", "신규/폐업/변경 감지")
        log.info("  Detecting changes...")
        change_stats = detect_changes(client, all_pharmacies)
        log.info(f"  Changes: +{change_stats['new_count']} opened, -{change_stats['closed_count']} closed, ~{change_stats['changed_count']} changed")
        stages.success(
            stage,
            count=change_stats["new_count"] + change_stats["closed_count"] + change_stats["changed_count"],
            new_count=change_stats["new_count"],
            closed_count=change_stats["closed_count"],
            changed_count=change_stats["changed_count"],
            changed_changelog_skipped=bool(change_stats.get("changed_changelog_skipped")),
        )

        stage = stages.start("upsert_pharmacies", "정규화 약국 테이블 저장")
        pharmacy_count = upsert_pharmacies(client, all_pharmacies)
        log.info(f"  Upserted {pharmacy_count} pharmacies")
        stages.success(stage, count=pharmacy_count)

        staff_lookup_updates = {}
        staff_count = 0
        if staff_data and _parse_bool_env("STAFF_XLSX_UPSERT_ENABLED", True):
            stage = stages.start("upsert_staff_xlsx", "HIRA 분기 XLSX 인력 저장")
            skip_ykihos = set()
            if _parse_bool_env("STAFF_XLSX_SKIP_API_REFRESHED", True):
                staff_lookup_updates = fetch_staff_lookup_updates(client)
                skip_ykihos = set(staff_lookup_updates.keys())
                log.info(
                    "  Skipping XLSX staff upsert for "
                    f"{len(skip_ykihos)} pharmacies with HIRA API staff lookup"
                )
            staff_count = upsert_staff(
                client,
                staff_data,
                os.environ.get("STAFF_PERIOD", "unknown"),
                skip_ykihos=skip_ykihos,
            )
            log.info(f"  Upserted {staff_count} staff records from XLSX")
            stages.success(stage, count=staff_count, skipped_api_refreshed=len(skip_ykihos))
        elif staff_data:
            log.info("  Staff XLSX upsert disabled; keeping existing pharmacy_staff rows")
            stage = stages.start("upsert_staff_xlsx", "HIRA 분기 XLSX 인력 저장")
            stages.success(stage, count=0, disabled=True)

        stage = stages.start("initial_staff_lookup", "신규 개업 약국 HIRA 인력 최초 조회")
        log.info("  Running initial HIRA staff lookup for post-CSV openings...")
        staff_lookup_stats = _run_initial_staff_lookup(client, api_key, today_date, all_pharmacies)
        if staff_lookup_stats.get("errors"):
            errors.append(f"HIRA staff lookup: {staff_lookup_stats['errors']} failed")
            stages.partial(
                stage,
                count=staff_lookup_stats.get("looked_up", 0),
                error=f"{staff_lookup_stats['errors']} failed",
                candidates=staff_lookup_stats.get("candidates", 0),
                raw_rows=staff_lookup_stats.get("rows", 0),
            )
        else:
            stages.success(
                stage,
                count=staff_lookup_stats.get("looked_up", 0),
                candidates=staff_lookup_stats.get("candidates", 0),
                raw_rows=staff_lookup_stats.get("rows", 0),
            )

        stage = stages.start("apply_staff_summaries", "최신 인력 요약 재적용")
        staff_lookup_updates = fetch_staff_lookup_updates(client)
        if staff_lookup_updates:
            for pharmacy in all_pharmacies:
                update = staff_lookup_updates.get(pharmacy.get("ykiho"))
                if update:
                    pharmacy.update({
                        "pharmacist_count": update.get("pharmacist_count") or 0,
                        "herbal_pharmacist_count": update.get("herbal_pharmacist_count") or 0,
                        "is_herbal_pharmacy": update.get("is_herbal_pharmacy") or False,
                        "is_cross_employed": update.get("is_cross_employed") or False,
                        "hira_staff_fetched_at": update.get("hira_staff_fetched_at"),
                        "hira_staff_total_count": update.get("hira_staff_total_count"),
                    })
            log.info(f"  Applied {len(staff_lookup_updates)} on-demand staff summaries")
        stages.success(stage, count=len(staff_lookup_updates))

        stage = stages.start("update_freshness", "데이터 소스 신선도 기록")
        update_freshness(client, "mois_pharmacy_api", today, len(localdata_pharmacies),
                         notes="; ".join(source_notes))
        hira_freshness_note = ""
        if hira_sync_mode == "rolling":
            hira_freshness_note = (
                f"rolling day {rolling_meta.get('cycle_day')}/{rolling_meta.get('cycle_days')} "
                f"({len(rolling_meta.get('succeeded_regions', []))}/{len(rolling_meta.get('target_regions', []))} live)"
            )
        elif used_hira_snapshot_fallback:
            hira_freshness_note = "snapshot_fallback"
        update_freshness(
            client,
            "hira_pharmacy",
            today,
            len(hira_pharmacies_for_match) if (hira_sync_mode == "rolling" or used_hira_snapshot_fallback) else len(hira_pharmacies),
            notes=hira_freshness_note,
        )
        update_freshness(
            client,
            "hira_opclo",
            today,
            len(hira_opclo_events),
            notes=f"baseline_date={hira_baseline_date.isoformat()}",
        )
        if nmc_data:
            update_freshness(client, "nmc_hours", today, len(nmc_data))
        update_freshness(client, "mois_animal_pharmacy_api", today, len(localdata_animals),
                         notes="; ".join(source_notes))
        update_freshness(
            client,
            "hira_staff_lookup",
            today,
            staff_lookup_stats.get("looked_up", 0),
            notes=f"baseline_date={staff_lookup_stats.get('baseline_date', DEFAULT_STAFF_LOOKUP_BASELINE_DATE)}",
        )
        stages.success(stage, count=6 if nmc_data else 5)

        changelog_retention_days = _parse_int_env("CHANGELOG_RETENTION_DAYS", 90)
        if changelog_retention_days and changelog_retention_days > 0:
            prune_stage = stages.start(
                "prune_changelog",
                "오래된 인력/정보 변경 로그 정리",
                retention_days=changelog_retention_days,
            )
            try:
                pruned_rows = prune_old_changelog(client, retention_days=changelog_retention_days)
                log.info(
                    f"  Pruned {pruned_rows} aged staff/info changelog rows "
                    f"(retention={changelog_retention_days}d)"
                )
                stages.success(prune_stage, count=pruned_rows)
            except Exception as prune_err:
                log.warning(f"  Changelog prune failed (non-critical): {prune_err}")
                stages.partial(prune_stage, count=0, error=str(prune_err))

        status = "partial" if errors else "success"
        sync_metadata = {
            "source_notes": source_notes,
            "hira_sync_mode": hira_sync_mode,
            "hira_rolling": rolling_meta or None,
            "mois_raw_rows": len(mois_raw_rows),
            "hira_opclo_rows": len(hira_opclo_events),
            "hira_baseline_date": hira_baseline_date.isoformat(),
            "hira_staff_lookup_candidates": staff_lookup_stats.get("candidates", 0),
            "hira_staff_lookup_count": staff_lookup_stats.get("looked_up", 0),
            "hira_staff_lookup_rows": staff_lookup_stats.get("rows", 0),
            "missing_ykiho_active": missing_ykiho_count,
            "missing_ykiho_samples": missing_ykiho_watchlist,
            "github_run_url": _github_run_url(),
            "github_run_id": os.environ.get("GITHUB_RUN_ID"),
            "github_run_number": os.environ.get("GITHUB_RUN_NUMBER"),
        }
    except Exception as e:
        log.error(f"  Supabase failed: {e}")
        errors.append(f"Supabase: {e}")
        status = "failed"
        if "stage" in locals() and stage.get("status") == "running":
            stages.failed(stage, e)

    # Step 6: CDN JSON (only regenerate when DB sync succeeded)
    if status != "failed":
        log.info("Step 6: Generating markers.json...")
        stage = stages.start("generate_markers", "배포용 markers.json 생성")
        output_path = os.environ.get("MARKERS_JSON_PATH", "/tmp/markers.json")
        marker_pharmacies = fetch_active_pharmacies_for_markers(client) if client else all_pharmacies
        generate_markers_json(marker_pharmacies, output_path)
        log.info(f"  Written to {output_path}")
        if r2_configured():
            uploaded_bytes = upload_public_json(output_path, "markers.json")
            log.info(f"  Uploaded markers.json to Cloudflare R2 ({uploaded_bytes:,} B)")
            if isinstance(client, LocalSqliteR2Client):
                bundle_stats = export_public_r2_bundles(
                    client,
                    include_markers=False,
                    include_catalog=True,
                    include_staff=True,
                    include_staff_history=True,
                    include_sync_status=False,
                )
                log.info(
                    "  Uploaded R2 public catalog/staff/history bundles: "
                    f"catalog={bundle_stats.get('catalog_count', 0)} ({bundle_stats.get('catalog_bytes', 0):,} B), "
                    f"staff={bundle_stats.get('staff_ykiho_count', 0)} ({bundle_stats.get('staff_bytes', 0):,} B), "
                    f"history={bundle_stats.get('staff_history_events', 0)} ({bundle_stats.get('staff_history_bytes', 0):,} B)"
                )
        stages.success(stage, count=len(marker_pharmacies), output_path=output_path)
    else:
        log.warning("Step 6 skipped: sync failed; preserving existing markers.json")

    if client:
        sync_metadata["stage_logs"] = stages.public_rows()
        log_sync(client, "daily", started_at, status,
                 pharmacy_count=pharmacy_count, animal_count=animal_count,
                 staff_count=staff_count, errors=errors if errors else None,
                 metadata=sync_metadata,
                 new_pharmacies=change_stats["new_count"],
                 closed_pharmacies=change_stats["closed_count"],
                 changed_pharmacies=change_stats["changed_count"])
        if isinstance(client, LocalSqliteR2Client):
            export_public_r2_bundles(
                client,
                include_markers=False,
                include_catalog=False,
                include_staff=False,
                include_staff_history=False,
                include_sync_status=True,
            )
            flushed_bytes = client.flush(close=True)
            log.info(f"  Uploaded R2 master SQLite snapshot ({flushed_bytes:,} B gzipped)")

    log.info(f"=== Sync complete: {status} ({len(all_pharmacies)} pharmacies) ===")
    if errors:
        log.warning(f"  Errors: {errors}")

    return 0 if status != "failed" else 1


if __name__ == "__main__":
    sys.exit(main())
