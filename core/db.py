"""
Database State Tracker and Checkpointing Engine (PostgreSQL / SQLite Dual Engine).
Ensures 100% idempotency, resumability, and auditability for all accounts and items.
"""

from datetime import datetime, timedelta
import hashlib
import hmac
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    _env_p = Path(".env")
    if _env_p.exists():
        with open(_env_p, "r", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    _k = _k.strip()
                    _v = _v.strip().strip("'\"")
                    if _k and _k not in os.environ:
                        os.environ[_k] = _v

try:
    import psycopg2
    from psycopg2 import extras
    HAS_PSYCOPG2 = True
except ImportError:
    HAS_PSYCOPG2 = False

logger = logging.getLogger("migration.db")


class RowWrapper:
    """Emulates sqlite3.Row for psycopg2 query results.
    Supports integer indexing row[0], column key access row['name'], and dict(row).
    """
    __slots__ = ("_d", "_t")

    def __init__(self, d: Dict[str, Any], t: Tuple[Any, ...]):
        self._d = d
        self._t = t

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return self._t[key]
        return self._d[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._d.get(key, default)

    def keys(self):
        return self._d.keys()

    def values(self):
        return self._d.values()

    def items(self):
        return self._d.items()

    def __iter__(self):
        return iter(self._d)

    def __len__(self):
        return len(self._d)

    def __contains__(self, key: str) -> bool:
        return key in self._d

    def __repr__(self) -> str:
        return f"RowWrapper({self._d})"


class PostgresCursorWrapper:
    """Cursor wrapper that transparently translates ? to %s and yields RowWrapper."""

    def __init__(self, pg_cursor):
        self._cursor = pg_cursor
        self.rowcount = pg_cursor.rowcount

    @property
    def description(self):
        return self._cursor.description

    def fetchone(self) -> Optional[RowWrapper]:
        t = self._cursor.fetchone()
        if t is None:
            return None
        col_names = [d[0] for d in self._cursor.description] if self._cursor.description else []
        return RowWrapper(dict(zip(col_names, t)), t)

    def fetchall(self) -> List[RowWrapper]:
        rows = self._cursor.fetchall()
        if not rows:
            return []
        col_names = [d[0] for d in self._cursor.description] if self._cursor.description else []
        return [RowWrapper(dict(zip(col_names, t)), t) for t in rows]

    def execute(self, sql: str, params: Optional[Tuple[Any, ...]] = None):
        pg_sql = sql.replace("?", "%s")
        if params:
            self._cursor.execute(pg_sql, params)
        else:
            self._cursor.execute(pg_sql)
        self.rowcount = self._cursor.rowcount
        return self

    def __iter__(self):
        for r in self.fetchall():
            yield r


class PostgresConnectionWrapper:
    """Connection wrapper for psycopg2 that provides conn.execute() and transaction support."""

    def __init__(self, pg_conn):
        self._conn = pg_conn

    def cursor(self):
        return PostgresCursorWrapper(self._conn.cursor())

    def execute(self, sql: str, params: Optional[Tuple[Any, ...]] = None):
        sql_stripped = sql.strip().upper()
        if sql_stripped.startswith("PRAGMA "):
            cur = self._conn.cursor()
            return PostgresCursorWrapper(cur)
        pg_sql = sql.replace("?", "%s")
        cur = self._conn.cursor()
        try:
            if params:
                cur.execute(pg_sql, params)
            else:
                cur.execute(pg_sql)
            return PostgresCursorWrapper(cur)
        except Exception:
            self._conn.rollback()
            raise

    def commit(self):
        if not self._conn.autocommit:
            self._conn.commit()

    def rollback(self):
        if not self._conn.autocommit:
            self._conn.rollback()

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass

    def __enter__(self):
        self._conn.autocommit = False
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type is not None:
                self._conn.rollback()
            else:
                self._conn.commit()
        finally:
            self._conn.autocommit = True
        return False


class MigrationDB:
    """Thread-safe database manager supporting both PostgreSQL and SQLite."""

    def __init__(self, db_path: str = "migration_state.db", database_url: Optional[str] = None):
        self.db_path = db_path
        self.database_url = database_url or os.getenv("DATABASE_URL", "").strip()
        self._is_postgres = (
            HAS_PSYCOPG2
            and bool(self.database_url)
            and (self.database_url.startswith("postgres://") or self.database_url.startswith("postgresql://"))
        )
        if not self._is_postgres:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._cache_lock = threading.Lock()
        self._summary_stats_cache: Optional[Dict[str, Any]] = None
        self._summary_stats_time: float = 0.0
        self._user_stats_cache: Optional[Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], Dict[str, Any]]] = None
        self._user_stats_time: float = 0.0
        self._init_db()
        if self._is_postgres:
            self._migrate_sqlite_to_postgres_if_needed()

    @property
    def is_postgres(self) -> bool:
        return self._is_postgres

    @property
    def database_type(self) -> str:
        return "PostgreSQL" if self._is_postgres else "SQLite"

    def _get_connection(self):
        if self._is_postgres:
            conn = getattr(self._local, "pg_conn", None)
            if conn is None or conn._conn.closed != 0:
                raw_conn = psycopg2.connect(self.database_url)
                raw_conn.autocommit = True
                conn = PostgresConnectionWrapper(raw_conn)
                self._local.pg_conn = conn
            return conn
        else:
            if not hasattr(self._local, "conn") or self._local.conn is None:
                conn = sqlite3.connect(self.db_path, timeout=60.0)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                self._local.conn = conn
            return self._local.conn

    def _init_db(self) -> None:
        conn = self._get_connection()
        admin_email = os.getenv("ADMIN_EMAIL", "admin@example.com").strip().lower()
        admin_name = os.getenv("ADMIN_NAME", "Administrator").strip()
        env_token = os.getenv("ADMIN_TOKEN", "").strip()
        if env_token in ("", "CHANGE_ME_GENERATE_RANDOM_TOKEN", "your_secure_admin_token"):
            env_token = ""

        id_pk = "SERIAL PRIMARY KEY" if self._is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
        bigint_type = "BIGINT" if self._is_postgres else "INTEGER"

        with conn:
            # Application Users (Passwordless Auth & Role Based Access)
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS app_users (
                    id {id_pk},
                    email TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'USER', -- 'ADMIN' or 'USER'
                    token TEXT UNIQUE NOT NULL,
                    token_hash TEXT UNIQUE,
                    created_at TEXT NOT NULL,
                    last_login_at TEXT,
                    email_verified INTEGER DEFAULT 0,
                    totp_secret TEXT DEFAULT NULL,
                    totp_enabled INTEGER DEFAULT 0,
                    otp_code TEXT DEFAULT NULL,
                    otp_hash TEXT DEFAULT NULL,
                    otp_expires_at TEXT DEFAULT NULL,
                    failed_otp_attempts INTEGER DEFAULT 0,
                    locked_until TEXT DEFAULT NULL
                )
            """)

            # Ensure backward-compatible columns exist on SQLite & PostgreSQL
            app_user_cols = [
                ("email_verified", "INTEGER DEFAULT 0"),
                ("totp_secret", "TEXT DEFAULT NULL"),
                ("totp_enabled", "INTEGER DEFAULT 0"),
                ("otp_code", "TEXT DEFAULT NULL"),
                ("otp_hash", "TEXT DEFAULT NULL"),
                ("otp_expires_at", "TEXT DEFAULT NULL"),
                ("token_hash", "TEXT DEFAULT NULL"),
                ("failed_otp_attempts", "INTEGER DEFAULT 0"),
                ("locked_until", "TEXT DEFAULT NULL"),
            ]
            if not self._is_postgres:
                try:
                    cursor = conn.execute("PRAGMA table_info(app_users)")
                    existing_cols = [r[1] for r in cursor.fetchall()]
                    for col_name, col_def in app_user_cols:
                        if col_name not in existing_cols:
                            conn.execute(f"ALTER TABLE app_users ADD COLUMN {col_name} {col_def}")
                except Exception:
                    pass
            else:
                for col_name, col_def in app_user_cols:
                    try:
                        conn.execute(f"ALTER TABLE app_users ADD COLUMN IF NOT EXISTS {col_name} {col_def}")
                    except Exception:
                        pass

            try:
                conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_app_users_token_hash ON app_users(token_hash)")
            except Exception:
                pass

            # Expiring Auth Sessions (stores SHA-256 hash only)
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS user_sessions (
                    id {id_pk},
                    session_hash TEXT UNIQUE NOT NULL,
                    user_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    user_agent TEXT,
                    ip_address TEXT
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_user_sessions_user_id ON user_sessions(user_id)")

            # Single-use Auth Challenges (magic links, TOTP step-up, TOTP setup)
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS auth_challenges (
                    id {id_pk},
                    challenge_hash TEXT UNIQUE NOT NULL,
                    user_id INTEGER NOT NULL,
                    purpose TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    used_at TEXT DEFAULT NULL,
                    created_at TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_auth_challenges_user_id ON auth_challenges(user_id)")

            # Migrate any legacy plaintext tokens to SHA-256 hashes & clear plaintext OTPs
            try:
                legacy_rows = conn.execute(
                    "SELECT id, token, token_hash, otp_code FROM app_users"
                ).fetchall()
                for lr in legacy_rows:
                    ld = dict(lr)
                    uid = ld["id"]
                    raw_tok = (ld.get("token") or "").strip()
                    if raw_tok and not raw_tok.startswith("hashed_"):
                        new_hash = ld.get("token_hash") or self._hash_secret(raw_tok)
                        placeholder = f"hashed_{uid}_{secrets.token_hex(12)}"
                        conn.execute(
                            "UPDATE app_users SET token = ?, token_hash = ? WHERE id = ?",
                            (placeholder, new_hash, uid),
                        )
                    if ld.get("otp_code"):
                        conn.execute("UPDATE app_users SET otp_code = NULL WHERE id = ?", (uid,))
            except Exception:
                pass

            # Ensure configured Primary Admin from .env always exists and has ADMIN role
            existing_admin = conn.execute(
                "SELECT * FROM app_users WHERE email = ?", (admin_email,)
            ).fetchone()
            if not existing_admin:
                initial_token = env_token or f"adm_{secrets.token_urlsafe(24)}"
                token_hash = self._hash_secret(initial_token)
                placeholder = f"hashed_adm_{secrets.token_hex(12)}"
                conn.execute("""
                    INSERT INTO app_users (email, name, role, token, token_hash, created_at, email_verified)
                    VALUES (?, ?, ?, ?, ?, ?, 1)
                """, (
                    admin_email,
                    admin_name,
                    "ADMIN",
                    placeholder,
                    token_hash,
                    datetime.utcnow().isoformat()
                ))
                if not env_token:
                    logger.info(
                        f"Initialized Primary Admin account ({admin_email}). Set ADMIN_TOKEN in .env or generate an invite link via CLI."
                    )
            else:
                if env_token:
                    token_hash = self._hash_secret(env_token)
                    placeholder = f"hashed_{existing_admin['id']}_{secrets.token_hex(12)}"
                    conn.execute("""
                        UPDATE app_users SET role = 'ADMIN', name = ?, token = ?, token_hash = ?, email_verified = 1 WHERE email = ?
                    """, (admin_name, placeholder, token_hash, admin_email))
                else:
                    conn.execute("""
                        UPDATE app_users SET role = 'ADMIN', name = ?, email_verified = 1 WHERE email = ?
                    """, (admin_name, admin_email))

            # Users table
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS migration_users (
                    source_user TEXT PRIMARY KEY,
                    target_user TEXT NOT NULL,
                    overall_status TEXT DEFAULT 'PENDING',
                    mail_status TEXT DEFAULT 'PENDING',
                    drive_status TEXT DEFAULT 'PENDING',
                    contacts_status TEXT DEFAULT 'PENDING',
                    calendar_status TEXT DEFAULT 'PENDING',
                    chat_status TEXT DEFAULT 'PENDING',
                    started_at TEXT,
                    completed_at TEXT,
                    last_error TEXT,
                    total_drive_files INTEGER DEFAULT 0,
                    total_drive_bytes {bigint_type} DEFAULT 0,
                    total_contacts INTEGER DEFAULT 0,
                    total_calendar_events INTEGER DEFAULT 0,
                    total_emails INTEGER DEFAULT 0,
                    total_email_bytes {bigint_type} DEFAULT 0,
                    total_chat_spaces INTEGER DEFAULT 0,
                    total_chat_messages INTEGER DEFAULT 0
                )
            """)

            # Ensure backward-compatible columns exist on migration_users
            mu_cols = [
                ("calendar_status", "TEXT DEFAULT 'PENDING'"),
                ("chat_status", "TEXT DEFAULT 'PENDING'"),
                ("total_drive_files", "INTEGER DEFAULT 0"),
                ("total_drive_bytes", f"{bigint_type} DEFAULT 0"),
                ("total_contacts", "INTEGER DEFAULT 0"),
                ("total_calendar_events", "INTEGER DEFAULT 0"),
                ("total_emails", "INTEGER DEFAULT 0"),
                ("total_email_bytes", f"{bigint_type} DEFAULT 0"),
                ("total_chat_spaces", "INTEGER DEFAULT 0"),
                ("total_chat_messages", "INTEGER DEFAULT 0"),
                ("created_by", "TEXT"),
            ]
            if not self._is_postgres:
                try:
                    cursor = conn.execute("PRAGMA table_info(migration_users)")
                    existing_mcols = [r[1] for r in cursor.fetchall()]
                    for col_name, col_def in mu_cols:
                        if col_name not in existing_mcols:
                            conn.execute(f"ALTER TABLE migration_users ADD COLUMN {col_name} {col_def}")
                except Exception:
                    pass
            else:
                for col_name, col_def in mu_cols:
                    try:
                        conn.execute(f"ALTER TABLE migration_users ADD COLUMN IF NOT EXISTS {col_name} {col_def}")
                    except Exception:
                        pass

            # Emails table
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS migrated_emails (
                    id {id_pk},
                    source_user TEXT NOT NULL,
                    source_message_id TEXT NOT NULL,
                    target_message_id TEXT,
                    subject TEXT,
                    internal_date TEXT,
                    status TEXT NOT NULL, -- 'SUCCESS', 'FAILED', 'SKIPPED'
                    error TEXT,
                    migrated_at TEXT,
                    UNIQUE(source_user, source_message_id)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_email_user_msg ON migrated_emails(source_user, source_message_id)")

            # Drive Folders table
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS migrated_drive_folders (
                    id {id_pk},
                    source_user TEXT NOT NULL,
                    source_folder_id TEXT NOT NULL,
                    target_folder_id TEXT NOT NULL,
                    folder_name TEXT,
                    parent_source_id TEXT,
                    created_at TEXT,
                    UNIQUE(source_user, source_folder_id)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_folder_user_src ON migrated_drive_folders(source_user, source_folder_id)")

            # Drive Files table
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS migrated_drive_files (
                    id {id_pk},
                    source_user TEXT NOT NULL,
                    source_file_id TEXT NOT NULL,
                    target_file_id TEXT,
                    file_name TEXT,
                    mime_type TEXT,
                    size_bytes {bigint_type} DEFAULT 0,
                    status TEXT NOT NULL, -- 'SUCCESS', 'FAILED', 'SKIPPED'
                    error TEXT,
                    migrated_at TEXT,
                    UNIQUE(source_user, source_file_id)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_file_user_src ON migrated_drive_files(source_user, source_file_id)")

            # Contacts table
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS migrated_contacts (
                    id {id_pk},
                    source_user TEXT NOT NULL,
                    source_resource_name TEXT NOT NULL,
                    target_resource_name TEXT,
                    display_name TEXT,
                    email_address TEXT,
                    status TEXT NOT NULL, -- 'SUCCESS', 'FAILED', 'SKIPPED'
                    error TEXT,
                    migrated_at TEXT,
                    UNIQUE(source_user, source_resource_name)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_contact_user_src ON migrated_contacts(source_user, source_resource_name)")

            # Calendar table
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS migrated_calendar_events (
                    id {id_pk},
                    source_user TEXT NOT NULL,
                    source_event_id TEXT NOT NULL,
                    target_event_id TEXT,
                    summary TEXT,
                    start_time TEXT,
                    status TEXT NOT NULL, -- 'SUCCESS', 'FAILED', 'SKIPPED'
                    error TEXT,
                    migrated_at TEXT,
                    UNIQUE(source_user, source_event_id)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_cal_user_src ON migrated_calendar_events(source_user, source_event_id)")

            # Google Chat Spaces table (tracks Import Mode spaces & deduplication across users)
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS migrated_chat_spaces (
                    id {id_pk},
                    source_user TEXT NOT NULL,
                    target_user TEXT,
                    source_space_id TEXT UNIQUE NOT NULL,
                    target_space_name TEXT,
                    display_name TEXT,
                    space_type TEXT,
                    import_mode INTEGER DEFAULT 1,
                    status TEXT NOT NULL, -- 'IMPORTING', 'COMPLETED', 'FAILED', 'SKIPPED'
                    message_count INTEGER DEFAULT 0,
                    member_count INTEGER DEFAULT 0,
                    import_expire_time TEXT,
                    error TEXT,
                    created_at TEXT,
                    completed_at TEXT
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_space_src ON migrated_chat_spaces(source_user, source_space_id)")

            # Google Chat Historical Messages table
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS migrated_chat_messages (
                    id {id_pk},
                    source_user TEXT NOT NULL,
                    source_space_id TEXT NOT NULL,
                    source_message_id TEXT NOT NULL,
                    target_message_name TEXT,
                    sender_email TEXT,
                    message_create_time TEXT,
                    status TEXT NOT NULL, -- 'SUCCESS', 'FAILED', 'SKIPPED'
                    error TEXT,
                    migrated_at TEXT,
                    UNIQUE(source_space_id, source_message_id)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_msg_user_src ON migrated_chat_messages(source_user, source_space_id, source_message_id)")

            # Audit Logs table
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS migration_audit_logs (
                    id {id_pk},
                    timestamp TEXT NOT NULL,
                    service TEXT NOT NULL, -- 'mail', 'drive', 'contacts', 'calendar', 'system', 'auth'
                    source_user TEXT,
                    target_user TEXT,
                    item_id TEXT,
                    item_name TEXT,
                    status TEXT NOT NULL, -- 'SUCCESS', 'FAILED', 'SKIPPED', 'INFO', 'WARNING'
                    details TEXT,
                    created_at TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_service ON migration_audit_logs(service)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_user ON migration_audit_logs(source_user)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_status ON migration_audit_logs(status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_created ON migration_audit_logs(created_at)")

            # IMAP & Third-Party Sync Jobs table
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS imap_sync_jobs (
                    id {id_pk},
                    source_host TEXT NOT NULL,
                    source_port INTEGER DEFAULT 993,
                    source_ssl INTEGER DEFAULT 1,
                    source_user TEXT NOT NULL,
                    target_host TEXT NOT NULL,
                    target_port INTEGER DEFAULT 993,
                    target_ssl INTEGER DEFAULT 1,
                    target_user TEXT NOT NULL,
                    status TEXT DEFAULT 'PENDING',
                    total_messages INTEGER DEFAULT 0,
                    migrated_messages INTEGER DEFAULT 0,
                    errors_count INTEGER DEFAULT 0,
                    dry_run INTEGER DEFAULT 0,
                    subfolder_dest TEXT DEFAULT '',
                    exclude_folders TEXT DEFAULT '',
                    started_at TEXT,
                    completed_at TEXT,
                    log_file TEXT,
                    last_output TEXT,
                    error_message TEXT,
                    created_by TEXT,
                    created_at TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_imap_status ON imap_sync_jobs(status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_imap_created_by ON imap_sync_jobs(created_by)")

            # System Metadata table (active_run_id, settings, etc.)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS system_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TEXT
                )
            """)

            # Progress Notifications table (tracks 10%, 20%, ... 100% email dispatches)
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS progress_notifications (
                    id {id_pk},
                    run_id TEXT NOT NULL,
                    recipient_email TEXT NOT NULL,
                    milestone INTEGER NOT NULL,
                    scope TEXT DEFAULT 'all',
                    sent_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    details TEXT,
                    UNIQUE(run_id, recipient_email, milestone, scope)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_prog_notif_run ON progress_notifications(run_id, recipient_email)")


    def _migrate_sqlite_to_postgres_if_needed(self) -> None:
        """Copies existing accounts, mappings, and progress from SQLite to PostgreSQL if present."""
        sqlite_path = Path(self.db_path)
        if not sqlite_path.exists():
            return

        try:
            conn_pg = self._get_connection()
            pg_user_count = conn_pg.execute("SELECT count(*) FROM migration_users").fetchone()[0]

            conn_sq = sqlite3.connect(str(sqlite_path))
            conn_sq.row_factory = sqlite3.Row
            cur_sq = conn_sq.cursor()

            sq_user_count = cur_sq.execute("SELECT count(*) FROM migration_users").fetchone()[0]

            # If PostgreSQL is empty or SQLite has records to copy
            if pg_user_count == 0 and sq_user_count > 0:
                logger.info(f"Importing {sq_user_count} accounts and items from SQLite ({sqlite_path}) into PostgreSQL...")

                with conn_pg:
                    # 1. app_users
                    for row in cur_sq.execute("SELECT * FROM app_users").fetchall():
                        r_dict = dict(row)
                        conn_pg.execute("""
                            INSERT INTO app_users (
                                id, email, name, role, token, created_at, last_login_at,
                                email_verified, totp_secret, totp_enabled, otp_code, otp_expires_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT (email) DO UPDATE SET
                                name = EXCLUDED.name,
                                role = EXCLUDED.role,
                                token = EXCLUDED.token,
                                last_login_at = EXCLUDED.last_login_at,
                                email_verified = EXCLUDED.email_verified,
                                totp_secret = EXCLUDED.totp_secret,
                                totp_enabled = EXCLUDED.totp_enabled
                        """, (
                            r_dict.get("id"),
                            r_dict.get("email"),
                            r_dict.get("name"),
                            r_dict.get("role", "USER"),
                            r_dict.get("token"),
                            r_dict.get("created_at"),
                            r_dict.get("last_login_at"),
                            r_dict.get("email_verified", 0),
                            r_dict.get("totp_secret"),
                            r_dict.get("totp_enabled", 0),
                            r_dict.get("otp_code"),
                            r_dict.get("otp_expires_at"),
                        ))

                    # 2. migration_users
                    for row in cur_sq.execute("SELECT * FROM migration_users").fetchall():
                        r_dict = dict(row)
                        conn_pg.execute("""
                            INSERT INTO migration_users (
                                source_user, target_user, overall_status, mail_status, drive_status,
                                contacts_status, calendar_status, started_at, completed_at, last_error
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT (source_user) DO UPDATE SET
                                target_user = EXCLUDED.target_user,
                                overall_status = EXCLUDED.overall_status,
                                mail_status = EXCLUDED.mail_status,
                                drive_status = EXCLUDED.drive_status,
                                contacts_status = EXCLUDED.contacts_status,
                                calendar_status = EXCLUDED.calendar_status,
                                started_at = EXCLUDED.started_at,
                                completed_at = EXCLUDED.completed_at,
                                last_error = EXCLUDED.last_error
                        """, (
                            r_dict.get("source_user"),
                            r_dict.get("target_user"),
                            r_dict.get("overall_status", "PENDING"),
                            r_dict.get("mail_status", "PENDING"),
                            r_dict.get("drive_status", "PENDING"),
                            r_dict.get("contacts_status", "PENDING"),
                            r_dict.get("calendar_status", "PENDING"),
                            r_dict.get("started_at"),
                            r_dict.get("completed_at"),
                            r_dict.get("last_error"),
                        ))

                    # 3. migrated_emails
                    for row in cur_sq.execute("SELECT * FROM migrated_emails").fetchall():
                        r_dict = dict(row)
                        conn_pg.execute("""
                            INSERT INTO migrated_emails (
                                id, source_user, source_message_id, target_message_id,
                                subject, internal_date, status, error, migrated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT (source_user, source_message_id) DO NOTHING
                        """, (
                            r_dict.get("id"),
                            r_dict.get("source_user"),
                            r_dict.get("source_message_id"),
                            r_dict.get("target_message_id"),
                            r_dict.get("subject"),
                            r_dict.get("internal_date"),
                            r_dict.get("status"),
                            r_dict.get("error"),
                            r_dict.get("migrated_at"),
                        ))

                    # 4. migrated_drive_folders
                    for row in cur_sq.execute("SELECT * FROM migrated_drive_folders").fetchall():
                        r_dict = dict(row)
                        conn_pg.execute("""
                            INSERT INTO migrated_drive_folders (
                                id, source_user, source_folder_id, target_folder_id,
                                folder_name, parent_source_id, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT (source_user, source_folder_id) DO NOTHING
                        """, (
                            r_dict.get("id"),
                            r_dict.get("source_user"),
                            r_dict.get("source_folder_id"),
                            r_dict.get("target_folder_id"),
                            r_dict.get("folder_name"),
                            r_dict.get("parent_source_id"),
                            r_dict.get("created_at"),
                        ))

                    # 5. migrated_drive_files
                    for row in cur_sq.execute("SELECT * FROM migrated_drive_files").fetchall():
                        r_dict = dict(row)
                        conn_pg.execute("""
                            INSERT INTO migrated_drive_files (
                                id, source_user, source_file_id, target_file_id,
                                file_name, mime_type, size_bytes, status, error, migrated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT (source_user, source_file_id) DO NOTHING
                        """, (
                            r_dict.get("id"),
                            r_dict.get("source_user"),
                            r_dict.get("source_file_id"),
                            r_dict.get("target_file_id"),
                            r_dict.get("file_name"),
                            r_dict.get("mime_type"),
                            r_dict.get("size_bytes", 0),
                            r_dict.get("status"),
                            r_dict.get("error"),
                            r_dict.get("migrated_at"),
                        ))

                    # 6. migrated_contacts
                    for row in cur_sq.execute("SELECT * FROM migrated_contacts").fetchall():
                        r_dict = dict(row)
                        conn_pg.execute("""
                            INSERT INTO migrated_contacts (
                                id, source_user, source_resource_name, target_resource_name,
                                display_name, email_address, status, error, migrated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT (source_user, source_resource_name) DO NOTHING
                        """, (
                            r_dict.get("id"),
                            r_dict.get("source_user"),
                            r_dict.get("source_resource_name"),
                            r_dict.get("target_resource_name"),
                            r_dict.get("display_name"),
                            r_dict.get("email_address"),
                            r_dict.get("status"),
                            r_dict.get("error"),
                            r_dict.get("migrated_at"),
                        ))

                    # 7. migrated_calendar_events
                    for row in cur_sq.execute("SELECT * FROM migrated_calendar_events").fetchall():
                        r_dict = dict(row)
                        conn_pg.execute("""
                            INSERT INTO migrated_calendar_events (
                                id, source_user, source_event_id, target_event_id,
                                summary, start_time, status, error, migrated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT (source_user, source_event_id) DO NOTHING
                        """, (
                            r_dict.get("id"),
                            r_dict.get("source_user"),
                            r_dict.get("source_event_id"),
                            r_dict.get("target_event_id"),
                            r_dict.get("summary"),
                            r_dict.get("start_time"),
                            r_dict.get("status"),
                            r_dict.get("error"),
                            r_dict.get("migrated_at"),
                        ))

                    # Reset serial sequences in PostgreSQL to max(id)
                    for tbl in ["app_users", "migrated_emails", "migrated_drive_folders", "migrated_drive_files", "migrated_contacts", "migrated_calendar_events"]:
                        try:
                            conn_pg.execute(f"SELECT setval(pg_get_serial_sequence('{tbl}', 'id'), COALESCE((SELECT max(id) FROM {tbl}), 1));")
                        except Exception:
                            pass

                conn_sq.close()
                logger.info("[MigrationDB] SQLite state successfully imported into PostgreSQL!")
        except Exception as e:
            logger.warning(f"SQLite to PostgreSQL import notice: {e}")

    # ---------------------------------------------------------
    # User Operations
    # ---------------------------------------------------------
    def register_user(
        self,
        source_user: str,
        target_user: str,
        mail_status: Optional[str] = None,
        drive_status: Optional[str] = None,
        contacts_status: Optional[str] = None,
        calendar_status: Optional[str] = None,
        chat_status: Optional[str] = None,
        created_by: Optional[str] = None,
    ) -> None:
        conn = self._get_connection()
        with conn:
            conn.execute("""
                INSERT INTO migration_users (
                    source_user, target_user, overall_status,
                    mail_status, drive_status, contacts_status, calendar_status, chat_status, created_by
                )
                VALUES (?, ?, 'PENDING', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_user) DO UPDATE SET
                    target_user=excluded.target_user,
                    created_by=CASE WHEN excluded.created_by IS NOT NULL THEN excluded.created_by ELSE migration_users.created_by END,
                    mail_status=CASE
                        WHEN migration_users.mail_status IN ('SUCCESS', 'COMPLETED') AND excluded.mail_status = 'PENDING' THEN migration_users.mail_status
                        WHEN excluded.mail_status IS NOT NULL THEN excluded.mail_status
                        ELSE migration_users.mail_status
                    END,
                    drive_status=CASE
                        WHEN migration_users.drive_status IN ('SUCCESS', 'COMPLETED') AND excluded.drive_status = 'PENDING' THEN migration_users.drive_status
                        WHEN excluded.drive_status IS NOT NULL THEN excluded.drive_status
                        ELSE migration_users.drive_status
                    END,
                    contacts_status=CASE
                        WHEN migration_users.contacts_status IN ('SUCCESS', 'COMPLETED') AND excluded.contacts_status = 'PENDING' THEN migration_users.contacts_status
                        WHEN excluded.contacts_status IS NOT NULL THEN excluded.contacts_status
                        ELSE migration_users.contacts_status
                    END,
                    calendar_status=CASE
                        WHEN migration_users.calendar_status IN ('SUCCESS', 'COMPLETED') AND excluded.calendar_status = 'PENDING' THEN migration_users.calendar_status
                        WHEN excluded.calendar_status IS NOT NULL THEN excluded.calendar_status
                        ELSE migration_users.calendar_status
                    END,
                    chat_status=CASE
                        WHEN migration_users.chat_status IN ('SUCCESS', 'COMPLETED') AND excluded.chat_status = 'PENDING' THEN migration_users.chat_status
                        WHEN excluded.chat_status IS NOT NULL THEN excluded.chat_status
                        ELSE migration_users.chat_status
                    END
            """, (
                source_user.lower(),
                target_user.lower(),
                mail_status or 'PENDING',
                drive_status or 'PENDING',
                contacts_status or 'PENDING',
                calendar_status or 'PENDING',
                chat_status or 'PENDING',
                created_by.lower() if created_by else None,
            ))

    def update_user_status(
        self,
        source_user: str,
        overall_status: Optional[str] = None,
        mail_status: Optional[str] = None,
        drive_status: Optional[str] = None,
        contacts_status: Optional[str] = None,
        calendar_status: Optional[str] = None,
        chat_status: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        conn = self._get_connection()
        fields: List[str] = []
        values: List[Any] = []

        if overall_status is not None:
            fields.append("overall_status = ?")
            values.append(overall_status)
            if overall_status == "IN_PROGRESS":
                fields.append("started_at = ?")
                values.append(datetime.now().isoformat())
            elif overall_status in ("COMPLETED", "FAILED"):
                fields.append("completed_at = ?")
                values.append(datetime.now().isoformat())

        if mail_status is not None:
            fields.append("mail_status = ?")
            values.append(mail_status)

        if drive_status is not None:
            fields.append("drive_status = ?")
            values.append(drive_status)

        if contacts_status is not None:
            fields.append("contacts_status = ?")
            values.append(contacts_status)

        if calendar_status is not None:
            fields.append("calendar_status = ?")
            values.append(calendar_status)

        if chat_status is not None:
            fields.append("chat_status = ?")
            values.append(chat_status)

        if error is not None:
            fields.append("last_error = ?")
            values.append(error)

        if not fields:
            return

        values.append(source_user.lower())
        query = f"UPDATE migration_users SET {', '.join(fields)} WHERE source_user = ?"
        with conn:
            conn.execute(query, tuple(values))

    def get_user_status(self, source_user: str) -> Optional[Dict[str, Any]]:
        conn = self._get_connection()
        cursor = conn.execute("SELECT * FROM migration_users WHERE source_user = ?", (source_user.lower(),))
        row = cursor.fetchone()
        return dict(row) if row else None

    def set_user_discovered_totals(
        self,
        source_user: str,
        drive_files: Optional[int] = None,
        drive_bytes: Optional[int] = None,
        contacts_count: Optional[int] = None,
        calendar_count: Optional[int] = None,
        email_count: Optional[int] = None,
        email_bytes: Optional[int] = None,
        chat_spaces_count: Optional[int] = None,
        chat_messages_count: Optional[int] = None,
    ) -> None:
        """Stores discovered total items/bytes for a user to calculate remaining work."""
        conn = self._get_connection()
        fields: List[str] = []
        values: List[Any] = []

        if drive_files is not None:
            fields.append("total_drive_files = ?")
            values.append(drive_files)
        if drive_bytes is not None:
            fields.append("total_drive_bytes = ?")
            values.append(drive_bytes)
        if contacts_count is not None:
            fields.append("total_contacts = ?")
            values.append(contacts_count)
        if calendar_count is not None:
            fields.append("total_calendar_events = ?")
            values.append(calendar_count)
        if email_count is not None:
            fields.append("total_emails = ?")
            values.append(email_count)
        if email_bytes is not None:
            fields.append("total_email_bytes = ?")
            values.append(email_bytes)
        if chat_spaces_count is not None:
            fields.append("total_chat_spaces = ?")
            values.append(chat_spaces_count)
        if chat_messages_count is not None:
            fields.append("total_chat_messages = ?")
            values.append(chat_messages_count)

        if not fields:
            return

        values.append(source_user.lower())
        query = f"UPDATE migration_users SET {', '.join(fields)} WHERE source_user = ?"
        with conn:
            conn.execute(query, tuple(values))

    # ---------------------------------------------------------
    # Email Operations
    # ---------------------------------------------------------
    def is_email_migrated(self, source_user: str, source_message_id: str) -> bool:
        conn = self._get_connection()
        cursor = conn.execute(
            "SELECT 1 FROM migrated_emails WHERE source_user = ? AND source_message_id = ? AND status = 'SUCCESS'",
            (source_user.lower(), source_message_id),
        )
        return cursor.fetchone() is not None

    def get_migrated_email_ids(self, source_user: str) -> Set[str]:
        conn = self._get_connection()
        cursor = conn.execute(
            "SELECT source_message_id FROM migrated_emails WHERE source_user = ? AND status = 'SUCCESS'",
            (source_user.lower(),),
        )
        return {row[0] for row in cursor.fetchall()}

    def record_email_migration(
        self,
        source_user: str,
        source_message_id: str,
        target_message_id: Optional[str],
        status: str,
        subject: Optional[str] = None,
        internal_date: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        conn = self._get_connection()
        now = datetime.now().isoformat()
        with conn:
            conn.execute("""
                INSERT INTO migrated_emails (
                    source_user, source_message_id, target_message_id,
                    subject, internal_date, status, error, migrated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_user, source_message_id) DO UPDATE SET
                    target_message_id = excluded.target_message_id,
                    status = excluded.status,
                    error = excluded.error,
                    migrated_at = excluded.migrated_at
            """, (source_user.lower(), source_message_id, target_message_id, subject, internal_date, status, error, now))

        # Record detailed item audit log
        self.record_audit_log(
            service="mail",
            source_user=source_user,
            item_id=source_message_id,
            item_name=subject,
            status=status,
            details=error if error else (f"Target ID: {target_message_id}" if target_message_id else "Migrated")
        )

    # ---------------------------------------------------------
    # Drive Operations
    # ---------------------------------------------------------
    def get_folder_mapping(self, source_user: str, source_folder_id: str) -> Optional[str]:
        conn = self._get_connection()
        cursor = conn.execute(
            "SELECT target_folder_id FROM migrated_drive_folders WHERE source_user = ? AND source_folder_id = ?",
            (source_user.lower(), source_folder_id),
        )
        row = cursor.fetchone()
        return row[0] if row else None

    def record_folder_mapping(
        self,
        source_user: str,
        source_folder_id: str,
        target_folder_id: str,
        folder_name: str,
        parent_source_id: Optional[str] = None,
    ) -> None:
        conn = self._get_connection()
        now = datetime.now().isoformat()
        with conn:
            conn.execute("""
                INSERT INTO migrated_drive_folders (
                    source_user, source_folder_id, target_folder_id,
                    folder_name, parent_source_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_user, source_folder_id) DO UPDATE SET
                    target_folder_id = excluded.target_folder_id,
                    created_at = excluded.created_at
            """, (source_user.lower(), source_folder_id, target_folder_id, folder_name, parent_source_id, now))

        self.record_audit_log(
            service="drive",
            source_user=source_user,
            item_id=source_folder_id,
            item_name=folder_name,
            status="SUCCESS",
            details=f"Folder mapped -> Target: {target_folder_id}"
        )

    def is_file_migrated(self, source_user: str, source_file_id: str) -> bool:
        conn = self._get_connection()
        cursor = conn.execute(
            "SELECT 1 FROM migrated_drive_files WHERE source_user = ? AND source_file_id = ? AND status = 'SUCCESS'",
            (source_user.lower(), source_file_id),
        )
        return cursor.fetchone() is not None

    def get_migrated_file_target_id(self, source_user: str, source_file_id: str) -> Optional[str]:
        conn = self._get_connection()
        row = conn.execute(
            "SELECT target_file_id FROM migrated_drive_files WHERE source_user = ? AND source_file_id = ? AND status = 'SUCCESS'",
            (source_user.lower(), source_file_id),
        ).fetchone()
        return row[0] if row and row[0] else None

    def record_file_migration(
        self,
        source_user: str,
        source_file_id: str,
        target_file_id: Optional[str],
        file_name: str,
        mime_type: str,
        size_bytes: int,
        status: str,
        error: Optional[str] = None,
    ) -> None:
        conn = self._get_connection()
        now = datetime.now().isoformat()
        with conn:
            conn.execute("""
                INSERT INTO migrated_drive_files (
                    source_user, source_file_id, target_file_id,
                    file_name, mime_type, size_bytes, status, error, migrated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_user, source_file_id) DO UPDATE SET
                    target_file_id = excluded.target_file_id,
                    status = excluded.status,
                    error = excluded.error,
                    migrated_at = excluded.migrated_at
            """, (source_user.lower(), source_file_id, target_file_id, file_name, mime_type, size_bytes, status, error, now))

        self.record_audit_log(
            service="drive",
            source_user=source_user,
            item_id=source_file_id,
            item_name=file_name,
            status=status,
            details=error if error else f"File migrated ({size_bytes} bytes) -> Target: {target_file_id}"
        )

    # ---------------------------------------------------------
    # Contacts Operations
    # ---------------------------------------------------------
    def is_contact_migrated(self, source_user: str, source_resource_name: str) -> bool:
        conn = self._get_connection()
        cursor = conn.execute(
            "SELECT 1 FROM migrated_contacts WHERE source_user = ? AND source_resource_name = ? AND status = 'SUCCESS'",
            (source_user.lower(), source_resource_name),
        )
        return cursor.fetchone() is not None

    def record_contact_migration(
        self,
        source_user: str,
        source_resource_name: str,
        target_resource_name: Optional[str],
        display_name: Optional[str],
        email_address: Optional[str],
        status: str,
        error: Optional[str] = None,
    ) -> None:
        conn = self._get_connection()
        now = datetime.now().isoformat()
        with conn:
            conn.execute("""
                INSERT INTO migrated_contacts (
                    source_user, source_resource_name, target_resource_name,
                    display_name, email_address, status, error, migrated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_user, source_resource_name) DO UPDATE SET
                    target_resource_name = excluded.target_resource_name,
                    status = excluded.status,
                    error = excluded.error,
                    migrated_at = excluded.migrated_at
            """, (source_user.lower(), source_resource_name, target_resource_name, display_name, email_address, status, error, now))

        self.record_audit_log(
            service="contacts",
            source_user=source_user,
            item_id=source_resource_name,
            item_name=display_name or email_address,
            status=status,
            details=error if error else f"Contact migrated -> Target: {target_resource_name}"
        )

    # ---------------------------------------------------------
    # Calendar Operations
    # ---------------------------------------------------------
    def is_calendar_event_migrated(self, source_user: str, source_event_id: str) -> bool:
        conn = self._get_connection()
        cursor = conn.execute(
            "SELECT 1 FROM migrated_calendar_events WHERE source_user = ? AND source_event_id = ? AND status = 'SUCCESS'",
            (source_user.lower(), source_event_id),
        )
        return cursor.fetchone() is not None

    def record_calendar_migration(
        self,
        source_user: str,
        source_event_id: str,
        target_event_id: Optional[str],
        summary: Optional[str],
        start_time: Optional[str],
        status: str,
        error: Optional[str] = None,
    ) -> None:
        conn = self._get_connection()
        now = datetime.now().isoformat()
        with conn:
            conn.execute("""
                INSERT INTO migrated_calendar_events (
                    source_user, source_event_id, target_event_id,
                    summary, start_time, status, error, migrated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_user, source_event_id) DO UPDATE SET
                    target_event_id = excluded.target_event_id,
                    status = excluded.status,
                    error = excluded.error,
                    migrated_at = excluded.migrated_at
            """, (source_user.lower(), source_event_id, target_event_id, summary, start_time, status, error, now))

        self.record_audit_log(
            service="calendar",
            source_user=source_user,
            item_id=source_event_id,
            item_name=summary,
            status=status,
            details=error if error else f"Event migrated ({start_time}) -> Target: {target_event_id}"
        )

    # ---------------------------------------------------------
    # Google Chat Operations (Spaces & Messages Import Mode)
    # ---------------------------------------------------------
    def get_chat_space_mapping(self, source_space_id: str) -> Optional[Dict[str, Any]]:
        conn = self._get_connection()
        row = conn.execute(
            "SELECT * FROM migrated_chat_spaces WHERE source_space_id = ?",
            (source_space_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_chat_space_by_id(self, space_row_id: int) -> Optional[Dict[str, Any]]:
        conn = self._get_connection()
        row = conn.execute("SELECT * FROM migrated_chat_spaces WHERE id = ?", (space_row_id,)).fetchone()
        return dict(row) if row else None

    def record_chat_space(
        self,
        source_user: str,
        target_user: Optional[str],
        source_space_id: str,
        target_space_name: Optional[str],
        display_name: Optional[str],
        space_type: str,
        import_mode: bool,
        status: str,
        message_count: int = 0,
        member_count: int = 0,
        import_expire_time: Optional[str] = None,
        error: Optional[str] = None,
        completed_at: Optional[str] = None,
    ) -> None:
        conn = self._get_connection()
        now = datetime.utcnow().isoformat()
        with conn:
            conn.execute("""
                INSERT INTO migrated_chat_spaces (
                    source_user, target_user, source_space_id, target_space_name,
                    display_name, space_type, import_mode, status,
                    message_count, member_count, import_expire_time, error,
                    created_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_space_id) DO UPDATE SET
                    target_space_name = COALESCE(excluded.target_space_name, migrated_chat_spaces.target_space_name),
                    display_name = COALESCE(excluded.display_name, migrated_chat_spaces.display_name),
                    import_mode = excluded.import_mode,
                    status = excluded.status,
                    message_count = CASE WHEN excluded.message_count > migrated_chat_spaces.message_count THEN excluded.message_count ELSE migrated_chat_spaces.message_count END,
                    member_count = CASE WHEN excluded.member_count > migrated_chat_spaces.member_count THEN excluded.member_count ELSE migrated_chat_spaces.member_count END,
                    import_expire_time = COALESCE(excluded.import_expire_time, migrated_chat_spaces.import_expire_time),
                    error = excluded.error,
                    completed_at = COALESCE(excluded.completed_at, migrated_chat_spaces.completed_at)
            """, (
                source_user.lower(),
                target_user.lower() if target_user else None,
                source_space_id,
                target_space_name,
                display_name,
                space_type,
                1 if import_mode else 0,
                status,
                message_count,
                member_count,
                import_expire_time,
                error,
                now,
                completed_at,
            ))

    def list_chat_spaces(self, filter_user: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
        conn = self._get_connection()
        if filter_user:
            fu = filter_user.strip().lower()
            rows = conn.execute(
                """
                SELECT s.* FROM migrated_chat_spaces s
                LEFT JOIN migration_users u ON LOWER(s.source_user) = LOWER(u.source_user)
                WHERE LOWER(s.source_user) = ?
                   OR LOWER(COALESCE(s.target_user, '')) = ?
                   OR LOWER(COALESCE(u.created_by, '')) = ?
                ORDER BY s.id DESC LIMIT ?
                """,
                (fu, fu, fu, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM migrated_chat_spaces ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_chat_space_record(self, space_row_id: int) -> bool:
        conn = self._get_connection()
        row = conn.execute("SELECT source_space_id FROM migrated_chat_spaces WHERE id = ?", (space_row_id,)).fetchone()
        if not row:
            return False
        src_sp_id = row[0] if isinstance(row, (list, tuple)) else row["source_space_id"]
        with conn:
            conn.execute("DELETE FROM migrated_chat_messages WHERE source_space_id = ?", (src_sp_id,))
            conn.execute("DELETE FROM migrated_chat_spaces WHERE id = ?", (space_row_id,))
        return True

    def is_chat_message_migrated(self, source_space_id: str, source_message_id: str) -> bool:
        conn = self._get_connection()
        row = conn.execute(
            "SELECT 1 FROM migrated_chat_messages WHERE source_space_id = ? AND source_message_id = ? AND status = 'SUCCESS'",
            (source_space_id, source_message_id),
        ).fetchone()
        return row is not None

    def get_migrated_chat_message_ids(self, source_space_id: str) -> Set[str]:
        conn = self._get_connection()
        rows = conn.execute(
            "SELECT source_message_id FROM migrated_chat_messages WHERE source_space_id = ? AND status = 'SUCCESS'",
            (source_space_id,),
        ).fetchall()
        return {r[0] for r in rows}

    def get_latest_chat_message_time(self, source_space_id: str) -> Optional[str]:
        conn = self._get_connection()
        row = conn.execute(
            "SELECT MAX(message_create_time) FROM migrated_chat_messages WHERE source_space_id = ? AND status = 'SUCCESS'",
            (source_space_id,),
        ).fetchone()
        return row[0] if row and row[0] else None

    def record_chat_message_migration(
        self,
        source_user: str,
        source_space_id: str,
        source_message_id: str,
        target_message_name: Optional[str],
        sender_email: Optional[str],
        message_create_time: Optional[str],
        status: str,
        error: Optional[str] = None,
    ) -> None:
        conn = self._get_connection()
        now = datetime.utcnow().isoformat()
        with conn:
            conn.execute("""
                INSERT INTO migrated_chat_messages (
                    source_user, source_space_id, source_message_id, target_message_name,
                    sender_email, message_create_time, status, error, migrated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_space_id, source_message_id) DO UPDATE SET
                    target_message_name = excluded.target_message_name,
                    sender_email = excluded.sender_email,
                    message_create_time = excluded.message_create_time,
                    status = excluded.status,
                    error = excluded.error,
                    migrated_at = excluded.migrated_at
            """, (
                source_user.lower(),
                source_space_id,
                source_message_id,
                target_message_name,
                sender_email,
                message_create_time,
                status,
                error,
                now,
            ))

        if status != "SUCCESS":
            self.record_audit_log(
                service="chat",
                source_user=source_user,
                item_id=source_message_id,
                item_name=f"{source_space_id}",
                status=status,
                details=error or f"Chat message import status: {status}",
            )

    # ---------------------------------------------------------
    # Audit Logs
    # ---------------------------------------------------------
    def record_audit_log(
        self,
        service: str,
        source_user: Optional[str] = None,
        target_user: Optional[str] = None,
        item_id: Optional[str] = None,
        item_name: Optional[str] = None,
        status: str = "SUCCESS",
        details: Optional[str] = None,
    ) -> None:
        """Records an audit log entry for migration activity."""
        try:
            conn = self._get_connection()
            now = datetime.utcnow().isoformat()
            with conn:
                conn.execute("""
                    INSERT INTO migration_audit_logs (
                        timestamp, service, source_user, target_user,
                        item_id, item_name, status, details, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    now,
                    service.lower(),
                    source_user.lower() if source_user else None,
                    target_user.lower() if target_user else None,
                    item_id,
                    item_name,
                    status.upper(),
                    details,
                    now,
                ))
        except Exception as e:
            logger.warning(f"Failed to record audit log: {e}")

    def get_audit_logs(
        self,
        service: Optional[str] = None,
        source_user: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        allowed_users: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        conn = self._get_connection()
        query = "SELECT * FROM migration_audit_logs WHERE 1=1"
        params: List[Any] = []
        if service:
            query += " AND LOWER(service) = ?"
            params.append(service.strip().lower())
        if source_user:
            query += " AND LOWER(source_user) = ?"
            params.append(source_user.strip().lower())
        elif allowed_users is not None:
            if not allowed_users:
                return []
            placeholders = ", ".join(["?"] * len(allowed_users))
            query += f" AND LOWER(source_user) IN ({placeholders})"
            params.extend([u.strip().lower() for u in allowed_users])

        if status:
            query += " AND UPPER(status) = ?"
            params.append(status.strip().upper())
        query += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([min(max(1, limit), 1000), max(0, offset)])
        rows = conn.execute(query, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def get_audit_stats(
        self,
        source_user: Optional[str] = None,
        allowed_users: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        conn = self._get_connection()
        where_conditions: List[str] = []
        params: List[Any] = []
        if source_user:
            where_conditions.append("LOWER(source_user) = ?")
            params.append(source_user.strip().lower())
        elif allowed_users is not None:
            if not allowed_users:
                return {"total_logs": 0, "by_service": {}, "by_status": {}}
            placeholders = ", ".join(["?"] * len(allowed_users))
            where_conditions.append(f"LOWER(source_user) IN ({placeholders})")
            params.extend([u.strip().lower() for u in allowed_users])

        where_clause = f" WHERE {' AND '.join(where_conditions)}" if where_conditions else ""

        total = conn.execute(f"SELECT COUNT(*) FROM migration_audit_logs{where_clause}", tuple(params)).fetchone()[0]
        by_service = conn.execute(f"SELECT service, count(*) FROM migration_audit_logs{where_clause} GROUP BY service", tuple(params)).fetchall()
        by_status = conn.execute(f"SELECT status, count(*) FROM migration_audit_logs{where_clause} GROUP BY status", tuple(params)).fetchall()

        return {
            "total_logs": total,
            "by_service": {r[0]: r[1] for r in by_service},
            "by_status": {r[0]: r[1] for r in by_status},
        }

    # ---------------------------------------------------------
    # Analytics, Reporting & Retries
    # ---------------------------------------------------------
    def invalidate_stats_cache(self) -> None:
        """Clears in-memory cached stats so the next query re-computes immediately."""
        with self._cache_lock:
            self._summary_stats_time = 0.0
            self._user_stats_time = 0.0

    def get_summary_stats(self) -> Dict[str, Any]:
        now = time.time()
        with self._cache_lock:
            if self._summary_stats_cache is not None and (now - self._summary_stats_time < 5.0):
                return dict(self._summary_stats_cache)

        conn = self._get_connection()
        stats: Dict[str, Any] = {}

        # User stats
        user_counts = conn.execute("""
            SELECT overall_status, COUNT(*) as cnt FROM migration_users GROUP BY overall_status
        """).fetchall()
        stats["users"] = {r["overall_status"]: r["cnt"] for r in user_counts}
        stats["total_users"] = sum(stats["users"].values())

        # Email stats
        email_counts = conn.execute("""
            SELECT status, COUNT(*) as cnt FROM migrated_emails GROUP BY status
        """).fetchall()
        stats["emails"] = {r["status"]: r["cnt"] for r in email_counts}

        # Drive stats
        drive_counts = conn.execute("""
            SELECT status, COUNT(*) as cnt, COALESCE(SUM(size_bytes), 0) as total_bytes
            FROM migrated_drive_files GROUP BY status
        """).fetchall()
        stats["drive"] = {r["status"]: {"count": r["cnt"], "bytes": r["total_bytes"]} for r in drive_counts}

        # Contacts stats
        contact_counts = conn.execute("""
            SELECT status, COUNT(*) as cnt FROM migrated_contacts GROUP BY status
        """).fetchall()
        stats["contacts"] = {r["status"]: r["cnt"] for r in contact_counts}

        # Calendar stats
        cal_counts = conn.execute("""
            SELECT status, COUNT(*) as cnt FROM migrated_calendar_events GROUP BY status
        """).fetchall()
        stats["calendar"] = {r["status"]: r["cnt"] for r in cal_counts}

        # Google Chat stats
        chat_msg_counts = conn.execute("""
            SELECT status, COUNT(*) as cnt FROM migrated_chat_messages GROUP BY status
        """).fetchall()
        stats["chat"] = {r["status"]: r["cnt"] for r in chat_msg_counts}

        chat_space_counts = conn.execute("""
            SELECT status, COUNT(*) as cnt FROM migrated_chat_spaces GROUP BY status
        """).fetchall()
        stats["chat_spaces"] = {r["status"]: r["cnt"] for r in chat_space_counts}

        # Discovered vs Migrated totals summary
        migrated_bytes = stats.get("drive", {}).get("SUCCESS", {}).get("bytes", 0)
        migrated_files = stats.get("drive", {}).get("SUCCESS", {}).get("count", 0)
        migrated_contacts = stats.get("contacts", {}).get("SUCCESS", 0)
        migrated_calendar = stats.get("calendar", {}).get("SUCCESS", 0)
        migrated_emails = stats.get("emails", {}).get("SUCCESS", 0)
        migrated_chat_messages = stats.get("chat", {}).get("SUCCESS", 0)
        migrated_chat_spaces = stats.get("chat_spaces", {}).get("COMPLETED", 0) + stats.get("chat_spaces", {}).get("IMPORTING", 0)

        # Discovered sums across migration_users
        disc_row = conn.execute("""
            SELECT 
                COALESCE(SUM(total_drive_files), 0) as disc_files,
                COALESCE(SUM(total_drive_bytes), 0) as disc_bytes,
                COALESCE(SUM(total_contacts), 0) as disc_contacts,
                COALESCE(SUM(total_calendar_events), 0) as disc_calendar,
                COALESCE(SUM(total_emails), 0) as disc_emails,
                COALESCE(SUM(total_email_bytes), 0) as disc_email_bytes,
                COALESCE(SUM(total_chat_spaces), 0) as disc_chat_spaces,
                COALESCE(SUM(total_chat_messages), 0) as disc_chat_messages
            FROM migration_users
        """).fetchone()

        discovered_bytes = int(disc_row["disc_bytes"] or 0) if disc_row else 0
        discovered_files = int(disc_row["disc_files"] or 0) if disc_row else 0
        discovered_contacts = int(disc_row["disc_contacts"] or 0) if disc_row else 0
        discovered_calendar = int(disc_row["disc_calendar"] or 0) if disc_row else 0
        discovered_chat_spaces = int(disc_row["disc_chat_spaces"] or 0) if disc_row else 0
        discovered_chat_messages = int(disc_row["disc_chat_messages"] or 0) if disc_row else 0

        # Source totals across all accounts
        source_bytes = max(discovered_bytes, migrated_bytes)
        source_files = max(discovered_files, migrated_files)
        source_contacts = max(discovered_contacts, migrated_contacts)
        source_calendar = max(discovered_calendar, migrated_calendar)
        source_emails = max(int(disc_row["disc_emails"] or 0) if disc_row else 0, migrated_emails)
        source_chat_spaces = max(discovered_chat_spaces, migrated_chat_spaces)
        source_chat_messages = max(discovered_chat_messages, migrated_chat_messages)

        # Remaining work calculation
        remaining_bytes = max(0, discovered_bytes - migrated_bytes) if discovered_bytes > 0 else 0
        remaining_files = max(0, discovered_files - migrated_files) if discovered_files > 0 else 0
        remaining_contacts = max(0, discovered_contacts - migrated_contacts) if discovered_contacts > 0 else 0
        remaining_calendar = max(0, discovered_calendar - migrated_calendar) if discovered_calendar > 0 else 0
        remaining_emails = max(0, source_emails - migrated_emails) if source_emails > 0 else 0
        remaining_chat_messages = max(0, source_chat_messages - migrated_chat_messages) if source_chat_messages > 0 else 0
        remaining_items = remaining_files + remaining_contacts + remaining_calendar + remaining_emails + remaining_chat_messages

        # Accounts completed vs remaining
        completed_accounts = stats["users"].get("COMPLETED", 0) + stats["users"].get("SUCCESS", 0)
        remaining_accounts = max(0, stats["total_users"] - completed_accounts)

        stats["totals"] = {
            "source_bytes": source_bytes,
            "source_files": source_files,
            "source_contacts": source_contacts,
            "source_calendar_events": source_calendar,
            "source_emails": source_emails,
            "source_chat_spaces": source_chat_spaces,
            "source_chat_messages": source_chat_messages,
            "source_total_items": source_files + source_contacts + source_calendar + source_emails + source_chat_messages,
            "migrated_bytes": migrated_bytes,
            "migrated_files": migrated_files,
            "migrated_contacts": migrated_contacts,
            "migrated_calendar_events": migrated_calendar,
            "migrated_emails": migrated_emails,
            "migrated_chat_spaces": migrated_chat_spaces,
            "migrated_chat_messages": migrated_chat_messages,
            "total_items_migrated": migrated_files + migrated_contacts + migrated_calendar + migrated_emails + migrated_chat_messages,
            "discovered_bytes": discovered_bytes,
            "discovered_files": discovered_files,
            "discovered_contacts": discovered_contacts,
            "discovered_calendar": discovered_calendar,
            "discovered_chat_messages": discovered_chat_messages,
            "remaining_bytes": remaining_bytes,
            "remaining_files": remaining_files,
            "remaining_contacts": remaining_contacts,
            "remaining_calendar": remaining_calendar,
            "remaining_emails": remaining_emails,
            "remaining_chat_messages": remaining_chat_messages,
            "remaining_items": remaining_items,
            "completed_accounts": completed_accounts,
            "remaining_accounts": remaining_accounts,
        }

        with self._cache_lock:
            self._summary_stats_cache = dict(stats)
            self._summary_stats_time = time.time()

        return stats

    def get_all_users_list(self, filter_user: Optional[str] = None) -> List[Dict[str, Any]]:
        conn = self._get_connection()
        if filter_user:
            fu = filter_user.strip().lower()
            rows = conn.execute("""
                SELECT * FROM migration_users 
                WHERE LOWER(source_user) = ? 
                   OR LOWER(target_user) = ? 
                   OR LOWER(COALESCE(created_by, '')) = ?
                ORDER BY source_user ASC
            """, (fu, fu, fu)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM migration_users ORDER BY source_user ASC").fetchall()
        users = [dict(r) for r in rows]
        if not users:
            return []

        # Fast indexed aggregations per user (cached with 5-second TTL to prevent constant disk scans)
        now = time.time()
        cached_aggregations = None
        with self._cache_lock:
            if self._user_stats_cache is not None and (now - self._user_stats_time < 5.0):
                cached_aggregations = self._user_stats_cache

        if cached_aggregations is not None:
            drive_stats, contacts_stats, calendar_stats, email_stats, chat_stats = cached_aggregations
        else:
            drive_stats = {
                r["source_user"]: {
                    "files": int(r["cnt"] or 0),
                    "bytes": int(r["bytes"] or 0),
                    "failed": int(r["failed"] or 0),
                }
                for r in conn.execute("""
                    SELECT source_user,
                           SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) as cnt,
                           SUM(CASE WHEN status = 'SUCCESS' THEN size_bytes ELSE 0 END) as bytes,
                           SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) as failed
                    FROM migrated_drive_files
                    GROUP BY source_user
                """).fetchall()
            }

            contacts_stats = {
                r["source_user"]: {
                    "count": int(r["cnt"] or 0),
                    "failed": int(r["failed"] or 0),
                }
                for r in conn.execute("""
                    SELECT source_user,
                           SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) as cnt,
                           SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) as failed
                    FROM migrated_contacts
                    GROUP BY source_user
                """).fetchall()
            }

            calendar_stats = {
                r["source_user"]: {
                    "count": int(r["cnt"] or 0),
                    "failed": int(r["failed"] or 0),
                }
                for r in conn.execute("""
                    SELECT source_user,
                           SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) as cnt,
                           SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) as failed
                    FROM migrated_calendar_events
                    GROUP BY source_user
                """).fetchall()
            }

            email_stats = {
                r["source_user"]: {
                    "count": int(r["cnt"] or 0),
                    "failed": int(r["failed"] or 0),
                }
                for r in conn.execute("""
                    SELECT source_user,
                           SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) as cnt,
                           SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) as failed
                    FROM migrated_emails
                    GROUP BY source_user
                """).fetchall()
            }

            chat_stats = {
                r["source_user"]: {
                    "count": int(r["cnt"] or 0),
                    "failed": int(r["failed"] or 0),
                }
                for r in conn.execute("""
                    SELECT source_user,
                           SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) as cnt,
                           SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) as failed
                    FROM migrated_chat_messages
                    GROUP BY source_user
                """).fetchall()
            }

            with self._cache_lock:
                self._user_stats_cache = (drive_stats, contacts_stats, calendar_stats, email_stats, chat_stats)
                self._user_stats_time = time.time()

        for u in users:
            s_user = u["source_user"]
            ds = drive_stats.get(s_user, {"files": 0, "bytes": 0, "failed": 0})
            cs = contacts_stats.get(s_user, {"count": 0, "failed": 0})
            cals = calendar_stats.get(s_user, {"count": 0, "failed": 0})
            es = email_stats.get(s_user, {"count": 0, "failed": 0})
            chs = chat_stats.get(s_user, {"count": 0, "failed": 0})

            u["drive_files_migrated"] = ds["files"]
            u["drive_bytes_migrated"] = ds["bytes"]
            u["drive_files_failed"] = ds["failed"]

            u["contacts_migrated"] = cs["count"]
            u["contacts_failed"] = cs["failed"]

            u["calendar_events_migrated"] = cals["count"]
            u["calendar_events_failed"] = cals["failed"]

            u["emails_migrated"] = es["count"]
            u["emails_failed"] = es["failed"]

            u["chat_messages_migrated"] = chs["count"]
            u["chat_messages_failed"] = chs["failed"]

            # Totals
            u["total_bytes_migrated"] = ds["bytes"]
            u["total_items_migrated"] = ds["files"] + cs["count"] + cals["count"] + es["count"] + chs["count"]

            # Source totals and remaining for this user
            tot_df = int(u.get("total_drive_files") or 0)
            tot_db = int(u.get("total_drive_bytes") or 0)
            tot_cnt = int(u.get("total_contacts") or 0)
            tot_cal = int(u.get("total_calendar_events") or 0)
            tot_chat_msgs = int(u.get("total_chat_messages") or 0)

            u["source_total_bytes"] = tot_db
            u["source_total_items"] = tot_df + tot_cnt + tot_cal + int(u.get("total_emails") or 0) + tot_chat_msgs

            u["drive_files_remaining"] = max(0, tot_df - ds["files"]) if tot_df > 0 else 0
            u["drive_bytes_remaining"] = max(0, tot_db - ds["bytes"]) if tot_db > 0 else 0
            u["contacts_remaining"] = max(0, tot_cnt - cs["count"]) if tot_cnt > 0 else 0
            u["calendar_events_remaining"] = max(0, tot_cal - cals["count"]) if tot_cal > 0 else 0
            u["chat_messages_remaining"] = max(0, tot_chat_msgs - chs["count"]) if tot_chat_msgs > 0 else 0
            tot_emails = int(u.get("total_emails") or 0)
            u["emails_remaining"] = max(0, tot_emails - es["count"]) if tot_emails > 0 else 0
            u["total_items_remaining"] = (
                u["drive_files_remaining"] + u["contacts_remaining"] + u["calendar_events_remaining"] + u["emails_remaining"] + u["chat_messages_remaining"]
            )
            u["total_bytes_remaining"] = u["drive_bytes_remaining"]

            # Dynamic status reconciliation based on verified database items
            raw_chat_st = (u.get("chat_status") or "PENDING").upper()
            if raw_chat_st not in ("SKIPPED", "NOT_SELECTED", "DISABLED"):
                if tot_chat_msgs > 0 and chs["count"] >= tot_chat_msgs and chs["failed"] == 0:
                    u["chat_status"] = "SUCCESS"
                elif chs["failed"] > 0:
                    u["chat_status"] = "PARTIAL"
                elif tot_chat_msgs > 0 and 0 < chs["count"] < tot_chat_msgs and raw_chat_st != "IN_PROGRESS":
                    u["chat_status"] = "PARTIAL"

            # Dynamic status reconciliation based on verified database items
            raw_cal_st = (u.get("calendar_status") or "PENDING").upper()
            if raw_cal_st not in ("SKIPPED", "NOT_SELECTED", "DISABLED"):
                if tot_cal > 0 and cals["count"] >= tot_cal and cals["failed"] == 0:
                    u["calendar_status"] = "SUCCESS"
                elif cals["failed"] > 0:
                    u["calendar_status"] = "PARTIAL"
                elif tot_cal > 0 and 0 < cals["count"] < tot_cal and raw_cal_st != "IN_PROGRESS":
                    u["calendar_status"] = "PARTIAL"
                elif tot_cal == 0 and (tot_df > 0 or tot_cnt > 0 or u.get("drive_status") not in ("PENDING", None)):
                    u["calendar_status"] = "SUCCESS"

            raw_cnt_st = (u.get("contacts_status") or "PENDING").upper()
            if raw_cnt_st not in ("SKIPPED", "NOT_SELECTED", "DISABLED"):
                if tot_cnt > 0 and cs["count"] >= tot_cnt and cs["failed"] == 0:
                    u["contacts_status"] = "SUCCESS"
                elif cs["failed"] > 0:
                    u["contacts_status"] = "PARTIAL"
                elif tot_cnt > 0 and 0 < cs["count"] < tot_cnt and raw_cnt_st != "IN_PROGRESS":
                    u["contacts_status"] = "PARTIAL"
                elif tot_cnt == 0 and (tot_df > 0 or tot_cal > 0 or u.get("drive_status") not in ("PENDING", None)):
                    u["contacts_status"] = "SUCCESS"

            raw_drv_st = (u.get("drive_status") or "PENDING").upper()
            if raw_drv_st not in ("SKIPPED", "NOT_SELECTED", "DISABLED"):
                if tot_df > 0 and ds["files"] >= tot_df and ds["failed"] == 0:
                    u["drive_status"] = "SUCCESS"
                elif ds["failed"] > 0 and ds["files"] > 0:
                    u["drive_status"] = "PARTIAL"
                elif tot_df > 0 and 0 < ds["files"] < tot_df and raw_drv_st != "IN_PROGRESS":
                    u["drive_status"] = "PARTIAL"

        return users

    def get_failed_items(self) -> Dict[str, List[Dict[str, Any]]]:
        conn = self._get_connection()
        failures: Dict[str, List[Dict[str, Any]]] = {
            "emails": [dict(r) for r in conn.execute("SELECT * FROM migrated_emails WHERE status = 'FAILED'").fetchall()],
            "files": [dict(r) for r in conn.execute("SELECT * FROM migrated_drive_files WHERE status = 'FAILED'").fetchall()],
            "contacts": [dict(r) for r in conn.execute("SELECT * FROM migrated_contacts WHERE status = 'FAILED'").fetchall()],
            "calendar": [dict(r) for r in conn.execute("SELECT * FROM migrated_calendar_events WHERE status = 'FAILED'").fetchall()],
            "chat": [dict(r) for r in conn.execute("SELECT * FROM migrated_chat_messages WHERE status = 'FAILED'").fetchall()],
        }
        return failures

    def clear_failed_status_for_retry(self, filter_user: Optional[str] = None) -> Tuple[int, int, int, int, int]:
        """Resets failed items back to PENDING/NULL so retry command will reprocess them."""
        conn = self._get_connection()
        allowed_users = None
        if filter_user:
            allowed_users = [u["source_user"].strip().lower() for u in self.get_all_users_list(filter_user=filter_user)]
            if not allowed_users:
                return (0, 0, 0, 0, 0)

        with conn:
            if allowed_users:
                user_ph = ", ".join(["?"] * len(allowed_users))
                e = conn.execute(f"DELETE FROM migrated_emails WHERE status = 'FAILED' AND LOWER(source_user) IN ({user_ph})", tuple(allowed_users)).rowcount
                f = conn.execute(f"DELETE FROM migrated_drive_files WHERE status = 'FAILED' AND LOWER(source_user) IN ({user_ph})", tuple(allowed_users)).rowcount
                c = conn.execute(f"DELETE FROM migrated_contacts WHERE status = 'FAILED' AND LOWER(source_user) IN ({user_ph})", tuple(allowed_users)).rowcount
                cal = conn.execute(f"DELETE FROM migrated_calendar_events WHERE status = 'FAILED' AND LOWER(source_user) IN ({user_ph})", tuple(allowed_users)).rowcount
                ch = conn.execute(f"DELETE FROM migrated_chat_messages WHERE status = 'FAILED' AND LOWER(source_user) IN ({user_ph})", tuple(allowed_users)).rowcount
                conn.execute(f"""
                    UPDATE migration_users
                    SET overall_status = 'PENDING',
                        drive_status = CASE WHEN drive_status IN ('FAILED', 'IN_PROGRESS') THEN 'PENDING' ELSE drive_status END,
                        contacts_status = CASE WHEN contacts_status IN ('FAILED', 'IN_PROGRESS') THEN 'PENDING' ELSE contacts_status END,
                        calendar_status = CASE WHEN calendar_status IN ('FAILED', 'IN_PROGRESS') THEN 'PENDING' ELSE calendar_status END,
                        chat_status = CASE WHEN chat_status IN ('FAILED', 'IN_PROGRESS') THEN 'PENDING' ELSE chat_status END,
                        mail_status = CASE WHEN mail_status IN ('FAILED', 'IN_PROGRESS') THEN 'PENDING' ELSE mail_status END,
                        last_error = NULL
                    WHERE overall_status IN ('FAILED', 'IN_PROGRESS') AND LOWER(source_user) IN ({user_ph})
                """, tuple(allowed_users))
            else:
                e = conn.execute("DELETE FROM migrated_emails WHERE status = 'FAILED'").rowcount
                f = conn.execute("DELETE FROM migrated_drive_files WHERE status = 'FAILED'").rowcount
                c = conn.execute("DELETE FROM migrated_contacts WHERE status = 'FAILED'").rowcount
                cal = conn.execute("DELETE FROM migrated_calendar_events WHERE status = 'FAILED'").rowcount
                ch = conn.execute("DELETE FROM migrated_chat_messages WHERE status = 'FAILED'").rowcount
                conn.execute("""
                    UPDATE migration_users
                    SET overall_status = 'PENDING',
                        drive_status = CASE WHEN drive_status IN ('FAILED', 'IN_PROGRESS') THEN 'PENDING' ELSE drive_status END,
                        contacts_status = CASE WHEN contacts_status IN ('FAILED', 'IN_PROGRESS') THEN 'PENDING' ELSE contacts_status END,
                        calendar_status = CASE WHEN calendar_status IN ('FAILED', 'IN_PROGRESS') THEN 'PENDING' ELSE calendar_status END,
                        chat_status = CASE WHEN chat_status IN ('FAILED', 'IN_PROGRESS') THEN 'PENDING' ELSE chat_status END,
                        mail_status = CASE WHEN mail_status IN ('FAILED', 'IN_PROGRESS') THEN 'PENDING' ELSE mail_status END,
                        last_error = NULL
                    WHERE overall_status IN ('FAILED', 'IN_PROGRESS')
                """)
        return (e, f, c, cal, ch)

    def reset_stalled_in_progress_users(self) -> int:
        """Resets any accounts stuck in IN_PROGRESS from a previous crashed process to PENDING."""
        conn = self._get_connection()
        with conn:
            cur = conn.execute("""
                UPDATE migration_users
                SET overall_status = 'PENDING',
                    drive_status = CASE WHEN drive_status = 'IN_PROGRESS' THEN 'PENDING' ELSE drive_status END,
                    contacts_status = CASE WHEN contacts_status = 'IN_PROGRESS' THEN 'PENDING' ELSE contacts_status END,
                    calendar_status = CASE WHEN calendar_status = 'IN_PROGRESS' THEN 'PENDING' ELSE calendar_status END,
                    chat_status = CASE WHEN chat_status = 'IN_PROGRESS' THEN 'PENDING' ELSE chat_status END,
                    mail_status = CASE WHEN mail_status = 'IN_PROGRESS' THEN 'PENDING' ELSE mail_status END
                WHERE overall_status = 'IN_PROGRESS'
            """)
            return cur.rowcount

    # ---------------------------------------------------------
    # App Users & Auth Methods
    # ---------------------------------------------------------
    @staticmethod
    def _hash_secret(raw: str) -> str:
        """Compute deterministic SHA-256 hex digest for tokens, OTPs, and sessions."""
        return hashlib.sha256((raw or "").strip().encode("utf-8")).hexdigest()

    @staticmethod
    def sanitize_user(user: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Strip all sensitive secrets, hashes, OTPs, and lockout metadata from user dicts."""
        if not user:
            return None
        safe_keys = (
            "id",
            "email",
            "name",
            "role",
            "created_at",
            "last_login_at",
            "email_verified",
            "totp_enabled",
        )
        return {k: user.get(k) for k in safe_keys if k in user or k in ("id", "email", "name", "role")}

    def create_app_user(
        self, email: str, name: str, role: str = "USER", token: Optional[str] = None, email_verified: int = 0
    ) -> Dict[str, Any]:
        """Creates a new app user storing only a SHA-256 hash of its access token."""
        conn = self._get_connection()
        email_clean = email.strip().lower()
        name_clean = name.strip() or email_clean.split("@")[0]
        role_clean = role.strip().upper()
        if role_clean not in ("ADMIN", "USER"):
            role_clean = "USER"

        admin_env_email = os.getenv("ADMIN_EMAIL", "admin@example.com").strip().lower()
        if email_clean == admin_env_email:
            role_clean = "ADMIN"

        generated_token = token or f"gws_{secrets.token_urlsafe(24)}"
        token_hash = self._hash_secret(generated_token)
        placeholder = f"hashed_{secrets.token_hex(16)}"
        now = datetime.utcnow().isoformat()

        with conn:
            existing = conn.execute(
                "SELECT * FROM app_users WHERE email = ?", (email_clean,)
            ).fetchone()
            if existing:
                return self.sanitize_user(dict(existing))

            conn.execute("""
                INSERT INTO app_users (email, name, role, token, token_hash, created_at, email_verified)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (email_clean, name_clean, role_clean, placeholder, token_hash, now, 1 if email_verified else 0))

            row = conn.execute(
                "SELECT * FROM app_users WHERE email = ?", (email_clean,)
            ).fetchone()
            return self.sanitize_user(dict(row))

    def rotate_app_user_token(self, user_id: int) -> Optional[str]:
        """Generates a fresh personal access token for user_id, storing only its hash."""
        conn = self._get_connection()
        new_token = f"gws_{secrets.token_urlsafe(24)}"
        token_hash = self._hash_secret(new_token)
        placeholder = f"hashed_{user_id}_{secrets.token_hex(12)}"
        with conn:
            res = conn.execute(
                "UPDATE app_users SET token = ?, token_hash = ? WHERE id = ?",
                (placeholder, token_hash, user_id),
            )
            if res.rowcount <= 0:
                return None
        return new_token

    def verify_app_user_token(self, token: str) -> Optional[Dict[str, Any]]:
        """Verify an exact personal access token against SHA-256 hashes (no prefix/URL matching)."""
        if not token:
            return None
        token_clean = token.strip()
        if not token_clean or len(token_clean) < 16 or token_clean.endswith("...") or token_clean.endswith("…"):
            return None

        token_hash = self._hash_secret(token_clean)
        conn = self._get_connection()
        row = conn.execute("SELECT * FROM app_users WHERE token_hash = ?", (token_hash,)).fetchone()

        if not row:
            admin_env_token = os.getenv("ADMIN_TOKEN", "").strip()
            admin_env_email = os.getenv("ADMIN_EMAIL", "admin@example.com").strip().lower()
            if (
                admin_env_token
                and admin_env_token not in ("CHANGE_ME_GENERATE_RANDOM_TOKEN", "your_secure_admin_token")
                and hmac.compare_digest(token_clean, admin_env_token)
            ):
                row = conn.execute("SELECT * FROM app_users WHERE email = ?", (admin_env_email,)).fetchone()
                if not row:
                    row = conn.execute("SELECT * FROM app_users WHERE role = 'ADMIN'").fetchone()

        if row:
            return self.sanitize_user(dict(row))
        return None

    def get_app_user_by_token(self, token: str) -> Optional[Dict[str, Any]]:
        """Strict token lookup alias (exact hash only)."""
        return self.verify_app_user_token(token)

    def update_last_login(self, user_id: int) -> None:
        """Updates last_login_at timestamp for a user."""
        conn = self._get_connection()
        with conn:
            conn.execute(
                "UPDATE app_users SET last_login_at = ? WHERE id = ?",
                (datetime.utcnow().isoformat(), user_id),
            )

    def get_app_user_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        """Look up raw user record by email (internal use; sanitize before returning to API)."""
        if not email:
            return None
        conn = self._get_connection()
        row = conn.execute(
            "SELECT * FROM app_users WHERE email = ?", (email.strip().lower(),)
        ).fetchone()
        return dict(row) if row else None

    def list_app_users(self) -> List[Dict[str, Any]]:
        """List all registered app users without exposing tokens, secrets, or OTP hashes."""
        conn = self._get_connection()
        rows = conn.execute(
            "SELECT id, email, name, role, created_at, last_login_at, email_verified, totp_enabled FROM app_users ORDER BY id ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_app_user_by_id(self, user_id: int) -> Optional[Dict[str, Any]]:
        """Look up user by ID (internal use; sanitize before returning to API)."""
        conn = self._get_connection()
        row = conn.execute("SELECT * FROM app_users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None

    def delete_app_user(self, user_id: int) -> bool:
        """Deletes an app user and revokes their sessions/challenges (protects Primary Admin)."""
        conn = self._get_connection()
        admin_env_email = os.getenv("ADMIN_EMAIL", "admin@example.com").strip().lower()
        user = self.get_app_user_by_id(user_id)
        if not user or user["email"].strip().lower() == admin_env_email:
            return False

        with conn:
            conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM auth_challenges WHERE user_id = ?", (user_id,))
            res = conn.execute("DELETE FROM app_users WHERE id = ?", (user_id,))
            return res.rowcount > 0

    def create_user_session(
        self, user_id: int, ttl_hours: int = 12, user_agent: str = "", ip_address: str = ""
    ) -> str:
        """Creates an expiring session in user_sessions, returning the raw cookie/bearer token once."""
        conn = self._get_connection()
        raw_session = f"sess_{secrets.token_urlsafe(32)}"
        sess_hash = self._hash_secret(raw_session)
        now_dt = datetime.utcnow()
        now_iso = now_dt.isoformat()
        exp_iso = (now_dt + timedelta(hours=max(1, ttl_hours))).isoformat()

        with conn:
            conn.execute(
                "DELETE FROM user_sessions WHERE user_id = ? AND expires_at <= ?",
                (user_id, now_iso),
            )
            conn.execute(
                """
                INSERT INTO user_sessions (session_hash, user_id, created_at, expires_at, last_seen_at, user_agent, ip_address)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (sess_hash, user_id, now_iso, exp_iso, now_iso, (user_agent or "")[:255], (ip_address or "")[:64]),
            )
        return raw_session

    def get_user_by_session(self, raw_session: str) -> Optional[Dict[str, Any]]:
        """Validates an expiring session token against SHA-256 hash and returns sanitized user."""
        if not raw_session:
            return None
        sess_hash = self._hash_secret(raw_session.strip())
        conn = self._get_connection()
        now_iso = datetime.utcnow().isoformat()
        row = conn.execute(
            """
            SELECT u.*, s.expires_at AS session_expires_at, s.id AS session_id
            FROM user_sessions s
            JOIN app_users u ON u.id = s.user_id
            WHERE s.session_hash = ?
            """,
            (sess_hash,),
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        if data.get("session_expires_at", "") <= now_iso:
            with conn:
                conn.execute("DELETE FROM user_sessions WHERE id = ?", (data["session_id"],))
            return None
        with conn:
            conn.execute("UPDATE user_sessions SET last_seen_at = ? WHERE id = ?", (now_iso, data["session_id"]))
        return self.sanitize_user(data)

    def revoke_user_session(self, raw_session: str) -> None:
        """Revokes a single session by raw token."""
        if not raw_session:
            return
        sess_hash = self._hash_secret(raw_session.strip())
        conn = self._get_connection()
        with conn:
            conn.execute("DELETE FROM user_sessions WHERE session_hash = ?", (sess_hash,))

    def revoke_all_user_sessions(self, user_id: int) -> None:
        """Revokes all active sessions for a user."""
        conn = self._get_connection()
        with conn:
            conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))

    def create_auth_challenge(self, user_id: int, purpose: str, ttl_seconds: int = 900) -> str:
        """Creates a single-use expiring auth challenge (magic_link, totp_signin, totp_setup)."""
        conn = self._get_connection()
        raw_token = secrets.token_urlsafe(32)
        chal_hash = self._hash_secret(raw_token)
        now_dt = datetime.utcnow()
        now_iso = now_dt.isoformat()
        exp_iso = (now_dt + timedelta(seconds=max(30, ttl_seconds))).isoformat()
        with conn:
            conn.execute(
                "DELETE FROM auth_challenges WHERE expires_at <= ? OR used_at IS NOT NULL",
                (now_iso,),
            )
            conn.execute(
                """
                INSERT INTO auth_challenges (challenge_hash, user_id, purpose, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (chal_hash, user_id, purpose, exp_iso, now_iso),
            )
        return raw_token

    def consume_auth_challenge(self, raw_token: str, purpose: str) -> Optional[Dict[str, Any]]:
        """Atomically consumes a single-use auth challenge if valid and returns sanitized user."""
        if not raw_token:
            return None
        chal_hash = self._hash_secret(raw_token.strip())
        conn = self._get_connection()
        now_iso = datetime.utcnow().isoformat()
        with conn:
            row = conn.execute(
                "SELECT id, user_id FROM auth_challenges WHERE challenge_hash = ? AND purpose = ? AND used_at IS NULL AND expires_at > ?",
                (chal_hash, purpose, now_iso),
            ).fetchone()
            if not row:
                return None
            chal = dict(row)
            upd = conn.execute(
                "UPDATE auth_challenges SET used_at = ? WHERE id = ? AND used_at IS NULL",
                (now_iso, chal["id"]),
            )
            if upd.rowcount != 1:
                return None
        user = self.get_app_user_by_id(chal["user_id"])
        return self.sanitize_user(user)

    def peek_auth_challenge(self, raw_token: str, purpose: str) -> Optional[Dict[str, Any]]:
        """Reads an unused, non-expired challenge without consuming it yet (e.g. for TOTP challenge retries)."""
        if not raw_token:
            return None
        chal_hash = self._hash_secret(raw_token.strip())
        conn = self._get_connection()
        now_iso = datetime.utcnow().isoformat()
        row = conn.execute(
            "SELECT user_id FROM auth_challenges WHERE challenge_hash = ? AND purpose = ? AND used_at IS NULL AND expires_at > ?",
            (chal_hash, purpose, now_iso),
        ).fetchone()
        if not row:
            return None
        return self.get_app_user_by_id(dict(row)["user_id"])

    def delete_migration_user(self, source_user: str) -> bool:
        """Deletes a migration user account process and its related task/item states."""
        conn = self._get_connection()
        norm_user = source_user.strip().lower()
        with conn:
            for tbl in [
                "migrated_emails",
                "migrated_drive_folders",
                "migrated_drive_files",
                "migrated_contacts",
                "migrated_calendar_events",
                "migrated_chat_messages",
                "migrated_chat_spaces",
                "migration_audit_logs",
            ]:
                try:
                    conn.execute(f"DELETE FROM {tbl} WHERE source_user = ?", (norm_user,))
                except Exception:
                    pass
            res = conn.execute("DELETE FROM migration_users WHERE LOWER(source_user) = ?", (norm_user,))
            success = res.rowcount > 0
        if success:
            self.invalidate_stats_cache()
        return success

    def delete_completed_domain_users(
        self, domain: str, filter_user: Optional[str] = None, all_inactive: bool = True, force: bool = False
    ) -> List[str]:
        """
        Deletes migration users matching the specified domain (or all domains if domain == 'ALL').
        When force=True, deletes all accounts under the domain regardless of status.
        When all_inactive=True and not force, deletes any account not actively IN_PROGRESS or RUNNING
        (e.g. COMPLETED, SUCCESS, SKIPPED, FAILED, PENDING, PAUSED).
        When all_inactive=False, only deletes accounts with COMPLETED or SUCCESS status.
        """
        norm_domain = domain.strip().lower()
        all_users = self.get_all_users_list(filter_user=filter_user)
        deleted = []
        for u in all_users:
            src = (u.get("source_user") or "").strip().lower()
            if not src:
                continue

            if norm_domain != "all":
                user_domain = src.split("@")[-1].strip().lower() if "@" in src else ""
                if user_domain != norm_domain:
                    continue

            status = (u.get("overall_status") or "").upper()
            if not force:
                if all_inactive:
                    # Protect actively migrating accounts unless force is requested
                    if status in ("IN_PROGRESS", "RUNNING"):
                        continue
                else:
                    if status not in ("COMPLETED", "SUCCESS"):
                        continue

            if self.delete_migration_user(src):
                deleted.append(src)
        self.invalidate_stats_cache()
        return deleted

    def is_user_locked(self, email: str) -> Optional[int]:
        """Returns seconds remaining if user is currently locked out from OTP/TOTP brute force."""
        user = self.get_app_user_by_email(email)
        if not user:
            return None
        locked_until = user.get("locked_until")
        if not locked_until:
            return None
        now = datetime.utcnow()
        try:
            lock_dt = datetime.fromisoformat(locked_until)
        except Exception:
            return None
        if lock_dt > now:
            return max(1, int((lock_dt - now).total_seconds()))
        self.reset_otp_failures(user["id"])
        return None

    def record_failed_otp_attempt(
        self, user_id: int, max_attempts: int = 5, lock_minutes: int = 15
    ) -> Tuple[int, Optional[str]]:
        """Increments failed OTP/TOTP attempt counter and locks account after max_attempts."""
        conn = self._get_connection()
        user = self.get_app_user_by_id(user_id)
        if not user:
            return (0, None)
        attempts = int(user.get("failed_otp_attempts") or 0) + 1
        locked_until = None
        if attempts >= max_attempts:
            locked_until = (datetime.utcnow() + timedelta(minutes=lock_minutes)).isoformat()
            with conn:
                conn.execute(
                    "UPDATE app_users SET failed_otp_attempts = ?, locked_until = ?, otp_code = NULL, otp_hash = NULL, otp_expires_at = NULL WHERE id = ?",
                    (attempts, locked_until, user_id),
                )
        else:
            with conn:
                conn.execute(
                    "UPDATE app_users SET failed_otp_attempts = ? WHERE id = ?",
                    (attempts, user_id),
                )
        return (attempts, locked_until)

    def reset_otp_failures(self, user_id: int) -> None:
        """Clears failed OTP/TOTP attempts and lockout."""
        conn = self._get_connection()
        with conn:
            conn.execute(
                "UPDATE app_users SET failed_otp_attempts = 0, locked_until = NULL WHERE id = ?",
                (user_id,),
            )

    def set_app_user_otp(self, user_id: int, otp_code: str, expires_at: str) -> None:
        """Stores a SHA-256 hash of a temporary OTP code for login or email verification."""
        conn = self._get_connection()
        otp_hash = self._hash_secret(otp_code.strip())
        with conn:
            conn.execute(
                "UPDATE app_users SET otp_code = NULL, otp_hash = ?, otp_expires_at = ?, failed_otp_attempts = 0, locked_until = NULL WHERE id = ?",
                (otp_hash, expires_at, user_id),
            )

    def verify_app_user_otp(self, email: str, otp_code: str) -> Tuple[Optional[Dict[str, Any]], str]:
        """Verifies a hashed OTP code with 5-attempt lockout. Returns (sanitized_user, error_reason)."""
        conn = self._get_connection()
        email_clean = email.strip().lower()
        row = conn.execute("SELECT * FROM app_users WHERE email = ?", (email_clean,)).fetchone()
        if not row:
            return (None, "INVALID")

        user = dict(row)
        locked_until = user.get("locked_until")
        if locked_until:
            try:
                if datetime.fromisoformat(locked_until) > datetime.utcnow():
                    return (None, "LOCKED")
            except Exception:
                pass
            self.reset_otp_failures(user["id"])

        stored_hash = user.get("otp_hash")
        expires_at = user.get("otp_expires_at")
        if not stored_hash or not expires_at:
            return (None, "INVALID")

        if datetime.utcnow().isoformat() > expires_at:
            with conn:
                conn.execute(
                    "UPDATE app_users SET otp_code = NULL, otp_hash = NULL, otp_expires_at = NULL WHERE id = ?",
                    (user["id"],),
                )
            return (None, "EXPIRED")

        provided_hash = self._hash_secret(otp_code.strip())
        if not hmac.compare_digest(stored_hash, provided_hash):
            _, new_lock = self.record_failed_otp_attempt(user["id"])
            return (None, "LOCKED" if new_lock else "INVALID")

        with conn:
            conn.execute(
                "UPDATE app_users SET otp_code = NULL, otp_hash = NULL, otp_expires_at = NULL, failed_otp_attempts = 0, locked_until = NULL, email_verified = 1, last_login_at = ? WHERE id = ?",
                (datetime.utcnow().isoformat(), user["id"]),
            )
        user["email_verified"] = 1
        return (self.sanitize_user(user), "")

    def verify_email(self, user_id: int) -> None:
        """Marks a user's email as verified."""
        conn = self._get_connection()
        with conn:
            conn.execute("UPDATE app_users SET email_verified = 1 WHERE id = ?", (user_id,))

    def set_totp_secret(self, user_id: int, secret: str) -> None:
        """Sets the pending TOTP secret for a user."""
        conn = self._get_connection()
        with conn:
            conn.execute("UPDATE app_users SET totp_secret = ? WHERE id = ?", (secret.strip(), user_id))

    def activate_totp(self, user_id: int) -> None:
        """Activates TOTP Authenticator for a user."""
        conn = self._get_connection()
        with conn:
            conn.execute("UPDATE app_users SET totp_enabled = 1, email_verified = 1 WHERE id = ?", (user_id,))

    def disable_totp(self, user_id: int) -> None:
        """Disables TOTP Authenticator for a user."""
        conn = self._get_connection()
        with conn:
            conn.execute("UPDATE app_users SET totp_enabled = 0, totp_secret = NULL WHERE id = ?", (user_id,))

    # --------------------------------------------------------------------------
    # IMAP & Third-Party Sync Jobs
    # --------------------------------------------------------------------------
    def create_imap_job(
        self,
        source_host: str,
        source_port: int,
        source_ssl: bool,
        source_user: str,
        target_host: str,
        target_port: int,
        target_ssl: bool,
        target_user: str,
        dry_run: bool = False,
        subfolder_dest: str = "",
        exclude_folders: str = "",
        created_by: str = "",
    ) -> int:
        """Creates a new IMAP sync job record and returns its ID."""
        conn = self._get_connection()
        now = datetime.utcnow().isoformat()
        with conn:
            if self._is_postgres:
                cur = conn.execute(
                    """
                    INSERT INTO imap_sync_jobs (
                        source_host, source_port, source_ssl, source_user,
                        target_host, target_port, target_ssl, target_user,
                        status, dry_run, subfolder_dest, exclude_folders, created_by, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'PENDING', %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        source_host, source_port, 1 if source_ssl else 0, source_user,
                        target_host, target_port, 1 if target_ssl else 0, target_user,
                        1 if dry_run else 0, subfolder_dest, exclude_folders, created_by, now,
                    ),
                )
                return cur.fetchone()[0]
            else:
                cur = conn.execute(
                    """
                    INSERT INTO imap_sync_jobs (
                        source_host, source_port, source_ssl, source_user,
                        target_host, target_port, target_ssl, target_user,
                        status, dry_run, subfolder_dest, exclude_folders, created_by, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?)
                    """,
                    (
                        source_host, source_port, 1 if source_ssl else 0, source_user,
                        target_host, target_port, 1 if target_ssl else 0, target_user,
                        1 if dry_run else 0, subfolder_dest, exclude_folders, created_by, now,
                    ),
                )
                return cur.lastrowid

    def update_imap_job(self, job_id: int, **fields: Any) -> None:
        """Updates fields of an IMAP sync job."""
        if not fields:
            return
        conn = self._get_connection()
        set_clauses = []
        vals = []
        placeholder = "%s" if self._is_postgres else "?"
        for k, v in fields.items():
            set_clauses.append(f"{k} = {placeholder}")
            vals.append(v)
        vals.append(job_id)
        sql = f"UPDATE imap_sync_jobs SET {', '.join(set_clauses)} WHERE id = {placeholder}"
        with conn:
            conn.execute(sql, tuple(vals))

    def get_imap_jobs(self, filter_user: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Retrieves IMAP sync jobs, optionally filtered by creator."""
        conn = self._get_connection()
        if filter_user:
            cur = conn.execute(
                "SELECT * FROM imap_sync_jobs WHERE created_by = ? ORDER BY id DESC LIMIT ?",
                (filter_user, limit),
            )
        else:
            cur = conn.execute("SELECT * FROM imap_sync_jobs ORDER BY id DESC LIMIT ?", (limit,))

        rows = cur.fetchall()
        return [dict(r) for r in rows]

    def get_imap_job_by_id(self, job_id: int) -> Optional[Dict[str, Any]]:
        """Retrieves a single IMAP sync job by ID."""
        conn = self._get_connection()
        cur = conn.execute("SELECT * FROM imap_sync_jobs WHERE id = ?", (job_id,))
        row = cur.fetchone()
        if not row:
            return None
        return dict(row)

    def delete_imap_job(self, job_id: int) -> bool:
        """Deletes an IMAP sync job record."""
        conn = self._get_connection()
        with conn:
            conn.execute("DELETE FROM imap_sync_jobs WHERE id = ?", (job_id,))
        return True

    # ---------------------------------------------------------
    # System Metadata & Progress Notifications
    # ---------------------------------------------------------
    def get_system_metadata(self, key: str, default: Optional[str] = None) -> Optional[str]:
        conn = self._get_connection()
        row = conn.execute("SELECT value FROM system_metadata WHERE key = ?", (key,)).fetchone()
        if row is not None:
            return row[0] if isinstance(row, (list, tuple)) else row["value"]
        return default

    def set_system_metadata(self, key: str, value: str) -> None:
        conn = self._get_connection()
        now = datetime.utcnow().isoformat()
        with conn:
            if self._is_postgres:
                conn.execute("""
                    INSERT INTO system_metadata (key, value, updated_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at
                """, (key, value, now))
            else:
                conn.execute("""
                    INSERT INTO system_metadata (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """, (key, value, now))

    def get_active_run_id(self) -> str:
        """Retrieves current active migration run ID or creates one."""
        run_id = self.get_system_metadata("active_run_id")
        if not run_id:
            run_id = f"run_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(4)}"
            self.set_system_metadata("active_run_id", run_id)
        return run_id

    def reset_active_run_id(self) -> str:
        """Generates a fresh migration run ID for a new migration session."""
        new_run_id = f"run_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(4)}"
        self.set_system_metadata("active_run_id", new_run_id)
        return new_run_id

    def is_milestone_notified(
        self,
        run_id: str,
        recipient_email: str,
        milestone: int,
        scope: str = "all",
    ) -> bool:
        """Checks if a notification milestone has already been dispatched for this run and recipient."""
        conn = self._get_connection()
        row = conn.execute(
            """
            SELECT 1 FROM progress_notifications
            WHERE run_id = ? AND LOWER(recipient_email) = ? AND milestone = ? AND scope = ?
              AND status IN ('SENT', 'QUEUED', 'SKIPPED_NO_SMTP')
            """,
            (run_id, recipient_email.strip().lower(), milestone, scope),
        ).fetchone()
        return row is not None

    def record_milestone_notified(
        self,
        run_id: str,
        recipient_email: str,
        milestone: int,
        status: str = "SENT",
        scope: str = "all",
        details: str = "",
    ) -> None:
        """Records that a progress milestone email was sent or queued."""
        conn = self._get_connection()
        now = datetime.utcnow().isoformat()
        with conn:
            if self._is_postgres:
                conn.execute(
                    """
                    INSERT INTO progress_notifications (
                        run_id, recipient_email, milestone, scope, sent_at, status, details
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (run_id, recipient_email, milestone, scope)
                    DO UPDATE SET sent_at = EXCLUDED.sent_at, status = EXCLUDED.status, details = EXCLUDED.details
                    """,
                    (run_id, recipient_email.strip().lower(), milestone, scope, now, status, details),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO progress_notifications (
                        run_id, recipient_email, milestone, scope, sent_at, status, details
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (run_id, recipient_email, milestone, scope)
                    DO UPDATE SET sent_at = excluded.sent_at, status = excluded.status, details = excluded.details
                    """,
                    (run_id, recipient_email.strip().lower(), milestone, scope, now, status, details),
                )

    def get_progress_notifications(
        self,
        run_id: Optional[str] = None,
        recipient_email: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        conn = self._get_connection()
        clauses = []
        params = []
        if run_id:
            clauses.append("run_id = ?")
            params.append(run_id)
        if recipient_email:
            clauses.append("LOWER(recipient_email) = ?")
            params.append(recipient_email.strip().lower())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT * FROM progress_notifications {where_sql} ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = conn.execute(query, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def get_distinct_migration_creators(self) -> List[str]:
        """Returns distinct creator email addresses that own migration accounts."""
        conn = self._get_connection()
        creators: Set[str] = set()

        rows = conn.execute(
            "SELECT DISTINCT created_by FROM migration_users WHERE created_by IS NOT NULL AND TRIM(created_by) != ''"
        ).fetchall()
        for r in rows:
            val = r[0] if (isinstance(r, (list, tuple)) or hasattr(r, "__getitem__")) else getattr(r, "created_by", None)
            try:
                val = r["created_by"]
            except Exception:
                val = r[0] if len(r) > 0 else None
            if val and str(val).strip():
                creators.add(str(val).strip().lower())

        # If there are migration_users with NULL/blank created_by, or no creators found yet, associate them with Admin
        unassigned_row = conn.execute(
            "SELECT COUNT(*) FROM migration_users WHERE created_by IS NULL OR TRIM(created_by) = ''"
        ).fetchone()
        unassigned_count = unassigned_row[0] if unassigned_row else 0

        if unassigned_count > 0 or not creators:
            admin_row = conn.execute("SELECT email FROM app_users WHERE role = 'ADMIN' ORDER BY id ASC LIMIT 1").fetchone()
            if admin_row:
                try:
                    adm_email = admin_row["email"]
                except Exception:
                    adm_email = admin_row[0]
                if adm_email and str(adm_email).strip():
                    creators.add(str(adm_email).strip().lower())
            else:
                env_adm = os.getenv("ADMIN_EMAIL", "").strip().lower()
                if env_adm:
                    creators.add(env_adm)

        return sorted(list(creators))
