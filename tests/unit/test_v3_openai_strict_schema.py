"""Validate the actual Responses payloads without contacting a provider."""

import json
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from jsonschema import Draft202012Validator
from pydantic import BaseModel

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_harness import run_research
from stock_assistant.modules.research.v3_harness_runtime import SCHEMAS, ReportDraft, Runtime
from stock_assistant.platform.llm.openai_responses import (
    OpenAIResponsesAdapter,
    PriceTable,
    ProviderFailure,
    _to_openai_strict_schema,
)


def assert_closed(node):
    if isinstance(node, list):
        for child in node:
            assert_closed(child)
    if isinstance(node, dict):
        assert not {"default", "title", "oneOf", "allOf"} & node.keys()
        if "$ref" in node:
            assert set(node) == {"$ref"}
        if node.get("type") == "object":
            assert node["additionalProperties"] is False
            assert node["required"] == list(node["properties"])
        for child in node.values():
            assert_closed(child)


@pytest.mark.parametrize("model", [*SCHEMAS.values(), ReportDraft])
def test_all_tool_and_draft_schemas_are_strict(model):
    original = model.model_json_schema()
    schema = _to_openai_strict_schema(original)
    Draft202012Validator.check_schema(schema)
    assert schema["type"] == "object"
    assert_closed(schema)
    assert original == model.model_json_schema()


def test_nested_defaults_and_nullable_fields():
    class Child(BaseModel):
        note: str | None = None

    class Parent(BaseModel):
        children: list[Child]

    validator = Draft202012Validator(_to_openai_strict_schema(Parent.model_json_schema()))
    assert validator.is_valid({"children": [{"note": None}]})
    assert validator.is_valid({"children": [{"note": "example"}]})
    assert not validator.is_valid({"children": [{}]})
    assert not validator.is_valid({"children": [{"note": None, "extra": 1}]})


def test_reference_siblings_defaults_and_objects_inside_unions():
    schema = {
        "$defs": {"Item": {"type": "object", "properties": {"name": {"type": "string"}}}},
        "type": "object",
        "properties": {
            "item": {"$ref": "#/$defs/Item", "description": "omit me", "default": None},
            "count": {"type": "integer", "default": 0},
            "choice": {"anyOf": [{"type": "object"}, {"type": "string"}]},
        },
        "required": ["choice"],
    }
    strict = _to_openai_strict_schema(schema)
    assert_closed(strict)
    assert schema["properties"]["count"]["default"] == 0
    validator = Draft202012Validator(strict)
    assert validator.is_valid({"item": None, "count": None, "choice": {}})
    assert validator.is_valid({"item": {"name": "A"}, "count": 1, "choice": "B"})
    assert not validator.is_valid({"item": None, "count": None, "choice": None})
    assert not validator.is_valid({"item": None, "choice": {}})


def planner(output, status="completed", *, allow_material=False):
    def respond(request):
        body = json.loads(request.content)
        assert body["store"] is False and body["reasoning"] == {"effort": "high"}
        assert body["include"] == ["reasoning.encrypted_content"]
        expected = set(SCHEMAS) if allow_material else set(SCHEMAS) - {"read_material"}
        assert {tool["name"] for tool in body["tools"]} == expected
        for tool in body["tools"]:
            assert tool["description"].strip()
            assert tool["strict"] is True
            assert_closed(tool["parameters"])
            assert tool["parameters"] == _to_openai_strict_schema(
                SCHEMAS[tool["name"]].model_json_schema()
            )
        fmt = body["text"]["format"]
        assert fmt["strict"] is True
        assert fmt["schema"] == _to_openai_strict_schema(ReportDraft.model_json_schema())
        return httpx.Response(
            200,
            json={
                "usage": {"input_tokens": 3, "output_tokens": 1},
                "output": output,
                "status": status,
            },
        )

    return OpenAIResponsesAdapter(
        api_key="fixture-only",
        prices=PriceTable("unit", Decimal(2), Decimal(5), Decimal(1)),
        reserve=AsyncMock(return_value="reservation"),
        hold=AsyncMock(),
        settle=AsyncMock(),
        transport=httpx.MockTransport(respond),
    )


