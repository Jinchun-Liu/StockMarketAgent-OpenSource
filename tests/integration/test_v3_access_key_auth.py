"""Exercise the access-key HTTP boundary against isolated PostgreSQL schemas."""

from __future__ import annotations

import asyncio
import hashlib
import os
import runpy
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from functools import partial
from http.cookies import SimpleCookie
from secrets import token_urlsafe
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from stock_assistant.config import Settings
from stock_assistant.contracts.behavior import BehaviorBandTransitionV1
from stock_assistant.contracts.messaging import MessageEnvelope
from stock_assistant.contracts.research_v3 import AdminKeyOperationResultV3, AuthStatusV3
from stock_assistant.platform.db.v3_service import Workbench

pytestmark = pytest.mark.integration

BOOTSTRAP = "/api/v3/workbench-bootstrap"
STATUS = "/api/v3/auth/status"
LOGIN = "/api/v3/auth/login"
ADMIN = "/api/v3/auth/admin/keys"
COOKIE = "sma_v3_session"


async def _post(
    client: AsyncClient, path: str, *, admin: str | None = None, **body: object
) -> Response:
    headers = {"Idempotency-Key": uuid4().hex}
    if admin is not None:
        headers["X-V3-Admin-Key"] = admin
    return await client.post(path, headers=headers, json={"schema_version": "3.0", **body})


async def _login(
    client: AsyncClient, key: str, name: str, *, device_id: str | None = None
) -> Response:
    return await _post(
        client, LOGIN, access_key=key, device_id=device_id or str(uuid4()), device_name=name
    )


def _status(response: Response) -> AuthStatusV3:
    assert response.status_code == 200
    status = AuthStatusV3.model_validate(response.json()["data"])
    assert status.auth_mode == "access_key"
    return status


@dataclass
class Auth:
    engine: AsyncEngine
    transport: ASGITransport
    master: SecretStr
    owner: AsyncClient

    def browser(self, scheme: str = "https") -> AsyncClient:
        return AsyncClient(transport=self.transport, base_url=f"{scheme}://testserver")

    async def manage(self, action: str, **fields: object) -> AdminKeyOperationResultV3:
        response = await _post(
            self.owner, ADMIN, admin=self.master.get_secret_value(), action=action, **fields
        )
        assert response.status_code == 200
        result = AdminKeyOperationResultV3.model_validate(response.json()["data"])
        if action != "create":
            assert result.issued_plaintext_key is None
        return result

    async def issue(self, **fields: object) -> tuple[str, str]:
        created = await self.manage("create", label="Synthetic holder", **fields)
        key = created.issued_plaintext_key
        assert key and key.startswith("sma-key-")
        (summary,) = created.keys
        assert summary.actor_id == f"key:{summary.key_id}"
        assert summary.bound_device_count == 0
        assert summary.status == "active"
        return key, str(summary.key_id)


@pytest.fixture
async def auth(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Auth]:
    url = os.getenv("SMA_V3_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set SMA_V3_TEST_DATABASE_URL for PostgreSQL access-key integration")

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    from apps.api import main, v3_identity

    master = SecretStr(token_urlsafe(32))
    settings = Settings(
        _env_file=None,
        app_env="test",
        v3_auth_mode="access_key",
        v3_cookie_secure="auto",
        v3_admin_master_key=master,
        v3_auth_signing_secret=SecretStr(token_urlsafe(48)),
    )
    monkeypatch.setattr(v3_identity, "get_settings", lambda: settings)
    app = main.app
    monkeypatch.setattr(app.state, "v3_identity", None, raising=False)

    schema = "v3_auth_" + uuid4().hex
    engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema + ",public"}}
    )
    try:
        async with engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
            for migration in (
                "20261215_0022_v3_research_workbench.py",
                "20261216_0023_v3_access_keys_and_devices.py",
                "20261217_0025_v3_finance_agent.py",
            ):
                ddl = runpy.run_path("infra/migrations/versions/" + migration)
                for statement in ddl["UPGRADE_STATEMENTS"]:
                    await connection.exec_driver_sql(statement)
        monkeypatch.setattr(app.state, "db_engine", engine, raising=False)
        monkeypatch.setattr(app.state, "research_v3", Workbench(engine), raising=False)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://testserver") as owner:
            yield Auth(engine, transport, master, owner)
    finally:
        async with engine.begin() as connection:
            await connection.execute(DropSchema(schema, if_exists=True, cascade=True))
        await engine.dispose()


