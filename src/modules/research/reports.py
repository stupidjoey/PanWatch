"""研报深度解析器 — 行业过滤 → PDF 下载 → pypdf 提取 → LLM 提炼 → 落库。

输出 JSON + Markdown 双存:
- JSON: research_reports.raw_data (给 agent 吃,字段丰富)
- Markdown: research_reports.content_md (给人看,研报速读卡)

行业白名单(老大确认,2026-08-02):
保留: 公用事业 / 有色金属 / 通信 / 计算机 / 电子 / 机械设备 / 银行 / 石油化工 / AI
过滤: 农林牧渔 / 食品饮料 / 耐用消费 / 新消费 / 医药 / 房地产 / 汽车 / 煤炭 等
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# ---- 行业白名单(标题关键词) ----
# 命中任一关键词 → 保留;否则过滤
INDUSTRY_WHITELIST = [
    "公用事业", "电力", "电网", "特高压", "储能", "水电", "核电", "新能源运营",
    "有色金属", "铜", "铝", "锂",
    "通信", "光模块", "算力", "数据中心", "IDC", "液冷", "服务器",
    "计算机", "AI", "人工智能", "大模型", "半导体", "芯片", "电子",
    "机械设备", "工程机械", "工业机器人",
    "银行", "非银金融", "证券", "保险",
    "石油化工", "天然气", "油气", "石化",
    "军工", "国防",
]

# 明确过滤词(即使含白名单词也过滤,防误伤)
INDUSTRY_BLACKLIST = [
    "汽车整车", "乘用车", "食品饮料", "白酒", "农林牧渔", "生猪",
    "房地产", "医药", "医疗", "消费", "零售", "纺织", "家电", "旅游",
]


def filter_by_industry(title: str) -> tuple[bool, str]:
    """按行业白名单过滤研报标题。

    Returns:
        (是否保留, 理由)
    """
    if not title:
        return False, "空标题"
    # 先查黑名单(明确不感兴趣的行业)
    for kw in INDUSTRY_BLACKLIST:
        if kw in title:
            return False, f"黑名单行业: {kw}"
    # 再查白名单
    for kw in INDUSTRY_WHITELIST:
        if kw in title:
            return True, f"白名单行业: {kw}"
    return False, "行业不在白名单"


# 从标题提取券商和行业,如 "[国金证券]公用事业行业研究:xxx" → 国金证券 / 公用事业
_BROKER_RE = re.compile(r"\[([^\]]{2,12}?)\]")
_INDUSTRY_RE = re.compile(r"(?:\[[^\]]*\])?\s*(.{2,10}?)(?:行业研究|行业周报|行业月报|行业深度|行业点评|行业跟踪|行业专题|行业日报)")


def extract_meta_from_title(title: str) -> tuple[str, str]:
    """提取 (券商, 行业)。"""
    broker = ""
    m = _BROKER_RE.search(title)
    if m:
        broker = m.group(1).strip()
    industry = ""
    m2 = _INDUSTRY_RE.search(title)
    if m2:
        industry = m2.group(1).strip()
    return broker, industry


def download_pdf(pdf_url: str, timeout_s: float = 60.0) -> bytes | None:
    """下载研报 PDF,失败返回 None。"""
    if not pdf_url or not pdf_url.startswith("http"):
        return None
    try:
        with httpx.Client(timeout=timeout_s, verify=False, follow_redirects=True) as c:
            resp = c.get(pdf_url)
            if resp.status_code == 200 and resp.content[:4] == b"%PDF":
                return resp.content
    except Exception as e:
        logger.warning(f"[研报] PDF 下载失败 {pdf_url[:80]}: {e}")
    return None


def extract_pdf_text(pdf_bytes: bytes, max_chars: int = 60000) -> str:
    """pypdf 提取 PDF 文本,截断到 max_chars。"""
    try:
        from pypdf import PdfReader
        import io
        reader = PdfReader(io.BytesIO(pdf_bytes))
        parts = []
        total = 0
        for page in reader.pages:
            try:
                t = page.extract_text() or ""
            except Exception:
                t = ""
            parts.append(t)
            total += len(t)
            if total >= max_chars:
                break
        text = "\n".join(parts)
        # 清理多余空白
        text = re.sub(r"\n{3,}", "\n\n", text)
        text = re.sub(r"[ \t]{2,}", " ", text)
        return text[:max_chars]
    except Exception as e:
        logger.warning(f"[研报] PDF 文本提取失败: {e}")
        return ""


# ---- LLM 提炼 Prompt ----

EXTRACTION_SYSTEM_PROMPT = """你是研报分析专家。把券商研报原文提炼成结构化 JSON,字段尽量完整,不遗漏研报细节。
输出必须是**合法 JSON 对象**(不要 markdown 代码块包裹,不要多余文字)。

