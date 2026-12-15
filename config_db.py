import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from datetime import datetime, timezone

DEFAULT_DB_PATH = os.environ.get("DB_PATH") or "/data/sync.db"

MIN_SYNC_INTERVAL = 30
MAX_SYNC_INTERVAL = 3600
DEFAULT_SYNC_INTERVAL = 300
DEFAULT_APPROVAL_THRESHOLD = 5
DEFAULT_WEB_BASE_URL = os.environ.get("WEB_BASE_URL") or "http://localhost:8180"
VALID_INBOX_TARGETS = ("both", "todoist", "vikunja")
VALID_LANGUAGES = ("de", "en")
VALID_ROLES = ("user", "admin")

SETTING_KEYS = (
    "TODOIST_TOKEN",
    "TODOIST_PROJECT_ID",
    "TODOIST_PROJECT_IDS",
    "VIKUNJA_URL",
    "VIKUNJA_TOKEN",
    "VIKUNJA_PROJECT_ID",
    "VIKUNJA_PROJECT_IDS",
    "MIRROR_ALL_PROJECTS",
    "SYNC_INTERVAL",
    "APPROVAL_ENABLED",
    "APPROVAL_THRESHOLD",
    "APPROVAL_INBOX_TARGET",
    "WEB_BASE_URL",
)

METRIC_COUNTER_COLUMNS = (
    "created_t2v",
    "created_v2t",
    "updated_t2v",
    "updated_v2t",
    "completed_count",
    "reopened_count",
    "deleted_t2v",
    "deleted_v2t",
    "comments_synced",
    "subtasks_linked",
)


def utc_now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def clamp_sync_interval(value):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_SYNC_INTERVAL
    return max(MIN_SYNC_INTERVAL, min(MAX_SYNC_INTERVAL, parsed))


def hash_password(password):
    """Hash a plaintext password using PBKDF2-HMAC-SHA256 with a random salt."""
    salt = secrets.token_hex(16)
    iterations = 200_000
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations)
    return f"pbkdf2_sha256${iterations}${salt}${dk.hex()}"


def verify_password(password, password_hash):
    """Verify a plaintext password against a stored PBKDF2-HMAC-SHA256 hash."""
    if not password or not password_hash:
        return False
    parts = password_hash.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
    except ValueError:
        return False
    salt, expected_hex = parts[2], parts[3]
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations)
    return hmac.compare_digest(dk.hex(), expected_hex)


def _parse_id_list(raw, fallback_single=""):
    if isinstance(raw, (list, tuple, set)):
        items = raw
    else:
        s = str(raw or "").strip()
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                items = parsed if isinstance(parsed, list) else []
            except ValueError:
                items = []
        elif s:
            items = [part.strip() for part in s.split(",") if part.strip()]
        else:
            items = []

    result = []
    seen = set()
    for item in items:
        val = str(item or "").strip()
        if val and val not in seen:
            seen.add(val)
            result.append(val)

    if not result and fallback_single:
        fb = str(fallback_single).strip()
        if fb:
            result.append(fb)
    return result


def _table_exists(conn, table_name):
    return bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
    )


def _table_columns(conn, table_name):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}


_INITIALIZED_DB_PATHS = set()


def open_db(db_path=None):
    path = db_path or os.environ.get("DB_PATH") or DEFAULT_DB_PATH
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=20)
    conn.execute("PRAGMA busy_timeout=15000")
    abs_path = os.path.abspath(path)
    if abs_path not in _INITIALIZED_DB_PATHS:
        conn.execute("PRAGMA journal_mode=WAL")
        ensure_schema(conn)
        _INITIALIZED_DB_PATHS.add(abs_path)
    return conn


