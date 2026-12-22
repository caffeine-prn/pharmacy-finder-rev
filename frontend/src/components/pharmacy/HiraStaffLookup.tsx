"use client";

import { useEffect, useState } from "react";
import {
  ArrowClockwise,
  CheckCircle,
  ClockClockwise,
  WarningCircle,
} from "@phosphor-icons/react";
import { formatKstDateTime } from "@/lib/datetime";
import { trackAnalyticsEvent } from "@/lib/analytics";
import type { Pharmacy, StaffHistoryEvent } from "@/lib/types";

interface HiraStaffLookupProps {
  pharmacy: Pharmacy;
}

type LookupRow = {
  ykiho: string;
  pharmacy_name: string;
  staff_type_code: string;
  staff_type_name: string;
  staff_count: number;
};

type LookupResult = {
  fetched_at: string | null;
  total_count: number;
  pharmacist_count: number;
  herbal_pharmacist_count: number;
  can_refresh: boolean;
  can_refresh_at: string | null;
  refreshed: boolean;
  message?: string;
  rows: LookupRow[];
  history?: StaffHistoryEvent[];
};

function formatHistoryDate(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso.slice(0, 10);
  return new Intl.DateTimeFormat("ko-KR", {
    timeZone: "Asia/Seoul",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(date);
}

function formatDeltaBadge(label: string, prev: number, next: number, isHerbal: boolean) {
  const diff = next - prev;
  const sign = diff > 0 ? `+${diff}` : `${diff}`;
  const tone = isHerbal
    ? diff > 0
      ? "bg-rose-50 text-rose-700 border-rose-200"
      : "bg-zinc-100 text-zinc-600 border-zinc-200"
    : diff > 0
      ? "bg-emerald-50 text-emerald-700 border-emerald-200"
      : "bg-amber-50 text-amber-700 border-amber-200";
  return (
    <span
      key={`${label}-${prev}-${next}`}
      className={`inline-flex items-center gap-1 rounded-md border px-2 py-0.5 font-mono text-[11px] font-medium ${tone}`}
    >
      <span className="font-sans">{label}</span>
      <span>
        {prev}→{next}
      </span>
      <span className="opacity-80">({sign})</span>
    </span>
  );
}

export function HiraStaffLookup({ pharmacy }: HiraStaffLookupProps) {
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<LookupResult | null>(() =>
    pharmacy.hira_staff_fetched_at
      ? {
          fetched_at: pharmacy.hira_staff_fetched_at,
          total_count: pharmacy.hira_staff_total_count || 0,
          pharmacist_count: pharmacy.pharmacist_count || 0,
          herbal_pharmacist_count: pharmacy.herbal_pharmacist_count || 0,
          can_refresh: true,
          can_refresh_at: null,
          refreshed: false,
          rows: [],
        }
      : null
  );
  const [error, setError] = useState<string | null>(null);
  const [historyLoaded, setHistoryLoaded] = useState(false);
  const [showAllHistory, setShowAllHistory] = useState(false);

  useEffect(() => {
    let ignore = false;
    if (!pharmacy.has_ykiho || !pharmacy.ykiho) return;

    async function loadCachedStaff() {
      try {
        const response = await fetch(`/api/pharmacy/${pharmacy.id}/staff`, {
          method: "GET",
          cache: "no-store",
        });
        const payload = await response.json();
        if (!response.ok) return;
        if (!ignore) {
          setResult(payload);
          setHistoryLoaded(true);
        }
      } catch {
        // Cached lookup is informational; leave the panel usable even if it fails.
      }
    }

    loadCachedStaff();
    return () => {
      ignore = true;
    };
  }, [pharmacy.has_ykiho, pharmacy.id, pharmacy.ykiho]);

  if (
    !pharmacy.has_ykiho &&
    !pharmacy.pharmacist_count &&
    !pharmacy.herbal_pharmacist_count
  ) {
    return null;
  }

  async function refreshStaff() {
    trackAnalyticsEvent({
      eventName: "hira_staff_lookup_click",
      pharmacyId: pharmacy.id,
      metadata: {
        name: pharmacy.name,
        canRefresh,
        hasYkiho: pharmacy.has_ykiho,
      },
    });
    setLoading(true);
    setError(null);

    try {
      const response = await fetch(`/api/pharmacy/${pharmacy.id}/staff`, {
        method: "POST",
      });
      const payload = await response.json().catch(() => null);

      if (!response.ok) {
        const fallbackMessage =
          response.status === 503 || response.status === 504
            ? "심평원 서버 응답이 지연되고 있습니다. 잠시 후 다시 시도해 주세요."
            : "인력 조회에 실패했습니다.";
        throw new Error(payload?.error || fallbackMessage);
      }

      setResult(payload);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "인력 조회에 실패했습니다.");
    } finally {
      setLoading(false);
    }
  }

  const canRefresh = result?.can_refresh ?? true;
  const pharmacistCount = result?.pharmacist_count ?? pharmacy.pharmacist_count ?? 0;
  const herbalPharmacistCount =
    result?.herbal_pharmacist_count ?? pharmacy.herbal_pharmacist_count ?? 0;
  const fetchedAt = result?.fetched_at || pharmacy.hira_staff_fetched_at;
  const basis = fetchedAt
    ? `기준: HIRA API 조회, ${formatKstDateTime(fetchedAt)}`
    : "기준: CSV/기본 데이터";

  return (
    <div className="bg-white rounded-xl border border-zinc-200 p-4 sm:p-5 space-y-4">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <h3 className="text-sm font-semibold text-zinc-900">인력 구성</h3>
          <p className="text-xs text-zinc-500 mt-1">
            {basis}
          </p>
          {!pharmacy.ykiho && (
            <p className="mt-2 text-xs text-zinc-400">
              요양기관번호가 없어 HIRA API 직접 조회는 사용할 수 없습니다.
            </p>
          )}
        </div>
        {pharmacy.has_ykiho && pharmacy.ykiho && (
          <button
            type="button"
            onClick={refreshStaff}
            disabled={loading || !canRefresh}
            className="inline-flex shrink-0 items-center gap-1.5 rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs font-semibold text-emerald-700 transition hover:bg-emerald-100 disabled:cursor-not-allowed disabled:opacity-60"
          >
            <ArrowClockwise size={14} className={loading ? "animate-spin" : ""} />
            {loading ? "조회 중" : canRefresh ? "HIRA 확인" : "24시간 후"}
          </button>
        )}
      </div>

      <div className="space-y-3">
        {result && (
          <div className="flex items-start gap-2 text-xs text-emerald-700">
            {result.can_refresh ? (
              <CheckCircle size={15} weight="fill" className="mt-0.5 flex-shrink-0" />
            ) : (
              <ClockClockwise size={15} weight="fill" className="mt-0.5 flex-shrink-0" />
            )}
            <span>
              {result.message ||
                (result.fetched_at
                  ? `${formatKstDateTime(result.fetched_at)} 기준 데이터`
                  : "저장된 인력 조회 내역이 없습니다.")}
            </span>
          </div>
        )}
        {result && !result.can_refresh && result.can_refresh_at && (
          <p className="rounded-lg bg-zinc-50 px-3 py-2 text-xs text-zinc-500">
            다음 갱신 가능: {formatKstDateTime(result.can_refresh_at)}
          </p>
        )}
        <div className="grid grid-cols-2 gap-3">
          <div className="rounded-lg bg-zinc-50 px-3 py-2">
            <p className="text-xs text-zinc-500">약사</p>
            <p className="font-mono text-xl font-bold text-zinc-900">
              {pharmacistCount}
            </p>
          </div>
          <div className="rounded-lg bg-zinc-50 px-3 py-2">
            <p className="text-xs text-zinc-500">한약사</p>
            <p className="font-mono text-xl font-bold text-rose-600">
              {herbalPharmacistCount}
            </p>
          </div>
        </div>
        {result?.rows.length ? (
          <div>
            <p className="mb-1.5 text-xs font-medium text-zinc-500">HIRA 원천 반환 항목</p>
            <div className="divide-y divide-zinc-100 overflow-hidden rounded-lg border border-zinc-100">
              {result.rows.map((row) => (
                <div
                  key={`${row.staff_type_code}-${row.staff_type_name}`}
                  className="flex items-center justify-between px-3 py-2 text-sm"
                >
                  <span className="text-zinc-700">
                    {row.staff_type_name || row.staff_type_code}
                  </span>
                  <span className="font-mono font-semibold text-zinc-900">
                    {row.staff_count}
                  </span>
                </div>
              ))}
            </div>
          </div>
        ) : fetchedAt ? (
          <p className="rounded-lg bg-zinc-50 px-3 py-2 text-xs text-zinc-500">
            HIRA 원천 항목은 저장된 요약값으로 표시 중입니다.
          </p>
        ) : null}

        {historyLoaded && (
          <div className="pt-1 border-t border-zinc-100">
            <div className="mb-2 flex items-center justify-between">
              <p className="text-xs font-medium text-zinc-500">인력 변경 이력</p>
              {result?.history && result.history.length > 0 && (
                <span className="text-[11px] font-mono text-zinc-400">
                  {result.history.length}건
                </span>
              )}
            </div>
            {result?.history && result.history.length > 0 ? (
              <div className="space-y-2">
                <div className="divide-y divide-zinc-100 overflow-hidden rounded-lg border border-zinc-100">
                  {(showAllHistory ? result.history : result.history.slice(0, 5)).map(
                    (ev, idx) => (
                      <div
                        key={`${ev.observed_at}-${ev.new_pharmacist_count}-${ev.new_herbal_pharmacist_count}-${idx}`}
                        className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs"
                      >
                        <span className="inline-flex items-center gap-1.5 font-mono text-zinc-500">
                          <span>{formatHistoryDate(ev.observed_at)}</span>
                          {ev.source === "csv_2025_06_baseline" && (
                            <span className="rounded bg-zinc-100 px-1 py-0.5 font-sans text-[10px] text-zinc-500">
                              2025.6 대비
                            </span>
                          )}
                        </span>
                        <div className="flex flex-wrap items-center gap-1.5">
                          {ev.prev_pharmacist_count !== ev.new_pharmacist_count &&
                            formatDeltaBadge(
                              "약사",
                              ev.prev_pharmacist_count,
                              ev.new_pharmacist_count,
                              false
                            )}
                          {ev.prev_herbal_pharmacist_count !== ev.new_herbal_pharmacist_count &&
                            formatDeltaBadge(
                              "한약사",
                              ev.prev_herbal_pharmacist_count,
                              ev.new_herbal_pharmacist_count,
                              true
                            )}
                        </div>
                      </div>
                    )
                  )}
                </div>
                {result.history.length > 5 && (
                  <button
                    type="button"
                    onClick={() => setShowAllHistory((v) => !v)}
                    className="w-full rounded-lg border border-zinc-200 bg-zinc-50 py-1.5 text-xs font-medium text-zinc-600 transition hover:bg-zinc-100"
                  >
                    {showAllHistory
                      ? "접기"
                      : `이전 이력 ${result.history.length - 5}건 더보기`}
                  </button>
                )}
              </div>
            ) : (
              <p className="rounded-lg bg-zinc-50 px-3 py-2 text-xs text-zinc-400">
                기록된 인력 변동 이력이 없습니다.
              </p>
            )}
          </div>
        )}
      </div>

      {loading && (
        <div className="flex items-start gap-2 rounded-lg bg-emerald-50/70 px-3 py-2 text-xs text-emerald-800">
          <ArrowClockwise size={15} className="mt-0.5 flex-shrink-0 animate-spin" />
          <span>
            심평원 서버에서 최신 인력 정보를 불러오는 중입니다. 응답까지 최대 1분 정도 걸릴 수 있습니다.
          </span>
        </div>
      )}

      {error && (
        <div className="flex items-start gap-2 rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700">
          <WarningCircle size={15} weight="fill" className="mt-0.5 flex-shrink-0" />
          <span>{error}</span>
        </div>
      )}
    </div>
  );
}
