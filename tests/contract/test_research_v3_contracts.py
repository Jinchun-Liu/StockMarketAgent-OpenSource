"""N01 wire boundaries, generated HTTP parity and offline evidence invariants."""

import base64
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from apps.api import v3_identity
from apps.api.main import app
from fastapi.testclient import TestClient
from pydantic import ValidationError

from stock_assistant.config import Settings
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_corpus import load_benchmark, load_disclosures
from stock_assistant.ports.research_v3 import ResearchWorkbenchV3Port

V = {"schema_version": "3.0"}
NOW = "2026-10-29T07:00:00Z"
PREFIX = "/api/v3"
KEY = {"Idempotency-Key": "contract-replay"}
ROUTES = (
    "GET /auth/status 200 - AuthStatusV3",
    "POST /auth/login 200 AuthLoginRequestV3 AuthStatusV3",
    "POST /auth/logout 200 - AuthStatusV3",
    "POST /auth/admin/keys 200 AdminKeyOperationRequestV3 AdminKeyOperationResultV3",
    "GET /workbench-bootstrap 200 - WorkbenchBootstrapV3",
    "POST /materials/{material_id}/analysis-preview 200 LabPreviewV3 AnalysisPageV3",
    "GET /research-sessions/{session_id}/results/{version}/analyses 200 - AnalysisPageV3",
    "GET /instruments/resolve 200 - InputResolutionResultV3",
    "GET /methods 200 - MethodCatalogV3",
    "GET /templates 200 - ResearchTemplatePageV3",
    "POST /templates 201 ResearchTemplateUpsertV3 ResearchTemplateV3",
    "PUT /templates/{template_id} 200 ResearchTemplateUpsertV3 ResearchTemplateV3",
    "DELETE /templates/{template_id} 200 - DeletedResourceV3",
    "GET /plugins 200 - PluginCatalogV3",
    "PATCH /plugins/{plugin_id} 200 PluginPatchRequestV3 PluginStatusV3",
    "GET /budgets 200 - BudgetUsageSummaryV3",
    "PUT /budgets 200 BudgetTierCapsV3 BudgetUsageSummaryV3",
    "GET /storage-ledger 200 - StorageDeduplicationLedgerV3",
    "POST /materials 201 MaterialUploadRequestV3 UserMaterialV3",
    "GET /materials 200 - MaterialListV3",
    "GET /materials/{material_id} 200 - UserMaterialV3",
    "DELETE /materials/{material_id} 200 - DeletedResourceV3",
    "POST /transcriptions 200 TranscriptionRequestV3 TranscriptionResultV3",
    "POST /research-sessions/preflight 200 ResearchRequestCreateV3 ResearchPreflightResultV3",
    "POST /research-sessions 202 ResearchRequestCreateV3 ResearchSessionAcceptedV3",
    "GET /research-sessions 200 - ResearchSessionPageV3",
    "GET /research-sessions/{session_id} 200 - ResearchSessionViewV3",
    "GET /research-sessions/{session_id}/events 200 - RunEventPageV3",
    (
        "POST /research-sessions/{session_id}/operations 200 "
        "SessionOperationRequestV3 SessionOperationResultV3"
    ),
    "GET /research-sessions/{session_id}/results/{version} 200 - ReportVersionV3",
    "GET /research-sessions/{session_id}/evidence/{evidence_id} 200 - EvidenceDrilldownV3",
    (
        "POST /research-sessions/{session_id}/questions 200 "
        "FollowUpQuestionRequestV3 FollowUpQuestionResultV3"
    ),
    "GET /research-sessions/{session_id}/versions/compare 200 - ReportVersionComparisonV3",
    "POST /research-sessions/{session_id}/exports 200 ExportRequestV3 ExportResultV3",
    "GET /research-sessions/{session_id}/exports/{export_id}/download 200 - PdfDocumentV3",
    "POST /hypotheses 201 HypothesisCreateRequestV3 HypothesisCardV3",
    "GET /hypotheses 200 - HypothesisPageV3",
    "GET /hypotheses/{hypothesis_id} 200 - HypothesisCardV3",
    (
        "POST /hypotheses/{hypothesis_id}/reviews 200 "
        "HypothesisReviewTriggerRequestV3 HypothesisReviewRecordV3"
    ),
    "POST /hypotheses/{hypothesis_id}/stop 200 - HypothesisCardV3",
    "DELETE /hypotheses/{hypothesis_id} 200 - DeletedResourceV3",
    "GET /lessons 200 - LessonPageV3",
    "POST /lessons/{lesson_id}/evaluate 200 - LessonEvaluationReceiptV3",
    "POST /lessons/{lesson_id}/toggle 200 LessonToggleRequestV3 LessonCandidateV3",
    "GET /research-sessions/{session_id}/deletion-preview 200 - SessionDeletionPreviewV3",
    "DELETE /research-sessions/{session_id} 200 - SessionDeleteResultV3",
    "GET /session-personas 200 - V3PersonaSummary",
    "POST /session-personas/switch 200 V3PersonaSwitchRequest V3PersonaSwitchResult",
    "PATCH /permissions 200 V3PermissionPatchRequest V3PermissionSet",
)


