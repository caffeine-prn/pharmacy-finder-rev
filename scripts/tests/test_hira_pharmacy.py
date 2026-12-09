import os
from datetime import date
from io import BytesIO
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest

from sources import hira_pharmacy
from sources.hira_pharmacy import (
    DEFAULT_HIRA_MAX_RETRIES,
    DEFAULT_HIRA_MAX_WORKERS,
    DEFAULT_HIRA_TIMEOUT_SECONDS,
    HiraAPIError,
    fetch_all_hira_pharmacies,
    fetch_hira_opclo_events,
    fetch_hira_pharmacies_by_name,
    filter_hira_opclo_events,
    opclo_events_as_hira_candidates,
    parse_hira_opclo_xml,
    parse_hira_xml,
)
from sources.hira_staff import parse_staff_lookup_xml, sum_staff_count

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")

def test_parse_hira_xml():
    xml_path = os.path.join(FIXTURE_DIR, "sample_hira_response.xml")
    with open(xml_path) as f:
        xml_text = f.read()
    items, total_count = parse_hira_xml(xml_text)
    assert total_count == 1
    assert len(items) == 1
    item = items[0]
    assert item["ykiho"] == "TESTYKIHO001"
    assert item["name"] == "테스트약국"
    assert item["longitude"] == 127.0312
    assert item["latitude"] == 37.4998
    assert item["sido"] == "서울"
    assert item["sigungu"] == "강남구"
    assert item["phone"] == "02-1234-5678"


def test_parse_hira_opclo_xml():
    xml_path = os.path.join(FIXTURE_DIR, "sample_hira_opclo_response.xml")
    with open(xml_path) as f:
        xml_text = f.read()
    items, total_count = parse_hira_opclo_xml(xml_text)
    assert total_count == 1
    assert len(items) == 1
    item = items[0]
    assert item["ykiho"] == "TESTYKIHO002"
    assert item["name"] == "테스트약국"
    assert item["event_type"] == "개업"
    assert item["event_date"] == "20260412"
    assert item["crtr_ym"] == "202604"


def test_filter_hira_opclo_events_by_baseline_date():
    events = [
        {"ykiho": "OLD", "event_date": "20260331", "event_type": "개업"},
        {"ykiho": "NEW", "event_date": "20260401", "event_type": "개업"},
        {"ykiho": "FUTURE", "event_date": "20260516", "event_type": "개업"},
    ]
    filtered = filter_hira_opclo_events(
        events,
        since=date(2026, 4, 1),
        until=date(2026, 5, 15),
    )
    assert [event["ykiho"] for event in filtered] == ["NEW"]


def test_opclo_open_events_become_hira_candidates():
    events = [
        {
            "ykiho": "YK-OPEN",
            "name": "새약국",
            "address": "서울특별시 강남구 테헤란로 10",
            "event_type": "개업",
            "event_date": "20260412",
        },
        {
            "ykiho": "YK-CLOSED",
            "name": "닫힌약국",
            "address": "서울특별시 강남구 테헤란로 11",
            "event_type": "폐업",
            "event_date": "20260413",
        },
    ]
    candidates = opclo_events_as_hira_candidates(events)
    assert len(candidates) == 1
    assert candidates[0]["ykiho"] == "YK-OPEN"
    assert candidates[0]["source"] == "hira_opclo"


def test_parse_staff_lookup_xml():
    xml_path = os.path.join(FIXTURE_DIR, "sample_hira_staff_lookup_response.xml")
    with open(xml_path) as f:
        xml_text = f.read()

    rows, total_count = parse_staff_lookup_xml(xml_text)

    assert total_count == 2
    assert len(rows) == 2
    assert rows[0]["ykiho"] == "TESTYKIHO003"
    assert rows[0]["staff_type_code"] == "071"
    assert rows[0]["staff_type_name"] == "약사"
    assert rows[0]["staff_count"] == 2
    assert sum_staff_count(rows, "071", "약사") == 2
    assert sum_staff_count(rows, "072", "한약사") == 1


