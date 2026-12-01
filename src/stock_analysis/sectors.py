"""Compare a sector, a benchmark and covered current constituents."""

from datetime import datetime

from .models import MARKET_TZ, DataError, number, stock_code


def _return_pct(first, last):
    if first <= 0 or last <= 0:
        raise DataError("收益率计算要求正数收盘价")
    return (last / first - 1) * 100


def _index_series(service, code, start, end, dates):
    response = service.query("index-daily", {"thscode": code, "start": start, "end": end})
    try:
        data = response["data"]
        if data["adjust"] is not None:
            raise DataError("指数行情复权口径不符")
        observed = [datetime.fromtimestamp(row["date_ms"] / 1000, MARKET_TZ).date()
                    for row in data["item"]]
        if observed != dates:
            raise DataError(f"{code} 指数行情与交易日历不一致")
        bars = data["item"]
        change = _return_pct(number(bars[0]["close_price"]), number(bars[-1]["close_price"]))
        turnover = number(bars[-1]["turnover"])
        if turnover < 0:
            raise DataError("指数成交额为负数")
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        raise DataError(f"{code} 指数行情字段无效") from None
    return {"return_pct": change, "last_turnover": turnover, "source_data": response}


def prepare_sector(service, sector, benchmark, start, end):
    dates = service.closed_trade_dates(start, end)
    if len(dates) < 2 or dates[-1] != end:
        raise DataError("板块比较需要至少两个交易日，且截止日须为已结束的交易日")
    sector_series = _index_series(service, sector, start, end, dates)
    benchmark_series = _index_series(service, benchmark, start, end, dates)
    members = service.query("sector-members", {"thscode": sector})
    try:
        codes = sorted({stock_code(row["thscode"]) for row in members["data"]["item"]})
        membership_time = datetime.fromtimestamp(members["data"]["timestamp"] / 1000, MARKET_TZ)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        raise DataError("板块成分字段无效") from None
    if not codes:
        raise DataError("板块成分为空")

    ranked, missing = [], []
    for code in codes:
        bars = service.daily(code, start, end, "forward")
        if [bar["trade_date"] for bar in bars] != dates or any(bar["close"] <= 0 or bar.get("quality_status") == "UNVERIFIED" for bar in bars):
            missing.append(code)
            continue
        change = _return_pct(bars[0]["close"], bars[-1]["close"])
        ranked.append({"symbol": code, "return_pct": change,
                       "relative_sector_pct_points": change - sector_series["return_pct"],
                       "last_day_return_pct": _return_pct(bars[-2]["close"], bars[-1]["close"]),
                       "last_turnover": bars[-1]["turnover"],
                       "price_evidence": [bars[0], bars[-2], bars[-1]]})
    ranked.sort(key=lambda row: (-row["relative_sector_pct_points"], row["symbol"]))
    payload = {
        "comparison_version": "1.0.0", "sector": sector, "benchmark": benchmark,
        "start": start, "end": end, "sector_series": sector_series, "benchmark_series": benchmark_series,
        "relative_benchmark_pct_points": sector_series["return_pct"] - benchmark_series["return_pct"],
        "membership_basis": "current_membership_snapshot", "membership_time": membership_time,
        "membership_source": members, "ranked": ranked, "missing": missing,
        "coverage": {"available": len(ranked), "total": len(codes)},
        "breadth": {"up": sum(row["last_day_return_pct"] > 0 for row in ranked),
                    "down": sum(row["last_day_return_pct"] < 0 for row in ranked),
                    "flat": sum(row["last_day_return_pct"] == 0 for row in ranked)},
    }
    return service.storage.freeze_evidence("sector_research", sector, service.source, end,
                                           "PARTIAL" if missing else "COMPLETE", payload)