def ensure_schema(conn):
    now = utc_now_iso()

    # Application-wide metadata (e.g., persistent session signing secret)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS app_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)

    # Multi-user accounts table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            display_name TEXT NOT NULL DEFAULT '',
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user',
            is_active INTEGER NOT NULL DEFAULT 1,
            language TEXT NOT NULL DEFAULT 'de',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    # Seed initial administrator account on a fresh installation (empty users table)
    user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if user_count == 0:
        default_admin_user = (os.environ.get("ADMIN_USERNAME") or "admin").strip() or "admin"
        default_admin_pw = os.environ.get("ADMIN_PASSWORD") or "admin"
        default_admin_name = (os.environ.get("ADMIN_DISPLAY_NAME") or "Administrator").strip() or "Administrator"
        raw_lang = (os.environ.get("ADMIN_LANGUAGE") or "de").strip().lower()
        default_admin_lang = raw_lang if raw_lang in VALID_LANGUAGES else "de"
        conn.execute(
            """
            INSERT OR IGNORE INTO users (id, username, display_name, password_hash, role, is_active, language, created_at, updated_at)
            VALUES (1, ?, ?, ?, 'admin', 1, ?, ?, ?)
            """,
            (default_admin_user, default_admin_name, hash_password(default_admin_pw), default_admin_lang, now, now),
        )

    # Per-user configuration settings
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER NOT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, key)
        )
    """)

    # Migrate legacy single-user settings table into user_id = 1
    if _table_exists(conn, "settings"):
        has_migrated = conn.execute(
            "SELECT COUNT(*) FROM user_settings WHERE user_id = 1"
        ).fetchone()[0]
        if has_migrated == 0:
            conn.execute(
                "INSERT OR IGNORE INTO user_settings (user_id, key, value, updated_at) "
                "SELECT 1, key, value, updated_at FROM settings"
            )

    # Migrate or create per-user project_map
    if _table_exists(conn, "project_map") and "user_id" not in _table_columns(conn, "project_map"):
        conn.execute("ALTER TABLE project_map RENAME TO _legacy_project_map")
        conn.execute("""
            CREATE TABLE project_map (
                user_id INTEGER NOT NULL,
                todoist_project_id TEXT NOT NULL,
                vikunja_project_id INTEGER NOT NULL,
                todoist_project_name TEXT NOT NULL DEFAULT '',
                vikunja_project_name TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, todoist_project_id),
                UNIQUE (user_id, vikunja_project_id)
            )
        """)
        conn.execute("""
            INSERT OR IGNORE INTO project_map (
                user_id, todoist_project_id, vikunja_project_id,
                todoist_project_name, vikunja_project_name, created_at, updated_at
            )
            SELECT 1, todoist_project_id, vikunja_project_id,
                   todoist_project_name, vikunja_project_name, created_at, updated_at
            FROM _legacy_project_map
        """)
        conn.execute("DROP TABLE _legacy_project_map")
    else:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS project_map (
                user_id INTEGER NOT NULL,
                todoist_project_id TEXT NOT NULL,
                vikunja_project_id INTEGER NOT NULL,
                todoist_project_name TEXT NOT NULL DEFAULT '',
                vikunja_project_name TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, todoist_project_id),
                UNIQUE (user_id, vikunja_project_id)
            )
        """)

    # Migrate or create per-user task_map
    if _table_exists(conn, "task_map") and "user_id" not in _table_columns(conn, "task_map"):
        old_cols = _table_columns(conn, "task_map")
        is_done_expr = "is_done" if "is_done" in old_cols else "0"
        last_state_expr = "last_state" if "last_state" in old_cols else "NULL"
        vproj_expr = "vikunja_project_id" if "vikunja_project_id" in old_cols else "NULL"
        conn.execute("ALTER TABLE task_map RENAME TO _legacy_task_map")
        conn.execute("""
            CREATE TABLE task_map (
                user_id INTEGER NOT NULL,
                todoist_id TEXT NOT NULL,
                vikunja_id INTEGER NOT NULL,
                is_done INTEGER DEFAULT 0,
                last_state TEXT,
                vikunja_project_id INTEGER,
                PRIMARY KEY (user_id, todoist_id),
                UNIQUE (user_id, vikunja_id)
            )
        """)
        conn.execute(f"""
            INSERT OR IGNORE INTO task_map (
                user_id, todoist_id, vikunja_id, is_done, last_state, vikunja_project_id
            )
            SELECT 1, todoist_id, vikunja_id, {is_done_expr}, {last_state_expr}, {vproj_expr}
            FROM _legacy_task_map
        """)
        conn.execute("DROP TABLE _legacy_task_map")
    else:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS task_map (
                user_id INTEGER NOT NULL,
                todoist_id TEXT NOT NULL,
                vikunja_id INTEGER NOT NULL,
                is_done INTEGER DEFAULT 0,
                last_state TEXT,
                vikunja_project_id INTEGER,
                PRIMARY KEY (user_id, todoist_id),
                UNIQUE (user_id, vikunja_id)
            )
        """)

    # Migrate or create per-user comment_map
    if _table_exists(conn, "comment_map") and "user_id" not in _table_columns(conn, "comment_map"):
        conn.execute("ALTER TABLE comment_map RENAME TO _legacy_comment_map")
        conn.execute("""
            CREATE TABLE comment_map (
                user_id INTEGER NOT NULL,
                todoist_comment_id TEXT NOT NULL,
                vikunja_comment_id INTEGER NOT NULL,
                todoist_task_id TEXT NOT NULL,
                vikunja_task_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, todoist_comment_id),
                UNIQUE (user_id, vikunja_comment_id)
            )
        """)
        conn.execute("""
            INSERT OR IGNORE INTO comment_map (
                user_id, todoist_comment_id, vikunja_comment_id, todoist_task_id, vikunja_task_id
            )
            SELECT 1, todoist_comment_id, vikunja_comment_id, todoist_task_id, vikunja_task_id
            FROM _legacy_comment_map
        """)
        conn.execute("DROP TABLE _legacy_comment_map")
    else:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS comment_map (
                user_id INTEGER NOT NULL,
                todoist_comment_id TEXT NOT NULL,
                vikunja_comment_id INTEGER NOT NULL,
                todoist_task_id TEXT NOT NULL,
                vikunja_task_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, todoist_comment_id),
                UNIQUE (user_id, vikunja_comment_id)
            )
        """)

    # Migrate or create per-user sync_status
    if _table_exists(conn, "sync_status") and "user_id" not in _table_columns(conn, "sync_status"):
        old_cols = _table_columns(conn, "sync_status")
        ak_expr = "active_project_keys" if "active_project_keys" in old_cols else "'[]'"
        upd_expr = "updated_at" if "updated_at" in old_cols else "NULL"
        conn.execute("ALTER TABLE sync_status RENAME TO _legacy_sync_status")
        conn.execute("""
            CREATE TABLE sync_status (
                user_id INTEGER PRIMARY KEY,
                state TEXT NOT NULL DEFAULT 'idle',
                last_sync_at TEXT,
                last_success_at TEXT,
                last_error TEXT,
                todoist_open INTEGER DEFAULT 0,
                vikunja_total INTEGER DEFAULT 0,
                last_changes INTEGER DEFAULT 0,
                sync_interval INTEGER DEFAULT 300,
                trigger_now INTEGER DEFAULT 0,
                active_project_keys TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT
            )
        """)
        conn.execute(f"""
            INSERT OR IGNORE INTO sync_status (
                user_id, state, last_sync_at, last_success_at, last_error,
                todoist_open, vikunja_total, last_changes, sync_interval,
                trigger_now, active_project_keys, updated_at
            )
            SELECT 1, state, last_sync_at, last_success_at, last_error,
                   todoist_open, vikunja_total, last_changes, sync_interval,
                   trigger_now, {ak_expr}, {upd_expr}
            FROM _legacy_sync_status WHERE id = 1
        """)
        conn.execute("DROP TABLE _legacy_sync_status")
    else:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_status (
                user_id INTEGER PRIMARY KEY,
                state TEXT NOT NULL DEFAULT 'idle',
                last_sync_at TEXT,
                last_success_at TEXT,
                last_error TEXT,
                todoist_open INTEGER DEFAULT 0,
                vikunja_total INTEGER DEFAULT 0,
                last_changes INTEGER DEFAULT 0,
                sync_interval INTEGER DEFAULT 300,
                trigger_now INTEGER DEFAULT 0,
                active_project_keys TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT
            )
        """)

    # Migrate or create per-user sync_metrics
    if _table_exists(conn, "sync_metrics") and "user_id" not in _table_columns(conn, "sync_metrics"):
        conn.execute("ALTER TABLE sync_metrics RENAME TO _legacy_sync_metrics")
        conn.execute("""
            CREATE TABLE sync_metrics (
                user_id INTEGER PRIMARY KEY,
                instance_started_at TEXT NOT NULL,
                total_sync_runs INTEGER DEFAULT 0,
                successful_sync_runs INTEGER DEFAULT 0,
                failed_sync_runs INTEGER DEFAULT 0,
                total_duration_ms INTEGER DEFAULT 0,
                last_duration_ms INTEGER DEFAULT 0,
                created_t2v INTEGER DEFAULT 0,
                created_v2t INTEGER DEFAULT 0,
                updated_t2v INTEGER DEFAULT 0,
                updated_v2t INTEGER DEFAULT 0,
                completed_count INTEGER DEFAULT 0,
                reopened_count INTEGER DEFAULT 0,
                deleted_t2v INTEGER DEFAULT 0,
                deleted_v2t INTEGER DEFAULT 0,
                comments_synced INTEGER DEFAULT 0,
                subtasks_linked INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            INSERT OR IGNORE INTO sync_metrics (
                user_id, instance_started_at, total_sync_runs, successful_sync_runs,
                failed_sync_runs, total_duration_ms, last_duration_ms, created_t2v,
                created_v2t, updated_t2v, updated_v2t, completed_count, reopened_count,
                deleted_t2v, deleted_v2t, comments_synced, subtasks_linked
            )
            SELECT 1, instance_started_at, total_sync_runs, successful_sync_runs,
                   failed_sync_runs, total_duration_ms, last_duration_ms, created_t2v,
                   created_v2t, updated_t2v, updated_v2t, completed_count, reopened_count,
                   deleted_t2v, deleted_v2t, comments_synced, subtasks_linked
            FROM _legacy_sync_metrics WHERE id = 1
        """)
        conn.execute("DROP TABLE _legacy_sync_metrics")
    else:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_metrics (
                user_id INTEGER PRIMARY KEY,
                instance_started_at TEXT NOT NULL,
                total_sync_runs INTEGER DEFAULT 0,
                successful_sync_runs INTEGER DEFAULT 0,
                failed_sync_runs INTEGER DEFAULT 0,
                total_duration_ms INTEGER DEFAULT 0,
                last_duration_ms INTEGER DEFAULT 0,
                created_t2v INTEGER DEFAULT 0,
                created_v2t INTEGER DEFAULT 0,
                updated_t2v INTEGER DEFAULT 0,
                updated_v2t INTEGER DEFAULT 0,
                completed_count INTEGER DEFAULT 0,
                reopened_count INTEGER DEFAULT 0,
                deleted_t2v INTEGER DEFAULT 0,
                deleted_v2t INTEGER DEFAULT 0,
                comments_synced INTEGER DEFAULT 0,
                subtasks_linked INTEGER DEFAULT 0
            )
        """)

    # Migrate or create per-user synced_projects
    if _table_exists(conn, "synced_projects") and "user_id" not in _table_columns(conn, "synced_projects"):
        conn.execute("ALTER TABLE synced_projects RENAME TO _legacy_synced_projects")
        conn.execute("""
            CREATE TABLE synced_projects (
                user_id INTEGER NOT NULL,
                project_pair_key TEXT NOT NULL,
                todoist_project_id TEXT NOT NULL DEFAULT '',
                todoist_project_name TEXT NOT NULL DEFAULT '',
                vikunja_project_id INTEGER NOT NULL,
                vikunja_project_name TEXT NOT NULL DEFAULT '',
                first_synced_at TEXT NOT NULL,
                last_synced_at TEXT NOT NULL,
                total_syncs INTEGER DEFAULT 0,
                total_changes INTEGER DEFAULT 0,
                PRIMARY KEY (user_id, project_pair_key)
            )
        """)
        conn.execute("""
            INSERT OR IGNORE INTO synced_projects (
                user_id, project_pair_key, todoist_project_id, todoist_project_name,
                vikunja_project_id, vikunja_project_name, first_synced_at,
                last_synced_at, total_syncs, total_changes
            )
            SELECT 1, project_pair_key, todoist_project_id, todoist_project_name,
                   vikunja_project_id, vikunja_project_name, first_synced_at,
                   last_synced_at, total_syncs, total_changes
            FROM _legacy_synced_projects
        """)
        conn.execute("DROP TABLE _legacy_synced_projects")
    else:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS synced_projects (
                user_id INTEGER NOT NULL,
                project_pair_key TEXT NOT NULL,
                todoist_project_id TEXT NOT NULL DEFAULT '',
                todoist_project_name TEXT NOT NULL DEFAULT '',
                vikunja_project_id INTEGER NOT NULL,
                vikunja_project_name TEXT NOT NULL DEFAULT '',
                first_synced_at TEXT NOT NULL,
                last_synced_at TEXT NOT NULL,
                total_syncs INTEGER DEFAULT 0,
                total_changes INTEGER DEFAULT 0,
                PRIMARY KEY (user_id, project_pair_key)
            )
        """)

    # Per-user sync_logs
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sync_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            level TEXT NOT NULL,
            message TEXT NOT NULL
        )
    """)
    if "user_id" not in _table_columns(conn, "sync_logs"):
        conn.execute("ALTER TABLE sync_logs ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")

    # Per-user activity_events
    conn.execute("""
        CREATE TABLE IF NOT EXISTS activity_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            action TEXT NOT NULL,
            direction TEXT NOT NULL DEFAULT 'system',
            vikunja_project_id INTEGER,
            project_label TEXT NOT NULL DEFAULT '',
            task_title TEXT NOT NULL DEFAULT '',
            details TEXT NOT NULL DEFAULT ''
        )
    """)
    if "user_id" not in _table_columns(conn, "activity_events"):
        conn.execute("ALTER TABLE activity_events ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_activity_events_user ON activity_events (user_id, id DESC)"
    )

    # Per-user pending_approvals
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pending_approvals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL DEFAULT 1,
            token TEXT UNIQUE NOT NULL,
            plan_hash TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            change_count INTEGER NOT NULL,
            operations_json TEXT NOT NULL,
            todoist_task_id TEXT,
            vikunja_task_id INTEGER,
            created_at TEXT NOT NULL,
            decided_at TEXT
        )
    """)
    if "user_id" not in _table_columns(conn, "pending_approvals"):
        conn.execute("ALTER TABLE pending_approvals ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pending_approvals_user_hash ON pending_approvals (user_id, plan_hash, id DESC)"
    )

    # Ensure status and metrics rows exist for all users
    for (uid,) in conn.execute("SELECT id FROM users").fetchall():
        _ensure_user_rows(conn, uid, now)

    conn.commit()


def _ensure_user_rows(conn, user_id, now=None):
    ts = now or utc_now_iso()
    conn.execute(
        "INSERT OR IGNORE INTO sync_status (user_id, state, sync_interval, trigger_now, active_project_keys) "
        "VALUES (?, 'idle', 300, 0, '[]')",
        (int(user_id),),
    )
    conn.execute(
        "INSERT OR IGNORE INTO sync_metrics (user_id, instance_started_at) VALUES (?, ?)",
        (int(user_id), ts),
    )


def get_or_create_secret_key(conn):
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'secret_key'").fetchone()
    if row and row[0]:
        return row[0]
    secret = secrets.token_hex(32)
    conn.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES ('secret_key', ?)", (secret,))
    conn.commit()
    return secret


# ---------------------------------------------------------------------------
# User management
# ---------------------------------------------------------------------------


def _row_to_user(row):
    if not row:
        return None
    return {
        "id": row[0],
        "username": row[1],
        "display_name": row[2] or row[1],
        "role": row[3],
        "is_active": bool(row[4]),
        "language": row[5] if row[5] in VALID_LANGUAGES else "de",
        "created_at": row[6],
        "updated_at": row[7],
    }


def list_users(conn):
    rows = conn.execute(
        "SELECT id, username, display_name, role, is_active, language, created_at, updated_at "
        "FROM users ORDER BY id ASC"
    ).fetchall()
    users = []
    for r in rows:
        u = _row_to_user(r)
        st = get_sync_status(conn, u["id"])
        stats = get_task_stats(conn, u["id"])
        u["sync_state"] = st.get("state", "idle")
        u["last_sync_at"] = st.get("last_sync_at")
        u["sync_interval"] = st.get("sync_interval", DEFAULT_SYNC_INTERVAL)
        u["mapped_total"] = stats.get("mapped_total", 0)
        users.append(u)
    return users


def list_active_users(conn):
    rows = conn.execute(
        "SELECT id, username, display_name, role, is_active, language, created_at, updated_at "
        "FROM users WHERE is_active = 1 ORDER BY id ASC"
    ).fetchall()
    return [_row_to_user(r) for r in rows]


def get_user_by_id(conn, user_id):
    row = conn.execute(
        "SELECT id, username, display_name, role, is_active, language, created_at, updated_at "
        "FROM users WHERE id = ?",
        (int(user_id),),
    ).fetchone()
    return _row_to_user(row)


def authenticate_user(conn, username, password):
    row = conn.execute(
        "SELECT id, username, display_name, role, is_active, language, created_at, updated_at, password_hash "
        "FROM users WHERE LOWER(username) = LOWER(?)",
        ((username or "").strip(),),
    ).fetchone()
    if not row:
        return None
    if not row[4]:
        return None
    if not verify_password(password, row[8]):
        return None
    return _row_to_user(row[:8])


def create_user(conn, *, username, password, display_name="", role="user", language="de"):
    clean_username = (username or "").strip()
    if not clean_username or len(clean_username) < 2:
        raise ValueError("Username must be at least 2 characters long.")
    if not password or len(password) < 4:
        raise ValueError("Password must be at least 4 characters long.")
    clean_role = role if role in VALID_ROLES else "user"
    clean_lang = language if language in VALID_LANGUAGES else "de"
    now = utc_now_iso()

    existing = conn.execute(
        "SELECT 1 FROM users WHERE LOWER(username) = LOWER(?)",
        (clean_username,),
    ).fetchone()
    if existing:
        raise ValueError("Username already exists.")

    cur = conn.execute(
        """
        INSERT INTO users (username, display_name, password_hash, role, is_active, language, created_at, updated_at)
        VALUES (?, ?, ?, ?, 1, ?, ?, ?)
        """,
        (
            clean_username,
            (display_name or clean_username).strip(),
            hash_password(password),
            clean_role,
            clean_lang,
            now,
            now,
        ),
    )
    uid = cur.lastrowid
    _ensure_user_rows(conn, uid, now)
    conn.commit()
    return get_user_by_id(conn, uid)


def update_user(conn, user_id, *, display_name=None, role=None, is_active=None, password=None, language=None):
    fields = ["updated_at = ?"]
    params = [utc_now_iso()]
    if display_name is not None:
        fields.append("display_name = ?")
        params.append(str(display_name).strip())
    if role is not None and role in VALID_ROLES:
        fields.append("role = ?")
        params.append(role)
    if is_active is not None:
        fields.append("is_active = ?")
        params.append(1 if is_active else 0)
    if password:
        if len(password) < 4:
            raise ValueError("Password must be at least 4 characters long.")
        fields.append("password_hash = ?")
        params.append(hash_password(password))
    if language is not None and language in VALID_LANGUAGES:
        fields.append("language = ?")
        params.append(language)

    params.append(int(user_id))
    conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", params)
    conn.commit()
    return get_user_by_id(conn, user_id)


def delete_user(conn, user_id):
    uid = int(user_id)
    for table in (
        "user_settings",
        "project_map",
        "task_map",
        "comment_map",
        "sync_status",
        "sync_metrics",
        "synced_projects",
        "sync_logs",
        "activity_events",
        "pending_approvals",
    ):
        conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (uid,))
    conn.execute("DELETE FROM users WHERE id = ?", (uid,))
    conn.commit()


# ---------------------------------------------------------------------------
# Per-user settings
# ---------------------------------------------------------------------------


def seed_settings_for_user(conn, user_id, use_env_defaults=False):
    """Ensure all setting keys exist for a user; optionally seed from env vars."""
    uid = int(user_id)
    now = utc_now_iso()
    rows = conn.execute(
        "SELECT key, value FROM user_settings WHERE user_id = ?",
        (uid,),
    ).fetchall()
    existing = {r[0]: r[1] for r in rows}
    if all(key in existing for key in SETTING_KEYS):
        return
    _ensure_user_rows(conn, uid, now)
    inserted = False

    def env_get(key, default=""):
        return os.environ.get(key, default) if use_env_defaults else default

    for key in SETTING_KEYS:
        if key in existing:
            continue
        if key == "TODOIST_PROJECT_IDS":
            legacy = existing.get("TODOIST_PROJECT_ID") or env_get("TODOIST_PROJECT_ID", "")
            val = json.dumps(_parse_id_list(env_get(key, ""), legacy))
        elif key == "VIKUNJA_PROJECT_IDS":
            legacy = existing.get("VIKUNJA_PROJECT_ID") or env_get("VIKUNJA_PROJECT_ID", "")
            val = json.dumps(_parse_id_list(env_get(key, ""), legacy))
        elif key == "MIRROR_ALL_PROJECTS":
            has_t = bool(_parse_id_list(existing.get("TODOIST_PROJECT_IDS", ""), existing.get("TODOIST_PROJECT_ID", env_get("TODOIST_PROJECT_ID", ""))))
            has_v = bool(_parse_id_list(existing.get("VIKUNJA_PROJECT_IDS", ""), existing.get("VIKUNJA_PROJECT_ID", env_get("VIKUNJA_PROJECT_ID", ""))))
            env_mirror = env_get("MIRROR_ALL_PROJECTS", "").strip().lower()
            if env_mirror in ("1", "true", "yes"):
                val = "1"
            elif env_mirror in ("0", "false", "no"):
                val = "0"
            else:
                val = "0" if (has_t or has_v) else "1"
        elif key == "APPROVAL_ENABLED":
            env_val = env_get("APPROVAL_ENABLED", "1").strip().lower()
            val = "0" if env_val in ("0", "false", "no") else "1"
        elif key == "APPROVAL_THRESHOLD":
            try:
                val = str(max(1, int(env_get("APPROVAL_THRESHOLD", str(DEFAULT_APPROVAL_THRESHOLD)))))
            except ValueError:
                val = str(DEFAULT_APPROVAL_THRESHOLD)
        elif key == "APPROVAL_INBOX_TARGET":
            env_t = env_get("APPROVAL_INBOX_TARGET", "both").strip().lower()
            val = env_t if env_t in VALID_INBOX_TARGETS else "both"
        elif key == "WEB_BASE_URL":
            val = (os.environ.get("WEB_BASE_URL") or DEFAULT_WEB_BASE_URL).strip().rstrip("/")
        elif key == "SYNC_INTERVAL":
            val = str(clamp_sync_interval(env_get("SYNC_INTERVAL", str(DEFAULT_SYNC_INTERVAL))))
        else:
            val = env_get(key, "").strip()
            if key == "VIKUNJA_URL":
                val = val.rstrip("/")

        conn.execute(
            "INSERT INTO user_settings (user_id, key, value, updated_at) VALUES (?, ?, ?, ?)",
            (uid, key, val, now),
        )
        existing[key] = val
        inserted = True
    if inserted:
        conn.commit()


def load_settings(conn, user_id=1):
    uid = int(user_id)
    seed_settings_for_user(conn, uid, use_env_defaults=(uid == 1))
    rows = conn.execute(
        "SELECT key, value, updated_at FROM user_settings WHERE user_id = ?",
        (uid,),
    ).fetchall()
    data = {k: "" for k in SETTING_KEYS}
    latest_update = None
    for key, value, updated_at in rows:
        if key in data:
            data[key] = value
        if updated_at and (latest_update is None or updated_at > latest_update):
            latest_update = updated_at

    t_ids = _parse_id_list(data["TODOIST_PROJECT_IDS"], data["TODOIST_PROJECT_ID"])
    v_ids = [v for v in _parse_id_list(data["VIKUNJA_PROJECT_IDS"], data["VIKUNJA_PROJECT_ID"]) if v.isdigit()]
    mirror_all = str(data.get("MIRROR_ALL_PROJECTS", "")).strip().lower() in ("1", "true", "yes")
    if not t_ids and not v_ids:
        mirror_all = True

    try:
        approval_threshold = max(1, int(data.get("APPROVAL_THRESHOLD") or DEFAULT_APPROVAL_THRESHOLD))
    except (TypeError, ValueError):
        approval_threshold = DEFAULT_APPROVAL_THRESHOLD
    approval_target = (data.get("APPROVAL_INBOX_TARGET") or "both").strip().lower()
    if approval_target not in VALID_INBOX_TARGETS:
        approval_target = "both"

    return {
        "TODOIST_TOKEN": data["TODOIST_TOKEN"].strip(),
        "TODOIST_PROJECT_ID": t_ids[0] if len(t_ids) == 1 else "",
        "TODOIST_PROJECT_IDS": t_ids,
        "VIKUNJA_URL": data["VIKUNJA_URL"].strip().rstrip("/"),
        "VIKUNJA_TOKEN": data["VIKUNJA_TOKEN"].strip(),
        "VIKUNJA_PROJECT_ID": v_ids[0] if len(v_ids) == 1 else "",
        "VIKUNJA_PROJECT_IDS": v_ids,
        "MIRROR_ALL_PROJECTS": mirror_all,
        "SYNC_INTERVAL": clamp_sync_interval(data["SYNC_INTERVAL"]),
        "APPROVAL_ENABLED": str(data.get("APPROVAL_ENABLED", "1")).strip().lower() in ("1", "true", "yes"),
        "APPROVAL_THRESHOLD": approval_threshold,
        "APPROVAL_INBOX_TARGET": approval_target,
        "WEB_BASE_URL": (data.get("WEB_BASE_URL") or DEFAULT_WEB_BASE_URL).strip().rstrip("/"),
        "updated_at": latest_update,
    }


def save_settings(conn, updates, user_id=1):
    uid = int(user_id)
    _ensure_user_rows(conn, uid)
    now = utc_now_iso()
    normalized = dict(updates)

    if "TODOIST_PROJECT_IDS" in normalized:
        t_ids = _parse_id_list(normalized["TODOIST_PROJECT_IDS"])
        normalized["TODOIST_PROJECT_IDS"] = json.dumps(t_ids)
        normalized["TODOIST_PROJECT_ID"] = t_ids[0] if len(t_ids) == 1 else ""
    elif "TODOIST_PROJECT_ID" in normalized:
        t_ids = _parse_id_list(normalized["TODOIST_PROJECT_ID"])
        normalized["TODOIST_PROJECT_IDS"] = json.dumps(t_ids)

    if "VIKUNJA_PROJECT_IDS" in normalized:
        v_ids = [v for v in _parse_id_list(normalized["VIKUNJA_PROJECT_IDS"]) if v.isdigit()]
        normalized["VIKUNJA_PROJECT_IDS"] = json.dumps(v_ids)
        normalized["VIKUNJA_PROJECT_ID"] = v_ids[0] if len(v_ids) == 1 else ""
    elif "VIKUNJA_PROJECT_ID" in normalized:
        v_ids = [v for v in _parse_id_list(normalized["VIKUNJA_PROJECT_ID"]) if v.isdigit()]
        normalized["VIKUNJA_PROJECT_IDS"] = json.dumps(v_ids)

    if "MIRROR_ALL_PROJECTS" in normalized:
        val_bool = normalized["MIRROR_ALL_PROJECTS"]
        if isinstance(val_bool, str):
            val_bool = val_bool.strip().lower() in ("1", "true", "yes")
        normalized["MIRROR_ALL_PROJECTS"] = "1" if val_bool else "0"

    if "APPROVAL_ENABLED" in normalized:
        val_bool = normalized["APPROVAL_ENABLED"]
        if isinstance(val_bool, str):
            val_bool = val_bool.strip().lower() in ("1", "true", "yes")
        normalized["APPROVAL_ENABLED"] = "1" if val_bool else "0"

    if "APPROVAL_THRESHOLD" in normalized:
        try:
            normalized["APPROVAL_THRESHOLD"] = str(max(1, int(normalized["APPROVAL_THRESHOLD"])))
        except (TypeError, ValueError):
            normalized["APPROVAL_THRESHOLD"] = str(DEFAULT_APPROVAL_THRESHOLD)

    if "APPROVAL_INBOX_TARGET" in normalized:
        target = str(normalized["APPROVAL_INBOX_TARGET"] or "both").strip().lower()
        normalized["APPROVAL_INBOX_TARGET"] = target if target in VALID_INBOX_TARGETS else "both"

    if "WEB_BASE_URL" in normalized:
        normalized["WEB_BASE_URL"] = str(normalized["WEB_BASE_URL"] or "").strip().rstrip("/")

    cleaned = {}
    for key in SETTING_KEYS:
        if key not in normalized:
            continue
        raw = normalized[key]
        if key == "SYNC_INTERVAL":
            val = str(clamp_sync_interval(raw))
        else:
            val = str(raw or "").strip()
            if key == "VIKUNJA_URL":
                val = val.rstrip("/")
        cleaned[key] = val
        conn.execute(
            "INSERT INTO user_settings (user_id, key, value, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (uid, key, val, now),
        )
    if "SYNC_INTERVAL" in cleaned:
        conn.execute(
            "UPDATE sync_status SET sync_interval = ?, updated_at = ? WHERE user_id = ?",
            (int(cleaned["SYNC_INTERVAL"]), now, uid),
        )
    conn.commit()
    return load_settings(conn, uid)


# ---------------------------------------------------------------------------
# Per-user project mappings, status, logs, metrics, and activities
# ---------------------------------------------------------------------------


def get_project_mappings(conn, user_id=1):
    rows = conn.execute(
        "SELECT todoist_project_id, vikunja_project_id, todoist_project_name, vikunja_project_name "
        "FROM project_map WHERE user_id = ?",
        (int(user_id),),
    ).fetchall()
    return [
        {
            "todoist_project_id": r[0],
            "vikunja_project_id": r[1],
            "todoist_project_name": r[2],
            "vikunja_project_name": r[3],
        }
        for r in rows
    ]


def upsert_project_mapping(
    conn,
    user_id,
    todoist_project_id,
    vikunja_project_id,
    todoist_project_name="",
    vikunja_project_name="",
):
    uid = int(user_id)
    now = utc_now_iso()
    t_id = str(todoist_project_id).strip()
    v_id = int(vikunja_project_id)
    # Remove any conflicting 1:1 mapping for the same Vikunja project within this user scope
    conn.execute(
        "DELETE FROM project_map WHERE user_id = ? AND vikunja_project_id = ? AND todoist_project_id != ?",
        (uid, v_id, t_id),
    )
    conn.execute(
        """
        INSERT INTO project_map (
            user_id, todoist_project_id, vikunja_project_id, todoist_project_name,
            vikunja_project_name, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, todoist_project_id) DO UPDATE SET
            vikunja_project_id = excluded.vikunja_project_id,
            todoist_project_name = excluded.todoist_project_name,
            vikunja_project_name = excluded.vikunja_project_name,
            updated_at = excluded.updated_at
        """,
        (uid, t_id, v_id, (todoist_project_name or "").strip(), (vikunja_project_name or "").strip(), now, now),
    )
    conn.commit()


def request_immediate_sync(conn, user_id=1):
    uid = int(user_id)
    _ensure_user_rows(conn, uid)
    conn.execute(
        "UPDATE sync_status SET trigger_now = 1, updated_at = ? WHERE user_id = ?",
        (utc_now_iso(), uid),
    )
    conn.commit()


def consume_immediate_sync_flag(conn, user_id=1):
    uid = int(user_id)
    row = conn.execute("SELECT trigger_now FROM sync_status WHERE user_id = ?", (uid,)).fetchone()
    if row and row[0]:
        conn.execute("UPDATE sync_status SET trigger_now = 0 WHERE user_id = ?", (uid,))
        conn.commit()
        return True
    return False


def update_sync_status(
    conn,
    user_id=1,
    *,
    state=None,
    last_sync_at=None,
    last_success_at=None,
    last_error=None,
    clear_error=False,
    todoist_open=None,
    vikunja_total=None,
    last_changes=None,
    sync_interval=None,
    active_project_keys=None,
):
    uid = int(user_id)
    _ensure_user_rows(conn, uid)
    fields = ["updated_at = ?"]
    params = [utc_now_iso()]

    if state is not None:
        fields.append("state = ?")
        params.append(state)
    if last_sync_at is not None:
        fields.append("last_sync_at = ?")
        params.append(last_sync_at)
    if last_success_at is not None:
        fields.append("last_success_at = ?")
        params.append(last_success_at)
    if clear_error:
        fields.append("last_error = NULL")
    elif last_error is not None:
        fields.append("last_error = ?")
        params.append(last_error)
    if todoist_open is not None:
        fields.append("todoist_open = ?")
        params.append(int(todoist_open))
    if vikunja_total is not None:
        fields.append("vikunja_total = ?")
        params.append(int(vikunja_total))
    if last_changes is not None:
        fields.append("last_changes = ?")
        params.append(int(last_changes))
    if sync_interval is not None:
        fields.append("sync_interval = ?")
        params.append(int(sync_interval))
    if active_project_keys is not None:
        fields.append("active_project_keys = ?")
        params.append(json.dumps(list(active_project_keys)))

    params.append(uid)
    conn.execute(f"UPDATE sync_status SET {', '.join(fields)} WHERE user_id = ?", params)
    conn.commit()


def get_sync_status(conn, user_id=1):
    uid = int(user_id)
    row = conn.execute(
        "SELECT state, last_sync_at, last_success_at, last_error, "
        "todoist_open, vikunja_total, last_changes, sync_interval, trigger_now, "
        "active_project_keys, updated_at "
        "FROM sync_status WHERE user_id = ?",
        (uid,),
    ).fetchone()
    if not row:
        return {
            "state": "idle",
            "last_sync_at": None,
            "last_success_at": None,
            "last_error": None,
            "todoist_open": 0,
            "vikunja_total": 0,
            "last_changes": 0,
            "sync_interval": DEFAULT_SYNC_INTERVAL,
            "trigger_now": False,
            "active_project_keys": [],
            "updated_at": None,
        }
    try:
        active_keys = json.loads(row[9] or "[]")
        if not isinstance(active_keys, list):
            active_keys = []
    except ValueError:
        active_keys = []
    return {
        "state": row[0],
        "last_sync_at": row[1],
        "last_success_at": row[2],
        "last_error": row[3],
        "todoist_open": row[4] or 0,
        "vikunja_total": row[5] or 0,
        "last_changes": row[6] or 0,
        "sync_interval": row[7] or DEFAULT_SYNC_INTERVAL,
        "trigger_now": bool(row[8]),
        "active_project_keys": active_keys,
        "updated_at": row[10],
    }


def append_sync_log(conn, user_id, level, message, max_entries=200):
    uid = int(user_id)
    conn.execute(
        "INSERT INTO sync_logs (user_id, created_at, level, message) VALUES (?, ?, ?, ?)",
        (uid, utc_now_iso(), level, message),
    )
    conn.execute(
        "DELETE FROM sync_logs WHERE user_id = ? AND id NOT IN ("
        "SELECT id FROM sync_logs WHERE user_id = ? ORDER BY id DESC LIMIT ?)",
        (uid, uid, max_entries),
    )
    conn.commit()


def get_sync_logs(conn, user_id=1, limit=50):
    rows = conn.execute(
        "SELECT id, created_at, level, message FROM sync_logs "
        "WHERE user_id = ? ORDER BY id DESC LIMIT ?",
        (int(user_id), int(limit)),
    ).fetchall()
    return [
        {"id": r[0], "created_at": r[1], "level": r[2], "message": r[3]}
        for r in rows
    ]


def record_sync_run_metrics(conn, user_id, *, success, duration_ms, counters=None):
    uid = int(user_id)
    _ensure_user_rows(conn, uid)
    counters = counters or {}
    updates = [
        "total_sync_runs = total_sync_runs + 1",
        "total_duration_ms = total_duration_ms + ?",
        "last_duration_ms = ?",
    ]
    params = [max(0, int(duration_ms)), max(0, int(duration_ms))]
    if success:
        updates.append("successful_sync_runs = successful_sync_runs + 1")
    else:
        updates.append("failed_sync_runs = failed_sync_runs + 1")

    for col in METRIC_COUNTER_COLUMNS:
        delta = int(counters.get(col) or 0)
        if delta > 0:
            updates.append(f"{col} = {col} + ?")
            params.append(delta)

    params.append(uid)
    conn.execute(f"UPDATE sync_metrics SET {', '.join(updates)} WHERE user_id = ?", params)
    conn.commit()


def make_project_pair_key(todoist_project_id, vikunja_project_id):
    t_pid = (todoist_project_id or "").strip()
    return f"{t_pid or '*'}::{int(vikunja_project_id)}"


def record_project_sync(
    conn,
    user_id,
    *,
    todoist_project_id,
    todoist_project_name,
    vikunja_project_id,
    vikunja_project_name,
    changes=0,
):
    uid = int(user_id)
    now = utc_now_iso()
    t_pid = (todoist_project_id or "").strip()
    key = make_project_pair_key(t_pid, vikunja_project_id)
    conn.execute(
        """
        INSERT INTO synced_projects (
            user_id, project_pair_key, todoist_project_id, todoist_project_name,
            vikunja_project_id, vikunja_project_name,
            first_synced_at, last_synced_at, total_syncs, total_changes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
        ON CONFLICT(user_id, project_pair_key) DO UPDATE SET
            todoist_project_name = CASE
                WHEN excluded.todoist_project_name != '' THEN excluded.todoist_project_name
                ELSE synced_projects.todoist_project_name
            END,
            vikunja_project_name = CASE
                WHEN excluded.vikunja_project_name != '' THEN excluded.vikunja_project_name
                ELSE synced_projects.vikunja_project_name
            END,
            last_synced_at = excluded.last_synced_at,
            total_syncs = synced_projects.total_syncs + 1,
            total_changes = synced_projects.total_changes + excluded.total_changes
        """,
        (
            uid,
            key,
            t_pid,
            (todoist_project_name or "").strip(),
            int(vikunja_project_id),
            (vikunja_project_name or "").strip(),
            now,
            now,
            max(0, int(changes)),
        ),
    )
    conn.commit()
    return key


def record_activity_event(
    conn,
    user_id,
    *,
    action,
    direction="system",
    vikunja_project_id=None,
    project_label="",
    task_title="",
    details="",
):
    conn.execute(
        """
        INSERT INTO activity_events (
            user_id, created_at, action, direction, vikunja_project_id,
            project_label, task_title, details
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int(user_id),
            utc_now_iso(),
            action,
            direction,
            vikunja_project_id,
            (project_label or "").strip(),
            (task_title or "").strip(),
            (details or "").strip(),
        ),
    )
    conn.commit()


