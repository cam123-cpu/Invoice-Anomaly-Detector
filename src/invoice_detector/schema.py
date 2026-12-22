"""Database schema for SQLite (local, single server) and PostgreSQL (production).

Every table carries org_id. On PostgreSQL, row-level security (RLS) makes the database
itself refuse to return or accept another company's rows, even if application code
forgets a WHERE clause.
"""

APP_ROLE = "invoice_app"  # the limited role the web server connects as

_TABLES = """
CREATE TABLE IF NOT EXISTS orgs (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  approval_threshold {REAL} NOT NULL DEFAULT 10000 CHECK (approval_threshold > 0),
  require_2fa INTEGER NOT NULL DEFAULT 0,
  ai_extraction INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS users (
  username TEXT PRIMARY KEY,
  org_id TEXT NOT NULL REFERENCES orgs(id),
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('admin', 'accountant', 'auditor')),
  totp_secret TEXT,
  totp_enabled INTEGER NOT NULL DEFAULT 0,
  totp_last_step INTEGER,
  recovery_codes TEXT,
  session_epoch INTEGER NOT NULL DEFAULT 0,   -- raised on sign-out: every earlier session ends
  disabled INTEGER NOT NULL DEFAULT 0         -- access removed (the record stays, for the audit trail)
);
CREATE TABLE IF NOT EXISTS invoices (
  org_id TEXT NOT NULL REFERENCES orgs(id),
  id TEXT NOT NULL,
  vendor TEXT NOT NULL,
  amount {REAL} NOT NULL CHECK (amount > 0),
  invoice_date TEXT NOT NULL,
  bank_enc TEXT,
  bank_idx TEXT,
  created_by TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'invoice' CHECK (kind IN ('invoice', 'credit')),  -- credit note: amount stays positive
  reference TEXT CHECK (reference IS NULL OR length(reference) <= 64),         -- credit note: the invoice it names
  PRIMARY KEY (org_id, id)
);
CREATE TABLE IF NOT EXISTS anomalies (
  org_id TEXT NOT NULL,
  invoice_id TEXT NOT NULL,
  rule TEXT NOT NULL,
  severity TEXT NOT NULL,
  detail TEXT NOT NULL,
  PRIMARY KEY (org_id, invoice_id, rule),
  FOREIGN KEY (org_id, invoice_id) REFERENCES invoices(org_id, id)
);
CREATE TABLE IF NOT EXISTS reviews (
  org_id TEXT NOT NULL,
  invoice_id TEXT NOT NULL,
  verdict TEXT NOT NULL CHECK (verdict IN ('confirmed', 'dismissed')),
  action TEXT CHECK (action IN ('pay', 'hold', 'do_not_pay')),
  note TEXT,
  rules TEXT NOT NULL,
  reviewer TEXT NOT NULL,
  reviewed_at TEXT NOT NULL,
  deciding_rule TEXT,              -- the rule the decision was about (what learning counts)
  approved_by TEXT,                -- second sign-off when releasing a large flagged invoice
  approved_at TEXT,
  PRIMARY KEY (org_id, invoice_id),
  FOREIGN KEY (org_id, invoice_id) REFERENCES invoices(org_id, id)
);
-- Invoices read from documents (PDF, Excel form, scan). The file itself is never stored:
-- only its fingerprint (so the same file can't be imported twice), how it was read, any
-- arithmetic problem printed on it, and which fields a person corrected.
CREATE TABLE IF NOT EXISTS documents (
  org_id TEXT NOT NULL REFERENCES orgs(id),
  sha256 TEXT NOT NULL,
  filename TEXT NOT NULL,
  method TEXT NOT NULL,
  invoice_id TEXT NOT NULL,
  totals_issue TEXT,
  corrections TEXT NOT NULL DEFAULT '{}',
  uploaded_by TEXT NOT NULL,
  uploaded_at TEXT NOT NULL,
  PRIMARY KEY (org_id, sha256),
  FOREIGN KEY (org_id, invoice_id) REFERENCES invoices(org_id, id)
);
-- Attempt counters for rate limits (sign-in, codes, resets, heavy work). In the database
-- rather than in each server's memory, so every server shares one count: five wrong
-- passwords are five, whichever servers they landed on. Keys are hashes: no usernames or
-- addresses are stored.
-- Payments made (or credit notes applied). A fact about an invoice, recorded beside it:
-- the invoice row itself is never edited. Undoing a mistaken entry deletes it (audited).
CREATE TABLE IF NOT EXISTS payments (
  org_id TEXT NOT NULL,
  invoice_id TEXT NOT NULL,
  paid_at TEXT NOT NULL,
  paid_by TEXT NOT NULL,
  reference TEXT CHECK (reference IS NULL OR length(reference) <= 120),
  PRIMARY KEY (org_id, invoice_id),
  FOREIGN KEY (org_id, invoice_id) REFERENCES invoices(org_id, id)
);
-- Invoices a detection run has looked at. "No flags" only means "nothing wrong" for these: an
-- invoice nobody has checked yet must not be shown as ready to pay.
CREATE TABLE IF NOT EXISTS checked_invoices (
  org_id TEXT NOT NULL,
  invoice_id TEXT NOT NULL,
  checked_at TEXT NOT NULL,
  PRIMARY KEY (org_id, invoice_id),
  FOREIGN KEY (org_id, invoice_id) REFERENCES invoices(org_id, id)
);
-- What reviewers taught the document reader: for this vendor, this field is printed next
-- to this label. hits: a person corrected a field to the value beside it; misses: a value
-- read from it was corrected away. Used while hits > misses.
CREATE TABLE IF NOT EXISTS reading_hints (
  org_id TEXT NOT NULL REFERENCES orgs(id),
  vendor TEXT NOT NULL CHECK (length(vendor) <= 120),
  field TEXT NOT NULL CHECK (field IN ('id', 'date', 'amount')),
  label TEXT NOT NULL CHECK (length(label) <= 60),
  hits INTEGER NOT NULL DEFAULT 0,
  misses INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (org_id, vendor, field, label)
);
CREATE TABLE IF NOT EXISTS rate_limits (
  key TEXT PRIMARY KEY,
  failures INTEGER NOT NULL,
  window_start BIGINT NOT NULL,
  locked_until BIGINT NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
  id {AUTO_ID},
  org_id TEXT NOT NULL REFERENCES orgs(id),
  at TEXT NOT NULL,
  username TEXT NOT NULL,
  action TEXT NOT NULL,
  detail TEXT NOT NULL
);
"""

