"""
SQLite database schema and helper functions for the EPICS Digital Evidence Platform.

Tables:
    - users:         Investigator profiles, roles, and salted password hashes
    - cases:         Investigation cases with status, priority, and assigned investigator
    - evidence:      Digital evidence records, SHA-256 hashes, metadata, and case linkage.
                     Purged evidence keeps its row (purged_at / purged_by are set) so the
                     record of what was received, and its hash, is never lost.
    - activity_logs: Forensic audit trail tracking every upload, verification, and tamper test.
                     The table is append-only (SQLite triggers block UPDATE and DELETE) and
                     hash-chained: every entry stores the SHA-256 of the entry before it, so
                     changing, deleting or inserting a row in the middle is detected by
                     verify_audit_chain().
"""
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from flask import current_app, g
from werkzeug.security import generate_password_hash, check_password_hash

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL,
    email         TEXT    NOT NULL UNIQUE,
    password_hash TEXT    NOT NULL,
    role          TEXT    NOT NULL,
    badge_number  TEXT    NOT NULL,
    created_at    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS cases (
    case_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    case_number   TEXT    NOT NULL UNIQUE,
    title         TEXT    NOT NULL,
    description   TEXT,
    status        TEXT    NOT NULL DEFAULT 'Open',
    priority      TEXT    NOT NULL DEFAULT 'Medium',
    created_by    INTEGER NOT NULL,
    created_at    TEXT    NOT NULL,
    FOREIGN KEY (created_by) REFERENCES users(user_id)
);

CREATE TABLE IF NOT EXISTS evidence (
    evidence_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id           INTEGER,
    original_filename TEXT    NOT NULL,
    stored_filename   TEXT    NOT NULL UNIQUE,
    file_type         TEXT    NOT NULL,
    mime_type         TEXT    NOT NULL,
    file_size         INTEGER NOT NULL,
    sha256_hash       TEXT    NOT NULL,
    uploaded_at       TEXT    NOT NULL,
    uploaded_by       INTEGER,
    notes             TEXT,
    purged_at         TEXT,
    purged_by         INTEGER,
    FOREIGN KEY (case_id) REFERENCES cases(case_id),
    FOREIGN KEY (uploaded_by) REFERENCES users(user_id),
    FOREIGN KEY (purged_by) REFERENCES users(user_id)
);

CREATE TABLE IF NOT EXISTS activity_logs (
    log_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER,
    user_name   TEXT    NOT NULL,
    case_id     INTEGER,
    evidence_id INTEGER,
    action      TEXT    NOT NULL,
    details     TEXT    NOT NULL,
    timestamp   TEXT    NOT NULL,
    prev_hash   TEXT,
    entry_hash  TEXT,
    FOREIGN KEY (user_id) REFERENCES users(user_id),
    FOREIGN KEY (case_id) REFERENCES cases(case_id),
    FOREIGN KEY (evidence_id) REFERENCES evidence(evidence_id)
);
"""

# Created after any schema migration, because sealing an older database's
# audit rows needs to UPDATE them once.
AUDIT_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS activity_logs_no_update
BEFORE UPDATE ON activity_logs
BEGIN
    SELECT RAISE(ABORT, 'activity_logs is append-only: audit entries cannot be changed');
END;

CREATE TRIGGER IF NOT EXISTS activity_logs_no_delete
BEFORE DELETE ON activity_logs
BEGIN
    SELECT RAISE(ABORT, 'activity_logs is append-only: audit entries cannot be deleted');
END;
"""

# prev_hash of the very first audit entry.
GENESIS_HASH = "0" * 64

# The audit columns covered by each entry's hash, in a fixed order.
AUDIT_HASHED_FIELDS = ("user_id", "user_name", "case_id", "evidence_id",
                       "action", "details", "timestamp")


def get_db():
    """Open one database connection per request and reuse it."""
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row  # Access columns by name
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(error=None):
    """Close the database connection at the end of each request."""
    db = g.pop("db", None)
    if db is not None:
        db.close()


