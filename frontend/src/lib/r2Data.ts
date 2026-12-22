// Cloudflare R2 public JSON + gzip catalog reader and on-demand override writer.
// Replaces Cloudflare D1 for all public pharmacy reads, staff cache, and sync status.
import { gunzipSync } from "zlib";
import type { DataFreshness, NearbyPharmacy, Pharmacy, StaffHistoryEvent } from "@/lib/types";

const DEFAULT_R2_PUBLIC_BASE_URL = "https://pub-a002cb2534a044ffaa2d3023be2b9453.r2.dev";
const DEFAULT_R2_PUBLIC_BUCKET = "pharmacy-finder-public";
const CACHE_TTL_MS = 5 * 60 * 1000;

export interface CompactStaffEntry {
  f: string | null; // max fetched_at
  p: string; // pharmacy_name
  r: Array<[string, string, number]>; // [staff_type_code, staff_type_name, staff_count]
}

export interface StaffLookupRow {
  ykiho: string;
  pharmacy_name: string;
  staff_type_code: string;
  staff_type_name: string;
  staff_count: number;
}

export interface StaffOverridePayload {
  pharmacy_id: string;
  ykiho: string;
  fetched_at: string;
  total_count: number;
  pharmacist_count: number;
  herbal_pharmacist_count: number;
  rows: StaffLookupRow[];
  history_events?: StaffHistoryEvent[];
}

type CompactStaffHistoryTuple = [string, number, number, number, number, string];

export interface StaffHistoryCache {
  generatedAt: string;
  byYkiho: Record<string, CompactStaffHistoryTuple[]>;
  etag: string | null;
  loadedAt: number;
}

export interface PharmacyCatalog {
  generatedAt: string;
  list: Pharmacy[];
  byId: Map<string, Pharmacy>;
  byYkiho: Map<string, Pharmacy>;
  activeList: Pharmacy[];
  etag: string | null;
  loadedAt: number;
}

export interface StaffLookupCache {
  generatedAt: string;
  byYkiho: Record<string, CompactStaffEntry>;
  etag: string | null;
  loadedAt: number;
}

export interface SyncStatusPayload {
  generated_at?: string;
  freshness: DataFreshness[];
  syncLogs: Array<Record<string, unknown>>;
}

let catalogCache: PharmacyCatalog | null = null;
let catalogInFlight: Promise<PharmacyCatalog> | null = null;

let staffCache: StaffLookupCache | null = null;
let staffInFlight: Promise<StaffLookupCache> | null = null;

let staffHistoryCache: StaffHistoryCache | null = null;
let staffHistoryInFlight: Promise<StaffHistoryCache> | null = null;

export function getR2PublicBaseUrl(): string {
  const explicit = (process.env.NEXT_PUBLIC_R2_PUBLIC_URL || "").trim().replace(/\/+$/, "");
  if (explicit) return explicit;
  const markersUrl = (process.env.NEXT_PUBLIC_MARKERS_JSON_URL || "").trim();
  if (markersUrl && /^https?:\/\//i.test(markersUrl)) {
    try {
      return new URL(markersUrl).origin;
    } catch {
      // fall through
    }
  }
  return DEFAULT_R2_PUBLIC_BASE_URL;
}

function decodeMaybeGzipJson<T>(buf: Buffer): T {
  const isGzip = buf.length >= 2 && buf[0] === 0x1f && buf[1] === 0x8b;
  const text = (isGzip ? gunzipSync(buf) : buf).toString("utf-8");
  return JSON.parse(text) as T;
}

function normalizeCatalogPharmacy(raw: Record<string, unknown>): Pharmacy {
  return {
    ...(raw as unknown as Pharmacy),
    has_ykiho: Boolean(raw.has_ykiho),
    is_animal_pharmacy: Boolean(raw.is_animal_pharmacy),
    is_herbal_pharmacy: Boolean(raw.is_herbal_pharmacy),
    is_cross_employed: Boolean(raw.is_cross_employed),
    pharmacist_count: Number(raw.pharmacist_count ?? 0),
    herbal_pharmacist_count: Number(raw.herbal_pharmacist_count ?? 0),
  };
}

