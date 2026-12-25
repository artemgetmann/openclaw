import json
import os
import re
import socket
import sqlite3
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
import httpx
import pytest

from app.main import (
    OPENAI_AUDIO_TRANSCRIPTION_TIMEOUT_SECONDS,
    OPENAI_IMAGE_TIMEOUT_SECONDS,
    TELEGRAM_MANAGED_SETUP_TTL_MINUTES,
    TelegramManagedStartResponse,
    app,
    get_settings,
    telegram_managed_setup_sessions,
)


@pytest.fixture(autouse=True)
def isolated_backend_db(monkeypatch, tmp_path):
    """Give each test its own SQLite file so trial state cannot leak."""

    monkeypatch.setenv("JARVIS_BACKEND_DB_PATH", str(tmp_path / "jarvis-test.sqlite3"))
    telegram_managed_setup_sessions.clear()
    reset_settings()
    yield
    telegram_managed_setup_sessions.clear()
    reset_settings()


def reset_settings() -> None:
    """Clear cached env-derived settings between tests."""

    get_settings.cache_clear()


def install_mock_async_client(monkeypatch, handler) -> list[dict[str, object]]:
    """Route provider HTTP through httpx MockTransport so tests never hit the network."""

    real_async_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    calls: list[dict[str, object]] = []

    def make_client(*args, **kwargs):
        # Record constructor args before injecting MockTransport so tests can
        # assert production timeout choices without depending on real network IO.
        calls.append({"args": args, "kwargs": dict(kwargs)})
        return real_async_client(*args, transport=transport, **kwargs)

    monkeypatch.setattr("app.main.httpx.AsyncClient", make_client)
    return calls


def backend_token_headers(token: str = "server-token") -> dict[str, str]:
    """Build the backend bearer header used by managed-utility contract tests."""

    return {"Authorization": f"Bearer {token}"}


def install_mock_dns(monkeypatch, addresses: list[str]) -> None:
    """Keep managed scrape SSRF tests deterministic and off real DNS."""

    def getaddrinfo(host, port, *args, **kwargs):
        return [
            (
                socket.AF_INET6 if ":" in address else socket.AF_INET,
                socket.SOCK_STREAM,
                0,
                "",
                (address, port or 443),
            )
            for address in addresses
        ]

    monkeypatch.setattr("app.main.socket.getaddrinfo", getaddrinfo)


def install_mock_preflight(
    monkeypatch,
    status_code: int = 204,
    location: str | None = None,
    response_by_host: dict[str, tuple[int, str | None]] | None = None,
    error_by_host: dict[str, Exception] | None = None,
):
    """Fake the backend socket preflight while recording pinned connection targets."""

    calls = []

    class Reader:
        def __init__(self, response_status_code: int, response_location: str | None):
            self.response_status_code = response_status_code
            self.response_location = response_location

        async def readuntil(self, separator):
            headers = [f"HTTP/1.1 {self.response_status_code} Test"]
            if self.response_location:
                headers.append(f"Location: {self.response_location}")
            return ("\r\n".join(headers) + "\r\n\r\n").encode()

    class Writer:
        def write(self, data):
            calls[-1]["request"] = data

        async def drain(self):
            return None

        def close(self):
            return None

        async def wait_closed(self):
            return None

    async def open_connection(**kwargs):
        calls.append(kwargs)
        if error_by_host and kwargs["host"] in error_by_host:
            raise error_by_host[kwargs["host"]]
        response_status_code, response_location = (response_by_host or {}).get(
            kwargs["host"],
            (status_code, location),
        )
        return Reader(response_status_code, response_location), Writer()

    monkeypatch.setattr("app.main.asyncio.open_connection", open_connection)
    return calls


def test_health_reports_provider_presence_without_secret_values(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-provider-placeholder")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-provider-placeholder")
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "test-places-provider-placeholder")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("BRAVE_API_KEY", "test-brave-provider-placeholder")
    reset_settings()

    response = TestClient(app).get("/healthz")

    assert response.status_code == 200
    body = response.json()
    assert body["providers"] == {
        "openai": True,
        "anthropic": False,
        "firecrawl": True,
        "google_places": True,
        "gemini": False,
        "brave": True,
        "telegram_managed_bots": False,
    }
    assert "test-openai-provider-placeholder" not in response.text
    assert "test-firecrawl-provider-placeholder" not in response.text
    assert "test-places-provider-placeholder" not in response.text
    assert "test-brave-provider-placeholder" not in response.text


