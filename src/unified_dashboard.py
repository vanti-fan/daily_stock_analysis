"""Build one report from the same verified data in production and replay."""
from dataclasses import dataclass
from pathlib import Path
import re
from subprocess import SubprocessError
from types import SimpleNamespace

from src import financial_dashboard as fd
from src.archive_replay import ReplayError, load_batch
from src.data_quality_manager import attach_quality, unavailable_quality, write_report

_GROUPS = (("snapshot", "客观行情"), ("technical", "技术指标"), ("fundamentals", "基本面与估值"))
_LABELS = {
    "price": "现价", "open": "开盘", "high": "最高", "low": "最低", "previous_close": "昨收",
    "change_pct": "涨跌幅", "change_amount": "涨跌额", "volume": "成交量", "amount": "成交额",
    "volume_ratio": "量比", "turnover_rate": "换手率", "amplitude": "振幅",
    "pe_ratio": "市盈率", "pb_ratio": "市净率", "total_market_cap": "总市值", "float_market_cap": "流通市值",
    "change_60d": "60日涨跌幅", "high_52w": "52周最高", "low_52w": "52周最低",
    "macd_dif": "MACD DIF", "macd_dea": "MACD DEA", "macd_bar": "MACD 柱",
    "bias_ma5": "MA5 乖离率", "bias_ma10": "MA10 乖离率", "bias_ma20": "MA20 乖离率",
    "volume_ratio_5d": "5日量比", "trend_strength": "趋势强度", "signal_score": "技术信号评分",
    "profit_ratio": "获利比例", "avg_cost": "平均成本", "cost_90_low": "90%成本下限",
    "cost_90_high": "90%成本上限", "cost_70_low": "70%成本下限", "cost_70_high": "70%成本上限",
    "concentration_90": "90%集中度", "concentration_70": "70%集中度",
}
_RESEARCH_TEXT = {
    "analysis_summary": "分析摘要", "key_points": "核心看点", "risk_warning": "风险提示",
    "trend_analysis": "走势观点", "short_term_outlook": "短期观点", "medium_term_outlook": "中期观点",
    "technical_analysis": "技术观点", "volume_analysis": "量能观点", "pattern_analysis": "形态观点",
    "fundamental_analysis": "基本面观点", "company_highlights": "公司看点", "news_summary": "消息面观点",
}
_COLUMNS = ("字段", "数值", "质量", "交易日", "来源")


@dataclass
class Dashboard:
    batch_id: str
    pages: list
    markdown: str
    quality: dict
    health: dict
    sources: list
    limitations: list
    replayable: bool


@dataclass
class DashboardOutput:
    directory: Path
    manifest: dict


def _markdown_table(headers, rows):
    def row(items):
        cells = [str(v if v is not None else fd.MISSING).replace("|", "&#124;").replace("\n", " ") for v in items]
        return "| " + " | ".join(cells) + " |"

    return "\n".join([row(headers), row(["---"] * len(headers)), *(row(values) for values in rows)])


def _field_rows(fields):
    return [
        [_LABELS.get(key, key.upper()), fd.quality_metric(field, key), fd.quality_label(field.get("status")),
         field.get("trade_date") or fd.MISSING, field.get("source") or fd.MISSING]
        for key, field in fields.items()
    ]


def _member(batch, kind, query_id):
    return next(
        ((batch.root / item["manifest"]).parent for item in batch.index
         if item["kind"] == kind and item["query_id"] == query_id),
        None,
    )


def _market(batch, stamp):
    market = batch.manifest.get("market")
    if market is None:
        return [], []
    folder = _member(batch, "market", market["query_id"])
    markdown = [f"## 市场环境 · {market['region']}"]
    pages = []
    if folder:
        payload = batch.read_json(folder, "market_data.json") or {}
        text = (batch.read_json(folder, "market_research.json") or {}).get("markdown_report") or ""
        # Only the audited A-share structured payload is used for objective market cards.
        scope = payload.get("markets", {}).get("cn", payload)
        if scope.get("market_data_quality_version") == "2.4.4" and scope.get("region") == "cn":
            pages = fd.structured_market_pages(text, scope, reference_date=batch.as_of.isoformat(), page_stamp=stamp)
            indices = [[x.get("name"), x.get("current"), x.get("change_pct"), x.get("trade_date"), x.get("source")]
                       for x in scope.get("indices") or []]
            if indices:
                markdown.append(_markdown_table(("指数", "点位", "涨跌幅（%）", "交易日", "来源"), indices))
        if text:
            markdown.extend(["### 归档市场复盘原文", text])
    if not pages:
        reason = "本批次没有可用的 A 股结构化市场数据。"
        pages.append(("market-status", fd.page("市场环境", stamp, fd.section("数据状态", f"<p>{reason}</p>"), "MARKET")))
        markdown.insert(1, reason)
    return pages, markdown


