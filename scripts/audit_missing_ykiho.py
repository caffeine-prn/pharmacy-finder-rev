#!/usr/bin/env python3
"""Audit active LOCALDATA pharmacies that are missing a HIRA ykiho.

This is intentionally conservative: it only applies matches that pass the
same LOCALDATA-to-HIRA matcher used by the daily sync pipeline.
"""

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from load.cdn_json import generate_markers_json
from load.d1_client import D1Client, _normalize_bool_fields, _sql_lit, is_d1_enabled
from load.r2_storage import r2_configured, upload_public_json
from load.sqlite_r2_client import LocalSqliteR2Client, export_public_r2_bundles, is_sqlite_r2_enabled
from sources.hira_pharmacy import (
    DEFAULT_HIRA_DELAY_SECONDS,
    DEFAULT_HIRA_MAX_RETRIES,
    DEFAULT_HIRA_MAX_WORKERS,
    DEFAULT_HIRA_TIMEOUT_SECONDS,
    fetch_all_hira_pharmacies,
    fetch_hira_pharmacies_by_name,
    parse_hira_xml,
)
from transform.matcher import match_localdata_to_hira
from transform.normalizer import normalize_name

PHARMACY_BASE_URL = "https://apis.data.go.kr/B551182/pharmacyInfoService/getParmacyBasisList"


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.startswith("#") or "=" not in raw:
            continue
        key, value = raw.split("=", 1)
        value = value.strip().strip('"').strip("'")
        # Some locally captured env files contain literal "\nKEY=value" tails.
        if "\\n" in value:
            value = value.split("\\n", 1)[0]
        os.environ.setdefault(key, value)


def _env(name: str, *fallbacks: str) -> str:
    for key in (name, *fallbacks):
        value = os.environ.get(key)
        if value:
            return value
    raise RuntimeError(f"Missing required environment variable: {name}")


def _db_headers() -> dict[str, str]:
    key = _env("SUPABASE_SERVICE_KEY")
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }


def _db_url(path: str, query: str = "") -> str:
    base = _env("SUPABASE_URL", "NEXT_PUBLIC_SUPABASE_URL").rstrip("/")
    return f"{base}/rest/v1/{path}{'?' + query if query else ''}"


def _db_get(path: str, params: dict[str, str], headers: dict[str, str] | None = None):
    query = urllib.parse.urlencode(params, safe=",.*()")
    req = urllib.request.Request(_db_url(path, query), headers={**_db_headers(), **(headers or {})})
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.loads(resp.read().decode("utf-8")), resp.headers


