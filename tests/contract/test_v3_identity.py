"""Exercise v3 authentication at the HTTP boundary without a database or network."""

from datetime import timedelta
from typing import Annotated

import pytest
from apps.api import v3_identity
from apps.api.http import application_error_handler
from apps.api.v3_identity import (
    V3PrincipalDependency,
    intersect_permissions,
    list_personas,
    patch_permissions,
    switch_persona,
)
from fastapi import FastAPI, Header, Request, Response
from fastapi.testclient import TestClient

from stock_assistant.common.errors import ApplicationError
from stock_assistant.common.time import utc_now
from stock_assistant.config import Settings
from stock_assistant.contracts.research_v3 import (
    V3PermissionPatchRequest,
    V3PermissionSet,
    V3PersonaSummary,
    V3PersonaSwitchRequest,
    V3PersonaSwitchResult,
)
from stock_assistant.contracts.security import (
    AuthenticatedPrincipal,
    BearerTokenVerificationResult,
)

_PREFIX = "/api/v3"
_BOOTSTRAP = f"{_PREFIX}/workbench-bootstrap"
_SWITCH = f"{_PREFIX}/session-personas/switch"
_IDENTIFY = f"{_PREFIX}/whoami"
_PERMISSIONS = f"{_PREFIX}/permissions"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    settings = Settings(_env_file=None, app_env="test")
    monkeypatch.setattr(v3_identity, "get_settings", lambda: settings)
    api = FastAPI()
    api.add_exception_handler(ApplicationError, application_error_handler)

    @api.get(_BOOTSTRAP)
    @api.get(_IDENTIFY)
    def identify(principal: V3PrincipalDependency) -> V3PersonaSummary:
        return principal

    @api.get(f"{_PREFIX}/events")
    async def events(request: Request) -> V3PersonaSummary:
        return await v3_identity.refresh_v3_principal(request)

    @api.get(f"{_PREFIX}/session-personas")
    def personas(request: Request) -> list[V3PersonaSummary]:
        return list_personas(request)

    @api.post(_SWITCH)
    def switch(
        request: Request,
        response: Response,
        body: V3PersonaSwitchRequest,
        idempotency_key: Annotated[str, Header()],
    ) -> V3PersonaSwitchResult:
        return switch_persona(request, response, body, idempotency_key)

    @api.patch(_PERMISSIONS)
    def patch(
        request: Request,
        principal: V3PrincipalDependency,
        body: V3PermissionPatchRequest,
        idempotency_key: Annotated[str, Header()],
    ) -> V3PermissionSet:
        return patch_permissions(request, principal, body, idempotency_key)

    return TestClient(api, base_url="https://testserver")


def _switch(client: TestClient, actor: str, key: str) -> V3PersonaSwitchResult:
    response = client.post(
        _SWITCH,
        headers={"Idempotency-Key": key},
        json={"schema_version": "3.0", "actor_id": actor},
    )
    assert response.status_code == 200
    return V3PersonaSwitchResult.model_validate(response.json())