def test_frozen_surface_matches_http_snapshot_and_runtime() -> None:
    published = json.loads(Path("schemas/http/openapi.v1.json").read_bytes())
    runtime = app.openapi()
    actual = {
        (m.upper(), p.removeprefix(PREFIX))
        for p, path in published["paths"].items()
        if p.startswith(PREFIX + "/")
        for m in path
    }
    assert len(actual) == len(ROUTES) == 49
    for row in ROUTES:
        method, path, status, body, result = row.split()
        assert (method, path) in actual
        operation = published["paths"][PREFIX + path][method.lower()]
        assert operation == runtime["paths"][PREFIX + path][method.lower()]
        parameters = operation.get("parameters", [])
        if method != "GET":
            assert any(p["name"] == "Idempotency-Key" and p["required"] for p in parameters)
        if body != "-":
            schema = operation["requestBody"]["content"]["application/json"]["schema"]
            assert schema["$ref"].endswith("/" + body)
        else:
            assert "requestBody" not in operation
        for code in (401, 403, 404, 409, 413, 422, 429, 503):
            problem = operation["responses"][str(code)]["content"]
            assert set(problem) == {"application/problem+json"}
            assert (
                problem["application/problem+json"]["schema"]["$ref"]
                == "#/components/schemas/ProblemDetails"
            )
        success = operation["responses"][status]["content"]
        if path.endswith("/download"):
            assert set(success) == {"application/pdf"}
        else:
            schema = success["application/json"]["schema"]
            assert result in schema["$ref"] and "ApiResponse" in schema["$ref"]
        if path.endswith("/events"):
            assert "text/event-stream" in success
            assert {p["name"] for p in parameters} == {"session_id", "stream", "after"}
    assert "ProblemDetails" in published["components"]["schemas"]


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    settings = Settings(_env_file=None, app_env="test")
    monkeypatch.setattr(v3_identity, "get_settings", lambda: settings)
    monkeypatch.setattr(app.state, "v3_identity", None, raising=False)
    return TestClient(app)


def test_local_http_conflicts_and_permissions(client: TestClient) -> None:
    assert client.get(PREFIX + "/methods").status_code == 401
    response = client.get(PREFIX + "/workbench-bootstrap")
    assert response.status_code == 200
    assert len(response.json()["data"]["presets"]) == 7
    assert "HttpOnly" in response.headers["set-cookie"]
    assert len(client.get(PREFIX + "/plugins").json()["data"]["items"]) == 8
    assert client.get(PREFIX + "/methods").status_code == 200
    assert client.get(PREFIX + "/instruments/resolve", params={"q": "远川"}).json()["data"][
        "candidates"
    ]
    body = V | {"question": "只看附件", "source_policy": "authorized_all"}
    path = PREFIX + "/research-sessions"
    assert client.post(path, json=body).status_code == 422
    pre = client.post(path + "/preflight", json=body, headers=KEY)
    assert pre.json()["data"]["requires_confirmation"]
    assert len(pre.json()["data"]["options"]) == 2
    conflict = client.post(path, json=body, headers=KEY)
    assert (
        conflict.status_code == 409
        and conflict.headers["content-type"] == "application/problem+json"
    )
    assert client.get(path).status_code == 503
    patch = V | {"allow_governed_web": False}
    updated = client.patch(PREFIX + "/permissions", json=patch, headers=KEY)
    assert updated.json()["data"]["allow_governed_web"] is False
    assert (
        client.patch(PREFIX + "/permissions", json=patch, headers=KEY).json()["data"]
        == updated.json()["data"]
    )
    clash = client.patch(
        PREFIX + "/permissions", json=V | {"allow_governed_web": True}, headers=KEY
    )
    assert clash.status_code == 409 and clash.json()["code"] == "IDEMPOTENCY_MISMATCH"


