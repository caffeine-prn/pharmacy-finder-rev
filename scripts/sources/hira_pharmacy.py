import csv
import random
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime


OPCLO_BASE_URL = "https://apis.data.go.kr/B551182/yadmOpCloInfoService2/getHospPharmacyOpCloList1"
PHARMACY_BASE_URL = "https://apis.data.go.kr/B551182/pharmacyInfoService/getParmacyBasisList"
HIRA_SIDO_CODES = (
    ("110000", "서울"),
    ("210000", "부산"),
    ("220000", "인천"),
    ("230000", "대구"),
    ("250000", "대전"),
    ("260000", "울산"),
    ("310000", "경기"),
    ("320000", "강원"),
    ("330000", "충북"),
    ("340000", "충남"),
    ("350000", "전북"),
    ("360000", "전남광주"),
    ("370000", "경북"),
    ("380000", "경남"),
    ("390000", "제주"),
    ("410000", "세종"),
)
# Large provinces (>5,000 pharmacies) exceed data.go.kr's 30s gateway timeout when
# fetched in one sidoCd call; split them by official 2026.9 sgguCd (max <=570/unit).
HIRA_SPLIT_SGGU_CODES = {
    "110000": (
        "110001", "110002", "110003", "110004", "110005",
        "110006", "110007", "110008", "110009", "110010",
        "110011", "110012", "110013", "110014", "110015",
        "110016", "110017", "110018", "110019", "110020",
        "110021", "110022", "110023", "110024", "110025",
    ),
    "310000": (
        "310001", "310009", "310011", "310100", "310200",
        "310301", "310302", "310303", "310401", "310402",
        "310403", "310601", "310602", "310603", "310604",
        "310701", "310702", "310800", "310900", "311000",
        "311101", "311102", "311200", "311300", "311400",
        "311500", "311600", "311700", "311800", "311901",
        "311902", "311903", "312001", "312002", "312003",
        "312100", "312200", "312300", "312400", "312501",
        "312502", "312503", "312504", "312600", "312700",
        "312800", "312900",
    ),
}

DEFAULT_HIRA_TIMEOUT_SECONDS = 60.0
DEFAULT_HIRA_DELAY_SECONDS = 0.5
DEFAULT_HIRA_MAX_RETRIES = 4
DEFAULT_HIRA_MAX_WORKERS = 1
RETRY_BACKOFF_SCHEDULE_SECONDS = (5.0, 15.0, 30.0, 45.0)
PERMANENT_HIRA_RESULT_CODES = frozenset({"12", "20", "21", "22", "30", "31", "32"})
CONGESTION_HIRA_RESULT_CODES = frozenset({"05", "99"})
CONGESTION_HIRA_KEYWORDS = (
    "resourcelimitexception",
    "dsopenapi",
    "service_access_denied_error",
    "limited_number_of_service_requests",
    "gateway timeout",
    "service unavailable",
    "too many",
)


class HiraAPIError(ValueError):
    """Safe HIRA upstream failure that never leaks API keys or raw URLs."""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        permanent: bool = False,
        congestion: bool = False,
    ) -> None:
        self.code = code
        self.detail = message
        self.permanent = permanent
        self.congestion = congestion
        label = f"HIRA API error ({code})"
        if message:
            label = f"{label}: {message}"
        super().__init__(label)


def _is_congestion_message(text: str) -> bool:
    lowered = (text or "").lower()
    return any(keyword in lowered for keyword in CONGESTION_HIRA_KEYWORDS)


def _retry_backoff_seconds(
    attempt: int,
    *,
    jitter_ratio: float = 0.25,
    congestion: bool = False,
) -> float:
    idx = min(max(attempt, 0), len(RETRY_BACKOFF_SCHEDULE_SECONDS) - 1)
    base = RETRY_BACKOFF_SCHEDULE_SECONDS[idx]
    if congestion and attempt == 0:
        base = max(base, 5.0)
    jitter = random.uniform(0.0, base * jitter_ratio) if jitter_ratio > 0 else 0.0
    return round(base + jitter, 2)