def current_utc_time():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def init_db(app):
    """Create all tables and seed default demo data if database is new."""
    app.teardown_appcontext(close_db)
    with app.app_context():
        db = get_db()
        db.executescript(SCHEMA)
        migrate_schema(db)
        db.executescript(AUDIT_TRIGGERS)
        seed_default_data(db)


def _column_names(db, table):
    return {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}


def migrate_schema(db):
    """
    Bring a database created by an older version of the app up to date.

    CREATE TABLE IF NOT EXISTS does not add new columns to existing tables,
    so they are added here. Audit entries written before hash chaining
    existed are sealed into the chain once, at the moment the columns are
    added; any change made to them before that point cannot be detected.
    """
    evidence_columns = _column_names(db, "evidence")
    if "purged_at" not in evidence_columns:
        db.execute("ALTER TABLE evidence ADD COLUMN purged_at TEXT")
    if "purged_by" not in evidence_columns:
        db.execute("ALTER TABLE evidence ADD COLUMN purged_by INTEGER REFERENCES users(user_id)")

    log_columns = _column_names(db, "activity_logs")
    if "entry_hash" not in log_columns:
        if "prev_hash" not in log_columns:
            db.execute("ALTER TABLE activity_logs ADD COLUMN prev_hash TEXT")
        db.execute("ALTER TABLE activity_logs ADD COLUMN entry_hash TEXT")
        prev_hash = GENESIS_HASH
        for row in db.execute("SELECT * FROM activity_logs ORDER BY log_id ASC").fetchall():
            entry_hash = compute_entry_hash(prev_hash, row)
            db.execute(
                "UPDATE activity_logs SET prev_hash = ?, entry_hash = ? WHERE log_id = ?",
                (prev_hash, entry_hash, row["log_id"]),
            )
            prev_hash = entry_hash
    db.commit()


def seed_default_data(db):
    """Seed single authorized investigator profile, realistic cases, and initial activity."""
    user_count = db.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]
    if user_count == 0:
        now = current_utc_time()
        # Seed single authorized investigator
        db.execute(
            "INSERT INTO users (name, email, password_hash, role, badge_number, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "Investigator Sharma",
                "investigator@cybercell.gov",
                generate_password_hash("investigator123"),
                "Investigator",
                "INV-5821",
                now,
            ),
        )
        db.commit()

    case_count = db.execute("SELECT COUNT(*) AS cnt FROM cases").fetchone()["cnt"]
    if case_count == 0:
        now = current_utc_time()
        db.execute(
            "INSERT INTO cases (case_number, title, description, status, priority, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "CASE-2026-001",
                "Unauthorized Financial Exfiltration (FinCorp Phishing)",
                "Investigation into spear-phishing incident targeting corporate accounts. Key evidence includes fraudulent payment notices and email headers.",
                "Open",
                "High",
                1,
                now,
            ),
        )
        db.execute(
            "INSERT INTO cases (case_number, title, description, status, priority, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "CASE-2026-002",
                "Digital Extortion via Encrypted Chat Logs",
                "Ransom threat communication reported by complainant. Chat screenshot and incident notes submitted for cryptographic hashing and verification.",
                "Under Review",
                "Critical",
                1,
                now,
            ),
        )
        db.execute(
            "INSERT INTO cases (case_number, title, description, status, priority, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "CASE-2026-003",
                "Intellectual Property Breach & Source Code Leak",
                "Alleged insider data exfiltration. Technical logs and document attachments pending preliminary forensic triage.",
                "Open",
                "Medium",
                1,
                now,
            ),
        )
        db.commit()

        # Seed initial audit log entries
        log_activity(
            user_id=1,
            user_name="Investigator Sharma",
            action="SYSTEM_INIT",
            details="System initialized with baseline demonstration cases under authorized investigator custody.",
            case_id=1,
        )