def test_local_identity_is_signed_cookie_or_bearer(client: TestClient) -> None:
    assert client.get(_IDENTIFY).status_code == 401
    personas = client.get(f"{_PREFIX}/session-personas").json()
    assert {item["actor_id"] for item in personas} == {
        "researcher-alpha",
        "researcher-beta",
        "researcher-restricted",
    }
    bootstrap = client.get(_BOOTSTRAP)
    assert bootstrap.json()["actor_id"] == "researcher-alpha"
    cookie = bootstrap.headers["set-cookie"].lower()
    assert all(flag in cookie for flag in ("httponly", "samesite=lax", "secure", "path=/api/v3"))
    beta = _switch(client, "researcher-beta", "change")
    assert _switch(client, "researcher-beta", "change") == beta
    assert client.get(_IDENTIFY).json()["actor_id"] == "researcher-beta"
    conflict = client.post(
        _SWITCH,
        headers={"Idempotency-Key": "change"},
        json={"schema_version": "3.0", "actor_id": "researcher-alpha"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_MISMATCH"
    for invalid in (f"Bearer {beta.access_token}broken", "Basic other", "Bearer"):
        denied = client.get(_IDENTIFY, headers={"Authorization": invalid})
        assert denied.status_code == 401
        assert denied.headers["content-type"] == "application/problem+json"
        assert beta.access_token not in denied.text
    client.cookies.clear()
    assert client.get(_IDENTIFY, params={"token": "ignored"}).status_code == 401
    bearer = {"Authorization": f"Bearer {beta.access_token}"}
    assert client.get(_IDENTIFY, headers=bearer).json() == beta.persona.model_dump(mode="json")


def test_expired_session_rejected(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    past = utc_now() - timedelta(days=1)
    monkeypatch.setattr(v3_identity, "utc_now", lambda: past)
    result = _switch(client, "researcher-beta", "earlier")
    bearer = {"Authorization": f"Bearer {result.access_token}"}
    assert client.get(_IDENTIFY, headers=bearer).status_code == 401


def test_live_revocation_and_scoped_replay(client: TestClient) -> None:
    alpha = _switch(client, "researcher-alpha", "one")
    headers = {"Idempotency-Key": "change-grants"}
    body = {"schema_version": "3.0", "allow_raw_disclosure_text": False, "enabled_plugin_ids": []}
    changed = client.patch(_PERMISSIONS, headers=headers, json=body)
    assert changed.status_code == 200
    assert client.patch(_PERMISSIONS, headers=headers, json=body).json() == changed.json()
    other = {"schema_version": "3.0", "allow_governed_web": False}
    assert client.patch(_PERMISSIONS, headers=headers, json=other).status_code == 409
    beta = _switch(client, "researcher-beta", "two")
    assert beta.persona.permissions.allow_raw_disclosure_text
    assert client.patch(_PERMISSIONS, headers=headers, json=other).status_code == 200
    original = {"Authorization": f"Bearer {alpha.access_token}"}
    live = V3PersonaSummary.model_validate(client.get(_IDENTIFY, headers=original).json())
    assert client.get(f"{_PREFIX}/events", headers=original).json() == live.model_dump(mode="json")
    assert client.get(f"{_PREFIX}/events").json()["actor_id"] == "researcher-beta"
    assert (
        client.get(f"{_PREFIX}/events", headers={"Authorization": "Bearer broken"}).status_code
        == 401
    )
    assert live.permissions.allow_governed_web
    assert not live.permissions.allow_raw_disclosure_text
    assert not live.permissions.enabled_plugin_ids
    assert intersect_permissions(alpha.persona.permissions, live.permissions) == live.permissions
    assert intersect_permissions(live.permissions, alpha.persona.permissions) == live.permissions
    limited = _switch(client, "researcher-restricted", "three")
    assert not limited.persona.permissions.allow_external_model_export
    escalation = {"schema_version": "3.0", "allow_external_model_export": True}
    assert client.patch(_PERMISSIONS, headers=headers, json=escalation).status_code == 403


@pytest.mark.parametrize(
    "values",
    [{"app_env": "production"}, {"enable_v3_local_workbench": False}, {"cognito_client_id": "x"}],
)
def test_fail_closed_without_authorizer(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    values: dict[str, object],
) -> None:
    _switch(client, "researcher-alpha", "demo")
    settings = Settings(_env_file=None, **values)
    monkeypatch.setattr(v3_identity, "get_settings", lambda: settings)
    assert client.get(_BOOTSTRAP).status_code == 503
    assert client.get(f"{_PREFIX}/session-personas").status_code == 403
    denied = client.post(
        _SWITCH,
        headers={"Idempotency-Key": "demo"},
        json={"schema_version": "3.0", "actor_id": "researcher-alpha"},
    )
    assert denied.status_code == 403


def test_cognito_uses_verified_subject_and_scopes_only(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issuer = "https://cognito-idp.ap-northeast-1.amazonaws.com/ap-northeast-1_test"
    settings = Settings(
        _env_file=None,
        app_env="production",
        cognito_issuer=issuer,
        cognito_client_id="test-client",
        cognito_jwks_url=issuer + "/.well-known/jwks.json",
    )
    monkeypatch.setattr(v3_identity, "get_settings", lambda: settings)
    assert client.get(_IDENTIFY).status_code == 401
    assert client.get(_IDENTIFY, headers={"Authorization": "Bearer invalid"}).status_code == 401

    async def verified(*args: object) -> BearerTokenVerificationResult:
        now = utc_now()
        return BearerTokenVerificationResult(
            schema_version="1.0",
            key_id_sha256="a" * 64,
            principal=AuthenticatedPrincipal(
                schema_version="1.0",
                principal_sha256="b" * 64,
                username="tester",
                issuer=issuer,
                authenticated_at=now,
                expires_at=now + timedelta(minutes=1),
                scopes=["allow_raw_disclosure_text", "plugin:instrument-directory"],
            ),
        )

    monkeypatch.setattr(v3_identity.CognitoAuthorizationV1_1, "authenticate", verified)
    result = client.get(_IDENTIFY, headers={"Authorization": "Bearer simulated"})
    principal = V3PersonaSummary.model_validate(result.json())
    assert principal.actor_id == "b" * 64
    assert principal.permissions.enabled_plugin_ids == ["instrument-directory"]
    assert principal.permissions.allow_raw_disclosure_text
    assert not principal.permissions.allow_external_model_export
    assert not principal.permissions.allow_governed_web