def test_bound_service_receives_authenticated_scope_and_stream_cursor(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.get(PREFIX + "/workbench-bootstrap")
    service = create_autospec(ResearchWorkbenchV3Port, instance=True)
    monkeypatch.setattr(app.state, "research_v3", service, raising=False)
    session, run = uuid4(), uuid4()
    path = PREFIX + "/research-sessions"
    service.create_session.return_value = v.ResearchSessionAcceptedV3(
        schema_version="3.0",
        session_id=session,
        run_id=run,
        job_id=uuid4(),
        status_url=path,
        events_url=path + "/events",
    )
    body = V | {
        "question": "只看附件",
        "source_policy": "authorized_all",
        "conflict_resolution": "use_attachments",
        "as_of": NOW,
    }
    response = client.post(path, json=body, headers=KEY)
    assert response.status_code == 202
    call = service.create_session.await_args.args[0]
    assert call.principal.actor_id == "researcher-alpha"
    assert call.idempotency_key == KEY["Idempotency-Key"]
    assert call.payload.source_policy == "attachments_only" and not call.payload.allowed_sources
    event = v.RunEventV3.model_validate(
        V
        | {
            "session_id": session,
            "run_id": run,
            "seq": 2,
            "occurred_at": NOW,
            "kind": "completed",
            "summary": "复核完成",
            "execution_status": "succeeded",
        }
    )
    service.events.return_value = v.RunEventPageV3(
        schema_version="3.0", items=[event], last_seq=2, has_more=False
    )
    url = f"{path}/{session}/events?after=1"
    headers = {"Accept": "text/event-stream"}
    assert client.get(url + "&stream=false", headers=headers).json()["data"]["last_seq"] == 2
    stream = client.get(url, headers=headers)
    assert stream.headers["content-type"].startswith("text/event-stream")
    assert "id: 2\n" in stream.text and "复核完成" in stream.text
    assert service.events.await_args.args[0].payload.after == 1
    service.download.return_value = v.PdfDocumentV3(
        schema_version="3.0", content_base64=base64.b64encode(b"%PDF-1.7").decode()
    )
    pdf = client.get(f"{path}/{session}/exports/{uuid4()}/download")
    assert pdf.headers["content-type"] == "application/pdf" and pdf.content == b"%PDF-1.7"


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": "2.0"},
        {"question": "  "},
        {"as_of": "2026-01-01T00:00:00"},
        {"source_policy": "custom"},
        {"budget_limit_units": 0.1},
        {"budget_limit_units": "-1"},
        {"material_refs": [uuid4() for _ in range(6)]},
        {
            "subjects": [
                V | {"kind": "instrument", "display_name": "X", "ref": str(i)} for i in range(4)
            ]
        },
        {"method_preferences": V | {"required": ["a"], "excluded": ["a"]}},
        {"unknown_field": "ignored"},
    ],
)
def test_invalid_scope(change: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        v.ResearchRequestCreateV3.model_validate(V | {"question": "行业供需"} | change)


def test_input_and_execution_boundaries() -> None:
    with pytest.raises(ValidationError):
        v.ResearchRequestCreateV3.model_validate({"question": "行业供需"})
    question = v.ResearchRequestCreateV3.model_validate(
        V | {"question": "行业供需", "depth": "deep"}
    )
    assert not question.subjects and question.output.layout == "one_page"
    for model, invalid in [
        (v.V3PermissionPatchRequest, {}),
        (v.V3PermissionPatchRequest, {"allow_governed_web": "false"}),
        (v.MaterialSelectionScopeV3, {"selected_pages": [1], "selected_sheets": ["A"]}),
        (v.MaterialUploadRequestV3, {"kind": "public_url", "public_url": "http://127.0.0.1/"}),
        (v.MaterialUploadRequestV3, {"kind": "jpeg", "filename": "x", "content_base64": "!"}),
        (v.TranscriptionRequestV3, {"test_frame": "x", "duration_seconds": "301"}),
        (
            v.TranscriptionResultV3,
            {
                "text": "远川",
                "elapsed_ms": 20,
                "highlights": [V | {"kind": "entity", "start": 0, "end": 2, "text": "其他"}],
            },
        ),
        (
            v.SessionOperationRequestV3,
            {"operation": "pause", "expected_directive_version": 1, "as_of": NOW},
        ),
        (
            v.MethodExecutionLedgerItemV3,
            {"method_id": "a", "version": "1", "invoked": True, "loaded": False, "verified": True},
        ),
        (v.SelectionRefV3, {"metric_id": "x", "claim_id": "y"}),
        (
            v.FollowUpQuestionRequestV3,
            {
                "mode": "grounded_qa",
                "report_version": 1,
                "question": "why",
                "additional_sources": ["web"],
            },
        ),
        (v.HypothesisReviewTriggerRequestV3, {"error_attribution": "logic_flaw"}),
        (
            v.LessonCandidateV3,
            {
                "lesson_id": uuid4(),
                "hypothesis_id": uuid4(),
                "trigger_condition": "x",
                "recommendation": "y",
                "version": "1",
                "status": "enabled",
            },
        ),
        (
            v.SessionDeletionPreviewV3,
            {"session_id": uuid4(), "linked_hypotheses": [], "choices": ["session_only"] * 2},
        ),
    ]:
        with pytest.raises(ValidationError):
            model.model_validate(V | invalid)


def test_attachment_limits_and_http_413(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    materials = [
        v.UserMaterialV3.model_validate(
            V
            | {
                "material_id": uuid4(),
                "kind": "pdf",
                "display_name": "test",
                "size_bytes": v.MAX_FILE_BYTES,
                "status": "ready",
                "skipped_ranges": [],
                "low_confidence_cells": [],
                "expires_at": NOW,
            }
        )
        for _ in range(3)
    ]
    request = v.ResearchRequestCreateV3.model_validate(
        V | {"question": "test", "material_refs": [m.material_id for m in materials]}
    )
    with pytest.raises(ValueError, match="50 MiB"):
        request.validate_materials(materials)
    client.get(PREFIX + "/workbench-bootstrap")
    monkeypatch.setattr(v, "MAX_FILE_BYTES", 2)
    response = client.post(
        PREFIX + "/materials",
        json=V | {"filename": "x.pdf", "kind": "pdf", "content_base64": "YWJj"},
        headers=KEY,
    )
    assert response.status_code == 413 and response.json()["code"] == "PAYLOAD_TOO_LARGE"


def test_report_integrity_and_exact_arithmetic() -> None:
    trace = V | {
        "calculation_id": "d",
        "operator": "subtract",
        "operand_evidence_ids": ["E06", "E05"],
        "operands": ["72", "110"],
        "result": "-38",
        "unit": "百万元",
        "period": "2026Q3",
        "scope": "合并",
    }
    assert v.CalculationTraceV3.model_validate(trace).result == Decimal("-38")
    for changes in [
        {"result": "38"},
        {"result": None, "numerator": -38, "denominator": 0},
        {"operator": "divide", "operands": ["72", "0"]},
    ]:
        with pytest.raises(ValidationError):
            v.CalculationTraceV3.model_validate(trace | changes)
    points = [
        V
        | {
            "chart_point_id": str(i),
            "label": "OCF",
            "period": "2026Q3",
            "unit": "百万元",
            "value": value,
            "evidence_ids": ["E06"],
        }
        for i, value in enumerate(["110", "20", "-55", "-8", "7", "-2", "72"])
    ]
    rows = [
        V | {"chart_point_id": p["chart_point_id"], "cells": {"value": p["value"]}} for p in points
    ]
    chart = V | {
        "chart_id": "cash",
        "kind": "waterfall",
        "takeaway": "现金减少",
        "unit": "百万元",
        "source": "报告",
        "support": "调节表",
        "alternative_explanation": "票据结算",
        "points": points,
        "columns": [V | {"key": "value", "label": "金额"}],
        "rows": rows,
        "residual_delta": "0",
    }
    v.ControlledChartSpecV3.model_validate(chart)
    for change in [
        {"residual_delta": "1"},
        {"rows": [rows[0] | {"cells": {"value": "999"}}, *rows[1:]]},
        {"kind": "calibration", "sample_size": 49},
    ]:
        with pytest.raises(ValidationError):
            v.ControlledChartSpecV3.model_validate(chart | change)
    v.ControlledChartSpecV3.model_validate(
        chart | {"kind": "calibration", "sample_size": 49, "suppress_historical_band": True}
    )
    claim = V | {
        "claim_id": "c",
        "category": "calculation",
        "calculation_id": "d",
        "text": "减少",
        "bound_numbers": ["-38"],
        "direction": "down",
    }
    section = V | {
        "anchor": "cash",
        "title": "现金",
        "plain_blocks": [claim],
        "professional_blocks": [claim | {"text": "现金流下降"}],
    }
    with pytest.raises(ValidationError):
        v.ReportSectionV3.model_validate(
            section | {"plain_blocks": [claim | {"bound_numbers": ["38"]}]}
        )
    score = V | {"dimension": "quality", "score": "0.0"}
    report = V | {
        "session_id": uuid4(),
        "version": 1,
        "title": "经营现金",
        "subjects": [],
        "scope": "合并",
        "as_of": NOW,
        "model_mode": "offline_deterministic",
        "model_id": "offline",
        "data_authenticity": "synthetic_demo",
        "completeness_status": "full",
        "summary_30s": V
        | {
            "headline": "现金减少",
            "core_answer": "应收影响",
            "metrics": [],
            "counter_evidence_or_gap": "缺账龄",
            "next_step": "查票据",
        },
        "charts_3m": [chart],
        "sections_full": [section],
        "methods_ledger": [],
        "calculations": [trace],
        "quality_dimensions": [score],
        "total_score": "0.0",
    }
    assert v.ReportVersionV3.model_validate(report).model_dump(mode="json")["total_score"] == "0.0"
    missing = score | {"score": None, "unscored_reason": "缺资料"}
    with pytest.raises(ValidationError):
        v.ReportVersionV3.model_validate(report | {"quality_dimensions": [missing]})
    with pytest.raises(ValidationError):
        v.ReportVersionV3.model_validate(report | {"calculations": []})


def test_cutoff_redaction_and_table_highlight() -> None:
    cell = V | {"row_idx": 0, "col_idx": 1, "page": 15, "text": "72"}
    table = V | {
        "title": "调节表",
        "inherited_header_rows": [["报告期"]],
        "inherited_unit": "百万元",
        "first_page": 14,
        "last_page": 15,
        "cells": [cell],
        "highlighted_row_idx": 0,
        "highlighted_col_idx": 1,
    }
    revision = V | {
        "revision_no": 1,
        "disclosed_at": NOW,
        "known_at": NOW,
        "summary_of_change": "原始",
        "previous_value": None,
        "corrected_value": "72",
    }
    data = V | {
        "evidence_id": "E06",
        "document_key": "d",
        "document_version": "1",
        "section_path": ["现金流"],
        "as_of": NOW,
        "redacted": False,
        "table_preview": table,
        "revision_chain": [revision],
    }
    v.EvidenceDrilldownV3.model_validate(data)
    for changes in [
        {"redacted": True, "redaction_reason": "撤权"},
        {"table_preview": table | {"highlighted_col_idx": 2}},
        {"revision_chain": [revision | {"known_at": "2026-11-03T01:00:00Z"}]},
    ]:
        with pytest.raises(ValidationError):
            v.EvidenceDrilldownV3.model_validate(data | changes)


def test_hold_charges_and_review_eligibility() -> None:
    caps = V | {
        "per_task_limit": "10",
        "daily_limit": "50",
        "monthly_limit": "100",
        "tracking_limit": "5",
    }
    budget = V | {
        "caps": caps,
        "limit_units": "10",
        "settled_units": "6",
        "reserved_units": "1.5",
        "ambiguous_hold_units": "0.5",
        "utilization_ratio": "0.80",
        "warning_80pct": True,
    }
    v.BudgetUsageSummaryV3.model_validate(budget)
    with pytest.raises(ValidationError):
        v.BudgetUsageSummaryV3.model_validate(budget | {"warning_80pct": False})
    review = V | {
        "hypothesis_id": uuid4(),
        "review_id": uuid4(),
        "reviewed_at": "2027-03-28T01:00:00Z",
        "rule_version": 1,
        "source_revision_hash": "rev",
        "ruling": "satisfied",
        "post_mortem": V
        | {
            "prior_basis": "Q3",
            "new_disclosures": "FY",
            "what_changed": "90%",
            "still_unknown": "回款原因",
        },
        "brier_error": "0.1225",
        "evidence_ids": ["FY"],
    }
    card = V | {
        "source_session_id": uuid4(),
        "source_report_version": 1,
        "proposition": "比率达标",
        "metric_expression": "ocf / np",
        "comparison_operator": ">=",
        "threshold_value": "0.9",
        "applicability_condition": "np > 0",
        "trigger_kind": "disclosure_event",
        "target_period": "2026FY",
        "ruling_sources": ["annual"],
        "prior_probability": "0.65",
        "evidence_ids": ["Q3"],
        "hypothesis_id": review["hypothesis_id"],
        "established_at": NOW,
        "rule_version": 1,
        "status": "verified",
        "reviews": [review],
    }
    v.HypothesisCardV3.model_validate(card)
    for changed in [
        {"prior_probability": "1.1"},
        {"reviews": [review, review]},
        {"reviews": [review | {"ruling": "not_applicable"}]},
        {"reviews": [review | {"brier_error": "0"}]},
    ]:
        with pytest.raises(ValidationError):
            v.HypothesisCardV3.model_validate(card | changed)
    receipt = V | {
        "evaluated_at": NOW,
        "holdout_id": "held",
        "sample_size": 30,
        "repeated_errors_before": 2,
        "repeated_errors_after": 1,
        "evidence_support_delta": "0",
        "refusal_rate_delta": "0",
        "cost_delta_units": "0",
        "passed": True,
    }
    v.LessonEvaluationReceiptV3.model_validate(receipt)
    with pytest.raises(ValidationError):
        v.LessonEvaluationReceiptV3.model_validate(receipt | {"cost_delta_units": "1"})


def test_corpus_version_and_frozen_split() -> None:
    revisions = sorted(
        (d.revision_no, d.net_profit, d.operating_cash_flow)
        for d in load_disclosures()
        if d.company_id == "demo-yuanchuan" and d.period == "2026Q3"
    )
    assert revisions == [(1, 120, 72), (2, 120, 78)]
    items = load_benchmark()
    assert Counter(i.split for i in items) == {"debug": 30, "holdout": 30}
    assert len({(i.company_id, i.as_of) for i in items}) == 60
    assert sorted(Counter(i.category for i in items).values()) == [10] * 6


def test_revocation_redacts_source_and_disables_directory(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.get(PREFIX + "/workbench-bootstrap")
    response = client.patch(
        PREFIX + "/permissions",
        json=V | {"enabled_plugin_ids": [], "allow_raw_disclosure_text": False},
        headers=KEY,
    )
    assert response.status_code == 200
    assert client.get(PREFIX + "/instruments/resolve?q=test").status_code == 403
    service = create_autospec(ResearchWorkbenchV3Port, instance=True)
    monkeypatch.setattr(app.state, "research_v3", service, raising=False)
    service.evidence.return_value = v.EvidenceDrilldownV3.model_validate(
        V
        | {
            "evidence_id": "E06",
            "document_key": "d",
            "document_version": "1",
            "section_path": ["cash"],
            "as_of": NOW,
            "redacted": False,
            "excerpt": "withdrawn",
            "revision_chain": [],
        }
    )
    evidence = client.get(f"{PREFIX}/research-sessions/{uuid4()}/evidence/E06")
    assert evidence.json()["data"]["redacted"] and "withdrawn" not in evidence.text


def test_events_reject_wrong_session_stale_cursor_and_private_fields(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.get(PREFIX + "/workbench-bootstrap")
    service = create_autospec(ResearchWorkbenchV3Port, instance=True)
    monkeypatch.setattr(app.state, "research_v3", service, raising=False)
    session = uuid4()
    fields = V | {
        "session_id": session,
        "run_id": uuid4(),
        "seq": 1,
        "occurred_at": NOW,
        "kind": "queued",
        "summary": "queued",
    }
    for changes in [{"seq": 0}, {"seq": True}, {"reasoning": "private"}]:
        with pytest.raises(ValidationError):
            v.RunEventV3.model_validate(fields | changes)
    item = v.RunEventV3.model_validate(fields)
    with pytest.raises(ValidationError):
        v.RunEventPageV3(schema_version="3.0", items=[item, item], last_seq=1, has_more=False)
    service.events.return_value = v.RunEventPageV3(
        schema_version="3.0", items=[item], last_seq=1, has_more=False
    )
    assert client.get(f"{PREFIX}/research-sessions/{uuid4()}/events").status_code == 404
    assert client.get(f"{PREFIX}/research-sessions/{session}/events?after=1").status_code == 409