# ----------------------------------------------------------- Users & Auth

def get_user_by_id(user_id):
    return get_db().execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()


def get_user_by_email(email):
    return get_db().execute("SELECT * FROM users WHERE LOWER(email) = LOWER(?)", (email.strip(),)).fetchone()


def authenticate_user(email, password):
    user = get_user_by_email(email)
    if user and check_password_hash(user["password_hash"], password):
        return user
    return None


def list_users():
    return get_db().execute("SELECT user_id, name, email, role, badge_number FROM users ORDER BY user_id ASC").fetchall()


# ----------------------------------------------------------------- Cases

def create_case(case_number, title, description, priority, created_by):
    db = get_db()
    now = current_utc_time()
    cursor = db.execute(
        "INSERT INTO cases (case_number, title, description, priority, created_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (case_number.strip().upper(), title.strip(), description.strip(), priority, created_by, now),
    )
    db.commit()
    case_id = cursor.lastrowid
    user = get_user_by_id(created_by)
    user_name = user["name"] if user else "Investigator"
    log_activity(
        user_id=created_by,
        user_name=user_name,
        action="CASE_CREATED",
        details=f"Created investigation case {case_number}: '{title}' ({priority} priority)",
        case_id=case_id,
    )
    return case_id


def get_case(case_id):
    return get_db().execute(
        """
        SELECT c.*, u.name AS investigator_name, u.badge_number,
               (SELECT COUNT(*) FROM evidence e
                WHERE e.case_id = c.case_id AND e.purged_at IS NULL) AS evidence_count
        FROM cases c
        LEFT JOIN users u ON c.created_by = u.user_id
        WHERE c.case_id = ?
        """,
        (case_id,),
    ).fetchone()


def list_cases(status_filter=None):
    db = get_db()
    query = """
        SELECT c.*, u.name AS investigator_name,
               (SELECT COUNT(*) FROM evidence e
                WHERE e.case_id = c.case_id AND e.purged_at IS NULL) AS evidence_count
        FROM cases c
        LEFT JOIN users u ON c.created_by = u.user_id
    """
    params = []
    if status_filter and status_filter != "All":
        query += " WHERE c.status = ?"
        params.append(status_filter)
    query += " ORDER BY c.case_id DESC"
    return db.execute(query, params).fetchall()


def update_case_status(case_id, new_status, user_id=None, user_name="Investigator", reason=None):
    """Update case status and log the action in the forensic audit trail."""
    db = get_db()
    case = get_case(case_id)
    if not case:
        return False
    old_status = case["status"]
    db.execute("UPDATE cases SET status = ? WHERE case_id = ?", (new_status, case_id))
    db.commit()

    if new_status == "Closed":
        action = "CASE_CLOSED"
    elif new_status == "Open":
        action = "CASE_REOPENED"
    else:
        action = "CASE_STATUS_UPDATED"

    reason_str = f" Reason: {reason}" if reason else ""
    details = f"Case #{case['case_number']} ('{case['title']}') status changed from '{old_status}' to '{new_status}'.{reason_str}"

    log_activity(
        user_id=user_id,
        user_name=user_name,
        action=action,
        details=details,
        case_id=case_id,
    )
    return True


# -------------------------------------------------------------- Evidence

