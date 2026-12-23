import { NextRequest, NextResponse } from "next/server";
import {
  getCachedStaffRowsFromR2,
  getPharmacyById,
  getStaffHistoryFromR2,
  getStaffOverride,
  mergeStaffHistoryEvents,
  putStaffOverride,
} from "@/lib/r2Data";
import type { StaffHistoryEvent } from "@/lib/types";

export const maxDuration = 60;

const HIRA_STAFF_URL =
  "https://apis.data.go.kr/B551182/MadmDtlInfoService2.8/getEtcHstInfo2.8";
const STAFF_REFRESH_INTERVAL_MS = 24 * 60 * 60 * 1000;
const HIRA_TOTAL_BUDGET_MS = 54_000;
const HIRA_FIRST_ATTEMPT_TIMEOUT_MS = 25_000;
const HIRA_RETRY_MIN_TIMEOUT_MS = 10_000;
const HIRA_RETRY_MAX_TIMEOUT_MS = 26_000;
const HIRA_CONGESTION_RETRY_DELAY_MS = 3_000;
const HIRA_TIMEOUT_RETRY_DELAY_MS = 1_500;
const HIRA_DELAYED_MESSAGE =
  "심평원 서버 응답이 지연되고 있습니다. 잠시 후 다시 시도해 주세요.";
const PERMANENT_HIRA_CODES = new Set(["12", "20", "21", "22", "30", "31", "32"]);
const CONGESTION_HIRA_CODES = new Set(["05", "99"]);
const CONGESTION_KEYWORDS = [
  "resourcelimitexception",
  "dsopenapi",
  "gateway timeout",
  "service unavailable",
  "too many",
];

type HiraStaffRow = {
  ykiho: string;
  pharmacy_name: string;
  staff_type_code: string;
  staff_type_name: string;
  staff_count: number;
  raw: Record<string, string>;
};

function decodeXml(value: string) {
  return value
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&amp;/g, "&")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'");
}

function getTag(xml: string, tag: string) {
  const match = xml.match(new RegExp(`<${tag}>([\\s\\S]*?)</${tag}>`));
  return match ? decodeXml(match[1].trim()) : "";
}

function parseHiraStaffXml(xml: string) {
  const resultCode = getTag(xml, "resultCode") || getTag(xml, "returnReasonCode");
  const resultMsg =
    getTag(xml, "resultMsg") ||
    getTag(xml, "errMsg") ||
    getTag(xml, "returnAuthMsg");
  const totalCount = Number.parseInt(getTag(xml, "totalCount") || "0", 10) || 0;
  const itemMatches = [...xml.matchAll(/<item>([\s\S]*?)<\/item>/g)];

  const rows: HiraStaffRow[] = itemMatches.map((match) => {
    const item = match[1];
    const raw = {
      dtlGnlNopCdNm: getTag(item, "dtlGnlNopCdNm"),
      gnlNopCnt: getTag(item, "gnlNopCnt"),
      gnlNopDtlCd: getTag(item, "gnlNopDtlCd"),
      yadmNm: getTag(item, "yadmNm"),
      ykiho: getTag(item, "ykiho"),
    };

    return {
      ykiho: raw.ykiho,
      pharmacy_name: raw.yadmNm,
      staff_type_code: raw.gnlNopDtlCd,
      staff_type_name: raw.dtlGnlNopCdNm,
      staff_count: Number.parseInt(raw.gnlNopCnt || "0", 10) || 0,
      raw,
    };
  });

  return { resultCode, resultMsg, totalCount, rows };
}

function isCongestionText(text: string) {
  const lowered = text.toLowerCase();
  return CONGESTION_KEYWORDS.some((keyword) => lowered.includes(keyword));
}

function isTimeoutError(error: Error) {
  return error.name === "TimeoutError" || error.name === "AbortError";
}

function getRetryDelayMs(defaultMs: number) {
  const raw = process.env.HIRA_STAFF_RETRY_DELAY_MS;
  if (!raw) return defaultMs;
  const parsed = Number.parseInt(raw, 10);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : defaultMs;
}

function sleep(ms: number) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

type HiraFetchOutcome =
  | { ok: true; parsed: ReturnType<typeof parseHiraStaffXml> }
  | {
      ok: false;
      status: 502 | 503 | 504;
      error: string;
      upstreamStatus?: number;
      resultCode?: string;
    };

