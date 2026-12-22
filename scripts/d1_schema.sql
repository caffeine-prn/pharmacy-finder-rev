-- Pharmacy Finder: Cloudflare D1 (SQLite) Schema

CREATE TABLE IF NOT EXISTS pharmacies (
  id TEXT PRIMARY KEY,
  ykiho TEXT UNIQUE,
  name TEXT NOT NULL,
  category TEXT,
  sido TEXT,
  sigungu TEXT,
  address TEXT,
  road_address TEXT,
  phone TEXT,
  open_date TEXT,
  mois_license_date TEXT,
  mois_closed_date TEXT,
  mois_detail_status_code TEXT,
  mois_detail_status_name TEXT,
  mois_data_updated_at TEXT,
  hira_open_date TEXT,
  hira_last_event_type TEXT,
  hira_last_event_date TEXT,
  hira_staff_fetched_at TEXT,
  hira_staff_total_count INTEGER,
  longitude REAL,
  latitude REAL,
  business_status TEXT DEFAULT '영업중',
  business_status_code TEXT,
  has_ykiho INTEGER DEFAULT 0,
  is_animal_pharmacy INTEGER DEFAULT 0,
  is_herbal_pharmacy INTEGER DEFAULT 0,
  is_cross_employed INTEGER DEFAULT 0,
  pharmacist_count INTEGER DEFAULT 0,
  herbal_pharmacist_count INTEGER DEFAULT 0,
  hours_mon TEXT,
  hours_tue TEXT,
  hours_wed TEXT,
  hours_thu TEXT,
  hours_fri TEXT,
  hours_sat TEXT,
  hours_sun TEXT,
  hours_hol TEXT,
  localdata_id TEXT,
  nmc_id TEXT,
  source TEXT,
  created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_pharmacies_active_name ON pharmacies (business_status, mois_closed_date, name);
CREATE INDEX IF NOT EXISTS idx_pharmacies_sido_sigungu ON pharmacies (sido, sigungu);
CREATE INDEX IF NOT EXISTS idx_pharmacies_lat_lng ON pharmacies (latitude, longitude);
CREATE INDEX IF NOT EXISTS idx_pharmacies_ykiho ON pharmacies (ykiho);
CREATE INDEX IF NOT EXISTS idx_pharmacies_herbal ON pharmacies (is_herbal_pharmacy);
CREATE INDEX IF NOT EXISTS idx_pharmacies_animal ON pharmacies (is_animal_pharmacy);
CREATE INDEX IF NOT EXISTS idx_pharmacies_cross ON pharmacies (is_cross_employed);
CREATE INDEX IF NOT EXISTS idx_pharmacies_has_ykiho ON pharmacies (has_ykiho);
CREATE INDEX IF NOT EXISTS idx_pharmacies_open_date ON pharmacies (open_date);

CREATE TABLE IF NOT EXISTS pharmacy_staff (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ykiho TEXT NOT NULL,
  pharmacy_name TEXT,
  staff_type_code TEXT,
  staff_type_name TEXT,
  staff_count INTEGER,
  data_period TEXT,
  updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  UNIQUE (ykiho, staff_type_code)
);

CREATE INDEX IF NOT EXISTS idx_pharmacy_staff_ykiho ON pharmacy_staff (ykiho);
CREATE INDEX IF NOT EXISTS idx_pharmacy_staff_period ON pharmacy_staff (data_period);

CREATE TABLE IF NOT EXISTS hira_staff_lookup_raw (
  ykiho TEXT NOT NULL,
  staff_type_code TEXT NOT NULL,
  staff_type_name TEXT,
  staff_count INTEGER,
  pharmacy_name TEXT,
  raw TEXT NOT NULL,
  fetched_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  PRIMARY KEY (ykiho, staff_type_code)
);

CREATE INDEX IF NOT EXISTS idx_hira_staff_lookup_ykiho ON hira_staff_lookup_raw (ykiho);

CREATE TABLE IF NOT EXISTS hira_opclo_raw (
  ykiho TEXT NOT NULL,
  event_type TEXT NOT NULL,
  event_date TEXT NOT NULL,
  name TEXT,
  category TEXT,
  sido TEXT,
  sido_code TEXT,
  address TEXT,
  phone TEXT,
  crtr_ym TEXT,
  raw TEXT NOT NULL,
  fetched_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  PRIMARY KEY (ykiho, event_type, event_date)
);

CREATE INDEX IF NOT EXISTS idx_hira_opclo_event_type ON hira_opclo_raw (event_type);
CREATE INDEX IF NOT EXISTS idx_hira_opclo_event_date ON hira_opclo_raw (event_date);

CREATE TABLE IF NOT EXISTS pharmacy_changelog (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  pharmacy_id TEXT,
  pharmacy_name TEXT,
  event_type TEXT NOT NULL,
  details TEXT,
  detected_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_pharmacy_changelog_type_detected ON pharmacy_changelog (event_type, detected_at);
CREATE INDEX IF NOT EXISTS idx_pharmacy_changelog_pharmacy ON pharmacy_changelog (pharmacy_id);

CREATE TABLE IF NOT EXISTS pharmacy_staff_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  pharmacy_id TEXT,
  ykiho TEXT NOT NULL,
  pharmacy_name TEXT,
  prev_pharmacist_count INTEGER NOT NULL,
  new_pharmacist_count INTEGER NOT NULL,
  prev_herbal_pharmacist_count INTEGER NOT NULL,
  new_herbal_pharmacist_count INTEGER NOT NULL,
  source TEXT NOT NULL DEFAULT 'hira_staff_lookup',
  observed_at TEXT NOT NULL,
  UNIQUE (ykiho, observed_at, new_pharmacist_count, new_herbal_pharmacist_count)
);

CREATE INDEX IF NOT EXISTS idx_pharmacy_staff_history_ykiho_observed
  ON pharmacy_staff_history (ykiho, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_pharmacy_staff_history_pharmacy_observed
  ON pharmacy_staff_history (pharmacy_id, observed_at DESC);

CREATE TABLE IF NOT EXISTS data_freshness (
  source TEXT PRIMARY KEY,
  last_sync TEXT,
  data_date TEXT,
  record_count INTEGER,
  notes TEXT
);

CREATE TABLE IF NOT EXISTS sync_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sync_type TEXT,
  started_at TEXT,
  completed_at TEXT,
  status TEXT,
  pharmacy_count INTEGER,
  animal_count INTEGER,
  staff_count INTEGER,
  errors TEXT,
  metadata TEXT,
  new_pharmacies INTEGER,
  closed_pharmacies INTEGER,
  changed_pharmacies INTEGER
);

CREATE INDEX IF NOT EXISTS idx_sync_log_started_at ON sync_log (started_at DESC);

CREATE TABLE IF NOT EXISTS analytics_events (
  id TEXT PRIMARY KEY,
  event_name TEXT NOT NULL,
  session_id TEXT,
  pharmacy_id TEXT,
  view_name TEXT,
  path TEXT,
  referrer TEXT,
  device_type TEXT,
  country TEXT,
  metadata TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_analytics_events_created_at ON analytics_events (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_analytics_events_name_created ON analytics_events (event_name, created_at DESC);

CREATE TABLE IF NOT EXISTS pharmacy_badge_reports (
  id TEXT PRIMARY KEY,
  pharmacy_id TEXT NOT NULL,
  badge_type TEXT NOT NULL,
  report_status TEXT NOT NULL DEFAULT 'pending',
  evidence_type TEXT NOT NULL DEFAULT 'other',
  description TEXT NOT NULL,
  reporter_contact TEXT,
  reporter_ip_hash TEXT,
  user_agent TEXT,
  admin_note TEXT,
  reviewed_at TEXT,
  reviewed_by TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_badge_reports_status_created ON pharmacy_badge_reports (report_status, created_at DESC);

CREATE TABLE IF NOT EXISTS pharmacy_badge_assertions (
  id TEXT PRIMARY KEY,
  pharmacy_id TEXT NOT NULL,
  badge_type TEXT NOT NULL,
  assertion_status TEXT NOT NULL DEFAULT 'published',
  confidence TEXT NOT NULL DEFAULT 'admin_reviewed',
  label TEXT NOT NULL,
  public_note TEXT NOT NULL,
  evidence_summary TEXT,
  report_count INTEGER NOT NULL DEFAULT 0,
  first_reported_at TEXT,
  confirmed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  expires_at TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  UNIQUE (pharmacy_id, badge_type)
);

CREATE INDEX IF NOT EXISTS idx_badge_assertions_status ON pharmacy_badge_assertions (assertion_status, badge_type);
CREATE INDEX IF NOT EXISTS idx_badge_assertions_pharmacy ON pharmacy_badge_assertions (pharmacy_id);

CREATE TABLE IF NOT EXISTS admin_users (
  id TEXT PRIMARY KEY,
  user_id TEXT UNIQUE,
  email TEXT NOT NULL UNIQUE,
  role TEXT NOT NULL DEFAULT 'reviewer',
  status TEXT NOT NULL DEFAULT 'active',
  display_name TEXT,
  invited_by TEXT,
  last_seen_at TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS admin_audit_log (
  id TEXT PRIMARY KEY,
  admin_user_id TEXT,
  admin_email TEXT,
  action TEXT NOT NULL,
  target_type TEXT NOT NULL,
  target_id TEXT,
  metadata TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_admin_audit_log_created_at ON admin_audit_log (created_at DESC);
