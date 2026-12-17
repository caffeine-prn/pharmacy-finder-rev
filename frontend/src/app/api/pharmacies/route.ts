// frontend/src/app/api/pharmacies/route.ts
import { NextRequest, NextResponse } from "next/server";
import { d1Query } from "@/lib/d1";
import { getPharmacyCatalog } from "@/lib/r2Data";
import { matchesSidoFilter } from "@/lib/sido";
import type { Pharmacy, SortField, SortDirection } from "@/lib/types";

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

const NUMERIC_SORT_FIELDS = new Set<SortField>(["pharmacist_count", "herbal_pharmacist_count"]);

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

function compareSortField(a: Pharmacy, b: Pharmacy, field: SortField, dir: number): number {
  const av = a[field];
  const bv = b[field];
  const aNull = av === null || av === undefined;
  const bNull = bv === null || bv === undefined;
  if (aNull !== bNull) return aNull ? 1 : -1;
  if (!aNull && !bNull) {
    let cmp = 0;
    if (NUMERIC_SORT_FIELDS.has(field)) {
      cmp = Number(av) - Number(bv);
    } else {
      const sa = String(av);
      const sb = String(bv);
      cmp = sa < sb ? -1 : sa > sb ? 1 : 0;
    }
    if (cmp !== 0) return cmp * dir;
  }
  return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
}

export async function GET(request: NextRequest) {
  const { searchParams } = request.nextUrl;

  const page = Math.max(1, parseInt(searchParams.get("page") || "1", 10));
  const isExport = searchParams.get("export") === "true";
  const pageSize = Math.min(
    isExport ? 1000 : 100,
    Math.max(1, parseInt(searchParams.get("pageSize") || searchParams.get("limit") || "50", 10))
  );
  const search = (searchParams.get("search") || "").trim().toLowerCase();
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
  const dir = sortDirection === "desc" ? -1 : 1;

  try {
    const [catalog, communityHerbalIds] = await Promise.all([
      getPharmacyCatalog(),
      getCommunityHerbalPharmacyIds(),
    ]);
    const communityHerbalSet = new Set(communityHerbalIds);

    const filtered: Pharmacy[] = [];
    for (const p of catalog.activeList) {
      if (sido && !matchesSidoFilter(p.sido, p.sigungu, sido)) continue;
      if (sigungu && p.sigungu !== sigungu) continue;
      if (herbal && !p.is_herbal_pharmacy && !communityHerbalSet.has(p.id)) continue;
      if (animal && !p.is_animal_pharmacy) continue;
      if (cross && !p.is_cross_employed) continue;
      if (noYkiho && p.has_ykiho) continue;
      if (openedFrom && (!p.open_date || p.open_date < openedFrom)) continue;
      if (openedTo && (!p.open_date || p.open_date > openedTo)) continue;
      if (search) {
        const hay = `${p.name || ""}\0${p.phone || ""}\0${p.address || ""}\0${p.road_address || ""}`.toLowerCase();
        if (!hay.includes(search)) continue;
      }
      filtered.push(p);
    }

    filtered.sort((a, b) => compareSortField(a, b, sortField, dir));

    const total = filtered.length;
    const offset = (page - 1) * pageSize;
    const pageRows = filtered.slice(offset, offset + pageSize).map((p) => ({
      id: p.id,
      ykiho: p.ykiho,
      name: p.name,
      address: p.address,
      road_address: p.road_address,
      phone: p.phone,
      sido: p.sido,
      sigungu: p.sigungu,
      open_date: p.open_date,
      mois_license_date: p.mois_license_date,
      hira_open_date: p.hira_open_date,
      hira_staff_fetched_at: p.hira_staff_fetched_at,
      hira_staff_total_count: p.hira_staff_total_count,
      latitude: p.latitude,
      longitude: p.longitude,
      pharmacist_count: p.pharmacist_count,
      herbal_pharmacist_count: p.herbal_pharmacist_count,
      is_herbal_pharmacy: p.is_herbal_pharmacy,
      is_animal_pharmacy: p.is_animal_pharmacy,
      is_cross_employed: p.is_cross_employed,
      has_ykiho: p.has_ykiho,
      community_herbal_staff_reported: communityHerbalSet.has(p.id),
    }));

    return NextResponse.json({
      data: pageRows,
      total,
      page,
      pageSize,
      totalPages: Math.ceil(total / pageSize),
    });
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Catalog query failed" },
      { status: 500 }
    );
  }
}