def get_activity_events(conn, user_id=1, *, limit=100, offset=0, action=None, query=None):
    where = ["user_id = ?"]
    params = [int(user_id)]
    if action and action != "all":
        where.append("action = ?")
        params.append(action)
    if query:
        q = f"%{query.strip().lower()}%"
        where.append(
            "(LOWER(task_title) LIKE ? OR LOWER(details) LIKE ? OR LOWER(project_label) LIKE ?)"
        )
        params.extend([q, q, q])

    where_sql = f"WHERE {' AND '.join(where)}"
    total = conn.execute(
        f"SELECT COUNT(*) FROM activity_events {where_sql}",
        params,
    ).fetchone()[0]

    rows = conn.execute(
        f"SELECT id, created_at, action, direction, vikunja_project_id, "
        f"project_label, task_title, details "
        f"FROM activity_events {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
        [*params, int(limit), int(offset)],
    ).fetchall()

    events = [
        {
            "id": r[0],
            "created_at": r[1],
            "action": r[2],
            "direction": r[3],
            "vikunja_project_id": r[4],
            "project_label": r[5],
            "task_title": r[6],
            "details": r[7],
        }
        for r in rows
    ]
    return {"total": total, "events": events}


def get_task_stats(conn, user_id=1):
    uid = int(user_id)
    total = conn.execute("SELECT COUNT(*) FROM task_map WHERE user_id = ?", (uid,)).fetchone()[0]
    done = conn.execute(
        "SELECT COUNT(*) FROM task_map WHERE user_id = ? AND is_done = 1",
        (uid,),
    ).fetchone()[0]
    comments_total = conn.execute(
        "SELECT COUNT(*) FROM comment_map WHERE user_id = ?",
        (uid,),
    ).fetchone()[0]
    return {
        "mapped_total": total,
        "mapped_open": total - done,
        "mapped_done": done,
        "comments_total": comments_total,
    }


