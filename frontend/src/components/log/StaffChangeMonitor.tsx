"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { ArrowSquareOut, MagnifyingGlass } from "@phosphor-icons/react";
import { SIDO_LIST } from "@/lib/sido";

type FilterKey =
  | "herbal_all"
  | "cross_added"
  | "herbal_hired_pharmacist"
  | "general_hired_herbal"
  | "cross_removed"
  | "herbal_staff_change"
  | "all";

interface StaffChangeSummary {
  total: number;
  herbal_all: number;
  cross_added: number;
  herbal_hired_pharmacist: number;
  general_hired_herbal: number;
  cross_removed: number;
  herbal_staff_change: number;
  general_staff_change: number;
}

interface StaffChangeRow {
  pharmacy_id: string | null;
  ykiho: string;
  pharmacy_name: string;
  sido: string;
  sigungu: string;
  address: string;
  business_status: string;
  is_herbal_pharmacy: boolean;
  is_cross_employed: boolean;
  observed_at: string;
  prev_pharmacist_count: number;
  new_pharmacist_count: number;
  prev_herbal_pharmacist_count: number;
  new_herbal_pharmacist_count: number;
  source: string;
  category: string;
  sub_type: string;
}

interface StaffChangesResponse {
  generated_at: string;
  summary: StaffChangeSummary;
  data: StaffChangeRow[];
  total: number;
  page: number;
  pageSize: number;
  totalPages: number;
}

const numberFormat = new Intl.NumberFormat("ko-KR");

