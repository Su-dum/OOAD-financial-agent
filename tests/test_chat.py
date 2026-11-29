# -*- coding: utf-8 -*-
"""自然语言追问（C2）与条件修改（C1）的测试。

关键点：
  1. 没有 LLM 也必须能答（模板答案）；
  2. LLM 引用编号必须真实存在，编造就退回模板（与调查报告同一套规则）；
  3. 「改条件」的句子要解析成结构化动作，而不是当成闲聊回一句。
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.application.analysis_service import FinancialAnalyzer
from backend.app.application.conversation_service import (ChatContext,
                                                          ConversationAgent,
                                                          detect_intent)
from backend.app.domain.events import MarketEvent
from backend.app.domain.models import PriceRecord, PriceSeries


# ============================================================
# 测试替身
# ============================================================
DATES = [f"2026-05-{d:02d}" for d in range(1, 21)]
CLOSES = [100.0 * (1.1 if i % 2 == 0 else 0.95) ** (i // 2 + 1) for i in range(20)]


def make_series(code="600519", dates=None, closes=None):
    dates = dates or DATES
    closes = closes or CLOSES
    return PriceSeries(code=code, source="fake", records=[
        PriceRecord(code=code, date=d, open=c, high=c, low=c, close=c, volume=1000.0)
        for d, c in zip(dates, closes)])


class StubCatalog:
    def get(self, code):
        return dict(name="贵州茅台", industry_l1_name="食品饮料")

    def name_of(self, code):
        return "贵州茅台"

    def industry_of(self, code):
        return "食品饮料"


class StubMarket:
    def __init__(self, catalog=None):
        self.catalog = catalog or StubCatalog()

    def get_series(self, code, start, end, adjust="qfq", source=None,
                   require_returns=True):
        return make_series(code)

    def meta(self, code):
        return self.catalog.get(code)

    def name_of(self, code):
        return self.catalog.name_of(code)

    def industry_of(self, code):
        return self.catalog.industry_of(code)


class StubNoticeRepo:
    def __init__(self, rows):
        self.rows = rows

    def find_by_stock(self, code, start=None, end=None, limit=200):
        return self.rows[:limit]


class StubNewsRepo:
    def __init__(self, rows):
        self.rows = rows

    def find_by_stock(self, code, start=None, end=None, limit=20, min_confidence=0.85):
        return self.rows[:limit]


class StubMonitor:
    def __init__(self, events):
        self.events = events

    def scan(self, code, start, end, **kw):
        return list(self.events)


class FakeLLM:
    def __init__(self, payload=None, exc=None):
        self.payload = payload or {}
        self.exc = exc
        self.calls = 0
        self.last = ""

    def complete_json(self, prompt, system=None):
        self.calls += 1
        self.last = prompt
        if self.exc:
            raise self.exc
        return dict(self.payload)


def build(llm=None, notices=None, news=None, events=None, cross=None):
    cat = StubCatalog()
    analyzer = FinancialAnalyzer(StubMarket(cat), log=None)
    return ConversationAgent(
        analyzer,
        monitor=StubMonitor(events or []),
        notices=StubNoticeRepo(notices or []),
        news=StubNewsRepo(news or []),
        cross=cross,
        catalog=cat, llm=llm, log=None)


CTX = ChatContext(code="600519", start=DATES[0], end=DATES[-1])


def notice_row(title, notice_type="半年度报告全文", published_at="2026-05-10"):
    return dict(code="600519", title=title, notice_type=notice_type,
                published_at=published_at, url="http://x", source="eastmoney")


# ============================================================
# 1. 意图识别
# ============================================================
@pytest.mark.parametrize("q,expected", [
    ("最近表现怎么样？", "performance"),
    ("为什么 8 月 15 日放量？", "reason"),
    ("有哪些财报公告？", "notice"),
    ("和 000001 比较一下", "compare"),
    ("有什么新闻？", "news"),
    ("最近有异动吗", "events"),
    ("介绍下这只票", "overview"),
])
def test_detect_intent(q, expected):
    assert detect_intent(q) == expected


# ============================================================
# 2. 条件修改 -> 结构化动作
# ============================================================
def test_parse_threshold_action():
    agent = build()
    actions = agent.parse_actions("把跌幅阈值改成 3%", "600519")
    assert actions[0]["type"] == "set_alert"
    assert actions[0]["params"] == {"drop": -0.03}


def test_parse_surge_threshold_action():
    actions = build().parse_actions("涨幅阈值调到 8%", "600519")
    assert actions[0]["params"] == {"surge": 0.08}


@pytest.mark.parametrize("q,days", [
    ("看近半年", 183),          # 半年 = 6 个月，不是 6 年
    ("看近 3 个月", 90),
    ("看近 2 年", 730),
    ("看近 2 周", 14),
])
def test_parse_range_action(q, days):
    actions = build().parse_actions(q, "600519")
    assert [a["type"] for a in actions] == ["set_range"]
    assert actions[0]["days"] == days


def test_parse_watchlist_action():
    actions = build().parse_actions("把 000001 加入自选", "600519")
    assert actions == [{"type": "add_watchlist", "code": "000001",
                        "describe": "把 000001 加入自选"}]


def test_parse_actions_ignores_plain_questions():
    assert build().parse_actions("最近表现怎么样？", "600519") == []


# ============================================================
# 3. 数据快照与模板答案
# ============================================================
def test_answer_without_llm_uses_template_and_citations():
    body = build(events=[MarketEvent(
        code="600519", name="贵州茅台", event_type="price_drop",
        trade_date=DATES[-1], detected_at="now", severity="high",
        value=-0.06, threshold=-0.05, detail="单日下跌 6%", rule_name="threshold")],
        notices=[notice_row("2026年半年度报告")]).answer("最近表现怎么样？", CTX)

    assert body["answer"]
    assert body["llm_meta"]["enabled"] is False
    ids = body["cited_evidence_ids"]
    assert ids and all(1 <= i <= len(body["evidences"]) for i in ids)
    kinds = [e["kind"] for e in body["evidences"]]
    assert kinds[0] == "indicator"
    assert "event" in kinds and "notice" in kinds


def test_answer_handles_no_data_gracefully():
    class EmptyMarket(StubMarket):
        def get_series(self, *a, **k):
            return None

    analyzer = FinancialAnalyzer(EmptyMarket(), log=None)
    agent = ConversationAgent(analyzer, monitor=StubMonitor([]),
                              notices=StubNoticeRepo([]), news=StubNewsRepo([]),
                              catalog=StubCatalog(), llm=None, log=None)
    body = agent.answer("最近怎么样？", CTX)
    assert "没有取到" in body["answer"]
    assert body["evidences"] == []


def test_reason_intent_states_gap_without_cop_out():
    """没查到信息时：如实说明缺什么 + 给出下一步，而不是用「无法判断」收尾。"""
    body = build().answer("为什么下跌？", CTX)
    ans = body["answer"]
    assert "没有检索到" in ans
    assert ("扩大时间窗" in ans) or ("行业对比" in ans)
    assert "无法证明" not in ans


# ============================================================
# 4. LLM 路径与引用校验
# ============================================================
def test_llm_answer_with_valid_citations_is_used():
    llm = FakeLLM({"answer": "区间上涨且无重大公告 [1]", "cited_evidence_ids": [1],
                   "insufficient_evidence": False, "confidence": 0.7})
    body = build(llm=llm).answer("最近表现怎么样？", CTX)
    assert body["answer"] == "区间上涨且无重大公告 [1]"
    assert body["cited_evidence_ids"] == [1]
    assert body["llm_meta"]["degraded"] is False
    assert "[1]" in llm.last                       # 证据编号化


def test_hallucinated_citation_falls_back_to_template():
    llm = FakeLLM({"answer": "编造的结论 [9]", "cited_evidence_ids": [9],
                   "insufficient_evidence": False})
    body = build(llm=llm).answer("为什么上涨？", CTX)
    assert body["llm_meta"]["degraded"] is True
    assert "编造的结论" not in body["answer"]
    assert body["answer"]                       # 仍给出模板答案


def test_llm_exception_falls_back_to_template():
    body = build(llm=FakeLLM(exc=RuntimeError("网关 502"))).answer("最近怎么样？", CTX)
    assert body["llm_meta"]["degraded"] is True
    assert "502" in body["llm_meta"]["reason"]
    assert body["answer"]


def test_llm_prompt_contains_history_and_actions():
    llm = FakeLLM({"answer": "已调整 [1]", "cited_evidence_ids": [1]})
    ctx = ChatContext(code="600519", start=DATES[0], end=DATES[-1],
                      history=[dict(role="user", content="先看三个月")])
    build(llm=llm).answer("把跌幅阈值改成 3%", ctx)
    assert "对话历史" in llm.last and "先看三个月" in llm.last
    assert "系统已执行的配置变更" in llm.last


def test_actions_are_reported_in_response():
    body = build().answer("把跌幅阈值改成 3%，看近半年", CTX)
    kinds = {a["type"] for a in body["actions"]}
    assert kinds == {"set_alert", "set_range"}

# ============================================================
# 证据标题必须用中文事件名（不能把 notice_earnings 摆到用户面前）
# ============================================================
def test_event_evidence_title_uses_chinese_label():
    ev = MarketEvent(code="600519", name="贵州茅台", event_type="notice_earnings",
                     trade_date="2026-05-10", detected_at="", severity="medium",
                     detail="财报披露：半年度报告", rule_name="notice_event")
    agent = build(events=[ev])
    body = agent.answer("为什么出现异动？", CTX)
    titles = [e["title"] for e in body["evidences"] if e["kind"] == "event"]
    assert titles, "应有事件类证据"
    assert "财报披露" in titles[0]
    assert "notice_earnings" not in titles[0]


# ============================================================
# 名称识别：追问里说「平安银行」而不是 000001（跨标的追问）
# ============================================================
class NameCatalog(StubCatalog):
    """在 StubCatalog 上加名称索引（真实 CsvStockCatalog 的能力）。"""

    NAMES = {"600519": "贵州茅台", "000001": "平安银行",
             "600000": "浦发银行", "300750": "宁德时代"}

    def get(self, code):
        n = self.NAMES.get(str(code))
        return dict(name=n, industry_l1_name="食品饮料") if n else {}

    def name_of(self, code):
        return self.NAMES.get(str(code), "")

    def find_codes_by_name(self, text, limit=3, min_len=2):
        hits = [(str(text).find(n), c) for c, n in self.NAMES.items()
                if n and n in str(text)]
        return [c for _, c in sorted(h for h in hits if h[0] >= 0)][:limit]


def agent_with_names():
    cat = NameCatalog()
    return ConversationAgent(FinancialAnalyzer(StubMarket(catalog=cat), log=None),
                             monitor=StubMonitor([]), notices=None, news=None,
                             llm=None, catalog=cat, log=None)


def test_name_in_question_is_resolved_to_other_codes():
    """「和五粮液…」这类问题：名称要能被识别成代码。"""
    agent = agent_with_names()
    ctx = ChatContext(code="600519", start=DATES[0], end=DATES[-1])
    assert agent._other_codes("平安银行怎么样", ctx) == ["000001"]
    assert agent._other_codes("浦发银行 和 平安银行 哪个好", ctx) == ["600000", "000001"]


def test_own_name_is_not_treated_as_other():
    """问到主标的自己的名字时，不该被当成「其它标的」。"""
    agent = agent_with_names()
    ctx = ChatContext(code="600519", start=DATES[0], end=DATES[-1])
    assert agent._other_codes("贵州茅台怎么样", ctx) == ["600519"]
    # snapshot 里会被 `others = [c for c in others if c != ctx.code]` 过滤掉
    snap = agent.snapshot(ctx, agent._other_codes("贵州茅台怎么样", ctx))
    assert all("cross" != e.kind for e in snap.evidences)


def test_code_still_works_alongside_names():
    agent = agent_with_names()
    ctx = ChatContext(code="600519", start=DATES[0], end=DATES[-1])
    assert set(agent._other_codes("和 300750 对比一下", ctx)) == {"300750"}
    assert set(agent._other_codes("和 300750 还有平安银行比", ctx)) == {"300750", "000001"}


def test_other_stock_gets_its_own_indicator_evidence():
    """提到的其它标的要有自己的指标证据，否则模型只能说「没有数据」。"""
    agent = agent_with_names()
    ctx = ChatContext(code="600519", start=DATES[0], end=DATES[-1])
    snap = agent.snapshot(ctx, ["000001"])
    titles = [e.title for e in snap.evidences]
    assert any("平安银行" in t and "指标" in t for t in titles), titles
    # 审计：主标的与对手各有一条 indicator 证据
    assert sum(1 for e in snap.evidences if e.kind == "indicator") >= 2


def test_agent_without_name_finder_does_not_crash():
    """老 catalog 没有 find_codes_by_name 时要能降级（只认代码）。"""
    agent = ConversationAgent(FinancialAnalyzer(StubMarket(), log=None),
                              monitor=StubMonitor([]), notices=None, news=None,
                              llm=None, catalog=StubCatalog(), log=None)
    ctx = ChatContext(code="600519", start=DATES[0], end=DATES[-1])
    assert agent._other_codes("平安银行怎么样", ctx) == []
    assert agent._other_codes("和 300750 比", ctx) == ["300750"]


# ============================================================
# 改阈值：中文数字也要能识别（「百分之三」曾被漏掉）
# ============================================================
@pytest.mark.parametrize("question,params", [
    ("把跌幅阈值改成 3%", {"drop": -0.03}),
    ("把跌幅阈值改为百分之三", {"drop": -0.03}),          # 截图里失败的那句
    ("把阈值改成百分之三点五", {"drop": -0.035}),
    ("跌 3 个点提醒我", {"drop": -0.03}),
    ("阈值改成百分之十五", {"drop": -0.15}),
    ("涨百分之五提醒我", {"surge": 0.05}),
])
def test_threshold_parsing_accepts_chinese_numerals(question, params):
    acts = build().parse_actions(question, "600519")
    assert len(acts) == 1, acts
    assert acts[0]["type"] == "set_alert"
    assert acts[0]["params"] == params


@pytest.mark.parametrize("question", [
    "近 3 个月怎么样",        # 3 是区间月数，不是阈值
    "最近表现如何",
    "把跌幅阈值改成 50%",      # 超出 [0.5%, 30%]
    "改成 0.2%",
])
def test_non_threshold_or_out_of_range_yields_no_alert_action(question):
    acts = build().parse_actions(question, "600519")
    assert all(a["type"] != "set_alert" for a in acts), acts


def test_range_word_not_mistaken_for_threshold():
    """「近 3 个月」只能产生 set_range，不能同时被当成改阈值。"""
    acts = build().parse_actions("近 3 个月", "600519")
    assert [a["type"] for a in acts] == ["set_range"]
    assert acts[0]["days"] == 90