JSON 结构:
{
  "meta": {
    "title": "研报标题",
    "broker": "券商名",
    "analyst_team": ["分析师1"],
    "publish_date": "YYYY-MM-DD",
    "industry": "行业",
    "report_type": "行业深度/周报/点评/首次覆盖/跟踪",
    "report_level": "深度/普通",
    "page_count": 数字,
    "raw_text_length": 数字
  },
  "rating": {
    "rating": "买入/增持/中性/减持/卖出(或行业评级)",
    "target_price": 数字或null,
    "target_price_range": {"low": 数字, "high": 数字},
    "current_price": 数字或null,
    "upside_pct": 数字或null,
    "rating_change": "上调/维持/下调/首次/无",
    "previous_rating": "此前评级或null",
    "key_factors": ["评级依据1", "评级依据2"]
  },
  "core_view": {
    "one_sentence": "一句话核心观点",
    "investment_logic": ["投资逻辑1", "投资逻辑2"],
    "key_conclusions": ["关键结论1", "关键结论2"]
  },
  "industry_analysis": {
    "market_size": "市场规模描述",
    "market_size_num": {"value": 数字, "unit": "亿元", "year": 年份},
    "growth_rate": "行业增速描述",
    "competition": "竞争格局描述",
    "supply_demand": "供需分析",
    "policy": "政策影响",
    "cycle_position": "周期位置",
    "industry_trends": ["行业趋势1"],
    "industry_chain": {"upstream": "上游", "midstream": "中游", "downstream": "下游"}
  },
  "company_analysis": {
    "main_business": "主营业务",
    "business_structure": [{"segment": "业务分部", "revenue_share": "占比", "growth": "增速"}],
    "competitive_advantage": "竞争优势",
    "moat": "护城河",
    "orders_backlog": "订单/在手订单",
    "capacity_expansion": "扩产/资本开支",
    "customer_structure": "客户结构",
    "management": "管理层/治理"
  },
  "financial_forecast": {
    "revenue": {"2025A": 数字, "2026E": 数字, "2027E": 数字},
    "net_profit": {"2025A": 数字, "2026E": 数字, "2027E": 数字},
    "eps": {"2025A": 数字, "2026E": 数字, "2027E": 数字},
    "roe": {"2025A": 数字, "2026E": 数字, "2027E": 数字},
    "gross_margin": {"2025A": 数字, "2026E": 数字, "2027E": 数字},
    "growth_rates": {"revenue_yoy": "营收增速", "profit_yoy": "利润增速"},
    "notes": "预测备注"
  },
  "valuation": {
    "pe": {"current": 数字, "2026E": 数字, "2027E": 数字},
    "pb": {"current": 数字},
    "peg": 数字,
    "dividend_yield": 数字,
    "comparable_companies": [{"name": "公司", "pe": 数字, "pb": 数字, "notes": "备注"}],
    "valuation_method": "估值方法(PE/PB/DCF/PS等)",
    "historical_band": "历史估值区间"
  },
  "key_data": [
    {"metric": "指标名", "value": "数值", "unit": "单位", "change": "同比/环比变化", "period": "时间", "context": "说明"}
  ],
  "catalysts": [{"event": "催化剂事件", "expected_time": "预期时间", "impact": "影响"}],
  "risk_factors": [{"risk": "风险", "impact": "影响", "probability": "高/中/低"}],
  "related_stocks": [
    {"symbol": "代码", "name": "公司名", "market": "CN/HK/US", "mention_context": "提及内容", "rating": "评级", "target_price": 数字}
  ],
  "extraction_quality": {
    "confidence": 0.0到1.0,
    "missing_fields": ["缺失字段"],
    "notes": "备注"
  }
}