def test_device_registration_returns_trial_contract_without_token_in_development(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.delenv("JARVIS_BACKEND_API_TOKEN", raising=False)
    reset_settings()

    response = TestClient(app).post(
        "/v1/device/register",
        json={"device_id": "device-1234", "app_version": "0.1.0", "platform": "macos"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["device_id"] == "device-1234"
    assert body["license"]["state"] == "trial_active"
    assert body["license"]["deviceId"] == "device-1234"


def test_device_registration_reuses_persisted_trial_dates(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_TRIAL_DAYS", "14")
    reset_settings()
    client = TestClient(app)

    first = client.post(
        "/v1/device/register",
        json={"device_id": "device-stable", "app_version": "0.1.0", "platform": "macos"},
    )
    second = client.post(
        "/v1/device/register",
        json={"device_id": "device-stable", "app_version": "0.2.0", "platform": "macos"},
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["registered_at"] == first.json()["registered_at"]
    assert second.json()["license"]["trialStartedAt"] == first.json()["license"]["trialStartedAt"]
    assert second.json()["license"]["trialEndsAt"] == first.json()["license"]["trialEndsAt"]


def test_account_login_activates_trial_and_links_device(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_TRIAL_DAYS", "14")
    reset_settings()
    client = TestClient(app)

    activated = client.post(
        "/v1/account/login",
        json={
            "email": " Founder@Example.com ",
            "deviceId": "device-account",
            "appVersion": "0.1.0",
            "platform": "macos",
        },
    )
    status = client.post(
        "/v1/license/status",
        json={
            "deviceId": "device-account",
            "accountAccessToken": activated.json()["accountAccessToken"],
        },
    )

    assert activated.status_code == 200
    activated_body = activated.json()
    assert activated_body["email"] == "founder@example.com"
    assert activated_body["accountId"].startswith("acct_")
    assert activated_body["accountAccessToken"].startswith("jat_")
    assert activated_body["license"]["state"] == "trial_active"
    assert activated_body["license"]["accountId"] == activated_body["accountId"]
    assert status.status_code == 200
    assert status.json()["accountId"] == activated_body["accountId"]
    assert status.json()["trialEndsAt"] == activated_body["license"]["trialEndsAt"]

    db_path = os.environ["JARVIS_BACKEND_DB_PATH"]
    with sqlite3.connect(db_path) as connection:
        row = connection.execute(
            "SELECT account_access_token_hash FROM accounts WHERE email = ?",
            ("founder@example.com",),
        ).fetchone()
    assert row is not None
    assert row[0] != activated_body["accountAccessToken"]
    assert len(row[0]) == 64


def test_account_login_existing_email_fails_closed_without_returning_token(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    reset_settings()
    client = TestClient(app)

    first = client.post(
        "/v1/account/login",
        json={"email": "founder@example.com", "deviceId": "device-repeat", "appVersion": "0.1.0"},
    )
    second = client.post(
        "/v1/account/login",
        json={"email": "founder@example.com", "deviceId": "device-repeat", "appVersion": "0.2.0"},
    )

    assert first.status_code == 200
    assert second.status_code == 409
    assert "accountAccessToken" not in second.text
    assert second.json()["detail"] == (
        "Account activation already exists for this email. "
        "Account recovery requires a future OTP or magic-code flow."
    )


def test_license_status_rejects_invalid_account_token(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    reset_settings()

    response = TestClient(app).post(
        "/v1/license/status",
        json={"deviceId": "device-status", "accountAccessToken": "not-a-real-account-token"},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid account access token"


def test_invalid_account_token_does_not_mutate_existing_device_link(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    reset_settings()
    client = TestClient(app)

    activated = client.post(
        "/v1/account/login",
        json={"email": "founder@example.com", "deviceId": "device-linked", "appVersion": "0.1.0"},
    )
    blocked = client.post(
        "/v1/license/status",
        json={
            "deviceId": "device-linked",
            "accountAccessToken": "not-a-real-account-token",
            "appVersion": "0.2.0",
        },
    )
    legacy_status = client.post(
        "/v1/license/status",
        json={"deviceId": "device-linked", "appVersion": "0.3.0"},
    )

    assert activated.status_code == 200
    assert blocked.status_code == 401
    assert legacy_status.status_code == 200
    assert legacy_status.json()["accountId"] == activated.json()["accountId"]
    assert legacy_status.json()["trialStartedAt"] == activated.json()["license"]["trialStartedAt"]


def test_license_status_uses_existing_trial_record(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    reset_settings()
    client = TestClient(app)

    registered = client.post(
        "/v1/device/register",
        json={"device_id": "device-status", "app_version": "0.1.0", "platform": "macos"},
    )
    status = client.post(
        "/v1/license/status",
        json={"deviceId": "device-status", "appVersion": "0.2.0"},
    )

    assert registered.status_code == 200
    assert status.status_code == 200
    assert status.json()["trialStartedAt"] == registered.json()["license"]["trialStartedAt"]
    assert status.json()["trialEndsAt"] == registered.json()["license"]["trialEndsAt"]


def test_admin_license_update_marks_device_licensed_and_expired(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    reset_settings()
    client = TestClient(app)
    headers = {"Authorization": "Bearer server-token"}

    registered = client.post(
        "/v1/device/register",
        json={"device_id": "device-admin", "app_version": "0.1.0", "platform": "macos"},
        headers=headers,
    )
    licensed = client.post(
        "/v1/admin/devices/device-admin/license",
        json={"state": "licensed"},
        headers=headers,
    )
    expired = client.post(
        "/v1/admin/devices/device-admin/license",
        json={"state": "expired"},
        headers=headers,
    )

    assert registered.status_code == 200
    assert licensed.status_code == 200
    assert licensed.json()["state"] == "licensed"
    assert expired.status_code == 200
    assert expired.json()["state"] == "expired"


def test_telegram_managed_start_missing_config_fails_closed(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.delenv("TELEGRAM_MANAGER_BOT_TOKEN", raising=False)
    monkeypatch.delenv("MANAGER_BOT_USERNAME", raising=False)
    reset_settings()

    response = TestClient(app).post(
        "/v1/telegram/managed/start",
        json={"deviceId": "device-telegram", "appVersion": "0.1.0"},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "telegram managed bots provider is not configured"


def test_telegram_managed_start_returns_approval_url_without_secret_values(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("TELEGRAM_MANAGER_BOT_TOKEN", "123456:test-manager-token")
    monkeypatch.setenv("MANAGER_BOT_USERNAME", "@JarvisManagerBot")
    reset_settings()

    client = TestClient(app)
    response = client.post(
        "/v1/telegram/managed/start",
        json={
            "deviceId": "device-telegram",
            "appVersion": "0.1.0",
            "suggestedBotName": "Jarvis Founder Bot",
            "suggestedBotUsername": "@founder_jarvis_bot",
        },
    )
    health = client.get("/healthz")

    assert response.status_code == 200
    body = response.json()
    assert body["setupId"].startswith("tgms_")
    assert body["approvalUrl"] == (
        "https://t.me/newbot/JarvisManagerBot/founder_jarvis_bot"
        "?name=Jarvis%20Founder%20Bot"
    )
    # This is the exact JSON returned by FastAPI, not a model-only assertion.
    # The macOS client decodes dates with JSONDecoder.iso8601, which rejects the
    # fractional-second form Pydantic otherwise emits for datetime.now().
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", body["expiresAt"])
    expires_at = datetime.fromisoformat(body["expiresAt"])
    ttl = expires_at - datetime.now(timezone.utc)
    assert ttl > timedelta(minutes=TELEGRAM_MANAGED_SETUP_TTL_MINUTES - 5)
    assert ttl <= timedelta(minutes=TELEGRAM_MANAGED_SETUP_TTL_MINUTES)
    assert body["suggestedBotUsername"] == "founder_jarvis_bot"
    assert body["status"] == "pending"
    assert health.json()["providers"]["telegram_managed_bots"] is True
    assert "123456:test-manager-token" not in response.text
    assert "123456:test-manager-token" not in health.text
    assert "123456:test-manager-token" not in repr(get_settings())


def test_telegram_managed_expiry_serializer_normalizes_fractional_seconds_to_stable_iso8601():
    response = TelegramManagedStartResponse(
        setupId="tgms_fractional",
        approvalUrl="https://t.me/JarvisManagerBot?start=tgms_fractional",
        suggestedBotUsername="fractional_jarvis_bot",
        expiresAt=datetime(2026, 5, 18, 12, 0, 0, 987_654, tzinfo=timezone.utc),
        status="pending",
    )

    # Regression coverage for the production failure: a fractional internal
    # timestamp must never leak back onto the app-facing JSON contract.
    assert response.model_dump(mode="json")["expiresAt"] == "2026-05-18T12:00:00Z"


def test_telegram_managed_status_returns_pending_when_no_matching_update(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("TELEGRAM_MANAGER_BOT_TOKEN", "123456:test-manager-token")
    monkeypatch.setenv("MANAGER_BOT_USERNAME", "JarvisManagerBot")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == (
            "https://api.telegram.org/bot123456:test-manager-token/getUpdates"
        )
        assert json.loads(request.content) == {
            "limit": 20,
            "timeout": 0,
            "allowed_updates": ["managed_bot"],
        }
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": [
                    {
                        "update_id": 101,
                        "managed_bot": {
                            "bot": {"id": 9001, "is_bot": True, "username": "other_bot"}
                        },
                    }
                ],
            },
        )

    install_mock_async_client(monkeypatch, handler)
    client = TestClient(app)
    started = client.post(
        "/v1/telegram/managed/start",
        json={"suggestedBotUsername": "founder_jarvis_bot"},
    )

    response = client.get(f"/v1/telegram/managed/status/{started.json()['setupId']}")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "pending"
    assert body["suggestedBotUsername"] == "founder_jarvis_bot"
    assert body["botId"] is None
    assert body["managedChildBotToken"] is None


def test_telegram_managed_pending_session_survives_memory_clear(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("TELEGRAM_MANAGER_BOT_TOKEN", "123456:test-manager-token")
    monkeypatch.setenv("MANAGER_BOT_USERNAME", "JarvisManagerBot")
    reset_settings()
    requests_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(str(request.url))
        return httpx.Response(200, json={"ok": True, "result": []})

    install_mock_async_client(monkeypatch, handler)
    client = TestClient(app)
    started = client.post(
        "/v1/telegram/managed/start",
        json={"deviceId": "device-telegram", "suggestedBotUsername": "founder_jarvis_bot"},
    )
    telegram_managed_setup_sessions.clear()

    response = client.get(f"/v1/telegram/managed/status/{started.json()['setupId']}")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "pending"
    assert body["suggestedBotUsername"] == "founder_jarvis_bot"
    assert body["managedChildBotToken"] is None
    assert requests_seen == ["https://api.telegram.org/bot123456:test-manager-token/getUpdates"]


def test_telegram_managed_status_connects_child_bot_and_returns_token(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("TELEGRAM_MANAGER_BOT_TOKEN", "123456:test-manager-token")
    monkeypatch.setenv("MANAGER_BOT_USERNAME", "JarvisManagerBot")
    reset_settings()
    requests_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(str(request.url))
        if str(request.url).endswith("/getUpdates"):
            assert json.loads(request.content) == {
                "limit": 20,
                "timeout": 0,
                "allowed_updates": ["managed_bot"],
            }
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 102,
                            "managed_bot": {
                                "bot": {
                                    "id": 777000,
                                    "is_bot": True,
                                    "username": "founder_jarvis_bot",
                                }
                            },
                        }
                    ],
                },
            )
        if str(request.url).endswith("/getManagedBotToken"):
            assert json.loads(request.content) == {"user_id": 777000}
            return httpx.Response(200, json={"ok": True, "result": "777000:test-child-token"})
        if str(request.url).endswith("/getMe"):
            assert str(request.url) == "https://api.telegram.org/bot777000:test-child-token/getMe"
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "id": 777000,
                        "is_bot": True,
                        "first_name": "Jarvis",
                        "username": "founder_jarvis_bot",
                    },
                },
            )
        if str(request.url).endswith("/setManagedBotAccessSettings"):
            assert json.loads(request.content) == {
                "user_id": 777000,
                "is_access_restricted": True,
            }
            return httpx.Response(200, json={"ok": True, "result": True})
        raise AssertionError(f"unexpected Telegram request: {request.url}")

    install_mock_async_client(monkeypatch, handler)
    client = TestClient(app)
    started = client.post(
        "/v1/telegram/managed/start",
        json={"suggestedBotUsername": "founder_jarvis_bot"},
    )

    response = client.get(f"/v1/telegram/managed/status/{started.json()['setupId']}")
    second_status = client.get(f"/v1/telegram/managed/status/{started.json()['setupId']}")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "connected"
    assert body["botId"] == 777000
    assert body["botUsername"] == "founder_jarvis_bot"
    assert body["managedChildBotToken"] == "777000:test-child-token"
    assert second_status.status_code == 200
    assert second_status.json()["managedChildBotToken"] == "777000:test-child-token"
    assert len([url for url in requests_seen if url.endswith("/getUpdates")]) == 1


def test_telegram_managed_status_routes_later_update_after_wrong_order_check(monkeypatch):
    """A different setup must not consume a bot created after an early status check."""

    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("TELEGRAM_MANAGER_BOT_TOKEN", "123456:test-manager-token")
    monkeypatch.setenv("MANAGER_BOT_USERNAME", "JarvisManagerBot")
    reset_settings()
    get_updates_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_updates_calls
        if str(request.url).endswith("/getUpdates"):
            get_updates_calls += 1
            payload = json.loads(request.content)
            if get_updates_calls == 1:
                # The user checked setup A before approving its bot in Telegram.
                assert "offset" not in payload
                return httpx.Response(200, json={"ok": True, "result": []})
            if get_updates_calls == 2:
                # Setup B polls the manager's shared queue after A's bot exists.
                assert "offset" not in payload
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 103,
                                "managed_bot": {
                                    "bot": {
                                        "id": 777000,
                                        "is_bot": True,
                                        "username": "first_jarvis_bot",
                                    }
                                },
                            }
                        ],
                    },
                )
            # B's next offset confirmed A's event globally, so Telegram no
            # longer returns it when A checks again.
            if payload.get("offset") == 104:
                return httpx.Response(200, json={"ok": True, "result": []})
            return httpx.Response(200, json={"ok": True, "result": []})
        if str(request.url).endswith("/getManagedBotToken"):
            assert json.loads(request.content) == {"user_id": 777000}
            return httpx.Response(200, json={"ok": True, "result": "777000:test-child-token"})
        if str(request.url).endswith("/getMe"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "id": 777000,
                        "is_bot": True,
                        "username": "first_jarvis_bot",
                    },
                },
            )
        if str(request.url).endswith("/setManagedBotAccessSettings"):
            return httpx.Response(200, json={"ok": True, "result": True})
        raise AssertionError(f"unexpected Telegram request: {request.url}")

    install_mock_async_client(monkeypatch, handler)
    client = TestClient(app)
    first = client.post(
        "/v1/telegram/managed/start",
        json={"suggestedBotUsername": "first_jarvis_bot"},
    ).json()
    second = client.post(
        "/v1/telegram/managed/start",
        json={"suggestedBotUsername": "second_jarvis_bot"},
    ).json()

    early = client.get(f"/v1/telegram/managed/status/{first['setupId']}")
    other = client.get(f"/v1/telegram/managed/status/{second['setupId']}")
    client.get(f"/v1/telegram/managed/status/{second['setupId']}")
    recovered = client.get(f"/v1/telegram/managed/status/{first['setupId']}")

    assert early.json()["status"] == "pending"
    assert other.json()["status"] == "pending"
    assert recovered.json()["status"] == "connected"
    assert recovered.json()["botUsername"] == "first_jarvis_bot"
    assert recovered.json()["managedChildBotToken"] == "777000:test-child-token"


def test_telegram_managed_status_retries_later_batch_update_after_partial_failure(monkeypatch):
    """A failed later bot must remain after an earlier batch event is durable."""

    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("TELEGRAM_MANAGER_BOT_TOKEN", "123456:test-manager-token")
    monkeypatch.setenv("MANAGER_BOT_USERNAME", "JarvisManagerBot")
    reset_settings()
    second_token_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal second_token_attempts
        if str(request.url).endswith("/getUpdates"):
            payload = json.loads(request.content)
            if "offset" not in payload:
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 201,
                                "managed_bot": {
                                    "bot": {"id": 7001, "username": "first_batch_bot"}
                                },
                            },
                            {
                                "update_id": 202,
                                "managed_bot": {
                                    "bot": {"id": 7002, "username": "second_batch_bot"}
                                },
                            },
                        ],
                    },
                )
            assert payload["offset"] == 202
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 202,
                            "managed_bot": {
                                "bot": {"id": 7002, "username": "second_batch_bot"}
                            },
                        }
                    ],
                },
            )
        if str(request.url).endswith("/getManagedBotToken"):
            bot_id = json.loads(request.content)["user_id"]
            if bot_id == 7002:
                second_token_attempts += 1
                if second_token_attempts == 1:
                    return httpx.Response(502, json={"ok": False, "description": "temporary"})
            return httpx.Response(200, json={"ok": True, "result": f"{bot_id}:test-token"})
        if str(request.url).endswith("/getMe"):
            bot_id = 7001 if "bot7001:" in str(request.url) else 7002
            username = "first_batch_bot" if bot_id == 7001 else "second_batch_bot"
            return httpx.Response(
                200,
                json={"ok": True, "result": {"id": bot_id, "username": username}},
            )
        if str(request.url).endswith("/setManagedBotAccessSettings"):
            return httpx.Response(200, json={"ok": True, "result": True})
        raise AssertionError(f"unexpected Telegram request: {request.url}")

    install_mock_async_client(monkeypatch, handler)
    client = TestClient(app)
    first = client.post(
        "/v1/telegram/managed/start", json={"suggestedBotUsername": "first_batch_bot"}
    ).json()
    second = client.post(
        "/v1/telegram/managed/start", json={"suggestedBotUsername": "second_batch_bot"}
    ).json()
    poller = client.post(
        "/v1/telegram/managed/start", json={"suggestedBotUsername": "poller_batch_bot"}
    ).json()

    failed = client.get(f"/v1/telegram/managed/status/{poller['setupId']}")
    retried = client.get(f"/v1/telegram/managed/status/{poller['setupId']}")
    first_status = client.get(f"/v1/telegram/managed/status/{first['setupId']}")
    second_status = client.get(f"/v1/telegram/managed/status/{second['setupId']}")

    assert failed.status_code == 502
    assert retried.status_code == 200
    assert first_status.json()["status"] == "connected"
    assert second_status.json()["status"] == "connected"
    assert second_token_attempts == 2


