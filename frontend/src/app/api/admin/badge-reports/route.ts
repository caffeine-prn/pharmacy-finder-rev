import { NextRequest, NextResponse } from "next/server";
import { d1Query } from "@/lib/d1";
import { requireAdmin } from "@/lib/adminAuth";

export const dynamic = "force-dynamic";

export async function GET(request: NextRequest) {
  const auth = await requireAdmin(request, "viewer");
  if ("response" in auth) return auth.response;

  const status = request.nextUrl.searchParams.get("status") || "pending";

  try {
    const rows = await d1Query<Record<string, unknown>>(
      `SELECT r.*,
              p.id AS p_id, p.name AS p_name, p.sido AS p_sido, p.sigungu AS p_sigungu,
              p.road_address AS p_road_address, p.address AS p_address,
              p.has_ykiho AS p_has_ykiho, p.pharmacist_count AS p_pharmacist_count,
              p.herbal_pharmacist_count AS p_herbal_pharmacist_count,
              p.hira_staff_fetched_at AS p_hira_staff_fetched_at
       FROM pharmacy_badge_reports r
       LEFT JOIN pharmacies p ON p.id = r.pharmacy_id
       WHERE r.report_status = ?
       ORDER BY r.created_at DESC
       LIMIT 100`,
      [status]
    );

    const reports = rows.map((row) => {
      const {
        p_id, p_name, p_sido, p_sigungu, p_road_address, p_address,
        p_has_ykiho, p_pharmacist_count, p_herbal_pharmacist_count, p_hira_staff_fetched_at,
        ...report
      } = row;
      return {
        ...report,
        pharmacies: p_id
          ? {
              id: p_id,
              name: p_name,
              sido: p_sido,
              sigungu: p_sigungu,
              road_address: p_road_address,
              address: p_address,
              has_ykiho: Boolean(p_has_ykiho),
              pharmacist_count: Number(p_pharmacist_count ?? 0),
              herbal_pharmacist_count: Number(p_herbal_pharmacist_count ?? 0),
              hira_staff_fetched_at: p_hira_staff_fetched_at,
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
