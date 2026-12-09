-- Fix public.get_nearby_pharmacies business_status filter.
--
-- Measured production distribution in public.pharmacies (2026-12-09, total 26,556):
--   business_status = '영업/정상' (business_status_code = '01'): 25,931
--   business_status = '폐업'      (business_status_code = '03'): 625
--   business_status = '영업중'                                 : 0
--
-- Because the initial schema defaulted business_status to '영업중' while MOIS/LOCALDATA
-- sync stores '영업/정상', filtering only '영업중' caused get_nearby_pharmacies() to
-- return 0 rows and fall back to same-sigungu queries without distances.
--
-- BEFORE APPLYING (recommended backup check in Supabase SQL Editor):
--   SELECT pg_get_functiondef(p.oid)
--   FROM pg_proc p
--   JOIN pg_namespace n ON n.oid = p.pronamespace
--   WHERE n.nspname = 'public' AND p.proname = 'get_nearby_pharmacies';
--
-- Note: If the existing function's RETURNS TABLE column list differs from
-- (id text, name text, longitude double precision, latitude double precision, distance_m double precision),
-- PostgreSQL will reject CREATE OR REPLACE FUNCTION with a return-type mismatch;
-- in that case inspect the backup definition first and run DROP FUNCTION before recreating.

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
  WHERE p.business_status IN ('영업/정상', '영업중')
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