async def test_access_key_mode_closes_guest_and_legacy_routes(auth: Auth) -> None:
    client = auth.owner
    status = _status(await client.get(STATUS))
    assert not status.authenticated and status.persona is None and status.device_bound_until is None
    malformed = await client.post("/api/v3/materials", content=b"{")
    assert malformed.status_code == 401
    assert (await _post(client, ADMIN, action="list")).status_code in (401, 403)
    for path in (BOOTSTRAP, "/api/v1/today", "/api/v2/research-sessions-v2.0"):
        response = await client.get(path)
        assert response.status_code == 401
        assert response.json()["code"] == "UNAUTHENTICATED"
        assert response.json()["detail"] == "AUTH_KEY_REQUIRED"
        assert COOKIE not in client.cookies
    for path in ("/api/v1/health/live", "/api/v1/health/ready"):
        assert (await client.get(path)).status_code == 200
    personas = await client.get("/api/v3/session-personas")
    assert personas.status_code == 403
    assert personas.json()["detail"] == "LOCAL_WORKBENCH_DISABLED"
    switch = await _post(client, "/api/v3/session-personas/switch", actor_id="researcher-alpha")
    assert switch.status_code == 403
    denied = await _post(client, ADMIN, admin=token_urlsafe(32), action="list")
    assert denied.status_code in (401, 403)
    assert (await auth.manage("list")).keys == []


@pytest.mark.parametrize(
    ("action", "boundary"),
    [
        ("revoke", "first_event"),
        ("revoke", "buffered_event"),
        ("unbind_devices", "heartbeat"),
        ("expire_key", "buffered_event"),
        ("expire_device", "poll"),
    ],
)
async def test_open_today_stream_stops_on_access_loss(
    auth: Auth, monkeypatch: pytest.MonkeyPatch, action: str, boundary: str
) -> None:
    from apps.api.main import app
    from apps.api.routes import today_stream

    key, key_id = await auth.issue(expires_in_days=7)
    session = _status(await _login(auth.owner, key, "Stream device"))
    assert session.authenticated
    request = Request(
        {
            "type": "http",
            "app": app,
            "method": "GET",
            "path": "/api/v1/today/stream",
            "headers": [(b"cookie", f"{COOKIE}={auth.owner.cookies[COOKIE]}".encode())],
        },
        receive=AsyncMock(return_value={"type": "http.request"}),
    )
    request.state.initial_session = session
    events = [
        MessageEnvelope[BehaviorBandTransitionV1].model_construct(
            event_name="com.stockassistant.behavior.transition.v1", idempotency_key=uuid4().hex
        )
        for _ in range(2 if boundary == "buffered_event" else 1)
    ]
    source = AsyncMock()
    source.read_after.side_effect = [events]
    now = 0.0
    monkeypatch.setattr(
        today_stream,
        "stream_behavior_transitions",
        partial(today_stream.stream_behavior_transitions, clock=lambda: now, sleep=AsyncMock()),
    )
    response = await today_stream._serve_today_stream(request, None, lambda _: source)
    stream = aiter(response.body_iterator)
    if boundary != "first_event":
        assert str(await anext(stream)).startswith(f"id: {events[0].message_id}\n")
    if boundary == "heartbeat":
        now = today_stream.HEARTBEAT_SECONDS

    if action in {"revoke", "unbind_devices"}:
        await auth.manage(action, key_id=key_id)
    else:
        async with auth.engine.begin() as connection:
            if action == "expire_key":
                await connection.execute(text("UPDATE v3_access_keys SET expires_at = now()"))
            else:
                await connection.execute(
                    text("UPDATE v3_access_key_devices SET expires_at = now()")
                )

    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    source.read_after.assert_awaited_once_with(None, limit=100)


async def test_admin_retry_never_rediscloses_and_login_retry_cannot_revive(auth: Auth) -> None:
    headers = {"Idempotency-Key": uuid4().hex, "X-V3-Admin-Key": auth.master.get_secret_value()}
    create = {"action": "create", "schema_version": "3.0", "label": "Retry"}
    result = await auth.owner.post(ADMIN, json=create, headers=headers)
    key = result.json()["data"]["issued_plaintext_key"]
    retry = await auth.owner.post(ADMIN, json=create, headers=headers)
    assert len(retry.json()["data"]["keys"]) == 1
    assert key not in retry.text
    changed = await auth.owner.post(ADMIN, json={**create, "label": "Changed"}, headers=headers)
    assert changed.status_code == 409
    body = {
        "schema_version": "3.0",
        "access_key": key,
        "device_id": uuid4().hex,
        "device_name": "A",
    }
    headers = {"Idempotency-Key": uuid4().hex}
    async with auth.browser() as client:
        assert (await client.post(LOGIN, json=body, headers=headers)).status_code == 200
        original = client.cookies[COOKIE]
        assert (await client.post(LOGIN, json=body, headers=headers)).status_code == 200
        assert client.cookies[COOKIE] == original
        client.cookies.clear()
        bearer = {"Authorization": f"Bearer {original}"}
        assert (await client.get(BOOTSTRAP, headers=bearer)).status_code == 200
        assert (await client.get("/api/v1/nonexistent", headers=bearer)).status_code == 404
        await client.post("/api/v3/auth/logout", headers={**headers, **bearer})
        assert (await client.post(LOGIN, json=body, headers=headers)).status_code == 401
        assert (await client.get(BOOTSTRAP, headers=bearer)).status_code == 401


