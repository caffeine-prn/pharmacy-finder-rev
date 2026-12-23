#!/usr/bin/env python3
"""Run a capped rolling HIRA staff composition lookup batch."""
import os
import sys
import time
import httpx
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from load.sqlite_r2_client import LocalSqliteR2Client, export_public_r2_bundles
from load.supabase_loader import (
    fetch_staff_lookup_due_candidates,
    get_client,
    log_sync,
    update_freshness,
    upsert_staff_lookup_result,
)
from sources.hira_pharmacy import fetch_hira_pharmacies_by_name
from sources.hira_staff import (
    DEFAULT_STAFF_MAX_RETRIES,
    DEFAULT_STAFF_TIMEOUT_SECONDS,
    HiraStaffAPIError,
    fetch_staff_lookup,
)
from transform.matcher import match_localdata_to_hira
from utils.logger import setup_logger
from utils.redaction import redact_secrets

log = setup_logger("staff_lookup_batch")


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


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "y")


def _try_recover_rotated_ykiho(
    api_key: str,
    client,
    pharmacy: dict,
    *,
    max_retries: int,
    timeout: float,
) -> tuple[str | None, list[dict] | None, int | None]:
    """When a previously staffed pharmacy suddenly returns 0 staff from HIRA,
    check HIRA basis list once to detect if its encrypted ykiho rotated.
    """
    name = (pharmacy.get("name") or "").strip()
    old_ykiho = (pharmacy.get("ykiho") or "").strip()
    if not name or not old_ykiho:
        return None, None, None
    try:
        candidates = fetch_hira_pharmacies_by_name(
            api_key,
            name,
            max_retries=min(2, max_retries),
            timeout=min(30.0, timeout),
        )
        if not candidates:
            return None, None, None
        matched, _ = match_localdata_to_hira([pharmacy], candidates)
        if not matched:
            return None, None, None
        new_ykiho = (matched[0].get("ykiho") or "").strip()
        if not new_ykiho or new_ykiho == old_ykiho:
            return None, None, None
        # Ensure new_ykiho is not already owned by a different pharmacy row
        if hasattr(client, "query"):
            conflict = client.query(
                "SELECT id FROM pharmacies WHERE ykiho = ? AND id != ? LIMIT 1",
                [new_ykiho, pharmacy["id"]],
            )
            if conflict:
                return None, None, None
        new_rows, new_total = fetch_staff_lookup(
            api_key,
            new_ykiho,
            max_retries=min(2, max_retries),
            timeout=timeout,
        )
        log.info(
            f"Recovered rotated ykiho for {name} ({pharmacy['id']}): "
            f"new total_count={new_total}, rows={len(new_rows)}"
        )
        return new_ykiho, new_rows, new_total
    except Exception as exc:
        log.warning(
            f"ykiho rotation check skipped for {name} ({pharmacy.get('id', '')}): "
            f"{redact_secrets(str(exc))}"
        )
        return None, None, None