@pytest.fixture
def runtime():
    result = MagicMock(
        q="sample", subjects=[], limit=5, export_gate=AsyncMock(), evidence={}, finance_context=[]
    )
    result.request.as_of = None
    result.request.depth = "quick"
    result.now.isoformat.return_value = "2026-10-01T00:00:00+00:00"
    result.allowed.side_effect = lambda name: name != "read_material"
    return result


@pytest.mark.parametrize("allow_material", [False, True])
async def test_nullable_draft_on_wire(runtime, allow_material):
    runtime.allowed.side_effect = lambda name: allow_material or name != "read_material"
    draft = ReportDraft.model_validate(
        {
            "claims": [{"text": "claim", "citations": ["id"], "calculation_id": None}],
            "chart_intents": ["waterfall"],
            "gaps": [],
            "hypothesis_suggestions": [],
        }
    )
    part = {"type": "output_text", "text": draft.model_dump_json()}
    adapter = planner(
        [{"type": "reasoning"}, {"type": "message", "content": [part]}],
        allow_material=allow_material,
    )
    assert await adapter.run(runtime) == draft


@pytest.mark.parametrize(
    ("status", "output"),
    [
        ("incomplete", [{"type": "function_call", "name": "load_method"}]),
        ("completed", [{"type": "message", "content": [{"type": "refusal"}]}]),
        ("completed", [{"type": "message", "content": None}]),
        ("completed", [{"type": "message", "content": [{"type": "output_text", "text": "{}"}]}]),
        ("completed", [None]),
    ],
)
async def test_unusable_output_settles_once_and_never_executes(runtime, status, output):
    adapter = planner(output, status)
    with pytest.raises(ProviderFailure):
        await adapter.run(runtime)
    runtime.invoke.assert_not_called()
    adapter.settle.assert_awaited_once_with("reservation", Decimal("0.000011"))
    adapter.hold.assert_not_awaited()


@pytest.fixture
def live_runtime():
    request = v.ResearchRequestCreateV3(
        schema_version="3.0",
        question="这份表的经营现金流是多少",
        as_of=datetime.fromisoformat("2026-10-29T15:00:00+08:00"),
        subjects=[
            v.ResearchSubjectRefV3(
                schema_version="3.0", ref="demo-yuanchuan", display_name="远川", kind="instrument"
            )
        ],
    )
    permissions = v.V3PermissionSet(
        schema_version="3.0",
        enabled_plugin_ids=list(v.PLUGIN_IDS),
        allow_governed_web=False,
        allow_raw_disclosure_text=True,
        allow_external_model_export=True,
    )
    return Runtime(request, permissions, [], None, None, None, ())


def tool_call(name, call_id, **arguments):
    return {
        "type": "function_call",
        "name": name,
        "call_id": call_id,
        "arguments": json.dumps(arguments),
    }