def _stock_objective(stock, stamp):
    code = stock["code"]
    slug = re.sub(r"[^A-Za-z0-9_-]", "_", code)
    title = f"{stock['name']} · {code}"
    expected = stock.get("expected_trade_date") or fd.MISSING
    history = stock.get("history") or {}
    history_text = (
        f"预期交易日 {expected} · 最近归档日线 {history.get('latest_trade_date') or fd.MISSING}"
        f" · {fd.quality_label(history.get('status'))}"
    )
    groups = stock.get("groups") or {}
    fundamentals = groups.get("fundamentals") or {}
    pages = []
    markdown = [f"## {title}", history_text]
    for group, label in _GROUPS:
        fields = groups.get(group) or {}
        if group == "snapshot":
            fields = {k: v for k, v in fields.items() if k not in fundamentals}
        rows = _field_rows(fields)
        if not rows:
            rows = [["本批次无有效记录", fd.MISSING, "不可用", fd.MISSING, fd.MISSING]]
        for offset in range(0, len(rows), 7):
            body = f"<p>{fd.e(history_text)}</p>" + fd.section(
                label, fd.table(_COLUMNS, rows[offset:offset + 7],
                                lambda i, v: fd.change_class(v) if i == 1 and str(v).startswith(("+", "-")) else "")
            )
            pages.append((f"stock-{slug}-{group}-{offset // 7 + 1:02}",
                          fd.page(title, stamp, body, "STOCK / DATA")))
        markdown.extend([f"### {label}", _markdown_table(_COLUMNS, rows)])
    boards = stock.get("boards") or []
    if boards:
        rows = [[x.get("name"), x.get("type"), x.get("source")] for x in boards]
        for offset in range(0, len(rows), 8):
            body = fd.section("供应商板块归属", fd.table(("板块", "分类", "来源"), rows[offset:offset + 8]))
            pages.append((f"stock-{slug}-boards-{offset // 8 + 1:02}", fd.page(title, stamp, body, "STOCK / SECTORS")))
        markdown.extend(["### 供应商板块归属", _markdown_table(("板块", "分类", "来源"), rows)])
    return pages, markdown


def _stock_evidence(stock, stamp):
    code = stock["code"]
    slug = re.sub(r"[^A-Za-z0-9_-]", "_", code)
    pages, markdown = [], []
    if stock.get("chip_quality") is not None:
        pages.append(fd.chip_page(code, stock, stamp))
        fields = stock["groups"].get("chips", {})
        markdown.extend(["### 筹码分布（模型估算）", _markdown_table(_COLUMNS, _field_rows(fields))])
    news = stock.get("news_quality")
    if news is not None:
        pages.extend(fd.news_pages(code, stock, stamp, summary_only=True))
        evidence = []
        markdown.extend(["### 新闻证据", fd.quality_label(news.get("status"))])
        for i, item in enumerate(news.get("events", []), 1):
            title = item.get("title") or fd.MISSING
            urls = item.get("evidence_urls") or [item.get("url")]
            info = " · ".join(str(x or fd.MISSING) for x in (
                item.get("source_tier"), fd.quality_label(item.get("verification")), item.get("publisher_domain"),
                item.get("published_date"), item.get("event_date"),
            ))
            lines = [title, info, item.get("snippet") or "", *(url for url in urls if url)]
            markdown.extend([f"**{i}. {title}**", *lines[1:]])
            evidence.append((f"新闻 {i}", lines))
        fd.text_sections(pages, f"stock-{slug}-news-evidence", f"{code} 新闻原始证据", stamp,
                         evidence, "STOCK / NEWS")
    return pages, markdown