def test_telegram_managed_status_advances_past_full_page_of_old_update_types(monkeypatch):
    """Old queued messages must not hide a later managed-bot event forever."""

    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("TELEGRAM_MANAGER_BOT_TOKEN", "123456:test-manager-token")
    monkeypatch.setenv("MANAGER_BOT_USERNAME", "JarvisManagerBot")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/getUpdates"):
            payload = json.loads(request.content)
            if "offset" not in payload:
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {"update_id": update_id, "message": {"text": "old"}}
                            for update_id in range(1, 21)
                        ],
                    },
                )
            assert payload["offset"] == 21
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 21,
                            "managed_bot": {
                                "bot": {"id": 7021, "username": "after_old_updates_bot"}
                            },
                        }
                    ],
                },
            )
        if str(request.url).endswith("/getManagedBotToken"):
            return httpx.Response(200, json={"ok": True, "result": "7021:test-token"})
        if str(request.url).endswith("/getMe"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {"id": 7021, "username": "after_old_updates_bot"},
                },
            )
        if str(request.url).endswith("/setManagedBotAccessSettings"):
            return httpx.Response(200, json={"ok": True, "result": True})
        raise AssertionError(f"unexpected Telegram request: {request.url}")

    install_mock_async_client(monkeypatch, handler)
    client = TestClient(app)
    started = client.post(
        "/v1/telegram/managed/start",
        json={"suggestedBotUsername": "after_old_updates_bot"},
    ).json()

    first = client.get(f"/v1/telegram/managed/status/{started['setupId']}")
    second = client.get(f"/v1/telegram/managed/status/{started['setupId']}")

    assert first.json()["status"] == "pending"
    assert second.json()["status"] == "connected"
    assert second.json()["botUsername"] == "after_old_updates_bot"