function formatKstDate(iso: string) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso.slice(0, 10);
  return new Intl.DateTimeFormat("ko-KR", {
    timeZone: "Asia/Seoul",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(date);
}

function sourceBadgeLabel(source: string) {
  if (source === "csv_2025_06_baseline") return "2025.6 대비";
  if (source === "on_demand") return "실시간 확인";
  if (source === "daily_sync") return "일일 동기화";
  if (source === "archive_20261209") return "HIRA 이력";
  return "HIRA 배치";
}

function categoryMeta(category: string, subType: string) {
  if (category === "cross_added") {
    if (subType === "herbal_hired_pharmacist") {
      return {
        label: "교차고용 전환 · 한약사 약국 약사 추가",
        className: "border-rose-200 bg-rose-50 text-rose-700",
      };
    }
    if (subType === "general_hired_herbal") {
      return {
        label: "교차고용 전환 · 한약사 합류",
        className: "border-fuchsia-200 bg-fuchsia-50 text-fuchsia-700",
      };
    }
    return {
      label: "교차고용 전환",
      className: "border-rose-200 bg-rose-50 text-rose-700",
    };
  }
  if (category === "cross_removed") {
    return {
      label: "교차고용 해제",
      className: "border-amber-200 bg-amber-50 text-amber-800",
    };
  }
  if (category === "herbal_staff_change") {
    return {
      label: "한약사 약국 인력 변동",
      className: "border-orange-200 bg-orange-50 text-orange-800",
    };
  }
  return {
    label: "일반 약국 인력 변동",
    className: "border-zinc-200 bg-zinc-50 text-zinc-600",
  };
}

function DeltaPill({
  label,
  prev,
  next,
  isHerbal,
}: {
  label: string;
  prev: number;
  next: number;
  isHerbal?: boolean;
}) {
  const diff = next - prev;
  if (diff === 0) {
    return (
      <span className="inline-flex items-center gap-1 rounded border border-zinc-200 bg-zinc-50 px-2 py-0.5 font-mono text-[11px] text-zinc-500">
        <span className="font-sans">{label}</span>
        <span>{next} 유지</span>
      </span>
    );
  }
  const sign = diff > 0 ? `+${diff}` : `${diff}`;
  const tone = isHerbal
    ? diff > 0
      ? "border-rose-200 bg-rose-50 text-rose-700"
      : "border-zinc-200 bg-zinc-100 text-zinc-700"
    : diff > 0
      ? "border-emerald-200 bg-emerald-50 text-emerald-700"
      : "border-amber-200 bg-amber-50 text-amber-800";
  return (
    <span
      className={`inline-flex items-center gap-1 rounded border px-2 py-0.5 font-mono text-[11px] font-medium ${tone}`}
    >
      <span className="font-sans">{label}</span>
      <span>
        {prev}→{next}
      </span>
      <span className="opacity-80">({sign})</span>
    </span>
  );
}

export function StaffChangeMonitor({
  onSummaryLoaded,
}: {
  onSummaryLoaded?: (summary: StaffChangeSummary) => void;
}) {
  const [filter, setFilter] = useState<FilterKey>("herbal_all");
  const [sido, setSido] = useState("");
  const [searchInput, setSearchInput] = useState("");
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [resp, setResp] = useState<StaffChangesResponse | null>(null);

  useEffect(() => {
    const timer = setTimeout(() => {
      setSearch(searchInput.trim());
      setPage(1);
    }, 250);
    return () => clearTimeout(timer);
  }, [searchInput]);

  useEffect(() => {
    let ignore = false;
    setLoading(true);
    setError(null);

    const params = new URLSearchParams({
      filter,
      page: String(page),
      pageSize: "50",
    });
    if (sido) params.set("sido", sido);
    if (search) params.set("search", search);

    fetch(`/api/staff-changes?${params.toString()}`, { cache: "no-store" })
      .then(async (r) => {
        const json = await r.json();
        if (!r.ok) throw new Error(json?.error || `HTTP ${r.status}`);
        return json as StaffChangesResponse;
      })
      .then((payload) => {
        if (ignore) return;
        setResp(payload);
        setLoading(false);
        if (payload.summary && onSummaryLoaded) {
          onSummaryLoaded(payload.summary);
        }
      })
      .catch((err) => {
        if (ignore) return;
        setError(err instanceof Error ? err.message : "인력 변동 이력을 불러오지 못했습니다.");
        setLoading(false);
      });

    return () => {
      ignore = true;
    };
  }, [filter, sido, search, page, onSummaryLoaded]);

  const summary = resp?.summary;
  const filterTabs: Array<{ key: FilterKey; label: string; count?: number }> = [
    { key: "herbal_all", label: "한약사·교차고용 전체", count: summary?.herbal_all },
    { key: "cross_added", label: "교차고용 전환", count: summary?.cross_added },
    {
      key: "herbal_hired_pharmacist",
      label: "한약사 약국 약사 추가",
      count: summary?.herbal_hired_pharmacist,
    },
    {
      key: "general_hired_herbal",
      label: "일반 약국 한약사 합류",
      count: summary?.general_hired_herbal,
    },
    { key: "cross_removed", label: "교차고용 해제", count: summary?.cross_removed },
    {
      key: "herbal_staff_change",
      label: "한약사 약국 증감",
      count: summary?.herbal_staff_change,
    },
    { key: "all", label: "전체 약국", count: summary?.total },
  ];

  return (
    <div className="space-y-4">
      <div className="rounded-md border border-zinc-200 bg-white p-4">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-sm font-semibold text-zinc-900">
              전국 약국 인력 변동 모니터링
            </h2>
            <p className="mt-1 text-xs text-zinc-500">
              한약사·교차고용 약국은 5일 주기로 우선 재조회하며, 교차고용 전환·해제 및 인원 변동을 최신순으로 추적합니다.
            </p>
          </div>
          {resp?.generated_at && (
            <span className="shrink-0 font-mono text-[11px] text-zinc-400">
              기준: {formatKstDate(resp.generated_at)}
            </span>
          )}
        </div>

        <div className="mt-4 flex flex-wrap gap-1.5">
          {filterTabs.map((tab) => {
            const active = filter === tab.key;
            return (
              <button
                key={tab.key}
                type="button"
                onClick={() => {
                  setFilter(tab.key);
                  setPage(1);
                }}
                className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium transition-colors ${
                  active
                    ? "border-emerald-600 bg-emerald-600 text-white"
                    : "border-zinc-200 bg-zinc-50 text-zinc-700 hover:bg-zinc-100"
                }`}
              >
                <span>{tab.label}</span>
                {tab.count !== undefined && (
                  <span
                    className={`font-mono text-[11px] ${
                      active ? "text-emerald-100" : "text-zinc-500"
                    }`}
                  >
                    {numberFormat.format(tab.count)}
                  </span>
                )}
              </button>
            );
          })}
        </div>

        <div className="mt-3 flex flex-col gap-2 sm:flex-row">
          <select
            value={sido}
            onChange={(e) => {
              setSido(e.target.value);
              setPage(1);
            }}
            className="rounded-md border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-700 focus:border-emerald-500 focus:outline-none sm:w-40"
          >
            <option value="">전체 시도</option>
            {SIDO_LIST.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
          <div className="relative flex-1">
            <MagnifyingGlass
              size={14}
              className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-zinc-400"
            />
            <input
              type="text"
              value={searchInput}
              onChange={(e) => setSearchInput(e.target.value)}
              placeholder="약국명·주소 검색"
              className="w-full rounded-md border border-zinc-200 bg-white py-2 pl-8 pr-3 text-xs text-zinc-800 placeholder:text-zinc-400 focus:border-emerald-500 focus:outline-none"
            />
          </div>
        </div>
      </div>

      {error ? (
        <div className="rounded-md border border-rose-200 bg-rose-50 p-4 text-sm text-rose-700">
          {error}
        </div>
      ) : (
        <div className="rounded-md border border-zinc-200 bg-white">
          <div className="flex items-center justify-between border-b border-zinc-100 px-4 py-3 text-xs text-zinc-500">
            <span>
              검색 결과{" "}
              <strong className="font-mono text-zinc-900">
                {resp ? numberFormat.format(resp.total) : "-"}
              </strong>
              건
            </span>
            {resp && resp.totalPages > 1 && (
              <span className="font-mono">
                {resp.page} / {resp.totalPages} 페이지
              </span>
            )}
          </div>

          {loading ? (
            <div className="px-4 py-10 text-center text-sm text-zinc-400">
              인력 변동 이력을 불러오는 중입니다...
            </div>
          ) : resp && resp.data.length > 0 ? (
            <div className="divide-y divide-zinc-100">
              {resp.data.map((row, idx) => {
                const cat = categoryMeta(row.category, row.sub_type);
                return (
                  <div
                    key={`${row.ykiho}-${row.observed_at}-${row.new_pharmacist_count}-${row.new_herbal_pharmacist_count}-${idx}`}
                    className="flex flex-col gap-2 px-4 py-3 sm:flex-row sm:items-center sm:justify-between"
                  >
                    <div className="min-w-0 space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-mono text-xs text-zinc-500">
                          {formatKstDate(row.observed_at)}
                        </span>
                        <span
                          className={`inline-flex items-center rounded border px-2 py-0.5 text-[11px] font-medium ${cat.className}`}
                        >
                          {cat.label}
                        </span>
                        <span className="rounded bg-zinc-100 px-1.5 py-0.5 text-[10px] text-zinc-500">
                          {sourceBadgeLabel(row.source)}
                        </span>
                      </div>
                      <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                        {row.pharmacy_id ? (
                          <Link
                            href={`/pharmacy/${encodeURIComponent(row.pharmacy_id)}`}
                            className="inline-flex items-center gap-1 text-sm font-semibold text-zinc-900 hover:text-emerald-700 hover:underline"
                          >
                            <span>{row.pharmacy_name}</span>
                            <ArrowSquareOut size={13} className="text-zinc-400" />
                          </Link>
                        ) : (
                          <span className="text-sm font-semibold text-zinc-900">
                            {row.pharmacy_name}
                          </span>
                        )}
                        <span className="text-xs text-zinc-500">
                          {[row.sido, row.sigungu].filter(Boolean).join(" ")}
                        </span>
                      </div>
                      {row.address && (
                        <p className="truncate text-xs text-zinc-400">{row.address}</p>
                      )}
                    </div>

                    <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                      <DeltaPill
                        label="약사"
                        prev={row.prev_pharmacist_count}
                        next={row.new_pharmacist_count}
                      />
                      {(row.prev_herbal_pharmacist_count > 0 ||
                        row.new_herbal_pharmacist_count > 0 ||
                        row.is_herbal_pharmacy) && (
                        <DeltaPill
                          label="한약사"
                          prev={row.prev_herbal_pharmacist_count}
                          next={row.new_herbal_pharmacist_count}
                          isHerbal
                        />
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          ) : (
            <div className="px-4 py-10 text-center text-sm text-zinc-500">
              조건에 해당하는 인력 변동 이력이 없습니다.
            </div>
          )}

          {resp && resp.totalPages > 1 && (
            <div className="flex items-center justify-between border-t border-zinc-100 px-4 py-3 text-xs">
              <button
                type="button"
                disabled={page <= 1}
                onClick={() => setPage((p) => Math.max(1, p - 1))}
                className="rounded border border-zinc-200 px-3 py-1.5 text-zinc-700 hover:bg-zinc-50 disabled:cursor-not-allowed disabled:opacity-40"
              >
                이전
              </button>
              <span className="font-mono text-zinc-500">
                {page} / {resp.totalPages}
              </span>
              <button
                type="button"
                disabled={page >= resp.totalPages}
                onClick={() => setPage((p) => Math.min(resp.totalPages, p + 1))}
                className="rounded border border-zinc-200 px-3 py-1.5 text-zinc-700 hover:bg-zinc-50 disabled:cursor-not-allowed disabled:opacity-40"
              >
                다음
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
