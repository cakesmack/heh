from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiosmtplib.errors import SMTPAuthenticationError
from fastapi import BackgroundTasks, HTTPException, Request

from app.api.auth import ForgotPasswordRequest, forgot_password, register
from app.api import auth, events
from app.models.user import User
from app.models.report import Report
from app.schemas.user import UserCreate
from app.schemas.event import EventCreate
from app.core.config import settings
from app.services import resend_email
from app.services.campaign_service import send_single_campaign_email
from app.services.email_service import EmailType, SmartEmailService


RECIPIENT = "user@example.com"


def run_mocked(coroutine):
    # These unit tests stub every I/O boundary, so the coroutine completes immediately.
    with pytest.raises(StopIteration) as completed:
        coroutine.send(None)
    return completed.value.value


@pytest.fixture
def transactional_service(monkeypatch, mock_all_email_dispatches):
    values = {
        "TRANSACTIONAL_SMTP_HOST": "email-smtp.eu-north-1.amazonaws.com",
        "TRANSACTIONAL_SMTP_PORT": 587,
        "TRANSACTIONAL_SMTP_USER": "transactional-test-user",
        "TRANSACTIONAL_SMTP_PASS": "transactional-test-password",
        "TRANSACTIONAL_SMTP_STARTTLS": True,
        "TRANSACTIONAL_FROM_ADDRESS": "transactional@example.com",
        "TRANSACTIONAL_REPLY_TO_ADDRESS": "contact@highlandeventshub.co.uk",
        "TRANSACTIONAL_SES_CONFIGURATION_SET": "test-transactional",
        "HOSTINGER_SMTP_USER": "hostinger-test-user",
        "HOSTINGER_SMTP_PASS": "hostinger-test-password",
        "CAMPAIGN_SMTP_HOST": "campaign.example.com",
        "CAMPAIGN_SMTP_USER": "campaign-test-user",
        "CAMPAIGN_SMTP_PASS": "campaign-test-password",
        "CAMPAIGN_FROM_ADDRESS": "campaign@example.com",
        "FRONTEND_URL": "https://highlandeventshub.co.uk/",
    }
    for name, value in values.items():
        monkeypatch.setattr(settings, name, value)
    service = SmartEmailService()
    monkeypatch.setattr(resend_email, "smart_email_service", service)
    return service, mock_all_email_dispatches["smtp_sdk"]


def test_password_reset_uses_dedicated_ses_settings(transactional_service, caplog):
    _, smtp_send = transactional_service
    caplog.set_level("INFO", logger="app.services.email_service")
    assert run_mocked(resend_email.resend_email_service.send_password_reset(
        RECIPIENT, "test-token"
    )) is True

    smtp_send.assert_awaited_once()
    message, = smtp_send.call_args.args
    assert smtp_send.call_args.kwargs == {
        "hostname": "email-smtp.eu-north-1.amazonaws.com",
        "port": 587,
        "username": "transactional-test-user",
        "password": "transactional-test-password",
        "start_tls": True,
        "use_tls": False,
    }
    assert message["From"] == "transactional@example.com"
    assert message["To"] == RECIPIENT
    assert message["Reply-To"] == "contact@highlandeventshub.co.uk"
    assert message["X-SES-CONFIGURATION-SET"] == "test-transactional"
    assert "https://www.highlandeventshub.co.uk/reset-password?token=test-token" in message.get_content()
    assert "mock-message-id" in caplog.text


def test_missing_ses_settings_fail_for_password_reset(transactional_service, monkeypatch, caplog):
    _, smtp_send = transactional_service
    monkeypatch.setattr(settings, "TRANSACTIONAL_SMTP_PASS", None)
    assert run_mocked(resend_email.resend_email_service.send_password_reset(
        RECIPIENT, "test-token"
    )) is False
    smtp_send.assert_not_awaited()
    assert "missing transactional SES settings (TRANSACTIONAL_SMTP_PASS)" in caplog.text


