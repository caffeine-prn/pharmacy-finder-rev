import { NextRequest, NextResponse } from "next/server";
import { d1Query } from "@/lib/d1";
import { requireAdmin } from "@/lib/adminAuth";
import { getPharmaciesByIds } from "@/lib/r2Data";

export const dynamic = "force-dynamic";

export async function GET(request: NextRequest) {
  const auth = await requireAdmin(request, "viewer");
  if ("response" in auth) return auth.response;

  const status = request.nextUrl.searchParams.get("status") || "pending";

  try {
    const rows = await d1Query<Record<string, unknown>>(
      `SELECT *
       FROM pharmacy_badge_reports
       WHERE report_status = ?
       ORDER BY created_at DESC
       LIMIT 100`,
      [status]
    );

    const pharmacyIds = Array.from(
      new Set(rows.map((r) => String(r.pharmacy_id || "")).filter(Boolean))
    );
    const pharmacyMap = await getPharmaciesByIds(pharmacyIds).catch(() => new Map());

    const reports = rows.map((row) => {
      const p = pharmacyMap.get(String(row.pharmacy_id || ""));
      return {
        ...row,
        pharmacies: p
          ? {
              id: p.id,
              name: p.name,
              sido: p.sido,
              sigungu: p.sigungu,
              road_address: p.road_address,
              address: p.address,
              has_ykiho: Boolean(p.has_ykiho),
              pharmacist_count: Number(p.pharmacist_count ?? 0),
              herbal_pharmacist_count: Number(p.herbal_pharmacist_count ?? 0),
              hira_staff_fetched_at: p.hira_staff_fetched_at,
            }
          : null,
      };
    });

    return NextResponse.json({ reports });
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Database query failed" },
      { status: 500 }
    );
  }
}
