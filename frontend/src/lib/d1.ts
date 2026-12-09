// Cloudflare D1 HTTP API client and SQLite row normalizers
import type { NearbyPharmacy, Pharmacy } from "@/lib/types";

interface D1ApiResult<T = Record<string, unknown>> {
  results?: T[];
  success?: boolean;
  meta?: {
    changes?: number;
    last_row_id?: number;
  };
}

interface D1ApiResponse<T = Record<string, unknown>> {
  success: boolean;
  errors?: Array<{ code?: number; message?: string }>;
  result?: D1ApiResult<T>[];
}

function getD1Config() {
  const accountId = (process.env.CF_ACCOUNT_ID || "").trim();
  const apiToken = (process.env.CF_API_TOKEN || "").trim();
  const databaseId = (process.env.CF_D1_DATABASE_ID || "").trim();
  if (!accountId || !apiToken || !databaseId) {
    throw new Error("Cloudflare D1 environment variables (CF_ACCOUNT_ID, CF_API_TOKEN, CF_D1_DATABASE_ID) are required.");
  }
  return { accountId, apiToken, databaseId };
}

export async function d1Execute<T = Record<string, unknown>>(
  sql: string,
  params: unknown[] = []
): Promise<D1ApiResult<T>> {
  const { accountId, apiToken, databaseId } = getD1Config();
  const url = `https://api.cloudflare.com/client/v4/accounts/${accountId}/d1/database/${databaseId}/query`;

  let lastError: Error | null = null;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      const response = await fetch(url, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${apiToken}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ sql, params }),
        cache: "no-store",
      });

      const payload = (await response.json().catch(() => null)) as D1ApiResponse<T> | null;
      if (!response.ok || !payload?.success) {
        const message =
          payload?.errors?.map((e) => e.message).filter(Boolean).join("; ") ||
          `Cloudflare D1 HTTP ${response.status}`;
        if ((response.status === 429 || response.status >= 500) && attempt === 0) {
          lastError = new Error(message);
          await new Promise((r) => setTimeout(r, 250));
          continue;
        }
        throw new Error(message);
      }

      const first = payload.result?.[0];
      if (!first) {
        return { results: [], success: true, meta: { changes: 0, last_row_id: 0 } };
      }
      return first;
    } catch (err) {
      lastError = err instanceof Error ? err : new Error(String(err));
      if (attempt === 0) {
        await new Promise((r) => setTimeout(r, 250));
        continue;
      }
    }
  }

  throw lastError || new Error("Cloudflare D1 request failed");
}

export async function d1Query<T = Record<string, unknown>>(
  sql: string,
  params: unknown[] = []
): Promise<T[]> {
  const res = await d1Execute<T>(sql, params);
  return res.results || [];
}

export async function d1First<T = Record<string, unknown>>(
  sql: string,
  params: unknown[] = []
): Promise<T | null> {
  const rows = await d1Query<T>(sql, params);
  return rows[0] ?? null;
}

export async function d1Run(
  sql: string,
  params: unknown[] = []
): Promise<{ changes: number; lastRowId: number }> {
  const res = await d1Execute(sql, params);
  return {
    changes: res.meta?.changes ?? 0,
    lastRowId: res.meta?.last_row_id ?? 0,
  };
}

export function parseJsonColumn<T>(value: unknown, fallback: T): T {
  if (value === null || value === undefined || value === "") return fallback;
  if (typeof value !== "string") return value as T;
  try {
    return JSON.parse(value) as T;
  } catch {
    return fallback;
  }
}

export function normalizePharmacyRow<T extends Record<string, unknown>>(row: T): T & Partial<Pharmacy> {
  return {
    ...row,
    has_ykiho: Boolean(row.has_ykiho),
    is_animal_pharmacy: Boolean(row.is_animal_pharmacy),
    is_herbal_pharmacy: Boolean(row.is_herbal_pharmacy),
    is_cross_employed: Boolean(row.is_cross_employed),
    pharmacist_count: Number(row.pharmacist_count ?? 0),
    herbal_pharmacist_count: Number(row.herbal_pharmacist_count ?? 0),
  };
}

function haversineMeters(lat1: number, lng1: number, lat2: number, lng2: number): number {
  const R = 6371000;
  const toRad = (deg: number) => (deg * Math.PI) / 180;
  const dLat = toRad(lat2 - lat1);
  const dLng = toRad(lng2 - lng1);
  const a =
    Math.sin(dLat / 2) * Math.sin(dLat / 2) +
    Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLng / 2) * Math.sin(dLng / 2);
  return 2 * R * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}

export async function findNearbyPharmacies(
  lng: number,
  lat: number,
  radiusM = 1000,
  excludeId = "",
  maxCount = 10
): Promise<NearbyPharmacy[]> {
  const latDelta = radiusM / 111320;
  const cosLat = Math.max(0.1, Math.cos((lat * Math.PI) / 180));
  const lngDelta = radiusM / (111320 * cosLat);

  const candidates = await d1Query<{
    id: string;
    name: string;
    longitude: number;
    latitude: number;
  }>(
    `SELECT id, name, longitude, latitude
     FROM pharmacies
     WHERE business_status IN ('영업중', '영업/정상')
       AND mois_closed_date IS NULL
       AND latitude BETWEEN ? AND ?
       AND longitude BETWEEN ? AND ?
       AND id != ?`,
    [lat - latDelta, lat + latDelta, lng - lngDelta, lng + lngDelta, excludeId]
  );

  return candidates
    .map((p) => ({
      id: p.id,
      name: p.name,
      longitude: Number(p.longitude),
      latitude: Number(p.latitude),
      distance_m: Math.round(haversineMeters(lat, lng, Number(p.latitude), Number(p.longitude))),
    }))
    .filter((p) => p.distance_m <= radiusM)
    .sort((a, b) => a.distance_m - b.distance_m)
    .slice(0, maxCount);
}