def test_telegram_managed_connected_session_survives_memory_clear(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("TELEGRAM_MANAGER_BOT_TOKEN", "123456:test-manager-token")
    monkeypatch.setenv("MANAGER_BOT_USERNAME", "JarvisManagerBot")
    reset_settings()
    requests_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(str(request.url))
        if str(request.url).endswith("/getUpdates"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 102,
                            "managed_bot": {
                                "bot": {
                                    "id": 777000,
                                    "is_bot": True,
                                    "username": "founder_jarvis_bot",
                                }
                            },
                        }
                    ],
                },
            )
        if str(request.url).endswith("/getManagedBotToken"):
            return httpx.Response(200, json={"ok": True, "result": "777000:test-child-token"})
        if str(request.url).endswith("/getMe"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {"id": 777000, "is_bot": True, "username": "founder_jarvis_bot"},
                },
            )
        if str(request.url).endswith("/setManagedBotAccessSettings"):
            return httpx.Response(200, json={"ok": True, "result": True})
        raise AssertionError(f"unexpected Telegram request: {request.url}")

    install_mock_async_client(monkeypatch, handler)
    client = TestClient(app)
    started = client.post(
        "/v1/telegram/managed/start",
        json={"suggestedBotUsername": "founder_jarvis_bot"},
    )
    setup_id = started.json()["setupId"]

    connected = client.get(f"/v1/telegram/managed/status/{setup_id}")
    telegram_managed_setup_sessions.clear()
    recovered = client.get(f"/v1/telegram/managed/status/{setup_id}")

    assert connected.status_code == 200
    assert recovered.status_code == 200
    body = recovered.json()
    assert body["status"] == "connected"
    assert body["botId"] == 777000
    assert body["botUsername"] == "founder_jarvis_bot"
    assert body["managedChildBotToken"] == "777000:test-child-token"
    assert len([url for url in requests_seen if url.endswith("/getUpdates")]) == 1


