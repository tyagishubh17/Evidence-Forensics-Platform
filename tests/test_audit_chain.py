"""Tests for the append-only, hash-chained audit log and evidence purging."""
import io
import os
import sqlite3

import pytest

from app import create_app
from app.db import (GENESIS_HASH, get_dashboard_stats, get_evidence, list_recent_evidence,
                    log_activity, verify_audit_chain)


def upload_txt(client, content=b"Synthetic note for audit tests.\n", filename="note.txt"):
    response = client.post(
        "/upload",
        data={"evidence_file": (io.BytesIO(content), filename), "case_id": "1"},
        content_type="multipart/form-data",
    )
    return int(response.headers["Location"].rsplit("/", 1)[1])


def raw_connection(app):
    """A connection outside the app, like someone editing the database file directly."""
    return sqlite3.connect(app.config["DATABASE"])


def drop_audit_triggers(conn):
    conn.execute("DROP TRIGGER activity_logs_no_update")
    conn.execute("DROP TRIGGER activity_logs_no_delete")


def all_logs(app):
    conn = raw_connection(app)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM activity_logs ORDER BY log_id ASC").fetchall()
    conn.close()
    return rows


# ------------------------------------------------------------ hash chain

def test_new_database_chain_is_intact(app):
    with app.app_context():
        result = verify_audit_chain()
    assert result["status"] == "INTACT"
    assert result["entries_checked"] >= 1
    assert all_logs(app)[0]["prev_hash"] == GENESIS_HASH


def test_every_entry_links_to_the_previous_one(app, client):
    upload_txt(client)
    client.post("/cases/1/status", data={"status": "Closed"})
    rows = all_logs(app)
    assert len(rows) >= 3
    for previous, current in zip(rows, rows[1:]):
        assert current["prev_hash"] == previous["entry_hash"]
        assert len(current["entry_hash"]) == 64


def test_audit_entries_cannot_be_changed_or_deleted(app):
    conn = raw_connection(app)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE activity_logs SET details = 'rewritten' WHERE log_id = 1")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM activity_logs WHERE log_id = 1")
    conn.close()


def test_modified_entry_is_detected(app, client):
    upload_txt(client)
    client.post("/cases/1/status", data={"status": "Closed"})
    target = all_logs(app)[1]["log_id"]

    conn = raw_connection(app)
    drop_audit_triggers(conn)
    conn.execute("UPDATE activity_logs SET details = 'Nothing happened here.' WHERE log_id = ?", (target,))
    conn.commit()
    conn.close()

    with app.app_context():
        result = verify_audit_chain()
    assert result["status"] == "BROKEN"
    assert result["broken_log_id"] == target
    assert "changed after it was recorded" in result["reason"]


def test_deleted_entry_is_detected(app, client):
    upload_txt(client)
    client.post("/cases/1/status", data={"status": "Closed"})
    rows = all_logs(app)
    deleted, following = rows[1]["log_id"], rows[2]["log_id"]

    conn = raw_connection(app)
    drop_audit_triggers(conn)
    conn.execute("DELETE FROM activity_logs WHERE log_id = ?", (deleted,))
    conn.commit()
    conn.close()

    with app.app_context():
        result = verify_audit_chain()
    assert result["status"] == "BROKEN"
    assert result["broken_log_id"] == following
    assert "no longer links" in result["reason"]


def test_activity_page_shows_chain_status(app, client):
    upload_txt(client)
    html = client.get("/activity").data.decode()
    assert "Audit chain INTACT" in html

    target = all_logs(app)[0]["log_id"]
    conn = raw_connection(app)
    drop_audit_triggers(conn)
    conn.execute("UPDATE activity_logs SET user_name = 'Someone Else' WHERE log_id = ?", (target,))
    conn.commit()
    conn.close()

    html = client.get("/activity").data.decode()
    assert f"Audit chain BROKEN at entry #{target}" in html


def test_ids_passed_as_strings_still_verify(app):
    # SQLite stores "1" in an INTEGER column as 1; the hash must match what is stored.
    with app.test_request_context():
        log_activity(user_id="1", user_name="Investigator Sharma", action="TEST",
                     details="String ids", case_id="1")
        assert verify_audit_chain()["status"] == "INTACT"


def test_upload_entry_records_the_full_hash(app, client):
    evidence_id = upload_txt(client)
    with app.app_context():
        full_hash = get_evidence(evidence_id)["sha256_hash"]
    uploads = [row for row in all_logs(app) if row["action"] == "EVIDENCE_UPLOADED"]
    assert full_hash in uploads[-1]["details"]


# ------------------------------------------------- legacy database upgrade

