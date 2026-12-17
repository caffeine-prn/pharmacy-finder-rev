// frontend/src/app/api/pharmacy/[id]/route.ts
import { NextRequest, NextResponse } from "next/server";
import { d1Query } from "@/lib/d1";
import {
  applyStaffOverrideToPharmacy,
  getPharmacyById,
  getStaffOverride,
} from "@/lib/r2Data";

export const dynamic = "force-dynamic";
export const revalidate = 0;

export async function GET(
  _request: NextRequest,
  { params }: { params: { id: string } }
) {
  try {
    const [pharmacy, staffOverride, badgeAssertions] = await Promise.all([
      getPharmacyById(params.id),
      getStaffOverride(params.id),
      d1Query<Record<string, unknown>>(
        `SELECT * FROM pharmacy_badge_assertions
         WHERE pharmacy_id = ? AND assertion_status = 'published'
         ORDER BY confirmed_at DESC`,
        [params.id]
      ).catch(() => []),
    ]);

    if (!pharmacy) {
      return NextResponse.json({ error: "Pharmacy not found" }, { status: 404 });
    }

    const merged = applyStaffOverrideToPharmacy(pharmacy, staffOverride);

    return NextResponse.json(
      {
        ...merged,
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
      { error: error instanceof Error ? error.message : "Pharmacy lookup failed" },
      { status: 500 }
    );
  }
}