def _extract_hira_xml_error(root: ET.Element) -> HiraAPIError | None:
    result_code = (
        root.findtext(".//resultCode")
        or root.findtext(".//returnReasonCode")
        or ""
    ).strip()
    if result_code == "00":
        return None
    result_msg = (
        root.findtext(".//resultMsg")
        or root.findtext(".//errMsg")
        or root.findtext(".//returnAuthMsg")
        or "unknown"
    ).strip()
    safe_code = result_code if result_code.isdigit() else "invalid_response"
    permanent = result_code in PERMANENT_HIRA_RESULT_CODES
    congestion = (
        result_code in CONGESTION_HIRA_RESULT_CODES
        or _is_congestion_message(result_msg)
    )
    return HiraAPIError(
        safe_code,
        result_msg[:160],
        permanent=permanent,
        congestion=congestion,
    )


def _classify_http_error(error: urllib.error.HTTPError) -> HiraAPIError:
    status = error.code
    permanent = 400 <= status < 500 and status not in {400, 408, 429}
    congestion = status in {408, 429, 500, 502, 503, 504}
    failure = HiraAPIError(
        f"HTTP_{status}",
        f"HTTP {status}",
        permanent=permanent,
        congestion=congestion,
    )
    try:
        body = error.read(65536).decode("utf-8", errors="replace")
        if body.strip().startswith("<"):
            root = ET.fromstring(body)
            detail = _extract_hira_xml_error(root)
            if detail and detail.code != "invalid_response":
                failure = HiraAPIError(
                    f"HTTP_{status}/API_{detail.code}",
                    detail.detail,
                    permanent=permanent or detail.permanent,
                    congestion=congestion or detail.congestion,
                )
        elif _is_congestion_message(body):
            failure = HiraAPIError(
                f"HTTP_{status}",
                "upstream congestion",
                permanent=False,
                congestion=True,
            )
    except (ET.ParseError, UnicodeError, OSError, ValueError):
        pass
    finally:
        error.close()
    return failure


def _fetch_xml_with_retry(
    url: str,
    *,
    label: str,
    max_retries: int = DEFAULT_HIRA_MAX_RETRIES,
    timeout: float = DEFAULT_HIRA_TIMEOUT_SECONDS,
) -> str:
    attempts = max(1, max_retries)
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                xml_text = resp.read().decode("utf-8")
            root = ET.fromstring(xml_text)
            xml_error = _extract_hira_xml_error(root)
            if xml_error is not None:
                raise xml_error
            return xml_text
        except urllib.error.HTTPError as error:
            failure = _classify_http_error(error)
            if failure.permanent or attempt >= attempts - 1:
                raise failure from None
            wait = _retry_backoff_seconds(attempt, congestion=failure.congestion)
            print(
                f"  {label} attempt {attempt + 1}/{attempts} failed: {failure}, retrying in {wait:.1f}s...",
                flush=True,
            )
            time.sleep(wait)
        except HiraAPIError as error:
            if error.permanent or attempt >= attempts - 1:
                raise
            wait = _retry_backoff_seconds(attempt, congestion=error.congestion)
            print(
                f"  {label} attempt {attempt + 1}/{attempts} failed: {error}, retrying in {wait:.1f}s...",
                flush=True,
            )
            time.sleep(wait)
        except (urllib.error.URLError, TimeoutError, OSError, ET.ParseError, UnicodeError) as error:
            failure = HiraAPIError(
                type(error).__name__,
                permanent=False,
                congestion=isinstance(error, TimeoutError),
            )
            if attempt >= attempts - 1:
                raise failure from None
            wait = _retry_backoff_seconds(attempt, congestion=failure.congestion)
            print(
                f"  {label} attempt {attempt + 1}/{attempts} failed: {failure}, retrying in {wait:.1f}s...",
                flush=True,
            )
            time.sleep(wait)
    raise HiraAPIError("invalid_retry_limit", permanent=True)


def _blank_to_none(value: str | None):
    if value is None:
        return None
    value = value.strip()
    return value or None


def _parse_yyyymmdd(value: str | None):
    value = _blank_to_none(value)
    if value is None:
        return None
    return datetime.strptime(value, "%Y%m%d").date()