async def test_persistent_cookie_rebind_and_revocation(auth: Auth) -> None:
    key, key_id = await auth.issue()
    device_id = str(uuid4())
    before = datetime.now(UTC)
    async with auth.browser() as first:
        login = await _login(first, key, "Device A", device_id=device_id)
        status = _status(login)
        assert status.authenticated and status.persona
        assert status.persona.actor_id == f"key:{key_id}"
        assert status.device_bound_until
        cookie = SimpleCookie(login.headers["set-cookie"])[COOKIE]
        assert cookie["httponly"] and cookie["secure"] and cookie["samesite"].lower() == "lax"
        assert cookie["path"] == "/" and cookie["max-age"] == "7776000"
        for expiry in (status.device_bound_until, parsedate_to_datetime(cookie["expires"])):
            issued = expiry - timedelta(days=90)
            assert (
                before - timedelta(seconds=2) <= issued <= datetime.now(UTC) + timedelta(seconds=2)
            )

    async with auth.engine.connect() as connection:
        stored = (
            await connection.execute(
                text(
                    """
                    SELECT key_hash, device_id_hash, session_token_hash
                    FROM v3_access_keys JOIN v3_access_key_devices USING (key_id)
                    """
                )
            )
        ).one()
        assert len(stored.key_hash) == 64 and key not in stored.key_hash
        assert stored.device_id_hash == hashlib.sha256(device_id.encode()).hexdigest()
        assert stored.session_token_hash == hashlib.sha256(cookie.value.encode()).hexdigest()

    async with auth.browser() as reopened, auth.browser() as second:
        reopened.cookies.set(COOKIE, cookie.value)
        assert _status(await reopened.get(STATUS)).authenticated
        bootstrap = await reopened.get(BOOTSTRAP)
        assert bootstrap.status_code == 200
        assert bootstrap.json()["data"]["actor_id"] == f"key:{key_id}"
        assert _status(await _login(second, key, "Device B")).authenticated
        assert (await reopened.get(BOOTSTRAP)).status_code == 401
        assert (await second.get(BOOTSTRAP)).status_code == 200
        (summary,) = (await auth.manage("list")).keys
        assert summary.max_devices == 1 and summary.device_policy == "rebind_on_key"
        assert summary.bound_device_count == 1
        assert [device.device_name for device in summary.bound_devices] == ["Device B"]
        revoked = await auth.manage("revoke", key_id=key_id)
        assert revoked.keys[0].status == "revoked" and revoked.keys[0].bound_device_count == 0
        assert (await second.get(BOOTSTRAP)).status_code == 401
        assert (await _login(second, key, "Device B")).status_code == 401
        await auth.manage("activate", key_id=key_id)
        assert (await second.get(BOOTSTRAP)).status_code == 401
        assert _status(await _login(second, key, "Device B")).authenticated
        assert (await auth.manage("delete", key_id=key_id)).keys == []
        assert (await second.get(BOOTSTRAP)).status_code == 401
        async with auth.engine.connect() as connection:
            assert await connection.scalar(text("SELECT count(*) FROM v3_access_key_devices")) == 0


async def test_strict_lock_allows_rotation_and_requires_unbind_for_new_device(auth: Auth) -> None:
    key, key_id = await auth.issue(device_policy="strict_lock")
    device_id = str(uuid4())
    other_id = str(uuid4())
    async with auth.browser() as first, auth.browser() as second:
        assert _status(await _login(first, key, "Device A", device_id=device_id)).authenticated
        second.cookies.update(first.cookies)
        assert _status(await _login(first, key, "Device A", device_id=device_id)).authenticated
        assert (await second.get(BOOTSTRAP)).status_code == 401
        second.cookies.clear()
        denied = await _login(second, key, "Device B", device_id=other_id)
        assert denied.status_code == 403
        assert "DEVICE_LIMIT_REACHED" in denied.json()["detail"]
        assert COOKIE not in second.cookies
        assert (await first.get(BOOTSTRAP)).status_code == 200
        await auth.manage("unbind_devices", key_id=key_id)
        assert (await first.get(BOOTSTRAP)).status_code == 401
        retry = await _login(second, key, "Device B", device_id=other_id)
        assert _status(retry).authenticated
        first.cookies.update(second.cookies)
        assert not _status(await _post(second, "/api/v3/auth/logout")).authenticated
        assert COOKIE not in second.cookies
        assert (await first.get(BOOTSTRAP)).status_code == 401


