import { NextRequest, NextResponse } from "next/server";
import { getPharmacyCatalog, getStaffHistoryCache } from "@/lib/r2Data";
import { matchesSidoFilter } from "@/lib/sido";

export const dynamic = "force-dynamic";

export type StaffChangeCategory =
  | "cross_added"
  | "cross_removed"
  | "herbal_staff_change"
  | "general_staff_change";

export type StaffChangeSubType =
  | "herbal_hired_pharmacist"
  | "general_hired_herbal"
  | "cross_added_other"
  | "cross_removed"
  | "herbal_count_change"
  | "pharmacist_count_change";

interface EnrichedStaffChange {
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
  category: StaffChangeCategory;
  sub_type: StaffChangeSubType;
}

function classifyChange(
  prevP: number,
  newP: number,
  prevH: number,
  newH: number,
  currentlyHerbal: boolean
): { category: StaffChangeCategory; sub_type: StaffChangeSubType } {
  const wasCross = prevP > 0 && prevH > 0;
  const nowCross = newP > 0 && newH > 0;

  if (!wasCross && nowCross) {
    if (prevH > 0 && prevP === 0) {
      return { category: "cross_added", sub_type: "herbal_hired_pharmacist" };
    }
    if (prevP > 0 && prevH === 0) {
      return { category: "cross_added", sub_type: "general_hired_herbal" };
    }
    return { category: "cross_added", sub_type: "cross_added_other" };
  }

  if (wasCross && !nowCross) {
    return { category: "cross_removed", sub_type: "cross_removed" };
  }

  if (prevH > 0 || newH > 0 || currentlyHerbal) {
    return {
      category: "herbal_staff_change",
      sub_type: prevH !== newH ? "herbal_count_change" : "pharmacist_count_change",
    };
  }

  return {
    category: "general_staff_change",
    sub_type: "pharmacist_count_change",
  };
}

export async function GET(request: NextRequest) {
  const { searchParams } = request.nextUrl;
  const filter = (searchParams.get("filter") || "herbal_all").trim();
  const sido = (searchParams.get("sido") || "").trim();
  const search = (searchParams.get("search") || "").trim().toLowerCase();
  const page = Math.max(1, parseInt(searchParams.get("page") || "1", 10) || 1);
  const pageSize = Math.min(100, Math.max(1, parseInt(searchParams.get("pageSize") || "50", 10) || 50));

  try {
    const [catalog, historyCache] = await Promise.all([
      getPharmacyCatalog(),
      getStaffHistoryCache(),
    ]);

    const summary = {
      total: 0,
      herbal_all: 0,
      cross_added: 0,
      herbal_hired_pharmacist: 0,
      general_hired_herbal: 0,
      cross_removed: 0,
      herbal_staff_change: 0,
      general_staff_change: 0,
    };

    const matched: EnrichedStaffChange[] = [];

    for (const [ykiho, tuples] of Object.entries(historyCache.byYkiho)) {
      const p = catalog.byYkiho.get(ykiho);
      if (!p) continue;
      const pSido = p.sido || "";
      const pSigungu = p.sigungu || "";
      const pName = p.name || "";
      const pAddr = p.road_address || p.address || "";
      const isHerbalNow = Boolean(p.is_herbal_pharmacy || (p.herbal_pharmacist_count || 0) > 0);
      const isCrossNow = Boolean(p.is_cross_employed);

      for (const tuple of tuples) {
        const [observedAt, rawPrevP, rawNewP, rawPrevH, rawNewH, source] = tuple;
        const prevP = Number(rawPrevP ?? 0);
        const newP = Number(rawNewP ?? 0);
        const prevH = Number(rawPrevH ?? 0);
        const newH = Number(rawNewH ?? 0);
        if (prevP === newP && prevH === newH) continue;

        const { category, sub_type } = classifyChange(prevP, newP, prevH, newH, isHerbalNow);

        summary.total += 1;
        if (category === "cross_added") {
          summary.cross_added += 1;
          summary.herbal_all += 1;
          if (sub_type === "herbal_hired_pharmacist") summary.herbal_hired_pharmacist += 1;
          else if (sub_type === "general_hired_herbal") summary.general_hired_herbal += 1;
        } else if (category === "cross_removed") {
          summary.cross_removed += 1;
          summary.herbal_all += 1;
        } else if (category === "herbal_staff_change") {
          summary.herbal_staff_change += 1;
          summary.herbal_all += 1;
        } else {
          summary.general_staff_change += 1;
        }

        if (filter === "herbal_all" && category === "general_staff_change") continue;
        if (filter === "cross_added" && category !== "cross_added") continue;
        if (filter === "herbal_hired_pharmacist" && sub_type !== "herbal_hired_pharmacist") continue;
        if (filter === "general_hired_herbal" && sub_type !== "general_hired_herbal") continue;
        if (filter === "cross_removed" && category !== "cross_removed") continue;
        if (filter === "herbal_staff_change" && category !== "herbal_staff_change") continue;

        if (sido && !matchesSidoFilter(pSido, pSigungu, sido)) continue;
        if (search) {
          const hay = `${pName}\0${pAddr}\0${pSido}\0${pSigungu}`.toLowerCase();
          if (!hay.includes(search)) continue;
        }

        matched.push({
          pharmacy_id: p.id,
          ykiho,
          pharmacy_name: pName,
          sido: pSido,
          sigungu: pSigungu,
          address: pAddr,
          business_status: p.business_status || "",
          is_herbal_pharmacy: isHerbalNow,
          is_cross_employed: isCrossNow,
          observed_at: observedAt,
          prev_pharmacist_count: prevP,
          new_pharmacist_count: newP,
          prev_herbal_pharmacist_count: prevH,
          new_herbal_pharmacist_count: newH,
          source: source || "hira_staff_lookup",
          category,
          sub_type,
        });
      }
    }

    matched.sort((a, b) => {
      const cmp = b.observed_at.localeCompare(a.observed_at);
      if (cmp !== 0) return cmp;
      return a.pharmacy_name.localeCompare(b.pharmacy_name, "ko");
    });

    const total = matched.length;
    const offset = (page - 1) * pageSize;
    const data = matched.slice(offset, offset + pageSize);

    return NextResponse.json(
      {
        generated_at: historyCache.generatedAt,
        summary,
        data,
        total,
        page,
        pageSize,
        totalPages: Math.max(1, Math.ceil(total / pageSize)),
      },
      { headers: { "Cache-Control": "no-store, max-age=0" } }
    );
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Failed to load staff changes" },
      { status: 500 }
    );
  }
}
