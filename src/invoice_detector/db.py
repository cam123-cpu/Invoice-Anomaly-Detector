"""Multi-company storage on SQLite or PostgreSQL.

- Every query is parameterized, and every query is scoped to one org_id.
- On PostgreSQL each transaction also sets `app.org_id`, and row-level security
  (see schema.py) enforces the same boundary inside the database.
- Identifiers (sort columns) go through an allow-list.

This uses one connection guarded by a lock, which is fine for a small deployment.
Use a connection pool (e.g. psycopg_pool) when you need more throughput.
"""
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from .config import Settings
from .controls import needs_second_approval
from .crypto import Vault
from .detection import Anomaly, Invoice, _vendor_key
from .decisions import ACTIONS, deciding_rule, suggested_action
from .schema import ADDED_COLUMNS, POSTGRES_SECURITY, POSTGRES_TABLES, SQLITE_SCHEMA, USERNAME_INDEX
from .security import RateLimitError, hash_password

SORTABLE = {"id", "vendor", "amount", "invoice_date"}  # column names can't be parameters
ROLES = ("admin", "accountant", "auditor")
VERDICTS = ("confirmed", "dismissed")


class FlagsChanged(Exception):
    """Detection changed these invoices' flags after their payment decision was read."""

    def __init__(self, invoice_ids: list[str]):
        super().__init__(", ".join(invoice_ids))
        self.invoice_ids = invoice_ids


class Conflict(Exception):
    """A uniqueness, foreign-key or check constraint was violated."""


# For display and totals a credit note counts as a negative amount (it reduces what is
# owed); in the table its amount is positive and its kind says what it is.
SIGNED_AMOUNT = "CASE WHEN kind = 'credit' THEN -amount ELSE amount END AS amount, kind, reference"


class KeyMismatch(RuntimeError):
    """The encryption keys in the settings are not the ones this database was written with."""


KEPT_FLAG = " (a later run no longer finds this; kept until someone reviews it)"
SSO_ONLY = "!sso"  # stored instead of a password hash: this user signs in with single sign-on only
SECURITY_FIELDS = ("totp_secret", "totp_enabled", "totp_last_step", "recovery_codes")


def normalize_account(value: str) -> str:
    """A bank account as the blind index sees it: letters and digits only, upper case.
    "GB33-BUKB-2020-1555-5555-55", "gb33 bukb 2020 1555 5555 55" and "GB33BUKB20201555555555"
    are one account, so the shared-account and new-account checks can't be dodged with
    dashes, dots or spaces. Changing this changes every stored index: see
    Database.reindex_bank_accounts."""
    return re.sub(r"[^A-Z0-9]", "", unicodedata.normalize("NFKC", value).upper())


# IBAN length for each country that uses IBANs (the ISO 13616 registry).
IBAN_LENGTHS = {
    "AD": 24, "AE": 23, "AL": 28, "AT": 20, "AZ": 28, "BA": 20, "BE": 16, "BG": 22, "BH": 22, "BI": 27,
    "BR": 29, "BY": 28, "CH": 21, "CR": 22, "CY": 28, "CZ": 24, "DE": 22, "DJ": 27, "DK": 18, "DO": 28,
    "EE": 20, "EG": 29, "ES": 24, "FI": 18, "FK": 18, "FO": 18, "FR": 27, "GB": 22, "GE": 22, "GI": 23,
    "GL": 18, "GR": 27, "GT": 28, "HR": 21, "HU": 28, "IE": 22, "IL": 23, "IQ": 23, "IS": 26, "IT": 27,
    "JO": 30, "KW": 30, "KZ": 20, "LB": 28, "LC": 32, "LI": 21, "LT": 20, "LU": 20, "LV": 21, "LY": 25,
    "MC": 27, "MD": 24, "ME": 22, "MK": 19, "MN": 20, "MR": 27, "MT": 31, "MU": 30, "NI": 28, "NL": 18,
    "NO": 15, "OM": 23, "PK": 24, "PL": 28, "PS": 29, "PT": 25, "QA": 29, "RO": 24, "RS": 22, "RU": 33,
    "SA": 24, "SC": 31, "SD": 18, "SE": 24, "SI": 19, "SK": 24, "SM": 27, "SO": 23, "ST": 25, "SV": 28,
    "TL": 23, "TN": 24, "TR": 26, "UA": 29, "VA": 22, "VG": 24, "XK": 20, "YE": 30,
}


def bank_account_problem(value: str | None) -> str | None:
    """What is wrong with an account written as an IBAN, or None.

    Only a value that starts like an IBAN of a country that uses them (two letters, two
    digits) is checked; other account formats (US, Canadian, Australian...) are accepted
    as they are. The message never contains the account itself."""
    s = normalize_account(value or "")
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]+", s) or s[:2] not in IBAN_LENGTHS:
        return None
    if len(s) != IBAN_LENGTHS[s[:2]]:
        return (f"the bank account is written as a {s[:2]} IBAN but has {len(s)} characters, "
                f"not {IBAN_LENGTHS[s[:2]]}: mistyped or altered")
    if int("".join(str(int(c, 36)) for c in s[4:] + s[:4])) % 97 != 1:
        return f"the bank account is written as a {s[:2]} IBAN but its check digits are wrong: mistyped or altered"
    return None


BANK_INDEX_VERSION = "2"   # 2: indexes ignore punctuation, and bank_check is filled in


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _log_same_name_twice() -> None:
    import logging
    logging.getLogger("invoice_detector").warning(
        "Two accounts have the same username in different capitals. Rename one "
        "(create the right one and remove access from the other); "
        "new accounts like that are refused.")