def get_overview_data(
    conn,
    user_id=1,
    *,
    activity_limit=50,
    activity_offset=0,
    activity_action=None,
    activity_query=None,
):
    uid = int(user_id)
    settings = load_settings(conn, uid)
    status = get_sync_status(conn, uid)
    stats = get_task_stats(conn, uid)

    row = conn.execute(
        """
        SELECT instance_started_at, total_sync_runs, successful_sync_runs, failed_sync_runs,
               total_duration_ms, last_duration_ms, created_t2v, created_v2t,
               updated_t2v, updated_v2t, completed_count, reopened_count,
               deleted_t2v, deleted_v2t, comments_synced, subtasks_linked
        FROM sync_metrics WHERE user_id = ?
        """,
        (uid,),
    ).fetchone()

    total_runs = row[1] or 0
    ok_runs = row[2] or 0
    fail_runs = row[3] or 0
    total_dur = row[4] or 0
    avg_dur = round(total_dur / total_runs) if total_runs > 0 else 0
    success_rate = round((ok_runs / total_runs) * 100, 1) if total_runs > 0 else 100.0
    completion_rate = (
        round((stats["mapped_done"] / stats["mapped_total"]) * 100, 1)
        if stats["mapped_total"] > 0
        else 0.0
    )

    t2v_actions = (row[6] or 0) + (row[8] or 0) + (row[12] or 0)
    v2t_actions = (row[7] or 0) + (row[9] or 0) + (row[13] or 0)
    total_activities = conn.execute(
        "SELECT COUNT(*) FROM activity_events WHERE user_id = ?",
        (uid,),
    ).fetchone()[0]

    metrics = {
        "instance_started_at": row[0],
        "total_sync_runs": total_runs,
        "successful_sync_runs": ok_runs,
        "failed_sync_runs": fail_runs,
        "success_rate": success_rate,
        "avg_duration_ms": avg_dur,
        "last_duration_ms": row[5] or 0,
        "created_t2v": row[6] or 0,
        "created_v2t": row[7] or 0,
        "created_total": (row[6] or 0) + (row[7] or 0),
        "updated_t2v": row[8] or 0,
        "updated_v2t": row[9] or 0,
        "updated_total": (row[8] or 0) + (row[9] or 0),
        "completed_count": row[10] or 0,
        "reopened_count": row[11] or 0,
        "deleted_t2v": row[12] or 0,
        "deleted_v2t": row[13] or 0,
        "deleted_total": (row[12] or 0) + (row[13] or 0),
        "comments_synced": row[14] or 0,
        "subtasks_linked": row[15] or 0,
        "t2v_actions": t2v_actions,
        "v2t_actions": v2t_actions,
        "completion_rate": completion_rate,
        "total_activities": total_activities,
    }

    active_keys = set(status.get("active_project_keys") or [])
    if not active_keys and settings["VIKUNJA_PROJECT_ID"].isdigit():
        active_keys.add(make_project_pair_key(settings["TODOIST_PROJECT_ID"], int(settings["VIKUNJA_PROJECT_ID"])))

    task_counts_by_vproj = {}
    for r in conn.execute(
        "SELECT vikunja_project_id, COUNT(*), SUM(CASE WHEN is_done = 1 THEN 1 ELSE 0 END) "
        "FROM task_map WHERE user_id = ? AND vikunja_project_id IS NOT NULL GROUP BY vikunja_project_id",
        (uid,),
    ).fetchall():
        task_counts_by_vproj[r[0]] = {"total": r[1], "done": r[2] or 0, "open": r[1] - (r[2] or 0)}

    projects = []
    seen_vpids = set()
    proj_rows = conn.execute(
        """
        SELECT project_pair_key, todoist_project_id, todoist_project_name,
               vikunja_project_id, vikunja_project_name,
               first_synced_at, last_synced_at, total_syncs, total_changes
        FROM synced_projects
        WHERE user_id = ?
        ORDER BY last_synced_at DESC
        """,
        (uid,),
    ).fetchall()

    for r in proj_rows:
        vpid = r[3]
        seen_vpids.add(vpid)
        counts = task_counts_by_vproj.get(vpid, {"total": 0, "open": 0, "done": 0})
        is_active = r[0] in active_keys
        proj_rate = round((counts["done"] / counts["total"]) * 100, 1) if counts["total"] > 0 else 0.0
        projects.append({
            "key": r[0],
            "todoist_project_id": r[1],
            "todoist_project_name": r[2] or ("All Projects" if not r[1] else r[1]),
            "vikunja_project_id": vpid,
            "vikunja_project_name": r[4] or f"Project #{vpid}",
            "first_synced_at": r[5],
            "last_synced_at": r[6],
            "total_syncs": r[7] or 0,
            "total_changes": r[8] or 0,
            "tasks_total": counts["total"],
            "tasks_open": counts["open"],
            "tasks_done": counts["done"],
            "completion_rate": proj_rate,
            "is_active": is_active,
        })

    for vpid, counts in sorted(task_counts_by_vproj.items()):
        if vpid in seen_vpids:
            continue
        proj_rate = round((counts["done"] / counts["total"]) * 100, 1) if counts["total"] > 0 else 0.0
        projects.append({
            "key": f"legacy::{vpid}",
            "todoist_project_id": "",
            "todoist_project_name": "Historical Project",
            "vikunja_project_id": vpid,
            "vikunja_project_name": f"Project #{vpid}",
            "first_synced_at": metrics["instance_started_at"],
            "last_synced_at": None,
            "total_syncs": 0,
            "total_changes": 0,
            "tasks_total": counts["total"],
            "tasks_open": counts["open"],
            "tasks_done": counts["done"],
            "completion_rate": proj_rate,
            "is_active": False,
        })

    active_projects = sorted(
        [p for p in projects if p["is_active"]],
        key=lambda p: (p["todoist_project_name"] or "").lower(),
    )
    archived_projects = sorted(
        [p for p in projects if not p["is_active"]],
        key=lambda p: p["last_synced_at"] or "",
        reverse=True,
    )
    projects = active_projects + archived_projects

    activities = get_activity_events(
        conn,
        uid,
        limit=activity_limit,
        offset=activity_offset,
        action=activity_action,
        query=activity_query,
    )
    pending = get_latest_pending_approval(conn, uid)

    return {
        "status": status,
        "stats": stats,
        "metrics": metrics,
        "projects": projects,
        "projects_count": len(projects),
        "active_projects_count": len(active_projects),
        "mirror_all_projects": settings["MIRROR_ALL_PROJECTS"],
        "sync_interval": settings["SYNC_INTERVAL"],
        "pending_approval": pending,
        "activities": activities["events"],
        "activities_total": activities["total"],
    }


