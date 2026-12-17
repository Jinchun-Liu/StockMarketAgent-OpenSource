"""Offline workbench defaults and discovery over the project-owned synthetic fixtures."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

from stock_assistant.common.time import CHINA_TZ
from stock_assistant.contracts.research_skills import (
    ResearchSkillAvailability,
    ResearchSkillGroup,
    ResearchSkillId,
)
from stock_assistant.contracts.research_v3 import (
    BudgetTierCapsV3,
    BudgetUsageSummaryV3,
    InputResolutionResultV3,
    InstrumentResolveCandidateV3,
    MethodCatalogItemV3,
    MethodCatalogV3,
    MethodDetailSpecV3,
    OutputLayoutV3,
    OutputPreferenceV3,
    PeriodAndUnitHintV3,
    PluginCatalogV3,
    PluginIdV3,
    PluginStatusV3,
    PresetDefinitionV3,
    ResolveQueryV3,
    V3PersonaSummary,
    WorkbenchBootstrapV3,
)
from stock_assistant.modules.research.skills import load_method_library
from stock_assistant.modules.research.v3_corpus import load_disclosures


def _preset(
    key: str,
    name: str,
    question: str,
    suggestions: str,
    result: str,
    layout: OutputLayoutV3,
) -> PresetDefinitionV3:
    return PresetDefinitionV3(
        schema_version="3.0",
        preset_id=key,
        name=name,
        default_question=question,
        suggested_methods=suggestions.split("、"),
        preferred_result=result,
        output=OutputPreferenceV3(schema_version="3.0", layout=layout),
    )


def bootstrap(persona: V3PersonaSummary) -> WorkbenchBootstrapV3:
    """Start an empty local workbench. Caps are synthetic units with no paid authorization."""
    caps = BudgetTierCapsV3(
        schema_version="3.0",
        per_task_limit=Decimal(10),
        daily_limit=Decimal(100),
        monthly_limit=Decimal(1000),
        tracking_limit=Decimal(5),
    )
    return WorkbenchBootstrapV3(
        schema_version="3.0",
        actor_id=persona.actor_id,
        display_name=persona.display_name,
        permissions=persona.permissions.model_copy(deep=True),
        mode="offline_deterministic",
        recent_unfinished=[],
        due_hypothesis_count=0,
        budget=BudgetUsageSummaryV3(
            schema_version="3.0",
            caps=caps,
            limit_units=caps.per_task_limit,
            settled_units=Decimal(0),
            reserved_units=Decimal(0),
            ambiguous_hold_units=Decimal(0),
            utilization_ratio=Decimal(0),
            warning_80pct=False,
        ),
        presets=[
            _preset(
                "company-overview",
                "看懂一家公司",
                "如何赚钱\uff0c哪些因素最影响利润",
                "商业模式、客户集中、盈利质量",
                "公司画像与风险清单",
                "full",
            ),
            _preset(
                "latest-report",
                "读最新财报",
                "哪些变化值得解释\uff0c经营是否匹配利润",
                "同比、现金流调节、附注核查",
                "一页摘要与变化归因图",
                "one_page",
            ),
            _preset(
                "anomaly",
                "查异常",
                "变化来自经营、口径还是一次性事项",
                "修订对账、异常科目、反证搜索",
                "异常表与待核清单",
                "full",
            ),
            _preset(
                "peer-comparison",
                "同行比较",
                "哪些差异来自业务\uff0c哪些来自指标口径",
                "期间对齐、单位换算、同行基准",
                "同口径对比表",
                "comparison_table",
            ),
            _preset(
                "industry",
                "行业研究",
                "供给、需求、价格与产业链如何传导",
                "行业结构、瓶颈、事件映射",
                "产业链图与竞争格局",
                "full",
            ),
            _preset(
                "counter-evidence",
                "找反证",
                "哪些事实最可能推翻当前判断",
                "替代解释、反向检索、来源独立性",
                "支持与反证并列的判断卡",
                "one_page",
            ),
            _preset(
                "review-hypothesis",
                "复查旧判断",
                "当时知道什么\uff0c后来发生了什么",
                "版本差异、结果核验、错误归因",
                "时间线与复盘记录",
                "full",
            ),
        ],
    )


def _cash_flow_detail() -> MethodDetailSpecV3:
    return MethodDetailSpecV3(
        schema_version="3.0",
        applicable_when=["核查利润增长与经营现金流是否匹配", "解释经营现金净流量变动"],
        prohibited_when=[
            "单位、期间或合并口径无法对齐",
            "未经授权读取资料",
            "净利润非正时暂停解读比率",
        ],
        minimum_evidence=["两期同口径合并净利润和经营现金净流量", "归因还需现金流量表补充资料"],
        allowed_tools=[
            "search_disclosures",
            "read_evidence_table",
            "get_revision_chain",
            "calc_financial_metric",
        ],
        output_requirements=[
            "两期比率与百分点变化",
            "差额桥接和未闭合残差",
            "最大贡献项",
            "替代解释或明确的资料缺口",
        ],
        stop_conditions=[
            "仅有主表时保留归因缺口",
            "净利润非正时仅报告绝对额和变动原因",
            "核对修订并完成勾稽后停止",
        ],
        positive_example="经营性应收影响同比减少55百万元。需再查账龄和票据结算拆分。",
        negative_example="仅凭经营性应收增加就认定客户拖欠。",
    )


def methods() -> MethodCatalogV3:
    library = load_method_library()
    items: list[MethodCatalogItemV3] = []
    presentation: list[ResearchSkillId] = []
    for skill in library.methods:
        if skill.group == ResearchSkillGroup.READER:
            presentation.append(skill.id)
            continue
        status: Literal["available", "unavailable", "blocked"] = "available"
        if skill.availability == ResearchSkillAvailability.BOUNDARY_BLOCKED:
            status = "blocked"
        elif skill.availability == ResearchSkillAvailability.NOT_APPLICABLE:
            status = "unavailable"
        cash_flow = skill.id == ResearchSkillId.FINANCIAL_DATA
        detail = (
            _cash_flow_detail()
            if cash_flow
            else MethodDetailSpecV3(
                schema_version="3.0",
                applicable_when=[skill.purpose],
                prohibited_when=[skill.disabled_reason or "资料超出授权或信息截点"],
                minimum_evidence=[f"可定位的{skill.display_name}依据", *skill.lenses],
                allowed_tools=["search_disclosures", "read_evidence_table"]
                if status == "available"
                else [],
                output_requirements=["逐项绑定证据或明确记录缺口", "区分事实和推断"],
                stop_conditions=[skill.disabled_reason or "问题已回答或授权范围内无可补充信息"],
                positive_example=f"为{skill.display_name}列出可核实的出处和反例。",
                negative_example=f"缺少依据时仍断言{skill.display_name}结论成立。",
            )
        )
        items.append(
            MethodCatalogItemV3(
                schema_version="3.0",
                method_id=skill.id.value,
                display_name="现金流与盈利质量" if cash_flow else skill.display_name,
                purpose=skill.purpose,
                version=library.method_library_version,
                legacy_skill_ids=[skill.id],
                tool_status=status,
                detail=detail,
            )
        )
    return MethodCatalogV3(schema_version="3.0", items=items, output_preferences=presentation)


_PLUGINS: dict[PluginIdV3, tuple[str, str]] = {
    "instrument-directory": ("核对证券简称、代码和曾用名", "名称或证券代码"),
    "filings-disclosures": ("定位披露原文、表格和修订", "研究对象、信息截点"),
    "financials-market": ("提取期间指标和市场快照", "证券代码、期间、口径"),
    "material-reader": ("按页或工作表读取用户资料", "已授权资料、读取范围"),
    "governed-web": ("在授权范围内核查公开页面与转载关系", "允许域名、检索词、信息截点"),
    "calc-visualization": ("复算指标和生成可下钻图表", "受控算子、操作数证据"),
    "history-hypotheses": ("比较本人报告和核验已保存判断", "本人报告版本、判断编号"),
    "report-delivery": ("渲染报告和导出带引用的 PDF", "报告版本、当前阅读权限"),
}


def plugins(persona: V3PersonaSummary) -> PluginCatalogV3:
    grants = persona.permissions
    return PluginCatalogV3(
        schema_version="3.0",
        items=[
            PluginStatusV3(
                schema_version="3.0",
                plugin_id=key,
                purpose=purpose,
                required_data=data.split("、"),
                reference_cost_units=Decimal(0),
                last_call_status="never",
                enabled=key in grants.enabled_plugin_ids
                and (key != "governed-web" or grants.allow_governed_web),
            )
            for key, (purpose, data) in _PLUGINS.items()
        ],
    )


_UNIT_SCALE: dict[str, int] = {"亿元": 100_000_000, "百万元": 1_000_000, "万元": 10_000, "元": 1}


def _hints(query: ResolveQueryV3) -> list[PeriodAndUnitHintV3]:
    local = query.as_of.astimezone(CHINA_TZ)
    quarter = (local.month - 1) // 3 + 1
    periods = {
        "今年前三季度": f"{local.year}Q1-Q3",
        "去年前三季度": f"{local.year - 1}Q1-Q3",
        "上季度": f"{local.year - (quarter == 1)}Q{quarter - 1 or 4}",
        "本季度": f"{local.year}Q{quarter}",
        "去年全年": f"{local.year - 1}FY",
        "今年全年": f"{local.year}FY",
    }
    hints: list[PeriodAndUnitHintV3] = []
    for text in re.findall("|".join([*periods, *_UNIT_SCALE]), query.q):
        if text in periods:
            hints.append(
                PeriodAndUnitHintV3(
                    schema_version="3.0", original_text=text, resolved_period=periods[text]
                )
            )
        else:
            hints.append(
                PeriodAndUnitHintV3(
                    schema_version="3.0",
                    original_text=text,
                    unit=text,
                    multiplier=Decimal(_UNIT_SCALE[text]),
                )
            )
    return hints


@dataclass(frozen=True)
class Issuer:
    ref: str
    cik: str
    aliases: tuple[str, ...]
    known_at: datetime
    valid_until: datetime | None = None


# Conservative directory baselines, independent of the cache refresh date.
_BASELINES = {
    "XNAS:NVDA": (1999, 1, 22),
    "XNAS:GOOGL": (2014, 4, 3),
    "XNAS:META": (2012, 5, 18),
    "XNAS:TSLA": (2010, 6, 29),
    "XNAS:AVGO": (2009, 8, 6),
    "XNYS:BABA": (2014, 9, 19),
    "XNAS:PDD": (2018, 7, 26),
    "XNAS:NFLX": (2002, 5, 23),
    "XNYS:CRM": (2004, 6, 23),
    "XNAS:PLTR": (2024, 11, 26),
    "XNAS:ARM": (2023, 9, 14),
    "XNAS:JD": (2014, 5, 22),
    "XNAS:BIDU": (2005, 8, 5),
    "XNAS:NTES": (2000, 6, 30),
}

SEEDS = tuple(
    Issuer(ref, cik, aliases, datetime(*_BASELINES.get(ref, (1999, 1, 1)), tzinfo=UTC))
    for ref, cik, aliases in [
        ("XNAS:NVDA", "0001045810", ("英伟达", "辉达", "NVIDIA")),
        ("XNAS:AMD", "0000002488", ("超威半导体", "Advanced Micro Devices")),
        ("XNAS:INTC", "0000050863", ("英特尔", "Intel")),
        ("XNAS:AAPL", "0000320193", ("苹果", "Apple")),
        ("XNAS:MSFT", "0000789019", ("微软", "Microsoft")),
        ("XNAS:GOOGL", "0001652044", ("谷歌", "Alphabet", "Google Class A")),
        ("XNAS:AMZN", "0001018724", ("亚马逊", "Amazon")),
        ("XNAS:META", "0001326801", ("脸书", "Meta Platforms", "Facebook")),
        ("XNAS:TSLA", "0001318605", ("特斯拉", "Tesla")),
        ("XNAS:AVGO", "0001730168", ("博通", "Broadcom")),
        ("XNYS:ORCL", "0001341439", ("甲骨文", "Oracle")),
        ("XNYS:TSM", "0001046179", ("台积电", "Taiwan Semiconductor Manufacturing", "TSM ADR")),
        ("XNYS:BABA", "0001577552", ("阿里巴巴", "Alibaba")),
        ("XNAS:PDD", "0001737806", ("拼多多", "Pinduoduo", "PDD Holdings")),
        ("XNAS:NFLX", "0001065280", ("奈飞", "网飞", "Netflix")),
        ("XNYS:CRM", "0001108524", ("赛富时", "Salesforce")),
        ("XNAS:PLTR", "0001321655", ("帕兰蒂尔", "Palantir")),
        ("XNAS:ARM", "0001973239", ("安谋", "Arm Holdings")),
        ("XNAS:ASML", "0000937966", ("阿斯麦", "ASML Holding")),
        ("XNAS:MU", "0000723125", ("美光", "Micron Technology")),
        ("XNAS:QCOM", "0000804328", ("高通", "Qualcomm")),
        ("XNAS:JD", "0001549802", ("京东", "JD.com")),
        ("XNAS:BIDU", "0001329099", ("百度", "Baidu")),
        ("XNAS:NTES", "0001110646", ("网易", "NetEase")),
        ("XNYS:LLY", "0000059478", ("礼来", "Eli Lilly")),
        ("XNYS:JPM", "0000019617", ("摩根大通", "JPMorgan Chase", "JP Morgan")),
    ]
)


def resolve(
    query: ResolveQueryV3, extra: tuple[Issuer, ...] = (), *, for_follow_up: bool = False
) -> InputResolutionResultV3:
    # Fixture identities are public metadata. Never expose financial cells during resolution.
    candidates: dict[str, InstrumentResolveCandidateV3] = {}
    normalized = query.q.casefold()
    for doc in load_disclosures():
        if doc.company_id in candidates or doc.company_id not in {
            "demo-yuanchuan",
            "demo-hanjiang",
            "demo-donghai",
        }:
            continue
        code = doc.ticker.split(":")[1]
        names = (doc.ticker, doc.company_id, doc.display_name, *doc.aliases)
        match = next((n for n in names if n.casefold() in normalized), None)
        if match is None and re.search(rf"(?<!\d){code}(?!\d)", normalized):
            match = code
        if match is not None:
            candidates[doc.company_id] = InstrumentResolveCandidateV3(
                schema_version="3.0",
                ref=doc.company_id,
                display_name=doc.display_name,
                ticker=doc.ticker,
                kind="instrument",
                matched_alias=match,
                data_authenticity="synthetic_demo",
            )
    for keyword in ("制造业", "机械行业", "重工行业", "宏观经济", "利率", "通胀"):
        if keyword in normalized:
            candidates[keyword] = InstrumentResolveCandidateV3(
                schema_version="3.0",
                ref=keyword,
                display_name=keyword,
                kind="industry" if keyword.endswith("业") else "macro",
                matched_alias=keyword,
                data_authenticity="synthetic_demo",
            )
    original = unicodedata.normalize("NFKC", query.q).strip()
    phrase = original.casefold()
    domestic = re.search(
        r"兆易创新|(?<![a-z0-9_:.])(?:XSHG:603986|603986(?:\.SH)?)(?![a-z0-9_.])",
        original,
        re.I,
    )
    if domestic and query.as_of >= datetime(2016, 8, 18, tzinfo=UTC):
        candidates["XSHG:603986"] = InstrumentResolveCandidateV3(
            schema_version="3.0",
            ref="XSHG:603986",
            ticker="XSHG:603986",
            display_name="兆易创新",
            kind="instrument",
            matched_alias=domestic.group(),
            data_authenticity="dev_only_unverified",
        )
    incidental: dict[str, InstrumentResolveCandidateV3] = {}
    fuzzy = False
    for issuer in (*SEEDS, *extra):
        if issuer.known_at > query.as_of or (
            issuer.valid_until and issuer.valid_until <= query.as_of
        ):
            continue
        code = issuer.ref.split(":")[1]
        exact = re.search(r"(?<![a-z0-9.])" + re.escape(code.casefold()) + r"(?![a-z0-9.])", phrase)
        matched = next(
            (
                a
                for a in sorted(issuer.aliases, key=len, reverse=True)
                if a.casefold() != code.casefold()
                and a.casefold() in phrase
                and (
                    not for_follow_up
                    or not a.isascii()
                    or re.search(
                        r"(?<![a-z0-9])" + re.escape(a.casefold()) + r"(?![a-z0-9])", phrase
                    )
                )
            ),
            None,
        )
        destination = candidates
        if (
            issuer not in SEEDS
            and exact
            and not matched
            and phrase != code.casefold()
            and issuer.ref.casefold() not in phrase
        ):
            if not re.search(
                r"(?<![A-Za-z0-9.])" + re.escape(code) + r"(?![A-Za-z0-9.])", original
            ):
                continue
            destination = incidental
        if not exact and not matched:
            if len(phrase) < 3 or not any(a.casefold().startswith(phrase) for a in issuer.aliases):
                continue
            fuzzy = True
        destination.setdefault(
            issuer.ref,
            InstrumentResolveCandidateV3(
                schema_version="3.0",
                ref=issuer.ref,
                display_name=issuer.aliases[0],
                ticker=issuer.ref,
                kind="instrument",
                matched_alias=code if exact else matched or phrase,
                data_authenticity="dev_only_unverified",
            ),
        )
    if not any(c.kind == "instrument" for c in candidates.values()):
        candidates.update(incidental)
    hints = _hints(query)
    if for_follow_up:
        # The continuation already has a scope and a separate budget confirmation.
        return InputResolutionResultV3(
            schema_version="3.0",
            as_of=query.as_of,
            hints=hints,
            candidates=[c for c in candidates.values() if c.kind == "instrument"],
            needs_confirmation=fuzzy,
        )
    return InputResolutionResultV3(
        schema_version="3.0",
        as_of=query.as_of,
        candidates=list(candidates.values()),
        hints=hints,
        needs_confirmation=fuzzy
        or "XNYS:TSM" in candidates
        or len(candidates) > 1
        or len({h.unit for h in hints if h.unit}) > 1,
    )


def without_background(result: InputResolutionResultV3) -> InputResolutionResultV3:
    instruments = [c for c in result.candidates if c.kind == "instrument"]
    if (
        len(instruments) == 1
        and len(result.candidates) > 1
        and all(c.kind in ("instrument", "macro") for c in result.candidates)
        and instruments[0].ref != "XNYS:TSM"
        and len({h.unit for h in result.hints if h.unit}) <= 1
    ):
        return result.model_copy(update={"candidates": instruments, "needs_confirmation": False})
    return result