class Database:
    def __init__(self, url: str, keys: dict[int, bytes], index_key: bytes):
        self._keys, self._index_key = keys, index_key
        self._vaults: dict[str, Vault] = {}
        self._lock = threading.RLock()
        self.is_postgres = url.startswith(("postgres://", "postgresql://"))
        if self.is_postgres:
            import psycopg
            from psycopg.rows import dict_row
            self._integrity_error = psycopg.IntegrityError
            self.conn = psycopg.connect(url, autocommit=True, row_factory=dict_row)
        else:
            self._integrity_error = sqlite3.IntegrityError
            self.conn = sqlite3.connect(url, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys = ON")
            self._check_not_old_format()
            self.conn.executescript(SQLITE_SCHEMA)
            self._add_missing_columns()
            try:
                self.conn.execute(USERNAME_INDEX)
            except sqlite3.IntegrityError:
                _log_same_name_twice()

    @classmethod
    def from_settings(cls, settings: Settings, admin: bool = False) -> "Database":
        """admin=True uses the owner connection (CLI: migrate, create companies).
        The web server always uses the limited app role."""
        url = settings.database_url or settings.db_path
        if admin and settings.database_admin_url:
            url = settings.database_admin_url
        return cls(url, settings.encryption_keys, settings.index_key)

    def _check_not_old_format(self) -> None:
        cols = [r["name"] for r in self.conn.execute("PRAGMA table_info(invoices)")]
        if cols and "org_id" not in cols:
            self.conn.close()
            raise RuntimeError("This database file is from an older version without companies. "
                               "Delete it (or set DB_PATH to a new file) and load your data again.")

    def _add_missing_columns(self) -> None:
        """Upgrade a SQLite file made by an older version: add any newer columns."""
        for table, column, definition in ADDED_COLUMNS:
            existing = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def migrate(self) -> None:
        """PostgreSQL only: create tables, the app role, grants and RLS policies.
        Run with the owner connection. If APP_DB_PASSWORD is set, it becomes the
        app role's password."""
        if not self.is_postgres:
            return
        from psycopg import sql
        with self._lock, self.conn.transaction():
            # Several servers may start at once and all run migrate: one at a time, please.
            self.conn.execute("SELECT pg_advisory_xact_lock(7272740001)")
            self.conn.execute(POSTGRES_TABLES)
            for table, column, definition in ADDED_COLUMNS:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {definition}")
            self.conn.execute("SAVEPOINT username_index")
            try:
                self.conn.execute(USERNAME_INDEX)
                self.conn.execute("RELEASE SAVEPOINT username_index")
            except self._integrity_error:
                self.conn.execute("ROLLBACK TO SAVEPOINT username_index")
                _log_same_name_twice()
            self.conn.execute(POSTGRES_SECURITY)
            from .config import env
            password = env("APP_DB_PASSWORD")
            if password:
                self.conn.execute(sql.SQL("ALTER ROLE invoice_app PASSWORD {}").format(
                    sql.Literal(password)))

    def limiter(self, name: str, max_attempts: int = 5, window: int = 900, lockout: int = 900) -> "DbRateLimiter":
        """A rate limiter whose counts live in this database, shared by every server."""
        return DbRateLimiter(self, name, max_attempts, window, lockout)

    # ----- plumbing -----
    @contextmanager
    def _tx(self, org_id: str | None = None):
        """One transaction, scoped to one company. Yields run(sql, params) -> list[dict]."""
        def run(query: str, params: tuple = ()) -> list[dict]:
            cur = self.conn.execute(query.replace("?", "%s") if self.is_postgres else query, params)
            return [dict(r) for r in cur.fetchall()] if cur.description else []

        with self._lock:
            try:
                if self.is_postgres:
                    with self.conn.transaction():
                        # is_local=true: the setting ends with the transaction, so one
                        # request's company can never leak into the next.
                        self.conn.execute("SELECT set_config('app.org_id', %s, true)", (org_id or "",))
                        yield run
                else:
                    with self.conn:
                        yield run
            except self._integrity_error as exc:
                raise Conflict(str(exc)) from exc

    def _execute(self, query: str, params: tuple = ()):
        """Run one statement inside an open _tx() and return the cursor (for rowcount)."""
        return self.conn.execute(query.replace("?", "%s") if self.is_postgres else query, params)

    def check_keys(self) -> None:
        """Refuse to run with the wrong encryption keys. A mix-up (a lost .env, a restored
        backup with new keys) would otherwise make bank details unreadable or, worse, write
        new data that the real keys can't read. The first run records a check value; later
        runs must be able to decrypt it. Existing encrypted data is tested too, where the
        connection is allowed to see it."""
        master = Vault(self._keys, self._index_key)
        with self._tx() as run:
            rows = run("SELECT value FROM meta WHERE key = ?", ("key_check",))
            if rows:
                stored = json.loads(rows[0]["value"])
                try:
                    ok = master.decrypt(stored["enc"], "meta:key_check") == "ok"
                except ValueError:
                    ok = False
                if not ok or stored.get("idx") != master.blind_index("index-check"):
                    raise KeyMismatch(
                        "The encryption keys don't match this database. Use the ENCRYPTION_KEYS and "
                        "INDEX_KEY it was created with (check your secrets manager or key backup).")
                return
            sample = run("SELECT org_id, id, bank_enc FROM invoices WHERE bank_enc IS NOT NULL LIMIT 1")
        if sample:
            row = sample[0]
            try:
                self.vault(row["org_id"]).decrypt(row["bank_enc"], f"invoices.bank:{row['org_id']}:{row['id']}")
            except ValueError:
                raise KeyMismatch("The encryption keys can't read the bank details already stored in "
                                  "this database. Use the keys it was created with.") from None
        value = json.dumps({"enc": master.encrypt("ok", "meta:key_check"),
                            "idx": master.blind_index("index-check")})
        with self._tx() as run:
            run("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING", ("key_check", value))

    def privilege_problem(self) -> str | None:
        """On PostgreSQL, why this connection is too powerful for the web server, or None.

        Company separation in the database (row-level security) does not apply to a superuser,
        a role with BYPASSRLS, or the role that owns the tables. A server started with the
        owner's address by mistake would quietly lose that protection, so it refuses instead."""
        if not self.is_postgres:
            return None
        row = self.conn.execute(
            "SELECT r.rolsuper AS sup, r.rolbypassrls AS bypass, "
            "       EXISTS (SELECT 1 FROM pg_tables t WHERE t.tablename = 'invoices' "
            "               AND t.tableowner = current_user) AS owns "
            "FROM pg_roles r WHERE r.rolname = current_user").fetchone()
        if row["sup"]:
            return "it is a superuser"
        if row["bypass"]:
            return "it can bypass row-level security"
        if row["owns"]:
            return "it owns the tables"
        return None

    def ping(self) -> bool:
        with self._tx() as run:
            return run("SELECT 1 AS ok")[0]["ok"] == 1

    def vault(self, org_id: str) -> Vault:
        if org_id not in self._vaults:
            self._vaults[org_id] = Vault.for_org(self._keys, self._index_key, org_id)
        return self._vaults[org_id]

    # ----- companies (owner connection on PostgreSQL) -----
    def create_org(self, name: str, approval_threshold: float = 10_000.0) -> str:
        org_id = uuid.uuid4().hex
        with self._tx() as run:
            run("INSERT INTO orgs (id, name, approval_threshold) VALUES (?, ?, ?)",
                (org_id, name, approval_threshold))
        return org_id

    def list_orgs(self) -> list[dict]:
        with self._tx() as run:
            return run("SELECT id, name, approval_threshold FROM orgs ORDER BY name")

    def org_id_by_name(self, name: str) -> str:
        with self._tx() as run:
            rows = run("SELECT id FROM orgs WHERE name = ?", (name,))
        if not rows:
            raise KeyError(name)
        return rows[0]["id"]

    # ----- company settings -----
    def get_org(self, org_id: str) -> dict:
        with self._tx(org_id) as run:
            rows = run("SELECT id, name, approval_threshold, require_2fa, ai_extraction, sso_domains FROM orgs "
                       "WHERE id = ?", (org_id,))
        if not rows:
            raise KeyError(org_id)
        org = rows[0]
        org["require_2fa"] = bool(org["require_2fa"])
        org["ai_extraction"] = bool(org["ai_extraction"])
        org["sso_domains"] = [d for d in (org["sso_domains"] or "").split(",") if d]
        return org

    def set_sso_domains(self, org_id: str, domains: str) -> list[str]:
        """Operator only (CLI, owner connection): the email domains whose people may sign in
        to this company with single sign-on. Empty allows any domain, as before."""
        cleaned = sorted({d.strip().lower().lstrip("@") for d in domains.split(",") if d.strip()})
        for d in cleaned:
            if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", d):
                raise ValueError(f"'{d}' is not an email domain (for example acme.com)")
        with self._tx(org_id) as run:
            run("UPDATE orgs SET sso_domains = ? WHERE id = ?", (",".join(cleaned) or None, org_id))
        return cleaned

    def set_org_settings(self, org_id: str, approval_threshold: float | None = None,
                         require_2fa: bool | None = None, ai_extraction: bool | None = None) -> None:
        with self._tx(org_id) as run:
            if ai_extraction is not None:
                run("UPDATE orgs SET ai_extraction = ? WHERE id = ?", (int(ai_extraction), org_id))
            if approval_threshold is not None:
                run("UPDATE orgs SET approval_threshold = ? WHERE id = ?", (approval_threshold, org_id))
            if require_2fa is not None:
                run("UPDATE orgs SET require_2fa = ? WHERE id = ?", (int(require_2fa), org_id))

    def set_approval_threshold(self, org_id: str, value: float) -> None:
        self.set_org_settings(org_id, approval_threshold=value)

    # ----- users -----
    def create_user(self, org_id: str, username: str, password: str | None, role: str) -> None:
        """password None makes a single-sign-on-only user (no password can ever match)."""
        with self._tx(org_id) as run:
            run("INSERT INTO users (username, org_id, password_hash, role) VALUES (?, ?, ?, ?)",
                (username, org_id, hash_password(password) if password else SSO_ONLY, role))

    def set_password(self, username: str, password: str, org_id: str | None = None) -> bool:
        """Replace a user's password. False if no such user (in this company, when given;
        the CLI's owner connection may leave the company out)."""
        with self._tx(org_id):
            if org_id is None:
                cur = self._execute("UPDATE users SET password_hash = ? WHERE username = ?",
                                    (hash_password(password), username))
            else:
                cur = self._execute("UPDATE users SET password_hash = ? WHERE username = ? AND org_id = ?",
                                    (hash_password(password), username, org_id))
            return cur.rowcount == 1

    def user_security(self, org_id: str, username: str) -> dict | None:
        """Password hash and two-factor state of one user in this company."""
        with self._tx(org_id) as run:
            rows = run("SELECT username, role, password_hash, totp_secret, totp_enabled, totp_last_step, "
                       "recovery_codes, session_epoch, disabled FROM users WHERE org_id = ? AND username = ?",
                       (org_id, username))
        if not rows:
            return None
        user = rows[0]
        user["totp_enabled"] = bool(user["totp_enabled"])
        user["disabled"] = bool(user["disabled"])
        user["recovery_codes"] = json.loads(user["recovery_codes"]) if user["recovery_codes"] else []
        return user

    def claim_totp_step(self, org_id: str, username: str, step: int) -> bool:
        """Mark a two-factor code's time-step as used, only if no code at or after it has
        been used. One statement, so two requests with the same code can't both succeed."""
        with self._tx(org_id):
            cur = self._execute("UPDATE users SET totp_last_step = ? WHERE org_id = ? AND username = ? "
                                "AND (totp_last_step IS NULL OR totp_last_step < ?)", (step, org_id, username, step))
            return cur.rowcount == 1

    def swap_recovery_codes(self, org_id: str, username: str, before: list[str], after: list[str]) -> bool:
        """Replace the stored recovery codes only if they are still what we read, so one
        recovery code can't be spent twice by two simultaneous requests."""
        with self._tx(org_id):
            cur = self._execute("UPDATE users SET recovery_codes = ? WHERE org_id = ? AND username = ? "
                                "AND recovery_codes = ?", (json.dumps(after), org_id, username, json.dumps(before)))
            return cur.rowcount == 1

    def end_sessions(self, org_id: str, username: str) -> None:
        """Sign this person out everywhere: tokens carry the epoch, so older ones stop working."""
        with self._tx(org_id):
            self._execute("UPDATE users SET session_epoch = session_epoch + 1 WHERE org_id = ? AND username = ?",
                          (org_id, username))

    def set_user_disabled(self, org_id: str, username: str, disabled: bool) -> bool:
        with self._tx(org_id):
            cur = self._execute("UPDATE users SET disabled = ?, session_epoch = session_epoch + 1 "
                                "WHERE org_id = ? AND username = ?", (int(disabled), org_id, username))
            return cur.rowcount == 1

    def active_admins(self, org_id: str) -> int:
        with self._tx(org_id) as run:
            return run("SELECT count(*) AS n FROM users WHERE org_id = ? AND role = 'admin' AND disabled = 0",
                       (org_id,))[0]["n"]

    def update_user_security(self, org_id: str, username: str, **fields) -> None:
        """Change two-factor fields. Only the allow-listed column names can be set."""
        unknown = set(fields) - set(SECURITY_FIELDS)
        if unknown:
            raise ValueError(f"Not a security field: {sorted(unknown)}")
        values = {k: (json.dumps(v) if k == "recovery_codes" and v is not None else
                      int(v) if k == "totp_enabled" else v) for k, v in fields.items()}
        assignments = ", ".join(f"{k} = ?" for k in values)  # names come from the allow-list
        with self._tx(org_id):
            self._execute(f"UPDATE users SET {assignments} WHERE org_id = ? AND username = ?",
                          (*values.values(), org_id, username))

    def auth_lookup(self, username: str) -> dict | None:
        """Used only by login, before the company is known."""
        with self._tx() as run:
            if self.is_postgres:
                rows = run("SELECT username, password_hash, role, org_id, totp_enabled, session_epoch, disabled "
                           "FROM auth_lookup(?)", (username,))
            else:  # case-insensitive, so Alice@Acme.com and alice@acme.com are the same person
                rows = run("SELECT username, password_hash, role, org_id, totp_enabled, session_epoch, disabled "
                           "FROM users WHERE lower(username) = lower(?) ORDER BY username LIMIT 1", (username,))
        if not rows:
            return None
        user = rows[0]
        user["totp_enabled"] = bool(user["totp_enabled"])
        user["disabled"] = bool(user["disabled"])
        return user

    def list_users(self, org_id: str) -> list[dict]:
        with self._tx(org_id) as run:
            rows = run("SELECT username, role, totp_enabled, password_hash, disabled FROM users WHERE org_id = ? "
                       "ORDER BY username", (org_id,))
        return [{"username": r["username"], "role": r["role"], "two_factor": bool(r["totp_enabled"]),
                 "sso_only": r["password_hash"] == SSO_ONLY, "disabled": bool(r["disabled"])} for r in rows]

    # ----- invoices -----
    def add_invoice(self, org_id: str, inv_id: str, vendor: str, amount: float,
                    invoice_date: str, bank_account: str | None, created_by: str, kind: str = "invoice",
                    reference: str | None = None) -> None:
        bank_enc = bank_idx = None
        if bank_account:
            vault = self.vault(org_id)
            bank_enc = vault.encrypt(bank_account, f"invoices.bank:{org_id}:{inv_id}")
            bank_idx = vault.blind_index(normalize_account(bank_account))
        with self._tx(org_id) as run:
            run("INSERT INTO invoices (org_id, id, vendor, amount, invoice_date, bank_enc, "
                "bank_idx, created_by, kind, reference, bank_check) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (org_id, inv_id, vendor, amount, invoice_date, bank_enc, bank_idx, created_by, kind,
                 _reference(kind, reference), bank_account_problem(bank_account)))

    def add_invoices(self, org_id: str, invoices: list[dict], created_by: str) -> list[str]:
        """Insert many invoices in one transaction. Returns the ids that were already
        stored (and so were skipped); everything else was added."""
        vault = self.vault(org_id)
        rows = []
        for inv in invoices:
            bank = inv.get("bank_account")
            rows.append((org_id, inv["id"], inv["vendor"], inv["amount"], inv["date"],
                         vault.encrypt(bank, f"invoices.bank:{org_id}:{inv['id']}") if bank else None,
                         vault.blind_index(normalize_account(bank)) if bank else None, created_by,
                         inv.get("kind") or "invoice", _reference(inv.get("kind"), inv.get("reference")),
                         bank_account_problem(bank)))
        existing = []
        query = ("INSERT INTO invoices (org_id, id, vendor, amount, invoice_date, bank_enc, bank_idx, "
                 "created_by, kind, reference, bank_check) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                 "ON CONFLICT (org_id, id) DO NOTHING")
        if self.is_postgres:
            query = query.replace("?", "%s")
        with self._tx(org_id):
            for row in rows:
                if self.conn.execute(query, row).rowcount == 0:
                    existing.append(row[1])
        return existing

    def get_invoices(self, org_id: str, ids: list[str]) -> dict[str, dict]:
        found: dict[str, dict] = {}
        ids = list(dict.fromkeys(ids))
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ", ".join("?" * len(chunk))
            with self._tx(org_id) as run:
                for r in run(f"SELECT id, vendor, {SIGNED_AMOUNT}, invoice_date FROM invoices "
                             f"WHERE org_id = ? AND id IN ({marks})", (org_id, *chunk)):
                    found[r["id"]] = r
        return found

    def count_invoices(self, org_id: str) -> int:
        with self._tx(org_id) as run:
            return run("SELECT count(*) AS n FROM invoices WHERE org_id = ?", (org_id,))[0]["n"]

    def last_audit(self, org_id: str, action: str) -> dict | None:
        with self._tx(org_id) as run:
            rows = run("SELECT at, username, detail FROM audit_log WHERE org_id = ? AND action = ? "
                       "ORDER BY id DESC LIMIT 1", (org_id, action))
        return rows[0] if rows else None

    def list_invoices(self, org_id: str, sort: str = "invoice_date", limit: int = 50) -> list[dict]:
        if sort not in SORTABLE:
            raise ValueError("Invalid sort column")
        limit = max(1, min(int(limit), 500))
        with self._tx(org_id) as run:  # bank details are never returned here
            return run(f"SELECT id, vendor, {SIGNED_AMOUNT}, invoice_date, "
                       "(SELECT p.paid_at FROM payments p WHERE p.org_id = invoices.org_id "
                       " AND p.invoice_id = invoices.id) AS paid_at FROM invoices "
                       f"WHERE org_id = ? ORDER BY {sort}, id LIMIT ?", (org_id, limit))

    def get_bank_account(self, org_id: str, inv_id: str) -> str | None:
        with self._tx(org_id) as run:
            rows = run("SELECT bank_enc FROM invoices WHERE org_id = ? AND id = ?", (org_id, inv_id))
        if not rows:
            raise KeyError(inv_id)
        enc = rows[0]["bank_enc"]
        return self.vault(org_id).decrypt(enc, f"invoices.bank:{org_id}:{inv_id}") if enc else None

    def detection_inputs(self, org_id: str) -> list[Invoice]:
        with self._tx(org_id) as run:
            rows = run("SELECT i.id, i.vendor, i.amount, i.invoice_date, i.bank_idx, d.totals_issue, i.kind, i.reference, "
                       "p.paid_at, i.bank_check, r.verdict, r.deciding_rule, r.rules, r.approved_by, o.approval_threshold "
                       "FROM invoices i JOIN orgs o ON o.id = i.org_id "
                       "LEFT JOIN reviews r ON r.org_id = i.org_id AND r.invoice_id = i.id "
                       "LEFT JOIN documents d ON d.org_id = i.org_id AND d.invoice_id = i.id "
                       "LEFT JOIN payments p ON p.org_id = i.org_id AND p.invoice_id = i.id "
                       "WHERE i.org_id = ?", (org_id,))
        reviewers = self.count_reviewers(org_id)
        return [Invoice(r["id"], r["vendor"], r["amount"], r["invoice_date"], r["bank_idx"], r["totals_issue"],
                        r["kind"], r["reference"], (r["paid_at"] or "")[:10] or None, r["bank_check"], _bank_verdict(r, reviewers))
                for r in rows]

    # ----- bank account indexes -----
    def bank_index_current(self) -> bool:
        """Were the stored bank-account indexes built the way normalize_account builds them now?"""
        with self._tx() as run:
            rows = run("SELECT value FROM meta WHERE key = ?", ("bank_index_version",))
        return bool(rows) and rows[0]["value"] == BANK_INDEX_VERSION

    def reindex_bank_accounts(self) -> int:
        """Rebuild every stored bank-account blind index and IBAN check from the encrypted
        account, after normalize_account changed. Needs the encryption keys (ENCRYPTION_KEYS
        and INDEX_KEY, as for any start) and, on PostgreSQL, the owner connection: the app
        role cannot change invoices. `cli migrate` runs it; it is idempotent. Returns the
        number of invoices whose index or check changed."""
        changed = 0
        for org in self.list_orgs():
            org_id = org["id"]
            vault = self.vault(org_id)
            with self._tx(org_id) as run:
                rows = run("SELECT id, bank_enc, bank_idx, bank_check FROM invoices "
                           "WHERE org_id = ? AND bank_enc IS NOT NULL", (org_id,))
                for r in rows:
                    account = vault.decrypt(r["bank_enc"], f"invoices.bank:{org_id}:{r['id']}")
                    idx, check = vault.blind_index(normalize_account(account)), bank_account_problem(account)
                    if (idx, check) != (r["bank_idx"], r["bank_check"]):
                        run("UPDATE invoices SET bank_idx = ?, bank_check = ? WHERE org_id = ? AND id = ?",
                            (idx, check, org_id, r["id"]))
                        changed += 1
        with self._tx() as run:
            run("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                ("bank_index_version", BANK_INDEX_VERSION))
        if changed:
            logging.getLogger("invoice_detector").warning("Re-indexed %d stored bank accounts.", changed)
        return changed

    # ----- invoice documents -----
    def document_by_hash(self, org_id: str, sha256: str) -> dict | None:
        with self._tx(org_id) as run:
            rows = run("SELECT filename, invoice_id, uploaded_by, uploaded_at FROM documents "
                       "WHERE org_id = ? AND sha256 = ?", (org_id, sha256))
        return rows[0] if rows else None

    def vendor_names(self, org_id: str) -> list[str]:
        with self._tx(org_id) as run:
            return [r["vendor"] for r in run("SELECT DISTINCT vendor FROM invoices WHERE org_id = ?", (org_id,))]

    def add_document_invoices(self, org_id: str, rows: list[dict], created_by: str) -> list[str]:
        """Each row: an invoice plus its document record, saved together in one transaction
        (both or neither). Returns invoice ids skipped because they were already stored."""
        vault = self.vault(org_id)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        skipped = []
        mark = (lambda q: q.replace("?", "%s")) if self.is_postgres else (lambda q: q)
        with self._tx(org_id):
            for r in rows:
                bank = r.get("bank_account")
                inserted = self.conn.execute(mark(
                    "INSERT INTO invoices (org_id, id, vendor, amount, invoice_date, bank_enc, bank_idx, created_by, "
                    "kind, reference, bank_check) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (org_id, id) DO NOTHING"),
                    (org_id, r["id"], r["vendor"], r["amount"], r["date"],
                     vault.encrypt(bank, f"invoices.bank:{org_id}:{r['id']}") if bank else None,
                     vault.blind_index(normalize_account(bank)) if bank else None, created_by,
                     r.get("kind") or "invoice", _reference(r.get("kind"), r.get("reference")),
                     bank_account_problem(bank))).rowcount
                if not inserted:
                    skipped.append(r["id"])
                    continue
                self.conn.execute(mark(
                    "INSERT INTO documents (org_id, sha256, filename, method, invoice_id, totals_issue, corrections, "
                    "uploaded_by, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING"),
                    (org_id, r["sha256"], r["filename"], r["method"], r["id"], r.get("totals_issue"),
                     json.dumps(r.get("corrections") or {}), created_by, now))
        return skipped

    # ----- what reviewers taught the document reader -----
    MAX_HINTS = 2000

    def reading_hints(self, org_id: str) -> dict[str, dict[str, list[str]]]:
        """{vendor: {field: [labels, most useful first]}} for labels that helped more than they hurt."""
        with self._tx(org_id) as run:
            rows = run("SELECT vendor, field, label FROM reading_hints WHERE org_id = ? AND hits > misses "
                       "ORDER BY hits - misses DESC, label LIMIT ?", (org_id, self.MAX_HINTS))
        hints: dict[str, dict[str, list[str]]] = {}
        for r in rows:
            hints.setdefault(r["vendor"], {}).setdefault(r["field"], []).append(r["label"])
        return hints

    def learn_reading(self, org_id: str, vendor: str, field: str, label: str, helped: bool) -> None:
        if field not in ("id", "date", "amount") or not vendor or not label:
            return
        vendor, label = vendor[:120], label[:60]
        hit, miss = (1, 0) if helped else (0, 1)
        with self._tx(org_id) as run:
            run("INSERT INTO reading_hints (org_id, vendor, field, label, hits, misses) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (org_id, vendor, field, label) DO UPDATE SET "
                "hits = reading_hints.hits + ?, misses = reading_hints.misses + ?",
                (org_id, vendor, field, label, hit, miss, hit, miss))

    def document_stats(self, org_id: str) -> dict:
        """How well documents are being read: how many, and how many fields people corrected."""
        with self._tx(org_id) as run:
            rows = run("SELECT method, corrections FROM documents WHERE org_id = ?", (org_id,))
        corrected = sum(len(json.loads(r["corrections"] or "{}")) for r in rows)
        by_method: dict[str, int] = {}
        for r in rows:
            by_method[r["method"]] = by_method.get(r["method"], 0) + 1
        return {"documents": len(rows), "fields_corrected": corrected, "by_method": by_method}

    # ----- flags -----
    def save_flags(self, org_id: str, anomalies: list[Anomaly], checked=()) -> None:
        """Make the stored flags exactly `anomalies` (the first one per invoice and rule), and
        record `checked`: the ids of every invoice that detection run looked at. An invoice
        that isn't recorded counts as unchecked, and is never ready to pay.

        A medium or high flag on an unpaid invoice stays until a person reviews it, even when
        a later run no longer finds it: otherwise a fraudster could add invoices until their
        bank account looks like the vendor's usual one, and the earlier flags would lift
        themselves. Low flags and the machine-learning one come and go with the ledger.
        (Measured on clean ledgers: 8.1% of unpaid invoices held instead of 7.4%.)

        Only the differences are written: a detection run over a large ledger usually finds
        what the last one found, and rewriting every flag held the database (and so every
        other company's requests) for seconds. A changed severity or detail is deleted and
        inserted again, because the app role may not update flags."""
        wanted: dict[tuple[str, str], tuple[str, str]] = {}
        for a in anomalies:
            wanted.setdefault((a.invoice_id, a.rule), (a.severity, a.detail))
        reviewers = self.count_reviewers(org_id)
        mark = (lambda q: q.replace("?", "%s")) if self.is_postgres else (lambda q: q)
        with self._tx(org_id) as run:
            if self.is_postgres:   # two servers detecting for the same company: one after the other
                run("SELECT pg_advisory_xact_lock(hashtext(?))", ("flags:" + org_id,))
            current = {(r["invoice_id"], r["rule"]): (r["severity"], r["detail"]) for r in
                       run("SELECT invoice_id, rule, severity, detail FROM anomalies WHERE org_id = ?", (org_id,))}
            gone = {key: value for key, value in current.items() if key not in wanted
                    and value[0] != "low" and key[1] != "ml_outlier"}
            if gone:
                paid = {r["invoice_id"] for r in run("SELECT invoice_id FROM payments WHERE org_id = ?", (org_id,))}
                seen = {r["invoice_id"]: set((r["rules"] or "").split(",")) for r in
                        run("SELECT invoice_id, rules FROM reviews WHERE org_id = ?", (org_id,))}
                accounts = {r["id"]: (_vendor_key(r["vendor"]), r["bank_idx"]) for r in
                            run("SELECT id, vendor, bank_idx FROM invoices WHERE org_id = ?", (org_id,))}
                # A person who accepts a vendor's account accepts it for all of that vendor's invoices.
                accepted = {accounts[r["invoice_id"]] for r in run(
                    "SELECT r.invoice_id, r.verdict, r.deciding_rule, r.rules, r.approved_by, i.amount, i.kind, "
                    "o.approval_threshold FROM reviews r JOIN orgs o ON o.id = r.org_id "
                    "JOIN invoices i ON i.org_id = r.org_id AND i.id = r.invoice_id WHERE r.org_id = ?", (org_id,))
                    if _bank_verdict(r, reviewers) == "ok"}
                for (inv, rule), (severity, detail) in gone.items():
                    if rule == "bank_account_change" and accounts.get(inv) in accepted:
                        continue
                    if inv not in paid and rule not in seen.get(inv, ()):
                        wanted[(inv, rule)] = (severity, detail if detail.endswith(KEPT_FLAG) else detail + KEPT_FLAG)
            stale = [(org_id, inv, rule) for (inv, rule), value in current.items() if wanted.get((inv, rule)) != value]
            fresh = [(org_id, inv, rule, sev, detail) for (inv, rule), (sev, detail) in wanted.items()
                     if current.get((inv, rule)) != (sev, detail)]
            cur = self.conn.cursor()
            if stale:
                cur.executemany(mark("DELETE FROM anomalies WHERE org_id = ? AND invoice_id = ? AND rule = ?"), stale)
            if fresh:
                cur.executemany(mark("INSERT INTO anomalies (org_id, invoice_id, rule, severity, detail) "
                                     "VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING"), fresh)
            checked = set(checked)
            if checked:
                known = {r["invoice_id"] for r in
                         run("SELECT invoice_id FROM checked_invoices WHERE org_id = ?", (org_id,))}
                now = _now()
                new = [(org_id, i, now) for i in checked - known]
                if new:
                    cur.executemany(mark("INSERT INTO checked_invoices (org_id, invoice_id, checked_at) "
                                         "VALUES (?, ?, ?) ON CONFLICT DO NOTHING"), new)

    def unchecked_invoices(self, org_id: str) -> set[str]:
        """Unpaid invoices no detection run has looked at yet."""
        with self._tx(org_id) as run:
            return {r["id"] for r in run(
                "SELECT i.id FROM invoices i "
                "LEFT JOIN checked_invoices c ON c.org_id = i.org_id AND c.invoice_id = i.id "
                "LEFT JOIN payments p ON p.org_id = i.org_id AND p.invoice_id = i.id "
                "WHERE i.org_id = ? AND c.invoice_id IS NULL AND p.invoice_id IS NULL", (org_id,))}

    def list_anomalies(self, org_id: str, limit: int | None = 200) -> list[dict]:
        """Flags for this company, highest severity first.

        The public list is capped. Pass limit=None for the review queue and the
        payment file: a silent cap there drops flags and the missing invoices
        look ready to pay."""
        sql = ("SELECT invoice_id, rule, severity, detail FROM anomalies WHERE org_id = ? "
               "ORDER BY CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, "
               "invoice_id, rule")
        with self._tx(org_id) as run:
            if limit is None:
                return run(sql, (org_id,))
            limit = max(1, min(int(limit), 5000))
            return run(sql + " LIMIT ?", (org_id, limit))

    # ----- reviewer feedback -----
    def set_review(self, org_id: str, invoice_id: str, verdict: str, reviewer: str,
                   action: str | None = None, note: str | None = None, because: str | None = None) -> str:
        """Record a reviewer's decision, with a snapshot of the rules that fired, and the
        payment action that follows from it. Confirming without choosing an action applies
        the suggested one (e.g. 'do_not_pay' for a duplicate); dismissing means 'pay'.
        Returns the action stored."""
        if verdict not in VERDICTS:
            raise ValueError("Invalid verdict")
        if action is not None and action not in ACTIONS:
            raise ValueError("Invalid action")
        with self._tx(org_id) as run:
            rules = [r["rule"] for r in run(
                "SELECT rule FROM anomalies WHERE org_id = ? AND invoice_id = ? ORDER BY rule",
                (org_id, invoice_id))]
            if not rules:
                raise KeyError(invoice_id)
            if verdict == "dismissed":
                action = "pay"
            elif action is None:
                action = suggested_action(rules)
            if because is not None and because not in rules:
                raise ValueError(f"{because} didn't flag this invoice")
            deciding = because or deciding_rule(rules)
            # A new review clears any second approval: it was given to the old decision.
            run("INSERT INTO reviews (org_id, invoice_id, verdict, action, note, rules, reviewer, reviewed_at, "
                "deciding_rule) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (org_id, invoice_id) DO UPDATE SET verdict = excluded.verdict, "
                "action = excluded.action, note = excluded.note, rules = excluded.rules, "
                "reviewer = excluded.reviewer, reviewed_at = excluded.reviewed_at, "
                "deciding_rule = excluded.deciding_rule, approved_by = NULL, approved_at = NULL",
                (org_id, invoice_id, verdict, action, (note or "").strip()[:500] or None,
                 ",".join(rules), reviewer, _now(), deciding))
        return action

    def review_details(self, org_id: str) -> dict[str, dict]:
        """{invoice id: {verdict, action, note, rules, reviewer, reviewed_at, approved_by, approved_at}}."""
        with self._tx(org_id) as run:
            rows = run("SELECT invoice_id, verdict, action, note, rules, reviewer, reviewed_at, "
                       "approved_by, approved_at FROM reviews WHERE org_id = ?", (org_id,))
        return {r.pop("invoice_id"): r for r in rows}

    def approve_review(self, org_id: str, invoice_id: str, approver: str) -> None:
        with self._tx(org_id) as run:
            run("UPDATE reviews SET approved_by = ?, approved_at = ? WHERE org_id = ? AND invoice_id = ?",
                (approver, _now(), org_id, invoice_id))

    def invoice_facts(self, org_id: str, invoice_id: str) -> dict | None:
        """What the controls need: amount (positive), kind, who added it, whether it's paid."""
        with self._tx(org_id) as run:
            rows = run("SELECT i.amount, i.kind, i.created_by, p.paid_at FROM invoices i "
                       "LEFT JOIN payments p ON p.org_id = i.org_id AND p.invoice_id = i.id "
                       "WHERE i.org_id = ? AND i.id = ?", (org_id, invoice_id))
        return rows[0] if rows else None

    def count_reviewers(self, org_id: str) -> int:
        with self._tx(org_id) as run:
            rows = run("SELECT COUNT(*) AS n FROM users WHERE org_id = ? AND disabled = 0 "
                       "AND role IN ('admin', 'accountant')", (org_id,))
        return int(rows[0]["n"])

    # ----- payments -----
    def mark_paid(self, org_id: str, invoice_ids: list[str], paid_by: str, reference: str | None = None,
                  expected_flags: dict[str, frozenset] | None = None,
                  expected_reviews: dict[str, tuple | None] | None = None) -> list[str]:
        """Record payment of these invoices. Returns the ids newly marked (already paid ones are skipped).

        expected_flags is what the "pay" decision was based on: {invoice id: its flagged rules}.
        They are read again inside this transaction (holding the same lock a detection run
        takes) and, if any differs, nothing is recorded and FlagsChanged is raised. Otherwise a
        detection run landing between the decision and the payment would go unseen.
        expected_reviews ({invoice id: review_states() entry}) is checked the same way, so a
        reviewer turning a release into "do not pay" at that moment is not overruled."""
        # One statement per invoice that does nothing if it is already paid, so two people
        # marking the same invoice at the same moment can't both succeed (or cause an error).
        marked = []
        with self._tx(org_id) as run:
            if expected_flags is not None:
                if self.is_postgres:
                    run("SELECT pg_advisory_xact_lock(hashtext(?))", ("flags:" + org_id,))
                now: dict[str, set] = {i: set() for i in invoice_ids}
                for r in run("SELECT invoice_id, rule FROM anomalies WHERE org_id = ?", (org_id,)):
                    if r["invoice_id"] in now:
                        now[r["invoice_id"]].add(r["rule"])
                changed = [i for i in now if now[i] != set(expected_flags.get(i, ()))]
                if expected_reviews is not None:
                    states = self._review_states(run, org_id)
                    changed += [i for i in now if i not in changed and states.get(i) != expected_reviews.get(i)]
                if changed:
                    raise FlagsChanged(changed)
            for inv_id in dict.fromkeys(invoice_ids):
                done = run("INSERT INTO payments (org_id, invoice_id, paid_at, paid_by, reference) "
                           "VALUES (?, ?, ?, ?, ?) ON CONFLICT (org_id, invoice_id) DO NOTHING RETURNING invoice_id",
                           (org_id, inv_id, _now(), paid_by, (reference or "").strip()[:120] or None))
                if done:
                    marked.append(inv_id)
        return marked

    def review_states(self, org_id: str) -> dict[str, tuple]:
        """{invoice id: what its review says now}, to notice a review changed under a payment."""
        with self._tx(org_id) as run:
            return self._review_states(run, org_id)

    @staticmethod
    def _review_states(run, org_id: str) -> dict[str, tuple]:
        return {r["invoice_id"]: (r["verdict"], r["action"], r["reviewer"], r["reviewed_at"], r["approved_by"])
                for r in run("SELECT invoice_id, verdict, action, reviewer, reviewed_at, approved_by "
                             "FROM reviews WHERE org_id = ?", (org_id,))}

    def unmark_paid(self, org_id: str, invoice_id: str) -> bool:
        with self._tx(org_id) as run:
            found = run("SELECT 1 FROM payments WHERE org_id = ? AND invoice_id = ?", (org_id, invoice_id))
            if found:
                run("DELETE FROM payments WHERE org_id = ? AND invoice_id = ?", (org_id, invoice_id))
        return bool(found)

    def payments(self, org_id: str) -> dict[str, dict]:
        """{invoice id: {paid_at, paid_by, reference}}"""
        with self._tx(org_id) as run:
            rows = run("SELECT invoice_id, paid_at, paid_by, reference FROM payments WHERE org_id = ?", (org_id,))
        return {r.pop("invoice_id"): r for r in rows}

    def all_invoices(self, org_id: str) -> list[dict]:
        """Every invoice of this company (no bank data), oldest first, with paid_at if paid."""
        with self._tx(org_id) as run:
            return run(f"SELECT i.id, i.vendor, {_qualified(SIGNED_AMOUNT)}, i.invoice_date, i.created_by, p.paid_at "
                       "FROM invoices i LEFT JOIN payments p ON p.org_id = i.org_id AND p.invoice_id = i.id "
                       "WHERE i.org_id = ? ORDER BY i.invoice_date, i.id", (org_id,))

    def list_reviews(self, org_id: str) -> dict[str, str]:
        with self._tx(org_id) as run:
            rows = run("SELECT invoice_id, verdict FROM reviews WHERE org_id = ?", (org_id,))
        return {r["invoice_id"]: r["verdict"] for r in rows}

    def feedback_counts(self, org_id: str) -> dict[str, tuple[int, int]]:
        """{rule: (confirmed, dismissed)} from this company's reviews.

        Each review counts once, for the rule it was about (deciding_rule), not for every
        rule that happened to fire beside it: dismissing a real duplicate's weekend flag
        mustn't teach the duplicate rule anything. Reviews from before deciding_rule
        existed are counted for their strongest rule."""
        with self._tx(org_id) as run:
            rows = run("SELECT verdict, rules, deciding_rule FROM reviews WHERE org_id = ?", (org_id,))
        counts: dict[str, list[int]] = {}
        for r in rows:
            rule = r["deciding_rule"] or deciding_rule([x for x in r["rules"].split(",") if x])
            if rule:
                counts.setdefault(rule, [0, 0])[0 if r["verdict"] == "confirmed" else 1] += 1
        return {rule: (c, d) for rule, (c, d) in counts.items()}

    # ----- audit trail (append-only for the app role on PostgreSQL) -----
    def audit(self, org_id: str, username: str, action: str, detail: str = "") -> None:
        with self._tx(org_id) as run:
            run("INSERT INTO audit_log (org_id, at, username, action, detail) VALUES (?, ?, ?, ?, ?)",
                (org_id, _now(), username, action, detail))

    def list_audit(self, org_id: str, limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), 1000))
        with self._tx(org_id) as run:
            return run("SELECT at, username, action, detail FROM audit_log WHERE org_id = ? "
                       "ORDER BY id DESC LIMIT ?", (org_id, limit))