async function fetchHiraStaffWithRetry(url: URL): Promise<HiraFetchOutcome> {
  const startedAt = Date.now();
  const maxAttempts = 2;

  for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
    const elapsedMs = Date.now() - startedAt;
    const remainingMs = HIRA_TOTAL_BUDGET_MS - elapsedMs;
    const timeoutMs =
      attempt === 0
        ? Math.min(HIRA_FIRST_ATTEMPT_TIMEOUT_MS, remainingMs)
        : Math.min(HIRA_RETRY_MAX_TIMEOUT_MS, remainingMs);

    if (timeoutMs <= 0) {
      return { ok: false, status: 504, error: HIRA_DELAYED_MESSAGE };
    }

    let hiraResponse: Response;
    let xml: string;
    try {
      hiraResponse = await fetch(url, {
        cache: "no-store",
        signal: AbortSignal.timeout(timeoutMs),
      });
      xml = await hiraResponse.text();
    } catch (error) {
      if (!(error instanceof Error)) throw error;
      if (isTimeoutError(error)) {
        const retryDelayMs = getRetryDelayMs(HIRA_TIMEOUT_RETRY_DELAY_MS);
        const canRetry =
          attempt + 1 < maxAttempts &&
          HIRA_TOTAL_BUDGET_MS - (Date.now() - startedAt) - retryDelayMs >=
            HIRA_RETRY_MIN_TIMEOUT_MS;
        if (canRetry) {
          if (retryDelayMs > 0) await sleep(retryDelayMs);
          continue;
        }
        return { ok: false, status: 504, error: HIRA_DELAYED_MESSAGE };
      }
      return {
        ok: false,
        status: 502,
        error: "HIRA 인력정보 서버에 연결하지 못했습니다. 잠시 후 다시 시도해 주세요.",
      };
    }

    if (!hiraResponse.ok) {
      const parsedErr = xml.trim().startsWith("<") ? parseHiraStaffXml(xml) : null;
      const errCode = parsedErr?.resultCode || "";
      const isPermanent = PERMANENT_HIRA_CODES.has(errCode);
      const isTimeoutStatus = hiraResponse.status === 504 || hiraResponse.status === 408;
      const isCongestionStatus =
        !isPermanent &&
        (hiraResponse.status === 502 ||
          hiraResponse.status === 503 ||
          hiraResponse.status === 429 ||
          CONGESTION_HIRA_CODES.has(errCode) ||
          isCongestionText(parsedErr?.resultMsg || xml));

      if (!isPermanent && (isTimeoutStatus || isCongestionStatus)) {
        const retryDelayMs = getRetryDelayMs(
          isTimeoutStatus ? HIRA_TIMEOUT_RETRY_DELAY_MS : HIRA_CONGESTION_RETRY_DELAY_MS
        );
        const canRetry =
          attempt + 1 < maxAttempts &&
          HIRA_TOTAL_BUDGET_MS - (Date.now() - startedAt) - retryDelayMs >=
            HIRA_RETRY_MIN_TIMEOUT_MS;
        if (canRetry) {
          if (retryDelayMs > 0) await sleep(retryDelayMs);
          continue;
        }
        return {
          ok: false,
          status: isTimeoutStatus ? 504 : 503,
          error: HIRA_DELAYED_MESSAGE,
          upstreamStatus: hiraResponse.status,
          ...(errCode ? { resultCode: errCode } : {}),
        };
      }

      return {
        ok: false,
        status: 502,
        error: "HIRA 인력정보 조회에 실패했습니다. 기존 정보는 유지됩니다.",
        upstreamStatus: hiraResponse.status,
      };
    }

    const parsed = parseHiraStaffXml(xml);
    if (parsed.resultCode === "00") {
      return { ok: true, parsed };
    }

    const isPermanent = PERMANENT_HIRA_CODES.has(parsed.resultCode);
    const isCongestion =
      !isPermanent &&
      (CONGESTION_HIRA_CODES.has(parsed.resultCode) ||
        isCongestionText(parsed.resultMsg));

    if (isCongestion) {
      const retryDelayMs = getRetryDelayMs(HIRA_CONGESTION_RETRY_DELAY_MS);
      const canRetry =
        attempt + 1 < maxAttempts &&
        HIRA_TOTAL_BUDGET_MS - (Date.now() - startedAt) - retryDelayMs >=
          HIRA_RETRY_MIN_TIMEOUT_MS;
      if (canRetry) {
        if (retryDelayMs > 0) await sleep(retryDelayMs);
        continue;
      }
      return {
        ok: false,
        status: 503,
        error: HIRA_DELAYED_MESSAGE,
        resultCode: parsed.resultCode,
      };
    }

    return {
      ok: false,
      status: 502,
      error: "HIRA 인력정보 응답을 확인할 수 없습니다. 기존 정보는 유지됩니다.",
      resultCode: parsed.resultCode,
    };
  }

  return { ok: false, status: 504, error: HIRA_DELAYED_MESSAGE };
}