OLD_SCHEMA = """
CREATE TABLE users (user_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, role TEXT NOT NULL,
    badge_number TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE cases (case_id INTEGER PRIMARY KEY AUTOINCREMENT, case_number TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL, description TEXT, status TEXT NOT NULL DEFAULT 'Open',
    priority TEXT NOT NULL DEFAULT 'Medium', created_by INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE evidence (evidence_id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER,
    original_filename TEXT NOT NULL, stored_filename TEXT NOT NULL UNIQUE, file_type TEXT NOT NULL,
    mime_type TEXT NOT NULL, file_size INTEGER NOT NULL, sha256_hash TEXT NOT NULL,
    uploaded_at TEXT NOT NULL, uploaded_by INTEGER, notes TEXT);
CREATE TABLE activity_logs (log_id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
    user_name TEXT NOT NULL, case_id INTEGER, evidence_id INTEGER, action TEXT NOT NULL,
    details TEXT NOT NULL, timestamp TEXT NOT NULL);
INSERT INTO activity_logs (user_name, action, details, timestamp)
    VALUES ('Investigator Sharma', 'USER_LOGIN', 'Old entry one', '2026-11-20 10:00:00 UTC');
INSERT INTO activity_logs (user_name, action, details, timestamp)
    VALUES ('Investigator Sharma', 'USER_LOGOUT', 'Old entry two', '2026-11-20 10:05:00 UTC');
"""


def test_database_from_older_version_is_upgraded_and_sealed(tmp_path):
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(OLD_SCHEMA)
    conn.close()

    app = create_app({
        "TESTING": True,
        "SECRET_KEY": "test-only-key",
        "UPLOAD_FOLDER": str(tmp_path / "uploads"),
        "TEST_COPY_FOLDER": str(tmp_path / "test_copies"),
        "DATABASE": str(db_path),
    })

    rows = all_logs(app)
    assert [r["details"] for r in rows[:2]] == ["Old entry one", "Old entry two"]
    assert rows[0]["prev_hash"] == GENESIS_HASH
    with app.app_context():
        assert verify_audit_chain()["status"] == "INTACT"

    conn = raw_connection(app)
    evidence_columns = {row[1] for row in conn.execute("PRAGMA table_info(evidence)")}
    assert {"purged_at", "purged_by"} <= evidence_columns
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM activity_logs")
    conn.close()


# ------------------------------------------------------------ purging

def test_purge_keeps_record_and_audit_history(app, client):
    evidence_id = upload_txt(client)
    with app.app_context():
        record = get_evidence(evidence_id)
        evidence_before = get_dashboard_stats()["total_evidence"]
    stored_path = os.path.join(app.config["UPLOAD_FOLDER"], record["stored_filename"])
    assert os.path.isfile(stored_path)

    response = client.post(f"/evidence/{evidence_id}/delete", follow_redirects=True)
    assert b"was successfully removed" in response.data

    # The file is gone, but the record and its recorded hash are kept.
    assert not os.path.exists(stored_path)
    with app.app_context():
        purged = get_evidence(evidence_id)
        assert purged["purged_at"] is not None
        assert purged["purged_by"] == 1
        assert purged["sha256_hash"] == record["sha256_hash"]
        assert evidence_id not in [e["evidence_id"] for e in list_recent_evidence(50)]
        assert get_dashboard_stats()["total_evidence"] == evidence_before - 1
        assert verify_audit_chain()["status"] == "INTACT"

    # Audit entries about this evidence still point at it.
    actions = [row["action"] for row in all_logs(app) if row["evidence_id"] == evidence_id]
    assert actions == ["EVIDENCE_UPLOADED", "EVIDENCE_PURGED"]
    purge_entry = [row for row in all_logs(app) if row["action"] == "EVIDENCE_PURGED"][-1]
    assert record["sha256_hash"] in purge_entry["details"]
    assert "Stored file deleted." in purge_entry["details"]


def test_purged_evidence_cannot_be_opened_or_purged_again(app, client):
    evidence_id = upload_txt(client)
    client.post(f"/evidence/{evidence_id}/delete")

    response = client.get(f"/evidence/{evidence_id}", follow_redirects=True)
    assert b"was purged on" in response.data

    for action in ("verify", "tamper-test", "delete"):
        response = client.post(f"/evidence/{evidence_id}/{action}", follow_redirects=True)
        assert b"was purged on" in response.data

    purges = [row for row in all_logs(app) if row["action"] == "EVIDENCE_PURGED"]
    assert len(purges) == 1


def test_purged_evidence_is_not_counted_on_its_case(app, client):
    evidence_id = upload_txt(client)
    before = client.get("/cases/1").data.decode()
    assert "note.txt" in before

    client.post(f"/evidence/{evidence_id}/delete")
    with app.app_context():
        from app.db import get_case
        assert get_case(1)["evidence_count"] == 0