def test_failed_delivery_preserves_generic_reset_response(transactional_service, caplog):
    _, smtp_send = transactional_service
    smtp_send.side_effect = SMTPAuthenticationError(535, "sensitive server response")
    known_session = Mock()
    known_session.exec.return_value.first.return_value = SimpleNamespace(email=RECIPIENT)
    known_session.exec.return_value.all.return_value = []
    unknown_session = Mock()
    unknown_session.exec.return_value.first.return_value = None
    request = Request({"type": "http", "method": "POST", "path": "/api/auth/forgot-password"})
    payload = ForgotPasswordRequest(email=RECIPIENT)

    # Exercise the handler directly with a fake database and real email routing.
    handler = forgot_password.__wrapped__
    known_response = run_mocked(handler(request, payload, known_session))
    unknown_response = run_mocked(handler(request, payload, unknown_session))

    assert known_response.message == unknown_response.message
    assert known_response.message == "If an account with that email exists, we've sent a password reset link."
    known_session.commit.assert_called_once()
    unknown_session.commit.assert_not_called()
    smtp_send.assert_awaited_once()
    assert "SMTPAuthenticationError, SMTP code 535" in caplog.text
    assert "sensitive server response" not in caplog.text
    assert "email delivery failed" in caplog.text


@pytest.mark.parametrize("email_type", [EmailType.WELCOME, EmailType.MODERATION, EmailType.INVITE, EmailType.TICKETING])
def test_non_security_email_prefers_ses(transactional_service, monkeypatch, email_type):
    service, smtp_send = transactional_service
    monkeypatch.setattr(settings, "TRANSACTIONAL_SES_CONFIGURATION_SET", None)
    assert run_mocked(service.send_smart_email(email_type, RECIPIENT, "Test", "<p>Test</p>"))
    assert smtp_send.call_args.kwargs["username"] == "transactional-test-user"
    assert "X-SES-CONFIGURATION-SET" not in smtp_send.call_args.args[0]


def test_non_security_falls_back_to_hostinger_if_ses_unconfigured(transactional_service, monkeypatch):
    service, smtp_send = transactional_service
    monkeypatch.setattr(settings, "TRANSACTIONAL_SMTP_USER", "")
    assert run_mocked(service.send_smart_email(EmailType.WELCOME, RECIPIENT, "Test", "<p>Test</p>"))
    assert smtp_send.call_args.kwargs["username"] == "hostinger-test-user"
    assert smtp_send.call_args.kwargs["use_tls"] is True
    assert "X-SES-CONFIGURATION-SET" not in smtp_send.call_args.args[0]


def test_configured_ses_failure_does_not_retry_via_hostinger(transactional_service):
    service, smtp_send = transactional_service
    smtp_send.side_effect = TimeoutError()
    assert run_mocked(service.send_smart_email(EmailType.WELCOME, RECIPIENT, "Test", "<p>Test</p>")) is False
    smtp_send.assert_awaited_once()


def test_campaign_email_retains_its_separate_smtp_settings(transactional_service):
    _, smtp_send = transactional_service
    assert run_mocked(send_single_campaign_email(RECIPIENT, "Campaign", "<p>Test</p>"))
    message, = smtp_send.call_args.args
    assert message["From"] == "campaign@example.com"
    assert "X-SES-CONFIGURATION-SET" not in message
    assert "Reply-To" not in message
    assert smtp_send.call_args.kwargs == {
        "hostname": "campaign.example.com",
        "port": settings.CAMPAIGN_SMTP_PORT,
        "username": "campaign-test-user",
        "password": "campaign-test-password",
        "start_tls": True,
    }