function withServiceKey(apiKey: string) {
  const serviceKey = apiKey.includes("%") ? apiKey : encodeURIComponent(apiKey);
  return `${HIRA_STAFF_URL}?serviceKey=${serviceKey}`;
}

function sumStaff(rows: HiraStaffRow[], code: string, name: string) {
  return rows
    .filter((row) => row.staff_type_code === code || row.staff_type_name === name)
    .reduce((sum, row) => sum + row.staff_count, 0);
}

function getRefreshState(fetchedAt: string | null | undefined) {
  if (!fetchedAt) {
    return {
      canRefresh: true,
      canRefreshAt: null as string | null,
      ageMs: null as number | null,
    };
  }

  const lastFetchedAt = new Date(fetchedAt).getTime();
  if (Number.isNaN(lastFetchedAt)) {
    return {
      canRefresh: true,
      canRefreshAt: null as string | null,
      ageMs: null as number | null,
    };
  }

  const canRefreshAt = new Date(lastFetchedAt + STAFF_REFRESH_INTERVAL_MS);
  const ageMs = Date.now() - lastFetchedAt;
  return {
    canRefresh: ageMs >= STAFF_REFRESH_INTERVAL_MS,
    canRefreshAt: canRefreshAt.toISOString(),
    ageMs,
  };
}

function publicRows(rows: HiraStaffRow[]) {
  return rows.map(({ raw: _raw, ...row }) => row);
}

interface PharmacyStaffMeta {
  id: string;
  name: string;
  ykiho: string | null;
  pharmacist_count: number;
  herbal_pharmacist_count: number;
  hira_staff_fetched_at: string | null;
  hira_staff_total_count: number | null;
}

async function fetchPharmacy(id: string) {
  try {
    const pharmacy = await getPharmacyById(id);
    return {
      pharmacy: pharmacy
        ? {
            id: pharmacy.id,
            name: pharmacy.name,
            ykiho: pharmacy.ykiho,
            pharmacist_count: Number(pharmacy.pharmacist_count ?? 0),
            herbal_pharmacist_count: Number(pharmacy.herbal_pharmacist_count ?? 0),
            hira_staff_fetched_at: pharmacy.hira_staff_fetched_at,
            hira_staff_total_count: pharmacy.hira_staff_total_count,
          }
        : null,
      error: null as Error | null,
    };
  } catch (err) {
    return { pharmacy: null, error: err instanceof Error ? err : new Error(String(err)) };
  }
}

async function fetchCachedRows(pharmacyId: string, ykiho: string) {
  const [r2Cached, override, r2History] = await Promise.all([
    getCachedStaffRowsFromR2(ykiho),
    getStaffOverride(pharmacyId),
    getStaffHistoryFromR2(ykiho).catch(() => [] as StaffHistoryEvent[]),
  ]);

  const overrideHistory = override?.history_events || [];
  const history = mergeStaffHistoryEvents(r2History, overrideHistory);

  if (
    override &&
    override.fetched_at &&
    (!r2Cached.fetchedAt || override.fetched_at >= r2Cached.fetchedAt)
  ) {
    const rows: HiraStaffRow[] = (override.rows || []).map((row) => ({
      ...row,
      raw: {},
    }));
    return {
      rows,
      fetchedAt: override.fetched_at,
      totalCount: Number(override.total_count ?? rows.length),
      history,
      overrideHistory,
    };
  }

  const rows: HiraStaffRow[] = r2Cached.rows.map((row) => ({
    ...row,
    raw: {},
  }));
  return {
    rows,
    fetchedAt: r2Cached.fetchedAt,
    totalCount: rows.length,
    history,
    overrideHistory,
  };
}