async function fetchCatalogFresh(prev: PharmacyCatalog | null): Promise<PharmacyCatalog> {
  const url = `${getR2PublicBaseUrl()}/pharmacies-catalog.json.gz`;
  const headers: Record<string, string> = {};
  if (prev?.etag) {
    headers["If-None-Match"] = prev.etag;
  }

  const res = await fetch(url, { headers, cache: "no-store" });
  if (res.status === 304 && prev) {
    prev.loadedAt = Date.now();
    return prev;
  }
  if (!res.ok) {
    if (prev) {
      prev.loadedAt = Date.now();
      return prev;
    }
    throw new Error(`Failed to fetch R2 pharmacies catalog: HTTP ${res.status}`);
  }

  const buf = Buffer.from(await res.arrayBuffer());
  const parsed = decodeMaybeGzipJson<{
    generated_at?: string;
    pharmacies?: Array<Record<string, unknown>>;
  }>(buf);

  const list = (parsed.pharmacies || []).map(normalizeCatalogPharmacy);
  const byId = new Map<string, Pharmacy>();
  const byYkiho = new Map<string, Pharmacy>();
  const activeList: Pharmacy[] = [];
  for (const p of list) {
    byId.set(p.id, p);
    if (p.ykiho) {
      byYkiho.set(p.ykiho, p);
    }
    if (p.business_status === "영업/정상" && !p.mois_closed_date) {
      activeList.push(p);
    }
  }

  const next: PharmacyCatalog = {
    generatedAt: parsed.generated_at || "",
    list,
    byId,
    byYkiho,
    activeList,
    etag: res.headers.get("etag"),
    loadedAt: Date.now(),
  };
  catalogCache = next;
  return next;
}

export async function getPharmacyCatalog(): Promise<PharmacyCatalog> {
  if (catalogCache && Date.now() - catalogCache.loadedAt < CACHE_TTL_MS) {
    return catalogCache;
  }
  if (!catalogInFlight) {
    catalogInFlight = fetchCatalogFresh(catalogCache).finally(() => {
      catalogInFlight = null;
    });
  }
  return catalogInFlight;
}

export async function getPharmacyById(id: string): Promise<Pharmacy | null> {
  const catalog = await getPharmacyCatalog();
  return catalog.byId.get(id) ?? null;
}

export async function getPharmaciesByIds(ids: string[]): Promise<Map<string, Pharmacy>> {
  const result = new Map<string, Pharmacy>();
  if (!ids.length) return result;
  const catalog = await getPharmacyCatalog();
  for (const id of ids) {
    const p = catalog.byId.get(id);
    if (p) result.set(id, p);
  }
  return result;
}

async function fetchStaffLookupFresh(prev: StaffLookupCache | null): Promise<StaffLookupCache> {
  const url = `${getR2PublicBaseUrl()}/staff-lookup.json.gz`;
  const headers: Record<string, string> = {};
  if (prev?.etag) {
    headers["If-None-Match"] = prev.etag;
  }

  const res = await fetch(url, { headers, cache: "no-store" });
  if (res.status === 304 && prev) {
    prev.loadedAt = Date.now();
    return prev;
  }
  if (!res.ok) {
    if (prev) {
      prev.loadedAt = Date.now();
      return prev;
    }
    if (res.status === 404) {
      return {
        generatedAt: "",
        byYkiho: {},
        etag: null,
        loadedAt: Date.now(),
      };
    }
    throw new Error(`Failed to fetch R2 staff lookup cache: HTTP ${res.status}`);
  }

  const buf = Buffer.from(await res.arrayBuffer());
  const parsed = decodeMaybeGzipJson<{
    generated_at?: string;
    by_ykiho?: Record<string, CompactStaffEntry>;
  }>(buf);

  const next: StaffLookupCache = {
    generatedAt: parsed.generated_at || "",
    byYkiho: parsed.by_ykiho || {},
    etag: res.headers.get("etag"),
    loadedAt: Date.now(),
  };
  staffCache = next;
  return next;
}

