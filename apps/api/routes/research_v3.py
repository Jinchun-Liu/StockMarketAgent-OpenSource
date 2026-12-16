"""Authenticated HTTP transport for the frozen research workbench interface."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, FastAPI, Header, Query, Request, Response, Security
from fastapi.responses import StreamingResponse
from fastapi.security import APIKeyHeader
from pydantic import AwareDatetime, PositiveInt

from apps.api import v3_identity
from apps.api.http import request_ids
from apps.api.routes.active_target import PROBLEM_DETAILS_SCHEMA
from apps.api.v3_identity import (
    V3PrincipalDependency,
    list_personas,
    patch_permissions,
    refresh_v3_principal,
    switch_persona,
)
from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.common.time import utc_now
from stock_assistant.config import get_settings
from stock_assistant.contracts import finance_v3 as f
from stock_assistant.contracts import research_v3 as v
from stock_assistant.contracts.api import ApiResponse, ResponseMeta
from stock_assistant.modules.research import v3_catalog
from stock_assistant.modules.research.v3_review import REPLAY_CUTOFFS, ReviewChange
from stock_assistant.modules.research.v3_workbench import preflight as check_conflicts
from stock_assistant.modules.research.v3_workbench import resolved_request
from stock_assistant.ports.research_v3 import ResearchWorkbenchV3Port

_PROBLEMS = {
    401: "UNAUTHENTICATED",
    403: "PERMISSION_DENIED / RIGHTS_BLOCKED",
    404: "NOT_FOUND",
    409: "CONFLICT / IDEMPOTENCY_MISMATCH / VERSION_CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    422: "VALIDATION_ERROR / UNPROCESSABLE",
    429: "QUOTA_EXCEEDED / BUDGET_EXHAUSTED / RATE_LIMITED",
    503: "DEPENDENCY_UNAVAILABLE",
}
router = APIRouter(
    tags=["research-v3"],
    responses={
        status: {
            "description": description,
            "content": {
                "application/problem+json": {
                    "schema": {"$ref": "#/components/schemas/ProblemDetails"}
                }
            },
        }
        for status, description in _PROBLEMS.items()
    },
)
IdempotencyKey = Annotated[
    str, Header(alias="Idempotency-Key", min_length=1, max_length=256, pattern=r"^\S+$")
]
AdminKey = Annotated[str, Security(APIKeyHeader(name="X-V3-Admin-Key", scheme_name="V3AdminKey"))]


def install_problem_schema(application: FastAPI) -> None:
    """Publish one shared RFC 9457 schema without introducing a JSON fallback media type."""
    original = application.openapi

    def openapi() -> dict[str, Any]:
        document = original()
        document["components"]["schemas"]["ProblemDetails"] = PROBLEM_DETAILS_SCHEMA
        paths = document["paths"]
        listing = paths["/api/v3/hypotheses"]["get"]["responses"]["200"]["content"]
        listing[CALIBRATION] = paths[
            "/api/v3/research-sessions/{session_id}/results/{version}/analyses"
        ]["get"]["responses"]["200"]["content"]["application/json"]
        return document

    application.openapi = openapi  # type: ignore[method-assign]


def bind_workbench(application: FastAPI, service: ResearchWorkbenchV3Port) -> None:
    application.state.research_v3 = service


def _service(request: Request) -> ResearchWorkbenchV3Port:
    service: ResearchWorkbenchV3Port | None = getattr(request.app.state, "research_v3", None)
    if service is None:
        raise ApplicationError(
            ErrorCode.DEPENDENCY_UNAVAILABLE, "RESEARCH_WORKBENCH_UNAVAILABLE", retryable=True
        )
    return service


def _call[T](
    request: Request,
    principal: v.V3PersonaSummary,
    payload: T,
    key: str | None = None,
    binding: UUID | None = None,
) -> v.ResearchCallV3[T]:
    request_id, correlation_id = request_ids(request)
    return v.ResearchCallV3(
        schema_version="3.0",
        principal=principal,
        request_id=request_id,
        correlation_id=correlation_id,
        idempotency_key=key,
        lab_binding_id=binding,
        payload=payload,
    )


def _response[T](request: Request, data: T, as_of: datetime | None = None) -> ApiResponse[T]:
    request_id, correlation_id = request_ids(request)
    return ApiResponse(
        data=data,
        meta=ResponseMeta(
            request_id=request_id, correlation_id=correlation_id, as_of=as_of or utc_now()
        ),
    )


@router.get("/auth/status", response_model=ApiResponse[v.AuthStatusV3])
async def auth_status(request: Request) -> ApiResponse[v.AuthStatusV3]:
    return _response(request, await v3_identity.status(request))


@router.post("/auth/login", response_model=ApiResponse[v.AuthStatusV3])
async def auth_login(
    request: Request,
    response: Response,
    body: v.AuthLoginRequestV3,
    idempotency_key: IdempotencyKey,
) -> ApiResponse[v.AuthStatusV3]:
    return _response(request, await v3_identity.login(request, response, body, idempotency_key))


@router.post("/auth/logout", response_model=ApiResponse[v.AuthStatusV3])
async def auth_logout(
    request: Request, response: Response, idempotency_key: IdempotencyKey
) -> ApiResponse[v.AuthStatusV3]:
    return _response(request, await v3_identity.logout(request, response))


@router.post("/auth/admin/keys", response_model=ApiResponse[v.AdminKeyOperationResultV3])
async def admin_keys(
    request: Request,
    body: v.AdminKeyOperationRequestV3,
    idempotency_key: IdempotencyKey,
    master: AdminKey,
) -> ApiResponse[v.AdminKeyOperationResultV3]:
    return _response(request, await v3_identity.admin_keys(request, body, master, idempotency_key))


@router.get("/session-personas", response_model=ApiResponse[list[v.V3PersonaSummary]])
def personas(request: Request) -> ApiResponse[list[v.V3PersonaSummary]]:
    return _response(request, list_personas(request))


@router.post("/session-personas/switch", response_model=ApiResponse[v.V3PersonaSwitchResult])
def switch(
    request: Request,
    response: Response,
    body: v.V3PersonaSwitchRequest,
    idempotency_key: IdempotencyKey,
) -> ApiResponse[v.V3PersonaSwitchResult]:
    response.headers["Cache-Control"] = "no-store"
    return _response(request, switch_persona(request, response, body, idempotency_key))


@router.patch("/permissions", response_model=ApiResponse[v.V3PermissionSet])
async def permissions(
    request: Request,
    principal: V3PrincipalDependency,
    body: v.V3PermissionPatchRequest,
    idempotency_key: IdempotencyKey,
) -> ApiResponse[v.V3PermissionSet]:
    if hasattr(request.app.state, "db_engine"):
        from stock_assistant.platform.db.v3_access import change_permissions

        return _response(
            request,
            await change_permissions(
                request.app.state.db_engine,
                principal,
                request.state.grant_ceiling,
                body,
                idempotency_key,
            ),
        )
    return _response(request, patch_permissions(request, principal, body, idempotency_key))


async def _event_page(
    request: Request, principal: v.V3PersonaSummary, query: v.SessionEventsQueryV3
) -> v.RunEventPageV3:
    page = await _service(request).events(_call(request, principal, query))
    if any(event.session_id != query.session_id for event in page.items):
        raise ApplicationError(ErrorCode.NOT_FOUND, "SESSION_NOT_FOUND")
    if page.last_seq < query.after or any(event.seq <= query.after for event in page.items):
        raise ApplicationError(ErrorCode.VERSION_CONFLICT, "INVALID_EVENT_CURSOR")
    return page


async def _stream(
    request: Request,
    principal: v.V3PersonaSummary,
    query: v.SessionEventsQueryV3,
    page: v.RunEventPageV3,
) -> AsyncIterator[str]:
    while not await request.is_disconnected():
        for item in page.items:
            try:
                if await refresh_v3_principal(request) != principal:
                    return
            except ApplicationError:
                return
            yield f"id: {item.seq}\ndata: {item.model_dump_json()}\n\n"
        if page.items and page.items[-1].execution_status in {"succeeded", "cancelled", "failed"}:
            return
        if not page.has_more:
            yield ": ping\n\n"
            await asyncio.sleep(2)
        query = query.model_copy(update={"after": page.last_seq})
        try:
            if await refresh_v3_principal(request) != principal:
                return
            page = await _event_page(request, principal, query)
        except ApplicationError:
            # Headers have already been sent. End the stream on revocation or deletion.
            return


@router.get("/workbench-bootstrap", response_model=ApiResponse[v.WorkbenchBootstrapV3])
async def bootstrap(
    request: Request, principal: V3PrincipalDependency
) -> ApiResponse[v.WorkbenchBootstrapV3]:
    payload = v.V3Contract(schema_version="3.0")
    if getattr(request.app.state, "research_v3", None) is None:
        data = v3_catalog.bootstrap(principal)
        return _response(request, data)
    data = await _service(request).bootstrap(_call(request, principal, payload))
    return _response(request, data)


@router.get("/instruments/resolve", response_model=ApiResponse[v.InputResolutionResultV3])
async def resolve(
    request: Request,
    principal: V3PrincipalDependency,
    q: Annotated[str, Query(min_length=1, pattern=r"\S")],
    as_of: AwareDatetime | None = None,
) -> ApiResponse[v.InputResolutionResultV3]:
    payload = v.ResolveQueryV3(schema_version="3.0", q=q, as_of=as_of or utc_now())
    if "instrument-directory" not in principal.permissions.enabled_plugin_ids:
        raise ApplicationError(ErrorCode.PERMISSION_DENIED, "DIRECTORY_PLUGIN_DISABLED")
    if getattr(request.app.state, "research_v3", None) is None:
        data = v3_catalog.resolve(payload)
        return _response(request, data, data.as_of)
    data = await _service(request).resolve(_call(request, principal, payload))
    return _response(request, data, data.as_of)


@router.get("/methods", response_model=ApiResponse[v.MethodCatalogV3])
async def methods(
    request: Request, principal: V3PrincipalDependency
) -> ApiResponse[v.MethodCatalogV3]:
    payload = v.V3Contract(schema_version="3.0")
    if getattr(request.app.state, "research_v3", None) is None:
        data = v3_catalog.methods()
        return _response(request, data)
    data = await _service(request).methods(_call(request, principal, payload))
    return _response(request, data)


@router.get("/templates", response_model=ApiResponse[v.ResearchTemplatePageV3])
async def list_templates(
    request: Request,
    principal: V3PrincipalDependency,
    cursor: v.Ref | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> ApiResponse[v.ResearchTemplatePageV3]:
    payload = v.PageQueryV3(schema_version="3.0", cursor=cursor, limit=limit)
    data = await _service(request).list_templates(_call(request, principal, payload))
    return _response(request, data)


@router.post("/templates", response_model=ApiResponse[v.ResearchTemplateV3], status_code=201)
async def create_template(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    body: v.ResearchTemplateUpsertV3,
) -> ApiResponse[v.ResearchTemplateV3]:
    data = await _service(request).create_template(_call(request, principal, body, idempotency_key))
    return _response(request, data)


@router.put("/templates/{template_id}", response_model=ApiResponse[v.ResearchTemplateV3])
async def update_template(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    body: v.ResearchTemplateUpsertV3,
    template_id: UUID,
) -> ApiResponse[v.ResearchTemplateV3]:
    payload = v.ResourceChangeV3[v.ResearchTemplateUpsertV3](
        schema_version="3.0", resource_id=template_id, body=body
    )
    data = await _service(request).update_template(
        _call(request, principal, payload, idempotency_key)
    )
    return _response(request, data)


@router.delete("/templates/{template_id}", response_model=ApiResponse[v.DeletedResourceV3])
async def delete_template(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    template_id: UUID,
) -> ApiResponse[v.DeletedResourceV3]:
    payload = v.ResourceQueryV3(schema_version="3.0", resource_id=template_id)
    data = await _service(request).delete_template(
        _call(request, principal, payload, idempotency_key)
    )
    return _response(request, data)


@router.get("/plugins", response_model=ApiResponse[v.PluginCatalogV3])
async def plugins(
    request: Request, principal: V3PrincipalDependency
) -> ApiResponse[v.PluginCatalogV3]:
    payload = v.V3Contract(schema_version="3.0")
    if getattr(request.app.state, "research_v3", None) is None:
        data = v3_catalog.plugins(principal)
        return _response(request, data)
    data = await _service(request).plugins(_call(request, principal, payload))
    return _response(request, data)


@router.patch("/plugins/{plugin_id}", response_model=ApiResponse[v.PluginStatusV3])
async def patch_plugin(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    body: v.PluginPatchRequestV3,
    plugin_id: v.PluginIdV3,
) -> ApiResponse[v.PluginStatusV3]:
    payload = v.PluginChangeV3(schema_version="3.0", plugin_id=plugin_id, body=body)
    if hasattr(request.app.state, "db_engine"):
        from stock_assistant.platform.db.v3_access import change_permissions

        updated = await change_permissions(
            request.app.state.db_engine,
            principal,
            request.state.grant_ceiling,
            payload,
            idempotency_key,
        )
        catalog = v3_catalog.plugins(principal.model_copy(update={"permissions": updated}))
        return _response(
            request, next(item for item in catalog.items if item.plugin_id == plugin_id)
        )
    data = await _service(request).patch_plugin(_call(request, principal, payload, idempotency_key))
    return _response(request, data)


@router.get("/budgets", response_model=ApiResponse[v.BudgetUsageSummaryV3])
async def get_budget(
    request: Request, principal: V3PrincipalDependency
) -> ApiResponse[v.BudgetUsageSummaryV3]:
    payload = v.V3Contract(schema_version="3.0")
    data = await _service(request).get_budget(_call(request, principal, payload))
    return _response(request, data)


@router.put("/budgets", response_model=ApiResponse[v.BudgetUsageSummaryV3])
async def set_budget(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    body: v.BudgetTierCapsV3,
) -> ApiResponse[v.BudgetUsageSummaryV3]:
    data = await _service(request).set_budget(_call(request, principal, body, idempotency_key))
    return _response(request, data)


@router.get("/storage-ledger", response_model=ApiResponse[v.StorageDeduplicationLedgerV3])
async def storage(
    request: Request, principal: V3PrincipalDependency
) -> ApiResponse[v.StorageDeduplicationLedgerV3]:
    payload = v.V3Contract(schema_version="3.0")
    data = await _service(request).storage(_call(request, principal, payload))
    return _response(request, data)


@router.post("/materials", response_model=ApiResponse[v.UserMaterialV3], status_code=201)
async def upload_material(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    body: v.MaterialUploadRequestV3,
) -> ApiResponse[v.UserMaterialV3]:
    data = await _service(request).upload_material(_call(request, principal, body, idempotency_key))
    return _response(request, data)


@router.get("/materials", response_model=ApiResponse[v.MaterialListV3])
async def list_materials(
    request: Request,
    principal: V3PrincipalDependency,
    cursor: v.Ref | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> ApiResponse[v.MaterialListV3]:
    payload = v.PageQueryV3(schema_version="3.0", cursor=cursor, limit=limit)
    data = await _service(request).list_materials(_call(request, principal, payload))
    return _response(request, data)


@router.get("/materials/{material_id}", response_model=ApiResponse[v.UserMaterialV3])
async def get_material(
    request: Request, principal: V3PrincipalDependency, material_id: UUID
) -> ApiResponse[v.UserMaterialV3]:
    payload = v.ResourceQueryV3(schema_version="3.0", resource_id=material_id)
    data = await _service(request).get_material(_call(request, principal, payload))
    return _response(request, data)


@router.delete("/materials/{material_id}", response_model=ApiResponse[v.DeletedResourceV3])
async def delete_material(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    material_id: UUID,
) -> ApiResponse[v.DeletedResourceV3]:
    payload = v.ResourceQueryV3(schema_version="3.0", resource_id=material_id)
    data = await _service(request).delete_material(
        _call(request, principal, payload, idempotency_key)
    )
    return _response(request, data)


@router.post("/transcriptions", response_model=ApiResponse[v.TranscriptionResultV3])
async def transcribe(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    body: v.TranscriptionRequestV3,
) -> ApiResponse[v.TranscriptionResultV3]:
    data = await _service(request).transcribe(_call(request, principal, body, idempotency_key))
    return _response(request, data)


@router.post(
    "/research-sessions/preflight", response_model=ApiResponse[v.ResearchPreflightResultV3]
)
async def preflight(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    body: v.ResearchRequestCreateV3,
    lab_binding_id: UUID | None = None,
) -> ApiResponse[v.ResearchPreflightResultV3]:
    if getattr(request.app.state, "research_v3", None) is None:
        if lab_binding_id:
            raise ApplicationError(ErrorCode.DEPENDENCY_UNAVAILABLE, "BINDING_STORE_REQUIRED")
        data = check_conflicts(body)
        return _response(request, data, body.as_of)
    data = await _service(request).preflight(
        _call(request, principal, body, idempotency_key, lab_binding_id)
    )
    return _response(request, data, body.as_of)


@router.post(
    "/research-sessions", response_model=ApiResponse[v.ResearchSessionAcceptedV3], status_code=202
)
async def create_session(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    body: v.ResearchRequestCreateV3,
    lab_binding_id: UUID | None = None,
) -> ApiResponse[v.ResearchSessionAcceptedV3]:
    body = resolved_request(body)
    data = await _service(request).create_session(
        _call(request, principal, body, idempotency_key, lab_binding_id)
    )
    return _response(request, data, body.as_of)


@router.get("/research-sessions", response_model=ApiResponse[v.ResearchSessionPageV3])
async def list_sessions(
    request: Request,
    principal: V3PrincipalDependency,
    cursor: v.Ref | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> ApiResponse[v.ResearchSessionPageV3]:
    payload = v.PageQueryV3(schema_version="3.0", cursor=cursor, limit=limit)
    data = await _service(request).list_sessions(_call(request, principal, payload))
    return _response(request, data)


@router.get("/research-sessions/{session_id}", response_model=ApiResponse[v.ResearchSessionViewV3])
async def get_session(
    request: Request, principal: V3PrincipalDependency, session_id: UUID
) -> ApiResponse[v.ResearchSessionViewV3]:
    payload = v.SessionQueryV3(schema_version="3.0", session_id=session_id)
    data = await _service(request).get_session(_call(request, principal, payload))
    return _response(request, data, data.as_of)


@router.get(
    "/research-sessions/{session_id}/events",
    response_model=ApiResponse[v.RunEventPageV3],
    responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
)
async def events(
    request: Request,
    principal: V3PrincipalDependency,
    session_id: UUID,
    after: Annotated[int, Query(ge=0)] = 0,
    stream: bool | None = None,
) -> ApiResponse[v.RunEventPageV3] | StreamingResponse:
    payload = v.SessionEventsQueryV3(schema_version="3.0", session_id=session_id, after=after)
    data = await _event_page(request, principal, payload)
    if stream is True or (
        stream is None and "text/event-stream" in request.headers.get("accept", "")
    ):
        return StreamingResponse(
            _stream(request, principal, payload, data),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
    return _response(request, data)


@router.post(
    "/research-sessions/{session_id}/operations",
    response_model=ApiResponse[v.SessionOperationResultV3],
)
async def operate_session(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    body: v.SessionOperationRequestV3,
    session_id: UUID,
) -> ApiResponse[v.SessionOperationResultV3]:
    payload = v.ResourceChangeV3[v.SessionOperationRequestV3](
        schema_version="3.0", resource_id=session_id, body=body
    )
    data = await _service(request).operate_session(
        _call(request, principal, payload, idempotency_key)
    )
    return _response(request, data)


@router.get(
    "/research-sessions/{session_id}/results/{version}",
    response_model=ApiResponse[v.ReportVersionV3],
)
async def report(
    request: Request,
    response: Response,
    principal: V3PrincipalDependency,
    session_id: UUID,
    version: PositiveInt | Literal["latest"],
) -> ApiResponse[v.ReportVersionV3]:
    response.headers["Cache-Control"] = "private, no-store"
    payload = v.ReportQueryV3(schema_version="3.0", session_id=session_id, version=version)
    data = await _service(request).report(_call(request, principal, payload))
    return _response(request, data, data.as_of)


@router.get(
    "/research-sessions/{session_id}/evidence/{evidence_id}",
    response_model=ApiResponse[v.EvidenceDrilldownV3],
)
async def evidence(
    request: Request,
    principal: V3PrincipalDependency,
    session_id: UUID,
    evidence_id: v.Ref,
    response: Response,
    version: PositiveInt | None = None,
) -> ApiResponse[v.EvidenceDrilldownV3]:
    response.headers["Cache-Control"] = "private, no-store"
    payload = v.EvidenceQueryV3(
        version=version, schema_version="3.0", session_id=session_id, evidence_id=evidence_id
    )
    data = await _service(request).evidence(_call(request, principal, payload))
    if data.evidence_id != evidence_id:
        raise ApplicationError(ErrorCode.NOT_FOUND, "EVIDENCE_NOT_FOUND")
    current = await refresh_v3_principal(request)
    if not (
        principal.permissions.allow_raw_disclosure_text
        and current.permissions.allow_raw_disclosure_text
    ):
        data = data.model_copy(
            update={
                "redacted": True,
                "redaction_reason": "RAW_DISCLOSURE_ACCESS_DENIED",
                "excerpt": None,
                "table_preview": None,
            }
        )
    return _response(request, data, data.as_of)


@router.post(
    "/research-sessions/{session_id}/questions",
    response_model=ApiResponse[v.FollowUpQuestionResultV3],
)
async def follow_up(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    body: v.FollowUpQuestionRequestV3,
    session_id: UUID,
) -> ApiResponse[v.FollowUpQuestionResultV3]:
    payload = v.ResourceChangeV3[v.FollowUpQuestionRequestV3](
        schema_version="3.0", resource_id=session_id, body=body
    )
    data = await _service(request).follow_up(_call(request, principal, payload, idempotency_key))
    return _response(request, data)


@router.get(
    "/research-sessions/{session_id}/versions/compare",
    response_model=ApiResponse[v.ReportVersionComparisonV3],
)
async def compare(
    request: Request,
    principal: V3PrincipalDependency,
    session_id: UUID,
    base: PositiveInt,
    target: PositiveInt,
) -> ApiResponse[v.ReportVersionComparisonV3]:
    payload = v.ComparisonQueryV3(
        schema_version="3.0", session_id=session_id, base=base, target=target
    )
    data = await _service(request).compare(_call(request, principal, payload))
    return _response(request, data)


@router.post(
    "/research-sessions/{session_id}/exports", response_model=ApiResponse[v.ExportResultV3]
)
async def export_report(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    body: v.ExportRequestV3,
    session_id: UUID,
) -> ApiResponse[v.ExportResultV3]:
    payload = v.ResourceChangeV3[v.ExportRequestV3](
        schema_version="3.0", resource_id=session_id, body=body
    )
    data = await _service(request).export_report(
        _call(request, principal, payload, idempotency_key)
    )
    return _response(request, data, data.as_of)


@router.get(
    "/research-sessions/{session_id}/exports/{export_id}/download",
    response_model=bytes,
    response_class=Response,
    responses={
        200: {"content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}}
    },
)
async def download(
    request: Request, principal: V3PrincipalDependency, session_id: UUID, export_id: UUID
) -> Response:
    payload = v.DownloadQueryV3(schema_version="3.0", session_id=session_id, export_id=export_id)
    data = await _service(request).download(_call(request, principal, payload))
    return Response(
        base64.b64decode(data.content_base64, validate=True),
        media_type="application/pdf",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/hypotheses", response_model=ApiResponse[v.HypothesisCardV3], status_code=201)
async def create_hypothesis(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    body: v.HypothesisCreateRequestV3,
) -> ApiResponse[v.HypothesisCardV3]:
    data = await _service(request).create_hypothesis(
        _call(request, principal, body, idempotency_key)
    )
    return _response(request, data)


CALIBRATION = "application/vnd.stockassistant.calibration.v3.1+json"


@router.get("/hypotheses", response_model=ApiResponse[v.HypothesisPageV3])
async def list_hypotheses(
    request: Request,
    response: Response,
    principal: V3PrincipalDependency,
    cursor: v.Ref | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    view: v.HypothesisViewStatusV3 | None = None,
    cohort: v.DataAuthenticityLabelV3 = "synthetic_demo",
) -> ApiResponse[v.HypothesisPageV3] | Response:
    response.headers["Vary"] = "Accept"
    if any(
        item.strip().split(";")[0].lower() == CALIBRATION
        and "q=0" not in item.replace(" ", "").split(";")[1:]
        for item in request.headers.get("accept", "").split(",")
    ):
        if cursor or "limit" in request.query_params:
            raise ApplicationError(ErrorCode.VALIDATION_ERROR, "CALIBRATION_NOT_PAGED")
        query = v.HypothesisQueryV3(schema_version="3.0", view=view, cohort=cohort)
        page = await _service(request).calibration(_call(request, principal, query))
        return Response(
            _response(request, page, page.as_of).model_dump_json(),
            media_type=CALIBRATION,
            headers={"Vary": "Accept", "Cache-Control": "private, no-store"},
        )
    payload = v.HypothesisQueryV3(schema_version="3.0", cursor=cursor, limit=limit, view=view)
    data = await _service(request).list_hypotheses(_call(request, principal, payload))
    return _response(request, data)


@router.get("/hypotheses/{hypothesis_id}", response_model=ApiResponse[v.HypothesisCardV3])
async def get_hypothesis(
    request: Request, principal: V3PrincipalDependency, hypothesis_id: UUID
) -> ApiResponse[v.HypothesisCardV3]:
    payload = v.ResourceQueryV3(schema_version="3.0", resource_id=hypothesis_id)
    data = await _service(request).get_hypothesis(_call(request, principal, payload))
    return _response(request, data)


@router.post(
    "/hypotheses/{hypothesis_id}/reviews", response_model=ApiResponse[v.HypothesisReviewRecordV3]
)
async def review_hypothesis(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    body: v.HypothesisReviewTriggerRequestV3,
    hypothesis_id: UUID,
) -> ApiResponse[v.HypothesisReviewRecordV3]:
    replay = request.headers.get("X-V3-Synthetic-Replay")
    if replay is not None:
        if get_settings().app_env == "production":
            raise ApplicationError(ErrorCode.PERMISSION_DENIED, "SYNTHETIC_REPLAY_DISABLED")
        if replay not in REPLAY_CUTOFFS:
            raise ApplicationError(ErrorCode.UNPROCESSABLE, "UNKNOWN_SYNTHETIC_SCENARIO")
    payload = ReviewChange(
        schema_version="3.0", resource_id=hypothesis_id, body=body, synthetic_replay=replay
    )
    data = await _service(request).review_hypothesis(
        _call(request, principal, payload, idempotency_key)
    )
    return _response(request, data)


@router.post("/hypotheses/{hypothesis_id}/stop", response_model=ApiResponse[v.HypothesisCardV3])
async def stop_hypothesis(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    hypothesis_id: UUID,
) -> ApiResponse[v.HypothesisCardV3]:
    payload = v.ResourceQueryV3(schema_version="3.0", resource_id=hypothesis_id)
    data = await _service(request).stop_hypothesis(
        _call(request, principal, payload, idempotency_key)
    )
    return _response(request, data)


@router.delete("/hypotheses/{hypothesis_id}", response_model=ApiResponse[v.DeletedResourceV3])
async def delete_hypothesis(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    hypothesis_id: UUID,
) -> ApiResponse[v.DeletedResourceV3]:
    payload = v.ResourceQueryV3(schema_version="3.0", resource_id=hypothesis_id)
    data = await _service(request).delete_hypothesis(
        _call(request, principal, payload, idempotency_key)
    )
    return _response(request, data)


@router.get("/lessons", response_model=ApiResponse[v.LessonPageV3])
async def list_lessons(
    request: Request,
    principal: V3PrincipalDependency,
    cursor: v.Ref | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> ApiResponse[v.LessonPageV3]:
    payload = v.PageQueryV3(schema_version="3.0", cursor=cursor, limit=limit)
    data = await _service(request).list_lessons(_call(request, principal, payload))
    return _response(request, data)


@router.post(
    "/lessons/{lesson_id}/evaluate", response_model=ApiResponse[v.LessonEvaluationReceiptV3]
)
async def evaluate_lesson(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    lesson_id: UUID,
) -> ApiResponse[v.LessonEvaluationReceiptV3]:
    payload = v.ResourceQueryV3(schema_version="3.0", resource_id=lesson_id)
    data = await _service(request).evaluate_lesson(
        _call(request, principal, payload, idempotency_key)
    )
    return _response(request, data)


@router.post("/lessons/{lesson_id}/toggle", response_model=ApiResponse[v.LessonCandidateV3])
async def toggle_lesson(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    body: v.LessonToggleRequestV3,
    lesson_id: UUID,
) -> ApiResponse[v.LessonCandidateV3]:
    payload = v.ResourceChangeV3[v.LessonToggleRequestV3](
        schema_version="3.0", resource_id=lesson_id, body=body
    )
    data = await _service(request).toggle_lesson(
        _call(request, principal, payload, idempotency_key)
    )
    return _response(request, data)


@router.get(
    "/research-sessions/{session_id}/deletion-preview",
    response_model=ApiResponse[v.SessionDeletionPreviewV3],
)
async def deletion_preview(
    request: Request, principal: V3PrincipalDependency, session_id: UUID, response: Response
) -> ApiResponse[v.SessionDeletionPreviewV3]:
    payload = v.SessionQueryV3(schema_version="3.0", session_id=session_id)
    data = await _service(request).deletion_preview(_call(request, principal, payload))
    response.headers["X-V3-Linked-Hypothesis-Count"] = str(
        getattr(data, "linked_count", len(data.linked_hypotheses))
    )
    return _response(request, data)


@router.delete(
    "/research-sessions/{session_id}", response_model=ApiResponse[v.SessionDeleteResultV3]
)
async def delete_session(
    request: Request,
    principal: V3PrincipalDependency,
    idempotency_key: IdempotencyKey,
    session_id: UUID,
    delete_hypotheses: bool,
) -> ApiResponse[v.SessionDeleteResultV3]:
    payload = v.SessionDeleteQueryV3(
        schema_version="3.0", session_id=session_id, delete_hypotheses=delete_hypotheses
    )
    data = await _service(request).delete_session(
        _call(request, principal, payload, idempotency_key)
    )
    return _response(request, data)


@router.get(
    "/research-sessions/{session_id}/results/{version}/analyses",
    response_model=ApiResponse[f.AnalysisPageV3],
)
async def analyses(
    request: Request,
    response: Response,
    principal: V3PrincipalDependency,
    session_id: UUID,
    version: PositiveInt,
    view: f.AnalysisViewV3,
    window: f.WindowV3 | None = None,
    ref: v.Ref | None = None,
    cursor: f.CursorV3 | None = None,
) -> ApiResponse[f.AnalysisPageV3]:
    query = f.AnalysisQueryV3(
        schema_version="3.1",
        session_id=session_id,
        version=version,
        view=view,
        window=window,
        ref=ref,
        cursor=cursor,
    )
    try:
        query.normalized_window()
    except ValueError as exc:
        raise ApplicationError(ErrorCode.VALIDATION_ERROR, "INVALID_ANALYSIS_SCOPE") from exc
    data = await _service(request).analyses(_call(request, principal, query))
    if data.session_id != session_id or data.version != version or data.view != view:
        raise ApplicationError(ErrorCode.NOT_FOUND, "ANALYSIS_NOT_FOUND")
    response.headers["Cache-Control"] = "private, no-store"
    return _response(request, data, data.as_of)


@router.post(
    "/materials/{material_id}/analysis-preview", response_model=ApiResponse[f.AnalysisPageV3]
)
async def analysis_preview(
    request: Request,
    response: Response,
    principal: V3PrincipalDependency,
    material_id: UUID,
    idempotency_key: IdempotencyKey,
    body: f.LabPreviewV3,
) -> ApiResponse[f.AnalysisPageV3]:
    query = f.PreviewQueryV3(schema_version="3.1", material_id=material_id, body=body)
    data = await _service(request).analysis_preview(
        _call(request, principal, query, idempotency_key)
    )
    response.headers["Cache-Control"] = "private, no-store"
    return _response(request, data, data.as_of)