def parse_hira_xml(xml_text: str) -> tuple[list[dict], int]:
    root = ET.fromstring(xml_text)
    xml_error = _extract_hira_xml_error(root)
    if xml_error is not None:
        raise xml_error
    total_count = int(root.findtext(".//totalCount", "0") or "0")
    items = []
    for item in root.findall(".//item"):
        x_pos = item.findtext("XPos", "")
        y_pos = item.findtext("YPos", "")
        items.append({
            "ykiho": item.findtext("ykiho", ""),
            "name": item.findtext("yadmNm", ""),
            "category": item.findtext("clCdNm", ""),
            "sido": item.findtext("sidoCdNm", ""),
            "sigungu": item.findtext("sgguCdNm", ""),
            "address": item.findtext("addr", ""),
            "phone": item.findtext("telno", ""),
            "open_date": item.findtext("estbDd", ""),
            "longitude": float(x_pos) if x_pos else None,
            "latitude": float(y_pos) if y_pos else None,
        })
    return items, total_count


def _fetch_hira_page(
    base_url: str,
    encoded_key: str,
    page: int,
    page_size: int,
    max_retries: int,
    timeout: float = DEFAULT_HIRA_TIMEOUT_SECONDS,
    sido_cd: str | None = None,
    sggu_cd: str | None = None,
) -> tuple[list[dict], int]:
    url = f"{base_url}?ServiceKey={encoded_key}&pageNo={page}&numOfRows={page_size}"
    if sido_cd:
        url = f"{url}&sidoCd={sido_cd}"
    if sggu_cd:
        url = f"{url}&sgguCd={sggu_cd}"
    if sggu_cd:
        label = f"HIRA sggu={sggu_cd} page {page}"
    elif sido_cd:
        label = f"HIRA sido={sido_cd} page {page}"
    else:
        label = f"HIRA page {page}"
    xml_text = _fetch_xml_with_retry(
        url,
        label=label,
        max_retries=max_retries,
        timeout=timeout,
    )
    return parse_hira_xml(xml_text)


def fetch_hira_pharmacies_by_name(
    api_key: str,
    name: str,
    page_size: int = 100,
    max_retries: int = DEFAULT_HIRA_MAX_RETRIES,
    timeout: float = DEFAULT_HIRA_TIMEOUT_SECONDS,
) -> list[dict]:
    encoded_key = urllib.parse.quote(api_key, safe="")
    query = urllib.parse.urlencode({
        "pageNo": "1",
        "numOfRows": str(page_size),
        "yadmNm": name,
    })
    url = f"{PHARMACY_BASE_URL}?ServiceKey={encoded_key}&{query}"
    xml_text = _fetch_xml_with_retry(
        url,
        label=f"HIRA search({name})",
        max_retries=max_retries,
        timeout=timeout,
    )
    items, _ = parse_hira_xml(xml_text)
    return items


def get_hira_region_units() -> list[tuple[str, str, str | None]]:
    """Return all 86 HIRA regional fetch units sorted deterministically by (sido_cd, sggu_cd)."""
    targets: list[tuple[str, str, str | None]] = []
    for sido_cd, sido_name in HIRA_SIDO_CODES:
        split_sggus = HIRA_SPLIT_SGGU_CODES.get(sido_cd)
        if split_sggus:
            for sggu_cd in split_sggus:
                targets.append((sido_cd, f"{sido_name}/{sggu_cd}", sggu_cd))
        else:
            targets.append((sido_cd, sido_name, None))
    targets.sort(key=lambda item: (item[0], item[2] or ""))
    return targets


def select_rolling_region_units(
    today: date,
    cycle_days: int = 14,
) -> tuple[int, list[tuple[str, str, str | None]]]:
    """Deterministically select today's slice of HIRA regions so all 86 units rotate in `cycle_days`."""
    units = get_hira_region_units()
    days = max(1, cycle_days)
    cycle_day = today.toordinal() % days
    base, rem = divmod(len(units), days)
    start = cycle_day * base + min(cycle_day, rem)
    end = start + base + (1 if cycle_day < rem else 0)
    return cycle_day, units[start:end]