export async function getCachedStaffRowsFromR2(ykiho: string): Promise<{
  rows: StaffLookupRow[];
  fetchedAt: string | null;
}> {
  let cache = staffCache;
  if (!cache || Date.now() - cache.loadedAt >= CACHE_TTL_MS) {
    if (!staffInFlight) {
      staffInFlight = fetchStaffLookupFresh(staffCache).finally(() => {
        staffInFlight = null;
      });
    }
    cache = await staffInFlight;
  }

  const entry = cache.byYkiho[ykiho];
  if (!entry) {
    return { rows: [], fetchedAt: null };
  }

  const rows: StaffLookupRow[] = (entry.r || []).map(([code, name, count]) => ({
    ykiho,
    pharmacy_name: entry.p || "",
    staff_type_code: code,
    staff_type_name: name,
    staff_count: Number(count ?? 0),
  }));

  return { rows, fetchedAt: entry.f || null };
}

async function fetchStaffHistoryFresh(
  prev: StaffHistoryCache | null
): Promise<StaffHistoryCache> {
  const url = `${getR2PublicBaseUrl()}/staff-history.json.gz`;
  const headers: Record<string, string> = {};
  if (prev?.etag) {
    headers["If-None-Match"] = prev.etag;
  }

  const res = await fetch(url, { headers, cache: "no-store" });
  if (res.status === 304 && prev) {
    prev.loadedAt = Date.now();
    return prev;
  }
  if (!res.ok) {
    if (prev) {
      prev.loadedAt = Date.now();
      return prev;
    }
    if (res.status === 404) {
      return {
        generatedAt: "",
        byYkiho: {},
        etag: null,
        loadedAt: Date.now(),
      };
    }
    throw new Error(`Failed to fetch R2 staff history cache: HTTP ${res.status}`);
  }

  const buf = Buffer.from(await res.arrayBuffer());
  const parsed = decodeMaybeGzipJson<{
    generated_at?: string;
    by_ykiho?: Record<string, CompactStaffHistoryTuple[]>;
  }>(buf);

  const next: StaffHistoryCache = {
    generatedAt: parsed.generated_at || "",
    byYkiho: parsed.by_ykiho || {},
    etag: res.headers.get("etag"),
    loadedAt: Date.now(),
  };
  staffHistoryCache = next;
  return next;
}

export async function getStaffHistoryCache(): Promise<StaffHistoryCache> {
  if (staffHistoryCache && Date.now() - staffHistoryCache.loadedAt < CACHE_TTL_MS) {
    return staffHistoryCache;
  }
  if (!staffHistoryInFlight) {
    staffHistoryInFlight = fetchStaffHistoryFresh(staffHistoryCache).finally(() => {
      staffHistoryInFlight = null;
    });
  }
  return staffHistoryInFlight;
}

export async function getStaffHistoryFromR2(ykiho: string): Promise<StaffHistoryEvent[]> {
  if (!ykiho) return [];
  const cache = await getStaffHistoryCache();
  const tuples = cache.byYkiho[ykiho];
  if (!tuples || !tuples.length) return [];
  return tuples.map(([observed_at, prev_p, new_p, prev_h, new_h, source]) => ({
    observed_at,
    prev_pharmacist_count: Number(prev_p ?? 0),
    new_pharmacist_count: Number(new_p ?? 0),
    prev_herbal_pharmacist_count: Number(prev_h ?? 0),
    new_herbal_pharmacist_count: Number(new_h ?? 0),
    source: source || "hira_staff_lookup",
  }));
}