规则:
- 数字字段没有就填 null,不要编造
- related_stocks 从研报提到的公司提取,有代码给代码,没有代码给名称
- key_data 尽量多提取研报里的具体数字(价格、增速、市占率、产量等)
- 行业研报没有具体公司时,company_analysis 填 null 或空对象
- confidence 反映你对提取完整度的把握
- 全文用中文"""


def render_markdown(data: dict) -> str:
    """把提炼的 JSON 渲染成人类可读的研报速读卡(Markdown)。"""
    meta = data.get("meta", {})
    rating = data.get("rating", {})
    core = data.get("core_view", {})
    industry = data.get("industry_analysis", {})
    company = data.get("company_analysis", {})
    fin = data.get("financial_forecast", {})
    val = data.get("valuation", {})
    key_data = data.get("key_data", [])
    cats = data.get("catalysts", [])
    risks = data.get("risk_factors", [])
    stocks = data.get("related_stocks", [])
    qual = data.get("extraction_quality", {})

    lines = []
    # 标题区
    title = meta.get("title", "研报")
    broker = meta.get("broker", "")
    rtype = meta.get("report_type", "")
    rating_label = rating.get("rating", "")
    rating_str = f" · **{rating_label}**" if rating_label else ""
    lines.append(f"# 📄 {title}")
    meta_parts = [p for p in [broker, rtype, meta.get("publish_date", "")] if p]
    if meta_parts:
        lines.append(f"*{(' | '.join(meta_parts))}*")
    if rating_label:
        tp = rating.get("target_price")
        tp_str = f", 目标价 {tp}" if tp else ""
        conf = qual.get("confidence")
        conf_str = f" · 提取置信度 {conf:.0%}" if isinstance(conf, (int, float)) else ""
        lines.append(f"\n**评级: {rating_label}{tp_str}**{conf_str}")
    lines.append("")

    # 核心观点
    if core.get("one_sentence"):
        lines.append(f"### 🎯 核心观点\n{core['one_sentence']}")
    if core.get("investment_logic"):
        lines.append("\n**投资逻辑:**")
        for i, l in enumerate(core["investment_logic"], 1):
            lines.append(f"{i}. {l}")
    if core.get("key_conclusions"):
        lines.append("\n**关键结论:**")
        for c in core["key_conclusions"]:
            lines.append(f"- {c}")
    lines.append("")

    # 行业分析
    ia_fields = [
        ("market_size", "市场规模"), ("growth_rate", "行业增速"),
        ("competition", "竞争格局"), ("supply_demand", "供需"),
        ("policy", "政策"), ("cycle_position", "周期位置"),
    ]
    has_ia = any(industry.get(k) for k, _ in ia_fields)
    if has_ia:
        lines.append("### 🏭 行业分析")
        for k, label in ia_fields:
            v = industry.get(k)
            if v:
                lines.append(f"- **{label}**: {v}")
        if industry.get("industry_trends"):
            lines.append(f"- **趋势**: {'; '.join(industry['industry_trends'])}")
        chain = industry.get("industry_chain") or {}
        if any(chain.values()):
            lines.append(
                f"- **产业链**: 上游 {chain.get('upstream','—')} → "
                f"中游 {chain.get('midstream','—')} → 下游 {chain.get('downstream','—')}"
            )
        lines.append("")

    # 公司分析
    if company:
        lines.append("### 🏢 公司分析")
        for k, label in [
            ("main_business", "主营业务"), ("competitive_advantage", "竞争优势"),
            ("moat", "护城河"), ("orders_backlog", "订单"),
            ("capacity_expansion", "扩产"), ("customer_structure", "客户结构"),
            ("management", "管理层"),
        ]:
            v = company.get(k)
            if v:
                lines.append(f"- **{label}**: {v}")
        bs = company.get("business_structure") or []
        if bs:
            lines.append("- **业务结构**:")
            for seg in bs:
                lines.append(f"  - {seg.get('segment','')} ({seg.get('revenue_share','—')}, 增速 {seg.get('growth','—')})")
        lines.append("")

    # 财务预测
    if fin and any(fin.values()):
        lines.append("### 📊 财务预测")
        for k, label in [
            ("revenue", "营收"), ("net_profit", "净利润"),
            ("eps", "EPS"), ("roe", "ROE"), ("gross_margin", "毛利率"),
        ]:
            v = fin.get(k)
            if v and isinstance(v, dict):
                items = " | ".join(f"{y}: {val}" for y, val in v.items() if val is not None)
                if items:
                    lines.append(f"- **{label}**: {items}")
        if fin.get("growth_rates"):
            lines.append(f"- **增速**: {fin['growth_rates']}")
        if fin.get("notes"):
            lines.append(f"- 备注: {fin['notes']}")
        lines.append("")

    # 估值
    if val:
        lines.append("### 💰 估值")
        if val.get("pe"):
            lines.append(f"- **PE**: {val['pe']}")
        if val.get("pb"):
            lines.append(f"- **PB**: {val['pb']}")
        if val.get("peg") is not None:
            lines.append(f"- **PEG**: {val['peg']}")
        if val.get("dividend_yield") is not None:
            lines.append(f"- **股息率**: {val['dividend_yield']}%")
        if val.get("valuation_method"):
            lines.append(f"- **方法**: {val['valuation_method']}")
        comps = val.get("comparable_companies") or []
        if comps:
            lines.append("- **可比公司**:")
            for c in comps:
                lines.append(f"  - {c.get('name','')} (PE {c.get('pe','—')}, PB {c.get('pb','—')})")
        lines.append("")

    # 关键数据
    if key_data:
        lines.append("### 🔢 关键数据")
        for d in key_data[:20]:
            metric = d.get("metric", "")
            value = d.get("value", "")
            unit = d.get("unit", "")
            change = d.get("change", "")
            period = d.get("period", "")
            bits = [metric, value, unit, change, period]
            lines.append(f"- {' '.join(b for b in bits if b)}")
            if d.get("context"):
                lines.append(f"  - {d['context']}")
        lines.append("")

    # 催化剂与风险
    if cats:
        lines.append("### ⚡ 催化剂")
        for c in cats:
            t = c.get("expected_time", "")
            lines.append(f"- **{c.get('event','')}**" + (f" (~{t})" if t else "") + (f" — {c.get('impact','')}" if c.get('impact') else ""))
        lines.append("")
    if risks:
        lines.append("### ⚠️ 风险")
        for r in risks:
            prob = r.get("probability", "")
            lines.append(f"- **{r.get('risk','')}**" + (f" [{prob}]" if prob else "") + (f" — {r.get('impact','')}" if r.get('impact') else ""))
        lines.append("")

    # 关联个股
    if stocks:
        lines.append("### 🔗 关联个股")
        for s in stocks:
            tp = s.get("target_price")
            tp_str = f", 目标价 {tp}" if tp else ""
            lines.append(f"- {s.get('name','')} ({s.get('symbol','')}){tp_str}" + (f" — {s.get('mention_context','')}" if s.get('mention_context') else ""))
        lines.append("")

    # 质量备注
    if qual.get("missing_fields"):
        lines.append(f"\n---\n_⚠️ 提取缺失: {', '.join(qual['missing_fields'])}_")
    if qual.get("notes"):
        lines.append(f"_{qual['notes']}_")

    return "\n".join(lines)


async def parse_research_report(
    ai_client,
    item,
    pdf_bytes: bytes | None,
    report_id: str,
) -> dict[str, Any]:
    """单条研报: PDF 文本 → LLM 提炼 JSON → 渲染 Markdown。

    Args:
        ai_client: AIClient 实例
        item: ResearchReportItem
        pdf_bytes: PDF 二进制(可 None,则用摘要)
        report_id: 落库用 report_id
    """
    # 1. 提取文本:优先 PDF 全文,失败 fallback 到 FreshRSS 摘要
    pdf_text = ""
    if pdf_bytes:
        pdf_text = extract_pdf_text(pdf_bytes)
    source_text = pdf_text or item.summary
    if not source_text:
        raise ValueError("无可用文本(既无 PDF 也无摘要)")

    # 2. LLM 提炼
    user_prompt = (
        f"研报标题: {item.title}\n"
        f"PDF 链接: {item.pdf_url}\n"
        f"来源摘要: {item.summary[:2000]}\n\n"
        f"===== 研报全文(截断) =====\n{source_text}\n\n"
        f"请按系统要求输出结构化 JSON。"
    )
    resp_text = await ai_client.chat(
        system_prompt=EXTRACTION_SYSTEM_PROMPT,
        user_content=user_prompt,
        temperature=0.1,
    )
    # 清理可能的 markdown 代码块包裹
    resp_text = resp_text.strip()
    if resp_text.startswith("```"):
        resp_text = re.sub(r"^```(?:json)?\s*", "", resp_text)
        resp_text = re.sub(r"\s*```$", "", resp_text)
    try:
        data = json.loads(resp_text)
    except json.JSONDecodeError as e:
        logger.warning(f"[研报] LLM 输出非 JSON,尝试截取: {e}")
        # 尝试截取第一个 { 到最后一个 }
        start = resp_text.find("{")
        end = resp_text.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(resp_text[start:end + 1])
            except json.JSONDecodeError:
                raise ValueError(f"LLM 输出无法解析为 JSON: {resp_text[:200]}")
        else:
            raise ValueError(f"LLM 输出无法解析为 JSON: {resp_text[:200]}")

    # 3. 补全 meta
    meta = data.setdefault("meta", {})
    meta.setdefault("title", item.title)
    if not meta.get("broker"):
        broker, _ = extract_meta_from_title(item.title)
        meta["broker"] = broker
    meta.setdefault("pdf_url", item.pdf_url)
    meta["raw_text_length"] = len(source_text)
    data["meta"] = meta

    # 4. 渲染 Markdown
    content_md = render_markdown(data)
    return {
        "data": data,
        "content_md": content_md,
        "cost_estimate": 0.0,  # 由 cost_tracker 或调用方统计
    }


async def run_research_pipeline(
    ai_client,
    feed_id: str = "feed/212",
    n: int = 30,
    max_parse: int = 10,
    force: bool = False,
    hours: int = 24,
) -> dict[str, Any]:
    """完整流水线: 拉列表 → 时间窗过滤(按 feed publish date,默认最近24h) → 行业过滤 → PDF 下载 → 解析 → 落库。

    Args:
        hours: 只看最近 N 小时内新增到 feed 的研报,历史的不读(2026-08-03 老大要求,简单稳定优先)

    Returns:
        统计: {total, too_old, kept, filtered, parsed, failed, skipped_existing}
    """
    import time

    from src.collectors.freshrss_collector import FreshRSSClient
    from src.platform.persistence.database import SessionLocal
    from src.platform.persistence.models import ResearchReport

    client = FreshRSSClient()
    fetched = client.fetch_items(feed_id, n=n)

    stats = {"total": len(fetched), "too_old": 0, "kept": 0, "filtered": 0, "parsed": 0, "failed": 0, "skipped_existing": 0}

    # 时间窗过滤: 只保留最近 hours 小时内新增到 feed 的研报(历史的不读)
    # 直接用 feed 的 publish date(publish_ts),crawl_ts 仅作缺失兜底——不解析 PDF 判断时间,简单稳定
    cutoff = time.time() - hours * 3600
    items = []
    for it in fetched:
        ts = it.publish_ts or it.crawl_ts
        if ts and ts >= cutoff:
            items.append(it)
        else:
            stats["too_old"] += 1
    if stats["too_old"]:
        logger.info(f"[研报] 时间窗过滤: 拉取 {len(fetched)} 条,跳过 {stats['too_old']} 条超过 {hours}h 的旧条目")

    db = SessionLocal()
    try:
        for item in items:
            # 1. 行业过滤
            keep, reason = filter_by_industry(item.title)
            if not keep:
                stats["filtered"] += 1
                # 记录被过滤(轻量)
                _save_filtered(db, item, reason)
                continue
            stats["kept"] += 1

            # 2. 去重:已解析过就跳过
            if not force:
                exist = (
                    db.query(ResearchReport)
                    .filter(ResearchReport.report_id == item.external_id)
                    .first()
                )
                if exist:
                    stats["skipped_existing"] += 1
                    continue

            # 3. PDF 下载
            pdf_bytes = download_pdf(item.pdf_url)
            try:
                result = await parse_research_report(
                    ai_client=ai_client,
                    item=item,
                    pdf_bytes=pdf_bytes,
                    report_id=item.external_id,
                )
            except Exception as e:
                stats["failed"] += 1
                logger.warning(f"[研报] 解析失败 {item.title[:50]}: {e}")
                _save_failed(db, item, str(e))
                continue

            # 4. 落库
            data = result["data"]
            meta = data.get("meta", {})
            broker, industry = extract_meta_from_title(item.title)
            report = ResearchReport(
                report_id=item.external_id,
                title=item.title,
                broker=meta.get("broker") or broker,
                industry=meta.get("industry") or industry,
                report_type=meta.get("report_type", ""),
                publish_date=meta.get("publish_date", ""),
                pdf_url=item.pdf_url,
                source="freshrss",
                content_md=result["content_md"],
                raw_data=data,
                status="parsed",
                confidence=float((data.get("extraction_quality") or {}).get("confidence", 0.0) or 0.0),
                cost_usd=result.get("cost_estimate", 0.0),
            )
            db.add(report)
            db.commit()
            stats["parsed"] += 1
            logger.info(f"[研报] 已解析 #{stats['parsed']}: {item.title[:60]}")

            # 5. 限量
            if stats["parsed"] >= max_parse:
                break
    finally:
        db.close()

    return stats


def _save_filtered(db, item, reason: str) -> None:
    """记录被过滤的研报(轻量,避免每次重拉都重复处理)。"""
    from src.platform.persistence.models import ResearchReport
    exist = (
        db.query(ResearchReport)
        .filter(ResearchReport.report_id == item.external_id)
        .first()
    )
    if exist:
        return
    report = ResearchReport(
        report_id=item.external_id,
        title=item.title,
        status="filtered",
        filter_reason=reason,
        pdf_url=item.pdf_url,
        source="freshrss",
    )
    db.add(report)
    db.commit()


def _save_failed(db, item, error: str) -> None:
    from src.platform.persistence.models import ResearchReport
    exist = (
        db.query(ResearchReport)
        .filter(ResearchReport.report_id == item.external_id)
        .first()
    )
    if exist:
        exist.status = "failed"
        exist.filter_reason = error[:200]
        db.commit()
        return
    report = ResearchReport(
        report_id=item.external_id,
        title=item.title,
        status="failed",
        filter_reason=error[:200],
        pdf_url=item.pdf_url,
        source="freshrss",
    )
    db.add(report)
    db.commit()
