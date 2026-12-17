import { NextResponse } from "next/server";
import { getSyncStatusFromR2 } from "@/lib/r2Data";

export const dynamic = "force-dynamic";

export async function GET() {
  try {
    const payload = await getSyncStatusFromR2();
    return NextResponse.json(payload, {
      headers: { "Cache-Control": "no-store, max-age=0" },
    });
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Failed to load sync status" },
      { status: 500 }
    );
  }
}