export function mergeStaffHistoryEvents(
  baseEvents: StaffHistoryEvent[],
  extraEvents?: StaffHistoryEvent[] | null
): StaffHistoryEvent[] {
  const seen = new Set<string>();
  const merged: StaffHistoryEvent[] = [];
  for (const ev of [...(extraEvents || []), ...(baseEvents || [])]) {
    if (!ev || !ev.observed_at) continue;
    if (
      ev.prev_pharmacist_count === ev.new_pharmacist_count &&
      ev.prev_herbal_pharmacist_count === ev.new_herbal_pharmacist_count
    ) {
      continue;
    }
    const key = `${ev.observed_at}|${ev.new_pharmacist_count}|${ev.new_herbal_pharmacist_count}`;
    if (seen.has(key)) continue;
    seen.add(key);
    merged.push(ev);
  }
  merged.sort((a, b) => b.observed_at.localeCompare(a.observed_at));
  return merged.slice(0, 30);
}

function getR2WriteConfig() {
  const accountId = (process.env.CF_ACCOUNT_ID || "").trim();
  const apiToken = (process.env.CF_API_TOKEN || "").trim();
  const bucket = (process.env.CF_R2_PUBLIC_BUCKET || "").trim() || DEFAULT_R2_PUBLIC_BUCKET;
  if (!accountId || !apiToken) {
    throw new Error("Cloudflare R2 credentials (CF_ACCOUNT_ID, CF_API_TOKEN) are required.");
  }
  return { accountId, apiToken, bucket };
}

async function putR2PublicJson(key: string, payload: unknown, cacheControl = "public, max-age=30") {
  const { accountId, apiToken, bucket } = getR2WriteConfig();
  const encodedKey = key
    .replace(/^\/+/, "")
    .split("/")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
  const url = `https://api.cloudflare.com/client/v4/accounts/${accountId}/r2/buckets/${bucket}/objects/${encodedKey}`;

  const res = await fetch(url, {
    method: "PUT",
    headers: {
      Authorization: `Bearer ${apiToken}`,
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": cacheControl,
    },
    body: JSON.stringify(payload),
    cache: "no-store",
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`Cloudflare R2 PUT ${key} failed: HTTP ${res.status} ${text.slice(0, 200)}`);
  }
}

export async function getStaffOverride(pharmacyId: string): Promise<StaffOverridePayload | null> {
  const url = `${getR2PublicBaseUrl()}/staff-overrides/${encodeURIComponent(pharmacyId)}.json`;
  try {
    const res = await fetch(url, {
      cache: "no-store",
      signal: AbortSignal.timeout(4000),
    });
    if (!res.ok) return null;
    const data = (await res.json()) as StaffOverridePayload;
    if (!data || typeof data !== "object" || !data.fetched_at) return null;
    return data;
  } catch {
    return null;
  }
}

export async function putStaffOverride(
  pharmacyId: string,
  payload: StaffOverridePayload
): Promise<void> {
  await putR2PublicJson(`staff-overrides/${pharmacyId}.json`, payload, "public, max-age=30");
}

export function applyStaffOverrideToPharmacy(
  pharmacy: Pharmacy,
  override: StaffOverridePayload | null
): Pharmacy {
  if (!override || !override.fetched_at) return pharmacy;
  if (pharmacy.hira_staff_fetched_at && override.fetched_at <= pharmacy.hira_staff_fetched_at) {
    return pharmacy;
  }
  const pharmacistCount = Number(override.pharmacist_count ?? 0);
  const herbalCount = Number(override.herbal_pharmacist_count ?? 0);
  return {
    ...pharmacy,
    pharmacist_count: pharmacistCount,
    herbal_pharmacist_count: herbalCount,
    is_herbal_pharmacy: herbalCount > 0,
    is_cross_employed: pharmacistCount > 0 && herbalCount > 0,
    hira_staff_fetched_at: override.fetched_at,
    hira_staff_total_count: Number(override.total_count ?? 0),
  };
}