async def test_expired_device_frees_slot_but_expired_key_denies_all_access(auth: Auth) -> None:
    key, _ = await auth.issue(device_policy="strict_lock", expires_in_days=7)
    async with auth.browser("http") as first, auth.browser("http") as second:
        login = await _login(first, key, "Device A")
        assert _status(login).authenticated
        assert not SimpleCookie(login.headers["set-cookie"])[COOKIE]["secure"]
        async with auth.engine.begin() as connection:
            await connection.execute(text("UPDATE v3_access_key_devices SET expires_at = now()"))
        assert (await first.get(BOOTSTRAP)).status_code == 401

        second.headers["X-Forwarded-Proto"] = "https"
        login = await _login(second, key, "Device B")
        assert _status(login).authenticated
        cookie = SimpleCookie(login.headers["set-cookie"])[COOKIE]
        assert cookie["secure"]
        async with auth.browser() as browser:
            browser.cookies.set(COOKIE, cookie.value)
            assert (await browser.get(BOOTSTRAP)).status_code == 200
            async with auth.engine.begin() as connection:
                await connection.execute(text("UPDATE v3_access_keys SET expires_at = now()"))
            assert (await browser.get(BOOTSTRAP)).status_code == 401
            assert (await _login(browser, key, "Device C")).status_code == 401


async def test_rebind_evicts_only_the_oldest_and_keeps_owners_isolated(
    auth: Auth, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.api.main import app

    monkeypatch.setenv("OPENAI_API_KEY", token_urlsafe(24))
    monkeypatch.setattr(app.state, "research_v3", Workbench(auth.engine))
    key, key_id = await auth.issue(max_devices=2, expires_in_days=7)
    async with auth.browser() as first, auth.browser() as second, auth.browser() as third:
        for client, name in ((first, "A"), (second, "B"), (third, "C")):
            assert _status(await _login(client, key, name)).authenticated
        assert not _status(await first.get(STATUS)).authenticated
        assert _status(await second.get(STATUS)).authenticated
        summary = (await auth.manage("list")).keys[0]
        assert summary.expires_at and summary.bound_device_count == 2
        assert [device.device_name for device in summary.bound_devices] == ["B", "C"]
        material = await _post(
            third,
            "/api/v3/materials",
            kind="csv",
            filename="test.csv",
            content_base64="YSxiCjEsMgo=",
        )
        mid = material.json()["data"]["material_id"]
        path = "/api/v3/research-sessions"
        for preference, mode in (
            ("auto", "live_astra"),
            ("offline_deterministic", "offline_deterministic"),
        ):
            launched = await _post(
                third,
                path,
                question="仅附件",
                material_refs=[mid],
                source_policy="attachments_only",
                execution_mode_preference=preference,
            )
            session_path = path + "/" + launched.json()["data"]["session_id"]
            session = await second.get(session_path)
            assert session.json()["data"]["model_mode"] == mode
        other = await auth.manage("create", label="Other holder")
        assert other.issued_plaintext_key
        persona = _status(await _login(first, other.issued_plaintext_key, "A")).persona
        assert persona and persona.actor_id != f"key:{key_id}"
        assert (await first.get(session_path)).status_code == 404
        assert (await first.get("/api/v3/materials/" + mid)).status_code == 404


async def test_concurrent_strict_logins_cannot_overbook_one_slot(auth: Auth) -> None:
    key, _ = await auth.issue(device_policy="strict_lock")
    async with auth.browser() as first, auth.browser() as second:
        responses = await asyncio.gather(
            _login(first, key, "Device A"), _login(second, key, "Device B")
        )
        assert sorted(response.status_code for response in responses) == [200, 403]
        assert (await auth.manage("list")).keys[0].bound_device_count == 1


@pytest.mark.parametrize("admin", [False, True])
async def test_failed_attempts_are_rate_limited(auth: Auth, admin: bool) -> None:
    for attempt in range(11):
        if admin:
            response = await _post(auth.owner, ADMIN, admin=token_urlsafe(32), action="list")
        else:
            response = await _login(auth.owner, "sma-key-" + token_urlsafe(24), "Device")
        if attempt < 10:
            assert response.status_code in ((401, 403) if admin else (401,))
        else:
            assert response.status_code == 429
            assert response.json()["code"] == "RATE_LIMITED"
