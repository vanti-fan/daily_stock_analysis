"""Fixed responses for Phase 3 B1; reuse Gate 2 data, never live providers."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote
from src import chip_data_quality, intelligent_fallback, market_data_quality

# The legacy Gate 2 regression imports sibling modules by their bare names.
from test_gate2_integration import CODE, DAY, FLAGS as GATE2_FLAGS, bars, quote
from test_chip_data_quality import frame as gate2_chip_frame
from test_market_data_quality import frame as gate2_market_frame, fixture as gate2_market_fixture
from test_news_source_quality import item as gate2_news_item, response as gate2_news_response

NAMES = {CODE: "鹏鼎控股", "300394": "天孚通信"}
FROZEN_TIME = datetime.fromisoformat(DAY + "T18:00:00+08:00").astimezone(ZoneInfo("Asia/Shanghai"))
FLAGS = dict(GATE2_FLAGS)


def historical_bars(code=CODE, provider="BaostockFetcher"):
    """Gate 2 raw history with the same reviewed request-contract evidence."""
    df = bars().assign(code=code, data_source=provider)
    intelligent_fallback.mark_history(df, provider)
    return intelligent_fallback.validate_history(df, provider)


def realtime_payload(code=CODE):
    """Fresh payload per call to prevent routing changes leaking between runs."""
    return {**quote(), "code": code, "name": NAMES.get(code, code)}


def realtime_quote(code=CODE, source=RealtimeSource.TENCENT, *, complete=True):
    payload = realtime_payload(code)
    payload["source"] = source
    payload["provider_timestamp"] = DAY + "T14:59:00+08:00"
    # A provider boundary must not report fields supplied by a different route.
    payload.pop("field_sources", None)
    if not complete:
        payload["turnover_rate"] = None
    return UnifiedRealtimeQuote(**payload)


def market_indices():
    return [
        dict(code=code, name=name, current=101, prev_close=100, change=1, change_pct=1,
             open=100, high=102, low=99, volume=100_000, amount=10_100_000, amplitude=3,
             source="fixture", trade_date=DAY, date_status="CURRENT_DATE")
        for code, name in market_data_quality.INDEX_NAMES.items()
    ]


def market_breadth():
    return market_data_quality.breadth_from_frame(
        gate2_market_frame(), "fixture", min_universe=4, known_date=DAY
    )


def market_sectors():
    return ([dict(name="PCB", change_pct=3.5)], [dict(name="钢铁", change_pct=-2)])


def market_concepts():
    return ([dict(name="光通信", change_pct=2.5)], [])


def market_snapshot():
    return gate2_market_fixture()


def news_response(code=CODE, provider="Tavily"):
    # Gate 2's sample publication date is one day after its market session.
    # Here use the analysis date so production's strict window admits it.
    name = NAMES.get(code, code)
    item = gate2_news_item(title=name + "经营情况公告", pub=DAY,
                          url="https://www.cninfo.com.cn/article/" + code)
    item.retrieved_at = FROZEN_TIME.astimezone(timezone.utc).isoformat()
    return gate2_news_response(provider, [item])


def chip_payload(code=CODE):
    return chip_data_quality.akshare_snapshot(gate2_chip_frame(), code, DAY)