def test_parse_hira_xml_detects_dsopenapi_resource_limit_error():
    xml = (
        "<response><header><resultCode>99</resultCode>"
        "<resultMsg>ResourceLimitException: dsOpenapi pool exhausted</resultMsg>"
        "</header></response>"
    )
    with pytest.raises(HiraAPIError) as caught:
        parse_hira_xml(xml)
    assert caught.value.code == "99"
    assert caught.value.permanent is False
    assert caught.value.congestion is True


def test_parse_hira_xml_detects_gateway_permanent_error():
    xml = (
        "<OpenAPI_ServiceResponse><cmmMsgHeader>"
        "<returnReasonCode>12</returnReasonCode>"
        "<returnAuthMsg>SERVICE_NOT_FOUND</returnAuthMsg>"
        "</cmmMsgHeader></OpenAPI_ServiceResponse>"
    )
    with pytest.raises(HiraAPIError) as caught:
        parse_hira_xml(xml)
    assert caught.value.code == "12"
    assert caught.value.permanent is True


def test_fetch_all_hira_pharmacies_retries_dsopenapi_504_timeout_with_backoff(monkeypatch):
    dsopenapi_xml = (
        b"<response><header><resultCode>99</resultCode>"
        b"<resultMsg>ResourceLimitException: dsOpenapi</resultMsg></header></response>"
    )
    ok_xml = (
        b"<response><header><resultCode>00</resultCode></header><body>"
        b"<totalCount>1</totalCount><items><item>"
        b"<ykiho>YK1</ykiho><yadmNm>\xed\x85\x8c\xec\x8a\xa4\xed\x8a\xb8\xec\x95\xbd\xea\xb5\xad</yadmNm>"
        b"</item></items></body></response>"
    )
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(timeout)
        idx = len(calls)
        if idx == 1:
            return BytesIO(dsopenapi_xml)
        if idx == 2:
            raise HTTPError(req.full_url, 504, "Gateway Timeout", {}, BytesIO(b"Gateway Timeout"))
        if idx == 3:
            raise TimeoutError("timed out")
        return BytesIO(ok_xml)

    sleeps = []
    monkeypatch.setattr(hira_pharmacy.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(hira_pharmacy.time, "sleep", sleeps.append)
    monkeypatch.setattr(hira_pharmacy.random, "uniform", lambda a, b: 0.0)

    items = fetch_all_hira_pharmacies("secret-key", page_size=100, delay=0.0)

    assert len(items) == 1
    assert items[0]["ykiho"] == "YK1"
    assert len(calls) == 4
    assert all(t == DEFAULT_HIRA_TIMEOUT_SECONDS for t in calls)
    assert sleeps == [5.0, 15.0, 30.0]


def test_fetch_all_hira_pharmacies_defaults_to_sequential_with_delay(monkeypatch):
    assert DEFAULT_HIRA_MAX_WORKERS == 1
    assert DEFAULT_HIRA_MAX_RETRIES == 4
    assert DEFAULT_HIRA_TIMEOUT_SECONDS == 60.0

    page1 = (
        b"<response><header><resultCode>00</resultCode></header><body>"
        b"<totalCount>2</totalCount><items><item><ykiho>YK1</ykiho><yadmNm>A</yadmNm></item></items></body></response>"
    )
    page2 = (
        b"<response><header><resultCode>00</resultCode></header><body>"
        b"<totalCount>2</totalCount><items><item><ykiho>YK2</ykiho><yadmNm>B</yadmNm></item></items></body></response>"
    )
    urlopen = Mock(side_effect=[BytesIO(page1), BytesIO(page2)])
    sleeps = []
    monkeypatch.setattr(hira_pharmacy.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(hira_pharmacy.time, "sleep", sleeps.append)

    items = fetch_all_hira_pharmacies("secret-key", page_size=1, delay=0.5)

    assert [item["ykiho"] for item in items] == ["YK1", "YK2"]
    assert sleeps == [0.5]


def test_fetch_hira_opclo_retries_api_05_and_stops_on_permanent_error(monkeypatch):
    api_05 = (
        b"<OpenAPI_ServiceResponse><cmmMsgHeader>"
        b"<returnReasonCode>05</returnReasonCode>"
        b"<errMsg>SERVICE_TIMEOUT_ERROR</errMsg>"
        b"</cmmMsgHeader></OpenAPI_ServiceResponse>"
    )
    ok_empty = (
        b"<response><header><resultCode>00</resultCode></header>"
        b"<body><totalCount>0</totalCount><items></items></body></response>"
    )
    urlopen = Mock(side_effect=[
        BytesIO(api_05),
        BytesIO(ok_empty),
        BytesIO(ok_empty),
        BytesIO(ok_empty),
        BytesIO(ok_empty),
    ])
    sleeps = []
    monkeypatch.setattr(hira_pharmacy.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(hira_pharmacy.time, "sleep", sleeps.append)
    monkeypatch.setattr(hira_pharmacy.random, "uniform", lambda a, b: 0.0)

    events = fetch_hira_opclo_events("secret-key", delay=0.0)
    assert events == []
    assert urlopen.call_count == 5
    assert sleeps == [5.0]

    # Permanent error should not be retried
    perm_req = Mock(
        side_effect=HTTPError(
            "https://example.test?ServiceKey=my-secret",
            400,
            "bad request",
            {},
            BytesIO(b"<response><returnReasonCode>12</returnReasonCode></response>"),
        )
    )
    monkeypatch.setattr(hira_pharmacy.urllib.request, "urlopen", perm_req)
    with pytest.raises(HiraAPIError) as caught:
        fetch_hira_pharmacies_by_name("my-secret", "테스트약국")
    assert perm_req.call_count == 1
    assert caught.value.permanent is True
    assert "my-secret" not in str(caught.value)


def test_fetch_hira_pharmacies_by_name_retries_urlerror_and_hides_secret(monkeypatch):
    req = Mock(side_effect=URLError("connection reset for ServiceKey=top-secret"))
    monkeypatch.setattr(hira_pharmacy.urllib.request, "urlopen", req)
    monkeypatch.setattr(hira_pharmacy.time, "sleep", Mock())

    with pytest.raises(HiraAPIError) as caught:
        fetch_hira_pharmacies_by_name("top-secret", "테스트약국", max_retries=3)

    assert req.call_count == 3
    assert "top-secret" not in str(caught.value)


def test_fetch_all_hira_pharmacies_by_sido_fetches_each_province_without_duplicates(monkeypatch):
    urls = []

    def fake_urlopen(req, timeout=None):
        urls.append(req.full_url)
        idx = len(urls)
        xml = (
            f"<response><header><resultCode>00</resultCode></header><body>"
            f"<totalCount>1</totalCount><items><item>"
            f"<ykiho>YK_{idx}</ykiho><yadmNm>약국{idx}</yadmNm>"
            f"</item></items></body></response>"
        ).encode("utf-8")
        return BytesIO(xml)

    monkeypatch.setattr(hira_pharmacy.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(hira_pharmacy.time, "sleep", Mock())

    items = fetch_all_hira_pharmacies("secret-key", delay=0.0, by_sido=True)

    expected_calls = (
        len(hira_pharmacy.HIRA_SIDO_CODES)
        - len(hira_pharmacy.HIRA_SPLIT_SGGU_CODES)
        + sum(len(v) for v in hira_pharmacy.HIRA_SPLIT_SGGU_CODES.values())
    )
    assert len(urls) == expected_calls
    assert all("numOfRows=2500" in u and "sidoCd=" in u for u in urls)
    assert sum("sgguCd=" in u for u in urls) == sum(
        len(v) for v in hira_pharmacy.HIRA_SPLIT_SGGU_CODES.values()
    )
    assert len(items) == expected_calls
