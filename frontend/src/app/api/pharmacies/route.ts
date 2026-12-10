// frontend/src/app/api/pharmacies/route.ts
import { NextRequest, NextResponse } from "next/server";
import { d1First, d1Query, normalizePharmacyRow } from "@/lib/d1";
import { buildSidoSqlClause } from "@/lib/sido";
import type { SortField, SortDirection } from "@/lib/types";

export const dynamic = "force-dynamic";

const VALID_SORT_FIELDS: SortField[] = [
  "name",
  "sido",
  "sigungu",
  "open_date",
  "mois_license_date",
  "hira_open_date",
  "hira_staff_fetched_at",
  "pharmacist_count",
  "herbal_pharmacist_count",
];

async function getCommunityHerbalPharmacyIds(): Promise<string[]> {
  try {
    const rows = await d1Query<{ pharmacy_id: string }>(
      `SELECT DISTINCT pharmacy_id
       FROM pharmacy_badge_assertions
       WHERE badge_type = 'unregistered_herbal_staff'
         AND assertion_status = 'published'`
    );
    return rows.map((row) => String(row.pharmacy_id)).filter(Boolean);
  } catch (error) {
    console.warn("Failed to load community herbal assertions:", error);
    return [];
  }
}

export async function GET(request: NextRequest) {
  const { searchParams } = request.nextUrl;

  const page = Math.max(1, parseInt(searchParams.get("page") || "1", 10));
  const isExport = searchParams.get("export") === "true";
  const pageSize = Math.min(
    isExport ? 1000 : 100,
    Math.max(1, parseInt(searchParams.get("pageSize") || searchParams.get("limit") || "50", 10))
  );
  const search = (searchParams.get("search") || "").trim();
  const sido = searchParams.get("sido") || "";
  const sigungu = searchParams.get("sigungu") || "";
  const herbal = searchParams.get("herbal") === "true";
  const animal = searchParams.get("animal") === "true";
  const cross = searchParams.get("cross") === "true";
  const noYkiho = searchParams.get("noYkiho") === "true";
  const openedFrom = searchParams.get("openedFrom") || "";
  const openedTo = searchParams.get("openedTo") || "";

  let sortField = (searchParams.get("sortField") || "name") as SortField;
  if (!VALID_SORT_FIELDS.includes(sortField)) sortField = "name";
  const sortDirection = (searchParams.get("sortDir") || searchParams.get("sortDirection") || "asc") as SortDirection;
  const directionSql = sortDirection === "desc" ? "DESC" : "ASC";

  const communityHerbalIds = await getCommunityHerbalPharmacyIds();

  const whereClauses: string[] = [
    "business_status = '영업/정상'",
    "mois_closed_date IS NULL",
  ];
  const params: unknown[] = [];

  if (search) {
    const likePattern = `%${search.replace(/[%_\\]/g, "\\$&")}%`;
    whereClauses.push(
      "(name LIKE ? ESCAPE '\\' OR phone LIKE ? ESCAPE '\\' OR address LIKE ? ESCAPE '\\' OR road_address LIKE ? ESCAPE '\\')"
    );
    params.push(likePattern, likePattern, likePattern, likePattern);
  }

  const sidoClause = buildSidoSqlClause(sido);
  if (sidoClause) {
    whereClauses.push(sidoClause.clause);
    params.push(...sidoClause.params);
  }

  if (sigungu) {
    whereClauses.push("sigungu = ?");
    params.push(sigungu);
  }

  if (herbal) {
    if (communityHerbalIds.length > 0) {
      const placeholders = communityHerbalIds.map(() => "?").join(", ");
      whereClauses.push(`(is_herbal_pharmacy = 1 OR id IN (${placeholders}))`);
      params.push(...communityHerbalIds);
    } else {
      whereClauses.push("is_herbal_pharmacy = 1");
    }
  }

  if (animal) {
    whereClauses.push("is_animal_pharmacy = 1");
  }
  if (cross) {
    whereClauses.push("is_cross_employed = 1");
  }
  if (noYkiho) {
    whereClauses.push("has_ykiho = 0");
  }
  if (openedFrom) {
    whereClauses.push("open_date >= ?");
    params.push(openedFrom);
  }
  if (openedTo) {
    whereClauses.push("open_date <= ?");
    params.push(openedTo);
  }

  const whereSql = whereClauses.join(" AND ");
  const offset = (page - 1) * pageSize;

  try {
    const [countRow, rawRows] = await Promise.all([
      d1First<{ total: number }>(
        `SELECT COUNT(*) AS total FROM pharmacies WHERE ${whereSql}`,
        params
      ),
      d1Query<Record<string, unknown>>(
        `SELECT id, ykiho, name, address, road_address, phone, sido, sigungu,
                open_date, mois_license_date, hira_open_date, hira_staff_fetched_at,
                hira_staff_total_count, latitude, longitude, pharmacist_count,
                herbal_pharmacist_count, is_herbal_pharmacy, is_animal_pharmacy,
                is_cross_employed, has_ykiho
         FROM pharmacies
         WHERE ${whereSql}
         ORDER BY (${sortField} IS NULL) ASC, ${sortField} ${directionSql}, id ASC
         LIMIT ? OFFSET ?`,
        [...params, pageSize, offset]
      ),
    ]);

    const total = Number(countRow?.total || 0);
    const communityHerbalSet = new Set(communityHerbalIds);
    const rows = rawRows.map((row) => ({
      ...normalizePharmacyRow(row),
      community_herbal_staff_reported: communityHerbalSet.has(String(row.id)),
    }));

    return NextResponse.json({
      data: rows,
      total,
      page,
      pageSize,
      totalPages: Math.ceil(total / pageSize),
    });
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Database query failed" },
      { status: 500 }
    );
  }
}