def fetch_hira_region_slice(
    api_key: str,
    regions: list[tuple[str, str, str | None]],
    *,
    page_size: int = 2500,
    delay: float = DEFAULT_HIRA_DELAY_SECONDS,
    max_retries: int = DEFAULT_HIRA_MAX_RETRIES,
    timeout: float = DEFAULT_HIRA_TIMEOUT_SECONDS,
) -> tuple[list[dict], list[str], list[str]]:
    """Fetch a subset of HIRA regions fault-tolerantly so one congested region never aborts the rest."""
    encoded_key = urllib.parse.quote(api_key, safe="")
    region_page_size = max(page_size, 2500)
    deduped: dict[str, dict] = {}
    succeeded: list[str] = []
    failed: list[str] = []

    for idx, (sido_cd, region_label, sggu_cd) in enumerate(regions, start=1):
        if idx > 1 and delay:
            time.sleep(delay)
        try:
            items, total_count = _fetch_hira_page(
                PHARMACY_BASE_URL,
                encoded_key,
                1,
                region_page_size,
                max_retries,
                timeout=timeout,
                sido_cd=sido_cd,
                sggu_cd=sggu_cd,
            )
            region_items = items[:]
            if len(region_items) < total_count:
                total_pages = (total_count + region_page_size - 1) // region_page_size
                for page in range(2, total_pages + 1):
                    if delay:
                        time.sleep(delay)
                    more, _ = _fetch_hira_page(
                        PHARMACY_BASE_URL,
                        encoded_key,
                        page,
                        region_page_size,
                        max_retries,
                        timeout=timeout,
                        sido_cd=sido_cd,
                        sggu_cd=sggu_cd,
                    )
                    region_items.extend(more)
            for item in region_items:
                yk = (item.get("ykiho") or "").strip()
                if yk:
                    deduped[yk] = item
            succeeded.append(region_label)
            print(
                f"  HIRA rolling region {idx}/{len(regions)} {region_label}: "
                f"{len(region_items)}/{total_count} (slice unique={len(deduped)})",
                flush=True,
            )
        except Exception as exc:
            failed.append(f"{region_label}: {exc}")
            print(
                f"  HIRA rolling region {idx}/{len(regions)} {region_label} failed (continuing): {exc}",
                flush=True,
            )

    return list(deduped.values()), succeeded, failed


def fetch_all_hira_pharmacies(
    api_key: str,
    page_size: int = 1000,
    delay: float = DEFAULT_HIRA_DELAY_SECONDS,
    max_retries: int = DEFAULT_HIRA_MAX_RETRIES,
    max_workers: int = DEFAULT_HIRA_MAX_WORKERS,
    timeout: float = DEFAULT_HIRA_TIMEOUT_SECONDS,
    by_sido: bool = False,
) -> list[dict]:
    encoded_key = urllib.parse.quote(api_key, safe="")
    if by_sido:
        region_page_size = max(page_size, 2500)
        targets = get_hira_region_units()

        deduped: dict[str, dict] = {}
        expected_total = 0
        for idx, (sido_cd, region_label, sggu_cd) in enumerate(targets, start=1):
            if idx > 1 and delay:
                time.sleep(delay)
            items, total_count = _fetch_hira_page(
                PHARMACY_BASE_URL,
                encoded_key,
                1,
                region_page_size,
                max_retries,
                timeout=timeout,
                sido_cd=sido_cd,
                sggu_cd=sggu_cd,
            )
            expected_total += total_count
            region_items = items[:]
            if len(region_items) < total_count:
                total_pages = (total_count + region_page_size - 1) // region_page_size
                for page in range(2, total_pages + 1):
                    if delay:
                        time.sleep(delay)
                    more, _ = _fetch_hira_page(
                        PHARMACY_BASE_URL,
                        encoded_key,
                        page,
                        region_page_size,
                        max_retries,
                        timeout=timeout,
                        sido_cd=sido_cd,
                        sggu_cd=sggu_cd,
                    )
                    region_items.extend(more)
            for item in region_items:
                yk = (item.get("ykiho") or "").strip()
                if yk:
                    deduped[yk] = item
            print(
                f"  HIRA region {idx}/{len(targets)} {region_label}: "
                f"{len(region_items)}/{total_count} (unique total={len(deduped)})",
                flush=True,
            )
        print(
            f"  HIRA by_sido complete: unique={len(deduped)}, sum_total_count={expected_total}",
            flush=True,
        )
        return list(deduped.values())

    first_items, total_count = _fetch_hira_page(
        PHARMACY_BASE_URL, encoded_key, 1, page_size, max_retries, timeout=timeout
    )
    all_items = first_items[:]
    print(f"  HIRA page 1: {len(all_items)}/{total_count}", flush=True)
    if len(all_items) >= total_count:
        return all_items

    total_pages = (total_count + page_size - 1) // page_size
    workers = max(1, min(max_workers, total_pages - 1))
    if workers == 1:
        for page in range(2, total_pages + 1):
            if delay:
                time.sleep(delay)
            items, _ = _fetch_hira_page(
                PHARMACY_BASE_URL, encoded_key, page, page_size, max_retries, timeout=timeout
            )
            all_items.extend(items)
            print(f"  HIRA page {page}: {len(all_items)}/{total_count}", flush=True)
        return all_items

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(
                _fetch_hira_page,
                PHARMACY_BASE_URL,
                encoded_key,
                page,
                page_size,
                max_retries,
                timeout,
            ): page
            for page in range(2, total_pages + 1)
        }
        for future in as_completed(futures):
            page = futures[future]
            items, _ = future.result()
            all_items.extend(items)
            print(f"  HIRA page {page}: {len(all_items)}/{total_count}", flush=True)
            if delay:
                time.sleep(delay)

    return all_items


