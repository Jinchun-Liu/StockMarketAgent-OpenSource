"""Offline catalogue, bootstrap defaults and China-market input resolution."""

from datetime import datetime

import pytest

from stock_assistant.contracts.research_skills import ResearchSkillId
from stock_assistant.contracts.research_v3 import (
    PLUGIN_IDS,
    ResolveQueryV3,
    V3PermissionSet,
    V3PersonaSummary,
)
from stock_assistant.modules.research.v3_catalog import bootstrap, methods, plugins, resolve


def test_offline_defaults_and_permission_scoped_plugins() -> None:
    persona = V3PersonaSummary(
        schema_version="3.0",
        actor_id="researcher-restricted",
        display_name="测试用户",
        permissions=V3PermissionSet(
            schema_version="3.0",
            allow_raw_disclosure_text=False,
            allow_external_model_export=False,
            allow_governed_web=False,
            enabled_plugin_ids=["governed-web", "calc-visualization"],
        ),
    )
    state = bootstrap(persona)
    assert state.mode == "offline_deterministic" and state.actor_id == persona.actor_id
    assert state.budget.limit_units == 10 and state.budget.utilization_ratio == 0
    assert [preset.name for preset in state.presets] == [
        "看懂一家公司",
        "读最新财报",
        "查异常",
        "同行比较",
        "行业研究",
        "找反证",
        "复查旧判断",
    ]
    assert state.presets[3].output.layout == "comparison_table"
    state.permissions.enabled_plugin_ids.clear()
    catalog = plugins(persona).items
    assert {item.plugin_id for item in catalog} == set(PLUGIN_IDS)
    assert [item.plugin_id for item in catalog if item.enabled] == ["calc-visualization"]
    assert all(
        item.reference_cost_units == 0 and item.last_call_status == "never" for item in catalog
    )


def test_all_legacy_mappings_and_cash_flow_requirements() -> None:
    catalog = methods()
    assert len(catalog.items) == 19
    assert set(catalog.output_preferences) == {
        ResearchSkillId.DEEP_COMPANY_SERIES,
        ResearchSkillId.INVESTMENT_MEMO_CRAFT,
    }
    items = {item.method_id: item for item in catalog.items}
    assert {*items, *catalog.output_preferences} == set(ResearchSkillId)
    assert items["portfolio-review"].tool_status == "blocked"
    assert items["thesis-drift"].tool_status == "unavailable"
    cash = items["financial-data"]
    assert cash.display_name == "现金流与盈利质量"
    assert "calc_financial_metric" in cash.detail.allowed_tools
    assert any("补充资料" in text for text in cash.detail.minimum_evidence)
    assert any("净利润非正" in text for text in cash.detail.stop_conditions)


@pytest.mark.parametrize(
    ("name", "ref"),
    [
        ("远川", "demo-yuanchuan"),
        ("XSHE:000998", "demo-hanjiang"),
        ("600997", "demo-donghai"),
        ("制造业", "制造业"),
        ("宏观经济", "宏观经济"),
    ],
)
def test_qualified_aliases_and_shanghai_quarter_rollover(name: str, ref: str) -> None:
    query = ResolveQueryV3(
        schema_version="3.0",
        q=f"{name}上季度以百万元为单位",
        as_of=datetime.fromisoformat("2026-12-31T16:00:00Z"),
    )
    result = resolve(query)
    assert [item.ref for item in result.candidates] == [ref]
    assert not result.needs_confirmation
    assert len(result.hints) == 2 and result.hints[0].resolved_period == "2026Q4"
    assert result.hints[1].unit == "百万元" and result.hints[1].multiplier == 1_000_000


def test_resolution_keeps_conflicting_units_and_issuers_visible() -> None:
    result = resolve(
        ResolveQueryV3(
            schema_version="3.0",
            q="远川和汉江今年前三季度的利润是用亿元还是万元",
            as_of=datetime.fromisoformat("2026-10-29T07:00:00Z"),
        )
    )
    assert len(result.candidates) == 2 and result.needs_confirmation
    assert result.hints[0].resolved_period == "2026Q1-Q3"
    assert [hint.multiplier for hint in result.hints[1:]] == [100_000_000, 10_000]
