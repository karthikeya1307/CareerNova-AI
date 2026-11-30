"""Diagnostics and Brevo delivery tests for POST /auth/forgot-password."""

from __future__ import annotations

import io
import json
import logging
import urllib.error

import pytest
from sqlalchemy import select

from backend.models import EmailDelivery, PasswordResetToken, User
from backend.services import email_service, mailer


@pytest.fixture
def brevo_env(monkeypatch):
    """Route auth.send_password_reset_email through the real email_service + mailer in Brevo mode."""
    monkeypatch.setattr(
        "backend.routes.auth.send_password_reset_email",
        email_service.send_password_reset_email,
    )
    monkeypatch.setenv("EMAIL_MODE", "brevo")
    monkeypatch.setenv("BREVO_API_KEY", "xkeysib-test-secret-never-log")
    monkeypatch.setenv("MAIL_FROM", "noreply@careernova.example")
    monkeypatch.setenv("FRONTEND_URL", "https://careernova-ai-frontend.vercel.app")


def _fake_brevo_success(captured_requests: list[dict]):
    class _Resp:
        status = 201

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _urlopen(req, timeout=None, context=None):
        captured_requests.append(
            {
                "url": req.full_url,
                "headers": dict(req.header_items()),
                "body": json.loads(req.data.decode("utf-8")),
            }
        )
        return _Resp()

    return _urlopen


def _fake_brevo_http_error(code: int):
    def _urlopen(req, timeout=None, context=None):
        raise urllib.error.HTTPError(
            req.full_url, code, "Brevo Error", hdrs=None, fp=io.BytesIO(b'{"message":"rejected"}')
        )

    return _urlopen


def test_forgot_password_unknown_and_inactive_accounts_log_safely(
    client, create_user, db_session, caplog
):
    inactive = create_user(email="inactive-reset@example.com")
    user_row = db_session.get(User, inactive["user_id"])
    user_row.is_active = False
    db_session.commit()

    with caplog.at_level(logging.INFO, logger="backend.routes.auth"):
        r_unknown = client.post("/auth/forgot-password", json={"email": "nobody@example.com"})
        r_inactive = client.post("/auth/forgot-password", json={"email": "inactive-reset@example.com"})

    assert r_unknown.status_code == 200
    assert r_inactive.status_code == 200
    assert r_unknown.json() == r_inactive.json()

    messages = [rec.message for rec in caplog.records]
    assert any("reason=unknown_account" in m for m in messages)
    assert any("reason=inactive_account" in m for m in messages)
    assert not any("nobody@example.com" in m or "inactive-reset@example.com" in m for m in messages)


def test_forgot_password_brevo_success_records_user_id_and_masks_logs(
    client, create_user, db_session, brevo_env, monkeypatch, caplog
):
    user = create_user(email="student-reset@example.com")
    captured: list[dict] = []
    monkeypatch.setattr(mailer.urllib.request, "urlopen", _fake_brevo_success(captured))

    with caplog.at_level(logging.INFO, logger="backend.routes.auth"):
        res = client.post("/auth/forgot-password", json={"email": user["email"]})

    assert res.status_code == 200
    assert len(captured) == 1
    payload = captured[0]["body"]
    assert payload["sender"]["email"] == "noreply@careernova.example"
    assert payload["to"] == [{"email": "student-reset@example.com"}]
    assert "https://careernova-ai-frontend.vercel.app/reset-password?token=" in payload["textContent"]

    delivery = db_session.scalar(
        select(EmailDelivery).where(
            EmailDelivery.kind == "password_reset",
            EmailDelivery.user_id == user["user_id"],
        )
    )
    assert delivery is not None
    assert delivery.status == "sent"

    logs = "\n".join(rec.message for rec in caplog.records)
    assert "token_created" in logs
    assert "delivery_succeeded" in logs
    assert f"user_id={user['user_id']}" in logs
    assert "xkeysib-test-secret-never-log" not in logs
    assert "reset-password?token=" not in logs
    assert "student-reset@example.com" not in logs


def test_forgot_password_cooldown_skips_second_send_and_logs(
    client, create_user, brevo_env, monkeypatch, caplog
):
    user = create_user(email="cooldown-reset@example.com")
    captured: list[dict] = []
    monkeypatch.setattr(mailer.urllib.request, "urlopen", _fake_brevo_success(captured))

    with caplog.at_level(logging.INFO, logger="backend.routes.auth"):
        first = client.post("/auth/forgot-password", json={"email": user["email"]})
        second = client.post("/auth/forgot-password", json={"email": user["email"]})

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(captured) == 1
    assert any("reason=cooldown_active" in rec.message for rec in caplog.records)


def test_forgot_password_brevo_failure_invalidates_token_and_returns_generic_200(
    client, create_user, db_session, brevo_env, monkeypatch, caplog
):
    user = create_user(email="admin-recovery@example.com")
    row = db_session.get(User, user["user_id"])
    row.role = "super_admin"
    db_session.commit()

    monkeypatch.setattr(mailer.urllib.request, "urlopen", _fake_brevo_http_error(400))

    with caplog.at_level(logging.INFO, logger="backend.routes.auth"):
        res = client.post("/auth/forgot-password", json={"email": user["email"]})

    assert res.status_code == 200
    assert "If an account exists" in res.json()["message"]

    token_row = db_session.scalar(
        select(PasswordResetToken).where(PasswordResetToken.user_id == user["user_id"])
    )
    assert token_row is not None
    assert token_row.used_at is not None

    delivery = db_session.scalar(
        select(EmailDelivery).where(
            EmailDelivery.kind == "password_reset",
            EmailDelivery.user_id == user["user_id"],
        )
    )
    assert delivery is not None
    assert delivery.status == "failed"
    assert delivery.error_code == "provider_rejected"

    logs = "\n".join(rec.message for rec in caplog.records)
    assert "delivery_failed" in logs
    assert f"user_id={user['user_id']}" in logs
    assert "xkeysib-test-secret-never-log" not in logs