def _stock_research(stock, result, as_of, stamp):
    code = stock["code"]
    slug = re.sub(r"[^A-Za-z0-9_-]", "_", code)
    title = f"{stock['name']} · {code} · AI 观点与风险"
    markdown = ["### AI 观点与风险"]
    if not result:
        body = fd.section("归档状态", "<p>" + fd.e(fd.quality_label(stock.get("ai_status"))) + "</p>")
        markdown.append("本批次没有可展示的 AI 结果或交易点位。")
        return [(f"stock-{slug}-ai", fd.page(title, stamp, body, "STOCK / RESEARCH"))], markdown
    opinion = [(label, result.get(key)) for key, label in (
        ("operation_advice", "观点"), ("trend_prediction", "趋势"), ("confidence_level", "置信度"),
        ("model_used", "归档模型"),
    )]
    opinion.insert(0, ("评分", stock.get("ai_score")))
    body = fd.section("已归档研究结果", fd.grid([(k, v, "") for k, v in opinion]))
    markdown.append(_markdown_table(("项目", "记录"), opinion))
    pages = [(f"stock-{slug}-ai", fd.page(title, stamp, body, "STOCK / RESEARCH"))]
    if stock.get("quote_status") == "AVAILABLE":
        poster = fd._stock_data_from_payload(result, "", as_of)
        plans = fd.trade_candidates(poster, "")
        risk = fd.trade_html(plans)
        for plan in plans:
            if plan["status"] == "VALID":
                markdown.append(f'{plan["label"]} · 入场 {plan["entry"]:.2f} · 止损 {plan["stop"]:.2f} · 目标 {plan["target"]:.2f}')
            else:
                markdown.append(f'{plan["label"]} · 价格校验未通过')
    else:
        risk = "<p>有效行情不足，暂缓显示数值交易计划。</p>"
        markdown.append("有效行情不足，暂缓显示数值交易计划。")
    pages.append((f"stock-{slug}-risk", fd.page(title, stamp, fd.section("交易计划校验", risk), "STOCK / RISK")))
    evidence = [(label, [str(result[key])]) for key, label in _RESEARCH_TEXT.items() if result.get(key)]
    for label, texts in evidence:
        markdown.extend([f"**{label}**", *texts])
    fd.text_sections(pages, f"stock-{slug}-research", title, stamp, evidence, "STOCK / RESEARCH")
    return pages, markdown


def _isolated_module(module, code, failures, builder, *args):
    """Keep unrelated output when a module cannot interpret its archived input."""
    try:
        return builder(*args)
    except (KeyError, TypeError, AttributeError, ValueError, ReplayError) as exc:
        failures.append({"stage": "report_module", "module": module, "code": code, "reason": type(exc).__name__})
        details = f"{code or '市场'} · {module} 模块未能读取有效归档，其他模块继续展示。"
        return [], [details]


