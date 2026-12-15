"""Identity boundary for the workbench. Local sessions are scoped to one API process."""

from __future__ import annotations

from collections import OrderedDict
from datetime import timedelta
from secrets import token_bytes, token_urlsafe
from threading import Lock
from typing import Annotated, Final

import jwt
from fastapi import Request, Response, Security
from fastapi.security import APIKeyCookie, HTTPAuthorizationCredentials, HTTPBearer
from pydantic import SecretStr

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.common.time import utc_now
from stock_assistant.config import Settings, get_settings
from stock_assistant.contracts.research_v3 import (
    PLUGIN_IDS,
    V3PermissionPatchRequest,
    V3PermissionSet,
    V3PersonaSummary,
    V3PersonaSwitchRequest,
    V3PersonaSwitchResult,
)
from stock_assistant.contracts.security import BearerTokenVerificationRequest
from stock_assistant.platform.identity import CognitoAuthorizationError, CognitoAuthorizationV1_1

_COOKIE: Final = "sma_v3_session"
_ISSUER: Final = "stock-assistant-local-workbench"
_DEFAULT: Final = "researcher-alpha"
_PERSONAS: Final = {
    _DEFAULT: "研究员甲",
    "researcher-beta": "研究员乙",
    "researcher-restricted": "受限研究员",
}
_BEARER = HTTPBearer(auto_error=False, scheme_name="V3Bearer")
_SESSION = APIKeyCookie(name=_COOKIE, auto_error=False, scheme_name="V3WorkbenchCookie")
_INIT_LOCK = Lock()


def _local(settings: Settings) -> bool:
    # Even partial OIDC configuration must never fall back to the demo identities.
    return (
        settings.app_env != "production"
        and settings.enable_v3_local_workbench
        and not settings.enable_r2_private_preview
        and not any(
            (
                settings.cognito_issuer,
                settings.cognito_client_id,
                settings.cognito_jwks_url,
                settings.cognito_jwks_proxy_url,
            )
        )
    )


def _require_local() -> None:
    if not _local(get_settings()):
        raise ApplicationError(ErrorCode.PERMISSION_DENIED, "LOCAL_WORKBENCH_DISABLED")


def intersect_permissions(snapshot: V3PermissionSet, current: V3PermissionSet) -> V3PermissionSet:
    """Intersect creation-time grants with live permissions for each protected operation."""
    return V3PermissionSet(
        schema_version="3.0",
        allow_raw_disclosure_text=(
            snapshot.allow_raw_disclosure_text and current.allow_raw_disclosure_text
        ),
        allow_external_model_export=(
            snapshot.allow_external_model_export and current.allow_external_model_export
        ),
        allow_governed_web=snapshot.allow_governed_web and current.allow_governed_web,
        enabled_plugin_ids=[
            item for item in snapshot.enabled_plugin_ids if item in current.enabled_plugin_ids
        ],
    )


def _local_grants(actor_id: str) -> V3PermissionSet:
    full = actor_id != "researcher-restricted"
    return V3PermissionSet(
        schema_version="3.0",
        allow_raw_disclosure_text=full,
        allow_external_model_export=full,
        allow_governed_web=full,
        enabled_plugin_ids=[item for item in PLUGIN_IDS if full or item != "governed-web"],
    )


