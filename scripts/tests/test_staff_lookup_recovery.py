"""Regression coverage for discontinued HIRA endpoints and failed batches."""
from io import BytesIO
from urllib.error import HTTPError
from unittest.mock import Mock

import pytest

import run_staff_lookup_batch as batch
from sources import hira_staff


def test_lookup_uses_supported_endpoint(monkeypatch):
    # Given a successful wire response.
    request = Mock(return_value=BytesIO(b'<response><header><resultCode>00</resultCode></header><body><totalCount>0</totalCount></body></response>'))
    monkeypatch.setattr(hira_staff.urllib.request, 'urlopen', request)
    # When a pharmacy is queried.
    hira_staff.fetch_staff_lookup('test-key', 'test-ykiho')
    # Then the supported operation receives the request.
    assert '/MadmDtlInfoService2.8/getEtcHstInfo2.8?' in request.call_args.args[0].full_url


def test_permanent_http_failure_is_not_retried(monkeypatch):
    # Given a retired API endpoint.
    request = Mock(side_effect=HTTPError('https://example.test?serviceKey=secret', 400, 'bad request', {}, BytesIO(b'<response><returnReasonCode>12</returnReasonCode></response>')))
    monkeypatch.setattr(hira_staff.urllib.request, 'urlopen', request)
    monkeypatch.setattr(hira_staff.time, 'sleep', Mock())
    # When the request fails.
    with pytest.raises(Exception):
        hira_staff.fetch_staff_lookup('test-key', 'test-ykiho')
    # Then a permanent failure consumes only one request.
    assert request.call_count == 1


def test_gateway_error_envelope_does_not_become_empty_staff():
    # Given a gateway-level service deletion error.
    xml = '<OpenAPI_ServiceResponse><cmmMsgHeader><returnReasonCode>12</returnReasonCode><returnAuthMsg>SERVICE_NOT_FOUND</returnAuthMsg></cmmMsgHeader></OpenAPI_ServiceResponse>'
    # When the response is parsed, then it must not be accepted as zero staff.
    with pytest.raises(ValueError):
        hira_staff.parse_staff_lookup_xml(xml)


def test_batch_stops_and_records_failure_when_endpoint_is_retired(monkeypatch):
    # Given two due pharmacies and a retired upstream operation.
    monkeypatch.setenv('DRUG_API_KEY', 'test-key')
    monkeypatch.setenv('STAFF_LOOKUP_FAIL_ON_ERROR', 'false')
    monkeypatch.setattr(batch, 'get_client', Mock())
    monkeypatch.setattr(batch, 'fetch_staff_lookup_due_candidates', Mock(return_value=[{'id': '1', 'ykiho': 'one'}, {'id': '2', 'ykiho': 'two'}]))
    request = Mock(side_effect=HTTPError('https://example.test', 400, 'bad request', {}, BytesIO(b'<response><returnReasonCode>12</returnReasonCode></response>')))
    monkeypatch.setattr(hira_staff.urllib.request, 'urlopen', request)
    monkeypatch.setattr(hira_staff.time, 'sleep', Mock())
    freshness, sync = Mock(), Mock()
    monkeypatch.setattr(batch, 'update_freshness', freshness)
    monkeypatch.setattr(batch, 'log_sync', sync)
    # When the batch runs.
    result = batch.main()
    # Then it stops, records failure, and exits unsuccessfully.
    assert result == 1
    assert request.call_count == 1
    assert freshness.call_count == 0
    assert sync.call_args.args[3] == 'failed'
    assert sync.call_args.kwargs['metadata']['looked_up'] == 0


def test_transient_failure_retries_and_recovers(monkeypatch):
    # Given a temporarily unavailable upstream followed by a successful response.
    request = Mock(side_effect=[HTTPError('https://example.test', 503, 'unavailable', {}, None), BytesIO(b'<response><header><resultCode>00</resultCode></header><body><totalCount>0</totalCount></body></response>')])
    monkeypatch.setattr(hira_staff.urllib.request, 'urlopen', request)
    monkeypatch.setattr(hira_staff.time, 'sleep', Mock())
    # When the request is made.
    result = hira_staff.fetch_staff_lookup('test-key', 'test-ykiho')
    # Then a transient outage can recover without being marked permanent.
    assert result == ([], 0)
    assert request.call_count == 2


def test_empty_success_batch_stays_successful(monkeypatch):
    # Given no due pharmacies.
    monkeypatch.setenv('DRUG_API_KEY', 'test-key')
    monkeypatch.setattr(batch, 'get_client', Mock())
    monkeypatch.setattr(batch, 'fetch_staff_lookup_due_candidates', Mock(return_value=[]))
    monkeypatch.setattr(batch, 'update_freshness', Mock())
    sync = Mock()
    monkeypatch.setattr(batch, 'log_sync', sync)
    # When the scheduled batch runs.
    result = batch.main()
    # Then no work remains a successful run.
    assert result == 0
    assert sync.call_args.args[3] == 'success'