def main() -> int:
    started_at = datetime.now(timezone.utc).isoformat()
    started_perf = time.perf_counter()
    api_key = os.environ.get("DRUG_API_KEY", "")
    if not api_key:
        raise RuntimeError("DRUG_API_KEY is required")

    limit = _int_env("STAFF_LOOKUP_LIMIT", 5000)
    refresh_days = _int_env("STAFF_LOOKUP_REFRESH_DAYS", 1)
    herbal_refresh_days = _int_env("STAFF_LOOKUP_HERBAL_REFRESH_DAYS", 5)
    delay = _float_env("STAFF_LOOKUP_DELAY_SECONDS", 0.5)
    timeout = _float_env("STAFF_LOOKUP_TIMEOUT_SECONDS", DEFAULT_STAFF_TIMEOUT_SECONDS)
    max_retries = _int_env("STAFF_LOOKUP_MAX_RETRIES", DEFAULT_STAFF_MAX_RETRIES)
    cooldown_after = _int_env("STAFF_LOOKUP_COOLDOWN_AFTER", 3)
    cooldown_seconds = _float_env("STAFF_LOOKUP_COOLDOWN_SECONDS", 30.0)
    circuit_breaker_threshold = _int_env("STAFF_LOOKUP_CIRCUIT_BREAKER_THRESHOLD", 10)
    max_runtime_seconds = _float_env("STAFF_LOOKUP_MAX_RUNTIME_SECONDS", 0.0)
    fail_on_error = _bool_env("STAFF_LOOKUP_FAIL_ON_ERROR", False)
    stages = StageLog()

    stage = stages.start(
        "fetch_candidates",
        "대상 약국 선정",
        limit=limit,
        refresh_days=refresh_days,
        herbal_refresh_days=herbal_refresh_days,
    )
    client = get_client()
    candidates = fetch_staff_lookup_due_candidates(
        client,
        limit=limit,
        refresh_days=refresh_days,
        herbal_refresh_days=herbal_refresh_days,
    )
    log.info(
        "HIRA staff lookup batch candidates: "
        f"{len(candidates)} (limit={limit}, refresh_days={refresh_days}, herbal_refresh_days={herbal_refresh_days})"
    )
    stages.success(stage, count=len(candidates))

    stage = stages.start(
        "lookup_staff",
        "HIRA 인력 API 순차 조회",
        delay_seconds=delay,
        timeout_seconds=timeout,
        max_retries=max_retries,
        cooldown_after=cooldown_after,
        circuit_breaker_threshold=circuit_breaker_threshold,
    )
    looked_up = 0
    raw_rows = 0
    failed = 0
    errors = []
    aborted = False
    circuit_broken = False
    stopped_reason: str | None = None
    consecutive_errors = 0
    consecutive_errors_max = 0
    cooldown_count = 0
    for index, pharmacy in enumerate(candidates, start=1):
        if max_runtime_seconds > 0 and (time.perf_counter() - started_perf) >= max_runtime_seconds:
            stopped_reason = "time_budget"
            log.warning(
                f"HIRA staff lookup batch reached runtime budget ({max_runtime_seconds:.0f}s) "
                f"after {looked_up} successes and {failed} failures; stopping gracefully"
            )
            break
        try:
            rows, total_count = fetch_staff_lookup(
                api_key,
                pharmacy["ykiho"],
                max_retries=max_retries,
                timeout=timeout,
            )
            recovered_ykiho = None
            prev_staff_total = int(pharmacy.get("pharmacist_count") or 0) + int(
                pharmacy.get("herbal_pharmacist_count") or 0
            )
            if total_count == 0 and not rows and prev_staff_total > 0:
                rec_yk, rec_rows, rec_total = _try_recover_rotated_ykiho(
                    api_key,
                    client,
                    pharmacy,
                    max_retries=max_retries,
                    timeout=timeout,
                )
                if rec_yk and rec_rows is not None and rec_total is not None:
                    recovered_ykiho = rec_yk
                    rows, total_count = rec_rows, rec_total
            fetched_at = datetime.now(timezone.utc).isoformat()
            for attempt in range(3):
                try:
                    raw_rows += upsert_staff_lookup_result(
                        client,
                        pharmacy,
                        rows,
                        total_count,
                        fetched_at=fetched_at,
                        new_ykiho=recovered_ykiho,
                    )
                    break
                except httpx.TransportError:
                    if attempt == 2:
                        raise
                    log.warning(f"DB transport failure for {pharmacy['id']}; reconnecting ({attempt + 1}/2)")
                    if hasattr(client, "postgrest"):
                        client.postgrest.session.close()
                    time.sleep((attempt + 1) * 3)
                    client = get_client()
            looked_up += 1
            consecutive_errors = 0
            if index % 100 == 0 or index == len(candidates):
                log.info(f"HIRA staff lookup batch progress: {index}/{len(candidates)}")
            if delay:
                time.sleep(delay)
        except HiraStaffAPIError as e:
            failed += 1
            consecutive_errors += 1
            consecutive_errors_max = max(consecutive_errors_max, consecutive_errors)
            message = f"{e}; pharmacy_id={pharmacy['id']}"
            errors.append(message)
            log.warning(message)
            if e.permanent:
                aborted = True
                stopped_reason = "permanent_api_error"
                break
            if circuit_breaker_threshold > 0 and consecutive_errors >= circuit_breaker_threshold:
                circuit_broken = True
                aborted = True
                stopped_reason = "circuit_breaker"
                log.error(
                    f"HIRA staff lookup circuit breaker triggered after {consecutive_errors} "
                    "consecutive errors; stopping batch safely"
                )
                break
            if cooldown_after > 0 and consecutive_errors % cooldown_after == 0 and cooldown_seconds > 0:
                cooldown_count += 1
                log.warning(
                    f"HIRA staff lookup cooling down for {cooldown_seconds:.1f}s "
                    f"after {consecutive_errors} consecutive errors"
                )
                time.sleep(cooldown_seconds)
        except Exception as e:
            failed += 1
            consecutive_errors += 1
            consecutive_errors_max = max(consecutive_errors_max, consecutive_errors)
            message = (
                "HIRA staff lookup failed "
                f"for {pharmacy.get('name', '')} ({pharmacy.get('id', '')}): {redact_secrets(str(e))}"
            )
            errors.append(message)
            log.warning(message)
            if circuit_breaker_threshold > 0 and consecutive_errors >= circuit_breaker_threshold:
                circuit_broken = True
                aborted = True
                stopped_reason = "circuit_breaker"
                log.error(
                    f"HIRA staff lookup circuit breaker triggered after {consecutive_errors} "
                    "consecutive errors; stopping batch safely"
                )
                break
            if cooldown_after > 0 and consecutive_errors % cooldown_after == 0 and cooldown_seconds > 0:
                cooldown_count += 1
                log.warning(
                    f"HIRA staff lookup cooling down for {cooldown_seconds:.1f}s "
                    f"after {consecutive_errors} consecutive errors"
                )
                time.sleep(cooldown_seconds)
    if failed or stopped_reason:
        stage_error = f"{failed} failed" if failed else f"stopped ({stopped_reason})"
        stages.partial(
            stage,
            count=looked_up,
            error=stage_error,
            raw_rows=raw_rows,
            failed=failed,
            circuit_broken=circuit_broken,
            stopped_reason=stopped_reason,
            cooldown_count=cooldown_count,
        )
    else:
        stages.success(stage, count=looked_up, raw_rows=raw_rows)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    notes = f"limit={limit}; refresh_days={refresh_days}; herbal_refresh_days={herbal_refresh_days}; failed={failed}"
    if stopped_reason:
        notes += f"; stopped_reason={stopped_reason}"
    stage = stages.start("write_logs", "신선도/운영 로그 저장")
    if looked_up:
        update_freshness(client, "hira_staff_lookup_batch", today, looked_up, notes=notes)
    stages.success(stage, count=looked_up)
    log_sync(
        client,
        "hira_staff_lookup_batch",
        started_at,
        "failed" if aborted or (failed and not looked_up) else "partial" if (failed or stopped_reason) else "success",
        staff_count=raw_rows,
        errors=errors[:100] if errors else None,
        metadata={
            "candidate_count": len(candidates),
            "looked_up": looked_up,
            "raw_rows": raw_rows,
            "failed": failed,
            "aborted": aborted,
            "circuit_broken": circuit_broken,
            "stopped_reason": stopped_reason,
            "cooldown_count": cooldown_count,
            "consecutive_errors_max": consecutive_errors_max,
            "unprocessed": len(candidates) - looked_up - failed,
            "limit": limit,
            "refresh_days": refresh_days,
            "herbal_refresh_days": herbal_refresh_days,
            "delay_seconds": delay,
            "timeout_seconds": timeout,
            "max_retries": max_retries,
            "stage_logs": stages.public_rows(),
            "github_run_url": _github_run_url(),
            "github_run_id": os.environ.get("GITHUB_RUN_ID"),
            "github_run_number": os.environ.get("GITHUB_RUN_NUMBER"),
        },
    )
    if isinstance(client, LocalSqliteR2Client):
        bundle_stats = export_public_r2_bundles(
            client,
            include_markers=bool(looked_up),
            include_catalog=bool(looked_up),
            include_staff=bool(looked_up),
            include_staff_history=bool(looked_up),
            include_sync_status=True,
        )
        flushed_bytes = client.flush(close=True)
        log.info(
            "Flushed R2 master SQLite and public bundles: "
            f"db_gz={flushed_bytes:,} B, stats={bundle_stats}"
        )
    log.info(
        "HIRA staff lookup batch completed: "
        f"{looked_up} pharmacies, {raw_rows} raw rows, {failed} errors"
        + (f", stopped_reason={stopped_reason}" if stopped_reason else "")
    )
    return 1 if aborted or (fail_on_error and failed) else 0


if __name__ == "__main__":
    raise SystemExit(main())
