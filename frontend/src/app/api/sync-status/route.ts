import { NextResponse } from "next/server";
import { d1Query, parseJsonColumn } from "@/lib/d1";

export const dynamic = "force-dynamic";

export async function GET() {
  try {
    const [freshness, syncLogs] = await Promise.all([
      d1Query(
        `SELECT source, last_sync, data_date, record_count, notes
         FROM data_freshness
         ORDER BY last_sync DESC`
      ),
      d1Query(
        `SELECT id, sync_type, started_at, completed_at, status, pharmacy_count,
                animal_count, staff_count, errors, metadata, new_pharmacies,
                closed_pharmacies, changed_pharmacies
         FROM sync_log
         ORDER BY started_at DESC
         LIMIT 20`
      ),
    ]);

    const normalizedLogs = syncLogs.map((row) => ({
      ...row,
      errors: parseJsonColumn<string[] | null>(row.errors, null),
      metadata: parseJsonColumn<Record<string, unknown> | null>(row.metadata, null),
    }));

    return NextResponse.json(
      { freshness, syncLogs: normalizedLogs },
      { headers: { "Cache-Control": "no-store, max-age=0" } }
    );
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Failed to load sync status" },
      { status: 500 }
    );
  }
}
