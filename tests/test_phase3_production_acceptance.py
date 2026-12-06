"""Phase 3 production-entry acceptance with fixed external responses, not a parallel builder."""
from collections import Counter
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import socket
import time
from functools import wraps

import pytest

from tests import phase3_full_fixtures as fx


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot(root):
    return {p.relative_to(root).as_posix(): digest(p) for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.fixture
def production(tmp_path, monkeypatch, request):
    import main
    from data_provider.base import DataFetcherManager
    from data_provider.baostock_fetcher import BaostockFetcher
    from data_provider.tencent_fetcher import TencentFetcher
    from src import analyzer, financial_dashboard as fd, market_data_quality as mq
    from src import news_source_quality as nq, raw_data_archive as ar
    from src.config import Config
    from src.core import market_review
    from src.core.pipeline import StockAnalysisPipeline
    from src import notification, search_service
    from src.notification import NotificationService
    from src.report_batch import ReportBatch, current_batch
    from src.search_service import TavilySearchProvider
    from src.storage import DatabaseManager
    import src.dashboard_delivery as delivery

    evidence = Path(os.environ.get("DSA_B1_EVIDENCE_DIR", tmp_path / "evidence")).resolve()
    case = request.node.name
    home = evidence / case
    home.mkdir(parents=True, exist_ok=False)
    monkeypatch.chdir(tmp_path)
    for k, v in {
        **fx.FLAGS, "DSA_FINANCIAL_DASHBOARD": "false", "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        "DSA_PROVIDER_HEALTH_JOURNAL": "", "TAVILY_API_KEYS": "fixed-fixture",
        "TELEGRAM_BOT_TOKEN": "not-a-token", "TELEGRAM_CHAT_ID": "12345",
        "MARKET_REVIEW_REGION": "cn", "MARKET_REVIEW_ENABLED": "true",
        "DAILY_MARKET_CONTEXT_ENABLED": "false", "RUN_IMMEDIATELY": "true",
        "SCHEDULE_ENABLED": "false", "ENABLE_REALTIME_QUOTE": "true",
        "ENABLE_CHIP_DISTRIBUTION": "true", "DATABASE_PATH": str(tmp_path / "fixed.db"),
        "ENV_FILE": str(tmp_path / "empty.env"), "LOG_DIR": str(tmp_path / "logs"),
        "MERGE_EMAIL_NOTIFICATION": "true", "SINGLE_STOCK_NOTIFY": "false",
        "MARKDOWN_TO_IMAGE_CHANNELS": "telegram", "MD2IMG_ENGINE": "playwright", "PER_STOCK_TIMEOUT_SECONDS": "0",
        "STOCK_INDEX_REMOTE_UPDATE_ENABLED": "false", "BACKTEST_ENABLED": "false",
        "SAVE_CONTEXT_SNAPSHOT": "false",
    }.items():
        monkeypatch.setenv(k, v)
    (tmp_path / "empty.env").touch()
    Config.reset_instance()
    DatabaseManager.reset_instance()
    archive_root = home / "archive"
    monkeypatch.setattr(ar, "archive_root", lambda: archive_root)
    monkeypatch.setattr(fd, "OUTPUT", home / "dashboard")
    save_status = fd.save_status
    monkeypatch.setattr(fd, "save_status", lambda rows: save_status(rows, home / "status"))

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return fx.FROZEN_TIME.astimezone(tz) if tz else fx.FROZEN_TIME.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", Fixed)
    monkeypatch.setattr(search_service, "datetime", Fixed)
    monkeypatch.setattr(notification, "__file__", str(tmp_path / "src" / "notification.py"))
    monkeypatch.setattr(mq, "china_now", lambda: fx.FROZEN_TIME)
    monkeypatch.setattr(mq, "expected_session", lambda *a, **k: fx.DAY)
    monkeypatch.setattr(nq, "today_cn", lambda: fx.FROZEN_TIME.date())
    from src.core import trading_calendar
    monkeypatch.setattr(trading_calendar, "get_market_now", lambda *a, **k: fx.FROZEN_TIME)
    attempts, trace, media, text, emails = [], [], [], [], []
    batches, results = [], []
    options = {"fallback": False, "fail_codes": (), "timeout_code": None, "transport_fail": False}
    counters = Counter()

    def install_guard(method):
        original = getattr(socket.socket, method)
        def blocked(sock, *args, **kwargs):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                attempts.append(method)
                raise AssertionError(f"Network forbidden: {method}")
            return original(sock, *args, **kwargs)
        monkeypatch.setattr(socket.socket, method, blocked)

    for method in ("connect", "connect_ex", "sendto", "sendmsg"):
        if hasattr(socket.socket, method):
            install_guard(method)
    def dns(*args, **kwargs):
        attempts.append("dns")
        raise AssertionError("DNS forbidden")
    monkeypatch.setattr(socket, "getaddrinfo", dns)

    def observed(stage, target, name, after=None):
        fn = getattr(target, name)
        @wraps(fn)
        def wrapper(*args, **kwargs):
            batch = current_batch()
            event = {"stage": stage, "when": "enter", "batch": batch.batch_id if batch else None}
            if name == "run":
                supplied = kwargs.get("report_batch")
                event.update(batch=supplied.batch_id if supplied else None,
                             dry_run=kwargs.get("dry_run"), merge=kwargs.get("merge_notification"),
                             notify=kwargs.get("send_notification"))
            if name == "record":
                event.update(archive_stage=args[0], query_id=kwargs.get("query_id"))
            trace.append(event)
            value = fn(*args, **kwargs)
            if after:
                after(args, value)
            trace.append({**event, "when": "exit"})
            return value
        monkeypatch.setattr(target, name, wrapper)

    observed("cli", main, "run_full_analysis", lambda args, value: results.append(value))
    observed("pipeline", StockAnalysisPipeline, "run")
    observed("stock", StockAnalysisPipeline, "process_single_stock")
    observed("archive", ar, "record")
    observed("market", market_review, "run_market_review")
    observed("finish", ReportBatch, "finish", lambda args, value: batches.append(args[0]))
    observed("notify", NotificationService, "send")
    observed("delivery", delivery, "deliver_telegram")

    def defaults(manager):
        manager._fetchers = [BaostockFetcher(), TencentFetcher()]
        manager._refresh_fetcher_indexes_locked()
    # Keep the real manager routing; only the available provider endpoints are fixed.
    monkeypatch.setattr(DataFetcherManager, "_init_default_fetchers", defaults)

    def daily(provider, stock_code, **kwargs):
        counters[f"fixture_daily:{provider.name}"] += 1
        if options["fallback"] and provider.name == "BaostockFetcher":
            raise TimeoutError("fixed provider timeout")
        return fx.historical_bars(stock_code, provider.name)
    monkeypatch.setattr(BaostockFetcher, "get_daily_data", daily)
    monkeypatch.setattr(TencentFetcher, "get_daily_data", daily)

    def endpoint(name, fn):
        def fake(_self, *args, **kwargs):
            counters["fixture_" + name] += 1
            return fn(*args, **kwargs)
        return fake

    for name, fn in {
        "get_stock_name": lambda code, **k: fx.NAMES.get(code, code),
        "prefetch_stock_names": lambda *a, **k: 0,
        "prefetch_realtime_quotes": lambda *a, **k: 0,
        "get_realtime_quote": lambda code, **k: fx.realtime_quote(code),
        "get_chip_distribution": lambda code, **k: fx.chip_payload(code),
        "get_fundamental_context": lambda *a, **k: {"coverage": {}, "source_chain": [], "data": {}},
        "get_belong_boards": lambda *a, **k: [],
        "get_main_indices": lambda *a, **k: fx.market_indices(),
        "get_market_stats": lambda *a, **k: fx.market_breadth(),
        "get_market_limit_pools": lambda *a, **k: {},
        "get_sector_rankings": lambda *a, **k: fx.market_sectors(),
        "get_concept_rankings": lambda *a, **k: fx.market_concepts(),
    }.items():
        monkeypatch.setattr(DataFetcherManager, name, endpoint(name, fn))

    def news(_self, query, *args, **kwargs):
        counters["fixture_news"] += 1
        return fx.news_response(next((c for c in fx.NAMES if c in query), fx.CODE))
    monkeypatch.setattr(TavilySearchProvider, "search", news)

    def llm(_self, context, **kwargs):
        code = context.get("code") or context.get("stock_code")
        if code not in fx.NAMES:
            # The real enhanced context carries a database stock-info section.
            code = next((c for c in fx.NAMES if c in repr(context)), fx.CODE)
        counters["fixture_llm"] += 1
        if code == options["timeout_code"]:
            time.sleep(1.4)
        if code in options["fail_codes"]:
            raise RuntimeError("fixed AI failure")
        return analyzer.AnalysisResult(code=code, name=fx.NAMES[code], sentiment_score=50,
                                       trend_prediction="震荡", operation_advice="观望",
                                       analysis_summary="固定验收样本。", model_used="fixture-no-llm")
    monkeypatch.setattr(analyzer.GeminiAnalyzer, "analyze", llm)
    # The unconfigured market LLM follows its real, deterministic template fallback.
    def file_send(_self, name, data, **kwargs):
        media.append((name, len(data)))
        return not (options["transport_fail"] and name.endswith(".png") and len(media) == 1)
    monkeypatch.setattr(fd, "send_file", file_send)
    monkeypatch.setattr(NotificationService, "send_to_telegram", lambda self, content, **k: text.append(content) or True)
    monkeypatch.setattr(NotificationService, "_send_telegram_photo", lambda self, content, **k: text.append("legacy-photo") or True)
    monkeypatch.setattr(NotificationService, "send_to_dingtalk", lambda self, content, **k: emails.append(content) or True)

    def run(*args, codes=(fx.CODE,)):
        # Invoke CLI argument handling, actual main routing and actual pipeline.
        count = len(results)
        rc = main.main(["--force-run", "--stocks", ",".join(codes), *args])
        assert len(results) == count + 1, "CLI did not reach production run_full_analysis"
        assert rc in (0, 1)
        return batches[-1] if batches else None

    def flags(**settings):
        for key, value in settings.items():
            monkeypatch.setenv(key, str(value).lower())
        Config.reset_instance()

    yield type("Rig", (), dict(home=home, root=archive_root, run=staticmethod(run), flags=staticmethod(flags),
                                batches=batches, trace=trace, media=media, messages=text, other=emails,
                                counters=counters, options=options, results=results, network=attempts))
    (home / "call-chain.json").write_text(json.dumps(trace, indent=2), encoding="utf-8")
    (home / "counters.json").write_text(json.dumps({
        "simulated": dict(counters) | {"telegram_files": len(media), "telegram_text": len(text), "other": len(emails)},
        "blocked_network_attempts": attempts, "real_business_api_calls": 0,
    }, indent=2), encoding="utf-8")
    DatabaseManager.reset_instance()
    Config.reset_instance()
    assert not attempts, "An unmocked external path was attempted"


def verified(rig, batch):
    from src.archive_replay import load_batch
    assert batch and batch.path
    return load_batch(rig.root, batch.batch_id)


def test_B1_AT01_complete_production(production):
    p = production
    batch = p.run("--no-notify")
    v = verified(p, batch)
    assert p.results == [True] and v.rows[0]["status"] == "SUCCESS"
    assert v.rows[0]["query_id"] != v.batch_id
    assert v.manifest["market"]["query_id"] == v.batch_id
    assert [e["stage"] for e in p.trace if e["when"] == "enter"][:2] == ["cli", "pipeline"]
    for stage in ("stock", "market", "finish"):
        assert any(e["stage"] == stage for e in p.trace)


def assert_full(v):
    q = v.quality()
    stock = q["stocks"][0]
    assert all(v.manifest["policy"].values())
    assert stock["history"]["adjustment"] == "QFQ" and stock["history"]["status"] == "AVAILABLE"
    assert stock["groups"]["technical"]["ma60"]["usable"]
    assert stock["coverage"]["chips"]["usable"] == 8
    assert stock["news_quality"]["event_count"] >= 1
    mentry = next(e for e in v.index if e["kind"] == "market")
    m = v.read_json((v.root / mentry["manifest"]).parent, "market_data.json")
    assert len(m["financial_market_data"]["indices"]) == 6
    amount = m["financial_market_data"]["breadth"]["total_amount"]
    assert amount["unit"] == "CNY_100M" and amount["value"] == 6
    assert m["sectors"]["top"] and m["concepts"]["top"]
    assert v.health["providers"]


def test_B1_AT02_full_quality(production):
    p = production
    v = verified(p, p.run("--no-notify"))
    assert_full(v)


def test_B1_AT03_fallback(production):
    p = production
    p.options["fallback"] = True
    v = verified(p, p.run("--no-notify", "--no-market-review"))
    assert p.counters["fixture_daily:BaostockFetcher"] and p.counters["fixture_daily:TencentFetcher"]
    health = v.health["providers"]
    assert any(r["provider"] == "BaostockFetcher" and r["success_rate"] == 0 for r in health)
    assert any(r["provider"] == "TencentFetcher" and r["success_rate"] == 1 for r in health)
    assert v.quality()["stocks"][0]["history"]["adjustment"] == "QFQ"


def test_B1_AT04_partial_timeout(production):
    p = production
    p.options["timeout_code"] = "300394"
    p.flags(PER_STOCK_TIMEOUT_SECONDS=1)
    v = verified(p, p.run("--no-notify", "--no-market-review", codes=tuple(fx.NAMES)))
    assert [r["status"] for r in v.rows] == ["SUCCESS", "TIMEOUT"]
    timed = v.quality()["stocks"][1]
    assert timed["quote_status"] == "AVAILABLE" and timed["ai_status"] == "NOT_COMPLETED"


def test_B1_AT05_all_ai_failed(production):
    p = production
    p.options["fail_codes"] = tuple(fx.NAMES)
    v = verified(p, p.run("--no-notify", "--no-market-review", codes=tuple(fx.NAMES)))
    assert p.results == [False] and all(r["status"] != "SUCCESS" for r in v.rows)
    assert all(s["quote_status"] == "AVAILABLE" and s["ai_status"] == "NOT_COMPLETED" for s in v.quality()["stocks"])


def test_B1_AT06_archive_failure(production, monkeypatch):
    from src import raw_data_archive as ar
    from src.archive_replay import load_batch, ReplayError
    p = production
    def broken(*args, **kwargs):
        raise OSError("fixed archive failure")
    monkeypatch.setattr(ar, "archive_batch", broken)
    p.flags(DSA_FINANCIAL_DASHBOARD=True)
    b = p.run("--no-notify")
    assert p.results == [True] and b.path is None and b.error == "OSError" and not b.dashboard.manifest["replayable"]
    with pytest.raises(ReplayError):
        load_batch(p.root, b.batch_id)


@pytest.mark.parametrize("archive,dashboard", [(False, False), (False, True), (True, False), (True, True)])
def test_B1_AT07_switches(production, archive, dashboard):
    p = production
    p.flags(DSA_RAW_DATA_ARCHIVE=archive, DSA_FINANCIAL_DASHBOARD=dashboard)
    b = p.run("--no-notify", "--no-market-review")
    assert bool(b) is archive and p.results == [True]
    if b:
        assert bool(b.dashboard) is dashboard
    assert not p.media and not p.messages


def test_B1_AT08_dry_run(production):
    p = production
    p.flags(DSA_FINANCIAL_DASHBOARD=True)
    assert p.run("--dry-run") is None
    assert p.counters["fixture_daily:BaostockFetcher"] >= 1
    assert not p.media and not p.messages and not p.other and not p.root.exists()
    assert p.counters["fixture_llm"] == p.counters["fixture_news"] == 0
    assert not any(e["stage"] in ("market", "finish", "notify", "delivery") for e in p.trace)


@pytest.mark.parametrize("mode", ["single", "combined", "none", "other"])
def test_B1_AT09_notifications(production, mode):
    p = production
    p.flags(DSA_FINANCIAL_DASHBOARD=mode == "combined")
    if mode in ("combined", "other"):
        p.flags(DINGTALK_WEBHOOK_URL="https://example.invalid/fixed")
    if mode == "other":
        p.flags(TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="")
    opts = []
    if mode == "single":
        opts = ["--single-notify", "--no-market-review"]
    elif mode == "none":
        opts = ["--no-notify"]
    b = p.run(*opts)
    assert b.path and p.results == [True]
    if mode == "combined":
        assert b.dashboard and len(p.media) == len(b.dashboard.manifest["expected_png"]) + 1
        assert (b.dashboard.directory / "telegram-delivery.json").is_file()
        assert len(p.other) == 1 and not p.messages
    elif mode == "none":
        assert not p.media and not p.messages and not p.other
    elif mode == "other":
        assert not p.media and not p.messages and len(p.other) == 1
    else:
        assert not p.media and len(p.messages) == 1 and not p.other


def test_B1_AT10_production_replay(production):
    from PIL import Image
    from src.archive_replay import main as replay, load_batch, ReplayError
    from src.dashboard_delivery import deliver_telegram
    p = production
    p.options["transport_fail"] = True
    p.flags(DSA_FINANCIAL_DASHBOARD=True)
    first = p.run()
    v = verified(p, first)
    assert_full(v)
    assert first.dashboard
    source = first.dashboard.directory
    p.flags(DSA_FINANCIAL_DASHBOARD=False)
    second = p.run("--no-notify")
    v2 = verified(p, second)
    assert first.batch_id != second.batch_id
    assert not ({x["manifest"] for x in v.index} & {x["manifest"] for x in v2.index})
    orig = snapshot(p.root)
    target = p.home / "replay"
    previous = (len(p.media), len(p.messages), dict(p.counters))
    assert replay(["--archive-root", str(p.root), "--batch-id", first.batch_id, "--output-dir", str(target)]) == 0
    assert snapshot(p.root) == orig and previous == (len(p.media), len(p.messages), dict(p.counters))
    matched = {name: digest(source / name) for name in ("full-report.md", "data-quality.json", "provider-health.json")}
    assert {name: digest(target / name) for name in matched} == matched
    left, right = [json.loads((d / "dashboard.json").read_text()) for d in (source, target)]
    pages = left["expected_png"]
    assert {"market-01.png", "market-breadth.png", "market-sectors-top.png",
            "market-concepts-top.png"}.issubset(pages)
    assert len(pages) >= 10 and left["rendered_png"] == right["rendered_png"] == right["expected_png"] == pages
    sizes, png_hashes = {}, {}
    for name in pages:
        with Image.open(source / name) as a, Image.open(target / name) as b:
            a.load()
            b.load()
            assert a.size == b.size and a.width == 2160 and 0 < a.height <= 3600
            sizes[name] = a.size
        png_hashes[name] = digest(source / name)
        assert digest(target / name) == png_hashes[name], f"Live/Replay PNG differs: {name}"
    ledger_file = source / "telegram-delivery.json"
    ledger = json.loads(ledger_file.read_text())
    assert ledger["status"] == "PARTIAL" and len(ledger["unsent_png"]) == 1
    def impossible(*args):
        pytest.fail("Persisted delivery retried an acknowledged or unconfirmed file")
    assert deliver_telegram(source, left, send_document=impossible, send_fallback=impossible)
    assert json.loads(ledger_file.read_text()) == ledger
    # Reject a modified member; unrelated batch remains replayable.
    member = next(x for x in v.index if x["kind"] == "stock-inputs")
    damaged = p.root / member["manifest"]
    original = damaged.read_bytes()
    try:
        damaged.write_bytes(original + b" ")
        with pytest.raises((ReplayError, ValueError)):
            load_batch(p.root, first.batch_id)
        assert load_batch(p.root, second.batch_id).batch_id == second.batch_id
    finally:
        damaged.write_bytes(original)
    (p.home / "comparison.json").write_text(json.dumps({
        "batch": first.batch_id, "isolated_batch": second.batch_id, "archived_members": orig,
        "content_hashes": matched, "pages": sizes, "png_hashes": png_hashes, "delivery_status": ledger["status"],
    }, indent=2), encoding="utf-8")


def test_B1_AT10_reuse_structured_daily_context(production):
    p = production
    p.flags(DAILY_MARKET_CONTEXT_ENABLED=True)
    v = verified(p, p.run("--no-notify"))
    assert p.counters["fixture_get_main_indices"] == 1
    assert v.manifest["market"]["query_id"] == f"market_context_{v.batch_id}_cn"
    assert_full(v)
