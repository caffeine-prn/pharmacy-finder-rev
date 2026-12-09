// frontend/src/app/api/pharmacy/[id]/route.ts
import { NextRequest, NextResponse } from "next/server";
import { d1First, d1Query, normalizePharmacyRow } from "@/lib/d1";

export const dynamic = "force-dynamic";
export const revalidate = 0;

export async function GET(
  _request: NextRequest,
  { params }: { params: { id: string } }
) {
  try {
    const [pharmacy, badgeAssertions] = await Promise.all([
      d1First<Record<string, unknown>>("SELECT * FROM pharmacies WHERE id = ?", [params.id]),
      d1Query<Record<string, unknown>>(
        `SELECT * FROM pharmacy_badge_assertions
         WHERE pharmacy_id = ? AND assertion_status = 'published'
         ORDER BY confirmed_at DESC`,
        [params.id]
      ),
    ]);

    if (!pharmacy) {
      return NextResponse.json({ error: "Pharmacy not found" }, { status: 404 });
    }

    return NextResponse.json(
      {
        ...normalizePharmacyRow(pharmacy),
        badge_assertions: badgeAssertions,
      },
      {
        headers: {
          "Cache-Control": "no-store, max-age=0",
        },
      }
    );
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Database query failed" },
      { status: 500 }
    );
  }
}