export async function getSyncStatusFromR2(): Promise<SyncStatusPayload> {
  const baseUrl = getR2PublicBaseUrl();
  const [statusRes, heartbeatRes] = await Promise.all([
    fetch(`${baseUrl}/sync-status.json`, { cache: "no-store" }),
    fetch(`${baseUrl}/cron-heartbeat.json`, { cache: "no-store" }).catch(() => null),
  ]);

  if (!statusRes.ok) {
    throw new Error(`Failed to fetch sync-status.json from R2: HTTP ${statusRes.status}`);
  }
  const payload = (await statusRes.json()) as SyncStatusPayload;
  const freshness = Array.isArray(payload.freshness) ? [...payload.freshness] : [];

  if (heartbeatRes && heartbeatRes.ok) {
    const hb = (await heartbeatRes.json().catch(() => null)) as DataFreshness | null;
    if (hb && hb.source === "cron_scheduler") {
      const idx = freshness.findIndex((f) => f.source === "cron_scheduler");
      if (idx >= 0) {
        if (!freshness[idx].last_sync || hb.last_sync > freshness[idx].last_sync) {
          freshness[idx] = hb;
        }
      } else {
        freshness.push(hb);
      }
      freshness.sort((a, b) => String(b.last_sync || "").localeCompare(String(a.last_sync || "")));
    }
  }

  return {
    generated_at: payload.generated_at,
    freshness,
    syncLogs: Array.isArray(payload.syncLogs) ? payload.syncLogs : [],
  };
}

export async function putCronHeartbeatToR2(notes: string): Promise<void> {
  const now = new Date().toISOString();
  const dataDate = now.slice(0, 10);
  let prevCount = 0;
  try {
    const res = await fetch(`${getR2PublicBaseUrl()}/cron-heartbeat.json`, {
      cache: "no-store",
      signal: AbortSignal.timeout(3000),
    });
    if (res.ok) {
      const prev = (await res.json().catch(() => null)) as { record_count?: number } | null;
      prevCount = Number(prev?.record_count || 0);
    }
  } catch {
    // ignore read error
  }
  const entry: DataFreshness = {
    source: "cron_scheduler",
    last_sync: now,
    data_date: dataDate,
    record_count: prevCount + 1,
    notes,
  };
  await putR2PublicJson("cron-heartbeat.json", entry, "public, max-age=30");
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

export async function findNearbyPharmaciesFromCatalog(
  lng: number,
  lat: number,
  radiusM = 1000,
  excludeId = "",
  maxCount = 10
): Promise<NearbyPharmacy[]> {
  const catalog = await getPharmacyCatalog();
  const latDelta = radiusM / 111320;
  const cosLat = Math.max(0.1, Math.cos((lat * Math.PI) / 180));
  const lngDelta = radiusM / (111320 * cosLat);
  const minLat = lat - latDelta;
  const maxLat = lat + latDelta;
  const minLng = lng - lngDelta;
  const maxLng = lng + lngDelta;

  const matches: NearbyPharmacy[] = [];
  for (const p of catalog.list) {
    if (p.id === excludeId) continue;
    if (p.mois_closed_date) continue;
    if (p.business_status !== "영업/정상" && p.business_status !== "영업중") continue;
    if (p.latitude == null || p.longitude == null) continue;
    const pLat = Number(p.latitude);
    const pLng = Number(p.longitude);
    if (pLat < minLat || pLat > maxLat || pLng < minLng || pLng > maxLng) continue;
    const dist = Math.round(haversineMeters(lat, lng, pLat, pLng));
    if (dist <= radiusM) {
      matches.push({
        id: p.id,
        name: p.name,
        longitude: pLng,
        latitude: pLat,
        distance_m: dist,
      });
    }
  }

  return matches.sort((a, b) => a.distance_m - b.distance_m).slice(0, maxCount);
}

export async function findSigunguFallbackFromCatalog(
  sigungu: string,
  excludeId: string,
  maxCount = 5
): Promise<NearbyPharmacy[]> {
  const catalog = await getPharmacyCatalog();
  const out: NearbyPharmacy[] = [];
  for (const p of catalog.activeList) {
    if (p.id === excludeId) continue;
    if (p.sigungu !== sigungu) continue;
    out.push({
      id: p.id,
      name: p.name,
      longitude: Number(p.longitude ?? 0),
      latitude: Number(p.latitude ?? 0),
      distance_m: 0,
    });
    if (out.length >= maxCount) break;
  }
  return out;
}