def test_db_connection_termination_reconnects_without_refetch(monkeypatch):
    import httpx
    monkeypatch.setenv('DRUG_API_KEY', 'test-key')
    monkeypatch.setenv('STAFF_LOOKUP_FAIL_ON_ERROR', 'true')
    clients = [Mock(), Mock()]
    factory = Mock(side_effect=clients)
    monkeypatch.setattr(batch, 'get_client', factory)
    monkeypatch.setattr(batch, 'fetch_staff_lookup_due_candidates', Mock(return_value=[{'id': '1', 'ykiho': 'one'}]))
    fetch = Mock(return_value=([], 0))
    monkeypatch.setattr(batch, 'fetch_staff_lookup', fetch)
    save = Mock(side_effect=[httpx.RemoteProtocolError('ConnectionTerminated'), 0])
    monkeypatch.setattr(batch, 'upsert_staff_lookup_result', save)
    monkeypatch.setattr(batch.time, 'sleep', Mock())
    monkeypatch.setattr(batch, 'update_freshness', Mock())
    sync = Mock()
    monkeypatch.setattr(batch, 'log_sync', sync)
    assert batch.main() == 0
    assert fetch.call_count == 1
    assert save.call_count == 2
    assert save.call_args_list[0].kwargs['fetched_at'] == save.call_args_list[1].kwargs['fetched_at']
    assert save.call_args.args[0] is clients[1]
    assert sync.call_args.kwargs['metadata']['failed'] == 0


def test_unknown_http_400_retries_without_aborting_batch(monkeypatch):
    request = Mock(side_effect=lambda *a, **kw: (_ for _ in ()).throw(HTTPError('https://example.test?serviceKey=secret', 400, 'bad request', {}, BytesIO(b'unknown secret'))))
    monkeypatch.setattr(hira_staff.urllib.request, 'urlopen', request)
    monkeypatch.setattr(hira_staff.time, 'sleep', Mock())
    with pytest.raises(hira_staff.HiraStaffAPIError) as caught:
        hira_staff.fetch_staff_lookup('test-key', 'one')
    assert request.call_count == hira_staff.DEFAULT_STAFF_MAX_RETRIES
    assert not caught.value.permanent
    assert 'secret' not in str(caught.value)


def test_request_failure_does_not_skip_next_pharmacy(monkeypatch):
    monkeypatch.setenv('DRUG_API_KEY', 'test-key')
    monkeypatch.setenv('STAFF_LOOKUP_FAIL_ON_ERROR', 'true')
    monkeypatch.setattr(batch, 'get_client', Mock())
    monkeypatch.setattr(batch, 'fetch_staff_lookup_due_candidates', Mock(return_value=[{'id': '1', 'ykiho': 'one'}, {'id': '2', 'ykiho': 'two'}]))
    monkeypatch.setattr(batch, 'fetch_staff_lookup', Mock(side_effect=[hira_staff.HiraStaffAPIError('HTTP_400', permanent=False), ([], 0)]))
    monkeypatch.setattr(batch, 'upsert_staff_lookup_result', Mock(return_value=0))
    monkeypatch.setattr(batch.time, 'sleep', Mock())
    monkeypatch.setattr(batch, 'update_freshness', Mock())
    sync = Mock()
    monkeypatch.setattr(batch, 'log_sync', sync)
    assert batch.main() == 1
    metadata = sync.call_args.kwargs['metadata']
    assert metadata['looked_up'] == 1
    assert metadata['failed'] == 1
    assert metadata['unprocessed'] == 0
    assert metadata['aborted'] is False