SQLITE_SCHEMA = (_TABLES.replace("{REAL}", "REAL")
                 .replace("{AUTO_ID}", "INTEGER PRIMARY KEY AUTOINCREMENT"))

POSTGRES_TABLES = (_TABLES.replace("{REAL}", "DOUBLE PRECISION")
                   .replace("{AUTO_ID}", "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY"))

# Columns added after the first release. Each entry: (table, column, definition).
# Databases created by older versions get them on start-up (SQLite) or `migrate` (PostgreSQL).
ADDED_COLUMNS = [
    ("reviews", "action", "TEXT CHECK (action IN ('pay', 'hold', 'do_not_pay'))"),
    ("reviews", "note", "TEXT"),
    ("orgs", "require_2fa", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "totp_secret", "TEXT"),
    ("users", "totp_enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "totp_last_step", "INTEGER"),
    ("users", "recovery_codes", "TEXT"),
    ("orgs", "ai_extraction", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "session_epoch", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "disabled", "INTEGER NOT NULL DEFAULT 0"),
    ("invoices", "kind", "TEXT NOT NULL DEFAULT 'invoice'"),
    ("invoices", "reference", "TEXT"),
    ("reviews", "deciding_rule", "TEXT"),
    ("reviews", "approved_by", "TEXT"),
    ("reviews", "approved_at", "TEXT"),
    ("invoices", "bank_check", "TEXT"),   # what is wrong with the account as written (a bad IBAN), if anything
    ("orgs", "sso_domains", "TEXT"),      # email domains allowed to sign in with SSO (set by the operator)
]

# Usernames are unique whatever their capitals: sign-in matches them that way, so "Alice" and
# "alice" as two accounts would let sign-in pick either. Applied after the tables exist; a
# database that already holds such a pair keeps working (the app refuses new pairs) and the
# start-up log says which name to fix.
USERNAME_INDEX = "CREATE UNIQUE INDEX IF NOT EXISTS users_username_any_case ON users (lower(username))"

# Idempotent: safe to run on every deploy.
POSTGRES_SECURITY = """
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'invoice_app') THEN
    CREATE ROLE invoice_app LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
  END IF;
END $$;

-- The current company, set by the app at the start of every transaction.
CREATE OR REPLACE FUNCTION app_org_id() RETURNS text
LANGUAGE sql STABLE AS $$ SELECT nullif(current_setting('app.org_id', true), '') $$;

-- Login must find a user before the company is known. This one narrow function
-- runs with the owner's rights; nothing else can read across companies. It returns
-- only what deciding "password OK? second factor needed?" requires.
DROP FUNCTION IF EXISTS auth_lookup(text);
CREATE FUNCTION auth_lookup(p_username text)
RETURNS TABLE (username text, password_hash text, role text, org_id text, totp_enabled integer,
               session_epoch integer, disabled integer)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT u.username, u.password_hash, u.role, u.org_id, u.totp_enabled, u.session_epoch, u.disabled FROM users u
  WHERE lower(u.username) = lower(p_username) ORDER BY u.username LIMIT 1
$$;
REVOKE ALL ON FUNCTION auth_lookup(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION auth_lookup(text) TO invoice_app;
GRANT EXECUTE ON FUNCTION app_org_id() TO invoice_app;

-- Least privilege: the app cannot create companies, cannot edit or delete invoices,
-- and cannot change or delete audit records.
REVOKE ALL ON orgs, users, invoices, anomalies, reviews, audit_log, meta, documents, rate_limits, reading_hints,
  payments, checked_invoices
  FROM PUBLIC, invoice_app;
GRANT SELECT ON orgs TO invoice_app;
GRANT UPDATE (approval_threshold, require_2fa, ai_extraction) ON orgs TO invoice_app;
GRANT SELECT, INSERT ON documents TO invoice_app;  -- a record of what was imported: never edited
GRANT SELECT, INSERT, UPDATE, DELETE ON rate_limits TO invoice_app;
GRANT SELECT, INSERT, UPDATE ON reading_hints TO invoice_app;
GRANT SELECT, INSERT, DELETE ON payments TO invoice_app;
GRANT SELECT, INSERT ON checked_invoices TO invoice_app;
GRANT SELECT, INSERT ON users TO invoice_app;
GRANT UPDATE (password_hash, totp_secret, totp_enabled, totp_last_step, recovery_codes, session_epoch, disabled)
  ON users TO invoice_app;
GRANT SELECT, INSERT ON meta TO invoice_app;  -- holds only the encryption-key check and the bank-index version
GRANT SELECT, INSERT ON invoices TO invoice_app;
GRANT SELECT, INSERT, DELETE ON anomalies TO invoice_app;
GRANT SELECT, INSERT, UPDATE ON reviews TO invoice_app;
GRANT SELECT, INSERT ON audit_log TO invoice_app;

ALTER TABLE orgs      ENABLE ROW LEVEL SECURITY;
ALTER TABLE users     ENABLE ROW LEVEL SECURITY;
ALTER TABLE invoices  ENABLE ROW LEVEL SECURITY;
ALTER TABLE anomalies ENABLE ROW LEVEL SECURITY;
ALTER TABLE reviews   ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE reading_hints ENABLE ROW LEVEL SECURITY;
ALTER TABLE payments ENABLE ROW LEVEL SECURITY;
ALTER TABLE checked_invoices ENABLE ROW LEVEL SECURITY;
-- With RLS on, a row is visible or writable only if a policy allows it. With no
-- company set, app_org_id() is NULL, nothing matches, and every table looks empty.

DROP POLICY IF EXISTS tenant_isolation ON orgs;
CREATE POLICY tenant_isolation ON orgs
  USING (id = app_org_id()) WITH CHECK (id = app_org_id());
DROP POLICY IF EXISTS tenant_isolation ON users;
CREATE POLICY tenant_isolation ON users
  USING (org_id = app_org_id()) WITH CHECK (org_id = app_org_id());
DROP POLICY IF EXISTS tenant_isolation ON invoices;
CREATE POLICY tenant_isolation ON invoices
  USING (org_id = app_org_id()) WITH CHECK (org_id = app_org_id());
DROP POLICY IF EXISTS tenant_isolation ON anomalies;
CREATE POLICY tenant_isolation ON anomalies
  USING (org_id = app_org_id()) WITH CHECK (org_id = app_org_id());
DROP POLICY IF EXISTS tenant_isolation ON reviews;
CREATE POLICY tenant_isolation ON reviews
  USING (org_id = app_org_id()) WITH CHECK (org_id = app_org_id());
DROP POLICY IF EXISTS tenant_isolation ON documents;
CREATE POLICY tenant_isolation ON documents
  USING (org_id = app_org_id()) WITH CHECK (org_id = app_org_id());
DROP POLICY IF EXISTS tenant_isolation ON payments;
CREATE POLICY tenant_isolation ON payments
  USING (org_id = app_org_id()) WITH CHECK (org_id = app_org_id());
DROP POLICY IF EXISTS tenant_isolation ON checked_invoices;
CREATE POLICY tenant_isolation ON checked_invoices
  USING (org_id = app_org_id()) WITH CHECK (org_id = app_org_id());
DROP POLICY IF EXISTS tenant_isolation ON reading_hints;
CREATE POLICY tenant_isolation ON reading_hints
  USING (org_id = app_org_id()) WITH CHECK (org_id = app_org_id());
DROP POLICY IF EXISTS tenant_isolation ON audit_log;
CREATE POLICY tenant_isolation ON audit_log
  USING (org_id = app_org_id()) WITH CHECK (org_id = app_org_id());
"""