@pytest.mark.parametrize("failure", [False, True])
def test_signup_sends_welcome_and_one_admin_alert(transactional_service, monkeypatch, failure, caplog):
    _, smtp_send = transactional_service
    monkeypatch.setattr(settings, "ADMIN_EMAIL", "admin@example.com")
    if failure:
        smtp_send.side_effect = [({}, "Ok welcome"), TimeoutError()]
    monkeypatch.setattr(auth, "hash_password", lambda password: "test-hash")
    session = Mock()
    session.exec.return_value.first.return_value = None
    tasks = BackgroundTasks()
    request = Request({"type": "http", "method": "POST", "path": "/api/auth/register"})
    response = run_mocked(register.__wrapped__(
        request, UserCreate(email=RECIPIENT, password="GoodPassword123!"), tasks, session
    ))
    assert response.user.email == RECIPIENT
    run_mocked(tasks())
    welcome, alert = smtp_send.await_args_list
    assert welcome.args[0]["To"] == RECIPIENT
    assert "Welcome to Highland Events Hub" in welcome.args[0].get_content()
    message = alert.args[0]
    assert message["To"] == "admin@example.com"
    assert message["Subject"] == "New Highland Events Hub user signup"
    assert response.user.id.hex in message.get_content()
    assert RECIPIENT not in message.get_content()
    assert alert.kwargs == welcome.kwargs
    if failure:
        assert "Admin notification delivery failed" in caplog.text
        session.rollback.assert_not_called()

    session.exec.return_value.first.return_value = session.add.call_args_list[0].args[0]
    retry_tasks = BackgroundTasks()
    with pytest.raises(HTTPException) as rejected:
        run_mocked(register.__wrapped__(
            request, UserCreate(email=RECIPIENT, password="GoodPassword123!"), retry_tasks, session
        ))
    assert rejected.value.status_code == 400
    assert not retry_tasks.tasks
    monkeypatch.setattr(auth, "verify_password", lambda *args: True)
    auth.login.__wrapped__(request, auth.UserLogin(email=RECIPIENT, password="test"), session)
    assert smtp_send.await_count == 2


def test_google_signup_only_notifies_on_first_login(transactional_service, monkeypatch):
    _, smtp_send = transactional_service
    monkeypatch.setattr(settings, "ADMIN_EMAIL", None)
    client = AsyncMock()
    client.__aenter__.return_value.get.return_value = Mock(
        status_code=200, json=lambda: {"email": RECIPIENT}
    )
    monkeypatch.setattr(auth.httpx, "AsyncClient", lambda: client)
    session = Mock()
    session.exec.return_value.first.return_value = None
    for _ in range(2):
        tasks = BackgroundTasks()
        run_mocked(auth.google_login.__wrapped__(
            Request({"type": "http"}), auth.GoogleTokenRequest(token="test"), tasks, session
        ))
        run_mocked(tasks())
        session.exec.return_value.first.return_value = session.add.call_args_list[0].args[0]
    assert [call.args[0]["To"] for call in smtp_send.await_args_list] == [
        RECIPIENT, "contact@highlandeventshub.co.uk"
    ]