def test_staff_lookup_retries_dsopenapi_504_timeout_with_backoff(monkeypatch):
    dsopenapi_xml = (
        b'<response><header><resultCode>99</resultCode>'
        b'<resultMsg>ResourceLimitException: dsOpenapi</resultMsg></header></response>'
    )
    ok_xml = b'<response><header><resultCode>00</resultCode></header><body><totalCount>0</totalCount></body></response>'
    timeouts = []

    def fake_urlopen(req, timeout=None):
        timeouts.append(timeout)
        if len(timeouts) == 1:
            return BytesIO(dsopenapi_xml)
        if len(timeouts) == 2:
            raise HTTPError(req.full_url, 504, 'Gateway Timeout', {}, BytesIO(b''))
        if len(timeouts) == 3:
            raise TimeoutError('read timed out')
        return BytesIO(ok_xml)

    sleeps = []
    monkeypatch.setattr(hira_staff.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setattr(hira_staff.time, 'sleep', sleeps.append)
    monkeypatch.setattr(hira_staff.random, 'uniform', lambda a, b: 0.0)

    rows, total_count = hira_staff.fetch_staff_lookup('test-key', 'YK-TEST')

    assert rows == []
    assert total_count == 0
    assert timeouts == [60.0, 60.0, 60.0, 60.0]
    assert sleeps == [5.0, 15.0, 30.0]


def test_batch_cooldown_and_circuit_breaker_on_consecutive_errors(monkeypatch):
    monkeypatch.setenv('DRUG_API_KEY', 'test-key')
    monkeypatch.setenv('STAFF_LOOKUP_DELAY_SECONDS', '0')
    monkeypatch.setenv('STAFF_LOOKUP_COOLDOWN_AFTER', '2')
    monkeypatch.setenv('STAFF_LOOKUP_COOLDOWN_SECONDS', '12')
    monkeypatch.setenv('STAFF_LOOKUP_CIRCUIT_BREAKER_THRESHOLD', '4')
    monkeypatch.setenv('STAFF_LOOKUP_FAIL_ON_ERROR', 'false')

    candidates = [{'id': str(i), 'ykiho': f'YK-{i}'} for i in range(6)]
    monkeypatch.setattr(batch, 'get_client', Mock())
    monkeypatch.setattr(batch, 'fetch_staff_lookup_due_candidates', Mock(return_value=candidates))
    fetch = Mock(side_effect=[
        ([], 0),  # success resets counter
        hira_staff.HiraStaffAPIError('99', permanent=False, congestion=True),
        hira_staff.HiraStaffAPIError('HTTP_504', permanent=False, congestion=True),  # triggers 1st cooldown
        hira_staff.HiraStaffAPIError('TimeoutError', permanent=False, congestion=True),
        hira_staff.HiraStaffAPIError('99', permanent=False, congestion=True),  # triggers circuit breaker
        ([], 0),  # should not be reached
    ])
    monkeypatch.setattr(batch, 'fetch_staff_lookup', fetch)
    monkeypatch.setattr(batch, 'upsert_staff_lookup_result', Mock(return_value=0))
    sleeps = []
    monkeypatch.setattr(batch.time, 'sleep', sleeps.append)
    monkeypatch.setattr(batch, 'update_freshness', Mock())
    sync = Mock()
    monkeypatch.setattr(batch, 'log_sync', sync)

    result = batch.main()

    assert result == 1
    assert fetch.call_count == 5
    assert sleeps == [12.0]
    metadata = sync.call_args.kwargs['metadata']
    assert metadata['looked_up'] == 1
    assert metadata['failed'] == 4
    assert metadata['unprocessed'] == 1
    assert metadata['aborted'] is True
    assert metadata['circuit_broken'] is True
    assert metadata['stopped_reason'] == 'circuit_breaker'
    assert metadata['cooldown_count'] == 1


def test_batch_stops_gracefully_on_time_budget(monkeypatch):
    monkeypatch.setenv('DRUG_API_KEY', 'test-key')
    monkeypatch.setenv('STAFF_LOOKUP_DELAY_SECONDS', '0')
    monkeypatch.setenv('STAFF_LOOKUP_MAX_RUNTIME_SECONDS', '10')
    monkeypatch.setenv('STAFF_LOOKUP_FAIL_ON_ERROR', 'true')

    candidates = [{'id': '1', 'ykiho': 'YK-1'}, {'id': '2', 'ykiho': 'YK-2'}]
    monkeypatch.setattr(batch, 'get_client', Mock())
    monkeypatch.setattr(batch, 'fetch_staff_lookup_due_candidates', Mock(return_value=candidates))
    monkeypatch.setattr(batch, 'fetch_staff_lookup', Mock(return_value=([], 0)))
    monkeypatch.setattr(batch, 'upsert_staff_lookup_result', Mock(return_value=0))
    # perf_counter: start=0, stage1_start=0, stage1_end=1, stage2_start=1, loop1=2, loop2=15(over budget), stage2_end=15, ...
    ticks = iter([0.0, 0.0, 1.0, 1.0, 2.0, 15.0, 15.0, 15.0, 15.0])
    monkeypatch.setattr(batch.time, 'perf_counter', lambda: next(ticks, 15.0))
    monkeypatch.setattr(batch, 'update_freshness', Mock())
    sync = Mock()
    monkeypatch.setattr(batch, 'log_sync', sync)

    result = batch.main()

    assert result == 0
    assert sync.call_args.args[3] == 'partial'
    metadata = sync.call_args.kwargs['metadata']
    assert metadata['looked_up'] == 1
    assert metadata['unprocessed'] == 1
    assert metadata['aborted'] is False
    assert metadata['stopped_reason'] == 'time_budget'
