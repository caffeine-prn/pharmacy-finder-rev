import csv
import random
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import openpyxl


STAFF_LOOKUP_URL = "https://apis.data.go.kr/B551182/MadmDtlInfoService2.8/getEtcHstInfo2.8"
DEFAULT_STAFF_TIMEOUT_SECONDS = 60.0
DEFAULT_STAFF_MAX_RETRIES = 4
RETRY_BACKOFF_SCHEDULE_SECONDS = (5.0, 15.0, 30.0, 45.0)
PERMANENT_RESULT_CODES = frozenset({"12", "20", "21", "22", "30", "31", "32"})
CONGESTION_RESULT_CODES = frozenset({"05", "99"})
CONGESTION_KEYWORDS = (
    "resourcelimitexception",
    "dsopenapi",
    "gateway timeout",
    "service unavailable",
    "too many",
)


class HiraStaffAPIError(ValueError):
    """Safe upstream failure: never includes the authenticated URL or payload."""

    def __init__(self, code: str, *, permanent: bool, congestion: bool = False) -> None:
        self.code = code
        self.permanent = permanent
        self.congestion = congestion
        super().__init__(f"HIRA staff API error ({code})")


def _is_congestion_text(text: str) -> bool:
    lowered = (text or "").lower()
    return any(keyword in lowered for keyword in CONGESTION_KEYWORDS)


def _retry_backoff_seconds(attempt: int, *, jitter_ratio: float = 0.25) -> float:
    idx = min(max(attempt, 0), len(RETRY_BACKOFF_SCHEDULE_SECONDS) - 1)
    base = RETRY_BACKOFF_SCHEDULE_SECONDS[idx]
    jitter = random.uniform(0.0, base * jitter_ratio) if jitter_ratio > 0 else 0.0
    return round(base + jitter, 2)


def parse_staff_xlsx(path: str) -> dict[str, dict]:
    """Parse HIRA quarterly staff XLSX or CSV. Returns {ykiho: {pharmacist: N, herbal_pharmacist: M}}.
    Filters to 071 (약사) and 072 (한약사) only.
    """
    result = {}
    if path.lower().endswith(".csv"):
        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            next(reader, None)
            for row in reader:
                if not row or len(row) < 5:
                    continue
                ykiho = str(row[0] or "").strip()
                code = str(row[2] or "").strip()
                count = int(row[4] or 0)
                if not ykiho or code not in ("071", "072"):
                    continue
                if ykiho not in result:
                    result[ykiho] = {"pharmacist": 0, "herbal_pharmacist": 0}
                if code == "071":
                    result[ykiho]["pharmacist"] += count
                elif code == "072":
                    result[ykiho]["herbal_pharmacist"] += count
        return result

    wb = openpyxl.load_workbook(path, read_only=True)
    ws = wb.active
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or len(row) < 5:
            continue
        ykiho = str(row[0] or "").strip()
        code = str(row[2] or "").strip()
        count = int(row[4] or 0)
        if not ykiho or code not in ("071", "072"):
            continue
        if ykiho not in result:
            result[ykiho] = {"pharmacist": 0, "herbal_pharmacist": 0}
        if code == "071":
            result[ykiho]["pharmacist"] += count
        elif code == "072":
            result[ykiho]["herbal_pharmacist"] += count
    wb.close()
    return result


def _text(item: ET.Element, tag: str) -> str:
    return (item.findtext(tag) or "").strip()


def parse_staff_lookup_xml(xml_text: str) -> tuple[list[dict], int]:
    """Parse HIRA on-demand staff XML from getEtcHstInfo2.8."""
    root = ET.fromstring(xml_text)
    result_code = (
        root.findtext(".//resultCode")
        or root.findtext(".//returnReasonCode")
        or ""
    ).strip()
    if result_code != "00":
        result_msg = (
            root.findtext(".//resultMsg")
            or root.findtext(".//errMsg")
            or root.findtext(".//returnAuthMsg")
            or ""
        ).strip()
        safe_code = result_code if result_code.isdigit() else "invalid_response"
        congestion = (
            result_code in CONGESTION_RESULT_CODES
            or _is_congestion_text(result_msg)
        )
        raise HiraStaffAPIError(
            safe_code,
            permanent=result_code in PERMANENT_RESULT_CODES,
            congestion=congestion,
        )

    total_count = int(root.findtext(".//totalCount", "0") or "0")
    rows = []
    for item in root.findall(".//item"):
        raw = {child.tag: child.text for child in item}
        count_text = _text(item, "gnlNopCnt")
        rows.append({
            "ykiho": _text(item, "ykiho"),
            "pharmacy_name": _text(item, "yadmNm"),
            "staff_type_code": _text(item, "gnlNopDtlCd"),
            "staff_type_name": _text(item, "dtlGnlNopCdNm"),
            "staff_count": int(count_text or "0"),
            "raw": raw,
        })
    return rows, total_count


def fetch_staff_lookup(
    api_key: str,
    ykiho: str,
    page_size: int = 100,
    max_retries: int = DEFAULT_STAFF_MAX_RETRIES,
    timeout: float = DEFAULT_STAFF_TIMEOUT_SECONDS,
) -> tuple[list[dict], int]:
    """Fetch current HIRA staff composition for one pharmacy ykiho."""
    encoded_key = urllib.parse.quote(api_key, safe="")
    query = urllib.parse.urlencode({
        "pageNo": 1,
        "numOfRows": page_size,
        "ykiho": ykiho,
    })
    url = f"{STAFF_LOOKUP_URL}?serviceKey={encoded_key}&{query}"

    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                xml_text = resp.read().decode("utf-8")
            return parse_staff_lookup_xml(xml_text)
        except urllib.error.HTTPError as error:
            permanent = 400 <= error.code < 500 and error.code not in {400, 408, 429}
            congestion = error.code in {408, 429, 500, 502, 503, 504}
            failure = HiraStaffAPIError(
                f"HTTP_{error.code}",
                permanent=permanent,
                congestion=congestion,
            )
            try:
                body = error.read(65536).decode("utf-8", errors="replace")
                if body.strip().startswith("<"):
                    parse_staff_lookup_xml(body)
                elif _is_congestion_text(body):
                    failure = HiraStaffAPIError(
                        f"HTTP_{error.code}",
                        permanent=False,
                        congestion=True,
                    )
            except HiraStaffAPIError as detail:
                if detail.code != "invalid_response":
                    failure = HiraStaffAPIError(
                        f"HTTP_{error.code}/API_{detail.code}",
                        permanent=permanent or detail.permanent,
                        congestion=congestion or detail.congestion,
                    )
            except (ET.ParseError, UnicodeError, OSError, ValueError):
                pass
            finally:
                error.close()
            if failure.permanent or attempt == max_retries - 1:
                raise failure from None
        except HiraStaffAPIError as error:
            if error.permanent or attempt == max_retries - 1:
                raise
        except (urllib.error.URLError, TimeoutError, OSError, ET.ParseError, UnicodeError) as error:
            if attempt == max_retries - 1:
                raise HiraStaffAPIError(
                    type(error).__name__,
                    permanent=False,
                    congestion=isinstance(error, TimeoutError),
                ) from None
        time.sleep(_retry_backoff_seconds(attempt))
    raise HiraStaffAPIError("invalid_retry_limit", permanent=True)


def sum_staff_count(rows: list[dict], code: str, name: str) -> int:
    return sum(
        int(row.get("staff_count") or 0)
        for row in rows
        if row.get("staff_type_code") == code or row.get("staff_type_name") == name
    )