def parse_hira_opclo_xml(xml_text: str) -> tuple[list[dict], int]:
    root = ET.fromstring(xml_text)
    xml_error = _extract_hira_xml_error(root)
    if xml_error is not None:
        raise xml_error
    total_count = int(root.findtext(".//totalCount", "0") or "0")
    items = []
    for item in root.findall(".//item"):
        event_type = item.findtext("estbCnclTp", "")
        event_date_raw = item.findtext("estbDd", "")
        items.append({
            "ykiho": item.findtext("ykiho", ""),
            "name": item.findtext("yadmNm", ""),
            "category": item.findtext("clCdNm", ""),
            "sido": item.findtext("sidoCdNm", ""),
            "sido_code": item.findtext("sidoCd", ""),
            "address": item.findtext("addr", ""),
            "phone": item.findtext("telno", ""),
            "event_type": event_type,
            "event_date": event_date_raw,
            "crtr_ym": item.findtext("crtrYm", ""),
            "opclo_type": event_type,
            "raw": {child.tag: child.text for child in item},
        })
    return items, total_count


def _fetch_hira_opclo_page(
    encoded_key: str,
    page: int,
    page_size: int,
    opclo_type: str,
    crtr_ym: str,
    max_retries: int,
    timeout: float = DEFAULT_HIRA_TIMEOUT_SECONDS,
) -> tuple[list[dict], int]:
    query = urllib.parse.urlencode({
        "pageNo": page,
        "numOfRows": page_size,
        "crtrYm": crtr_ym,
        "yadmTp": "2",
        "opCloTp": opclo_type,
    })
    url = f"{OPCLO_BASE_URL}?ServiceKey={encoded_key}&{query}"
    xml_text = _fetch_xml_with_retry(
        url,
        label=f"HIRA op/clo page {page} type {opclo_type}",
        max_retries=max_retries,
        timeout=timeout,
    )
    return parse_hira_opclo_xml(xml_text)


def _fetch_all_hira_opclo_type(
    encoded_key: str,
    opclo_type: str,
    crtr_ym: str,
    page_size: int,
    delay: float,
    max_retries: int,
    max_workers: int,
    timeout: float = DEFAULT_HIRA_TIMEOUT_SECONDS,
) -> list[dict]:
    first_items, total_count = _fetch_hira_opclo_page(
        encoded_key, 1, page_size, opclo_type, crtr_ym, max_retries, timeout=timeout
    )
    all_items = first_items[:]
    print(f"  HIRA op/clo type {opclo_type} page 1: {len(all_items)}/{total_count}", flush=True)
    if len(all_items) >= total_count:
        return all_items

    total_pages = (total_count + page_size - 1) // page_size
    workers = max(1, min(max_workers, total_pages - 1))
    if workers == 1:
        for page in range(2, total_pages + 1):
            if delay:
                time.sleep(delay)
            items, _ = _fetch_hira_opclo_page(
                encoded_key, page, page_size, opclo_type, crtr_ym, max_retries, timeout=timeout
            )
            all_items.extend(items)
            print(f"  HIRA op/clo type {opclo_type} page {page}: {len(all_items)}/{total_count}", flush=True)
        return all_items

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(
                _fetch_hira_opclo_page,
                encoded_key,
                page,
                page_size,
                opclo_type,
                crtr_ym,
                max_retries,
                timeout,
            ): page
            for page in range(2, total_pages + 1)
        }
        for future in as_completed(futures):
            page = futures[future]
            items, _ = future.result()
            all_items.extend(items)
            print(f"  HIRA op/clo type {opclo_type} page {page}: {len(all_items)}/{total_count}", flush=True)
            if delay:
                time.sleep(delay)
    return all_items