def add_evidence(original_filename, stored_filename, file_type, mime_type,
                 file_size, sha256_hash, uploaded_at, case_id=None, uploaded_by=None, notes=None):
    """Insert an evidence record and link it to an activity log."""
    db = get_db()
    cursor = db.execute(
        "INSERT INTO evidence (original_filename, stored_filename, file_type, mime_type, "
        "file_size, sha256_hash, uploaded_at, case_id, uploaded_by, notes) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (original_filename, stored_filename, file_type, mime_type,
         file_size, sha256_hash, uploaded_at, case_id, uploaded_by, notes),
    )
    db.commit()
    evidence_id = cursor.lastrowid

    # Log this evidence upload
    user_name = "Investigator"
    if uploaded_by:
        u = get_user_by_id(uploaded_by)
        if u:
            user_name = u["name"]

    case_info = f" under Case #{case_id}" if case_id else ""
    log_activity(
        user_id=uploaded_by,
        user_name=user_name,
        action="EVIDENCE_UPLOADED",
        # The full hash is written into the hash-chained audit log, so the
        # baseline cannot be silently replaced in the evidence table later.
        details=f"Uploaded '{original_filename}' ({file_type}, {file_size} bytes){case_info}. Recorded SHA-256: {sha256_hash}",
        case_id=case_id,
        evidence_id=evidence_id,
    )
    return evidence_id


def get_evidence(evidence_id):
    """Return one evidence record (purged or not) with case and user metadata, or None."""
    return get_db().execute(
        """
        SELECT e.*, c.case_number, c.title AS case_title, u.name AS uploader_name, u.badge_number,
               p.name AS purged_by_name
        FROM evidence e
        LEFT JOIN cases c ON e.case_id = c.case_id
        LEFT JOIN users u ON e.uploaded_by = u.user_id
        LEFT JOIN users p ON e.purged_by = p.user_id
        WHERE e.evidence_id = ?
        """,
        (evidence_id,),
    ).fetchone()


def list_recent_evidence(limit=10, case_id=None):
    """Return the most recently uploaded evidence records that have not been purged."""
    db = get_db()
    if case_id:
        return db.execute(
            """
            SELECT e.*, c.case_number, c.title AS case_title
            FROM evidence e
            LEFT JOIN cases c ON e.case_id = c.case_id
            WHERE e.case_id = ? AND e.purged_at IS NULL
            ORDER BY e.evidence_id DESC LIMIT ?
            """,
            (case_id, limit),
        ).fetchall()

    return db.execute(
        """
        SELECT e.*, c.case_number, c.title AS case_title
        FROM evidence e
        LEFT JOIN cases c ON e.case_id = c.case_id
        WHERE e.purged_at IS NULL
        ORDER BY e.evidence_id DESC LIMIT ?
        """,
        (limit,),
    ).fetchall()


def purge_evidence(evidence_id, purged_by=None):
    """
    Mark an evidence record as purged. The row is kept, together with its
    recorded hash, and the audit entries that reference it are left untouched.
    Deleting the stored file is the caller's job.

    Returns True if the record was purged now, False if it does not exist or
    was already purged.
    """
    db = get_db()
    cursor = db.execute(
        "UPDATE evidence SET purged_at = ?, purged_by = ? "
        "WHERE evidence_id = ? AND purged_at IS NULL",
        (current_utc_time(), purged_by, evidence_id),
    )
    db.commit()
    return cursor.rowcount == 1


# --------------------------------------------------------- Forensic Audit Logs

def compute_entry_hash(prev_hash, entry):
    """
    Return the SHA-256 that seals one audit entry to the entry before it.

    `entry` is a mapping (a database row or a dict) holding AUDIT_HASHED_FIELDS.
    The fields are serialised as a JSON list so the input is unambiguous.
    """
    payload = [prev_hash] + [entry[field] for field in AUDIT_HASHED_FIELDS]
    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _int_or_none(value):
    return None if value is None else int(value)


