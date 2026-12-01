"""Tests for CSRF protection on form submissions (app/csrf.py)."""
import io
import os
import re

import pytest

from app import create_app
from app.db import get_evidence, list_cases

TOKEN_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')


@pytest.fixture
def csrf_app(tmp_path):
    return create_app({
        "TESTING": True,
        "SECRET_KEY": "test-only-key",
        "UPLOAD_FOLDER": str(tmp_path / "uploads"),
        "TEST_COPY_FOLDER": str(tmp_path / "test_copies"),
        "DATABASE": str(tmp_path / "test.db"),
        "CSRF_ENABLED": True,
    })


@pytest.fixture
def csrf_client(csrf_app):
    c = csrf_app.test_client()
    with c.session_transaction() as sess:
        sess["user_id"] = 1
    return c


def page_token(client, path="/"):
    match = TOKEN_PATTERN.search(client.get(path).data.decode())
    assert match, f"no CSRF token found on {path}"
    return match.group(1)


def case_numbers(app):
    with app.app_context():
        return [c["case_number"] for c in list_cases()]


def test_csrf_is_enabled_by_default():
    from config import Config
    assert Config.CSRF_ENABLED is True


def test_every_post_form_carries_the_token(csrf_client):
    for path in ("/", "/cases", "/cases/1", "/login"):
        html = csrf_client.get(path).data.decode()
        post_forms = len(re.findall(r'<form[^>]*method="post"', html))
        assert post_forms > 0
        assert len(TOKEN_PATTERN.findall(html)) == post_forms, path


def test_post_without_token_is_rejected(csrf_app, csrf_client):
    response = csrf_client.post("/cases/new", data={
        "case_number": "CASE-CSRF-1", "title": "Forged case",
    }, follow_redirects=True)
    assert b"did not come from this site" in response.data
    assert "CASE-CSRF-1" not in case_numbers(csrf_app)


def test_post_with_wrong_token_is_rejected(csrf_app, csrf_client):
    page_token(csrf_client)  # make sure the session has a real token
    response = csrf_client.post("/cases/new", data={
        "case_number": "CASE-CSRF-2", "title": "Forged case", "csrf_token": "not-the-token",
    }, follow_redirects=True)
    assert b"did not come from this site" in response.data
    assert "CASE-CSRF-2" not in case_numbers(csrf_app)


def test_non_ascii_token_is_rejected_without_crashing(csrf_app, csrf_client):
    page_token(csrf_client)
    response = csrf_client.post("/cases/new", data={
        "case_number": "CASE-CSRF-3", "title": "Forged case", "csrf_token": "tökén",
    })
    assert response.status_code == 302
    assert "CASE-CSRF-3" not in case_numbers(csrf_app)


def test_post_with_valid_token_is_accepted(csrf_app, csrf_client):
    token = page_token(csrf_client, "/cases")
    response = csrf_client.post("/cases/new", data={
        "case_number": "CASE-CSRF-4", "title": "Genuine case", "csrf_token": token,
    }, follow_redirects=True)
    assert b"successfully registered" in response.data
    assert "CASE-CSRF-4" in case_numbers(csrf_app)


def test_forged_upload_saves_nothing(csrf_app, csrf_client):
    csrf_client.post("/upload", data={
        "evidence_file": (io.BytesIO(b"forged\n"), "forged.txt"),
    }, content_type="multipart/form-data")
    assert os.listdir(csrf_app.config["UPLOAD_FOLDER"]) == []


def test_forged_purge_leaves_evidence_untouched(csrf_app, csrf_client):
    token = page_token(csrf_client)
    response = csrf_client.post("/upload", data={
        "evidence_file": (io.BytesIO(b"real evidence\n"), "real.txt"),
        "csrf_token": token,
    }, content_type="multipart/form-data")
    evidence_id = int(response.headers["Location"].rsplit("/", 1)[1])

    csrf_client.post(f"/evidence/{evidence_id}/delete")  # no token
    with csrf_app.app_context():
        assert get_evidence(evidence_id)["purged_at"] is None
    assert len(os.listdir(csrf_app.config["UPLOAD_FOLDER"])) == 1


def test_login_form_works_with_its_token(csrf_app):
    c = csrf_app.test_client()
    token = page_token(c, "/login")
    response = c.post("/login", data={
        "email": "investigator@cybercell.gov", "password": "investigator123", "csrf_token": token,
    }, follow_redirects=True)
    assert b"Welcome back" in response.data