def _db_patch(path: str, params: dict[str, str], payload: dict):
    query = urllib.parse.urlencode(params, safe=",.*()")
    req = urllib.request.Request(
        _db_url(path, query),
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={**_db_headers(), "Prefer": "return=representation"},
        method="PATCH",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _db_fetch_all(path: str, params: dict[str, str], page_size: int = 1000) -> list[dict]:
    rows: list[dict] = []
    offset = 0
    while True:
        batch, _ = _db_get(
            path,
            params,
            {"Range": f"{offset}-{offset + page_size - 1}"},
        )
        rows.extend(batch)
        if len(batch) < page_size:
            return rows
        offset += page_size


def _parse_hira_items(xml_text: str) -> list[dict]:
    items, _ = parse_hira_xml(xml_text)
    return items


def _hira_search(
    api_key: str,
    name: str,
    page_size: int = 100,
    max_retries: int = DEFAULT_HIRA_MAX_RETRIES,
    timeout: float = DEFAULT_HIRA_TIMEOUT_SECONDS,
) -> list[dict]:
    return fetch_hira_pharmacies_by_name(
        api_key,
        name,
        page_size=page_size,
        max_retries=max_retries,
        timeout=timeout,
    )


def _search_terms(name: str) -> list[str]:
    terms = [name.strip()]
    normalized = normalize_name(name)
    if normalized and normalized not in terms:
        terms.append(normalized)
    compact = name.replace(" ", "").strip()
    if compact and compact not in terms:
        terms.append(compact)
    return terms[:3]


def _iso_date(value: str | None) -> str | None:
    if not value:
        return None
    value = str(value).strip()
    if len(value) == 8 and value.isdigit():
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return value[:10]


def _patch_payload(local: dict, matched: dict) -> dict:
    payload = {
        "ykiho": matched["ykiho"],
        "has_ykiho": True,
        "hira_open_date": _iso_date(matched.get("hira_open_date")),
        "source": "both",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if matched.get("longitude") is not None and matched.get("latitude") is not None:
        payload["longitude"] = matched["longitude"]
        payload["latitude"] = matched["latitude"]
        payload["location"] = f"POINT({matched['longitude']} {matched['latitude']})"
    if not local.get("phone") and matched.get("phone"):
        payload["phone"] = matched["phone"]
    return payload


def _select_deterministic_audit_slice(
    rows: list[dict],
    limit: int | None,
    *,
    rotating: bool = False,
    today: date | None = None,
) -> list[dict]:
    """Sort missing-ykiho rows deterministically (newest license date first, id ASC tie-break)
    and optionally split between newest rows and a rotating slice over the remainder.
    """
    ordered_newest = sorted(rows, key=lambda r: str(r.get("id") or ""))
    ordered_newest.sort(key=lambda r: str(r.get("mois_license_date") or ""), reverse=True)

    if not limit or len(ordered_newest) <= limit:
        return ordered_newest
    if not rotating:
        return ordered_newest[:limit]

    newest_quota = limit // 2
    newest_part = ordered_newest[:newest_quota]
    remainder = sorted(ordered_newest[newest_quota:], key=lambda r: str(r.get("id") or ""))
    rotate_quota = limit - len(newest_part)
    if not remainder or rotate_quota <= 0:
        return newest_part

    day_num = (today or datetime.now(timezone.utc).date()).toordinal()
    start = (day_num * rotate_quota) % len(remainder)
    rotated = (remainder[start:] + remainder[:start])[:rotate_quota]
    return newest_part + rotated


def _get_sqlite_or_d1_client() -> D1Client | None:
    if is_sqlite_r2_enabled():
        return LocalSqliteR2Client()
    if is_d1_enabled():
        return D1Client()
    return None


def _active_missing_ykiho(
    limit: int | None,
    *,
    rotating: bool = False,
    client: D1Client | None = None,
) -> list[dict]:
    if client is not None:
        rows = client.query(
            "SELECT id, name, ykiho, has_ykiho, sido, sigungu, address, road_address, phone, "
            "open_date, mois_license_date, mois_closed_date, business_status, "
            "business_status_code, longitude, latitude "
            "FROM pharmacies "
            "WHERE has_ykiho = 0 AND business_status_code = '01' AND mois_closed_date IS NULL "
            "ORDER BY (mois_license_date IS NULL) ASC, mois_license_date DESC, id ASC"
        )
        rows = [_normalize_bool_fields(r) for r in rows]
        return _select_deterministic_audit_slice(rows, limit, rotating=rotating)
    rows = _db_fetch_all(
        "pharmacies",
        {
            "select": (
                "id,name,ykiho,has_ykiho,sido,sigungu,address,road_address,phone,"
                "open_date,mois_license_date,mois_closed_date,business_status,"
                "business_status_code,longitude,latitude"
            ),
            "has_ykiho": "eq.false",
            "business_status_code": "eq.01",
            "order": "mois_license_date.desc.nullslast,id.asc",
        },
    )
    rows = [row for row in rows if not row.get("mois_closed_date")]
    return _select_deterministic_audit_slice(rows, limit, rotating=rotating)


def _existing_ykihos(ykihos: set[str], client: D1Client | None = None) -> dict[str, dict]:
    if client is not None:
        existing = {}
        sorted_yk = sorted(ykihos)
        for i in range(0, len(sorted_yk), 50):
            batch = sorted_yk[i:i + 50]
            placeholders = ", ".join("?" for _ in batch)
            rows = client.query(f"SELECT id, name, ykiho FROM pharmacies WHERE ykiho IN ({placeholders})", batch)
            for r in rows:
                if r.get("ykiho"):
                    existing[r["ykiho"]] = r
        return existing
    existing = {}
    for ykiho in sorted(ykihos):
        rows, _ = _db_get("pharmacies", {"select": "id,name,ykiho", "ykiho": f"eq.{ykiho}"})
        if rows:
            existing[ykiho] = rows[0]
    return existing


def _refresh_markers(output_path: Path, client: D1Client | None = None) -> int:
    if client is not None:
        rows = [
            _normalize_bool_fields(r)
            for r in client.query(
                "SELECT id, name, longitude, latitude, is_herbal_pharmacy, is_animal_pharmacy, "
                "is_cross_employed, has_ykiho, sido, sigungu, phone, mois_license_date, "
                "hira_open_date, open_date, mois_closed_date, business_status "
                "FROM pharmacies ORDER BY name ASC"
            )
        ]
    else:
        rows = _db_fetch_all(
            "pharmacies",
            {
                "select": (
                    "id,name,longitude,latitude,is_herbal_pharmacy,is_animal_pharmacy,"
                    "is_cross_employed,has_ykiho,sido,sigungu,phone,mois_license_date,"
                    "hira_open_date,open_date,mois_closed_date,business_status"
                ),
                "order": "name.asc",
            },
        )
    generate_markers_json(rows, str(output_path))
    if r2_configured():
        upload_public_json(output_path, "markers.json")
    return len(rows)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Patch strong matches into Supabase")
    parser.add_argument("--limit", type=int, default=None, help="Limit pharmacies audited")
    parser.add_argument("--rotating", action="store_true", help="Split limit between newest rows and a rotating deterministic slice by id")
    parser.add_argument("--delay", type=float, default=DEFAULT_HIRA_DELAY_SECONDS, help="Delay between HIRA requests")
    parser.add_argument("--max-workers", type=int, default=DEFAULT_HIRA_MAX_WORKERS, help="Concurrent HIRA workers (default: 1 sequential)")
    parser.add_argument("--max-retries", type=int, default=DEFAULT_HIRA_MAX_RETRIES, help="Max HIRA request attempts per page/query")
    parser.add_argument("--timeout", type=float, default=DEFAULT_HIRA_TIMEOUT_SECONDS, help="Per-request HIRA timeout in seconds")
    parser.add_argument(
        "--mode",
        choices=("all-hira", "name-search"),
        default="all-hira",
        help="Use one full HIRA basis download, or per-pharmacy name search",
    )
    parser.add_argument("--refresh-markers", action="store_true", help="Regenerate frontend/public/markers.json after applying")
    parser.add_argument("--json", default="", help="Write audit result JSON to this path")
    args = parser.parse_args()

    _load_env_file(ROOT / "frontend/.env.production.local")
    api_key = _env("DRUG_API_KEY")
    client = _get_sqlite_or_d1_client()

    pharmacies = _active_missing_ykiho(args.limit, rotating=args.rotating, client=client)
    results = []
    strong = []
    errors = []

    print(f"Auditing active pharmacies without ykiho: {len(pharmacies)}", flush=True)
    if args.mode == "all-hira":
        hira_items = fetch_all_hira_pharmacies(
            api_key,
            page_size=1000,
            delay=args.delay,
            max_retries=args.max_retries,
            max_workers=args.max_workers,
            timeout=args.timeout,
        )
        hira_by_ykiho = {item["ykiho"]: item for item in hira_items if item.get("ykiho")}
        matched_rows, unmatched_rows = match_localdata_to_hira(pharmacies, hira_items)
        for row in matched_rows:
            hira_match = hira_by_ykiho.get(row.get("ykiho"))
            if hira_match and not row.get("phone") and hira_match.get("phone"):
                row["phone"] = hira_match["phone"]
        matched_by_id = {row["id"]: row for row in matched_rows}
        for index, pharmacy in enumerate(pharmacies, 1):
            match = matched_by_id.get(pharmacy["id"])
            results.append({
                "id": pharmacy["id"],
                "name": pharmacy["name"],
                "address": pharmacy.get("road_address") or pharmacy.get("address"),
                "candidate_count": None,
                "matched": bool(match),
                "match": match,
            })
            if match:
                strong.append((pharmacy, match))
                print(f"  [{index}/{len(pharmacies)}] MATCH {pharmacy['name']} -> {match['ykiho']}", flush=True)
            else:
                print(f"  [{index}/{len(pharmacies)}] no match {pharmacy['name']}", flush=True)
        if unmatched_rows:
            print(f"Unmatched after full HIRA audit: {len(unmatched_rows)}", flush=True)
    else:
        for index, pharmacy in enumerate(pharmacies, 1):
            candidates_by_ykiho = {}
            try:
                for term in _search_terms(pharmacy["name"]):
                    for candidate in _hira_search(
                        api_key,
                        term,
                        max_retries=args.max_retries,
                        timeout=args.timeout,
                    ):
                        if candidate.get("ykiho"):
                            candidates_by_ykiho[candidate["ykiho"]] = candidate
                    if candidates_by_ykiho:
                        break
                    if args.delay:
                        time.sleep(args.delay)
                matched, _ = match_localdata_to_hira([pharmacy], list(candidates_by_ykiho.values()))
                item = {
                    "id": pharmacy["id"],
                    "name": pharmacy["name"],
                    "address": pharmacy.get("road_address") or pharmacy.get("address"),
                    "candidate_count": len(candidates_by_ykiho),
                    "matched": bool(matched),
                    "match": matched[0] if matched else None,
                }
                results.append(item)
                if matched:
                    strong.append((pharmacy, matched[0]))
                    print(f"  [{index}/{len(pharmacies)}] MATCH {pharmacy['name']} -> {matched[0]['ykiho']}", flush=True)
                else:
                    print(f"  [{index}/{len(pharmacies)}] no match {pharmacy['name']} candidates={len(candidates_by_ykiho)}", flush=True)
            except Exception as exc:
                error = {"id": pharmacy.get("id"), "name": pharmacy.get("name"), "error": str(exc)}
                errors.append(error)
                print(f"  [{index}/{len(pharmacies)}] ERROR {pharmacy.get('name')}: {exc}", flush=True)
            if args.delay:
                time.sleep(args.delay)

    applied = []
    skipped_conflicts = []
    if args.apply and strong:
        strong_counts: dict[str, int] = {}
        for _, match in strong:
            strong_counts[match["ykiho"]] = strong_counts.get(match["ykiho"], 0) + 1
        existing = _existing_ykihos({match["ykiho"] for _, match in strong}, client=client)
        for local, match in strong:
            if strong_counts.get(match["ykiho"], 0) > 1:
                skipped_conflicts.append({
                    "id": local["id"],
                    "name": local["name"],
                    "ykiho": match["ykiho"],
                    "reason": "duplicate_strong_candidates",
                })
                print(f"  SKIP duplicate candidates {local['name']} -> {match['ykiho']}", flush=True)
                continue
            conflict = existing.get(match["ykiho"])
            if conflict and conflict.get("id") != local["id"]:
                skipped_conflicts.append({
                    "id": local["id"],
                    "name": local["name"],
                    "ykiho": match["ykiho"],
                    "reason": "ykiho_already_used",
                    "existing": conflict,
                })
                print(f"  SKIP conflict {local['name']} -> {match['ykiho']} already used by {conflict.get('name')}", flush=True)
                continue
            try:
                patch = _patch_payload(local, match)
                if client is not None:
                    patch.pop("location", None)
                    sets = ", ".join(f"{k}={_sql_lit(v)}" for k, v in patch.items())
                    client.execute(f"UPDATE pharmacies SET {sets} WHERE id={_sql_lit(local['id'])}")
                    patched = [{"id": local["id"], "ykiho": match["ykiho"]}]
                else:
                    patched = _db_patch("pharmacies", {"id": f"eq.{local['id']}"}, patch)
                applied.extend(patched)
                print(f"  APPLIED {local['name']} -> {match['ykiho']}", flush=True)
            except Exception as exc:
                errors.append({"id": local["id"], "name": local["name"], "ykiho": match["ykiho"], "error": str(exc)})
                print(f"  ERROR apply {local['name']} -> {match['ykiho']}: {exc}", flush=True)

    marker_rows = None
    if args.apply and args.refresh_markers and applied:
        marker_rows = _refresh_markers(ROOT / "frontend/public/markers.json", client=client)
        print(f"Regenerated markers from {marker_rows} pharmacy rows", flush=True)
    if isinstance(client, LocalSqliteR2Client):
        if applied:
            export_public_r2_bundles(
                client,
                include_markers=False,
                include_catalog=True,
                include_staff=False,
                include_sync_status=False,
            )
            client.flush(close=True)
        else:
            client.close()

    summary = {
        "audited": len(pharmacies),
        "strong_matches": len(strong),
        "applied": len(applied),
        "skipped_conflicts": len(skipped_conflicts),
        "errors": len(errors),
        "marker_source_rows": marker_rows,
        "results": results,
        "applied_rows": applied,
        "conflicts": skipped_conflicts,
        "error_rows": errors,
    }
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("audited", "strong_matches", "applied", "skipped_conflicts", "errors")}, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
