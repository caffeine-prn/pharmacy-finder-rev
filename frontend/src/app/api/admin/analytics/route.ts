import { NextRequest, NextResponse } from "next/server";
import { d1Query, parseJsonColumn } from "@/lib/d1";
import { requireAdmin } from "@/lib/adminAuth";
import { getPharmaciesByIds } from "@/lib/r2Data";

export const dynamic = "force-dynamic";

function increment(map: Map<string, number>, key: string | null | undefined) {
  const normalized = key || "unknown";
  map.set(normalized, (map.get(normalized) || 0) + 1);
}

function topEntries(map: Map<string, number>, limit = 10) {
  return Array.from(map.entries())
    .sort((a, b) => b[1] - a[1])
    .slice(0, limit)
    .map(([key, count]) => ({ key, count }));
}

export async function GET(request: NextRequest) {
  const auth = await requireAdmin(request, "viewer");
  if ("response" in auth) return auth.response;

  const days = Math.min(90, Math.max(1, Number(request.nextUrl.searchParams.get("days") || 7)));
  const since = new Date(Date.now() - days * 24 * 60 * 60 * 1000).toISOString();

  try {
    const rawEvents = await d1Query<{
      event_name: string;
      session_id: string | null;
      pharmacy_id: string | null;
      view_name: string | null;
      path: string | null;
      device_type: string | null;
      country: string | null;
      metadata: unknown;
      created_at: string;
    }>(
      `SELECT event_name, session_id, pharmacy_id, view_name, path,
              device_type, country, metadata, created_at
       FROM analytics_events
       WHERE created_at >= ?
       ORDER BY created_at DESC
       LIMIT 5000`,
      [since]
    );

    const events = rawEvents.map((e) => ({
      ...e,
      metadata: parseJsonColumn<Record<string, unknown>>(e.metadata, {}),
    }));

    const sessions = new Set<string>();
    const byEvent = new Map<string, number>();
    const byPath = new Map<string, number>();
    const byDevice = new Map<string, number>();
    const byView = new Map<string, number>();
    const byCountry = new Map<string, number>();
    const byPharmacy = new Map<string, number>();
    const byDay = new Map<string, number>();

    for (const event of events) {
      if (event.session_id) sessions.add(event.session_id);
      increment(byEvent, event.event_name);
      increment(byPath, event.path);
      increment(byDevice, event.device_type);
      increment(byView, event.view_name);
      increment(byCountry, event.country);
      increment(byDay, String(event.created_at).slice(0, 10));
      if (event.pharmacy_id) increment(byPharmacy, event.pharmacy_id);
    }

    const topPharmacyIds = topEntries(byPharmacy, 10).map((entry) => entry.key);
    const catalogMap = topPharmacyIds.length
      ? await getPharmaciesByIds(topPharmacyIds).catch(() => new Map())
      : new Map();
    const pharmacyById = new Map(
      Array.from(catalogMap.entries()).map(([id, p]) => [
        id,
        { id: p.id, name: p.name, sido: p.sido, sigungu: p.sigungu },
      ])
    );

    return NextResponse.json({
      days,
      totalEvents: events.length,
      uniqueSessions: sessions.size,
      byEvent: topEntries(byEvent, 20),
      byPath: topEntries(byPath, 12),
      byDevice: topEntries(byDevice, 8),
      byView: topEntries(byView, 8),
      byCountry: topEntries(byCountry, 8),
      byDay: Array.from(byDay.entries())
        .sort((a, b) => a[0].localeCompare(b[0]))
        .map(([date, count]) => ({ date, count })),
      topPharmacies: topEntries(byPharmacy, 10).map((entry) => ({
        ...entry,
        pharmacy: pharmacyById.get(entry.key) || null,
      })),
      recent: events.slice(0, 50),
    });
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Database query failed" },
      { status: 500 }
    );
  }
}