function lookupPayload(args: {
  pharmacyId: string;
  ykiho: string;
  fetchedAt: string | null;
  totalCount: number;
  rows: HiraStaffRow[];
  refreshed: boolean;
  history?: StaffHistoryEvent[];
  message?: string;
}) {
  const pharmacistCount = sumStaff(args.rows, "071", "약사");
  const herbalPharmacistCount = sumStaff(args.rows, "072", "한약사");
  const refresh = getRefreshState(args.fetchedAt);

  return {
    pharmacy_id: args.pharmacyId,
    ykiho: args.ykiho,
    fetched_at: args.fetchedAt,
    total_count: args.totalCount,
    pharmacist_count: pharmacistCount,
    herbal_pharmacist_count: herbalPharmacistCount,
    can_refresh: refresh.canRefresh,
    can_refresh_at: refresh.canRefreshAt,
    refreshed: args.refreshed,
    message: args.message,
    rows: publicRows(args.rows),
    history: args.history || [],
  };
}

export async function GET(
  _request: NextRequest,
  { params }: { params: { id: string } }
) {
  const { pharmacy, error: pharmacyError } = await fetchPharmacy(params.id);

  if (pharmacyError) {
    return NextResponse.json({ error: pharmacyError.message }, { status: 500 });
  }
  if (!pharmacy) {
    return NextResponse.json({ error: "Pharmacy not found" }, { status: 404 });
  }

  if (!pharmacy.ykiho) {
    return NextResponse.json(
      { error: "This pharmacy has no HIRA ykiho" },
      { status: 400 }
    );
  }

  try {
    const cached = await fetchCachedRows(pharmacy.id, pharmacy.ykiho);
    const hasNewerOverride = Boolean(
      cached.fetchedAt &&
        (!pharmacy.hira_staff_fetched_at || cached.fetchedAt > pharmacy.hira_staff_fetched_at)
    );
    const fetchedAt = hasNewerOverride
      ? cached.fetchedAt
      : pharmacy.hira_staff_fetched_at || cached.fetchedAt;
    // Guard against stale raw rows when pharmacy summary was refreshed to 0 more recently
    const rawIsStaleZero =
      !hasNewerOverride &&
      Boolean(pharmacy.hira_staff_fetched_at) &&
      pharmacy.hira_staff_total_count === 0 &&
      pharmacy.pharmacist_count === 0 &&
      pharmacy.herbal_pharmacist_count === 0;
    const effectiveRows = rawIsStaleZero ? [] : cached.rows;
    return NextResponse.json(
      lookupPayload({
        pharmacyId: pharmacy.id,
        ykiho: pharmacy.ykiho,
        fetchedAt,
        totalCount: rawIsStaleZero
          ? 0
          : hasNewerOverride
            ? cached.totalCount
            : pharmacy.hira_staff_total_count ?? effectiveRows.length,
        rows: effectiveRows,
        history: cached.history,
        refreshed: false,
      })
    );
  } catch (err) {
    return NextResponse.json(
      { error: err instanceof Error ? err.message : "Cached staff lookup failed" },
      { status: 500 }
    );
  }
}

