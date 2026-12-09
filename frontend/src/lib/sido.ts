export const SIDO_LIST = [
  "서울",
  "부산",
  "대구",
  "인천",
  "광주",
  "대전",
  "울산",
  "세종",
  "경기",
  "강원",
  "충북",
  "충남",
  "전북",
  "전남",
  "경북",
  "경남",
  "제주",
] as const;

export const MERGED_JEONNAM_GWANGJU_SIDO = "전남광주통합특별시";

export const GWANGJU_SIGUNGU = [
  "동구",
  "서구",
  "남구",
  "북구",
  "광산구",
] as const;

const GWANGJU_SIGUNGU_SET = new Set<string>(GWANGJU_SIGUNGU);

/**
 * Match a pharmacy's stored sido/sigungu against a user-selected sido option.
 * Handles the 2026-07 전남광주통합특별시 administrative merger while keeping
 * familiar "광주" (5 autonomous districts) and "전남" (22 cities/counties) filters.
 */
export function matchesSidoFilter(
  recordSido: string | null | undefined,
  recordSigungu: string | null | undefined,
  selectedSido: string
): boolean {
  if (!selectedSido) return true;
  if (recordSido === selectedSido) return true;
  if (recordSido === MERGED_JEONNAM_GWANGJU_SIDO) {
    const isGwangjuGu = Boolean(recordSigungu && GWANGJU_SIGUNGU_SET.has(recordSigungu));
    if (selectedSido === "광주") return isGwangjuGu;
    if (selectedSido === "전남") return !isGwangjuGu;
  }
  return false;
}

interface FilterableQuery<T> {
  eq(column: string, value: string): T;
  in(column: string, values: readonly string[]): T;
  not(column: string, operator: string, value: string): T;
}

/**
 * Apply sido filter to a PostgREST / Supabase query builder without using .or(),
 * so it composes safely alongside search and herbal .or() filters.
 */
export function applySidoFilter<T extends FilterableQuery<T>>(
  query: T,
  sido: string
): T {
  if (!sido) return query;
  if (sido === "광주") {
    return query
      .in("sido", ["광주", MERGED_JEONNAM_GWANGJU_SIDO])
      .in("sigungu", [...GWANGJU_SIGUNGU]);
  }
  if (sido === "전남") {
    const quotedGus = GWANGJU_SIGUNGU.map((g) => `"${g}"`).join(",");
    return query
      .in("sido", ["전남", MERGED_JEONNAM_GWANGJU_SIDO])
      .not("sigungu", "in", `(${quotedGus})`);
  }
  return query.eq("sido", sido);
}

/**
 * Build a parameterized SQLite/D1 WHERE clause for sido filtering.
 */
export function buildSidoSqlClause(sido: string): { clause: string; params: string[] } | null {
  if (!sido) return null;
  if (sido === "광주") {
    const placeholders = GWANGJU_SIGUNGU.map(() => "?").join(", ");
    return {
      clause: `(sido IN (?, ?) AND sigungu IN (${placeholders}))`,
      params: ["광주", MERGED_JEONNAM_GWANGJU_SIDO, ...GWANGJU_SIGUNGU],
    };
  }
  if (sido === "전남") {
    const placeholders = GWANGJU_SIGUNGU.map(() => "?").join(", ");
    return {
      clause: `(sido IN (?, ?) AND (sigungu IS NULL OR sigungu NOT IN (${placeholders})))`,
      params: ["전남", MERGED_JEONNAM_GWANGJU_SIDO, ...GWANGJU_SIGUNGU],
    };
  }
  return {
    clause: "sido = ?",
    params: [sido],
  };
}