def build_dashboard(batch):
    """Create identical report content for a live batch and its offline replay."""
    quality = batch.quality()
    rows = attach_quality(batch.rows, quality)
    health = {**batch.health, "field_coverage": quality["source_field_coverage"]}
    stamp = batch.as_of.isoformat()
    if batch.manifest.get("profile") == "OFFLINE_FIXTURE":
        stamp += " · 固定样本 · 非实时行情"
    module_failures = []
    pages, content = _isolated_module("market", None, module_failures, _market, batch, stamp)
    title = "# 统一金融仪表板"
    info = f"参考日期 {stamp} · 批次 {batch.batch_id}"
    markdown = [title, info, *content]
    research = {}
    for row in rows:
        stock = row["data_quality"]
        if stock["ai_status"] == "SUCCESS":
            try:
                folder = _member(batch, "stock-research", row.get("query_id"))
                payload = batch.read_json(folder, "ai_research.json") if folder is not None else None
                if not isinstance(payload, dict) or not payload:
                    raise ValueError("Missing archived research payload")
                research[row["code"]] = payload
            except (KeyError, TypeError, AttributeError, ValueError, ReplayError) as exc:
                module_failures.append({"stage": "report_module", "module": "research",
                                        "code": row["code"], "reason": type(exc).__name__})
    by_code = {k: (SimpleNamespace(action=v.get("operation_advice")), "") for k, v in research.items()}
    pages.extend(fd.watchlist_pages(rows, by_code, stamp, quality_mode=True))
    if rows:
        markdown.extend(["## 自选股总览", _markdown_table(
            ("代码", "标的", "分析状态", "行情", "AI评分"),
            [[r["code"], r["data_quality"]["name"], fd.STATUS_LABEL.get(r["status"]),
              fd.quality_label(r["data_quality"]["quote_status"]), r["data_quality"]["ai_score"]] for r in rows],
        )])
    for row in rows:
        stock = row["data_quality"]
        for module, builder, args in (
            ("objective", _stock_objective, (stock, stamp)),
            ("evidence", _stock_evidence, (stock, stamp)),
            ("research", _stock_research, (stock, research.get(row["code"]), batch.as_of, stamp)),
        ):
            group_pages, group_markdown = _isolated_module(module, row["code"], module_failures, builder, *args)
            pages.extend(group_pages)
            markdown.extend(group_markdown)
    pages.extend(fd.quality_pages(rows, stamp))
    pages.extend(fd.provider_health_pages(health, stamp))
    markdown.extend(["## 数据质量与供应商健康", _markdown_table(
        ("来源", "类别", "已完成调用", "成功率", "P95（ms）"),
        [[r["provider"], r["category"], r["completed"],
          f'{r["success_rate"]:.1%}' if r["success_rate"] is not None else fd.MISSING, r["p95_ms"]]
         for r in health["providers"]],
    ), "字段覆盖率、时效状态和调用成功率分别记录。详细记录见 data-quality.json 与 provider-health.json。"])
    errors = batch.manifest["archive_errors"]
    if errors:
        markdown.extend(["## 归档限制", _markdown_table(
            ("环节", "查询编号", "原因"), [[r["stage"], r["query_id"], r["reason"]] for r in errors]
        )])
    markdown.extend(["基于 ZhuLinsen/daily_stock_analysis。", ""])
    return Dashboard(batch.batch_id, pages, "\n\n".join(markdown), quality, health,
                     [batch.seal, *batch.index], [*errors, *module_failures], True)


def save_dashboard(dashboard, output, *, mode):
    directory = Path(output)
    directory.mkdir(parents=True, exist_ok=False)
    (directory / "full-report.md").write_text(dashboard.markdown, encoding="utf-8")
    write_report(directory / "data-quality.json", dashboard.quality)
    write_report(directory / "provider-health.json", dashboard.health)
    rendered = []
    failures = []
    try:
        rendered = [p.name for p in fd.render_pages(dashboard.pages, directory, failures=failures)]
    except (OSError, SubprocessError, RuntimeError, ValueError) as exc:
        failures = [{"stage": "render", "reason": type(exc).__name__}]
    manifest = {
        "version": fd.DASHBOARD_VERSION, "batch_id": dashboard.batch_id, "mode": mode,
        "source_manifest": dashboard.sources, "replayable": dashboard.replayable,
        "expected_png": [f"{name}.png" for name, _ in dashboard.pages], "rendered_png": rendered,
        "markdown": "full-report.md", "limitations": [*dashboard.limitations, *failures],
        "status": "PARTIAL" if failures or dashboard.limitations else "COMPLETE",
    }
    write_report(directory / "dashboard.json", manifest)
    return DashboardOutput(directory, manifest)


def prepare_live(batch):
    if not fd.configured() or not (batch.rows or batch.market):
        return None
    try:
        report = build_dashboard(load_batch(batch.root, batch.batch_id))
    except ReplayError:
        rows = unavailable_quality(batch.rows)
        stamp = batch.as_of.isoformat()
        text = fd.status_text(rows) + "\n\n本批次归档无法核验。完整分析报告仍按原流程保存。"
        pages = [("archive-status", fd.page("归档状态", stamp, fd.section("数据可用性", f"<p>{fd.e(text)}</p>"), "BATCH"))]
        report = Dashboard(batch.batch_id, pages, text, {"stocks": rows}, {}, [],
                           [{"stage": "archive", "reason": batch.error or "integrity_check_failed"}], False)
    return save_dashboard(report, fd.OUTPUT / batch.batch_id, mode="LIVE")
