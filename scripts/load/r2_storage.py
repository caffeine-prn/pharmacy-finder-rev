"""Cloudflare R2 REST API storage helpers for public JSON assets and private backups."""
import gzip
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_PUBLIC_BUCKET = "pharmacy-finder-public"
DEFAULT_BACKUP_BUCKET = "pharmacy-finder-backups"
MOIS_CACHE_KEY = "mois/mois_facility_raw_latest.jsonl.gz"
MASTER_DB_KEY = "master/pharmacy-finder.db.gz"
CATALOG_JSON_GZ_KEY = "pharmacies-catalog.json.gz"
STAFF_LOOKUP_JSON_GZ_KEY = "staff-lookup.json.gz"
STAFF_HISTORY_JSON_GZ_KEY = "staff-history.json.gz"
SYNC_STATUS_JSON_KEY = "sync-status.json"
STAFF_HISTORY_ARCHIVE_KEY = "archive/pharmacy_staff_history_20261209.jsonl.gz"


def r2_configured() -> bool:
    return bool(
        os.environ.get("CF_API_TOKEN", "").strip()
        and os.environ.get("CF_ACCOUNT_ID", "").strip()
    )


def _r2_url(bucket: str, key: str) -> str:
    acct = os.environ["CF_ACCOUNT_ID"].strip()
    quoted = urllib.parse.quote(key.lstrip("/"), safe="/")
    return f"https://api.cloudflare.com/client/v4/accounts/{acct}/r2/buckets/{bucket}/objects/{quoted}"


def _r2_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {os.environ['CF_API_TOKEN'].strip()}"}
    if extra:
        headers.update(extra)
    return headers


def upload_r2_bytes(
    bucket: str,
    key: str,
    data: bytes,
    content_type: str,
    cache_control: str | None = None,
    max_retries: int = 3,
) -> int:
    url = _r2_url(bucket, key)
    extra = {"Content-Type": content_type}
    if cache_control:
        extra["Cache-Control"] = cache_control
    headers = _r2_headers(extra)
    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method="PUT")
            with urllib.request.urlopen(req, timeout=120) as resp:
                if resp.status in (200, 201):
                    return len(data)
                raise RuntimeError(f"R2 PUT {bucket}/{key} returned HTTP {resp.status}")
        except Exception:
            if attempt + 1 >= max_retries:
                raise
            time.sleep(1.5 * (attempt + 1))
    return len(data)


def download_r2_bytes(bucket: str, key: str, max_retries: int = 3) -> bytes:
    url = _r2_url(bucket, key)
    headers = _r2_headers()
    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.read()
        except Exception:
            if attempt + 1 >= max_retries:
                raise
            time.sleep(1.5 * (attempt + 1))
    return b""


def download_r2_bytes_optional(bucket: str, key: str, max_retries: int = 3) -> bytes | None:
    """Download object from R2, returning None when the key does not exist (HTTP 404)."""
    url = _r2_url(bucket, key)
    headers = _r2_headers()
    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt + 1 >= max_retries:
                raise
            time.sleep(1.5 * (attempt + 1))
        except Exception:
            if attempt + 1 >= max_retries:
                raise
            time.sleep(1.5 * (attempt + 1))
    return None


def upload_public_json(
    file_path: str | Path,
    key: str,
    bucket: str | None = None,
    cache_control: str = "public, max-age=300",
) -> int:
    target_bucket = bucket or os.environ.get("CF_R2_PUBLIC_BUCKET", "").strip() or DEFAULT_PUBLIC_BUCKET
    data = Path(file_path).read_bytes()
    return upload_r2_bytes(
        target_bucket,
        key,
        data,
        content_type="application/json; charset=utf-8",
        cache_control=cache_control,
    )


def upload_public_json_obj(
    payload: object,
    key: str,
    bucket: str | None = None,
    cache_control: str = "public, max-age=60",
) -> int:
    target_bucket = bucket or os.environ.get("CF_R2_PUBLIC_BUCKET", "").strip() or DEFAULT_PUBLIC_BUCKET
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return upload_r2_bytes(
        target_bucket,
        key,
        data,
        content_type="application/json; charset=utf-8",
        cache_control=cache_control,
    )


def upload_public_gzip_json(
    payload: object,
    key: str,
    bucket: str | None = None,
    cache_control: str = "public, max-age=300",
) -> int:
    target_bucket = bucket or os.environ.get("CF_R2_PUBLIC_BUCKET", "").strip() or DEFAULT_PUBLIC_BUCKET
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    gz_bytes = gzip.compress(raw, compresslevel=6)
    return upload_r2_bytes(
        target_bucket,
        key,
        gz_bytes,
        content_type="application/gzip",
        cache_control=cache_control,
    )


def upload_master_sqlite(
    db_path: str | Path,
    bucket: str | None = None,
    key: str = MASTER_DB_KEY,
) -> int:
    """Gzip-compress local SQLite master DB and upload to private R2 backup bucket."""
    target_bucket = bucket or os.environ.get("CF_R2_BACKUP_BUCKET", "").strip() or DEFAULT_BACKUP_BUCKET
    raw = Path(db_path).read_bytes()
    gz_bytes = gzip.compress(raw, compresslevel=6)
    return upload_r2_bytes(
        target_bucket,
        key,
        gz_bytes,
        content_type="application/gzip",
    )


def download_master_sqlite(
    dest_path: str | Path,
    bucket: str | None = None,
    key: str = MASTER_DB_KEY,
) -> bool:
    """Download and decompress master SQLite DB from private R2 bucket. Returns False on 404."""
    target_bucket = bucket or os.environ.get("CF_R2_BACKUP_BUCKET", "").strip() or DEFAULT_BACKUP_BUCKET
    gz_bytes = download_r2_bytes_optional(target_bucket, key)
    if gz_bytes is None:
        return False
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(gzip.decompress(gz_bytes))
    tmp.replace(dest)
    return True


def upload_mois_raw_snapshot(rows: list[dict], bucket: str | None = None) -> int:
    """Persist MOIS raw facility rows as gzipped JSONL in private R2 backup bucket."""
    if not rows:
        return 0
    target_bucket = bucket or os.environ.get("CF_R2_BACKUP_BUCKET", "").strip() or DEFAULT_BACKUP_BUCKET
    lines = [json.dumps(row, ensure_ascii=False) for row in rows]
    gz_bytes = gzip.compress(("\n".join(lines) + "\n").encode("utf-8"))
    upload_r2_bytes(target_bucket, MOIS_CACHE_KEY, gz_bytes, content_type="application/gzip")
    return len(rows)


def download_mois_raw_snapshot(bucket: str | None = None) -> list[dict]:
    """Read MOIS raw facility snapshot from private R2 backup bucket."""
    target_bucket = bucket or os.environ.get("CF_R2_BACKUP_BUCKET", "").strip() or DEFAULT_BACKUP_BUCKET
    gz_bytes = download_r2_bytes(target_bucket, MOIS_CACHE_KEY)
    text = gzip.decompress(gz_bytes).decode("utf-8")
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows
