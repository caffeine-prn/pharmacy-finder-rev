import { NextResponse } from "next/server";
import { d1Query } from "@/lib/d1";

export const dynamic = "force-dynamic";

export async function GET() {
  try {
    const rows = await d1Query<{ pharmacy_id: string }>(
      `SELECT DISTINCT pharmacy_id
       FROM pharmacy_badge_assertions
       WHERE badge_type = 'unregistered_herbal_staff'
         AND assertion_status = 'published'`
    );
    return NextResponse.json(
      { pharmacyIds: rows.map((r) => String(r.pharmacy_id)).filter(Boolean) },
      { headers: { "Cache-Control": "public, s-maxage=60, stale-while-revalidate=300" } }
    );
  } catch (error) {
    console.warn("Failed to load published badge assertions:", error);
    return NextResponse.json({ pharmacyIds: [] });
  }
}