def log_activity(user_id=None, user_name="Investigator", action="ACTION", details="", case_id=None, evidence_id=None):
    """Append an audit trail event to the hash-chained activity_logs table."""
    db = get_db()
    # Normalise types first, so the values hashed here are exactly the
    # values SQLite stores and verify_audit_chain() later reads back.
    entry = {
        "user_id": _int_or_none(user_id),
        "user_name": str(user_name),
        "case_id": _int_or_none(case_id),
        "evidence_id": _int_or_none(evidence_id),
        "action": str(action),
        "details": str(details),
        "timestamp": current_utc_time(),
    }

    # Take the write lock before reading the previous hash, so two requests
    # logging at the same moment cannot both chain onto the same entry.
    started_transaction = not db.in_transaction
    if started_transaction:
        db.execute("BEGIN IMMEDIATE")
    try:
        last = db.execute(
            "SELECT entry_hash FROM activity_logs ORDER BY log_id DESC LIMIT 1"
        ).fetchone()
        prev_hash = last["entry_hash"] if last else GENESIS_HASH
        entry_hash = compute_entry_hash(prev_hash, entry)
        db.execute(
            "INSERT INTO activity_logs (user_id, user_name, case_id, evidence_id, action, details, "
            "timestamp, prev_hash, entry_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            tuple(entry[field] for field in AUDIT_HASHED_FIELDS) + (prev_hash, entry_hash),
        )
        db.commit()
    except Exception:
        if started_transaction:
            db.rollback()
        raise


def verify_audit_chain():
    """
    Walk the whole audit log in order and check every entry's hash links.

    Returns a dictionary with:
        status          -- "INTACT" or "BROKEN"
        entries_checked -- number of entries checked before stopping
        broken_log_id   -- log_id of the first bad entry (None if intact)
        reason          -- what is wrong with that entry (None if intact)

    Limitation: removing entries from the END of the log leaves a shorter
    chain that is still valid, and someone with write access to the database
    file could rebuild every hash. Detecting those needs the latest hash to be
    recorded outside the database (for example, printed in a case report).
    """
    rows = get_db().execute("SELECT * FROM activity_logs ORDER BY log_id ASC").fetchall()
    prev_hash = GENESIS_HASH
    for checked, row in enumerate(rows):
        if row["prev_hash"] != prev_hash:
            reason = ("This entry no longer links to the entry before it. An earlier "
                      "entry was changed, deleted or inserted.")
        elif row["entry_hash"] != compute_entry_hash(prev_hash, row):
            reason = "This entry's contents were changed after it was recorded."
        else:
            prev_hash = row["entry_hash"]
            continue
        return {"status": "BROKEN", "entries_checked": checked,
                "broken_log_id": row["log_id"], "reason": reason}

    return {"status": "INTACT", "entries_checked": len(rows),
            "broken_log_id": None, "reason": None}


def list_recent_activity(limit=15, case_id=None):
    """Retrieve chronological activity logs for the dashboard or case detail."""
    db = get_db()
    if case_id:
        return db.execute(
            "SELECT * FROM activity_logs WHERE case_id = ? ORDER BY log_id DESC LIMIT ?",
            (case_id, limit),
        ).fetchall()
    return db.execute(
        "SELECT * FROM activity_logs ORDER BY log_id DESC LIMIT ?",
        (limit,),
    ).fetchall()


# ------------------------------------------------------------- Dashboard Stats

def get_dashboard_stats():
    """Retrieve aggregate counts for the executive dashboard."""
    db = get_db()
    case_count = db.execute("SELECT COUNT(*) AS cnt FROM cases").fetchone()["cnt"]
    open_cases = db.execute("SELECT COUNT(*) AS cnt FROM cases WHERE status = 'Open'").fetchone()["cnt"]
    evidence_count = db.execute(
        "SELECT COUNT(*) AS cnt FROM evidence WHERE purged_at IS NULL"
    ).fetchone()["cnt"]
    verified_logs = db.execute(
        "SELECT COUNT(*) AS cnt FROM activity_logs WHERE action = 'INTEGRITY_VERIFIED'"
    ).fetchone()["cnt"]
    tamper_alerts = db.execute(
        "SELECT COUNT(*) AS cnt FROM activity_logs WHERE action = 'TAMPER_DETECTED'"
    ).fetchone()["cnt"]

    return {
        "total_cases": case_count,
        "open_cases": open_cases,
        "total_evidence": evidence_count,
        "verifications_run": verified_logs,
        "tamper_alerts": tamper_alerts,
    }
