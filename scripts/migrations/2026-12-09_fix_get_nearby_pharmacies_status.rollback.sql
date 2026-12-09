-- Rollback for 2026-12-09_fix_get_nearby_pharmacies_status.sql.
--
-- Prefer restoring the exact function definition captured via pg_get_functiondef()
-- prior to applying the migration. If no snapshot was captured, this restores the
-- legacy '영업중' business_status filter with the same signature and search_path.

CREATE OR REPLACE FUNCTION public.get_nearby_pharmacies(
  lng double precision,
  lat double precision,
  radius_m integer DEFAULT 1000,
  exclude_id text DEFAULT NULL,
  max_count integer DEFAULT 10
)
RETURNS TABLE (
  id text,
  name text,
  longitude double precision,
  latitude double precision,
  distance_m double precision
)
LANGUAGE sql
STABLE
SET search_path = public, extensions
AS $$
  SELECT
    p.id,
    p.name,
    p.longitude,
    p.latitude,
    ST_Distance(
      p.location,
      ST_SetSRID(ST_MakePoint(lng, lat), 4326)::geography
    ) AS distance_m
  FROM public.pharmacies AS p
  WHERE p.business_status = '영업중'
    AND p.location IS NOT NULL
    AND ST_DWithin(
      p.location,
      ST_SetSRID(ST_MakePoint(lng, lat), 4326)::geography,
      radius_m
    )
    AND (exclude_id IS NULL OR p.id <> exclude_id)
  ORDER BY distance_m ASC
  LIMIT max_count;
$$;

GRANT EXECUTE ON FUNCTION public.get_nearby_pharmacies(
  double precision,
  double precision,
  integer,
  text,
  integer
) TO anon, authenticated;