export async function POST(
  _request: NextRequest,
  { params }: { params: { id: string } }
) {
  const apiKey = process.env.DRUG_API_KEY;
  if (!apiKey) {
    return NextResponse.json(
      { error: "DRUG_API_KEY is not configured" },
      { status: 500 }
    );
  }

  const { pharmacy, error: pharmacyError } = await fetchPharmacy(params.id);

  if (pharmacyError) {
    return NextResponse.json({ error: pharmacyError.message }, { status: 500 });
  }
  if (!pharmacy) {
    return NextResponse.json({ error: "Pharmacy not found" }, { status: 404 });
  }

  if (!pharmacy.ykiho) {
    return NextResponse.json(
      { error: "This pharmacy has no HIRA ykiho" },
      { status: 400 }
    );
  }

  const cachedForCooldown = await fetchCachedRows(pharmacy.id, pharmacy.ykiho);
  const currentFetchedAt =
    cachedForCooldown.fetchedAt &&
    (!pharmacy.hira_staff_fetched_at || cachedForCooldown.fetchedAt > pharmacy.hira_staff_fetched_at)
      ? cachedForCooldown.fetchedAt
      : pharmacy.hira_staff_fetched_at || cachedForCooldown.fetchedAt || null;
  const refresh = getRefreshState(currentFetchedAt);
  if (!refresh.canRefresh) {
    return NextResponse.json(
      lookupPayload({
        pharmacyId: pharmacy.id,
        ykiho: pharmacy.ykiho,
        fetchedAt: currentFetchedAt,
        totalCount: cachedForCooldown.totalCount || pharmacy.hira_staff_total_count || cachedForCooldown.rows.length,
        rows: cachedForCooldown.rows,
        history: cachedForCooldown.history,
        refreshed: false,
        message: "최근 인력 조회 후 24시간이 지나야 다시 갱신할 수 있습니다.",
      })
    );
  }

  const url = new URL(withServiceKey(apiKey));
  url.searchParams.set("pageNo", "1");
  url.searchParams.set("numOfRows", "100");
  url.searchParams.set("ykiho", pharmacy.ykiho);

  const outcome = await fetchHiraStaffWithRetry(url);
  if (!outcome.ok) {
    const body: Record<string, string | number> = { error: outcome.error };
    if (outcome.upstreamStatus !== undefined) {
      body.status = outcome.upstreamStatus;
    }
    if (outcome.resultCode) {
      body.resultCode = outcome.resultCode;
    }
    return NextResponse.json(body, { status: outcome.status });
  }
  const { parsed } = outcome;

  const fetchedAt = new Date().toISOString();
  const rows = parsed.rows.filter((row) => row.ykiho);
  const pharmacistCount = sumStaff(rows, "071", "약사");
  const herbalPharmacistCount = sumStaff(rows, "072", "한약사");

  const prevPharmacistCount = cachedForCooldown.rows.length
    ? sumStaff(cachedForCooldown.rows, "071", "약사")
    : pharmacy.pharmacist_count;
  const prevHerbalCount = cachedForCooldown.rows.length
    ? sumStaff(cachedForCooldown.rows, "072", "한약사")
    : pharmacy.herbal_pharmacist_count;
  const hadBaseline =
    Boolean(currentFetchedAt) || prevPharmacistCount > 0 || prevHerbalCount > 0;

  let nextOverrideHistory = [...cachedForCooldown.overrideHistory];
  if (
    hadBaseline &&
    (prevPharmacistCount !== pharmacistCount || prevHerbalCount !== herbalPharmacistCount)
  ) {
    nextOverrideHistory = [
      {
        observed_at: fetchedAt,
        prev_pharmacist_count: prevPharmacistCount,
        new_pharmacist_count: pharmacistCount,
        prev_herbal_pharmacist_count: prevHerbalCount,
        new_herbal_pharmacist_count: herbalPharmacistCount,
        source: "on_demand",
      },
      ...nextOverrideHistory,
    ].slice(0, 20);
  }
  const mergedHistory = mergeStaffHistoryEvents(cachedForCooldown.history, nextOverrideHistory);

  try {
    await putStaffOverride(pharmacy.id, {
      pharmacy_id: pharmacy.id,
      ykiho: pharmacy.ykiho,
      fetched_at: fetchedAt,
      total_count: parsed.totalCount,
      pharmacist_count: pharmacistCount,
      herbal_pharmacist_count: herbalPharmacistCount,
      rows: publicRows(rows).map((row) => ({
        ...row,
        pharmacy_name: row.pharmacy_name || pharmacy.name,
      })),
      history_events: nextOverrideHistory,
    });
  } catch (err) {
    return NextResponse.json(
      { error: err instanceof Error ? err.message : "R2 cache update failed" },
      { status: 500 }
    );
  }

  return NextResponse.json({
    ...lookupPayload({
      pharmacyId: pharmacy.id,
      ykiho: pharmacy.ykiho,
      fetchedAt,
      totalCount: parsed.totalCount,
      rows,
      history: mergedHistory,
      refreshed: true,
    }),
  });
}