async def test_n08_cached_turn_nudges_then_recovers_and_resets(live_runtime):
    request = live_runtime.request
    request.question = (
        "远川制造今年前三季度利润增长\uff0c经营现金净流量为什么减少\uff1f"
        "只看正式披露\uff0c给我一页摘要\uff0c重点看回款。"
    )
    doc = {"subject": "远川制造", "document_id": "yc26r1"}
    reads = [
        tool_call("read_evidence_table", table, table=table, **doc)
        for table in ("income", "cash_flow", "bridge")
    ]
    draft = ReportDraft(claims=[], chart_intents=["waterfall"], gaps=[], hypothesis_suggestions=[])
    outputs = iter(
        [
            [tool_call("search_disclosures", "search", subject="XSHE:000999")],
            reads,
            [tool_call("read_evidence_table", "repeat", table="income", **doc)],
            [tool_call("calc_financial_metric", "calc")],
            [tool_call("calc_financial_metric", "again")],
            [tool_call("check_breakdown", "check", **doc)],
            [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": draft.model_dump_json()}],
                }
            ],
        ]
    )
    nudges = []

    def respond(req):
        payload = json.loads(req.content)
        descriptions = {tool["name"]: tool["description"] for tool in payload["tools"]}
        assert "waterfall" in descriptions["calc_financial_metric"]
        assert "bridge" in descriptions["read_evidence_table"]
        last = payload["input"][-1]
        if last.get("role") in {"user", "system"} and len(payload["input"]) > 1:
            nudges.append(last["content"])
        return httpx.Response(
            200, json={"usage": {"input_tokens": 3, "output_tokens": 1}, "output": next(outputs)}
        )

    adapter = planner([])
    adapter.transport = httpx.MockTransport(respond)
    result = await run_research(
        request, live_runtime.permissions, session_id=uuid4(), adapter=adapter
    )
    assert len(nudges) == 2
    assert all(
        name in nudges[0] for name in ("income", "cash_flow", "bridge", "search_disclosures")
    )
    assert "calc_financial_metric" in nudges[0] and "not called" in nudges[0]
    assert "yc26r1:delta_cash" in nudges[1] and "check_breakdown" in nudges[1]
    assert "ReportDraft" in nudges[1]
    assert result.calls.count("calc_financial_metric") == result.calls.count("check_breakdown") == 1
    chart = result.report.charts_3m[0]
    assert chart.kind == "waterfall" and chart.residual_delta == 0
    assert [p.value for p in chart.points] == [110, 20, -55, -8, 7, -2, 72]


async def test_n08_second_consecutive_stall_aborts(live_runtime):
    adapter = planner([])

    def respond(req):
        call = tool_call("search_disclosures", str(adapter.rounds), subject="demo-yuanchuan")
        return httpx.Response(
            200, json={"usage": {"input_tokens": 3, "output_tokens": 1}, "output": [call]}
        )

    adapter.transport = httpx.MockTransport(respond)
    with pytest.raises(ProviderFailure, match="no_progress"):
        await adapter.run(live_runtime)
    assert adapter.rounds == 3
    assert live_runtime.calls == ["search_disclosures"]


async def test_invalid_draft_after_tool_success_keeps_verified_facts_without_reissue(live_runtime):
    request, permissions = live_runtime.request, live_runtime.permissions
    reasoning = {"type": "reasoning", "encrypted_content": "opaque", "summary": [], "status": None}
    call = {
        "type": "function_call",
        "name": "read_evidence_table",
        "call_id": "read",
        "arguments": json.dumps(
            {"subject": "demo-yuanchuan", "document_id": "yc26r1", "table": "cash_flow"}
        ),
    }
    attempts = []

    def respond(req):
        turns = json.loads(req.content)["input"]
        attempts.append(turns)
        usage = {"input_tokens": 10, "output_tokens": 2}
        if len(attempts) == 1:
            usage["input_tokens_details"] = {"cached_tokens": 0}
            output = [reasoning, call]
        else:
            assert len(attempts) == 2
            assert turns[1:3] == [reasoning, call]
            assert turns[3]["type"] == "function_call_output" and turns[3]["call_id"] == "read"
            part = {"type": "output_text", "text": '{"wrong":"937"}'}
            output = [reasoning, {"type": "message", "content": [part]}]
        return httpx.Response(200, json={"usage": usage, "output": output})

    adapter = planner([])
    adapter.transport = httpx.MockTransport(respond)
    result = await run_research(request, permissions, session_id=uuid4(), adapter=adapter)
    assert result.calls == ["read_evidence_table"]
    assert "yc26r1:cash" in result.evidence
    assert "72" in result.report.summary_30s.core_answer
    assert "937" not in result.report.model_dump_json()
    assert [c.args[1] for c in adapter.settle.await_args_list] == [Decimal(".00003")] * 2
    assert adapter.rounds == 2
