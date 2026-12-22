import { afterEach, expect, mock, test } from 'bun:test';
import { NextRequest } from 'next/server';

const writes = [];
const pharmacy = {
  id: 'test-id',
  name: 'Test Pharmacy',
  ykiho: 'test-ykiho',
  pharmacist_count: 1,
  herbal_pharmacist_count: 0,
  hira_staff_fetched_at: null,
  hira_staff_total_count: null,
};

mock.module('@/lib/r2Data', () => ({
  getPharmacyById: async (id) => (id === pharmacy.id ? pharmacy : null),
  getCachedStaffRowsFromR2: async () => ({ rows: [], fetchedAt: null }),
  getStaffHistoryFromR2: async () => [],
  getStaffOverride: async () => null,
  mergeStaffHistoryEvents: (base = [], extra = []) => [...extra, ...base],
  putStaffOverride: async (id, payload) => {
    writes.push({ id, payload });
  },
}));

const { POST, maxDuration } = await import('../src/app/api/pharmacy/[id]/staff/route');
const originalFetch = globalThis.fetch;
const originalKey = process.env.DRUG_API_KEY;
const originalRetryDelay = process.env.HIRA_STAFF_RETRY_DELAY_MS;

afterEach(() => {
  globalThis.fetch = originalFetch;
  if (originalKey === undefined) delete process.env.DRUG_API_KEY; else process.env.DRUG_API_KEY = originalKey;
  if (originalRetryDelay === undefined) delete process.env.HIRA_STAFF_RETRY_DELAY_MS; else process.env.HIRA_STAFF_RETRY_DELAY_MS = originalRetryDelay;
  writes.length = 0;
});

async function requestWith(xml, status = 200) {
  process.env.DRUG_API_KEY = 'test-private-key';
  let calledUrl = '';
  globalThis.fetch = async (url) => { calledUrl = String(url); return new Response(xml, { status }); };
  const response = await POST(new NextRequest('https://example.com/api/pharmacy/test-id/staff', { method: 'POST' }), { params: { id: 'test-id' } });
  return { response, calledUrl, payload: await response.json() };
}

test('refresh uses the supported HIRA service and saves a valid zero result', async () => {
  const { response, calledUrl, payload } = await requestWith('<response><header><resultCode>00</resultCode></header><body><items></items><totalCount>0</totalCount></body></response>');
  expect(calledUrl).toContain('/MadmDtlInfoService2.8/getEtcHstInfo2.8?');
  expect(response.status).toBe(200);
  expect(writes.length).toBe(1);
  // Prior baseline pharmacist_count=1 changed to 0 -> recorded in history_events
  expect(writes[0].payload.history_events.length).toBe(1);
  expect(writes[0].payload.history_events[0].prev_pharmacist_count).toBe(1);
  expect(writes[0].payload.history_events[0].new_pharmacist_count).toBe(0);
  expect(payload.history.length).toBe(1);
});

test('upstream rejection never returns the raw response or writes zero staffing', async () => {
  const { response, payload } = await requestWith('serviceKey=test-private-key', 400);
  expect(response.status).toBe(502);
  expect(JSON.stringify(payload)).not.toContain('test-private-key');
  expect(writes.length).toBe(0);
});

test('HTTP 200 gateway error does not erase existing staff', async () => {
  const { response } = await requestWith('<OpenAPI_ServiceResponse><cmmMsgHeader><returnReasonCode>12</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>');
  expect(response.status).toBe(502);
  expect(writes.length).toBe(0);
});

test('network failure returns a controlled response and preserves data', async () => {
  process.env.DRUG_API_KEY = 'test-private-key';
  globalThis.fetch = async () => { throw new TypeError('network failed'); };
  const response = await POST(new NextRequest('https://example.com'), { params: { id: 'test-id' } });
  expect(response.status).toBe(502);
  expect(writes.length).toBe(0);
});

test('exports maxDuration=60 for slow HIRA responses', () => {
  expect(maxDuration).toBe(60);
});

test('resultCode 99 retries once and recovers on second attempt', async () => {
  process.env.DRUG_API_KEY = 'test-private-key';
  process.env.HIRA_STAFF_RETRY_DELAY_MS = '0';
  let calls = 0;
  globalThis.fetch = async () => {
    calls += 1;
    if (calls === 1) {
      return new Response(
        '<response><header><resultCode>99</resultCode><resultMsg>ResourceLimitException: dsOpenapi</resultMsg></header></response>',
        { status: 200 }
      );
    }
    return new Response(
      '<response><header><resultCode>00</resultCode></header><body><items></items><totalCount>0</totalCount></body></response>',
      { status: 200 }
    );
  };
  const response = await POST(new NextRequest('https://example.com/api/pharmacy/test-id/staff', { method: 'POST' }), { params: { id: 'test-id' } });
  expect(calls).toBe(2);
  expect(response.status).toBe(200);
  expect(writes.length).toBe(1);
});

test('persistent resultCode 99 returns 503 with Korean delay guidance', async () => {
  process.env.DRUG_API_KEY = 'test-private-key';
  process.env.HIRA_STAFF_RETRY_DELAY_MS = '0';
  let calls = 0;
  globalThis.fetch = async () => {
    calls += 1;
    return new Response(
      '<response><header><resultCode>99</resultCode><resultMsg>ResourceLimitException: dsOpenapi</resultMsg></header></response>',
      { status: 200 }
    );
  };
  const response = await POST(new NextRequest('https://example.com/api/pharmacy/test-id/staff', { method: 'POST' }), { params: { id: 'test-id' } });
  const payload = await response.json();
  expect(calls).toBe(2);
  expect(response.status).toBe(503);
  expect(payload.error).toBe('심평원 서버 응답이 지연되고 있습니다. 잠시 후 다시 시도해 주세요.');
  expect(writes.length).toBe(0);
});

test('persistent timeout returns 504 with Korean delay guidance', async () => {
  process.env.DRUG_API_KEY = 'test-private-key';
  process.env.HIRA_STAFF_RETRY_DELAY_MS = '0';
  let calls = 0;
  globalThis.fetch = async () => {
    calls += 1;
    const err = new Error('The operation timed out');
    err.name = 'TimeoutError';
    throw err;
  };
  const response = await POST(new NextRequest('https://example.com/api/pharmacy/test-id/staff', { method: 'POST' }), { params: { id: 'test-id' } });
  const payload = await response.json();
  expect(calls).toBe(2);
  expect(response.status).toBe(504);
  expect(payload.error).toBe('심평원 서버 응답이 지연되고 있습니다. 잠시 후 다시 시도해 주세요.');
  expect(writes.length).toBe(0);
});