class _IdentityState:
    def __init__(self) -> None:
        self.lock = Lock()
        self.signing_key = token_bytes(32)
        self.overrides: dict[str, V3PermissionSet] = {}
        self.authorizer: CognitoAuthorizationV1_1 | None = None
        self.replays: OrderedDict[
            tuple[str, str], tuple[str, V3PermissionSet | V3PersonaSwitchResult]
        ] = OrderedDict()

    def persona(self, actor: str, name: str, grants: V3PermissionSet) -> V3PersonaSummary:
        return V3PersonaSummary(
            schema_version="3.0",
            actor_id=actor,
            display_name=name,
            permissions=intersect_permissions(grants, self.overrides.get(actor, grants)),
        )

    def local_persona(self, actor: str) -> V3PersonaSummary:
        if actor not in _PERSONAS:
            raise ApplicationError(ErrorCode.NOT_FOUND, "PERSONA_NOT_FOUND")
        return self.persona(actor, _PERSONAS[actor], _local_grants(actor))

    def issue(self, actor: str, session: str) -> V3PersonaSwitchResult:
        persona = self.local_persona(actor)
        now = utc_now().replace(microsecond=0)
        expires = now + timedelta(hours=8)
        token = jwt.encode(
            {"sub": actor, "iss": _ISSUER, "iat": now, "exp": expires, "sid": session},
            self.signing_key,
            algorithm="HS256",
        )
        return V3PersonaSwitchResult(
            schema_version="3.0", persona=persona, access_token=token, expires_at=expires
        )

    def verify(self, token: str) -> tuple[str, str]:
        try:
            claims = jwt.decode(
                token,
                self.signing_key,
                algorithms=["HS256"],
                issuer=_ISSUER,
                options={"require": ["iss", "sub", "exp", "iat", "sid"]},
            )
        except jwt.InvalidTokenError as error:
            raise ApplicationError(ErrorCode.UNAUTHENTICATED, "AUTH_TOKEN_INVALID") from error
        actor, session = claims["sub"], claims["sid"]
        if not isinstance(actor, str) or actor not in _PERSONAS or not isinstance(session, str):
            raise ApplicationError(ErrorCode.UNAUTHENTICATED, "AUTH_TOKEN_INVALID")
        return actor, session

    def replay(
        self, key: tuple[str, str], body: str
    ) -> V3PermissionSet | V3PersonaSwitchResult | None:
        previous = self.replays.get(key)
        if previous is None:
            # Bound the in-memory replay cache in the single-process local workbench.
            if len(self.replays) >= 4096:
                self.replays.popitem(last=False)
            return None
        if previous[0] != body:
            raise ApplicationError(ErrorCode.IDEMPOTENCY_MISMATCH, "IDEMPOTENCY_MISMATCH")
        return previous[1]


def _state(request: Request) -> _IdentityState:
    with _INIT_LOCK:
        state: object = getattr(request.app.state, "v3_identity", None)
        if not isinstance(state, _IdentityState):
            state = _IdentityState()
            request.app.state.v3_identity = state
        return state


def _set_session(request: Request, response: Response, result: V3PersonaSwitchResult) -> None:
    response.set_cookie(
        _COOKIE,
        result.access_token,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        path="/api/v3",
        expires=result.expires_at,
    )


def list_personas(request: Request) -> list[V3PersonaSummary]:
    _require_local()
    state = _state(request)
    with state.lock:
        return [state.local_persona(actor) for actor in _PERSONAS]


def switch_persona(
    request: Request,
    response: Response,
    body: V3PersonaSwitchRequest,
    idempotency_key: str,
) -> V3PersonaSwitchResult:
    _require_local()
    state = _state(request)
    with state.lock:
        # The browser session survives a change of actor, including a retry after Set-Cookie.
        token = request.cookies.get(_COOKIE)
        if "authorization" in request.headers:
            scheme, _, token = request.headers["authorization"].partition(" ")
            if scheme.lower() != "bearer" or not token:
                raise ApplicationError(ErrorCode.UNAUTHENTICATED, "AUTH_TOKEN_INVALID")
        session = state.verify(token)[1] if token else token_urlsafe(24)
        key = (session, idempotency_key)
        fingerprint = body.model_dump_json()
        result = state.replay(key, fingerprint)
        if result is None:
            result = state.issue(body.actor_id, session)
            state.replays[key] = (fingerprint, result)
        assert isinstance(result, V3PersonaSwitchResult)
        _set_session(request, response, result)
        return result


def patch_permissions(
    request: Request,
    principal: V3PersonaSummary,
    body: V3PermissionPatchRequest,
    idempotency_key: str,
) -> V3PermissionSet:
    state = _state(request)
    actor = principal.actor_id
    grants = _local_grants(actor) if _local(get_settings()) else principal.permissions
    with state.lock:
        key = (actor, idempotency_key)
        fingerprint = body.model_dump_json(exclude_none=True)
        previous = state.replay(key, fingerprint)
        if previous is not None:
            assert isinstance(previous, V3PermissionSet)
            return previous
        current = state.persona(actor, principal.display_name, grants).permissions
        updated = V3PermissionSet.model_validate(
            current.model_dump() | body.model_dump(exclude_none=True)
        )
        if intersect_permissions(updated, grants) != updated:
            raise ApplicationError(ErrorCode.PERMISSION_DENIED, "PERMISSION_GRANT_DENIED")
        state.overrides[actor] = updated
        state.replays[key] = (fingerprint, updated)
        return updated