@pytest.mark.parametrize("background", [True, False])
@pytest.mark.parametrize("moderation", ["published", "profanity", "duplicate", "service_error"])
def test_event_submission_sends_one_admin_alert_and_keeps_confirmation_and_queue(
    transactional_service, monkeypatch, moderation, background, caplog
):
    from app.services import duplicate_detection

    _, smtp_send = transactional_service
    monkeypatch.setattr(settings, "ADMIN_EMAIL", "contact@highlandeventshub.co.uk")
    monkeypatch.setattr(events, "validate_event_categories", lambda *args: (None, None))
    monkeypatch.setattr(events, "apply_geographic_tagging", lambda *args: None)
    monkeypatch.setattr(events, "build_event_response", lambda event, *args, **kwargs: event)
    monkeypatch.setattr(duplicate_detection, "check_duplicate_risk", lambda *args: (90 if moderation == "duplicate" else 0, {}))
    monkeypatch.setattr(events, "check_content_with_reason", lambda *args: {
        "flagged": moderation == "profanity", "reason": "Test moderation", "detected_word": "test"
    })
    pending_notice = Mock()
    if moderation == "service_error":
        monkeypatch.setattr(resend_email.resend_email_service, "send_new_event_notification",
                            AsyncMock(side_effect=RuntimeError("private details")))
    monkeypatch.setattr(events.notification_service, "notify_event_submission", pending_notice)
    session = Mock()
    session.exec.return_value.first.return_value = None
    tasks = BackgroundTasks() if background else None
    user = User(email=RECIPIENT, username="submitter")
    payload = EventCreate(
        title="Test local event", description="An event", location_name="Inverness",
        category_id="12345678123456781234567812345678",
        date_start="2026-12-01T12:00:00", date_end="2026-12-01T14:00:00",
    )
    event = run_mocked(events.create_event.__wrapped__(
        Request({"type": "http", "method": "POST", "path": "/api/events"}),
        payload, user, session, tasks,
    ))
    if tasks is not None:
        run_mocked(tasks())
    session.commit.assert_called()
    session.rollback.assert_not_called()
    messages = [call.args[0] for call in smtp_send.await_args_list]
    if moderation == "service_error":
        assert event.status == "published"
        assert "Admin notification failed" in caplog.text
        assert "private details" not in caplog.text
        assert len(messages) == 1 and messages[0]["To"] == RECIPIENT
        return
    alert = messages[-1]
    assert alert["To"] == "contact@highlandeventshub.co.uk"
    assert alert["From"] == "transactional@example.com"
    assert alert["Reply-To"] == settings.TRANSACTIONAL_REPLY_TO_ADDRESS
    assert alert["X-SES-CONFIGURATION-SET"] == "test-transactional"
    assert event.title in alert["Subject"]
    assert event.id in alert.get_content()
    if moderation == "published":
        assert event.status == "published"
        assert len(messages) == 2
        assert messages[0]["To"] == RECIPIENT
        assert messages[0]["Subject"] == "Your event is live!"
        assert event.title in messages[0].get_content()
        assert "New Event Published" in alert["Subject"]
        assert "/admin/events" in alert.get_content()
        pending_notice.assert_not_called()
    else:
        assert event.status == "pending_review"
        pending_notice.assert_called_once_with(RECIPIENT, event.title)
        smtp_send.assert_awaited_once()
        assert "pending_review" in alert.get_content()
        assert event.moderation_reason in alert.get_content()
        assert "/admin/moderation" in alert.get_content()
        reports = [call.args[0] for call in session.add.call_args_list if isinstance(call.args[0], Report)]
        assert len(reports) == 1
        assert reports[0].target_id == event.id
        assert reports[0].status == "pending"


def test_transactional_sender_and_optional_reply_to(transactional_service, monkeypatch):
    from app.core.config import Settings

    service, smtp_send = transactional_service
    intended_sender = "Highland Events Hub <noreply@highlandeventshub.co.uk>"
    assert Settings.model_fields["TRANSACTIONAL_FROM_ADDRESS"].default == intended_sender
    monkeypatch.setattr(settings, "TRANSACTIONAL_FROM_ADDRESS", intended_sender)
    assert run_mocked(service.send_smart_email(EmailType.WELCOME, RECIPIENT, "Welcome", "<p>Hello</p>"))
    message = smtp_send.call_args.args[0]
    assert message["From"] == intended_sender
    assert message["Reply-To"] == "contact@highlandeventshub.co.uk"
    assert message["To"] == RECIPIENT
    assert "Cc" not in message and "Bcc" not in message
    assert "sender" not in smtp_send.call_args.kwargs
    assert "recipients" not in smtp_send.call_args.kwargs
    monkeypatch.setattr(settings, "TRANSACTIONAL_REPLY_TO_ADDRESS", None)
    assert run_mocked(service.send_smart_email(EmailType.WELCOME, RECIPIENT, "Welcome", "<p>Hello</p>"))
    assert "Reply-To" not in smtp_send.call_args.args[0]