def _bank_verdict(r: dict, reviewers: int) -> str | None:
    """What people decided about an invoice's bank account ("ok", "fraud"), if that is what
    their review was about. Accepting a large one counts once the second person has agreed."""
    if "bank_account_change" not in (r["rules"] or "").split(",") and r["deciding_rule"] != "bank_account_change":
        return None   # judged by every flag reviewed, not only the one named as the reason
    if r["verdict"] == "confirmed":
        return "fraud"
    waiting = needs_second_approval(r["amount"], r["kind"], r["approval_threshold"], r["verdict"], "pay", reviewers)
    return None if waiting and not r["approved_by"] else "ok"


def _qualified(columns: str) -> str:
    """SIGNED_AMOUNT with the invoices table named, for queries that join other tables."""
    return (columns.replace("kind = 'credit'", "i.kind = 'credit'").replace("-amount", "-i.amount")
            .replace("ELSE amount", "ELSE i.amount").replace("AS amount, kind, reference", "AS amount, i.kind, i.reference"))


def _reference(kind: str | None, reference) -> str | None:
    """Only a credit note names another invoice; keep it short and plain."""
    if kind != "credit" or reference in (None, ""):
        return None
    return " ".join(str(reference).split())[:64] or None


class DbRateLimiter:
    """Count failures per key in the database; after max_attempts within the window, lock
    the key out. Same interface as security.RateLimiter, but the count is shared by every
    server and survives restarts, so adding servers doesn't multiply an attacker's guesses.

    Each operation is one SQL statement (an upsert with the arithmetic inside it), so two
    servers recording a failure at the same moment both count."""

    def __init__(self, db: Database, name: str, max_attempts: int = 5, window: int = 900, lockout: int = 900):
        self.db, self.name = db, name
        self.max, self.window, self.lockout = max_attempts, window, lockout

    def _key(self, key: str) -> str:
        # Keyed, so a copy of the table doesn't reveal which usernames or addresses were tried.
        return hmac.new(self.db._index_key, f"{self.name}:{key}".encode(), hashlib.sha256).hexdigest()

    def check(self, key: str, now: float | None = None) -> None:
        now = int(time.time() if now is None else now)
        with self.db._tx() as run:
            rows = run("SELECT locked_until FROM rate_limits WHERE key = ?", (self._key(key),))
        if rows and rows[0]["locked_until"] > now:
            raise RateLimitError(int(rows[0]["locked_until"] - now) + 1)

    def record_failure(self, key: str, now: float | None = None) -> None:
        now = int(time.time() if now is None else now)
        expired = now - self.window
        with self.db._tx() as run:
            # A stale window starts again at 1; otherwise add one. Reaching the maximum locks.
            run("INSERT INTO rate_limits (key, failures, window_start, locked_until) VALUES (?, 1, ?, ?) "
                "ON CONFLICT (key) DO UPDATE SET "
                "failures = CASE WHEN rate_limits.window_start < ? THEN 1 ELSE rate_limits.failures + 1 END, "
                "window_start = CASE WHEN rate_limits.window_start < ? THEN ? ELSE rate_limits.window_start END, "
                "locked_until = CASE WHEN (CASE WHEN rate_limits.window_start < ? THEN 1 "
                "ELSE rate_limits.failures + 1 END) >= ? THEN ? ELSE rate_limits.locked_until END",
                (self._key(key), now, now + self.lockout if self.max <= 1 else 0,
                 expired, expired, now, expired, self.max, now + self.lockout))
            if secrets.randbelow(200) == 0:   # now and then, clear out long-finished entries
                run("DELETE FROM rate_limits WHERE window_start < ? AND locked_until < ?", (now - 86400, now))

    def record_success(self, key: str) -> None:
        with self.db._tx() as run:
            run("DELETE FROM rate_limits WHERE key = ? AND locked_until <= ?", (self._key(key), int(time.time())))

    def take(self, key: str, now: float | None = None) -> None:
        """Count this attempt before it is checked, in one statement: a burst of parallel
        requests can't all slip past a check that runs before any of them is counted. The
        attempt that would be one more than max_attempts is refused and locks the key."""
        now = int(time.time() if now is None else now)
        expired = now - self.window
        fresh = "CASE WHEN rate_limits.window_start < ? THEN 1 ELSE rate_limits.failures + 1 END"
        with self.db._tx() as run:
            rows = run("INSERT INTO rate_limits (key, failures, window_start, locked_until) VALUES (?, 1, ?, ?) "
                       f"ON CONFLICT (key) DO UPDATE SET failures = {fresh}, "
                       # locking also ends the window, so the count starts again after the lock
                       f"window_start = CASE WHEN {fresh} > ? THEN 0 "
                       "WHEN rate_limits.window_start < ? THEN ? ELSE rate_limits.window_start END, "
                       f"locked_until = CASE WHEN {fresh} > ? THEN ? ELSE rate_limits.locked_until END "
                       "WHERE rate_limits.locked_until <= ? RETURNING failures, locked_until",
                       (self._key(key), now, now + self.lockout if self.max < 1 else 0,
                        expired, expired, self.max, expired, now, expired, self.max, now + self.lockout, now))
        if not rows or rows[0]["failures"] > self.max:
            locked = rows[0]["locked_until"] if rows else self._locked_until_now(key)
            raise RateLimitError(max(int(locked - now), 0) + 1)

    def _locked_until_now(self, key: str) -> int:
        with self.db._tx() as run:
            rows = run("SELECT locked_until FROM rate_limits WHERE key = ?", (self._key(key),))
        return int(rows[0]["locked_until"]) if rows else 0

    def refund(self, key: str) -> None:
        """Give back the attempt take() counted: it was the right password."""
        with self.db._tx() as run:
            run("UPDATE rate_limits SET failures = failures - 1 WHERE key = ? AND failures > 0", (self._key(key),))