# ---------------------------------------------------------------------------
# Per-user pending approvals
# ---------------------------------------------------------------------------


def _row_to_approval(row):
    if not row:
        return None
    try:
        ops = json.loads(row[6] or "[]")
    except ValueError:
        ops = []
    return {
        "id": row[0],
        "user_id": row[1],
        "token": row[2],
        "plan_hash": row[3],
        "status": row[4],
        "change_count": row[5],
        "operations": ops,
        "todoist_task_id": row[7],
        "vikunja_task_id": row[8],
        "created_at": row[9],
        "decided_at": row[10],
    }


def create_pending_approval(
    conn,
    user_id,
    *,
    token,
    plan_hash,
    operations,
    todoist_task_id=None,
    vikunja_task_id=None,
):
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO pending_approvals (
            user_id, token, plan_hash, status, change_count, operations_json,
            todoist_task_id, vikunja_task_id, created_at
        ) VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?)
        """,
        (
            int(user_id),
            token,
            plan_hash,
            len(operations),
            json.dumps(operations, ensure_ascii=False),
            todoist_task_id,
            vikunja_task_id,
            now,
        ),
    )
    conn.commit()
    return get_approval_by_token(conn, token)


def get_approval_by_token(conn, token):
    row = conn.execute(
        "SELECT id, user_id, token, plan_hash, status, change_count, operations_json, "
        "todoist_task_id, vikunja_task_id, created_at, decided_at "
        "FROM pending_approvals WHERE token = ?",
        (token,),
    ).fetchone()
    return _row_to_approval(row)


def get_latest_approval_for_hash(conn, user_id, plan_hash):
    row = conn.execute(
        "SELECT id, user_id, token, plan_hash, status, change_count, operations_json, "
        "todoist_task_id, vikunja_task_id, created_at, decided_at "
        "FROM pending_approvals WHERE user_id = ? AND plan_hash = ? AND status != 'expired' "
        "ORDER BY id DESC LIMIT 1",
        (int(user_id), plan_hash),
    ).fetchone()
    return _row_to_approval(row)


def get_latest_pending_approval(conn, user_id):
    row = conn.execute(
        "SELECT id, user_id, token, plan_hash, status, change_count, operations_json, "
        "todoist_task_id, vikunja_task_id, created_at, decided_at "
        "FROM pending_approvals WHERE user_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 1",
        (int(user_id),),
    ).fetchone()
    return _row_to_approval(row)


def set_approval_status(conn, token, status):
    now = utc_now_iso()
    conn.execute(
        "UPDATE pending_approvals SET status = ?, decided_at = ? WHERE token = ?",
        (status, now, token),
    )
    conn.commit()
    return get_approval_by_token(conn, token)


def expire_pending_approvals(conn, user_id, exclude_token=None):
    now = utc_now_iso()
    uid = int(user_id)
    if exclude_token:
        conn.execute(
            "UPDATE pending_approvals SET status = 'expired', decided_at = ? "
            "WHERE user_id = ? AND status = 'pending' AND token != ?",
            (now, uid, exclude_token),
        )
    else:
        conn.execute(
            "UPDATE pending_approvals SET status = 'expired', decided_at = ? "
            "WHERE user_id = ? AND status = 'pending'",
            (now, uid),
        )
    conn.commit()


def get_approvals_to_cleanup(conn, user_id):
    rows = conn.execute(
        "SELECT id, user_id, token, plan_hash, status, change_count, operations_json, "
        "todoist_task_id, vikunja_task_id, created_at, decided_at "
        "FROM pending_approvals "
        "WHERE user_id = ? AND status IN ('approved', 'rejected', 'executed', 'expired') "
        "AND (todoist_task_id IS NOT NULL OR vikunja_task_id IS NOT NULL)",
        (int(user_id),),
    ).fetchall()
    return [_row_to_approval(r) for r in rows]


def clear_approval_inbox_tasks(conn, approval_id):
    conn.execute(
        "UPDATE pending_approvals SET todoist_task_id = NULL, vikunja_task_id = NULL WHERE id = ?",
        (int(approval_id),),
    )
    conn.commit()


def get_approval_task_ids(conn, user_id):
    rows = conn.execute(
        "SELECT todoist_task_id, vikunja_task_id FROM pending_approvals "
        "WHERE user_id = ? AND (todoist_task_id IS NOT NULL OR vikunja_task_id IS NOT NULL)",
        (int(user_id),),
    ).fetchall()
    t_ids = {str(r[0]) for r in rows if r[0]}
    v_ids = {int(r[1]) for r in rows if r[1] is not None}
    return t_ids, v_ids