def filter_hira_opclo_events(
    events: list[dict],
    since: date | None,
    until: date | None,
) -> list[dict]:
    filtered = []
    for event in events:
        event_date = _parse_yyyymmdd(event.get("event_date"))
        if event_date is None:
            continue
        if since and event_date < since:
            continue
        if until and event_date > until:
            continue
        filtered.append(event)
    return filtered


def fetch_hira_opclo_events(
    api_key: str,
    since: date | None = None,
    until: date | None = None,
    crtr_ym: str | None = None,
    page_size: int = 1000,
    delay: float = DEFAULT_HIRA_DELAY_SECONDS,
    max_retries: int = DEFAULT_HIRA_MAX_RETRIES,
    max_workers: int = DEFAULT_HIRA_MAX_WORKERS,
    timeout: float = DEFAULT_HIRA_TIMEOUT_SECONDS,
) -> list[dict]:
    """Fetch HIRA pharmacy opening/closing/suspension events.

    The public API's server-side `crtrYm` behavior is not reliable enough to use
    as the only filter, so callers should pass a baseline `since` date and this
    function will filter by `estbDd` locally.
    """
    encoded_key = urllib.parse.quote(api_key, safe="")
    crtr_ym = crtr_ym or datetime.now().strftime("%Y%m")
    all_events = []
    for idx, opclo_type in enumerate(("0", "1", "2", "3")):
        if idx > 0 and delay:
            time.sleep(delay)
        events = _fetch_all_hira_opclo_type(
            encoded_key,
            opclo_type,
            crtr_ym,
            page_size,
            delay,
            max_retries,
            max_workers,
            timeout=timeout,
        )
        all_events.extend(events)
    return filter_hira_opclo_events(all_events, since=since, until=until)


def opclo_events_as_hira_candidates(events: list[dict]) -> list[dict]:
    candidates = []
    for event in events:
        if event.get("event_type") != "개업" or not event.get("ykiho"):
            continue
        candidates.append({
            "ykiho": event.get("ykiho", ""),
            "name": event.get("name", ""),
            "category": event.get("category", "약국"),
            "sido": event.get("sido", ""),
            "sigungu": "",
            "address": event.get("address", ""),
            "phone": event.get("phone", ""),
            "open_date": event.get("event_date", ""),
            "longitude": None,
            "latitude": None,
            "source": "hira_opclo",
        })
    return candidates


def load_hira_snapshot_csv(path: str) -> list[dict]:
    """Load HIRA pharmacy snapshot CSV (e.g. 2.약국정보서비스 2025.6.csv) for recovery fallback."""
    items = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            ykiho = (row.get("암호화요양기호") or "").strip()
            if not ykiho:
                continue
            x_raw = (row.get("좌표(X)") or "").strip()
            y_raw = (row.get("좌표(Y)") or "").strip()
            items.append({
                "ykiho": ykiho,
                "name": (row.get("요양기관명") or "").strip(),
                "category": (row.get("종별코드명") or "약국").strip(),
                "sido": (row.get("시도코드명") or "").strip(),
                "sigungu": (row.get("시군구코드명") or "").strip(),
                "address": (row.get("주소") or "").strip(),
                "phone": (row.get("전화번호") or "").strip(),
                "open_date": (row.get("개설일자") or "").replace("-", "").strip(),
                "longitude": float(x_raw) if x_raw else None,
                "latitude": float(y_raw) if y_raw else None,
                "source": "hira_snapshot_csv",
            })
    return items