def _cognito(settings: Settings, state: _IdentityState) -> CognitoAuthorizationV1_1:
    if not (settings.cognito_issuer and settings.cognito_client_id and settings.cognito_jwks_url):
        raise ApplicationError(ErrorCode.DEPENDENCY_UNAVAILABLE, "V3_IDENTITY_NOT_CONFIGURED")
    if state.authorizer is None:
        proxy = settings.cognito_jwks_proxy_url
        try:
            state.authorizer = CognitoAuthorizationV1_1(
                issuer=str(settings.cognito_issuer).rstrip("/"),
                client_id=settings.cognito_client_id,
                jwks_url=str(settings.cognito_jwks_url),
                proxy_url=str(proxy) if proxy else None,
                username_claim=settings.cognito_username_claim,
            )
        except ValueError as error:
            raise ApplicationError(
                ErrorCode.DEPENDENCY_UNAVAILABLE, "V3_IDENTITY_MISCONFIGURED"
            ) from error
    return state.authorizer


async def _authenticate(
    request: Request,
    response: Response,
    bearer: Annotated[HTTPAuthorizationCredentials | None, Security(_BEARER)],
    cookie: Annotated[str | None, Security(_SESSION)],
) -> V3PersonaSummary:
    settings = get_settings()
    state = _state(request)
    if "authorization" in request.headers and bearer is None:
        raise ApplicationError(ErrorCode.UNAUTHENTICATED, "AUTH_TOKEN_INVALID")
    if _local(settings):
        token = bearer.credentials if bearer else cookie
        with state.lock:
            if token:
                actor, _ = state.verify(token)
                return state.local_persona(actor)
            if request.method == "GET" and request.url.path.endswith("/workbench-bootstrap"):
                result = state.issue(_DEFAULT, token_urlsafe(24))
                _set_session(request, response, result)
                return result.persona
            raise ApplicationError(ErrorCode.UNAUTHENTICATED, "AUTH_REQUIRED")

    authorizer = _cognito(settings, state)
    if not bearer:
        raise ApplicationError(ErrorCode.UNAUTHENTICATED, "AUTH_BEARER_REQUIRED")
    try:
        result_oidc = await authorizer.authenticate(
            BearerTokenVerificationRequest(
                schema_version="1.0",
                access_token=SecretStr(bearer.credentials),
                verified_at=utc_now(),
            )
        )
    except CognitoAuthorizationError as error:
        code = ErrorCode.DEPENDENCY_UNAVAILABLE if error.retryable else ErrorCode.UNAUTHENTICATED
        raise ApplicationError(code, error.reason_code, retryable=error.retryable) from error
    user = result_oidc.principal
    grants = V3PermissionSet(
        schema_version="3.0",
        allow_raw_disclosure_text="allow_raw_disclosure_text" in user.scopes,
        allow_external_model_export="allow_external_model_export" in user.scopes,
        allow_governed_web="allow_governed_web" in user.scopes,
        enabled_plugin_ids=[item for item in PLUGIN_IDS if f"plugin:{item}" in user.scopes],
    )
    with state.lock:
        return state.persona(user.principal_sha256, user.username, grants)


def grant_ceiling(principal: V3PersonaSummary) -> V3PermissionSet:
    return _local_grants(principal.actor_id) if _local(get_settings()) else principal.permissions


async def require_v3_principal(
    request: Request,
    response: Response,
    bearer: Annotated[HTTPAuthorizationCredentials | None, Security(_BEARER)],
    cookie: Annotated[str | None, Security(_SESSION)],
) -> V3PersonaSummary:
    from stock_assistant.platform.db.v3_access import current

    principal = await _authenticate(request, response, bearer, cookie)
    request.state.grant_ceiling = grant_ceiling(principal)
    if hasattr(request.app.state, "db_engine"):
        return await current(request.app.state.db_engine, principal)
    return principal


async def refresh_v3_principal(request: Request) -> V3PersonaSummary:
    """Reauthenticate a live event stream before each poll, including grant revocations."""
    return await require_v3_principal(
        request, Response(), await _BEARER(request), await _SESSION(request)
    )


V3PrincipalDependency = Annotated[V3PersonaSummary, Security(require_v3_principal)]