def test_telegram_managed_expired_session_returns_gone_without_deleting_session(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("TELEGRAM_MANAGER_BOT_TOKEN", "123456:test-manager-token")
    monkeypatch.setenv("MANAGER_BOT_USERNAME", "JarvisManagerBot")
    reset_settings()
    client = TestClient(app)
    started = client.post(
        "/v1/telegram/managed/start",
        json={"suggestedBotUsername": "founder_jarvis_bot"},
    )
    setup_id = started.json()["setupId"]
    expired_at = "2020-01-01T00:00:00+00:00"
    with sqlite3.connect(os.environ["JARVIS_BACKEND_DB_PATH"]) as connection:
        connection.execute(
            """
            UPDATE telegram_managed_setup_sessions
            SET expires_at = ?,
                status = ?,
                bot_id = ?,
                bot_username = ?,
                managed_child_bot_token = ?
            WHERE setup_id = ?
            """,
            (
                expired_at,
                "connected",
                777000,
                "founder_jarvis_bot",
                "777000:test-child-token",
                setup_id,
            ),
        )
    telegram_managed_setup_sessions.clear()

    response = client.get(f"/v1/telegram/managed/status/{setup_id}")

    assert response.status_code == 410
    assert response.json()["detail"] == "Telegram setup expired"
    with sqlite3.connect(os.environ["JARVIS_BACKEND_DB_PATH"]) as connection:
        row = connection.execute(
            """
            SELECT setup_id, suggested_bot_username, managed_child_bot_token
            FROM telegram_managed_setup_sessions
            WHERE setup_id = ?
            """,
            (setup_id,),
        ).fetchone()
    assert row == (setup_id, "founder_jarvis_bot", None)
    assert telegram_managed_setup_sessions[setup_id].managed_child_bot_token is None


def test_telegram_managed_recently_expired_session_survives_next_start_prune(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("TELEGRAM_MANAGER_BOT_TOKEN", "123456:test-manager-token")
    monkeypatch.setenv("MANAGER_BOT_USERNAME", "JarvisManagerBot")
    reset_settings()
    client = TestClient(app)
    started = client.post(
        "/v1/telegram/managed/start",
        json={"suggestedBotUsername": "founder_jarvis_bot"},
    )
    setup_id = started.json()["setupId"]
    recently_expired_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    with sqlite3.connect(os.environ["JARVIS_BACKEND_DB_PATH"]) as connection:
        connection.execute(
            """
            UPDATE telegram_managed_setup_sessions
            SET expires_at = ?,
                status = ?,
                bot_id = ?,
                bot_username = ?,
                managed_child_bot_token = ?
            WHERE setup_id = ?
            """,
            (
                recently_expired_at.isoformat(),
                "connected",
                777000,
                "founder_jarvis_bot",
                "777000:test-child-token",
                setup_id,
            ),
        )
    telegram_managed_setup_sessions.clear()

    next_setup = client.post(
        "/v1/telegram/managed/start",
        json={"suggestedBotUsername": "second_founder_jarvis_bot"},
    )

    assert next_setup.status_code == 200
    with sqlite3.connect(os.environ["JARVIS_BACKEND_DB_PATH"]) as connection:
        row = connection.execute(
            """
            SELECT setup_id, suggested_bot_username, managed_child_bot_token
            FROM telegram_managed_setup_sessions
            WHERE setup_id = ?
            """,
            (setup_id,),
        ).fetchone()
    assert row == (setup_id, "founder_jarvis_bot", None)


def test_telegram_managed_status_sanitizes_telegram_api_error(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("TELEGRAM_MANAGER_BOT_TOKEN", "123456:test-manager-token")
    monkeypatch.setenv("MANAGER_BOT_USERNAME", "JarvisManagerBot")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={
                "ok": False,
                "error_code": 401,
                "description": "Unauthorized 123456:test-manager-token",
            },
        )

    install_mock_async_client(monkeypatch, handler)
    client = TestClient(app)
    started = client.post(
        "/v1/telegram/managed/start",
        json={"suggestedBotUsername": "founder_jarvis_bot"},
    )

    response = client.get(f"/v1/telegram/managed/status/{started.json()['setupId']}")

    assert response.status_code == 502
    assert response.json()["detail"]["provider"] == "telegram"
    assert response.json()["detail"]["method"] == "getUpdates"
    assert response.json()["detail"]["payload"]["description"] == "Unauthorized [redacted]"
    assert "123456:test-manager-token" not in response.text


def test_development_uses_local_sqlite_without_neon(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.delenv("NEON_DATABASE_URL", raising=False)
    local_db = tmp_path / "explicit-local.sqlite3"
    monkeypatch.setenv("JARVIS_BACKEND_DB_PATH", str(local_db))
    reset_settings()

    response = TestClient(app).post(
        "/v1/device/register",
        json={"device_id": "device-local", "app_version": "0.1.0", "platform": "macos"},
    )

    assert response.status_code == 200
    assert response.json()["license"]["state"] == "trial_active"
    assert local_db.exists()


def test_production_without_neon_keeps_healthz_up_but_fails_persistence(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "production")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.delenv("NEON_DATABASE_URL", raising=False)
    reset_settings()
    client = TestClient(app)
    headers = {"Authorization": "Bearer server-token"}

    health = client.get("/healthz")
    register = client.post(
        "/v1/device/register",
        json={"device_id": "device-prod", "app_version": "0.1.0", "platform": "macos"},
        headers=headers,
    )
    license_status = client.post(
        "/v1/license/status",
        json={"deviceId": "device-prod", "appVersion": "0.1.0"},
        headers=headers,
    )
    admin = client.post(
        "/v1/admin/devices/device-prod/license",
        json={"state": "licensed"},
        headers=headers,
    )

    assert health.status_code == 200
    assert register.status_code == 503
    assert license_status.status_code == 503
    assert admin.status_code == 503
    assert register.json()["detail"] == "NEON_DATABASE_URL is required for production persistence"


def test_production_requires_configured_backend_token(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "production")
    monkeypatch.delenv("JARVIS_BACKEND_API_TOKEN", raising=False)
    reset_settings()

    response = TestClient(app).post("/v1/license/status", json={"deviceId": "device-1234"})

    assert response.status_code == 503


def test_configured_backend_token_is_required(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    reset_settings()

    client = TestClient(app)
    unauthorized = client.post("/v1/license/status", json={"deviceId": "device-1234"})
    authorized = client.post(
        "/v1/license/status",
        json={"deviceId": "device-1234"},
        headers={"Authorization": "Bearer server-token"},
    )

    assert unauthorized.status_code == 401
    assert authorized.status_code == 200
    assert authorized.json()["state"] == "trial_active"


def test_firecrawl_search_calls_provider_and_redacts_echoed_key(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-provider-placeholder")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.firecrawl.dev/v2/search"
        assert request.headers["authorization"] == "Bearer test-firecrawl-provider-placeholder"
        assert json.loads(request.content) == {"query": "founder mode", "limit": 3}
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": [{"title": "Jarvis", "url": "https://example.com"}],
                "creditsUsed": 2,
                "debug": "test-firecrawl-provider-placeholder",
            },
        )

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/firecrawl.search",
        json={"input": {"query": "founder mode", "limit": 3}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["result"]["provider"] == "firecrawl"
    assert body["result"]["payload"]["data"][0]["title"] == "Jarvis"
    assert body["result"]["payload"]["debug"] == "[redacted]"
    assert body["usage"]["units"] == 2
    assert "test-firecrawl-provider-placeholder" not in response.text


def test_firecrawl_scrape_calls_provider_with_markdown_format(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-provider-placeholder")
    install_mock_dns(monkeypatch, ["93.184.216.34"])
    preflight_calls = install_mock_preflight(monkeypatch)
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.firecrawl.dev/v2/scrape"
        assert request.headers["authorization"] == "Bearer test-firecrawl-provider-placeholder"
        assert json.loads(request.content) == {
            "url": "https://example.com",
            "formats": ["markdown"],
        }
        return httpx.Response(
            200,
            json={"success": True, "data": {"markdown": "# Example"}, "creditsUsed": 1},
        )

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/firecrawl.scrape",
        json={"input": {"url": "https://example.com"}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 200
    assert response.json()["result"]["provider"] == "firecrawl"
    assert response.json()["result"]["payload"]["data"]["markdown"] == "# Example"
    assert preflight_calls[0]["host"] == "93.184.216.34"
    assert preflight_calls[0]["server_hostname"] == "example.com"
    assert b"Host: example.com\r\n" in preflight_calls[0]["request"]
    assert "test-firecrawl-provider-placeholder" not in response.text


def test_firecrawl_scrape_rejects_private_url_before_provider(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-provider-placeholder")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"provider should not be called for blocked URL: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/firecrawl.scrape",
        json={"input": {"url": "http://127.0.0.1/private"}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 400
    assert "private/internal" in response.text
    assert "test-firecrawl-provider-placeholder" not in response.text


def test_firecrawl_scrape_rejects_private_dns_before_provider(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-provider-placeholder")
    install_mock_dns(monkeypatch, ["10.0.0.5"])
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"provider should not be called for blocked URL: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/firecrawl.scrape",
        json={"input": {"url": "https://public-looking.example/private"}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 400
    assert "resolves to a private/internal" in response.text
    assert "test-firecrawl-provider-placeholder" not in response.text


def test_firecrawl_scrape_rejects_multicast_literal_before_provider(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-provider-placeholder")
    preflight_calls = install_mock_preflight(monkeypatch)
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"provider should not be called for blocked URL: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/firecrawl.scrape",
        json={"input": {"url": "http://224.0.0.1/multicast"}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 400
    assert "private/internal" in response.text
    assert preflight_calls == []
    assert "test-firecrawl-provider-placeholder" not in response.text


def test_firecrawl_scrape_rejects_invalid_port_before_provider(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-provider-placeholder")
    preflight_calls = install_mock_preflight(monkeypatch)
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"provider should not be called for invalid URL: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/firecrawl.scrape",
        json={"input": {"url": "http://example.com:abc/"}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 400
    assert "absolute http(s) URL" in response.text
    assert preflight_calls == []
    assert "test-firecrawl-provider-placeholder" not in response.text


def test_firecrawl_scrape_rejects_private_redirect_before_provider(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-provider-placeholder")
    install_mock_dns(monkeypatch, ["93.184.216.34"])
    preflight_calls = install_mock_preflight(
        monkeypatch,
        status_code=302,
        location="http://127.0.0.1/private",
    )
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"provider should not be called for blocked URL: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/firecrawl.scrape",
        json={"input": {"url": "https://redirect.example/start"}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 400
    assert "private/internal" in response.text
    assert preflight_calls[0]["host"] == "93.184.216.34"
    assert preflight_calls[0]["server_hostname"] == "redirect.example"
    assert "test-firecrawl-provider-placeholder" not in response.text


def test_firecrawl_scrape_checks_private_redirects_on_all_resolved_addresses(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-provider-placeholder")
    install_mock_dns(monkeypatch, ["93.184.216.34", "93.184.216.35"])
    preflight_calls = install_mock_preflight(
        monkeypatch,
        response_by_host={
            "93.184.216.34": (204, None),
            "93.184.216.35": (302, "http://127.0.0.1/private"),
        },
    )
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"provider should not be called for blocked URL: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/firecrawl.scrape",
        json={"input": {"url": "https://multi.example/start"}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 400
    assert "private/internal" in response.text
    assert [call["host"] for call in preflight_calls] == ["93.184.216.34", "93.184.216.35"]
    assert "test-firecrawl-provider-placeholder" not in response.text


def test_firecrawl_scrape_allows_dual_stack_host_when_ipv4_preflight_succeeds(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-provider-placeholder")
    install_mock_dns(monkeypatch, ["93.184.216.34", "2606:4700:10::6814:179a"])
    preflight_calls = install_mock_preflight(
        monkeypatch,
        error_by_host={"2606:4700:10::6814:179a": OSError("No route to host")},
    )
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.firecrawl.dev/v2/scrape"
        assert json.loads(request.content) == {
            "url": "https://example.com",
            "formats": ["markdown"],
        }
        return httpx.Response(
            200,
            json={"success": True, "data": {"markdown": "# Example"}, "creditsUsed": 1},
        )

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/firecrawl.scrape",
        json={"input": {"url": "https://example.com"}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 200
    assert response.json()["result"]["provider"] == "firecrawl"
    assert [call["host"] for call in preflight_calls] == [
        "93.184.216.34",
        "2606:4700:10::6814:179a",
    ]
    assert "test-firecrawl-provider-placeholder" not in response.text


def test_firecrawl_scrape_rejects_url_when_all_preflights_are_unreachable(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-provider-placeholder")
    install_mock_dns(monkeypatch, ["2606:4700:10::6814:179a"])
    preflight_calls = install_mock_preflight(
        monkeypatch,
        error_by_host={"2606:4700:10::6814:179a": OSError("No route to host")},
    )
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"provider should not be called for unreachable URL: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/firecrawl.scrape",
        json={"input": {"url": "https://example.com"}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 400
    assert "could not be validated" in response.text
    assert [call["host"] for call in preflight_calls] == ["2606:4700:10::6814:179a"]
    assert "test-firecrawl-provider-placeholder" not in response.text


def test_google_places_search_calls_provider_and_redacts_echoed_key(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "test-places-provider-placeholder")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://places.googleapis.com/v1/places:searchText"
        assert request.headers["x-goog-api-key"] == "test-places-provider-placeholder"
        assert "places.displayName" in request.headers["x-goog-fieldmask"]
        assert json.loads(request.content) == {"textQuery": "coffee near KLCC", "pageSize": 4}
        return httpx.Response(
            200,
            json={
                "places": [
                    {
                        "id": "place-123",
                        "displayName": {"text": "Coffee Bar"},
                        "formattedAddress": "Kuala Lumpur",
                    }
                ],
                "debug": "test-places-provider-placeholder",
            },
        )

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/google_places.search",
        json={"input": {"query": "coffee near KLCC", "limit": 4}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["result"]["provider"] == "google_places"
    assert body["result"]["payload"]["places"][0]["id"] == "place-123"
    assert body["result"]["payload"]["debug"] == "[redacted]"
    assert "test-places-provider-placeholder" not in response.text


def test_brave_search_calls_provider_and_redacts_echoed_key(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("BRAVE_API_KEY", "test-brave-provider-placeholder")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith("https://api.search.brave.com/res/v1/web/search?")
        assert request.headers["x-subscription-token"] == "test-brave-provider-placeholder"
        assert request.url.params["q"] == "managed search"
        assert request.url.params["count"] == "4"
        assert request.url.params["country"] == "US"
        assert request.url.params["search_lang"] == "en"
        return httpx.Response(
            200,
            json={
                "web": {
                    "results": [
                        {
                            "title": "Jarvis",
                            "url": "https://example.com",
                            "description": "Managed result",
                        }
                    ]
                },
                "debug": "test-brave-provider-placeholder",
            },
        )

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/brave.search",
        json={
            "input": {
                "query": "managed search",
                "count": 4,
                "country": "US",
                "search_lang": "en",
            }
        },
        headers=backend_token_headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["result"]["provider"] == "brave"
    assert body["result"]["payload"]["web"]["results"][0]["title"] == "Jarvis"
    assert body["result"]["payload"]["debug"] == "[redacted]"
    assert "test-brave-provider-placeholder" not in response.text


def test_gemini_image_generate_calls_provider_and_returns_inline_image(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-provider-placeholder")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        assert (
            str(request.url)
            == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-pro-image-preview:generateContent"
        )
        assert request.headers["x-goog-api-key"] == "test-gemini-provider-placeholder"
        assert json.loads(request.content) == {
            "contents": [{"parts": [{"text": "tiny robot assistant"}]}],
            "generationConfig": {
                "responseModalities": ["TEXT", "IMAGE"],
                "imageConfig": {"imageSize": "2K", "aspectRatio": "16:9"},
            },
        }
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "Generated a small robot."},
                                {
                                    "inlineData": {
                                        "mimeType": "image/png",
                                        "data": "ZmFrZS1pbWFnZQ==",
                                    }
                                },
                            ]
                        }
                    }
                ],
                "usageMetadata": {"totalTokenCount": 1120},
                "debug": "test-gemini-provider-placeholder",
            },
        )

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/gemini.image.generate",
        json={
            "input": {
                "prompt": "tiny robot assistant",
                "resolution": "2K",
                "aspectRatio": "16:9",
            }
        },
        headers=backend_token_headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["result"]["provider"] == "gemini"
    assert body["result"]["payload"]["model"] == "gemini-3-pro-image-preview"
    assert body["result"]["payload"]["text"] == "Generated a small robot."
    assert body["result"]["payload"]["images"] == [
        {"mimeType": "image/png", "data": "ZmFrZS1pbWFnZQ=="}
    ]
    assert body["result"]["payload"]["usageMetadata"]["totalTokenCount"] == 1120
    assert body["usage"]["units"] == 1
    assert "test-gemini-provider-placeholder" not in response.text


def test_gemini_image_generate_validates_prompt_before_provider_spend(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-provider-placeholder")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected provider request: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/gemini.image.generate",
        json={"input": {"prompt": "tiny robot assistant", "resolution": "8K"}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "gemini.image.generate input.resolution must be one of: 1K, 2K, 4K"
    )


def test_openai_image_generate_calls_provider_and_redacts_key(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-provider-placeholder")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.openai.com/v1/images/generations"
        assert request.headers["authorization"] == "Bearer test-openai-provider-placeholder"
        assert json.loads(request.content) == {
            "model": "gpt-image-2",
            "prompt": "tiny robot assistant",
            "n": 2,
            "size": "1536x1024",
        }
        return httpx.Response(
            200,
            json={
                "created": 1234567890,
                "data": [
                    {
                        "b64_json": "ZmFrZS1pbWFnZS0x",
                        "revised_prompt": "A tiny robot assistant.",
                    },
                    {"b64_json": "ZmFrZS1pbWFnZS0y"},
                ],
                "usage": {"total_tokens": 42},
                "debug": "test-openai-provider-placeholder",
            },
        )

    async_client_calls = install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/openai.image.generate",
        json={
            "input": {
                "prompt": "tiny robot assistant",
                "model": "gpt-image-2",
                "count": 2,
                "size": "1536x1024",
            }
        },
        headers=backend_token_headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["result"]["provider"] == "openai"
    assert body["result"]["payload"] == {
        "model": "gpt-image-2",
        "images": [
            {
                "mimeType": "image/png",
                "data": "ZmFrZS1pbWFnZS0x",
                "revisedPrompt": "A tiny robot assistant.",
            },
            {"mimeType": "image/png", "data": "ZmFrZS1pbWFnZS0y"},
        ],
        "created": 1234567890,
        "usage": {"total_tokens": 42},
    }
    assert body["usage"]["units"] == 2
    assert "test-openai-provider-placeholder" not in response.text
    assert async_client_calls[0]["kwargs"]["timeout"] == OPENAI_IMAGE_TIMEOUT_SECONDS


def test_openai_image_generate_requires_provider_key(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected provider request: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/openai.image.generate",
        json={"input": {"prompt": "tiny robot assistant"}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "openai provider is not configured"


def test_openai_image_generate_routes_reference_images_to_edit_endpoint(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-provider-placeholder")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.openai.com/v1/images/edits"
        assert request.headers["authorization"] == "Bearer test-openai-provider-placeholder"
        body = request.content
        assert b'name="model"\r\n\r\ngpt-image-2' in body
        assert b'name="prompt"\r\n\r\nedit this image' in body
        assert b'name="n"\r\n\r\n1' in body
        assert b'name="size"\r\n\r\n1024x1024' in body
        assert b'name="image[]"; filename="reference.png"' in body
        assert b"reference-image-bytes" in body
        return httpx.Response(
            200,
            json={
                "data": [{"b64_json": "ZWRpdGVkLWltYWdl"}],
                "debug": "test-openai-provider-placeholder",
            },
        )

    async_client_calls = install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/openai.image.generate",
        json={
            "input": {
                "prompt": "edit this image",
                "model": "gpt-image-2",
                "inputImages": [
                    {
                        "data": "cmVmZXJlbmNlLWltYWdlLWJ5dGVz",
                        "mimeType": "image/png",
                        "fileName": "reference.png",
                    }
                ],
            }
        },
        headers=backend_token_headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["result"]["payload"] == {
        "model": "gpt-image-2",
        "images": [{"mimeType": "image/png", "data": "ZWRpdGVkLWltYWdl"}],
    }
    assert body["usage"]["units"] == 1
    assert "test-openai-provider-placeholder" not in response.text
    assert async_client_calls[0]["kwargs"]["timeout"] == OPENAI_IMAGE_TIMEOUT_SECONDS


def test_openai_image_generate_validates_before_provider_spend(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-provider-placeholder")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected provider request: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/openai.image.generate",
        json={"input": {"prompt": "tiny robot assistant", "count": 5}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "openai.image.generate input.count must be an integer between 1 and 4"
    )


def test_openai_image_generate_validates_reference_images_before_provider_spend(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-provider-placeholder")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected provider request: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/openai.image.generate",
        json={
            "input": {
                "prompt": "edit this image",
                "inputImages": [{"data": "not-valid-base64", "mimeType": "image/png"}],
            }
        },
        headers=backend_token_headers(),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "openai.image.generate input.inputImages[].data must be valid base64"
    )


@pytest.mark.parametrize("requested_model", ["gpt-transcribe", "gpt-4o-mini-transcribe", None])
def test_openai_audio_transcribe_calls_provider_and_redacts_key(monkeypatch, requested_model):
    # Installed clients keep sending the retired name, so it must still work.
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-provider-placeholder")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.openai.com/v1/audio/transcriptions"
        assert request.headers["authorization"] == "Bearer test-openai-provider-placeholder"
        assert b'name="model"\r\n\r\ngpt-transcribe\r\n' in request.content
        assert b'name="languages[]"\r\n\r\nen\r\n' in request.content
        assert b'name="language"' not in request.content
        assert b'name="prompt"\r\n\r\nTranscribe the audio.' in request.content
        assert b'name="file"; filename="voice.ogg"' in request.content
        assert b"fake-audio-bytes" in request.content
        return httpx.Response(
            200,
            json={
                "text": "wake up my friend",
                "debug": "test-openai-provider-placeholder",
            },
        )

    async_client_calls = install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/openai.audio.transcribe",
        json={
            "input": {
                "fileBase64": "ZmFrZS1hdWRpby1ieXRlcw==",
                "fileName": "voice.ogg",
                "mimeType": "audio/ogg",
                "model": requested_model,
                "language": "en",
                "prompt": "Transcribe the audio.",
            }
        },
        headers=backend_token_headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["result"]["provider"] == "openai"
    assert body["result"]["payload"] == {
        "text": "wake up my friend",
        "model": "gpt-transcribe",
    }
    assert "test-openai-provider-placeholder" not in response.text
    assert (
        async_client_calls[0]["kwargs"]["timeout"]
        == OPENAI_AUDIO_TRANSCRIPTION_TIMEOUT_SECONDS
    )


def test_openai_audio_transcribe_rejects_other_models_before_provider_spend(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-provider-placeholder")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected provider request: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/openai.audio.transcribe",
        json={"input": {"fileBase64": "ZmFrZS1hdWRpby1ieXRlcw==", "model": "whisper-1"}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "openai.audio.transcribe input.model must be gpt-transcribe"
    )


def test_openai_audio_transcribe_requires_provider_key(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected provider request: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/openai.audio.transcribe",
        json={"input": {"fileBase64": "ZmFrZS1hdWRpby1ieXRlcw=="}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "openai provider is not configured"


def test_managed_utility_missing_provider_key_fails_closed(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    reset_settings()

    response = TestClient(app).post(
        "/v1/managed/utilities/firecrawl.search",
        json={"input": {"query": "founder mode"}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "firecrawl provider is not configured"
    assert response.json().get("ok") is None


def test_managed_utility_accepts_account_token_with_active_managed_license(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-provider-placeholder")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-provider-placeholder")
    reset_settings()
    client = TestClient(app)

    activated = client.post(
        "/v1/account/login",
        json={
            "email": "founder@example.com",
            "deviceId": "device-managed-account",
            "appVersion": "0.1.0",
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.firecrawl.dev/v2/search"
        assert request.headers["authorization"] == "Bearer test-firecrawl-provider-placeholder"
        assert json.loads(request.content) == {"query": "managed account", "limit": 2}
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": [{"title": "Jarvis", "url": "https://example.com"}],
                "creditsUsed": 1,
            },
        )

    install_mock_async_client(monkeypatch, handler)

    response = client.post(
        "/v1/managed/utilities/firecrawl.search",
        json={"input": {"query": "managed account", "limit": 2}},
        headers={"Authorization": f"Bearer {activated.json()['accountAccessToken']}"},
    )

    assert activated.status_code == 200
    assert activated.json()["license"]["managedServicesEnabled"] is True
    assert response.status_code == 200
    assert response.json()["result"]["provider"] == "firecrawl"
    assert response.json()["result"]["payload"]["data"][0]["title"] == "Jarvis"


def test_managed_utility_rejects_invalid_token(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-provider-placeholder")
    reset_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected provider request: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = TestClient(app).post(
        "/v1/managed/utilities/firecrawl.search",
        json={"input": {"query": "founder mode"}},
        headers={"Authorization": "Bearer definitely-not-valid"},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid account access token"


def test_managed_utility_rejects_expired_account_token(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-provider-placeholder")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-provider-placeholder")
    reset_settings()
    client = TestClient(app)

    activated = client.post(
        "/v1/account/login",
        json={
            "email": "founder@example.com",
            "deviceId": "device-expired-account",
            "appVersion": "0.1.0",
        },
        headers=backend_token_headers(),
    )
    expired = client.post(
        "/v1/admin/devices/device-expired-account/license",
        json={"state": "expired"},
        headers=backend_token_headers(),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected provider request: {request.url}")

    install_mock_async_client(monkeypatch, handler)

    response = client.post(
        "/v1/managed/utilities/firecrawl.search",
        json={"input": {"query": "founder mode"}},
        headers={"Authorization": f"Bearer {activated.json()['accountAccessToken']}"},
    )

    assert activated.status_code == 200
    assert expired.status_code == 200
    assert response.status_code == 401
    assert response.json()["detail"] == (
        "Account access token is not linked to an active managed-services license"
    )


def test_unknown_managed_utility_returns_not_found(monkeypatch):
    monkeypatch.setenv("JARVIS_BACKEND_ENV", "development")
    monkeypatch.setenv("JARVIS_BACKEND_API_TOKEN", "server-token")
    reset_settings()

    response = TestClient(app).post(
        "/v1/managed/utilities/provider_status",
        json={"input": {"ignored": True}},
        headers=backend_token_headers(),
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Unknown managed utility: provider_status"


def teardown_function():
    reset_settings()
    for key in (
        "JARVIS_BACKEND_ENV",
        "JARVIS_BACKEND_API_TOKEN",
        "JARVIS_BACKEND_DB_PATH",
        "JARVIS_TRIAL_DAYS",
        "NEON_DATABASE_URL",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "FIRECRAWL_API_KEY",
        "GOOGLE_PLACES_API_KEY",
        "GEMINI_API_KEY",
        "BRAVE_API_KEY",
        "TELEGRAM_MANAGER_BOT_TOKEN",
        "MANAGER_BOT_USERNAME",
    ):
        os.environ.pop(key, None)
